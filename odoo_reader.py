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
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
import pandas as pd
import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("odoo_reader")

DEFAULT_ODOO_API_ENDPOINT = "https://makan-odoo-fabric-api-2026.azurewebsites.net/api/invoices"
DEFAULT_ODOO_API_KEY = os.getenv("ODOO_API_KEY_HEADER", "")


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
            or os.getenv("ODOO_API_KEY_HEADER")
            or os.getenv("AZURE_API_KEY")
            or DEFAULT_ODOO_API_KEY
        )
        self.mock_mode = mock_mode or os.getenv("MOCK_ODOO", "").lower() in ("true", "1", "yes")

    def fetch_invoices_for_date_range(
        self, from_date: date, to_date: date, limit: int = 1000
    ) -> pd.DataFrame:
        """
        Fetches all posted and paid invoices between from_date and to_date.
        Automatically handles pagination using offset until all records are retrieved.
        """
        if self.mock_mode:
            logger.info("OdooReader running in MOCK MODE - generating synthetic Odoo invoice data.")
            return self._generate_mock_invoices(from_date, to_date)

        headers = {"x-functions-key": self.api_key}
        all_invoices = []
        offset = 0

        logger.info(
            f"Querying Odoo API [{self.endpoint}] for date range: {from_date} to {to_date}..."
        )

        # Loop through pages
        while True:
            params = {
                "source": "skidata",
                "from_date": from_date.isoformat(),
                "to_date": to_date.isoformat(),
                "limit": limit,
                "offset": offset,
            }
            try:
                resp = requests.get(self.endpoint, headers=headers, params=params, timeout=45)
                if resp.status_code != 200:
                    logger.error(
                        f"Odoo API request failed (HTTP {resp.status_code}): {resp.text}"
                    )
                    break

                body = resp.json()
                items = body.get("data", [])
                all_invoices.extend(items)

                has_more = body.get("has_more", False)
                if not has_more or len(items) < limit:
                    break
                offset += limit
            except Exception as exc:
                logger.error(f"Error querying Odoo API at offset {offset}: {exc}")
                break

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
        df_clean["Mall_Name"] = "All Malls"

        # Filter out empty, 'False', or 'None' ticket sequences
        df_clean = df_clean[
            ~df_clean["Ticket_Number"].isin(["", "False", "None", "nan", "0"])
        ].reset_index(drop=True)
        return df_clean

    def get_daily_revenue_summary(self, from_date: date, to_date: date) -> pd.DataFrame:
        """
        Aggregates Odoo invoices by Date into daily ticket counts and revenue.
        Returns DataFrame with columns: ['Date', 'Odoo_Tickets', 'Odoo_Revenue']
        """
        df_invoices = self.fetch_invoices_for_date_range(from_date, to_date)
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

    def _generate_mock_invoices(self, from_date: date, to_date: date) -> pd.DataFrame:
        """Generates realistic mock invoice data for offline test mode."""
        rows = []
        curr = from_date
        tkt_counter = 100000

        while curr <= to_date:
            # 50 tickets per day for mock
            for i in range(50):
                tkt_counter += 1
                seq = f"308119841050277{tkt_counter:08d}"
                amount = 10.0 if (i % 3 != 0) else 20.0
                rows.append(
                    {
                        "Ticket_Number": seq,
                        "Date": curr,
                        "Invoice_Number": f"C-INV/2026/{tkt_counter:07d}",
                        "Payment": amount,
                        "State": "posted",
                        "Payment_State": "paid",
                        "In_Time": f"{curr} 10:00:00",
                        "Out_Time": f"{curr} 12:30:00",
                        "Plate_Number": f"{i}ABC",
                        "Mall_Name": "All Malls",
                    }
                )
            curr += timedelta(days=1)

        return pd.DataFrame(rows)
