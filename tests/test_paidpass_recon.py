"""
test_paidpass_recon.py - Unit & Integration Tests for PaidPass vs. Odoo Reconciliation.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

import openpyxl
import pandas as pd

from odoo_reader import OdooReader, resolve_mall_from_ticket_sequence
from paidpass_reader import PaidPassReader, resolve_paidpass_mall
from three_way_recon_engine import ThreeWayReconEngine


class TestPaidPassReader(unittest.TestCase):
    """Tests for PaidPassReader normalization, AST alignment, and pagination."""

    def test_resolve_paidpass_mall(self):
        self.assertEqual(resolve_paidpass_mall(1, "KALHG986-3700875"), "Al-Hamra-KSA")
        self.assertEqual(resolve_paidpass_mall(2, "OLAG987-23948"), "Olaya")
        self.assertEqual(resolve_paidpass_mall(4, "ASMG1217-1372005"), "03 - Salam Mall Jeddah")
        self.assertEqual(resolve_mall_from_ticket_sequence("ASMG1217-1372005"), "03 - Salam Mall Jeddah")

    def test_utc_to_ast_boundary_and_paid_filtering(self):
        """21:00 UTC enters next AST calendar day; 0-amount tickets excluded; duplicates removed."""
        raw = pd.DataFrame(
            [
                {
                    "ticket_sequence": "KALHG986-1",
                    "ticket_no": "111",
                    "Location_ID": 1,
                    "invoice_amount": "10.0",
                    "in_time": "2026-11-30T21:00:10Z",  # 2026-12-01 00:00:10 AST -> Dec 1
                    "out_time": "2026-11-30T23:05:04Z",
                    "status": "Exited",
                    "payment_mode__name": "Card",
                },
                {
                    "ticket_sequence": "OLAG987-2",
                    "ticket_no": "222",
                    "Location_ID": 2,
                    "invoice_amount": "20.0",
                    "in_time": "2026-11-30T20:59:38Z",  # 2026-11-30 23:59:38 AST -> Nov 30 (out of Dec 1..Dec 2)
                    "out_time": "2026-12-01T01:00:00Z",
                    "status": "Exited",
                    "payment_mode__name": "Card",
                },
                {
                    "ticket_sequence": "ASMG1217-3",
                    "ticket_no": "333",
                    "Location_ID": 4,
                    "invoice_amount": "0",
                    "in_time": "2026-12-01T10:00:00Z",
                    "out_time": "2026-12-01T10:10:00Z",
                    "status": "Exited",
                    "payment_mode__name": "",
                },
                {
                    "ticket_sequence": "KALHG986-1",  # duplicate
                    "ticket_no": "111",
                    "Location_ID": 1,
                    "invoice_amount": "10.0",
                    "in_time": "2026-11-30T21:00:10Z",
                    "out_time": "2026-11-30T23:05:04Z",
                    "status": "Exited",
                    "payment_mode__name": "Card",
                },
            ]
        )
        df = PaidPassReader._normalize_dataframe(raw, date(2026, 12, 1), date(2026, 12, 2), paid_only=True)
        self.assertEqual(len(df), 1)
        self.assertEqual(df.iloc[0]["Ticket_Number"], "KALHG986-1")
        self.assertEqual(df.iloc[0]["Date"], "2026-12-01")
        self.assertEqual(df.iloc[0]["Mall_Name"], "Al-Hamra-KSA")

    def test_pagination_uses_total_list_and_buffer(self):
        reader = PaidPassReader(username="u", password="p", mock_mode=False)

        page0 = {
            "total_list": 3,
            "data": [
                {
                    "ticket_sequence": "KALHG986-10",
                    "Location_ID": 1,
                    "invoice_amount": "10.0",
                    "in_time": "2026-12-01T10:00:00Z",
                    "out_time": "2026-12-01T11:00:00Z",
                },
                {
                    "ticket_sequence": "OLAG987-11",
                    "Location_ID": 2,
                    "invoice_amount": "15.0",
                    "in_time": "2026-12-01T12:00:00Z",
                    "out_time": "2026-12-01T13:00:00Z",
                },
            ],
        }
        page1 = {
            "total_list": 3,
            "data": [
                {
                    "ticket_sequence": "ASMG1217-12",
                    "Location_ID": 4,
                    "invoice_amount": "20.0",
                    "in_time": "2026-12-01T20:00:00Z",
                    "out_time": "2026-12-02T01:00:00Z",
                }
            ],
        }

        def fake_get(url, auth=None, params=None, timeout=45):
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.json.return_value = page0 if params["offset"] == 0 else page1
            return mock_resp

        fake_session = MagicMock()
        fake_session.get.side_effect = fake_get

        with patch.object(PaidPassReader, "_build_session", return_value=fake_session):
            df = reader.fetch_tickets_for_date_range(date(2026, 12, 1), date(2026, 12, 1), limit=2)

        self.assertEqual(len(df), 3)
        self.assertEqual(float(df["Payment"].sum()), 45.0)
        # Verify query buffer expanded from 2026-11-30
        first_call_params = fake_session.get.call_args_list[0].kwargs["params"]
        self.assertEqual(first_call_params["from_date"], "2026-11-30")


class TestOdooPassAndReconIntegration(unittest.TestCase):
    """Tests OdooReader source=pass and ThreeWayReconEngine paidpass_vs_odoo integration."""

    def test_odoo_pass_service_params_and_parking_place(self):
        with patch.dict(os.environ, {"MOCK_ODOO": "false", "MOCK_RECON": "false"}):
            reader = OdooReader(endpoint="https://example.test/api/invoices", api_key="k", mock_mode=False)
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "has_more": False,
                "data": [
                    {
                        "ticket_sequence": "KALHG986-3700875",
                        "invoice_date": "2026-12-01",
                        "invoice_number": "C-INV/2026/0703589",
                        "amount_total": 10.0,
                        "parking_place": "Al-Hamra-KSA",
                        "state": "posted",
                        "payment_state": "paid",
                    }
                ],
            }
            with patch("odoo_reader.requests.get", return_value=mock_resp) as mock_get:
                df = reader.fetch_invoices_for_date_range(
                    date(2026, 12, 1), date(2026, 12, 1), source="pass", service="paid_parking"
                )
        sent_params = mock_get.call_args.kwargs["params"]
        self.assertEqual(sent_params["source"], "pass")
        self.assertEqual(sent_params["service"], "paid_parking")
        self.assertEqual(df.iloc[0]["Mall_Name"], "Al-Hamra-KSA")

    def test_engine_daily_and_monthly_paidpass_mock(self):
        tmp_dir = tempfile.mkdtemp()
        try:
            eng = ThreeWayReconEngine(mock_mode=True)
            res_daily = eng.run_daily_15days_recon(
                days=3, target_end_date=date(2026, 12, 2), output_dir=tmp_dir
            )
            self.assertIn("paidpass_vs_odoo", res_daily["comparisons"])
            pp_comp = res_daily["comparisons"]["paidpass_vs_odoo"]
            self.assertEqual(pp_comp["summary"]["parity_percentage"], 100.0)
            self.assertEqual(pp_comp["summary"]["total_ticket_variance"], 0)

            wb = openpyxl.load_workbook(res_daily["report_path"])
            self.assertIn("PaidPass_vs_Odoo", wb.sheetnames)

            res_monthly = eng.run_monthly_recon(
                year_month="2026-12", recon_mode="paidpass_vs_odoo", output_dir=tmp_dir
            )
            self.assertEqual(list(res_monthly["comparisons"].keys()), ["paidpass_vs_odoo"])
            self.assertEqual(res_monthly["comparisons"]["paidpass_vs_odoo"]["summary"]["parity_percentage"], 100.0)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_engine_skips_paidpass_gracefully_when_unconfigured(self):
        tmp_dir = tempfile.mkdtemp()
        try:
            unconfigured_pp = PaidPassReader(username="", password="", mock_mode=False)
            with patch.dict(os.environ, {"MOCK_RECON": "false", "MOCK_PAIDPASS": "false"}):
                unconfigured_pp.username = ""
                unconfigured_pp.password = ""
                eng = ThreeWayReconEngine(paidpass_reader=unconfigured_pp, mock_mode=False)
                self.assertIsNone(eng._run_paidpass_vs_odoo(date(2026, 12, 1), date(2026, 12, 1)))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_location_comparison_includes_paidpass_malls(self):
        """Verify Compare Current vs Past Tickets by Location includes SkiData + PaidPass malls."""
        t_date = date(2026, 12, 5)
        past_days = {"2026-11-28", "2026-11-21", "2026-11-14"}

        def _fake_fetch_multi(from_d, to_d, limit=2000, source="skidata", service=None):
            d_str = from_d.isoformat()
            if source == "pass":
                if d_str in past_days:
                    return pd.DataFrame([
                        {"Ticket_Number": f"KALHG986-{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "Al-Hamra-KSA"}
                        for i in range(5)
                    ] + [
                        {"Ticket_Number": f"ASMG1217-{i}", "Date": d_str, "Payment": 15.0, "Mall_Name": "03 - Salam Mall Jeddah"}
                        for i in range(4)
                    ])
                if d_str == "2026-12-05":
                    # Al-Hamra steady (50 SAR), Salam Mall drops to 0 (-100% -> FLAGGED)
                    return pd.DataFrame([
                        {"Ticket_Number": f"KALHG986-{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "Al-Hamra-KSA"}
                        for i in range(5)
                    ])
            else:
                return pd.DataFrame([
                    {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                    for i in range(5)
                ])
            return pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])

        eng = ThreeWayReconEngine(mock_mode=True)
        with patch.object(eng.odoo, "fetch_invoices_for_date_range", side_effect=_fake_fetch_multi):
            comp = eng.compare_current_vs_past_by_location(target_date=t_date, threshold_pct=5.0)

        mall_map = {r["mall_name"]: r for r in comp["rows"]}
        self.assertIn("01 - The View Mall Riyadh", mall_map)
        self.assertIn("Al-Hamra-KSA", mall_map)
        self.assertIn("03 - Salam Mall Jeddah", mall_map)
        self.assertIn("Olaya", mall_map)
        self.assertFalse(mall_map["Al-Hamra-KSA"]["is_flagged"])
        self.assertTrue(mall_map["03 - Salam Mall Jeddah"]["is_flagged"])
        self.assertEqual(mall_map["03 - Salam Mall Jeddah"]["revenue_deviation_pct"], -100.0)
