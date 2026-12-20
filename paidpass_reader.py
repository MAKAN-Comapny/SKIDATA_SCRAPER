"""
paidpass_reader.py - Read-Only Client for PaidPass Parking API (api.getpass.me).

Provides:
  1. HTTP Basic Auth paginated fetching from /api/parking-places/fabric_ticket_details/.
  2. Automatic UTC -> AST (+3h) alignment on `in_time` so ticket dates match Odoo's `invoice_date`.
  3. Built-in fetch buffer (from_date - 1d through to_date + 2d) to capture cross-midnight exits.
  4. Local mock mode for offline testing and CI without live PaidPass credentials.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import pandas as pd
import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()
logger = logging.getLogger("paidpass_reader")

DEFAULT_PAIDPASS_ENDPOINT = "https://api.getpass.me/api/parking-places/fabric_ticket_details/"
AST_TIMEZONE = timezone(timedelta(hours=3))

PAIDPASS_LOCATION_MAP = {
    1: "Al-Hamra-KSA",
    2: "Olaya",
    4: "03 - Salam Mall Jeddah",
}

PAIDPASS_PREFIX_MAP = {
    "KALH": "Al-Hamra-KSA",
    "OLA": "Olaya",
    "ASM": "03 - Salam Mall Jeddah",
}


def resolve_paidpass_mall(location_id: object, ticket_sequence: object = "") -> str:
    """Resolve canonical PaidPass mall name from Location_ID or ticket_sequence prefix."""
    try:
        if location_id is not None and str(location_id).strip() != "":
            loc_int = int(float(location_id))
            if loc_int in PAIDPASS_LOCATION_MAP:
                return PAIDPASS_LOCATION_MAP[loc_int]
    except (ValueError, TypeError):
        pass

    seq = str(ticket_sequence or "").strip().upper()
    for prefix, mall_name in PAIDPASS_PREFIX_MAP.items():
        if seq.startswith(prefix):
            return mall_name
    return f"PaidPass Location {location_id}" if location_id not in (None, "") else "PaidPass Unknown"


class PaidPassReader:
    """Client for querying PaidPass ticket details via Basic Auth REST API."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        mock_mode: bool = False,
    ):
        self.endpoint = (
            endpoint
            or os.getenv("PAIDPASS_API_ENDPOINT")
            or DEFAULT_PAIDPASS_ENDPOINT
        ).strip()
        self.username = (
            username
            or os.getenv("PAIDPASS_USERNAME")
            or os.getenv("PASS_USERNAME")
            or ""
        ).strip()
        self.password = (
            password
            or os.getenv("PAIDPASS_PASSWORD")
            or os.getenv("PASS_PASSWORD")
            or ""
        )
        self.mock_mode = mock_mode or os.getenv("MOCK_PAIDPASS", "").lower() in ("true", "1", "yes")
        self.last_fetch_telemetry: Dict[str, object] = {}

    def is_configured(self) -> bool:
        """Return True if mock mode is enabled or PaidPass Basic Auth credentials are set."""
        return self.mock_mode or bool(self.username and self.password)

    @staticmethod
    def _build_session() -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    def fetch_tickets_for_date_range(
        self,
        from_date: date,
        to_date: date,
        limit: int = 1000,
        paid_only: bool = True,
        max_workers: int = 6,
    ) -> pd.DataFrame:
        """
        Fetch PaidPass tickets whose entry date in AST (in_time + 3h) falls in [from_date, to_date].

        PaidPass filters `from_date`/`to_date` by exit/update date in AST, while Odoo assigns
        `invoice_date` from entry time in AST. Querying `[from_date - 1d, min(today_ast, to_date + 2d)]`
        and slicing by `(in_time UTC + 3h).date()` captures cross-midnight and overnight stays.
        """
        empty_cols = [
            "Ticket_Number",
            "Date",
            "Payment",
            "In_Time",
            "Out_Time",
            "Plate_Number",
            "Mall_Name",
            "Location_ID",
            "Payment_Mode",
            "Status",
        ]
        telemetry: Dict[str, object] = {
            "source": "paidpass",
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "mock_mode": bool(self.mock_mode),
            "query_error": None,
            "raw_count": 0,
            "unknown_mall_count": 0,
        }
        self.last_fetch_telemetry = telemetry

        if self.mock_mode:
            logger.info("PaidPassReader running in MOCK MODE - generating synthetic PaidPass tickets.")
            df_mock = self._generate_mock_tickets(from_date, to_date)
            res = df_mock[df_mock["Payment"] > 0].reset_index(drop=True) if paid_only else df_mock
            telemetry["raw_count"] = len(res)
            return res

        if not (self.username and self.password):
            telemetry["query_error"] = "PaidPass credentials missing"
            logger.warning(
                "PaidPass credentials missing (set PAIDPASS_USERNAME / PAIDPASS_PASSWORD). Returning empty dataset."
            )
            return pd.DataFrame(columns=empty_cols)

        page_size = min(max(int(limit), 1), 1000)
        today_ast = datetime.now(AST_TIMEZONE).date()
        query_from = (from_date - timedelta(days=1)).isoformat()
        query_to = min(today_ast, to_date + timedelta(days=2)).isoformat()

        auth = (self.username, self.password)
        session = self._build_session()

        logger.info(
            f"Querying PaidPass API [{self.endpoint}] for AST window {from_date}..{to_date} "
            f"(query buffer {query_from}..{query_to})..."
        )

        def _fetch_page(offset: int) -> Dict:
            resp = session.get(
                self.endpoint,
                auth=auth,
                params={
                    "from_date": query_from,
                    "to_date": query_to,
                    "limit": page_size,
                    "offset": offset,
                },
                timeout=45,
            )
            resp.raise_for_status()
            return resp.json()

        try:
            first_body = _fetch_page(0)
            total_list = int(first_body.get("total_list") or 0)
            all_rows: List[Dict] = list(first_body.get("data") or [])

            if total_list > len(all_rows) and len(all_rows) > 0:
                offsets = list(range(len(all_rows), total_list, page_size))
                if offsets:
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        for page_body in executor.map(_fetch_page, offsets):
                            chunk = page_body.get("data") or []
                            if chunk:
                                all_rows.extend(chunk)
        except Exception as exc:
            telemetry["query_error"] = str(exc)
            raise

        telemetry["raw_count"] = len(all_rows)
        logger.info(f"PaidPass API query complete: Retrieved {len(all_rows):,} raw ticket(s) (total_list={total_list:,}).")

        if not all_rows:
            return pd.DataFrame(columns=empty_cols)

        df_raw = pd.DataFrame(all_rows)
        df_clean = self._normalize_dataframe(df_raw, from_date, to_date, paid_only=paid_only)
        telemetry["unknown_mall_count"] = int(
            df_clean["Mall_Name"].astype(str).apply(
                lambda m: m.startswith("PaidPass Location") or m == "PaidPass Unknown"
            ).sum()
        )
        logger.info(
            f"PaidPass normalized dataset: {len(df_clean):,} ticket(s) in {from_date}..{to_date} "
            f"(paid_only={paid_only})."
        )
        return df_clean

    @staticmethod
    def _normalize_dataframe(
        df_raw: pd.DataFrame,
        from_date: date,
        to_date: date,
        paid_only: bool = True,
    ) -> pd.DataFrame:
        """Convert raw PaidPass API records into standardized reconciliation schema."""
        empty_cols = [
            "Ticket_Number",
            "Date",
            "Payment",
            "In_Time",
            "Out_Time",
            "Plate_Number",
            "Mall_Name",
            "Location_ID",
            "Payment_Mode",
            "Status",
        ]
        if df_raw.empty:
            return pd.DataFrame(columns=empty_cols)

        work = df_raw.copy()
        seq_series = work.get("ticket_sequence", pd.Series("", index=work.index)).astype(str).str.strip()
        fallback_no = work.get("ticket_no", pd.Series("", index=work.index)).astype(str).str.strip()
        ticket_number = seq_series.where(~seq_series.isin(["", "None", "nan", "False"]), fallback_no)

        in_dt = pd.to_datetime(work.get("in_time"), utc=True, errors="coerce")
        in_ast_date = (in_dt + pd.Timedelta(hours=3)).dt.date

        payment = pd.to_numeric(work.get("invoice_amount", 0.0), errors="coerce").fillna(0.0).astype(float)

        prefix = work.get("plate_number_prefix", pd.Series("", index=work.index)).fillna("").astype(str).str.strip()
        plate = work.get("plate_number", pd.Series("", index=work.index)).fillna("").astype(str).str.strip()
        full_plate = (prefix + " " + plate).str.strip()

        loc_ids = work.get("Location_ID", pd.Series(None, index=work.index))
        malls = [resolve_paidpass_mall(loc, seq) for loc, seq in zip(loc_ids, ticket_number)]

        df_clean = pd.DataFrame(
            {
                "Ticket_Number": ticket_number,
                "Date": in_ast_date.astype(str),
                "Payment": payment,
                "In_Time": work.get("in_time", ""),
                "Out_Time": work.get("out_time", ""),
                "Plate_Number": full_plate,
                "Mall_Name": malls,
                "Location_ID": loc_ids,
                "Payment_Mode": work.get("payment_mode__name", ""),
                "Status": work.get("status", ""),
                "_ast_date": in_ast_date,
            }
        )

        # Keep valid ticket sequences within [from_date, to_date] AST
        df_clean = df_clean[
            (~df_clean["Ticket_Number"].isin(["", "False", "None", "nan", "0"]))
            & (df_clean["_ast_date"].notna())
            & (df_clean["_ast_date"] >= from_date)
            & (df_clean["_ast_date"] <= to_date)
        ].drop(columns=["_ast_date"])

        if paid_only:
            df_clean = df_clean[df_clean["Payment"] > 0]

        df_clean = df_clean.drop_duplicates(subset=["Ticket_Number"], keep="last").reset_index(drop=True)
        return df_clean

    @staticmethod
    def _generate_mock_tickets(from_date: date, to_date: date) -> pd.DataFrame:
        """Generate synthetic PaidPass rows aligned with Odoo mock pass invoices."""
        rows = []
        curr = from_date
        counter = 3700000
        locations = [
            (1, "KALHG986", "Al-Hamra-KSA"),
            (2, "OLAG987", "Olaya"),
            (4, "ASMG1217", "03 - Salam Mall Jeddah"),
        ]
        while curr <= to_date:
            for i in range(15):
                counter += 1
                loc_id, prefix, mall = locations[i % len(locations)]
                rows.append(
                    {
                        "Ticket_Number": f"{prefix}-{counter}",
                        "Date": curr.isoformat(),
                        "Payment": 10.0 if (i % 3 != 0) else 20.0,
                        "In_Time": f"{curr.isoformat()}T10:00:00Z",
                        "Out_Time": f"{curr.isoformat()}T11:30:00Z",
                        "Plate_Number": f"ABC {100 + i}",
                        "Mall_Name": mall,
                        "Location_ID": loc_id,
                        "Payment_Mode": "Card",
                        "Status": "Exited",
                    }
                )
            curr += timedelta(days=1)
        return pd.DataFrame(rows)
