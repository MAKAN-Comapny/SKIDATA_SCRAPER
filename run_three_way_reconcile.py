"""
run_three_way_reconcile.py - CLI Runner for 3-Way Reconciliation.

Usage:
  # Daily automated 15-day rolling reconciliation (cron / workflow)
  python run_three_way_reconcile.py --mode daily --days 15

  # Historical on-demand monthly reconciliation
  python run_three_way_reconcile.py --mode monthly --month 2026-10 --recon-mode all

Features:
  - Fetches from SharePoint 'Ski Data 5' (daily) or 'Recon_Input' (monthly)
  - Fetches Odoo invoices via Azure Function API
  - Fetches Fabric warehouse data
  - Performs high-performance vectorized 3-way reconciliation
  - Pre-transforms SkiData with Odoo rules before comparing with Odoo
  - Automatically exports formatted multi-tab Excel workbook
  - Automatically uploads report to SharePoint folder 'Recon_Output(Daily + Monthly)'
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime

from notifier import dispatch_location_deviation_alert, dispatch_three_way_diagnostics_alert
from three_way_recon_engine import ThreeWayReconEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("run_three_way_reconcile")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run 3-Way Reconciliation (SkiData ⟷ Odoo ERP ⟷ Fabric Lakehouse)"
    )
    parser.add_argument(
        "--mode",
        choices=["daily", "monthly"],
        default="daily",
        help="Reconciliation mode: 'daily' (15-day rolling) or 'monthly' (historical month)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=15,
        help="Number of rolling days for daily mode (default: 15)",
    )
    parser.add_argument(
        "--target-date",
        type=str,
        default="",
        help="Target end date (YYYY-MM-DD). If omitted, defaults to yesterday.",
    )
    parser.add_argument(
        "--month",
        type=str,
        default="",
        help="Target month for monthly mode in YYYY-MM format (e.g. 2026-10)",
    )
    parser.add_argument(
        "--recon-mode",
        choices=["all", "skidata_vs_odoo", "skidata_vs_fabric", "fabric_vs_odoo", "paidpass_vs_odoo", "valet_gap"],
        default="all",
        help="Comparison subset for monthly mode (default: 'all')",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="reconciliation_reports",
        help="Local directory to store generated Excel workbooks",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Force mock mode for local testing without network access",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate reports without sending email notifications",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    logger.info("=" * 80)
    logger.info("MAKAN PARKING: 3-WAY RECONCILIATION ENGINE RUNNER")
    logger.info("=" * 80)
    logger.info(f"Execution Mode: {args.mode.upper()}")

    engine = ThreeWayReconEngine(mock_mode=args.mock)

    if args.mode == "daily":
        target_end_date = None
        if args.target_date:
            try:
                target_end_date = datetime.strptime(args.target_date, "%Y-%m-%d").date()
            except ValueError:
                logger.error(f"Invalid date format for --target-date: {args.target_date}. Expected YYYY-MM-DD.")
                return 1

        logger.info(f"Running Daily {args.days}-Day Rolling Reconciliation...")
        result = engine.run_daily_15days_recon(
            days=args.days,
            target_end_date=target_end_date,
            output_dir=args.output_dir,
        )

        logger.info("Daily Reconciliation Completed Successfully!")
        logger.info(f"Report File: {result.get('report_file')}")
        logger.info(f"SharePoint URL: {result.get('sharepoint_url')}")

        for comp_key, comp_data in result.get("comparisons", {}).items():
            summary = comp_data.get("summary", {})
            logger.info(
                f"  [{comp_key}] Parity: {summary.get('parity_percentage')}% | "
                f"Matched: {summary.get('matched_days')}/{summary.get('total_days')} Days | "
                f"Ticket Variance: {summary.get('total_ticket_variance')} | "
                f"Rev Variance: {summary.get('total_revenue_variance')} SAR"
            )

        # Log deterministic root-cause diagnostics summary
        diag = result.get("diagnostics") or {}
        if diag:
            logger.info(
                f"Root-Cause Diagnostics: Health={diag.get('overall_health')} | "
                f"Findings={diag.get('findings_count', 0)} "
                f"(Critical={diag.get('critical_count', 0)}, High={diag.get('high_count', 0)})"
            )
            logger.info(f"  Headline: {diag.get('headline', '')}")
            for df_item in (diag.get("findings") or [])[:5]:
                logger.info(
                    f"  - [{df_item.get('severity')}] {df_item.get('rule_code')} "
                    f"({df_item.get('mall_name')} | {df_item.get('date') or 'window'}): {df_item.get('title')}"
                )
            if int(diag.get("critical_count", 0) or 0) > 0 or int(diag.get("high_count", 0) or 0) > 0:
                os.makedirs(args.output_dir, exist_ok=True)
                diag_preview_html = os.path.join(
                    args.output_dir,
                    f"Three_Way_Diagnostics_Alert_{result.get('end_date', 'latest')}.html",
                )
                try:
                    dispatch_three_way_diagnostics_alert(
                        result=result,
                        attachment_path=result.get("report_path"),
                        dry_run=args.dry_run,
                        output_html_path=diag_preview_html,
                    )
                except Exception as exc_diag_mail:
                    logger.warning(f"Diagnostics alert email dispatch failed cleanly: {exc_diag_mail}")

        # Log & notify on Location vs 3-Week Same-Day Comparison
        loc_comp = result.get("location_comparison") or {}
        if loc_comp.get("rows"):
            logger.info(
                f"Location vs 3-Week Avg ({loc_comp.get('target_date')} {loc_comp.get('target_weekday')}): "
                f"Flagged={loc_comp.get('flagged_count', 0)}, HasAlert={loc_comp.get('has_alert', False)}"
            )
            for lr in loc_comp["rows"]:
                logger.info(
                    f"  - {lr['mall_name']}: Cur={lr['current_tickets']} ({lr['current_revenue']:,.2f} SAR) | "
                    f"3W Avg={lr['avg_3w_tickets']} ({lr['avg_3w_revenue']:,.2f} SAR) | "
                    f"{lr['performance_status']}"
                )
            if loc_comp.get("has_alert"):
                os.makedirs(args.output_dir, exist_ok=True)
                preview_html = os.path.join(
                    args.output_dir,
                    f"Location_Deviation_Alert_{loc_comp.get('target_date', 'latest')}.html",
                )
                try:
                    dispatch_location_deviation_alert(
                        loc_comp=loc_comp,
                        attachment_path=result.get("report_path"),
                        dry_run=args.dry_run,
                        output_html_path=preview_html,
                        diagnostics=diag,
                    )
                except Exception as exc_mail:
                    logger.warning(f"Location deviation email dispatch failed cleanly: {exc_mail}")

    elif args.mode == "monthly":
        if not args.month:
            logger.error("--month (YYYY-MM) is required when running in 'monthly' mode.")
            return 1

        logger.info(f"Running Monthly Reconciliation for {args.month} (Mode: {args.recon_mode})...")
        result = engine.run_monthly_recon(
            year_month=args.month,
            recon_mode=args.recon_mode,
            output_dir=args.output_dir,
        )

        logger.info("Monthly Reconciliation Completed Successfully!")
        logger.info(f"Report File: {result.get('report_file')}")
        logger.info(f"SharePoint URL: {result.get('sharepoint_url')}")

        for comp_key, comp_data in result.get("comparisons", {}).items():
            summary = comp_data.get("summary", {})
            logger.info(
                f"  [{comp_key}] Parity: {summary.get('parity_percentage')}% | "
                f"Ticket Variance: {summary.get('total_ticket_variance')} | "
                f"Rev Variance: {summary.get('total_revenue_variance')} SAR"
            )

        diag_m = result.get("diagnostics") or {}
        if diag_m:
            logger.info(
                f"Monthly Diagnostics: Health={diag_m.get('overall_health')} | "
                f"Findings={diag_m.get('findings_count', 0)} | {diag_m.get('headline', '')}"
            )

    # Save JSON summary report for Vercel Portal consumption
    os.makedirs(args.output_dir, exist_ok=True)
    json_path = os.path.join(args.output_dir, "latest_recon_result.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, default=str)
    logger.info(f"Reconciliation JSON summary saved: {json_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
