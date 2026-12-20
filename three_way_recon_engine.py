"""
three_way_recon_engine.py - Master Engine for 3-Way Reconciliation.

Provides:
  1. SkiData vs. Odoo Reconciliation (with automatic Odoo transformation & deduplication).
  2. SkiData vs. Fabric Reconciliation (raw transaction parity).
  3. Fabric vs. Odoo Reconciliation (warehouse to ERP parity).
  4. Daily 15-Day Rolling Mode (automated from 'Ski Data 5').
  5. Monthly On-Demand Mode (from 'Recon_Input' in SharePoint).
  6. Automated Excel generation & upload to 'Recon_Output(Daily + Monthly)'.
"""

from __future__ import annotations

import calendar
import inspect
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd

from fabric_reader import FabricReader
from odoo_reader import (
    FACILITY_CODE_TO_MALL,
    PASS_PREFIX_TO_MALL,
    OdooReader,
    resolve_mall_from_ticket_sequence,
)
from paidpass_reader import PaidPassReader
from recon_diagnostics import (
    analyze_pairwise_discrepancies,
    analyze_valet_gap_root_causes,
    build_portfolio_diagnostics,
    triangulate_three_way,
)
from sharepoint_recon_io import SharePointReconIO
from skidata_trans_processor import SkiDataTransactionProcessor
from valet_reader import (
    VALET_SITE_ID_TO_PROPERTY,
    ValetReader,
    compute_valet_gap,
    is_excluded_valet_property,
    resolve_valet_property,
)

logger = logging.getLogger("three_way_recon_engine")
AST_TIMEZONE = timezone(timedelta(hours=3))


class ThreeWayReconEngine:
    """Master engine executing 3-way daily and monthly reconciliations."""

    def __init__(
        self,
        fabric_reader: Optional[FabricReader] = None,
        odoo_reader: Optional[OdooReader] = None,
        sharepoint_io: Optional[SharePointReconIO] = None,
        paidpass_reader: Optional[PaidPassReader] = None,
        valet_reader: Optional[ValetReader] = None,
        mock_mode: bool = False,
    ):
        self.mock_mode = mock_mode or os.getenv("MOCK_RECON", "").lower() in ("true", "1", "yes")
        self.fabric = fabric_reader or FabricReader(mock_mode=self.mock_mode)
        self.odoo = odoo_reader or OdooReader(mock_mode=self.mock_mode)
        self.sharepoint = sharepoint_io or SharePointReconIO(mock_mode=self.mock_mode)
        self.paidpass = paidpass_reader or PaidPassReader(mock_mode=self.mock_mode)
        self.valet = valet_reader or ValetReader(mock_mode=self.mock_mode)

    @staticmethod
    def _supports_pass_source(fetch_fn: Any) -> bool:
        """Return True if fetch_fn (or its mock side_effect) accepts `source` kwarg."""
        side_eff = getattr(fetch_fn, "side_effect", None)
        target = side_eff if callable(side_eff) else fetch_fn
        try:
            sig = inspect.signature(target)
        except (TypeError, ValueError):
            return False
        return "source" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

    def _fetch_pass_odoo_safe(self, start_d: date, end_d: date) -> pd.DataFrame:
        """Fetch Odoo PASS paid_parking invoices cleanly without failing SkiData workflows on error."""
        try:
            fetch_fn = self.odoo.fetch_invoices_for_date_range
            if not self._supports_pass_source(fetch_fn):
                return pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
            return fetch_fn(start_d, end_d, source="pass", service="paid_parking")
        except Exception as exc:
            logger.warning(f"Odoo PASS (paid_parking) fetch failed cleanly: {exc}")
            return pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])

    def _run_paidpass_vs_odoo(
        self,
        start_d: date,
        end_d: date,
        df_pass_odoo: Optional[pd.DataFrame] = None,
    ) -> Optional[Dict[str, Any]]:
        """Execute PaidPass API vs. Live Odoo (source=pass, service=paid_parking) comparison."""
        self._last_paidpass_df = None
        self._last_pass_odoo_df = None
        if not self.paidpass.is_configured():
            logger.info("PaidPass credentials not configured; skipping paidpass_vs_odoo comparison.")
            return None
        try:
            df_paidpass = self.paidpass.fetch_tickets_for_date_range(start_d, end_d, paid_only=True)
            df_odoo_pass = (
                df_pass_odoo
                if df_pass_odoo is not None
                else self.odoo.fetch_invoices_for_date_range(
                    start_d, end_d, source="pass", service="paid_parking"
                )
            )
            self._last_paidpass_df = df_paidpass
            self._last_pass_odoo_df = df_odoo_pass
            return self._compare_datasets(df_paidpass, df_odoo_pass, "PaidPass", "Odoo")
        except Exception as exc:
            logger.warning(f"PaidPass vs Odoo reconciliation failed cleanly: {exc}", exc_info=True)
            return None

    def _run_valet_gap_recon(self, start_d: date, end_d: date) -> Optional[Dict[str, Any]]:
        """Execute ticket-by-ticket PASS Valet vs. Odoo (source=pass, service=valet) gap recon."""
        if not self.valet.is_configured():
            logger.info("Valet credentials not configured; skipping valet_gap reconciliation.")
            return None
        try:
            fetch_fn = self.odoo.fetch_invoices_for_date_range
            if not self._supports_pass_source(fetch_fn):
                return None
            df_valet = self.valet.fetch_tickets_for_date_range(start_d, end_d)
            df_odoo_valet = fetch_fn(start_d, end_d, source="pass", service="valet")
            return compute_valet_gap(df_valet, df_odoo_valet)
        except Exception as exc:
            logger.warning(f"Valet Gap reconciliation failed cleanly: {exc}", exc_info=True)
            return None

    @staticmethod
    def _compare_datasets(
        df_a: pd.DataFrame,
        df_b: pd.DataFrame,
        name_a: str,
        name_b: str,
    ) -> Dict[str, Any]:
        """
        High-performance vectorized comparison between two transaction datasets.
        Each dataset must have columns: ['Ticket_Number', 'Date', 'Payment']
        """
        # Ensure clean strings and float payments
        df_a_clean = df_a.copy()
        df_b_clean = df_b.copy()

        df_a_clean["Ticket_Number"] = df_a_clean["Ticket_Number"].astype(str).str.strip()
        df_b_clean["Ticket_Number"] = df_b_clean["Ticket_Number"].astype(str).str.strip()
        df_a_clean["Date"] = df_a_clean["Date"].astype(str).str.strip()
        df_b_clean["Date"] = df_b_clean["Date"].astype(str).str.strip()

        # Group daily metrics
        daily_a = (
            df_a_clean.groupby("Date")
            .agg(
                Tickets_A=("Ticket_Number", "nunique"),
                Revenue_A=("Payment", "sum"),
            )
            .reset_index()
        )

        daily_b = (
            df_b_clean.groupby("Date")
            .agg(
                Tickets_B=("Ticket_Number", "nunique"),
                Revenue_B=("Payment", "sum"),
            )
            .reset_index()
        )

        # Merge daily summaries
        merged_daily = pd.merge(daily_a, daily_b, on="Date", how="outer").fillna(0)
        merged_daily["Tickets_A"] = merged_daily["Tickets_A"].astype(int)
        merged_daily["Tickets_B"] = merged_daily["Tickets_B"].astype(int)
        merged_daily["Revenue_A"] = merged_daily["Revenue_A"].astype(float)
        merged_daily["Revenue_B"] = merged_daily["Revenue_B"].astype(float)

        merged_daily["Diff_Tickets"] = merged_daily["Tickets_A"] - merged_daily["Tickets_B"]
        merged_daily["Diff_Revenue"] = merged_daily["Revenue_A"] - merged_daily["Revenue_B"]

        def _status(row):
            if row["Tickets_A"] == row["Tickets_B"] and abs(row["Diff_Revenue"]) < 1.0:
                return "MATCH"
            if row["Tickets_A"] > 0 and row["Tickets_B"] == 0:
                return f"MISSING_IN_{name_b.upper()}"
            if row["Tickets_A"] == 0 and row["Tickets_B"] > 0:
                return f"EXTRA_IN_{name_b.upper()}"
            return "MISMATCH"

        merged_daily["Status"] = merged_daily.apply(_status, axis=1)
        merged_daily = merged_daily.sort_values(by="Date", ascending=False).reset_index(drop=True)

        # Isolate Missing Tickets using fast sets
        set_a = set(df_a_clean["Ticket_Number"].unique())
        set_b = set(df_b_clean["Ticket_Number"].unique())

        missing_in_b_tickets = set_a - set_b
        missing_in_a_tickets = set_b - set_a

        missing_in_b_df = (
            df_a_clean[df_a_clean["Ticket_Number"].isin(missing_in_b_tickets)]
            .drop_duplicates(subset=["Ticket_Number"])
            .sort_values(by=["Date", "Ticket_Number"])
            .reset_index(drop=True)
        )

        missing_in_a_df = (
            df_b_clean[df_b_clean["Ticket_Number"].isin(missing_in_a_tickets)]
            .drop_duplicates(subset=["Ticket_Number"])
            .sort_values(by=["Date", "Ticket_Number"])
            .reset_index(drop=True)
        )

        total_days = len(merged_daily)
        matched_days = int((merged_daily["Status"] == "MATCH").sum())
        mismatched_days = total_days - matched_days
        total_ticket_diff = int(merged_daily["Diff_Tickets"].abs().sum())
        total_rev_diff = float(merged_daily["Diff_Revenue"].abs().sum())

        return {
            "comparison": f"{name_a} vs {name_b}",
            "name_a": name_a,
            "name_b": name_b,
            "summary": {
                "total_days": total_days,
                "matched_days": matched_days,
                "mismatched_days": mismatched_days,
                "total_ticket_variance": total_ticket_diff,
                "total_revenue_variance": round(total_rev_diff, 2),
                "parity_percentage": round((matched_days / total_days * 100) if total_days > 0 else 100.0, 1),
            },
            "daily_matrix": merged_daily,
            "missing_in_b": missing_in_b_df,
            "missing_in_a": missing_in_a_df,
        }

    def _load_revenue_summary_safe(
        self, start_d: date, end_d: date, source_dir: str = "Cleaned-Exports"
    ) -> Optional[pd.DataFrame]:
        """Attempt lightweight cross-check read of Revenue-In-Depth.xlsx if present locally."""
        if self.mock_mode:
            return None
        try:
            from skidata_reader import SkiDataReader

            reader = SkiDataReader(exports_dir=source_dir, fallback_dir="exports")
            if reader._find_file("*Revenue-In-Depth.xlsx"):
                return reader.get_daily_revenue_summary(start_d, end_d)
            reader_dl = SkiDataReader(exports_dir="downloads", fallback_dir="exports")
            if reader_dl._find_file("*Revenue-In-Depth.xlsx"):
                return reader_dl.get_daily_revenue_summary(start_d, end_d)
        except Exception as exc:
            logger.debug(f"Optional Revenue-In-Depth cross-check skipped: {exc}")
        return None

    def _probe_adjacent_boundary_frames(
        self,
        start_d: date,
        end_d: date,
        comparisons_raw: List[Dict[str, Any]],
    ) -> Tuple[Optional[pd.DataFrame], Optional[pd.DataFrame]]:
        """
        Lazily fetch start_d-1 and end_d+1 from Odoo and Fabric ONLY when a boundary date
        has missing tickets in live mode, avoiding overhead on clean runs.
        """
        if self.mock_mode:
            return None, None
        edge_strs = {start_d.isoformat(), end_d.isoformat()}
        has_edge_gap = False
        for res in comparisons_raw:
            if not res:
                continue
            for col_key in ("missing_in_b", "missing_in_a"):
                df_m = res.get(col_key)
                if df_m is not None and not df_m.empty and "Date" in df_m.columns:
                    if df_m["Date"].astype(str).str.slice(0, 10).isin(edge_strs).any():
                        has_edge_gap = True
                        break
            if has_edge_gap:
                break
        if not has_edge_gap:
            return None, None

        border_dates = [start_d - timedelta(days=1), end_d + timedelta(days=1)]
        odoo_parts: List[pd.DataFrame] = []
        fabric_parts: List[pd.DataFrame] = []
        saved_odoo_tel = dict(getattr(self.odoo, "last_fetch_telemetry", {}) or {})
        saved_fab_tel = dict(getattr(self.fabric, "last_fetch_telemetry", {}) or {})
        try:
            for bd in border_dates:
                try:
                    df_o = self.odoo.fetch_invoices_for_date_range(bd, bd)
                    if df_o is not None and not df_o.empty:
                        odoo_parts.append(df_o)
                except Exception:
                    pass
                try:
                    df_f = (
                        self.fabric.get_ticket_details_range(bd, bd)
                        if hasattr(self.fabric, "get_ticket_details_range")
                        else self.fabric.get_ticket_details(bd)
                    )
                    if df_f is not None and not df_f.empty:
                        fabric_parts.append(df_f)
                except Exception:
                    pass
        finally:
            self.odoo.last_fetch_telemetry = saved_odoo_tel
            self.fabric.last_fetch_telemetry = saved_fab_tel

        df_o_adj = pd.concat(odoo_parts, ignore_index=True) if odoo_parts else None
        df_f_adj = pd.concat(fabric_parts, ignore_index=True) if fabric_parts else None
        return df_o_adj, df_f_adj

    @staticmethod
    def _enrich_comparison_with_diagnostics(
        res: Dict[str, Any],
        df_a: pd.DataFrame,
        df_b: pd.DataFrame,
        name_a: str,
        name_b: str,
        *,
        scope: str,
        start_d: date,
        end_d: date,
        telemetry_a: Optional[Dict[str, Any]] = None,
        telemetry_b: Optional[Dict[str, Any]] = None,
        raw_skidata_df: Optional[pd.DataFrame] = None,
        revenue_summary_df: Optional[pd.DataFrame] = None,
        mall_baseline_map: Optional[Dict[str, float]] = None,
        df_a_adjacent: Optional[pd.DataFrame] = None,
        df_b_adjacent: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """Run deterministic root-cause diagnostics and attach findings, mall matrix & enriched samples."""
        missing_b_raw = res["missing_in_b"].head(100).copy()
        if "Date" in missing_b_raw.columns:
            missing_b_raw["Date"] = missing_b_raw["Date"].astype(str)
        missing_a_raw = res["missing_in_a"].head(100).copy()
        if "Date" in missing_a_raw.columns:
            missing_a_raw["Date"] = missing_a_raw["Date"].astype(str)

        diag_out = analyze_pairwise_discrepancies(
            df_a,
            df_b,
            name_a,
            name_b,
            scope=scope,
            start_d=start_d,
            end_d=end_d,
            telemetry_a=telemetry_a,
            telemetry_b=telemetry_b,
            raw_skidata_df=raw_skidata_df,
            revenue_summary_df=revenue_summary_df,
            mall_baseline_map=mall_baseline_map,
            df_a_adjacent=df_a_adjacent,
            df_b_adjacent=df_b_adjacent,
            missing_in_b_sample=missing_b_raw.to_dict(orient="records"),
            missing_in_a_sample=missing_a_raw.to_dict(orient="records"),
        )
        res["diagnostics"] = diag_out["diagnostics"]
        res["mall_matrix_df"] = diag_out["mall_matrix_df"]
        res["mall_matrix"] = diag_out["mall_matrix"]
        res["missing_in_b_enriched"] = diag_out["missing_in_b_sample"]
        res["missing_in_a_enriched"] = diag_out["missing_in_a_sample"]
        return res

    def run_daily_15days_recon(
        self,
        days: int = 15,
        target_end_date: Optional[date] = None,
        source_dir: str = "Cleaned-Exports",
        output_dir: str = "reconciliation_reports",
    ) -> Dict[str, Any]:
        """
        Executes automated 15-day rolling reconciliation across all 3 subsections:
          1. SkiData vs Odoo
          2. SkiData vs Fabric
          3. Fabric vs Odoo
        Generates audit Excel and uploads to SharePoint 'Recon_Output(Daily + Monthly)'.
        """
        end_d = target_end_date or (datetime.now(AST_TIMEZONE).date() - timedelta(days=1))
        start_d = end_d - timedelta(days=days - 1)
        exec_time = datetime.now(AST_TIMEZONE)

        logger.info(f"Starting 15-day rolling reconciliation: {start_d} to {end_d}...")

        # 1. Fetch Odoo Invoices
        odoo_telemetry: Dict[str, Any] = {}
        try:
            df_odoo = self.odoo.fetch_invoices_for_date_range(start_d, end_d)
            odoo_telemetry = dict(getattr(self.odoo, "last_fetch_telemetry", {}) or {})
        except Exception as e_odoo:
            logger.error(f"Odoo fetch failed: {e_odoo}")
            df_odoo = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
            odoo_telemetry = {"query_error": str(e_odoo)}

        # 2. Fetch Fabric Transactions
        fabric_telemetry: Dict[str, Any] = {}
        try:
            if hasattr(self.fabric, "get_ticket_details_range"):
                df_fabric = self.fabric.get_ticket_details_range(start_d, end_d)
            else:
                fabric_tickets_list = []
                curr = start_d
                while curr <= end_d:
                    try:
                        df_day = self.fabric.get_ticket_details(curr)
                        if not df_day.empty:
                            fabric_tickets_list.append(df_day)
                    except Exception as ef:
                        logger.debug(f"Fabric fetch for {curr}: {ef}")
                    curr += timedelta(days=1)
                df_fabric = (
                    pd.concat(fabric_tickets_list, ignore_index=True)
                    if fabric_tickets_list
                    else pd.DataFrame(columns=["Ticket_Number", "Date", "Payment"])
                )

            fabric_telemetry = dict(getattr(self.fabric, "last_fetch_telemetry", {}) or {})
            if df_fabric.empty and self.mock_mode:
                df_fabric = self.fabric._generate_mock_data("TICKETS")
        except Exception as e_fab:
            logger.warning(f"Could not load Fabric details ({e_fab}), using mock fallback.")
            fabric_telemetry = {"query_error": str(e_fab)}
            df_fabric = self.fabric._generate_mock_data("TICKETS") if self.mock_mode else pd.DataFrame(columns=["Ticket_Number", "Date", "Payment"])

        # 3. Load & Process SkiData Transactions (From SharePoint Ski Data 5 / local)
        skidata_files = []
        if not self.mock_mode:
            for d in [source_dir, "exports", "downloads"]:
                if os.path.isdir(d):
                    for f in os.listdir(d):
                        f_low = f.lower()
                        if (
                            "parking" in f_low
                            and f_low.endswith((".xlsx", ".xlsm"))
                            and not any(bad in f_low for bad in ("odoo", "audit", "summary", "reconciliation"))
                        ):
                            skidata_files.append(os.path.join(d, f))

        df_skidata_raw = pd.DataFrame()
        skidata_telemetry: Dict[str, Any] = {"mock_mode": bool(self.mock_mode)}
        skidata_adj: Optional[pd.DataFrame] = None
        if skidata_files:
            skidata_files.sort(key=os.path.getmtime, reverse=True)
            try:
                df_skidata_raw = SkiDataTransactionProcessor.load_transactions_file(
                    skidata_files[0], date_filter=(start_d, end_d)
                )
                skidata_telemetry = dict(df_skidata_raw.attrs.get("skidata_load_telemetry") or {})
                skidata_adj = df_skidata_raw.attrs.get("skidata_adjacent_df")
            except Exception as e_load:
                logger.warning(f"Failed loading local SkiData file {skidata_files[0]}: {e_load}")

        # If no local file found, fetch directly from SharePoint 'Ski Data 5'
        if df_skidata_raw.empty and not self.mock_mode:
            try:
                sp_files = self.sharepoint.list_folder_files("Ski Data 5")
                sp_excel = [
                    f
                    for f in sp_files
                    if "parking" in f.get("name", "").lower()
                    and f.get("name", "").lower().endswith((".xlsx", ".xlsm"))
                    and not any(bad in f.get("name", "").lower() for bad in ("odoo", "audit", "summary", "reconciliation"))
                ]
                if sp_excel:
                    sp_excel.sort(
                        key=lambda x: (str(x.get("lastModifiedDateTime") or ""), int(x.get("size") or 0)),
                        reverse=True,
                    )
                    chosen_sp = sp_excel[0]
                    logger.info(
                        f"Selected latest SharePoint rolling file: {chosen_sp.get('name')} "
                        f"(modified={chosen_sp.get('lastModifiedDateTime')}, size={chosen_sp.get('size')})"
                    )
                    downloaded = self.sharepoint.download_file("Ski Data 5", chosen_sp["name"], "downloads")
                    if os.path.exists(downloaded):
                        df_skidata_raw = SkiDataTransactionProcessor.load_transactions_file(
                            downloaded, date_filter=(start_d, end_d)
                        )
                        skidata_telemetry = dict(df_skidata_raw.attrs.get("skidata_load_telemetry") or {})
                        skidata_adj = df_skidata_raw.attrs.get("skidata_adjacent_df")
            except Exception as e_sp_daily:
                logger.warning(f"Could not download daily rolling file from SharePoint 'Ski Data 5': {e_sp_daily}")

        if df_skidata_raw.empty:
            if self.mock_mode:
                # Generate synthetic / match data strictly in mock/offline demo mode
                logger.info("Mock mode active: Using Odoo dataset as synthetic SkiData base...")
                df_skidata_raw = df_odoo.copy()
                if "Ticket_Number" in df_skidata_raw.columns:
                    df_skidata_raw["Serial Number"] = df_skidata_raw["Ticket_Number"]
            else:
                logger.error("No valid SkiData transactions found for window; flagging empty source instead of faking parity.")
                skidata_telemetry["sharepoint_missing_or_empty"] = True
                df_skidata_raw = pd.DataFrame(columns=["Serial Number", "Date", "Payment", "Mall_Name"])

        # Transform SkiData for Odoo and Fabric comparisons
        df_skidata_odoo = SkiDataTransactionProcessor.transform_for_odoo_comparison(df_skidata_raw)
        df_skidata_fabric = SkiDataTransactionProcessor.prepare_for_fabric_comparison(df_skidata_raw)

        # Transform Fabric for Odoo comparison (Payment > 0 & deduplicate by Ticket_Number)
        if not df_fabric.empty and "Payment" in df_fabric.columns:
            df_fabric_odoo = (
                df_fabric[df_fabric["Payment"] > 0]
                .drop_duplicates(subset=["Ticket_Number"], keep="last")
                .reset_index(drop=True)
            )
        else:
            df_fabric_odoo = df_fabric.copy()

        # 4. Run the 3 SkiData Vectorized Comparisons + PaidPass vs Odoo
        res_skidata_odoo = self._compare_datasets(df_skidata_odoo, df_odoo, "SkiData", "Odoo")
        res_skidata_fabric = self._compare_datasets(df_skidata_fabric, df_fabric, "SkiData", "Fabric")
        res_fabric_odoo = self._compare_datasets(df_fabric_odoo, df_odoo, "Fabric", "Odoo")

        df_pass_odoo = self._fetch_pass_odoo_safe(start_d, end_d)
        pass_odoo_telemetry = dict(getattr(self.odoo, "last_fetch_telemetry", {}) or {})
        res_paidpass_odoo = self._run_paidpass_vs_odoo(start_d, end_d, df_pass_odoo=df_pass_odoo)
        paidpass_telemetry = dict(getattr(self.paidpass, "last_fetch_telemetry", {}) or {})
        df_paidpass_loaded = (
            getattr(self, "_last_paidpass_df", None)
            if res_paidpass_odoo is not None
            else None
        )
        if res_paidpass_odoo is not None and getattr(self, "_last_pass_odoo_df", None) is not None:
            df_pass_odoo = self._last_pass_odoo_df

        valet_gap = self._run_valet_gap_recon(start_d, end_d)
        valet_telemetry = dict(getattr(self.valet, "last_fetch_telemetry", {}) or {})

        # 4b. Compare Current vs Past Tickets & Revenue by Location (SkiData + PaidPass + Valet from Live Odoo ERP)
        threshold_pct = float(os.getenv("ANOMALY_THRESHOLD_PCT", "5.0"))
        location_comparison = self.compare_current_vs_past_by_location(
            target_date=end_d,
            threshold_pct=threshold_pct,
            df_odoo_cache=df_odoo,
            df_pass_odoo_cache=df_pass_odoo,
            include_historical_modes=True,
        )
        mall_baseline_map: Dict[str, float] = {}
        for lr in (location_comparison or {}).get("rows", []):
            if not lr.get("is_total") and lr.get("mall_name"):
                mall_baseline_map[str(lr["mall_name"])] = float(lr.get("avg_3w_tickets") or 0.0)

        # 4c. Deterministic Root-Cause Diagnostics Rules Engine
        revenue_summary_df = self._load_revenue_summary_safe(start_d, end_d, source_dir=source_dir)
        df_odoo_adj, df_fabric_adj = self._probe_adjacent_boundary_frames(
            start_d, end_d, [res_skidata_odoo, res_skidata_fabric, res_fabric_odoo]
        )

        self._enrich_comparison_with_diagnostics(
            res_skidata_odoo,
            df_skidata_odoo,
            df_odoo,
            "SkiData",
            "Odoo",
            scope="skidata_vs_odoo",
            start_d=start_d,
            end_d=end_d,
            telemetry_a=skidata_telemetry,
            telemetry_b=odoo_telemetry,
            raw_skidata_df=df_skidata_raw,
            mall_baseline_map=mall_baseline_map,
            df_a_adjacent=skidata_adj,
            df_b_adjacent=df_odoo_adj,
        )
        self._enrich_comparison_with_diagnostics(
            res_skidata_fabric,
            df_skidata_fabric,
            df_fabric,
            "SkiData",
            "Fabric",
            scope="skidata_vs_fabric",
            start_d=start_d,
            end_d=end_d,
            telemetry_a=skidata_telemetry,
            telemetry_b=fabric_telemetry,
            raw_skidata_df=df_skidata_raw,
            revenue_summary_df=revenue_summary_df,
            mall_baseline_map=mall_baseline_map,
            df_a_adjacent=skidata_adj,
            df_b_adjacent=df_fabric_adj,
        )
        self._enrich_comparison_with_diagnostics(
            res_fabric_odoo,
            df_fabric_odoo,
            df_odoo,
            "Fabric",
            "Odoo",
            scope="fabric_vs_odoo",
            start_d=start_d,
            end_d=end_d,
            telemetry_a=fabric_telemetry,
            telemetry_b=odoo_telemetry,
            raw_skidata_df=df_skidata_raw,
            mall_baseline_map=mall_baseline_map,
            df_a_adjacent=df_fabric_adj,
            df_b_adjacent=df_odoo_adj,
        )
        if res_paidpass_odoo is not None:
            if df_paidpass_loaded is None:
                df_paidpass_loaded = getattr(self, "_last_paidpass_df", pd.DataFrame())
            self._enrich_comparison_with_diagnostics(
                res_paidpass_odoo,
                df_paidpass_loaded,
                df_pass_odoo,
                "PaidPass",
                "Odoo",
                scope="paidpass_vs_odoo",
                start_d=start_d,
                end_d=end_d,
                telemetry_a=paidpass_telemetry,
                telemetry_b=pass_odoo_telemetry,
                mall_baseline_map=mall_baseline_map,
            )

        triangulation = triangulate_three_way(df_skidata_odoo, df_odoo, df_fabric_odoo)
        valet_findings = analyze_valet_gap_root_causes(valet_gap, valet_telemetry)

        comparisons_json = {
            "skidata_vs_odoo": self._format_result_for_json(res_skidata_odoo),
            "skidata_vs_fabric": self._format_result_for_json(res_skidata_fabric),
            "fabric_vs_odoo": self._format_result_for_json(res_fabric_odoo),
        }
        if res_paidpass_odoo is not None:
            comparisons_json["paidpass_vs_odoo"] = self._format_result_for_json(res_paidpass_odoo)

        portfolio_diagnostics = build_portfolio_diagnostics(
            comparisons_json,
            triangulation=triangulation,
            valet_findings=valet_findings,
        )

        # 5. Build Master Audit Excel Workbook
        os.makedirs(output_dir, exist_ok=True)
        report_filename = f"Daily_15Day_Reconciliation_{start_d}_to_{end_d}.xlsx"
        report_path = os.path.join(output_dir, report_filename)

        self._export_excel_workbook(
            file_path=report_path,
            title=f"DAILY 15-DAY RECONCILIATION AUDIT ({start_d} to {end_d})",
            res_skidata_odoo=res_skidata_odoo,
            res_skidata_fabric=res_skidata_fabric,
            res_fabric_odoo=res_fabric_odoo,
            res_paidpass_odoo=res_paidpass_odoo,
            location_comparison=location_comparison,
            valet_gap=valet_gap,
            portfolio_diagnostics=portfolio_diagnostics,
        )

        # 6. Upload to SharePoint folder 'Recon_Output(Daily + Monthly)'
        upload_result = {}
        try:
            upload_result = self.sharepoint.upload_recon_output(report_path)
        except Exception as e_up:
            logger.warning(f"SharePoint upload failed or mocked: {e_up}")

        payload_out: Dict[str, Any] = {
            "mode": "daily_15days",
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "execution_time": exec_time.isoformat(),
            "report_file": report_filename,
            "report_path": report_path,
            "sharepoint_url": upload_result.get("webUrl", ""),
            "comparisons": comparisons_json,
            "location_comparison": location_comparison,
            "diagnostics": portfolio_diagnostics,
        }
        if valet_gap is not None:
            payload_out["valet_gap"] = valet_gap
        return payload_out

    def _collect_odoo_frames_for_dates(
        self,
        eval_dates: List[date],
        cache_df: Optional[pd.DataFrame],
        source: str,
        service: Optional[str] = None,
    ) -> Dict[str, pd.DataFrame]:
        """Populate per-date Odoo DataFrames from cache first, fetching only missing dates."""
        frames: Dict[str, pd.DataFrame] = {}
        if cache_df is not None and not cache_df.empty and "Date" in cache_df.columns:
            cache_copy = cache_df.copy()
            cache_copy["Date"] = cache_copy["Date"].astype(str).str.slice(0, 10)
            cached_dates = set(cache_copy["Date"].unique())
            for d in eval_dates:
                d_str = d.isoformat()
                if d_str in cached_dates:
                    frames[d_str] = cache_copy[cache_copy["Date"] == d_str].copy()

        fetch_fn = self.odoo.fetch_invoices_for_date_range
        supports_source = self._supports_pass_source(fetch_fn)
        for d in eval_dates:
            d_str = d.isoformat()
            if d_str not in frames:
                if source == "skidata":
                    df_day = fetch_fn(d, d)
                elif supports_source:
                    df_day = fetch_fn(d, d, source=source, service=service)
                else:
                    df_day = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])

                if df_day is not None and not df_day.empty:
                    df_day = df_day.copy()
                    df_day["Date"] = df_day["Date"].astype(str).str.slice(0, 10)
                frames[d_str] = (
                    df_day
                    if df_day is not None
                    else pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
                )
        return frames

    @staticmethod
    def _normalize_valet_location_frame(df_valet: Optional[pd.DataFrame]) -> pd.DataFrame:
        """Normalize Odoo Valet rows for location comparison, excluding 0-amount & non-reportable properties."""
        empty = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
        if df_valet is None or df_valet.empty:
            return empty
        work = df_valet.copy()
        if "Payment" in work.columns:
            work["Payment"] = pd.to_numeric(work["Payment"], errors="coerce").fillna(0.0)
            work = work[work["Payment"] > 0.0].copy()
        if work.empty:
            return empty
        raw_mall = work.get("Mall_Name", pd.Series("", index=work.index))
        work["Mall_Name"] = [resolve_valet_property(title=m) for m in raw_mall]
        keep_mask = ~work["Mall_Name"].map(is_excluded_valet_property)
        work = work[keep_mask].reset_index(drop=True)
        return work if not work.empty else empty

    def compare_current_vs_past_by_location(
        self,
        target_date: Optional[date] = None,
        threshold_pct: float = 5.0,
        df_odoo_cache: Optional[pd.DataFrame] = None,
        df_pass_odoo_cache: Optional[pd.DataFrame] = None,
        df_valet_odoo_cache: Optional[pd.DataFrame] = None,
        include_paidpass: bool = True,
        include_valet: bool = True,
        compare_mode: str = "3w",
        include_historical_modes: bool = False,
    ) -> Dict[str, Any]:
        """
        Compares target_date (default: latest completed AST day) mall-wise Odoo tickets &
        revenue (SkiData + PaidPass + Valet) against:
          - compare_mode='3w' (default): average of T-7, T-14, T-21
          - compare_mode='4w': same weekday 4 weeks back (T-28)
          - compare_mode='8w': same weekday 8 weeks back (T-56)
        When include_historical_modes=True, precomputes '3w', '4w', and '8w' under result['modes'].
        """
        mode_norm = (compare_mode or "3w").strip().lower()
        if mode_norm not in ("3w", "4w", "8w"):
            mode_norm = "3w"

        t_date = target_date or (datetime.now(AST_TIMEZONE).date() - timedelta(days=1))
        w1_date = t_date - timedelta(days=7)
        w2_date = t_date - timedelta(days=14)
        w3_date = t_date - timedelta(days=21)
        m4_date = t_date - timedelta(days=28)
        m8_date = t_date - timedelta(days=56)

        if include_historical_modes:
            eval_dates = [t_date, w1_date, w2_date, w3_date, m4_date, m8_date]
        elif mode_norm == "4w":
            eval_dates = [t_date, m4_date]
        elif mode_norm == "8w":
            eval_dates = [t_date, m8_date]
        else:
            eval_dates = [t_date, w1_date, w2_date, w3_date]

        logger.info(
            f"Running Location Comparison (Odoo SkiData + PaidPass + Valet, mode={mode_norm}, "
            f"all_modes={include_historical_modes}): {t_date} ({t_date.strftime('%a')}) "
            f"vs {[d.isoformat() for d in eval_dates[1:]]} (threshold=±{threshold_pct}%)"
        )

        skidata_frames = self._collect_odoo_frames_for_dates(
            eval_dates, df_odoo_cache, source="skidata"
        )
        supports_pass = include_paidpass and (
            df_pass_odoo_cache is not None
            or self._supports_pass_source(self.odoo.fetch_invoices_for_date_range)
        )
        pass_frames: Dict[str, pd.DataFrame] = {}
        if supports_pass:
            try:
                pass_frames = self._collect_odoo_frames_for_dates(
                    eval_dates, df_pass_odoo_cache, source="pass", service="paid_parking"
                )
            except Exception as exc:
                logger.warning(f"Skipping PaidPass locations in location comparison: {exc}")
                pass_frames = {}

        supports_valet = include_valet and (
            df_valet_odoo_cache is not None
            or self._supports_pass_source(self.odoo.fetch_invoices_for_date_range)
        )
        valet_frames: Dict[str, pd.DataFrame] = {}
        if supports_valet:
            try:
                raw_valet_frames = self._collect_odoo_frames_for_dates(
                    eval_dates, df_valet_odoo_cache, source="pass", service="valet"
                )
                valet_frames = {
                    d_str: self._normalize_valet_location_frame(df_v)
                    for d_str, df_v in raw_valet_frames.items()
                }
            except Exception as exc:
                logger.warning(f"Skipping Valet locations in location comparison: {exc}")
                valet_frames = {}

        frames_by_date: Dict[str, pd.DataFrame] = {}
        for d in eval_dates:
            d_str = d.isoformat()
            parts = [
                df for df in (skidata_frames.get(d_str), pass_frames.get(d_str), valet_frames.get(d_str))
                if df is not None and not df.empty
            ]
            frames_by_date[d_str] = (
                pd.concat(parts, ignore_index=True)
                if parts
                else pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
            )

        def _agg_by_mall(df_day: Optional[pd.DataFrame]) -> Dict[str, Tuple[int, float]]:
            if df_day is None or df_day.empty:
                return {}
            work = df_day.copy()
            if "Mall_Name" not in work.columns or (work["Mall_Name"] == "All Malls").all():
                work["Mall_Name"] = work["Ticket_Number"].map(resolve_mall_from_ticket_sequence)
            grouped = (
                work.groupby("Mall_Name")
                .agg(
                    Tickets=("Ticket_Number", "nunique"),
                    Revenue=("Payment", "sum"),
                )
                .reset_index()
            )
            return {
                str(r["Mall_Name"]): (int(r["Tickets"]), float(r["Revenue"]))
                for _, r in grouped.iterrows()
            }

        agg_by_date: Dict[str, Dict[str, Tuple[int, float]]] = {
            d.isoformat(): _agg_by_mall(frames_by_date.get(d.isoformat()))
            for d in eval_dates
        }

        canonical_malls = sorted(set(FACILITY_CODE_TO_MALL.values()))
        if supports_pass:
            canonical_malls += sorted(set(PASS_PREFIX_TO_MALL.values()) - set(canonical_malls))
        if supports_valet:
            valet_malls = {
                m for m in VALET_SITE_ID_TO_PROPERTY.values() if not is_excluded_valet_property(m)
            }
            canonical_malls += sorted(valet_malls - set(canonical_malls))
        seen_malls: set = set()
        for agg_map in agg_by_date.values():
            seen_malls.update(agg_map.keys())
        extra_malls = sorted(seen_malls - set(canonical_malls))
        all_malls = canonical_malls + [m for m in extra_malls if m and m != "All Malls"]

        def _compute_mode_payload(mode_key: str) -> Dict[str, Any]:
            if mode_key == "4w":
                cmp_dates = [m4_date]
                mode_label = "4 wks back (-28d)"
            elif mode_key == "8w":
                cmp_dates = [m8_date]
                mode_label = "8 wks back (-56d)"
            else:
                cmp_dates = [w1_date, w2_date, w3_date]
                mode_label = "Last 3 wks (-7d/-14d/-21d)"

            agg_t = agg_by_date.get(t_date.isoformat(), {})
            cmp_aggs = [agg_by_date.get(cd.isoformat(), {}) for cd in cmp_dates]

            def _build_row(
                mall_name: str,
                cur_t: int,
                cur_r: float,
                past_pairs: List[Tuple[int, float]],
                is_total: bool = False,
            ) -> Dict[str, Any]:
                n_past = max(len(past_pairs), 1)
                avg_t = round(sum(p[0] for p in past_pairs) / float(n_past), 1)
                avg_r = round(sum(p[1] for p in past_pairs) / float(n_past), 2)

                diff_t = round(cur_t - avg_t, 1)
                diff_r = round(cur_r - avg_r, 2)

                if avg_t > 0:
                    t_dev_pct = round(((cur_t - avg_t) / avg_t) * 100.0, 2)
                elif cur_t > 0:
                    t_dev_pct = 100.0
                else:
                    t_dev_pct = 0.0

                if avg_r > 0:
                    r_dev_pct = round(((cur_r - avg_r) / avg_r) * 100.0, 2)
                elif cur_r > 0:
                    r_dev_pct = 100.0
                else:
                    r_dev_pct = 0.0

                rev_breach = abs(r_dev_pct) > threshold_pct
                tkt_breach = abs(t_dev_pct) > threshold_pct
                is_flagged = rev_breach or tkt_breach

                primary_dev = r_dev_pct if abs(r_dev_pct) >= abs(t_dev_pct) else t_dev_pct
                if is_flagged:
                    direction = "DROP" if primary_dev < 0 else "SURGE"
                    perf_status = f"FLAGGED {direction} ({primary_dev:+.1f}%)"
                else:
                    perf_status = f"NORMAL ({primary_dev:+.1f}%)"

                row_dict: Dict[str, Any] = {
                    "mall_name": mall_name,
                    "is_total": is_total,
                    "current_tickets": int(cur_t),
                    "current_revenue": round(float(cur_r), 2),
                    "diff_tickets": diff_t,
                    "diff_revenue": diff_r,
                    "ticket_deviation_pct": t_dev_pct,
                    "revenue_deviation_pct": r_dev_pct,
                    "is_flagged": is_flagged,
                    "performance_status": perf_status,
                }
                if mode_key == "3w":
                    w1_t, w1_r = past_pairs[0]
                    w2_t, w2_r = past_pairs[1]
                    w3_t, w3_r = past_pairs[2]
                    row_dict.update({
                        "week1_tickets": int(w1_t),
                        "week1_revenue": round(float(w1_r), 2),
                        "week2_tickets": int(w2_t),
                        "week2_revenue": round(float(w2_r), 2),
                        "week3_tickets": int(w3_t),
                        "week3_revenue": round(float(w3_r), 2),
                        "avg_3w_tickets": avg_t,
                        "avg_3w_revenue": avg_r,
                    })
                else:
                    cmp_t, cmp_r = past_pairs[0]
                    row_dict.update({
                        "compare_date": cmp_dates[0].isoformat(),
                        "compare_tickets": int(cmp_t),
                        "compare_revenue": round(float(cmp_r), 2),
                    })
                return row_dict

            rows: List[Dict[str, Any]] = []
            tot_cur_t = 0
            tot_cur_r = 0.0
            tot_past_t = [0] * len(cmp_dates)
            tot_past_r = [0.0] * len(cmp_dates)

            for mall in all_malls:
                ct, cr = agg_t.get(mall, (0, 0.0))
                past_pairs = [agg.get(mall, (0, 0.0)) for agg in cmp_aggs]
                rows.append(_build_row(mall, ct, cr, past_pairs, is_total=False))
                tot_cur_t += ct
                tot_cur_r += cr
                for idx, (pt, pr) in enumerate(past_pairs):
                    tot_past_t[idx] += pt
                    tot_past_r[idx] += pr

            total_row = _build_row(
                "Total (All Malls)",
                tot_cur_t,
                tot_cur_r,
                list(zip(tot_past_t, tot_past_r)),
                is_total=True,
            )
            rows.append(total_row)

            flagged_malls = [r["mall_name"] for r in rows if not r["is_total"] and r["is_flagged"]]
            has_alert = any(r["is_flagged"] for r in rows)

            past_dates_dict = (
                {
                    "week_1": w1_date.isoformat(),
                    "week_2": w2_date.isoformat(),
                    "week_3": w3_date.isoformat(),
                }
                if mode_key == "3w"
                else {"compare": cmp_dates[0].isoformat()}
            )

            return {
                "title": "Compare Current vs Past Tickets by Location",
                "compare_mode": mode_key,
                "compare_label": mode_label,
                "target_date": t_date.isoformat(),
                "target_weekday": t_date.strftime("%A"),
                "past_dates": past_dates_dict,
                "threshold_pct": threshold_pct,
                "flagged_count": len(flagged_malls),
                "flagged_malls": flagged_malls,
                "total_flagged": total_row["is_flagged"],
                "has_alert": has_alert,
                "rows": rows,
            }

        primary = _compute_mode_payload(mode_norm)
        if include_historical_modes:
            primary["modes"] = {
                "3w": _compute_mode_payload("3w"),
                "4w": _compute_mode_payload("4w"),
                "8w": _compute_mode_payload("8w"),
            }
        return primary

    def run_monthly_recon(
        self,
        year_month: str,
        recon_mode: str = "all",
        output_dir: str = "reconciliation_reports",
    ) -> Dict[str, Any]:
        """
        Executes monthly reconciliation for a user-specified month (e.g. '2026-10'):
          - Downloads raw monthly Parking-Transactions from SharePoint 'Recon_Input'.
          - Queries Odoo API for that full month.
          - Queries Fabric UnifiedWarehouse for that full month.
          - Runs the requested comparisons ('all', 'skidata_vs_odoo', 'skidata_vs_fabric', 'fabric_vs_odoo').
          - Generates audit Excel and uploads to 'Recon_Output(Daily + Monthly)'.
        """
        exec_time = datetime.now()
        dt_month = datetime.strptime(year_month, "%Y-%m")
        _, last_day = calendar.monthrange(dt_month.year, dt_month.month)
        start_d = date(dt_month.year, dt_month.month, 1)
        end_d = date(dt_month.year, dt_month.month, last_day)

        logger.info(f"Starting Monthly Reconciliation for {year_month} ({start_d} to {end_d}) [Mode={recon_mode}]...")

        comparisons: Dict[str, Dict[str, Any]] = {}
        df_skidata_raw = pd.DataFrame()
        df_skidata_odoo = pd.DataFrame()
        df_skidata_fabric = pd.DataFrame()
        df_odoo = pd.DataFrame()
        df_fabric = pd.DataFrame()
        df_fabric_odoo = pd.DataFrame()
        skidata_telemetry: Dict[str, Any] = {"mock_mode": bool(self.mock_mode)}
        skidata_adj: Optional[pd.DataFrame] = None
        odoo_telemetry: Dict[str, Any] = {}
        fabric_telemetry: Dict[str, Any] = {}

        if recon_mode not in ("paidpass_vs_odoo", "valet_gap"):
            # 2. Fetch Odoo Invoices for Month (fetch before mock fallback so mock aligns)
            try:
                df_odoo = self.odoo.fetch_invoices_for_date_range(start_d, end_d)
                odoo_telemetry = dict(getattr(self.odoo, "last_fetch_telemetry", {}) or {})
            except Exception as e_odoo:
                logger.error(f"Monthly Odoo fetch failed: {e_odoo}")
                df_odoo = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
                odoo_telemetry = {"query_error": str(e_odoo)}

            # 1. Fetch Monthly SkiData file from SharePoint folder 'Recon_Input'
            if self.mock_mode:
                logger.info("Mock mode active: Generating synthetic monthly SkiData dataset...")
                df_skidata_raw = df_odoo.copy() if not df_odoo.empty else self.odoo._generate_mock_invoices(start_d, end_d)
                df_skidata_raw["Serial Number"] = df_skidata_raw["Ticket_Number"]
            else:
                monthly_file = self.sharepoint.get_monthly_file_from_recon_input(year_month, dest_dir="downloads")
                if not monthly_file or not os.path.exists(monthly_file):
                    logger.warning(f"No monthly file found in Recon_Input for {year_month}. Checking local cache...")
                    candidates = [
                        f for f in os.listdir(".")
                        if year_month in f
                        and "parking" in f.lower()
                        and f.lower().endswith((".xlsx", ".xlsm"))
                        and not any(bad in f.lower() for bad in ("odoo", "audit", "summary", "reconciliation"))
                    ]
                    monthly_file = candidates[0] if candidates else None

                if monthly_file and os.path.exists(monthly_file):
                    try:
                        df_skidata_raw = SkiDataTransactionProcessor.load_transactions_file(
                            monthly_file, date_filter=(start_d, end_d)
                        )
                        skidata_telemetry = dict(df_skidata_raw.attrs.get("skidata_load_telemetry") or {})
                        skidata_adj = df_skidata_raw.attrs.get("skidata_adjacent_df")
                    except Exception as e_sk_m:
                        logger.warning(f"Failed loading monthly SkiData file {monthly_file}: {e_sk_m}")

                if df_skidata_raw.empty:
                    logger.error(
                        f"No monthly SkiData transactions found for {year_month}; flagging empty source instead of faking parity."
                    )
                    skidata_telemetry["sharepoint_missing_or_empty"] = True
                    df_skidata_raw = pd.DataFrame(columns=["Serial Number", "Date", "Payment", "Mall_Name"])

            # Transform SkiData
            df_skidata_odoo = SkiDataTransactionProcessor.transform_for_odoo_comparison(df_skidata_raw)
            df_skidata_fabric = SkiDataTransactionProcessor.prepare_for_fabric_comparison(df_skidata_raw)

            # 3. Fetch Fabric Data for Month
            try:
                if hasattr(self.fabric, "get_ticket_details_range"):
                    df_fabric = self.fabric.get_ticket_details_range(start_d, end_d)
                else:
                    df_fabric = self.fabric.get_ticket_details(start_d)

                fabric_telemetry = dict(getattr(self.fabric, "last_fetch_telemetry", {}) or {})
                if df_fabric.empty and self.mock_mode:
                    df_fabric = self.fabric._generate_mock_data("TICKETS")
            except Exception as e_fab_m:
                fabric_telemetry = {"query_error": str(e_fab_m)}
                df_fabric = self.fabric._generate_mock_data("TICKETS") if self.mock_mode else pd.DataFrame(columns=["Ticket_Number", "Date", "Payment"])

            # Transform Fabric for Odoo comparison (Payment > 0 & deduplicate by Ticket_Number)
            if not df_fabric.empty and "Payment" in df_fabric.columns:
                df_fabric_odoo = (
                    df_fabric[df_fabric["Payment"] > 0]
                    .drop_duplicates(subset=["Ticket_Number"], keep="last")
                    .reset_index(drop=True)
                )
            else:
                df_fabric_odoo = df_fabric.copy()

            # 4. Execute SkiData Comparisons
            if recon_mode in ("all", "skidata_vs_odoo"):
                comparisons["skidata_vs_odoo"] = self._compare_datasets(df_skidata_odoo, df_odoo, "SkiData", "Odoo")
            if recon_mode in ("all", "skidata_vs_fabric"):
                comparisons["skidata_vs_fabric"] = self._compare_datasets(df_skidata_fabric, df_fabric, "SkiData", "Fabric")
            if recon_mode in ("all", "fabric_vs_odoo"):
                comparisons["fabric_vs_odoo"] = self._compare_datasets(df_fabric_odoo, df_odoo, "Fabric", "Odoo")

        df_pass_odoo = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
        df_paidpass_loaded = pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])
        paidpass_telemetry: Dict[str, Any] = {}
        pass_odoo_telemetry: Dict[str, Any] = {}
        if recon_mode in ("all", "paidpass_vs_odoo"):
            df_pass_odoo = self._fetch_pass_odoo_safe(start_d, end_d)
            pass_odoo_telemetry = dict(getattr(self.odoo, "last_fetch_telemetry", {}) or {})
            res_pp = self._run_paidpass_vs_odoo(start_d, end_d, df_pass_odoo=df_pass_odoo)
            paidpass_telemetry = dict(getattr(self.paidpass, "last_fetch_telemetry", {}) or {})
            if res_pp is not None:
                comparisons["paidpass_vs_odoo"] = res_pp
                if getattr(self, "_last_paidpass_df", None) is not None:
                    df_paidpass_loaded = self._last_paidpass_df
                if getattr(self, "_last_pass_odoo_df", None) is not None:
                    df_pass_odoo = self._last_pass_odoo_df

        valet_gap = None
        valet_telemetry: Dict[str, Any] = {}
        if recon_mode in ("all", "valet_gap"):
            valet_gap = self._run_valet_gap_recon(start_d, end_d)
            valet_telemetry = dict(getattr(self.valet, "last_fetch_telemetry", {}) or {})

        # 4b. Deterministic Root-Cause Diagnostics Rules Engine
        revenue_summary_df = (
            self._load_revenue_summary_safe(start_d, end_d, source_dir="downloads")
            if recon_mode in ("all", "skidata_vs_fabric")
            else None
        )
        df_odoo_adj, df_fabric_adj = self._probe_adjacent_boundary_frames(
            start_d, end_d, list(comparisons.values())
        )
        if "skidata_vs_odoo" in comparisons:
            self._enrich_comparison_with_diagnostics(
                comparisons["skidata_vs_odoo"],
                df_skidata_odoo,
                df_odoo,
                "SkiData",
                "Odoo",
                scope="skidata_vs_odoo",
                start_d=start_d,
                end_d=end_d,
                telemetry_a=skidata_telemetry,
                telemetry_b=odoo_telemetry,
                raw_skidata_df=df_skidata_raw,
                df_a_adjacent=skidata_adj,
                df_b_adjacent=df_odoo_adj,
            )
        if "skidata_vs_fabric" in comparisons:
            self._enrich_comparison_with_diagnostics(
                comparisons["skidata_vs_fabric"],
                df_skidata_fabric,
                df_fabric,
                "SkiData",
                "Fabric",
                scope="skidata_vs_fabric",
                start_d=start_d,
                end_d=end_d,
                telemetry_a=skidata_telemetry,
                telemetry_b=fabric_telemetry,
                raw_skidata_df=df_skidata_raw,
                revenue_summary_df=revenue_summary_df,
                df_a_adjacent=skidata_adj,
                df_b_adjacent=df_fabric_adj,
            )
        if "fabric_vs_odoo" in comparisons:
            self._enrich_comparison_with_diagnostics(
                comparisons["fabric_vs_odoo"],
                df_fabric_odoo,
                df_odoo,
                "Fabric",
                "Odoo",
                scope="fabric_vs_odoo",
                start_d=start_d,
                end_d=end_d,
                telemetry_a=fabric_telemetry,
                telemetry_b=odoo_telemetry,
                raw_skidata_df=df_skidata_raw,
                df_a_adjacent=df_fabric_adj,
                df_b_adjacent=df_odoo_adj,
            )
        if "paidpass_vs_odoo" in comparisons:
            self._enrich_comparison_with_diagnostics(
                comparisons["paidpass_vs_odoo"],
                df_paidpass_loaded,
                df_pass_odoo,
                "PaidPass",
                "Odoo",
                scope="paidpass_vs_odoo",
                start_d=start_d,
                end_d=end_d,
                telemetry_a=paidpass_telemetry,
                telemetry_b=pass_odoo_telemetry,
            )

        triangulation = (
            triangulate_three_way(df_skidata_odoo, df_odoo, df_fabric_odoo)
            if recon_mode == "all"
            else None
        )
        valet_findings = analyze_valet_gap_root_causes(valet_gap, valet_telemetry)
        comparisons_json = {
            k: self._format_result_for_json(v) for k, v in comparisons.items()
        }
        portfolio_diagnostics = build_portfolio_diagnostics(
            comparisons_json,
            triangulation=triangulation,
            valet_findings=valet_findings,
        )

        # 5. Build and Upload Monthly Audit Excel
        os.makedirs(output_dir, exist_ok=True)
        report_filename = f"Monthly_Reconciliation_{year_month}_{recon_mode}.xlsx"
        report_path = os.path.join(output_dir, report_filename)

        self._export_excel_workbook(
            file_path=report_path,
            title=f"MONTHLY RECONCILIATION AUDIT - {year_month} ({recon_mode.upper()})",
            res_skidata_odoo=comparisons.get("skidata_vs_odoo"),
            res_skidata_fabric=comparisons.get("skidata_vs_fabric"),
            res_fabric_odoo=comparisons.get("fabric_vs_odoo"),
            res_paidpass_odoo=comparisons.get("paidpass_vs_odoo"),
            valet_gap=valet_gap,
            portfolio_diagnostics=portfolio_diagnostics,
        )

        upload_result = {}
        try:
            upload_result = self.sharepoint.upload_recon_output(report_path)
        except Exception as e_up:
            logger.warning(f"SharePoint upload failed or mocked: {e_up}")

        monthly_out: Dict[str, Any] = {
            "mode": "monthly",
            "month": year_month,
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "execution_time": exec_time.isoformat(),
            "report_file": report_filename,
            "sharepoint_url": upload_result.get("webUrl", ""),
            "comparisons": comparisons_json,
            "diagnostics": portfolio_diagnostics,
        }
        if valet_gap is not None:
            monthly_out["valet_gap"] = valet_gap
        return monthly_out

    @staticmethod
    def _format_result_for_json(res: Dict[str, Any]) -> Dict[str, Any]:
        """Converts DataFrames to JSON-serializable dictionaries for web dashboard."""
        daily_records = res["daily_matrix"].copy()
        if "Date" in daily_records.columns:
            daily_records["Date"] = daily_records["Date"].astype(str)

        if "missing_in_b_enriched" in res:
            missing_b_records = res["missing_in_b_enriched"]
        else:
            missing_b = res["missing_in_b"].head(100).copy()
            if "Date" in missing_b.columns:
                missing_b["Date"] = missing_b["Date"].astype(str)
            missing_b_records = missing_b.to_dict(orient="records")

        if "missing_in_a_enriched" in res:
            missing_a_records = res["missing_in_a_enriched"]
        else:
            missing_a = res["missing_in_a"].head(100).copy()
            if "Date" in missing_a.columns:
                missing_a["Date"] = missing_a["Date"].astype(str)
            missing_a_records = missing_a.to_dict(orient="records")

        return {
            "name": res["comparison"],
            "summary": res["summary"],
            "daily_matrix": daily_records.to_dict(orient="records"),
            "missing_in_b_sample": missing_b_records,
            "missing_in_a_sample": missing_a_records,
            "missing_in_b_count": len(res["missing_in_b"]),
            "missing_in_a_count": len(res["missing_in_a"]),
            "diagnostics": res.get("diagnostics") or {},
            "mall_matrix": res.get("mall_matrix") or [],
        }

    @staticmethod
    def _export_excel_workbook(
        file_path: str,
        title: str,
        res_skidata_odoo: Optional[Dict[str, Any]] = None,
        res_skidata_fabric: Optional[Dict[str, Any]] = None,
        res_fabric_odoo: Optional[Dict[str, Any]] = None,
        res_paidpass_odoo: Optional[Dict[str, Any]] = None,
        location_comparison: Optional[Dict[str, Any]] = None,
        valet_gap: Optional[Dict[str, Any]] = None,
        portfolio_diagnostics: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Builds a formatted multi-tab Excel workbook with executive summary, diagnostics, and detail tabs."""
        wb = openpyxl.Workbook()
        ws_exec = wb.active
        ws_exec.title = "Executive Summary"

        # Styles
        header_font = Font(name="Calibri", size=14, bold=True, color="1A237E")
        sub_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        fill_navy = PatternFill(start_color="1A237E", end_color="1A237E", fill_type="solid")
        fill_green = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
        fill_amber = PatternFill(start_color="FFF3E0", end_color="FFF3E0", fill_type="solid")
        fill_red = PatternFill(start_color="FFEBEE", end_color="FFEBEE", fill_type="solid")

        ws_exec.cell(row=1, column=1, value=title).font = header_font
        ws_exec.cell(row=2, column=1, value=f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}").font = Font(size=10, italic=True)

        ws_exec.cell(row=4, column=1, value="Comparison Domain").fill = fill_navy
        ws_exec.cell(row=4, column=1).font = sub_font
        ws_exec.cell(row=4, column=2, value="Total Days").fill = fill_navy
        ws_exec.cell(row=4, column=2).font = sub_font
        ws_exec.cell(row=4, column=3, value="100% In Sync Days").fill = fill_navy
        ws_exec.cell(row=4, column=3).font = sub_font
        ws_exec.cell(row=4, column=4, value="Mismatched Days").fill = fill_navy
        ws_exec.cell(row=4, column=4).font = sub_font
        ws_exec.cell(row=4, column=5, value="Ticket Variance").fill = fill_navy
        ws_exec.cell(row=4, column=5).font = sub_font
        ws_exec.cell(row=4, column=6, value="Revenue Variance (SAR)").fill = fill_navy
        ws_exec.cell(row=4, column=6).font = sub_font
        ws_exec.cell(row=4, column=7, value="Parity %").fill = fill_navy
        ws_exec.cell(row=4, column=7).font = sub_font

        row_idx = 5
        active_comps = [c for c in [res_skidata_odoo, res_skidata_fabric, res_fabric_odoo, res_paidpass_odoo] if c]

        for comp in active_comps:
            s = comp["summary"]
            ws_exec.cell(row=row_idx, column=1, value=comp["comparison"]).font = Font(bold=True)
            ws_exec.cell(row=row_idx, column=2, value=s["total_days"])
            ws_exec.cell(row=row_idx, column=3, value=s["matched_days"])
            ws_exec.cell(row=row_idx, column=4, value=s["mismatched_days"])
            ws_exec.cell(row=row_idx, column=5, value=s["total_ticket_variance"])
            ws_exec.cell(row=row_idx, column=6, value=s["total_revenue_variance"])
            ws_exec.cell(row=row_idx, column=7, value=f"{s['parity_percentage']}%")

            fill = fill_green if s["mismatched_days"] == 0 else fill_amber
            for c in range(1, 8):
                ws_exec.cell(row=row_idx, column=c).fill = fill
            row_idx += 1

        # Add Root-Cause Diagnostics Summary on Executive Summary
        if portfolio_diagnostics:
            row_idx += 1
            ws_exec.cell(row=row_idx, column=1, value="Root-Cause Diagnostics Hub (Rule-Based)").font = header_font
            row_idx += 1
            ws_exec.cell(row=row_idx, column=1, value="Overall Status").font = Font(bold=True)
            ws_exec.cell(row=row_idx, column=2, value=str(portfolio_diagnostics.get("overall_health", "UNKNOWN")))
            ws_exec.cell(row=row_idx, column=3, value="Findings").font = Font(bold=True)
            ws_exec.cell(row=row_idx, column=4, value=int(portfolio_diagnostics.get("findings_count", 0) or 0))
            ws_exec.cell(row=row_idx, column=5, value="Critical / High").font = Font(bold=True)
            ws_exec.cell(
                row=row_idx,
                column=6,
                value=f"{portfolio_diagnostics.get('critical_count', 0)} Critical / {portfolio_diagnostics.get('high_count', 0)} High",
            )
            diag_fill = (
                fill_green
                if portfolio_diagnostics.get("overall_health") == "ALL_CLEAR"
                else (fill_red if int(portfolio_diagnostics.get("critical_count", 0) or 0) > 0 else fill_amber)
            )
            for c in range(1, 8):
                ws_exec.cell(row=row_idx, column=c).fill = diag_fill
            row_idx += 1
            ws_exec.cell(row=row_idx, column=1, value="Headline").font = Font(bold=True)
            ws_exec.cell(row=row_idx, column=2, value=str(portfolio_diagnostics.get("headline", "")))
            row_idx += 1
            tri = portfolio_diagnostics.get("triangulation") or {}
            if tri:
                ws_exec.cell(row=row_idx, column=1, value="3-Way Triangulation").font = Font(bold=True)
                ws_exec.cell(row=row_idx, column=2, value=str(tri.get("summary", "")))
                row_idx += 1

        for col in ws_exec.columns:
            max_len = max((len(str(cell.value or "")) for cell in col), default=12)
            col_letter = get_column_letter(col[0].column)
            ws_exec.column_dimensions[col_letter].width = min(max(max_len + 3, 14), 55)

        # Add detailed tabs for each comparison
        for comp in active_comps:
            tab_name = comp["comparison"][:30].replace(" ", "_")
            ws = wb.create_sheet(title=tab_name)

            # Daily matrix
            ws.cell(row=1, column=1, value=f"{comp['comparison']} - Daily Matrix").font = header_font
            df_daily = comp["daily_matrix"]

            cols = [
                "Date",
                f"{comp['name_a']} Tickets",
                f"{comp['name_b']} Tickets",
                "Diff Tickets",
                f"{comp['name_a']} Revenue (SAR)",
                f"{comp['name_b']} Revenue (SAR)",
                "Diff Revenue (SAR)",
                "Status",
            ]
            for col_idx, col_name in enumerate(cols, start=1):
                cell = ws.cell(row=3, column=col_idx, value=col_name)
                cell.fill = fill_navy
                cell.font = sub_font

            for r_i, r in df_daily.iterrows():
                ws.cell(row=r_i + 4, column=1, value=str(r["Date"]))
                ws.cell(row=r_i + 4, column=2, value=r["Tickets_A"])
                ws.cell(row=r_i + 4, column=3, value=r["Tickets_B"])
                ws.cell(row=r_i + 4, column=4, value=r["Diff_Tickets"])
                ws.cell(row=r_i + 4, column=5, value=r["Revenue_A"])
                ws.cell(row=r_i + 4, column=6, value=r["Revenue_B"])
                ws.cell(row=r_i + 4, column=7, value=r["Diff_Revenue"])
                ws.cell(row=r_i + 4, column=8, value=r["Status"])

            # Auto-fit columns
            for col in ws.columns:
                max_len = max(len(str(cell.value or "")) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

        # Add Location vs 3-Week Same-Day Comparison tab when available
        if location_comparison and location_comparison.get("rows"):
            ws_loc = wb.create_sheet(title="Location_vs_3Wk_Avg")
            t_date = location_comparison.get("target_date", "")
            p_dates = location_comparison.get("past_dates", {})
            ws_loc.cell(
                row=1,
                column=1,
                value=f"Compare Current ({t_date}) vs Past 3 Weeks by Location (Odoo ERP)",
            ).font = header_font

            loc_cols = [
                "Location (Mall)",
                f"Current Tickets ({t_date})",
                f"Current SAR ({t_date})",
                f"Wk-1 Tickets ({p_dates.get('week_1', '')})",
                f"Wk-1 SAR ({p_dates.get('week_1', '')})",
                f"Wk-2 Tickets ({p_dates.get('week_2', '')})",
                f"Wk-2 SAR ({p_dates.get('week_2', '')})",
                f"Wk-3 Tickets ({p_dates.get('week_3', '')})",
                f"Wk-3 SAR ({p_dates.get('week_3', '')})",
                "3-Wk Avg Tickets",
                "3-Wk Avg SAR",
                "Tickets Dev %",
                "Revenue Dev %",
                "Performance Status",
            ]
            for c_idx, c_name in enumerate(loc_cols, start=1):
                cell = ws_loc.cell(row=3, column=c_idx, value=c_name)
                cell.fill = fill_navy
                cell.font = sub_font

            for r_offset, r in enumerate(location_comparison["rows"], start=4):
                vals = [
                    r["mall_name"],
                    r["current_tickets"],
                    r["current_revenue"],
                    r["week1_tickets"],
                    r["week1_revenue"],
                    r["week2_tickets"],
                    r["week2_revenue"],
                    r["week3_tickets"],
                    r["week3_revenue"],
                    r["avg_3w_tickets"],
                    r["avg_3w_revenue"],
                    f"{r['ticket_deviation_pct']:+.2f}%",
                    f"{r['revenue_deviation_pct']:+.2f}%",
                    r["performance_status"],
                ]
                row_fill = fill_red if r["is_flagged"] else fill_green
                for c_idx, v in enumerate(vals, start=1):
                    cell = ws_loc.cell(row=r_offset, column=c_idx, value=v)
                    cell.fill = row_fill
                    if r["is_total"] or r["is_flagged"]:
                        cell.font = Font(bold=True, color="991B1B" if r["is_flagged"] else "065F46")

            for col in ws_loc.columns:
                max_len = max(len(str(cell.value or "")) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws_loc.column_dimensions[col_letter].width = max(max_len + 3, 14)

        # Add Valet Gap By Property & Ticket Drilldown tabs when available
        if valet_gap and valet_gap.get("by_property"):
            ws_vp = wb.create_sheet(title="Valet_Gap_By_Property")
            ws_vp.cell(row=1, column=1, value="PASS Valet vs. Live Odoo ERP - Gap by Property").font = header_font
            vp_cols = [
                "Property",
                "PASS Tickets",
                "PASS SAR",
                "Odoo Invoices",
                "Odoo SAR",
                "Matched",
                "Missing",
                "Duplicate",
                "Wrong Amount",
                "Wrong Day",
                "Extra in Odoo",
                "Net Diff",
                "Status",
            ]
            for c_idx, c_name in enumerate(vp_cols, start=1):
                cell = ws_vp.cell(row=3, column=c_idx, value=c_name)
                cell.fill = fill_navy
                cell.font = sub_font

            for r_off, r in enumerate(valet_gap["by_property"], start=4):
                vals = [
                    r["property_name"],
                    r["pass_tickets"],
                    r["pass_revenue"],
                    r["odoo_invoices"],
                    r["odoo_revenue"],
                    r["matched"],
                    r["missing"],
                    r["duplicate"],
                    r["wrong_amount"],
                    r["wrong_day"],
                    r["extra_in_odoo"],
                    r["net_diff"],
                    r["status"],
                ]
                r_fill = fill_green if r["gap_total"] == 0 else fill_amber
                for c_idx, v in enumerate(vals, start=1):
                    cell = ws_vp.cell(row=r_off, column=c_idx, value=v)
                    cell.fill = r_fill
                    if r.get("is_total"):
                        cell.font = Font(bold=True)

            for col in ws_vp.columns:
                max_len = max(len(str(cell.value or "")) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws_vp.column_dimensions[col_letter].width = max(max_len + 3, 14)

            if valet_gap.get("gap_tickets_sample"):
                ws_vt = wb.create_sheet(title="Valet_Gap_Tickets")
                ws_vt.cell(row=1, column=1, value="Valet Gap Ticket-Level Drilldown").font = header_font
                vt_cols = [
                    "Gap Type",
                    "Property",
                    "Ticket Sequence",
                    "PASS Date",
                    "Odoo Date",
                    "PASS SAR",
                    "Odoo SAR",
                    "Odoo Invoice",
                    "Detail",
                ]
                for c_idx, c_name in enumerate(vt_cols, start=1):
                    cell = ws_vt.cell(row=3, column=c_idx, value=c_name)
                    cell.fill = fill_navy
                    cell.font = sub_font

                for r_off, t in enumerate(valet_gap["gap_tickets_sample"], start=4):
                    t_vals = [
                        t.get("gap_type", ""),
                        t.get("property_name", ""),
                        t.get("ticket_sequence", ""),
                        t.get("pass_date", ""),
                        t.get("odoo_date", ""),
                        t.get("pass_amount", 0.0),
                        t.get("odoo_amount", 0.0),
                        t.get("invoice_number", ""),
                        t.get("detail", ""),
                    ]
                    for c_idx, v in enumerate(t_vals, start=1):
                        ws_vt.cell(row=r_off, column=c_idx, value=v)

                for col in ws_vt.columns:
                    max_len = max(len(str(cell.value or "")) for cell in col)
                    col_letter = get_column_letter(col[0].column)
                    ws_vt.column_dimensions[col_letter].width = max(max_len + 3, 14)

        # Add Root-Cause Diagnostics tab (ranked findings across all systems)
        if portfolio_diagnostics and portfolio_diagnostics.get("findings"):
            ws_diag = wb.create_sheet(title="Root_Cause_Diagnostics")
            ws_diag.cell(
                row=1,
                column=1,
                value="Root-Cause Diagnostics Engine Findings (Deterministic Rules)",
            ).font = header_font
            ws_diag.cell(
                row=2,
                column=1,
                value=str(portfolio_diagnostics.get("headline", "")),
            ).font = Font(size=10, italic=True)

            diag_cols = [
                "Severity",
                "Scope",
                "Rule Code",
                "Category",
                "Mall Name",
                "Date(s)",
                "Impact Tickets",
                "Impact Revenue (SAR)",
                "Variance Share %",
                "Diagnosis Title",
                "Explanation",
                "Recommended Action",
            ]
            for c_idx, c_name in enumerate(diag_cols, start=1):
                cell = ws_diag.cell(row=4, column=c_idx, value=c_name)
                cell.fill = fill_navy
                cell.font = sub_font

            for r_off, f_item in enumerate(portfolio_diagnostics["findings"], start=5):
                sev = str(f_item.get("severity", "INFO"))
                row_vals = [
                    sev,
                    f_item.get("scope", ""),
                    f_item.get("rule_code", ""),
                    f_item.get("category", ""),
                    f_item.get("mall_name", "Portfolio"),
                    f_item.get("date", ""),
                    int(f_item.get("impact_tickets", 0) or 0),
                    float(f_item.get("impact_revenue", 0.0) or 0.0),
                    float(f_item.get("share_of_variance_pct", 0.0) or 0.0),
                    f_item.get("title", ""),
                    f_item.get("explanation", ""),
                    f_item.get("recommended_action", ""),
                ]
                s_fill = fill_red if sev == "CRITICAL" else (fill_amber if sev == "HIGH" else fill_green)
                for c_idx, v in enumerate(row_vals, start=1):
                    c = ws_diag.cell(row=r_off, column=c_idx, value=v)
                    c.fill = s_fill
                    if sev in ("CRITICAL", "HIGH") and c_idx == 1:
                        c.font = Font(bold=True, color="991B1B" if sev == "CRITICAL" else "92400E")

            for col in ws_diag.columns:
                max_len = max((len(str(cell.value or "")) for cell in col), default=12)
                col_letter = get_column_letter(col[0].column)
                ws_diag.column_dimensions[col_letter].width = min(max(max_len + 3, 14), 55)

        # Add Mall_Parity_Matrix tab combining Date x Mall breakdowns
        mall_rows_all: List[Dict[str, Any]] = []
        for comp in active_comps:
            comp_label = comp.get("comparison", "")
            df_mm = comp.get("mall_matrix_df")
            mm_records = df_mm.to_dict(orient="records") if (df_mm is not None and not df_mm.empty) else (comp.get("mall_matrix") or [])
            for mr in mm_records:
                mall_rows_all.append({"Comparison": comp_label, **mr})

        if mall_rows_all:
            ws_mm = wb.create_sheet(title="Mall_Parity_Matrix")
            ws_mm.cell(
                row=1,
                column=1,
                value="Per-Mall Daily Parity & Variance Matrix",
            ).font = header_font
            mm_cols = [
                "Comparison",
                "Date",
                "Mall Name",
                "Tickets A",
                "Tickets B",
                "Diff Tickets",
                "Revenue A (SAR)",
                "Revenue B (SAR)",
                "Diff Revenue (SAR)",
                "3W Baseline Tickets",
                "Status",
                "Primary Reason",
            ]
            for c_idx, c_name in enumerate(mm_cols, start=1):
                cell = ws_mm.cell(row=3, column=c_idx, value=c_name)
                cell.fill = fill_navy
                cell.font = sub_font

            for r_off, mr in enumerate(mall_rows_all, start=4):
                st = str(mr.get("Status", ""))
                row_vals = [
                    mr.get("Comparison", ""),
                    str(mr.get("Date", "")),
                    mr.get("Mall_Name", ""),
                    int(mr.get("Tickets_A", 0) or 0),
                    int(mr.get("Tickets_B", 0) or 0),
                    int(mr.get("Diff_Tickets", 0) or 0),
                    float(mr.get("Revenue_A", 0.0) or 0.0),
                    float(mr.get("Revenue_B", 0.0) or 0.0),
                    float(mr.get("Diff_Revenue", 0.0) or 0.0),
                    float(mr.get("Baseline_Tickets", 0.0) or 0.0),
                    st,
                    mr.get("Primary_Reason_Label", mr.get("Primary_Reason_Code", "")),
                ]
                m_fill = fill_green if st == "MATCH" else (fill_red if "MISSING" in st or "SMALL" in st else fill_amber)
                for c_idx, v in enumerate(row_vals, start=1):
                    ws_mm.cell(row=r_off, column=c_idx, value=v).fill = m_fill

            for col in ws_mm.columns:
                max_len = max((len(str(cell.value or "")) for cell in col), default=12)
                col_letter = get_column_letter(col[0].column)
                ws_mm.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 42)

        wb.save(file_path)
        logger.info(f"Reconciliation Excel workbook saved: {file_path}")
