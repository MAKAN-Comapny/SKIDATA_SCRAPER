"""
valet_reader.py - Read-Only Client & Ticket-by-Ticket Gap Analyzer for PASS Valet API.

Provides:
  1. HTTP Basic Auth paginated fetching from /api/pass-valet/fabric_valet_ticket_details/.
  2. Automatic exclusions per business rules (0-amount/validated, VIP, B2B events,
     Public Valet / Khobar X, and non-valet Self-Parking).
  3. Canonical property mapping aligning PASS Valet site titles with Odoo `parking_place`.
  4. Ticket-by-ticket reconciliation against Odoo (source=pass, service=valet) classifying:
     missing, duplicate, wrong_amount, wrong_day (>1d / ~6h tolerance), and extra_in_odoo.
"""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()
logger = logging.getLogger("valet_reader")

DEFAULT_VALET_ENDPOINT = "https://valetapi.getpass.me/api/pass-valet/fabric_valet_ticket_details/"
AST_TIMEZONE = timezone(timedelta(hours=3))

# Canonical property names aligning PASS Valet site IDs/titles with Odoo parking_place
VALET_SITE_ID_TO_PROPERTY: Dict[int, str] = {
    85: "Em Sherif Restaurant",
    133: "U walk Valet",
    134: "Ajdan Walk",
    135: "Nakheel Mall Riyadh",
    136: "The View Mall",
    139: "01 - Park Avenue Riyadh",
    140: "Public Valet",
    266: "08 - SALT Al Bahar",
    364: "Jawahrat Jeddah",
    366: "Red Sea Mall",
    367: "Red Sea Mall",
    368: "Red Sea Mall",
    369: "Red Sea Mall",
    430: "Al Shubaily Grand Mall",
}

VALET_TITLE_TO_PROPERTY: Dict[str, str] = {
    "em sherif 02 - ajdan mall dammam": "Em Sherif Restaurant",
    "em sherif restaurant": "Em Sherif Restaurant",
    "01 - u walk riyadh": "U walk Valet",
    "u walk valet": "U walk Valet",
    "02 - ajdan mall dammam- ajdan walk": "Ajdan Walk",
    "ajdan walk": "Ajdan Walk",
    "01 - nakheel mall riyadh": "Nakheel Mall Riyadh",
    "nakheel mall riyadh": "Nakheel Mall Riyadh",
    "the view mall": "The View Mall",
    "01 - park avenue riyadh": "01 - Park Avenue Riyadh",
    "08 - salt al bahar": "08 - SALT Al Bahar",
    "westfield jeddah ( gate 3 )": "Jawahrat Jeddah",
    "westfield jeddah (gate 3)": "Jawahrat Jeddah",
    "jawahrat jeddah": "Jawahrat Jeddah",
    "al-shubaily grand mall": "Al Shubaily Grand Mall",
    "al shubaily grand mall": "Al Shubaily Grand Mall",
    "red sea mall - gate 1": "Red Sea Mall",
    "red sea mall - gate 2": "Red Sea Mall",
    "red sea mall - gate 3": "Red Sea Mall",
    "red sea mall - gate 4": "Red Sea Mall",
    "red sea mall": "Red Sea Mall",
}

EXCLUDED_PROPERTY_MARKERS = (
    "public valet",
    "khobar x",
    "vip",
    "b2b",
    "self-parking",
    "self parking",
)


def _normalize_whitespace(value: object) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split()).strip()


def resolve_valet_property(site_id: object = None, title: object = "") -> str:
    """Resolve canonical property name from valet_site_id or title."""
    try:
        if site_id is not None and str(site_id).strip() != "":
            sid = int(float(site_id))
            if sid in VALET_SITE_ID_TO_PROPERTY:
                return VALET_SITE_ID_TO_PROPERTY[sid]
    except (ValueError, TypeError):
        pass

    clean_title = _normalize_whitespace(title)
    key = clean_title.lower()
    if key in VALET_TITLE_TO_PROPERTY:
        return VALET_TITLE_TO_PROPERTY[key]
    if key.startswith("red sea mall"):
        return "Red Sea Mall"
    return clean_title or "Unknown Property"


def is_excluded_valet_property(property_name: object) -> bool:
    """Return True for Public Valet / Khobar X, VIP, B2B events, and Self-Parking."""
    norm = _normalize_whitespace(property_name).lower()
    return any(marker in norm for marker in EXCLUDED_PROPERTY_MARKERS)


def extract_valet_ticket_id(ticket_sequence: object) -> Optional[int]:
    """Extract numeric PASS Valet ticket_id from PVTP-<id> or -code-<id>- sequences."""
    seq = str(ticket_sequence or "").strip()
    if not seq:
        return None
    m_pvtp = re.search(r"PVTP-(\d+)", seq, re.IGNORECASE)
    if m_pvtp:
        return int(m_pvtp.group(1))
    m_code = re.search(r"-code-(\d+)-", seq, re.IGNORECASE)
    if m_code:
        return int(m_code.group(1))
    return None


class ValetReader:
    """Client for querying PASS Valet ticket details via Basic Auth REST API."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        mock_mode: bool = False,
    ):
        self.endpoint = (
            endpoint
            or os.getenv("VALET_API_ENDPOINT")
            or DEFAULT_VALET_ENDPOINT
        ).strip()
        self.username = (
            username
            or os.getenv("VALET_USERNAME")
            or os.getenv("PAIDPASS_USERNAME")
            or os.getenv("PASS_USERNAME")
            or ""
        ).strip()
        self.password = (
            password
            or os.getenv("VALET_PASSWORD")
            or os.getenv("PAIDPASS_PASSWORD")
            or os.getenv("PASS_PASSWORD")
            or ""
        )
        self.mock_mode = mock_mode or os.getenv("MOCK_VALET", "").lower() in ("true", "1", "yes")
        self.last_fetch_telemetry: Dict[str, Any] = {}

    def is_configured(self) -> bool:
        """Return True if mock mode is enabled or Basic Auth credentials are set."""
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
        max_workers: int = 6,
    ) -> pd.DataFrame:
        """
        Fetch paid PASS Valet tickets for [from_date, to_date] (with ±1d timing buffer
        to accommodate the ~6h offset between PASS Valet timestamps and Odoo invoice_date).
        Excludes unpaid, 0-amount, validated, VIP, B2B, Public Valet/Khobar X, and Self-Parking.
        """
        empty_cols = [
            "Valet_Ticket_ID",
            "Ticket_Number",
            "Date",
            "Payment",
            "Property_Name",
            "Raw_Title",
            "Valet_Site_ID",
            "Payment_Source",
        ]
        telemetry: Dict[str, Any] = {
            "source": "valet",
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "mock_mode": bool(self.mock_mode),
            "query_error": None,
            "raw_count": 0,
        }
        self.last_fetch_telemetry = telemetry

        if self.mock_mode:
            logger.info("ValetReader running in MOCK MODE - generating synthetic Valet tickets.")
            df_mock = self._generate_mock_tickets(from_date, to_date)
            telemetry["raw_count"] = len(df_mock)
            return df_mock

        if not (self.username and self.password):
            telemetry["query_error"] = "Valet credentials missing"
            logger.warning(
                "Valet credentials missing (set VALET_USERNAME / PAIDPASS_USERNAME). Returning empty dataset."
            )
            return pd.DataFrame(columns=empty_cols)

        page_size = min(max(int(limit), 1), 1000)
        today_ast = datetime.now(AST_TIMEZONE).date()
        query_from = f"{(from_date - timedelta(days=1)).isoformat()}T00:00:00"
        query_to = f"{min(today_ast, to_date + timedelta(days=1)).isoformat()}T23:59:59"

        auth = (self.username, self.password)
        session = self._build_session()

        logger.info(
            f"Querying Valet API [{self.endpoint}] for {from_date}..{to_date} "
            f"(query buffer {query_from}..{query_to})..."
        )

        def _fetch_page(offset: int) -> Dict[str, Any]:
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
            all_rows: List[Dict[str, Any]] = list(first_body.get("data") or [])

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
        logger.info(f"Valet API query complete: Retrieved {len(all_rows):,} raw ticket(s).")
        if not all_rows:
            return pd.DataFrame(columns=empty_cols)

        return self._normalize_dataframe(pd.DataFrame(all_rows), from_date, to_date)

    @staticmethod
    def _normalize_dataframe(
        df_raw: pd.DataFrame,
        from_date: date,
        to_date: date,
    ) -> pd.DataFrame:
        empty_cols = [
            "Valet_Ticket_ID",
            "Ticket_Number",
            "Date",
            "Payment",
            "Property_Name",
            "Raw_Title",
            "Valet_Site_ID",
            "Payment_Source",
        ]
        if df_raw.empty:
            return pd.DataFrame(columns=empty_cols)

        work = df_raw.copy()
        work["Valet_Ticket_ID"] = pd.to_numeric(work.get("ticket_id"), errors="coerce")
        work = work[work["Valet_Ticket_ID"].notna()].copy()
        work["Valet_Ticket_ID"] = work["Valet_Ticket_ID"].astype(int)

        pay_status = (
            work.get("ticket_payment_status", pd.Series("", index=work.index))
            .astype(str)
            .str.strip()
            .str.lower()
        )
        is_validated = work.get("is_validated", pd.Series(False, index=work.index)).fillna(False).astype(bool)
        val_rate = pd.to_numeric(work.get("validated_rate", 0.0), errors="coerce").fillna(0.0)
        amount = pd.to_numeric(work.get("amount", 0.0), errors="coerce").fillna(0.0).astype(float)

        # Exclude unpaid, 0-amount, or validated tickets
        keep_mask = (pay_status == "paid") & (amount > 0.0) & (~is_validated) & (val_rate <= 0.0)
        work = work[keep_mask].copy()
        work["Payment"] = amount.loc[work.index]

        # Resolve property & exclude VIP / B2B / Public Valet / Khobar X / Self-Parking
        raw_titles = work.get("title", pd.Series("", index=work.index)).map(_normalize_whitespace)
        site_ids = work.get("valet_site_id", pd.Series(None, index=work.index))
        prop_names = [resolve_valet_property(sid, ttl) for sid, ttl in zip(site_ids, raw_titles)]

        # Use delivered_at_time when present, else checked_in_time
        ts_series = work.get("delivered_at_time", pd.Series(None, index=work.index)).fillna(
            work.get("checked_in_time", pd.Series(None, index=work.index))
        )
        parsed_dt = pd.to_datetime(ts_series, errors="coerce")
        ticket_dates = parsed_dt.dt.date

        df_clean = pd.DataFrame(
            {
                "Valet_Ticket_ID": work["Valet_Ticket_ID"].values,
                "Ticket_Number": [f"PVTP-{tid}" for tid in work["Valet_Ticket_ID"].values],
                "Date": ticket_dates.astype(str).values,
                "Payment": work["Payment"].values,
                "Property_Name": prop_names,
                "Raw_Title": raw_titles.values,
                "Valet_Site_ID": site_ids.values,
                "Payment_Source": work.get("ticket_payment_source", pd.Series("", index=work.index)).fillna("").values,
                "_date_obj": ticket_dates.values,
            }
        )

        # Apply property exclusions and keep rows inside [from_date, to_date]
        excluded_mask = df_clean["Raw_Title"].map(is_excluded_valet_property) | df_clean[
            "Property_Name"
        ].map(is_excluded_valet_property)
        df_clean = df_clean[
            (~excluded_mask)
            & (pd.notna(df_clean["_date_obj"]))
            & (df_clean["_date_obj"] >= from_date)
            & (df_clean["_date_obj"] <= to_date)
        ].drop(columns=["_date_obj"])

        df_clean = df_clean.drop_duplicates(subset=["Valet_Ticket_ID"], keep="last").reset_index(drop=True)
        return df_clean

    @staticmethod
    def _generate_mock_tickets(from_date: date, to_date: date) -> pd.DataFrame:
        rows = []
        curr = from_date
        tid = 153500
        props = [
            (85, "Em Sherif Restaurant", 75.0),
            (133, "U walk Valet", 100.0),
            (364, "Jawahrat Jeddah", 50.0),
            (430, "Al Shubaily Grand Mall", 50.0),
        ]
        while curr <= to_date:
            for i in range(8):
                tid += 1
                sid, pname, amt = props[i % len(props)]
                rows.append(
                    {
                        "Valet_Ticket_ID": tid,
                        "Ticket_Number": f"PVTP-{tid}",
                        "Date": curr.isoformat(),
                        "Payment": amt,
                        "Property_Name": pname,
                        "Raw_Title": pname,
                        "Valet_Site_ID": sid,
                        "Payment_Source": "cash",
                    }
                )
            curr += timedelta(days=1)
        return pd.DataFrame(rows)


def compute_valet_gap(
    df_valet: pd.DataFrame,
    df_odoo_valet: pd.DataFrame,
    date_tolerance_days: int = 1,
    sample_limit: int = 150,
) -> Dict[str, Any]:
    """
    Ticket-by-ticket PASS Valet vs. Odoo Valet reconciliation per Property & Day.

    Classifies discrepancies into:
      - missing: paid in PASS Valet, no Odoo invoice
      - duplicate: 2+ Odoo invoices for the same Valet ticket
      - wrong_amount: matched ticket, amount differs by >= 0.01 SAR
      - wrong_day: matched ticket, date differs by > date_tolerance_days (~6h timing buffer)
      - extra_in_odoo: Odoo Valet invoice with no matching paid PASS Valet ticket
    """
    pass_df = df_valet.copy() if df_valet is not None else pd.DataFrame()
    odoo_df = df_odoo_valet.copy() if df_odoo_valet is not None else pd.DataFrame()

    if not odoo_df.empty:
        odoo_df["Valet_Ticket_ID"] = odoo_df["Ticket_Number"].map(extract_valet_ticket_id)
        odoo_df["Property_Name"] = odoo_df.get("Mall_Name", pd.Series("", index=odoo_df.index)).map(
            lambda v: resolve_valet_property(title=v)
        )
        # Apply same property exclusions on Odoo side (e.g. Public Valet / Khobar X / VIP / B2B)
        excl_od = odoo_df["Property_Name"].map(is_excluded_valet_property)
        odoo_df = odoo_df[~excl_od].copy()
        odoo_df["Payment"] = pd.to_numeric(odoo_df.get("Payment", 0.0), errors="coerce").fillna(0.0)
        odoo_df["Date"] = odoo_df.get("Date", "").astype(str).str.slice(0, 10)
    else:
        odoo_df = pd.DataFrame(
            columns=["Ticket_Number", "Date", "Payment", "Invoice_Number", "Mall_Name", "Valet_Ticket_ID", "Property_Name"]
        )

    if pass_df.empty:
        pass_df = pd.DataFrame(
            columns=["Valet_Ticket_ID", "Ticket_Number", "Date", "Payment", "Property_Name"]
        )
    else:
        pass_df["Valet_Ticket_ID"] = pd.to_numeric(pass_df["Valet_Ticket_ID"], errors="coerce")
        pass_df = pass_df[pass_df["Valet_Ticket_ID"].notna()].copy()
        pass_df["Valet_Ticket_ID"] = pass_df["Valet_Ticket_ID"].astype(int)
        pass_df["Payment"] = pd.to_numeric(pass_df["Payment"], errors="coerce").fillna(0.0)
        pass_df["Date"] = pass_df["Date"].astype(str).str.slice(0, 10)

    # Index PASS tickets by Valet_Ticket_ID
    pass_by_id: Dict[int, Dict[str, Any]] = {
        int(r["Valet_Ticket_ID"]): r for r in pass_df.to_dict(orient="records")
    }

    # Group Odoo invoices by Valet_Ticket_ID (track unparsed separately as extra_in_odoo)
    odoo_by_id: Dict[int, List[Dict[str, Any]]] = {}
    unparsed_odoo: List[Dict[str, Any]] = []
    for r in odoo_df.to_dict(orient="records"):
        vid = r.get("Valet_Ticket_ID")
        if vid is None or pd.isna(vid):
            unparsed_odoo.append(r)
        else:
            odoo_by_id.setdefault(int(vid), []).append(r)

    gap_records: List[Dict[str, Any]] = []
    prop_stats: Dict[str, Dict[str, Any]] = {}
    matched_count = 0

    def _ensure_prop(pname: str) -> Dict[str, Any]:
        if pname not in prop_stats:
            prop_stats[pname] = {
                "property_name": pname,
                "pass_tickets": 0,
                "pass_revenue": 0.0,
                "odoo_invoices": 0,
                "odoo_revenue": 0.0,
                "matched": 0,
                "missing": 0,
                "missing_amount": 0.0,
                "duplicate": 0,
                "duplicate_amount": 0.0,
                "wrong_amount": 0,
                "wrong_amount_diff": 0.0,
                "wrong_day": 0,
                "extra_in_odoo": 0,
                "extra_in_odoo_amount": 0.0,
            }
        return prop_stats[pname]

    # Tally PASS totals by property
    for r in pass_by_id.values():
        st = _ensure_prop(str(r.get("Property_Name") or "Unknown Property"))
        st["pass_tickets"] += 1
        st["pass_revenue"] += float(r.get("Payment") or 0.0)

    # Tally Odoo totals by property
    for r in odoo_df.to_dict(orient="records"):
        st = _ensure_prop(str(r.get("Property_Name") or "Unknown Property"))
        st["odoo_invoices"] += 1
        st["odoo_revenue"] += float(r.get("Payment") or 0.0)

    def _parse_d(d_str: str) -> Optional[date]:
        try:
            return date.fromisoformat(str(d_str)[:10])
        except Exception:
            return None

    # 1. Evaluate every PASS ticket against Odoo
    for vid, p_row in pass_by_id.items():
        pname = str(p_row.get("Property_Name") or "Unknown Property")
        st = _ensure_prop(pname)
        p_amt = float(p_row.get("Payment") or 0.0)
        p_date = str(p_row.get("Date") or "")
        od_list = odoo_by_id.get(vid, [])

        if not od_list:
            st["missing"] += 1
            st["missing_amount"] += p_amt
            gap_records.append(
                {
                    "gap_type": "missing",
                    "property_name": pname,
                    "ticket_id": vid,
                    "ticket_sequence": f"PVTP-{vid}",
                    "pass_date": p_date,
                    "odoo_date": "",
                    "pass_amount": round(p_amt, 2),
                    "odoo_amount": 0.0,
                    "invoice_number": "",
                    "detail": "Paid in PASS Valet, missing in Odoo",
                }
            )
            continue

        # Flag duplicate Odoo invoices beyond the first
        if len(od_list) > 1:
            for extra_od in od_list[1:]:
                ex_amt = float(extra_od.get("Payment") or 0.0)
                st["duplicate"] += 1
                st["duplicate_amount"] += ex_amt
                gap_records.append(
                    {
                        "gap_type": "duplicate",
                        "property_name": pname,
                        "ticket_id": vid,
                        "ticket_sequence": str(extra_od.get("Ticket_Number") or f"PVTP-{vid}"),
                        "pass_date": p_date,
                        "odoo_date": str(extra_od.get("Date") or ""),
                        "pass_amount": round(p_amt, 2),
                        "odoo_amount": round(ex_amt, 2),
                        "invoice_number": str(extra_od.get("Invoice_Number") or ""),
                        "detail": f"Duplicate Odoo invoice ({len(od_list)} total for ticket)",
                    }
                )

        primary = od_list[0]
        o_amt = float(primary.get("Payment") or 0.0)
        o_date = str(primary.get("Date") or "")
        o_inv = str(primary.get("Invoice_Number") or "")
        o_seq = str(primary.get("Ticket_Number") or f"PVTP-{vid}")

        amt_diff = round(o_amt - p_amt, 2)
        d_pass = _parse_d(p_date)
        d_odoo = _parse_d(o_date)
        day_diff = abs((d_odoo - d_pass).days) if (d_pass and d_odoo) else 0

        if abs(amt_diff) >= 0.01:
            st["wrong_amount"] += 1
            st["wrong_amount_diff"] += amt_diff
            gap_records.append(
                {
                    "gap_type": "wrong_amount",
                    "property_name": pname,
                    "ticket_id": vid,
                    "ticket_sequence": o_seq,
                    "pass_date": p_date,
                    "odoo_date": o_date,
                    "pass_amount": round(p_amt, 2),
                    "odoo_amount": round(o_amt, 2),
                    "invoice_number": o_inv,
                    "detail": f"Amount mismatch (PASS {p_amt:.2f} vs Odoo {o_amt:.2f})",
                }
            )
        elif day_diff > date_tolerance_days:
            st["wrong_day"] += 1
            gap_records.append(
                {
                    "gap_type": "wrong_day",
                    "property_name": pname,
                    "ticket_id": vid,
                    "ticket_sequence": o_seq,
                    "pass_date": p_date,
                    "odoo_date": o_date,
                    "pass_amount": round(p_amt, 2),
                    "odoo_amount": round(o_amt, 2),
                    "invoice_number": o_inv,
                    "detail": f"Date offset {day_diff}d (> ±{date_tolerance_days}d tolerance)",
                }
            )
        else:
            st["matched"] += 1
            matched_count += 1

    # 2. Extra in Odoo (Odoo tickets not in PASS Valet)
    for vid, od_list in odoo_by_id.items():
        if vid in pass_by_id:
            continue
        for od in od_list:
            pname = str(od.get("Property_Name") or "Unknown Property")
            st = _ensure_prop(pname)
            o_amt = float(od.get("Payment") or 0.0)
            st["extra_in_odoo"] += 1
            st["extra_in_odoo_amount"] += o_amt
            gap_records.append(
                {
                    "gap_type": "extra_in_odoo",
                    "property_name": pname,
                    "ticket_id": vid,
                    "ticket_sequence": str(od.get("Ticket_Number") or f"PVTP-{vid}"),
                    "pass_date": "",
                    "odoo_date": str(od.get("Date") or ""),
                    "pass_amount": 0.0,
                    "odoo_amount": round(o_amt, 2),
                    "invoice_number": str(od.get("Invoice_Number") or ""),
                    "detail": "In Odoo Valet, not found in paid PASS Valet",
                }
            )

    for od in unparsed_odoo:
        pname = str(od.get("Property_Name") or "Unknown Property")
        st = _ensure_prop(pname)
        o_amt = float(od.get("Payment") or 0.0)
        st["extra_in_odoo"] += 1
        st["extra_in_odoo_amount"] += o_amt
        gap_records.append(
            {
                "gap_type": "extra_in_odoo",
                "property_name": pname,
                "ticket_id": None,
                "ticket_sequence": str(od.get("Ticket_Number") or ""),
                "pass_date": "",
                "odoo_date": str(od.get("Date") or ""),
                "pass_amount": 0.0,
                "odoo_amount": round(o_amt, 2),
                "invoice_number": str(od.get("Invoice_Number") or ""),
                "detail": "Unrecognized sequence in Odoo Valet",
            }
        )

    # Finalize property rows
    by_property: List[Dict[str, Any]] = []
    for pname in sorted(prop_stats.keys()):
        st = prop_stats[pname]
        gap_total = st["missing"] + st["duplicate"] + st["wrong_amount"] + st["wrong_day"] + st["extra_in_odoo"]
        st["pass_revenue"] = round(st["pass_revenue"], 2)
        st["odoo_revenue"] = round(st["odoo_revenue"], 2)
        st["missing_amount"] = round(st["missing_amount"], 2)
        st["duplicate_amount"] = round(st["duplicate_amount"], 2)
        st["wrong_amount_diff"] = round(st["wrong_amount_diff"], 2)
        st["extra_in_odoo_amount"] = round(st["extra_in_odoo_amount"], 2)
        st["net_diff"] = st["pass_tickets"] - st["odoo_invoices"]
        st["gap_total"] = gap_total
        st["is_total"] = False
        st["status"] = "MATCH" if gap_total == 0 else f"GAP ({gap_total})"
        by_property.append(st)

    tot_pass = sum(r["pass_tickets"] for r in by_property)
    tot_odoo = sum(r["odoo_invoices"] for r in by_property)
    tot_missing = sum(r["missing"] for r in by_property)
    tot_dup = sum(r["duplicate"] for r in by_property)
    tot_wamt = sum(r["wrong_amount"] for r in by_property)
    tot_wday = sum(r["wrong_day"] for r in by_property)
    tot_extra = sum(r["extra_in_odoo"] for r in by_property)
    tot_gap = tot_missing + tot_dup + tot_wamt + tot_wday + tot_extra

    by_property.append(
        {
            "property_name": "Total (All Properties)",
            "pass_tickets": tot_pass,
            "pass_revenue": round(sum(r["pass_revenue"] for r in by_property), 2),
            "odoo_invoices": tot_odoo,
            "odoo_revenue": round(sum(r["odoo_revenue"] for r in by_property), 2),
            "matched": matched_count,
            "missing": tot_missing,
            "missing_amount": round(sum(r["missing_amount"] for r in by_property), 2),
            "duplicate": tot_dup,
            "duplicate_amount": round(sum(r["duplicate_amount"] for r in by_property), 2),
            "wrong_amount": tot_wamt,
            "wrong_amount_diff": round(sum(r["wrong_amount_diff"] for r in by_property), 2),
            "wrong_day": tot_wday,
            "extra_in_odoo": tot_extra,
            "extra_in_odoo_amount": round(sum(r["extra_in_odoo_amount"] for r in by_property), 2),
            "net_diff": tot_pass - tot_odoo,
            "gap_total": tot_gap,
            "is_total": True,
            "status": "MATCH" if tot_gap == 0 else f"GAP ({tot_gap})",
        }
    )

    parity_pct = round((matched_count / tot_pass * 100.0) if tot_pass > 0 else 100.0, 1)

    return {
        "title": "PASS Valet vs. Live Odoo ERP (Ticket-by-Ticket Gap)",
        "summary": {
            "pass_tickets": tot_pass,
            "pass_revenue": round(sum(r["pass_revenue"] for r in by_property if not r["is_total"]), 2),
            "odoo_invoices": tot_odoo,
            "odoo_revenue": round(sum(r["odoo_revenue"] for r in by_property if not r["is_total"]), 2),
            "matched_count": matched_count,
            "missing_count": tot_missing,
            "missing_amount": round(sum(r["missing_amount"] for r in by_property if not r["is_total"]), 2),
            "duplicate_count": tot_dup,
            "wrong_amount_count": tot_wamt,
            "wrong_day_count": tot_wday,
            "extra_in_odoo_count": tot_extra,
            "total_gap_tickets": tot_gap,
            "parity_percentage": parity_pct,
        },
        "by_property": by_property,
        "gap_tickets_count": len(gap_records),
        "gap_tickets_sample": gap_records[:sample_limit],
    }
