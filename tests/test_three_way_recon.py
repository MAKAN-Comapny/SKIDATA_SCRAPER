"""
test_three_way_recon.py - Comprehensive Unit & Integration Tests for 3-Way Reconciliation.
"""

from __future__ import annotations

import os

# Enable mock mode for fast and deterministic unit testing
os.environ["MOCK_RECON"] = "true"
os.environ["MOCK_ODOO"] = "true"
os.environ["MOCK_SHAREPOINT"] = "true"

import shutil
import tempfile
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pandas as pd
from starlette.testclient import TestClient

from fabric_reader import FabricReader, _match_column
from notifier import build_location_comparison_html
from odoo_reader import OdooReader, resolve_mall_from_ticket_sequence
from portal_server import app, engine
from sharepoint_recon_io import SharePointReconIO
from skidata_trans_processor import SkiDataTransactionProcessor
from three_way_recon_engine import ThreeWayReconEngine


class TestSkiDataTransactionProcessor(unittest.TestCase):
    """Tests for SkiData transaction processing and Odoo pre-transformation."""

    def setUp(self):
        self.sample_data = pd.DataFrame({
            "Facility": ["Mall 1", "Mall 1", "Mall 1", "Mall 2"],
            "Car Park": ["CP1", "CP1", "CP1", "CP2"],
            "Entry Date/Time": ["2026-10-15 10:00:00", "2026-10-15 11:00:00", "2026-10-15 12:00:00", "2026-10-16 09:00:00"],
            "Exit Date/Time": ["2026-10-15 12:30:00", "2026-10-15 13:00:00", "2026-10-15 14:00:00", "2026-10-16 11:00:00"],
            "Serial Number": ["TKT1001", "TKT1002", "TKT1001", "TKT1003"],  # TKT1001 is duplicate
            "Payment": [40.0, 0.0, 40.0, 15.0],  # TKT1002 is 0 payment
            "Extra Column": ["junk1", "junk2", "junk3", "junk4"],
        })

    def test_transform_for_odoo_comparison(self):
        """Verifies Payment > 0 filtering and intra-file deduplication."""
        transformed = SkiDataTransactionProcessor.transform_for_odoo_comparison(self.sample_data)

        # 1. Zero payment ticket TKT1002 must be removed
        self.assertNotIn("TKT1002", transformed["Ticket_Number"].values)

        # 2. Duplicate TKT1001 must be deduplicated to exactly 1 record
        tkt1001_count = (transformed["Ticket_Number"] == "TKT1001").sum()
        self.assertEqual(tkt1001_count, 1)

        # 3. Required columns must be present
        self.assertIn("Ticket_Number", transformed.columns)
        self.assertIn("Date", transformed.columns)
        self.assertIn("Payment", transformed.columns)

        # 4. Total tickets remaining should be 2 (TKT1001 and TKT1003)
        self.assertEqual(len(transformed), 2)

    def test_prepare_for_fabric_comparison(self):
        """Verifies Fabric preparation maintains all valid records."""
        prepared = SkiDataTransactionProcessor.prepare_for_fabric_comparison(self.sample_data)
        self.assertEqual(len(prepared), 4)
        self.assertIn("Ticket_Number", prepared.columns)
        self.assertIn("Date", prepared.columns)

    def test_load_transactions_no_duplicate_car_park_columns(self):
        """Regression test: Excel containing both Facility and Car Park must not fail with duplicate index ValueError."""
        tmp_dir = tempfile.mkdtemp()
        try:
            xlsx_path = os.path.join(tmp_dir, "dup_cols_test.xlsx")
            df_in = pd.DataFrame({
                "Facility": ["View Mall", "Alnoor Mall", "Mall of Arabia"],
                "Car Park": ["View Mall", "Alnoor Mall", "Mall of Arabia"],
                "Entry Date/Time": ["2026-11-29 10:00:00", "2026-11-29 11:00:00", "2026-11-29 12:00:00"],
                "Exit Date/Time": ["2026-11-29 12:00:00", "2026-11-29 13:00:00", "2026-11-29 14:00:00"],
                "Serial Number": ["3307202010502400001", "3307202010502800002", "3307202010502700003"],
                "Payment": [10.0, 0.0, 20.0],
            })
            df_in.to_excel(xlsx_path, index=False)

            loaded = SkiDataTransactionProcessor.load_transactions_file(xlsx_path)
            self.assertEqual(list(loaded.columns).count("Car Park"), 1)
            transformed = SkiDataTransactionProcessor.transform_for_odoo_comparison(loaded)
            self.assertEqual(len(transformed), 2)
            self.assertEqual(
                set(transformed["Mall_Name"].tolist()),
                {"01 - The View Mall Riyadh", "03 - Arab Mall Jeddah"},
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_transaction_date_prioritized_over_exit_and_entry(self):
        """Midnight-crossing tickets must align to Transaction Date/Time (matching Odoo & Fabric)."""
        tmp_dir = tempfile.mkdtemp()
        try:
            xlsx_path = os.path.join(tmp_dir, "midnight_test.xlsx")
            df_in = pd.DataFrame({
                "Car Park": ["View Mall", "Mall of Arabia"],
                "Entry Date/Time": ["2026-11-26 20:00:00", "2026-11-26 21:00:00"],
                "Exit Date/Time": ["2026-11-27 00:05:00", "2026-11-26 23:59:00"],
                "Transaction Date/Time": ["2026-11-26 23:58:00", "2026-11-27 00:02:00"],
                "Serial Number": ["3307202010502400001", "3307202010502700002"],
                "Payment": [20.0, 10.0],
            })
            df_in.to_excel(xlsx_path, index=False)

            loaded = SkiDataTransactionProcessor.load_transactions_file(xlsx_path)
            transformed = SkiDataTransactionProcessor.transform_for_odoo_comparison(loaded)
            dates_by_tkt = dict(zip(transformed["Ticket_Number"], transformed["Date"]))
            self.assertEqual(dates_by_tkt["3307202010502400001"], "2026-11-26")
            self.assertEqual(dates_by_tkt["3307202010502700002"], "2026-11-27")

            # Verify FabricReader picks Transaction_Date_Time over Entry_Date_Time
            fact_cols = [
                "Entry_Date_Time",
                "Exit_Date_Time",
                "Serial_Number",
                "Payment",
                "Transaction_Date_Time",
                "datekey",
            ]
            chosen = _match_column(
                fact_cols,
                [
                    "date",
                    "transaction date/time",
                    "transaction_date_time",
                    "transactiondate",
                    "trandate",
                    "exit date/time",
                    "exit_date_time",
                    "exit date",
                    "datekey",
                    "entry date/time",
                    "entry_date_time",
                    "entry date",
                ],
            )
            self.assertEqual(chosen, "Transaction_Date_Time")

            # Verify get_ticket_details_range shifts Fabric UTC Transaction_Date_Time by +3h AST
            fr = FabricReader(mock_mode=False)
            captured_sql = []
            with patch.object(fr, "get_schema_tables", return_value=["FactParking", "DimLocation"]):
                with patch.object(
                    fr,
                    "_get_table_columns",
                    side_effect=[
                        ["Entry_Date_Time", "Exit_Date_Time", "Serial_Number", "Payment", "Transaction_Date_Time", "Location_ID"],
                        ["Location_ID", "Location_Name"],
                    ],
                ):
                    with patch.object(
                        fr,
                        "execute_query",
                        side_effect=lambda sql: captured_sql.append(sql) or pd.DataFrame(columns=["Ticket_Number", "Date", "In_Time", "Out_Time", "Payment", "Mall_Name"]),
                    ):
                        fr.get_ticket_details_range(date(2026, 11, 18), date(2026, 12, 2))
            self.assertTrue(len(captured_sql) == 1)
            self.assertIn("DATEADD(hour, 3, TRY_CAST(r.[Transaction_Date_Time] AS DATETIME2))", captured_sql[0])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class TestThreeWayReconEngine(unittest.TestCase):
    """Tests for core 3-way reconciliation logic."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.engine = ThreeWayReconEngine(mock_mode=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_compare_datasets_perfect_match(self):
        """Tests that identical datasets yield 100% parity."""
        df_a = pd.DataFrame({
            "Ticket_Number": ["T1", "T2", "T3"],
            "Date": ["2026-10-15", "2026-10-15", "2026-10-16"],
            "Payment": [10.0, 20.0, 30.0],
        })
        df_b = df_a.copy()

        res = ThreeWayReconEngine._compare_datasets(df_a, df_b, "SystemA", "SystemB")

        summary = res["summary"]
        self.assertEqual(summary["total_ticket_variance"], 0)
        self.assertEqual(summary["total_revenue_variance"], 0.0)
        self.assertEqual(summary["parity_percentage"], 100.0)
        self.assertEqual(len(res["missing_in_b"]), 0)
        self.assertEqual(len(res["missing_in_a"]), 0)

    def test_compare_datasets_with_variance(self):
        """Tests that missing tickets and revenue variance are properly isolated."""
        df_a = pd.DataFrame({
            "Ticket_Number": ["T1", "T2", "T3"],
            "Date": ["2026-10-15", "2026-10-15", "2026-10-16"],
            "Payment": [10.0, 20.0, 30.0],
        })
        df_b = pd.DataFrame({
            "Ticket_Number": ["T1", "T2", "T4"],  # T3 missing, T4 extra
            "Date": ["2026-10-15", "2026-10-15", "2026-10-16"],
            "Payment": [10.0, 20.0, 25.0],
        })

        res = ThreeWayReconEngine._compare_datasets(df_a, df_b, "SkiData", "Odoo")

        # Missing in B (Odoo) should be T3
        missing_b_tickets = res["missing_in_b"]["Ticket_Number"].tolist()
        self.assertIn("T3", missing_b_tickets)

        # Missing in A (SkiData) should be T4
        missing_a_tickets = res["missing_in_a"]["Ticket_Number"].tolist()
        self.assertIn("T4", missing_a_tickets)

    def test_fabric_vs_odoo_filtering_logic(self):
        """Verifies that free exits in Fabric are excluded when comparing with Odoo."""
        df_fabric_mock = pd.DataFrame({
            "Ticket_Number": ["T1", "T2", "T3_FREE", "T1"],  # T1 duplicate, T3_FREE is 0 payment
            "Date": ["2026-10-15", "2026-10-15", "2026-10-15", "2026-10-15"],
            "Payment": [40.0, 20.0, 0.0, 40.0],
        })
        df_odoo_mock = pd.DataFrame({
            "Ticket_Number": ["T1", "T2"],
            "Date": ["2026-10-15", "2026-10-15"],
            "Payment": [40.0, 20.0],
        })

        # Apply transformation
        df_fabric_odoo = (
            df_fabric_mock[df_fabric_mock["Payment"] > 0]
            .drop_duplicates(subset=["Ticket_Number"], keep="last")
            .reset_index(drop=True)
        )

        res = ThreeWayReconEngine._compare_datasets(df_fabric_odoo, df_odoo_mock, "Fabric", "Odoo")
        self.assertEqual(res["summary"]["parity_percentage"], 100.0)
        self.assertEqual(res["summary"]["total_ticket_variance"], 0)
        self.assertEqual(len(res["missing_in_b"]), 0)
        self.assertEqual(len(res["missing_in_a"]), 0)

    def test_run_daily_15days_recon(self):
        """Tests execution of automated 15-day rolling reconciliation."""
        result = self.engine.run_daily_15days_recon(
            days=5,
            target_end_date=date(2026, 10, 15),
            output_dir=self.test_dir,
        )

        self.assertEqual(result["mode"], "daily_15days")
        self.assertIn("skidata_vs_odoo", result["comparisons"])
        self.assertIn("skidata_vs_fabric", result["comparisons"])
        self.assertIn("fabric_vs_odoo", result["comparisons"])
        self.assertIn("location_comparison", result)
        self.assertTrue(len(result["location_comparison"]["rows"]) >= 5)

        # Check excel output file was created
        report_path = os.path.join(self.test_dir, result["report_file"])
        self.assertTrue(os.path.exists(report_path))

    def test_location_comparison_flags_over_5_percent(self):
        """Tests 3-week same-day Odoo comparison by location and >5% red flagging."""
        t_date = date(2026, 12, 1)

        def _fake_fetch(from_d, to_d, limit=200):
            d_str = from_d.isoformat()
            # Week 1, 2, 3 all steady at 100 SAR each for Riyadh & Jeddah
            if d_str in ("2026-11-24", "2026-11-17", "2026-11-10"):
                return pd.DataFrame([
                    {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                    for i in range(10)
                ] + [
                    {"Ticket_Number": f"3307202010502700{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "03 - Arab Mall Jeddah"}
                    for i in range(10)
                ])
            # Current day: Riyadh drops 40% (60 SAR vs 100 avg -> FLAGGED), Jeddah steady (100 SAR -> NORMAL)
            if d_str == "2026-12-01":
                return pd.DataFrame([
                    {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                    for i in range(6)
                ] + [
                    {"Ticket_Number": f"3307202010502700{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "03 - Arab Mall Jeddah"}
                    for i in range(10)
                ])
            return pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])

        with patch.object(self.engine.odoo, "fetch_invoices_for_date_range", side_effect=_fake_fetch):
            comp = self.engine.compare_current_vs_past_by_location(target_date=t_date, threshold_pct=5.0)

        self.assertTrue(comp["has_alert"])
        self.assertIn("01 - The View Mall Riyadh", comp["flagged_malls"])
        self.assertNotIn("03 - Arab Mall Jeddah", comp["flagged_malls"])
        self.assertTrue(comp["total_flagged"])  # Total is 160 vs 200 (-20%)

        html = build_location_comparison_html(comp)
        self.assertIn("SALES DEVIATION ALERT", html)
        self.assertIn("#ffebee", html)  # Red flagged row highlighting
        self.assertEqual(resolve_mall_from_ticket_sequence("33072020105027000043426"), "03 - Arab Mall Jeddah")
        self.assertEqual(resolve_mall_from_ticket_sequence("33072020105029000043426"), "02 - Nakheel Mall Dammam")

    def test_cli_runner_daily_with_alert_end_to_end(self):
        """Regression test: run_three_way_reconcile.main() succeeds with has_alert=True (catches UnboundLocalError)."""
        import sys
        import run_three_way_reconcile

        with patch.object(
            sys,
            "argv",
            [
                "run_three_way_reconcile.py",
                "--mode",
                "daily",
                "--days",
                "5",
                "--output-dir",
                self.test_dir,
                "--mock",
                "--dry-run",
            ],
        ):
            with patch.object(
                ThreeWayReconEngine,
                "compare_current_vs_past_by_location",
                return_value={
                    "title": "Compare Current vs Past Tickets by Location",
                    "target_date": "2026-12-01",
                    "target_weekday": "Tuesday",
                    "past_dates": {
                        "week_1": "2026-11-24",
                        "week_2": "2026-11-17",
                        "week_3": "2026-11-10",
                    },
                    "threshold_pct": 5.0,
                    "flagged_count": 1,
                    "flagged_malls": ["01 - The View Mall Riyadh"],
                    "total_flagged": True,
                    "has_alert": True,
                    "rows": [
                        {
                            "mall_name": "01 - The View Mall Riyadh",
                            "is_total": False,
                            "current_tickets": 100,
                            "current_revenue": 1000.0,
                            "week1_tickets": 500,
                            "week1_revenue": 5000.0,
                            "week2_tickets": 500,
                            "week2_revenue": 5000.0,
                            "week3_tickets": 500,
                            "week3_revenue": 5000.0,
                            "avg_3w_tickets": 500.0,
                            "avg_3w_revenue": 5000.0,
                            "diff_tickets": -400.0,
                            "diff_revenue": -4000.0,
                            "ticket_deviation_pct": -80.0,
                            "revenue_deviation_pct": -80.0,
                            "is_flagged": True,
                            "performance_status": "FLAGGED DROP (-80.0%)",
                        }
                    ],
                },
            ):
                rc = run_three_way_reconcile.main()

        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(self.test_dir, "latest_recon_result.json")))
        self.assertTrue(os.path.exists(os.path.join(self.test_dir, "Location_Deviation_Alert_2026-12-01.html")))

    def test_run_monthly_recon(self):
        """Tests execution of historical monthly reconciliation."""
        result = self.engine.run_monthly_recon(
            year_month="2026-10",
            recon_mode="all",
            output_dir=self.test_dir,
        )

        self.assertEqual(result["mode"], "monthly")
        self.assertEqual(result["month"], "2026-10")
        self.assertIn("skidata_vs_odoo", result["comparisons"])
        self.assertIn("skidata_vs_fabric", result["comparisons"])
        self.assertIn("fabric_vs_odoo", result["comparisons"])

        report_path = os.path.join(self.test_dir, result["report_file"])
        self.assertTrue(os.path.exists(report_path))


class TestPortalApiEndpoints(unittest.TestCase):
    """Tests for FastAPI Portal server endpoints and single-user authentication gate."""

    def setUp(self):
        # Configure test credentials and mock engine
        self._prev_user = os.environ.get("PORTAL_USERNAME")
        self._prev_pass = os.environ.get("PORTAL_PASSWORD")
        os.environ["PORTAL_USERNAME"] = "makan_admin"
        os.environ["PORTAL_PASSWORD"] = "TestPass!2026"

        engine.mock_mode = True
        engine.odoo.mock_mode = True
        engine.fabric.mock_mode = True
        engine.sharepoint.mock_mode = True
        self.client = TestClient(app)

    def tearDown(self):
        if self._prev_user is None:
            os.environ.pop("PORTAL_USERNAME", None)
        else:
            os.environ["PORTAL_USERNAME"] = self._prev_user
        if self._prev_pass is None:
            os.environ.pop("PORTAL_PASSWORD", None)
        else:
            os.environ["PORTAL_PASSWORD"] = self._prev_pass

    def _login(self):
        res = self.client.post(
            "/api/login",
            json={"username": "makan_admin", "password": "TestPass!2026"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["authenticated"])

    def test_auth_gate_rejects_unauthenticated_and_allows_login_logout(self):
        # 1. Protected routes reject unauthenticated access
        self.assertEqual(self.client.get("/api/daily-recon").status_code, 401)
        self.assertEqual(
            self.client.post("/api/monthly-recon", json={"month": "2026-10"}).status_code,
            401,
        )
        self.assertEqual(self.client.get("/api/recon-input-files").status_code, 401)

        # 2. Invalid credentials rejected
        bad = self.client.post(
            "/api/login",
            json={"username": "makan_admin", "password": "wrong"},
        )
        self.assertEqual(bad.status_code, 401)

        # 3. Valid login unlocks protected endpoints
        self._login()
        status_res = self.client.get("/api/login")
        self.assertTrue(status_res.json()["authenticated"])

        # 4. Logout revokes access
        out_res = self.client.post("/api/logout")
        self.assertEqual(out_res.status_code, 200)
        self.assertEqual(self.client.get("/api/daily-recon").status_code, 401)

    def test_health_endpoint(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "healthy")

    def test_daily_recon_endpoint(self):
        self._login()
        response = self.client.get("/api/daily-recon?refresh=true")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["mode"], "daily_15days")
        self.assertIn("comparisons", data)
        self.assertIn("location_comparison", data)
        self.assertIn("modes", data["location_comparison"])

    def test_location_comparison_endpoint_and_cache(self):
        self._login()
        res_4w = self.client.get("/api/location-comparison?target_date=2026-12-05&mode=4w")
        self.assertEqual(res_4w.status_code, 200)
        d1 = res_4w.json()
        self.assertEqual(d1["compare_mode"], "4w")
        self.assertEqual(d1["past_dates"]["compare"], "2026-11-07")

        # Second call should hit server cache
        res_4w_cached = self.client.get("/api/location-comparison?target_date=2026-12-05&mode=4w")
        self.assertEqual(res_4w_cached.status_code, 200)
        self.assertTrue(res_4w_cached.json()["cached"])

        res_8w = self.client.get("/api/location-comparison?target_date=2026-12-05&mode=8w")
        self.assertEqual(res_8w.status_code, 200)
        self.assertEqual(res_8w.json()["past_dates"]["compare"], "2026-10-10")

    def test_monthly_recon_endpoint(self):
        self._login()
        response = self.client.post(
            "/api/monthly-recon",
            json={"month": "2026-10", "recon_mode": "all"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["mode"], "monthly")
        self.assertEqual(data["month"], "2026-10")
        self.assertIn("comparisons", data)

    def test_recon_input_files_endpoint(self):
        self._login()
        response = self.client.get("/api/recon-input-files")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["folder"], "Recon_Input")


if __name__ == "__main__":
    unittest.main()
