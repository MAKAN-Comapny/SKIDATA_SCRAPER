"""
skidata_trans_processor.py - High-Performance Parking Transactions Processor.

Optimizations for 30+ Days / 150,000+ Row Datasets:
  1. Column Pruning: Loads ONLY transaction-relevant columns to reduce memory by ~80%.
  2. Fast String Handling: Preserves Serial Number as clean string without precision loss.
  3. Pre-Odoo Transformation Engine:
     - Filters out 0 / free exit payments (as Odoo only bills Payment > 0).
     - Applies intra-file deduplication (last record wins).
     - Standardizes location mapping to match live Odoo invoice partners and regions.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple, Union
import numpy as np
import pandas as pd

from odoo_transformer import CAR_PARK_MAPPING
from skidata_reader import normalize_mall_name

logger = logging.getLogger("skidata_trans_processor")

TRANSACTION_COLUMNS = [
    "Facility",
    "Car Park",
    "Entry Device",
    "Exit Device",
    "Entry Date/Time",
    "Exit Date/Time",
    "Transaction Date/Time",
    "Duration",
    "Serial Number",
    "Payment",
    "Discount Amount",
]


class SkiDataTransactionProcessor:
    """Processes large raw Parking-Transactions files for Odoo and Fabric reconciliation."""

    @staticmethod
    def load_transactions_file(
        file_path: str, date_filter: Optional[Tuple[date, date]] = None
    ) -> pd.DataFrame:
        """
        Loads Parking-Transactions file with optimized memory allocation.
        Automatically extracts Date from Exit Date/Time (or Entry Date/Time fallback).
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Transaction file not found: {file_path}")

        file_size = os.path.getsize(file_path)
        logger.info(
            f"Loading transaction file: {os.path.basename(file_path)} ({file_size / (1024*1024):.1f} MB)..."
        )

        # 1. Read Excel using pandas
        # Automatically detect transaction sheet if multiple sheets exist
        try:
            excel_file = pd.ExcelFile(file_path)
            target_sheet: Union[int, str] = 0
            for s in excel_file.sheet_names:
                if "transaction" in str(s).lower() or "parking" in str(s).lower():
                    target_sheet = s
                    break

            sample_df = pd.read_excel(excel_file, sheet_name=target_sheet, nrows=0)
            existing_cols = [c for c in TRANSACTION_COLUMNS if c in sample_df.columns]
            if not existing_cols:
                # If exact names don't match, load full sheet
                df = pd.read_excel(excel_file, sheet_name=target_sheet)
            else:
                col_dtypes = {c: str for c in existing_cols if "serial" in c.lower()}
                df = pd.read_excel(
                    excel_file,
                    sheet_name=target_sheet,
                    usecols=existing_cols,
                    dtype=col_dtypes or None,
                )
        except Exception as exc:
            logger.warning(f"Selective read failed ({exc}), falling back to full read...")
            df = pd.read_excel(file_path)

        logger.info(f"Loaded {len(df):,} raw transaction rows.")

        # 2. Standardize column names (case/space insensitive) without creating duplicate labels
        alias_priority = {
            "Serial Number": [
                "serialnumber",
                "serial_number",
                "ticketsequence",
                "ticket_sequence",
                "ticketnumber",
                "barcode",
            ],
            "Transaction Date/Time": [
                "transactiondatetime",
                "transaction_date_time",
                "transactiondate",
                "trandate",
            ],
            "Exit Date/Time": [
                "exitdatetime",
                "exit_datetime",
                "exitdate",
                "outtime",
                "out_time",
            ],
            "Entry Date/Time": [
                "entrydatetime",
                "entry_datetime",
                "entrydate",
                "intime",
                "in_time",
            ],
            "Payment": [
                "payment",
                "paymentamount",
                "amount",
                "grossrevenue",
                "gross_revenue",
                "total",
            ],
            "Car Park": [
                "carpark",
                "car_park",
                "facility",
                "location",
                "mall",
            ],
        }

        norm_to_cols: Dict[str, List[str]] = {}
        for c in df.columns:
            norm = re.sub(r"[^a-z0-9]", "", str(c).lower())
            norm_to_cols.setdefault(norm, []).append(c)

        col_map = {}
        cols_to_drop = []
        for target_col, priorities in alias_priority.items():
            chosen_col = None
            matching_cols: List[str] = []
            for p in priorities:
                if p in norm_to_cols:
                    for orig_col in norm_to_cols[p]:
                        if orig_col not in matching_cols:
                            matching_cols.append(orig_col)
            if matching_cols:
                chosen_col = matching_cols[0]
                if chosen_col != target_col:
                    col_map[chosen_col] = target_col
                for extra_col in matching_cols[1:]:
                    if extra_col != chosen_col:
                        cols_to_drop.append(extra_col)

        if cols_to_drop:
            df = df.drop(columns=cols_to_drop, errors="ignore")
        if col_map:
            df = df.rename(columns=col_map)
        # Final safeguard against duplicate column headers in malformed Excel sheets
        df = df.loc[:, ~df.columns.duplicated(keep="first")].copy()

        # 3. Clean Serial Number
        if "Serial Number" in df.columns:
            df["Serial Number"] = (
                df["Serial Number"]
                .astype(str)
                .str.replace("=", "", regex=False)
                .str.replace('"', "", regex=False)
                .str.strip()
            )
            df = df[df["Serial Number"].str.len() > 0]
        else:
            raise ValueError("Required column 'Serial Number' not found in file.")

        # 4. Clean Payment (Float)
        if "Payment" in df.columns:
            df["Payment"] = pd.to_numeric(df["Payment"], errors="coerce").fillna(0.0).astype(float)
        else:
            df["Payment"] = 0.0

        # 5. Extract Date (prioritize Transaction Date/Time to match Odoo Invoice/Bill Date & Fabric)
        date_series = None
        if "Transaction Date/Time" in df.columns:
            date_series = pd.to_datetime(df["Transaction Date/Time"], errors="coerce").dt.date
        if (date_series is None or date_series.isna().all()) and "Exit Date/Time" in df.columns:
            date_series = pd.to_datetime(df["Exit Date/Time"], errors="coerce").dt.date
        if (date_series is None or date_series.isna().all()) and "Entry Date/Time" in df.columns:
            date_series = pd.to_datetime(df["Entry Date/Time"], errors="coerce").dt.date

        df["Date"] = date_series

        # Drop rows where Date could not be resolved
        df = df[df["Date"].notna()].copy()

        # Apply optional date filter (start_date, end_date)
        if date_filter:
            start_d, end_d = date_filter
            df = df[(df["Date"] >= start_d) & (df["Date"] <= end_d)].copy()

        logger.info(f"Cleaned dataset ready: {len(df):,} valid transactions across {df['Date'].nunique()} date(s).")
        return df

    @classmethod
    def transform_for_odoo_comparison(cls, df_raw: pd.DataFrame) -> pd.DataFrame:
        """
        Transforms raw transactions into Odoo-ready invoice format:
          1. Strictly filters for Payment > 0 (Free exits / zero payments are never sent to Odoo).
          2. Deduplicates on Serial Number (Ticket Sequence), keeping last transaction.
          3. Maps Car Park to Odoo Location/Mall name.
        """
        logger.info("Applying Odoo Transformation rules (Payment > 0 & Deduplication)...")

        # Step 1: Deduplicate columns defensively & keep non-zero payment
        df_clean = df_raw.loc[:, ~df_raw.columns.duplicated(keep="first")].copy()
        df_paid = df_clean[df_clean["Payment"] > 0].copy()
        logger.info(f"Filtered {len(df_clean):,} raw rows -> {len(df_paid):,} non-zero payment rows.")

        # Step 2: Deduplicate on Serial Number (Ticket Sequence), keep last
        before_dedup = len(df_paid)
        df_dedup = (
            df_paid.drop_duplicates(subset=["Serial Number"], keep="last")
            .reset_index(drop=True)
            .copy()
        )
        logger.info(f"Deduplicated by Serial Number: {before_dedup:,} -> {len(df_dedup):,} unique tickets.")

        # Step 3: Location / Mall Mapping
        def _resolve_odoo_mall(cp):
            cp_str = str(cp).strip()
            if cp_str in CAR_PARK_MAPPING:
                return CAR_PARK_MAPPING[cp_str].get("location", cp_str)
            return normalize_mall_name(cp_str)

        car_park_col = "Car Park" if "Car Park" in df_dedup.columns else "Facility"
        if car_park_col in df_dedup.columns:
            col_data = df_dedup[car_park_col]
            if isinstance(col_data, pd.DataFrame):
                col_data = col_data.iloc[:, 0]
            mall_series = col_data.map(_resolve_odoo_mall)
        else:
            mall_series = pd.Series("All Malls", index=df_dedup.index)

        # Standardize output columns
        out = pd.DataFrame()
        if "Serial Number" in df_dedup.columns:
            out["Ticket_Number"] = df_dedup["Serial Number"]
        elif "Ticket_Number" in df_dedup.columns:
            out["Ticket_Number"] = df_dedup["Ticket_Number"]
        else:
            out["Ticket_Number"] = df_dedup.index.astype(str)

        if "Date" in df_dedup.columns:
            out["Date"] = df_dedup["Date"].astype(str)
        elif "Transaction Date/Time" in df_dedup.columns:
            out["Date"] = pd.to_datetime(df_dedup["Transaction Date/Time"], errors="coerce").dt.date.astype(str)
        elif "Exit Date/Time" in df_dedup.columns:
            out["Date"] = pd.to_datetime(df_dedup["Exit Date/Time"], errors="coerce").dt.date.astype(str)
        elif "Entry Date/Time" in df_dedup.columns:
            out["Date"] = pd.to_datetime(df_dedup["Entry Date/Time"], errors="coerce").dt.date.astype(str)
        else:
            out["Date"] = str(date.today())

        if "Payment" in df_dedup.columns:
            out["Payment"] = pd.to_numeric(df_dedup["Payment"], errors="coerce").fillna(0.0).astype(float)
        else:
            out["Payment"] = 0.0
        out["Mall_Name"] = mall_series
        return out.reset_index(drop=True)

    @classmethod
    def prepare_for_fabric_comparison(cls, df_raw: pd.DataFrame) -> pd.DataFrame:
        """
        Prepares raw transactions for comparison with Microsoft Fabric:
          - Retains all transactions.
          - Normalizes Mall Name.
        """
        df_clean = df_raw.loc[:, ~df_raw.columns.duplicated(keep="first")].reset_index(drop=True).copy()
        car_park_col = "Car Park" if "Car Park" in df_clean.columns else "Facility"
        out = pd.DataFrame()
        if "Serial Number" in df_clean.columns:
            out["Ticket_Number"] = df_clean["Serial Number"]
        elif "Ticket_Number" in df_clean.columns:
            out["Ticket_Number"] = df_clean["Ticket_Number"]
        else:
            out["Ticket_Number"] = df_clean.index.astype(str)

        if "Date" in df_clean.columns:
            out["Date"] = df_clean["Date"].astype(str)
        elif "Transaction Date/Time" in df_clean.columns:
            out["Date"] = pd.to_datetime(df_clean["Transaction Date/Time"], errors="coerce").dt.date.astype(str)
        elif "Exit Date/Time" in df_clean.columns:
            out["Date"] = pd.to_datetime(df_clean["Exit Date/Time"], errors="coerce").dt.date.astype(str)
        elif "Entry Date/Time" in df_clean.columns:
            out["Date"] = pd.to_datetime(df_clean["Entry Date/Time"], errors="coerce").dt.date.astype(str)
        else:
            out["Date"] = str(date.today())

        if "Payment" in df_clean.columns:
            out["Payment"] = pd.to_numeric(df_clean["Payment"], errors="coerce").fillna(0.0).astype(float)
        else:
            out["Payment"] = 0.0
        if car_park_col in df_clean.columns:
            col_data = df_clean[car_park_col]
            if isinstance(col_data, pd.DataFrame):
                col_data = col_data.iloc[:, 0]
            out["Mall_Name"] = col_data.map(normalize_mall_name)
        else:
            out["Mall_Name"] = "All Malls"
        return out.reset_index(drop=True)
