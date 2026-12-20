"""
odoo_reader.py - Client for Makan Odoo Azure Function API.

Provides:
  1. Full paginated fetching of posted & paid invoices from /api/invoices.
  2. Date-range extraction with automatic 1,000-record batch chunking.
  3. Daily revenue and ticket count aggregation.
  4. Local mock mode for offline testing and verification.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
import pandas as pd
import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("odoo_reader")

DEFAULT_ODOO_API_ENDPOINT = "https://makan-odoo-fabric-api-2026.azurewebsites.net/api/invoices"
DEFAULT_ODOO_FUNCTION_KEY = os.getenv("ODOO_FUNCTION_KEY", "") or os.getenv("ODOO_API_KEY_HEADER", "")

# SKIDATA Ticket Sequence characters [10:14] encode the exact facility ID
FACILITY_CODE_TO_MALL = {
    "5024": "01 - The View Mall Riyadh",
    "5029": "02 - Nakheel Mall Dammam",
    "5027": "03 - Arab Mall Jeddah",
    "5028": "06 - Al Noor Mall Madinah",
}

PASS_PREFIX_TO_MALL = {
    "KALH": "Al-Hamra-KSA",
    "OLA": "Olaya",
    "ASM": "03 - Salam Mall Jeddah",
}


def resolve_mall_from_ticket_sequence(ticket_sequence: object) -> str:
    """Resolves canonical Mall Name from a SKIDATA or PaidPass ticket_sequence."""
    seq = str(ticket_sequence or "").strip()
    if len(seq) >= 14:
        fac = seq[10:14]
        if fac in FACILITY_CODE_TO_MALL:
            return FACILITY_CODE_TO_MALL[fac]
    for code, mall_name in FACILITY_CODE_TO_MALL.items():
        if f"10{code}" in seq:
            return mall_name
    upper_seq = seq.upper()
    for prefix, mall_name in PASS_PREFIX_TO_MALL.items():
        if upper_seq.startswith(prefix):
            return mall_name
    return "Unknown Mall"


class OdooReader:
    """Client for querying live Odoo invoices via the Azure Function API."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        api_key: Optional[str] = None,
        mock_mode: bool = False,
    ):
        self.endpoint = (
            endpoint
            or os.getenv("ODOO_API_ENDPOINT")
            or os.getenv("AZURE_ODOO_API_URL")
            or DEFAULT_ODOO_API_ENDPOINT
        )
        self.api_key = (
            api_key
            or os.getenv("ODOO_FUNCTION_KEY")
            or os.getenv("ODOO_API_KEY_HEADER")
            or os.getenv("AZURE_FUNCTION_KEY")
            or os.getenv("AZURE_API_KEY")
            or DEFAULT_ODOO_FUNCTION_KEY
        )
        self.mock_mode = mock_mode or os.getenv("MOCK_ODOO", "").lower() in ("true", "1", "yes")
        self.last_fetch_telemetry: Dict[str, object] = {}

    def fetch_invoices_for_date_range(
        self,
        from_date: date,
        to_date: date,
        limit: int = 2000,
        source: str = "skidata",
        service: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Fetches all posted and paid invoices between from_date and to_date.
        Uses day-by-day chunking and offset pagination (matching download_odoo_invoices.py)
        with retry backoff for transient gateway errors.

        When source="pass", `service` defaults to "paid_parking" (supported: "paid_parking", "valet").
        """
        source_norm = (source or "skidata").strip().lower()
        service_norm = (service or ("paid_parking" if source_norm == "pass" else "")).strip().lower() or None

        telemetry: Dict[str, object] = {
            "source": source_norm,
            "service": service_norm,
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "mock_mode": bool(self.mock_mode),
            "missing_api_key": False,
            "failed_dates": [],
            "http_errors": {},
            "raw_count": 0,
            "dropped_invalid_sequences": 0,
            "unposted_count": 0,
            "unpaid_count": 0,
            "unknown_mall_count": 0,
        }
        self.last_fetch_telemetry = telemetry

        if self.mock_mode:
            logger.info(
                f"OdooReader running in MOCK MODE (source={source_norm}, service={service_norm}) - generating synthetic data."
            )
            df_mock = self._generate_mock_invoices(from_date, to_date, source=source_norm, service=service_norm)
            telemetry["raw_count"] = len(df_mock)
            return df_mock

        if not self.api_key:
            telemetry["missing_api_key"] = True
            logger.error(
                "Odoo Azure Function key missing! Add ODOO_FUNCTION_KEY (or ODOO_API_KEY_HEADER) in GitHub Secrets / .env."
            )

        headers = {"x-functions-key": self.api_key}
        all_invoices = []

        logger.info(
            f"Querying Odoo API [{self.endpoint}] (source={source_norm}"
            + (f", service={service_norm}" if service_norm else "")
            + f") day-by-day for date range: {from_date} to {to_date}..."
        )

        curr_date = from_date
        while curr_date <= to_date:
            date_str = curr_date.isoformat()
            offset = 0
            day_items = []

            while True:
                params = {
                    "source": source_norm,
                    "from_date": date_str,
                    "to_date": date_str,
                    "limit": limit,
                    "offset": offset,
                }
                if service_norm:
                    params["service"] = service_norm
                resp = None
                last_exc = None
                for attempt in range(1, 4):
                    try:
                        resp = requests.get(self.endpoint, headers=headers, params=params, timeout=45)
                        if resp.status_code in (500, 502, 503, 504) and attempt < 3:
                            wait_s = 2 * attempt
                            logger.warning(
                                f"Odoo API transient HTTP {resp.status_code} for {date_str} at offset {offset} "
                                f"(attempt {attempt}/3). Retrying in {wait_s}s..."
                            )
                            time.sleep(wait_s)
                            continue
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempt < 3:
                            wait_s = 2 * attempt
                            logger.warning(
                                f"Odoo API request error for {date_str} at offset {offset} (attempt {attempt}/3): {exc}. "
                                f"Retrying in {wait_s}s..."
                            )
                            time.sleep(wait_s)
                        else:
                            logger.error(
                                f"Error querying Odoo API for {date_str} at offset {offset} after 3 attempts: {exc}"
                            )

                if resp is None:
                    if date_str not in telemetry["failed_dates"]:  # type: ignore[operator]
                        telemetry["failed_dates"].append(date_str)  # type: ignore[attr-defined]
                    telemetry["http_errors"][date_str] = str(last_exc or "Connection failure")  # type: ignore[index]
                    if last_exc:
                        logger.error(f"Aborting Odoo fetch for {date_str} due to connection failure: {last_exc}")
                    break

                if resp.status_code != 200:
                    if date_str not in telemetry["failed_dates"]:  # type: ignore[operator]
                        telemetry["failed_dates"].append(date_str)  # type: ignore[attr-defined]
                    telemetry["http_errors"][date_str] = f"HTTP {resp.status_code}: {str(resp.text)[:200]}"  # type: ignore[index]
                    logger.error(
                        f"Odoo API request failed for {date_str} (HTTP {resp.status_code}): {resp.text}"
                    )
                    break

                body = resp.json()
                items = body.get("data", [])
                day_items.extend(items)

                if not body.get("has_more", False) or len(items) == 0:
                    break
                offset += len(items)

            all_invoices.extend(day_items)
            curr_date += timedelta(days=1)

        telemetry["raw_count"] = len(all_invoices)
        logger.info(f"Odoo API query complete: Retrieved {len(all_invoices):,} total invoice(s).")

        if not all_invoices:
            return pd.DataFrame(
                columns=[
                    "Ticket_Number",
                    "Date",
                    "Invoice_Number",
                    "Payment",
                    "State",
                    "Payment_State",
                    "In_Time",
                    "Out_Time",
                    "Plate_Number",
                    "Mall_Name",
                ]
            )

        df = pd.DataFrame(all_invoices)

        # Standardize columns to match reconciliation schema
        df_clean = pd.DataFrame()
        df_clean["Ticket_Number"] = (
            df.get("ticket_sequence", pd.Series(dtype=str)).astype(str).str.strip()
        )
        df_clean["Date"] = pd.to_datetime(
            df.get("invoice_date", pd.Series(dtype=str)), errors="coerce"
        ).dt.date.astype(str)
        df_clean["Invoice_Number"] = df.get("invoice_number", pd.Series(dtype=str)).astype(str)
        df_clean["Payment"] = pd.to_numeric(df.get("amount_total", 0.0), errors="coerce").fillna(
            0.0
        ).astype(float)
        df_clean["State"] = df.get("state", "posted")
        df_clean["Payment_State"] = df.get("payment_state", "paid")
        df_clean["In_Time"] = df.get("in_time", "")
        df_clean["Out_Time"] = df.get("out_time", "")
        df_clean["Plate_Number"] = df.get("plate_number", "")
        raw_place = df.get("parking_place", pd.Series("", index=df.index)).fillna("").astype(str).str.strip()
        fallback_mall = df_clean["Ticket_Number"].map(resolve_mall_from_ticket_sequence)
        if source_norm == "skidata":
            df_clean["Mall_Name"] = fallback_mall
        else:
            valid_place = ~raw_place.isin(["", "False", "false", "None", "nan"])
            df_clean["Mall_Name"] = raw_place.where(valid_place, fallback_mall)

        # Track and filter out empty, 'False', or 'None' ticket sequences
        invalid_mask = df_clean["Ticket_Number"].isin(["", "False", "None", "nan", "0"])
        telemetry["dropped_invalid_sequences"] = int(invalid_mask.sum())
        df_clean = df_clean[~invalid_mask].reset_index(drop=True)

        if not df_clean.empty:
            st_norm = df_clean["State"].astype(str).str.strip().str.lower()
            ps_norm = df_clean["Payment_State"].astype(str).str.strip().str.lower()
            telemetry["unposted_count"] = int((st_norm != "posted").sum())
            telemetry["unpaid_count"] = int((~ps_norm.isin(["paid", "in_payment"])).sum())
            telemetry["unknown_mall_count"] = int(
                df_clean["Mall_Name"].isin(["Unknown Mall", "Unknown", ""]).sum()
            )
        return df_clean

    def get_daily_revenue_summary(
        self,
        from_date: date,
        to_date: date,
        source: str = "skidata",
        service: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Aggregates Odoo invoices by Date into daily ticket counts and revenue.
        Returns DataFrame with columns: ['Date', 'Odoo_Tickets', 'Odoo_Revenue']
        """
        df_invoices = self.fetch_invoices_for_date_range(
            from_date, to_date, source=source, service=service
        )
        if df_invoices.empty:
            return pd.DataFrame(columns=["Date", "Odoo_Tickets", "Odoo_Revenue"])

        grouped = (
            df_invoices.groupby("Date")
            .agg(
                Odoo_Tickets=("Ticket_Number", "nunique"),
                Odoo_Revenue=("Payment", "sum"),
            )
            .reset_index()
        )
        grouped["Odoo_Tickets"] = grouped["Odoo_Tickets"].astype(int)
        grouped["Odoo_Revenue"] = grouped["Odoo_Revenue"].astype(float)
        return grouped

    def _generate_mock_invoices(
        self,
        from_date: date,
        to_date: date,
        source: str = "skidata",
        service: Optional[str] = None,
    ) -> pd.DataFrame:
        """Generates realistic mock invoice data for offline test mode."""
        rows = []
        curr = from_date
        if (source or "skidata").lower() == "pass":
            if (service or "").lower() == "valet":
                tid_counter = 153500
                valet_props = [
                    ("Em Sherif Restaurant", 75.0),
                    ("U walk Valet", 100.0),
                    ("Jawahrat Jeddah", 50.0),
                    ("Al Shubaily Grand Mall", 50.0),
                ]
                while curr <= to_date:
                    for i in range(8):
                        tid_counter += 1
                        mall_name, amount = valet_props[i % len(valet_props)]
                        rows.append(
                            {
                                "Ticket_Number": f"PVTP-{tid_counter}",
                                "Date": curr.isoformat(),
                                "Invoice_Number": f"C-INV/2026/{tid_counter:07d}",
                                "Payment": amount,
                                "State": "posted",
                                "Payment_State": "paid",
                                "In_Time": f"{curr} 10:00:00",
                                "Out_Time": f"{curr} 11:30:00",
                                "Plate_Number": f"VAL {100 + i}",
                                "Mall_Name": mall_name,
                            }
                        )
                    curr += timedelta(days=1)
                return pd.DataFrame(rows)

            tkt_counter = 3700000
            locations = [
                ("KALHG986", "Al-Hamra-KSA"),
                ("OLAG987", "Olaya"),
                ("ASMG1217", "03 - Salam Mall Jeddah"),
            ]
            while curr <= to_date:
                for i in range(15):
                    tkt_counter += 1
                    prefix, mall_name = locations[i % len(locations)]
                    seq = f"{prefix}-{tkt_counter}"
                    amount = 10.0 if (i % 3 != 0) else 20.0
                    rows.append(
                        {
                            "Ticket_Number": seq,
                            "Date": curr.isoformat(),
                            "Invoice_Number": f"C-INV/2026/{tkt_counter:07d}",
                            "Payment": amount,
                            "State": "posted",
                            "Payment_State": "paid",
                            "In_Time": f"{curr} 10:00:00",
                            "Out_Time": f"{curr} 11:30:00",
                            "Plate_Number": f"ABC {100 + i}",
                            "Mall_Name": mall_name,
                        }
                    )
                curr += timedelta(days=1)
            return pd.DataFrame(rows)

        tkt_counter = 100000
        fac_codes = list(FACILITY_CODE_TO_MALL.keys())

        while curr <= to_date:
            # 50 tickets per day distributed across all 4 malls for mock
            for i in range(50):
                tkt_counter += 1
                fac = fac_codes[i % len(fac_codes)]
                mall_name = FACILITY_CODE_TO_MALL[fac]
                seq = f"3081198410{fac}77{tkt_counter:08d}"
                amount = 10.0 if (i % 3 != 0) else 20.0
                rows.append(
                    {
                        "Ticket_Number": seq,
                        "Date": curr.isoformat(),
                        "Invoice_Number": f"C-INV/2026/{tkt_counter:07d}",
                        "Payment": amount,
                        "State": "posted",
                        "Payment_State": "paid",
                        "In_Time": f"{curr} 10:00:00",
                        "Out_Time": f"{curr} 12:30:00",
                        "Plate_Number": f"{i}ABC",
                        "Mall_Name": mall_name,
                    }
                )
            curr += timedelta(days=1)

        return pd.DataFrame(rows)
