"""
test_valet_recon.py - Unit & Integration Tests for PASS Valet Gap Reconciliation.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from datetime import date, timedelta

import openpyxl
import pandas as pd

from three_way_recon_engine import ThreeWayReconEngine
from valet_reader import (
    ValetReader,
    compute_valet_gap,
    extract_valet_ticket_id,
    is_excluded_valet_property,
    resolve_valet_property,
)


class TestValetReaderAndClassifier(unittest.TestCase):
    """Tests ticket_id extraction, exclusions, ~6h tolerance, and all 5 gap buckets."""

    def test_extract_valet_ticket_id(self):
        self.assertEqual(extract_valet_ticket_id("PVTP-153533"), 153533)
        self.assertEqual(extract_valet_ticket_id("PVTP-153533-uid1"), 153533)
        self.assertEqual(extract_valet_ticket_id("VALET-code-98765-abc"), 98765)
        self.assertIsNone(extract_valet_ticket_id("308119841050247700100001"))

    def test_property_mapping_and_exclusions(self):
        self.assertEqual(resolve_valet_property(364, "Westfield Jeddah ( Gate 3 )"), "Jawahrat Jeddah")
        self.assertEqual(resolve_valet_property(85, "Em Sherif 02 - Ajdan Mall Dammam"), "Em Sherif Restaurant")
        self.assertEqual(resolve_valet_property(367, "Red Sea Mall - Gate 3"), "Red Sea Mall")
        self.assertTrue(is_excluded_valet_property("Public\xa0Valet"))
        self.assertTrue(is_excluded_valet_property("Khobar X"))
        self.assertTrue(is_excluded_valet_property("Nakheel Mall Riyadh Self-Parking"))
        self.assertTrue(is_excluded_valet_property("VIP Event Valet"))
        self.assertFalse(is_excluded_valet_property("Em Sherif Restaurant"))

    def test_normalize_dataframe_exclusions(self):
        raw = pd.DataFrame(
            [
                {
                    "ticket_id": 1001,
                    "title": "01 - U Walk Riyadh",
                    "amount": "100.000",
                    "validated_rate": "0.000",
                    "is_validated": False,
                    "ticket_payment_status": "paid",
                    "delivered_at_time": "2026-12-01 18:00:00",
                },
                {
                    "ticket_id": 1002,
                    "title": "01 - U Walk Riyadh",
                    "amount": "0.000",
                    "validated_rate": "50.000",
                    "is_validated": True,
                    "ticket_payment_status": "paid",
                    "delivered_at_time": "2026-12-01 18:05:00",
                },
                {
                    "ticket_id": 1003,
                    "title": "Public\xa0Valet",
                    "amount": "50.000",
                    "validated_rate": "0.000",
                    "is_validated": False,
                    "ticket_payment_status": "paid",
                    "delivered_at_time": "2026-12-01 18:10:00",
                },
                {
                    "ticket_id": 1004,
                    "title": "Nakheel Mall Riyadh Self-Parking",
                    "amount": "60.000",
                    "validated_rate": "0.000",
                    "is_validated": False,
                    "ticket_payment_status": "paid",
                    "delivered_at_time": "2026-12-01 18:15:00",
                },
            ]
        )
        df = ValetReader._normalize_dataframe(raw, date(2026, 12, 1), date(2026, 12, 1))
        self.assertEqual(len(df), 1)
        self.assertEqual(int(df.iloc[0]["Valet_Ticket_ID"]), 1001)
        self.assertEqual(df.iloc[0]["Property_Name"], "U walk Valet")

    def test_compute_valet_gap_all_buckets_and_timing_tolerance(self):
        df_valet = pd.DataFrame(
            [
                # 1. Exact match
                {"Valet_Ticket_ID": 1, "Ticket_Number": "PVTP-1", "Date": "2026-12-01", "Payment": 100.0, "Property_Name": "U walk Valet"},
                # 2. Within 1-day (~6h) tolerance -> still matched
                {"Valet_Ticket_ID": 2, "Ticket_Number": "PVTP-2", "Date": "2026-12-02", "Payment": 50.0, "Property_Name": "Jawahrat Jeddah"},
                # 3. Missing in Odoo
                {"Valet_Ticket_ID": 3, "Ticket_Number": "PVTP-3", "Date": "2026-12-01", "Payment": 40.0, "Property_Name": "Red Sea Mall"},
                # 4. Duplicate in Odoo
                {"Valet_Ticket_ID": 4, "Ticket_Number": "PVTP-4", "Date": "2026-12-01", "Payment": 75.0, "Property_Name": "Em Sherif Restaurant"},
                # 5. Wrong amount
                {"Valet_Ticket_ID": 5, "Ticket_Number": "PVTP-5", "Date": "2026-12-01", "Payment": 100.0, "Property_Name": "Ajdan Walk"},
                # 6. Wrong day (> 1 day diff)
                {"Valet_Ticket_ID": 6, "Ticket_Number": "PVTP-6", "Date": "2026-12-01", "Payment": 50.0, "Property_Name": "Al Shubaily Grand Mall"},
            ]
        )
        df_odoo = pd.DataFrame(
            [
                {"Ticket_Number": "PVTP-1", "Date": "2026-12-01", "Payment": 100.0, "Invoice_Number": "INV-1", "Mall_Name": "U walk Valet"},
                {"Ticket_Number": "PVTP-2", "Date": "2026-12-01", "Payment": 50.0, "Invoice_Number": "INV-2", "Mall_Name": "Jawahrat Jeddah"},
                {"Ticket_Number": "PVTP-4", "Date": "2026-12-01", "Payment": 75.0, "Invoice_Number": "INV-4A", "Mall_Name": "Em Sherif Restaurant"},
                {"Ticket_Number": "PVTP-4-dup", "Date": "2026-12-01", "Payment": 75.0, "Invoice_Number": "INV-4B", "Mall_Name": "Em Sherif Restaurant"},
                {"Ticket_Number": "VAL-code-5-xyz", "Date": "2026-12-01", "Payment": 80.0, "Invoice_Number": "INV-5", "Mall_Name": "Ajdan Walk"},
                {"Ticket_Number": "PVTP-6", "Date": "2026-12-04", "Payment": 50.0, "Invoice_Number": "INV-6", "Mall_Name": "Al Shubaily Grand Mall"},
                # 7. Extra in Odoo
                {"Ticket_Number": "PVTP-999", "Date": "2026-12-01", "Payment": 50.0, "Invoice_Number": "INV-999", "Mall_Name": "Nakheel Mall Riyadh"},
            ]
        )
        gap = compute_valet_gap(df_valet, df_odoo)
        s = gap["summary"]
        self.assertEqual(s["matched_count"], 3)  # IDs 1, 2, 4(primary)
        self.assertEqual(s["missing_count"], 1)  # ID 3
        self.assertEqual(s["duplicate_count"], 1)  # ID 4 extra
        self.assertEqual(s["wrong_amount_count"], 1)  # ID 5
        self.assertEqual(s["wrong_day_count"], 1)  # ID 6
        self.assertEqual(s["extra_in_odoo_count"], 1)  # ID 999
        self.assertEqual(s["total_gap_tickets"], 5)

        by_prop = {r["property_name"]: r for r in gap["by_property"]}
        self.assertEqual(by_prop["Red Sea Mall"]["missing"], 1)
        self.assertEqual(by_prop["Em Sherif Restaurant"]["duplicate"], 1)
        self.assertEqual(by_prop["Ajdan Walk"]["wrong_amount"], 1)
        self.assertEqual(by_prop["Al Shubaily Grand Mall"]["wrong_day"], 1)
        self.assertEqual(by_prop["Nakheel Mall Riyadh"]["extra_in_odoo"], 1)

    def test_engine_daily_and_monthly_valet_gap_mock(self):
        tmp_dir = tempfile.mkdtemp()
        try:
            eng = ThreeWayReconEngine(mock_mode=True)
            res_daily = eng.run_daily_15days_recon(
                days=3, target_end_date=date(2026, 12, 2), output_dir=tmp_dir
            )
            self.assertIn("valet_gap", res_daily)
            self.assertEqual(res_daily["valet_gap"]["summary"]["total_gap_tickets"], 0)
            self.assertEqual(res_daily["valet_gap"]["summary"]["parity_percentage"], 100.0)

            wb = openpyxl.load_workbook(res_daily["report_path"])
            self.assertIn("Valet_Gap_By_Property", wb.sheetnames)

            res_monthly = eng.run_monthly_recon(
                year_month="2026-12", recon_mode="valet_gap", output_dir=tmp_dir
            )
            self.assertIn("valet_gap", res_monthly)
            self.assertEqual(res_monthly["valet_gap"]["summary"]["total_gap_tickets"], 0)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_location_comparison_includes_valet_malls_and_excludes_public_valet(self):
        from unittest.mock import patch

        t_date = date(2026, 12, 5)

        def _fake_fetch_multi(from_d, to_d, source="skidata", service=None):
            d_str = from_d.isoformat()
            if source == "pass" and service == "valet":
                rows = [
                    {"Ticket_Number": "PVTP-9001", "Date": d_str, "Payment": 50.0, "Mall_Name": "Westfield Jeddah ( gate 3 )"},
                    {"Ticket_Number": "PVTP-9002", "Date": d_str, "Payment": 0.0, "Mall_Name": "Jawahrat Jeddah"},
                    {"Ticket_Number": "PVTP-9003", "Date": d_str, "Payment": 60.0, "Mall_Name": "Public\xa0Valet"},
                ]
                if from_d == t_date:
                    rows.append({"Ticket_Number": "PVTP-9004", "Date": d_str, "Payment": 100.0, "Mall_Name": "Em Sherif 02 - Ajdan Mall Dammam"})
                return pd.DataFrame(rows)
            if source == "pass" and service == "paid_parking":
                return pd.DataFrame([
                    {"Ticket_Number": "KALH123", "Date": d_str, "Payment": 15.0, "Mall_Name": "Al-Hamra-KSA"}
                ])
            return pd.DataFrame([
                {"Ticket_Number": "33072020105024001", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
            ])

        eng = ThreeWayReconEngine(mock_mode=True)
        with patch.object(eng.odoo, "fetch_invoices_for_date_range", side_effect=_fake_fetch_multi):
            comp = eng.compare_current_vs_past_by_location(target_date=t_date, threshold_pct=5.0)

        mall_map = {r["mall_name"]: r for r in comp["rows"]}
        self.assertIn("01 - The View Mall Riyadh", mall_map)
        self.assertIn("Al-Hamra-KSA", mall_map)
        self.assertIn("Jawahrat Jeddah", mall_map)
        self.assertIn("Em Sherif Restaurant", mall_map)
        self.assertIn("U walk Valet", mall_map)
        self.assertNotIn("Public Valet", mall_map)
        self.assertEqual(mall_map["Jawahrat Jeddah"]["current_tickets"], 1)
        self.assertEqual(mall_map["Jawahrat Jeddah"]["current_revenue"], 50.0)
        self.assertFalse(mall_map["Jawahrat Jeddah"]["is_flagged"])
        self.assertTrue(mall_map["Em Sherif Restaurant"]["is_flagged"])
        self.assertEqual(mall_map["Em Sherif Restaurant"]["revenue_deviation_pct"], 100.0)

    def test_location_comparison_4w_and_8w_modes(self):
        from unittest.mock import patch

        t_date = date(2026, 12, 5)
        d_4w = (t_date - timedelta(days=28)).isoformat()
        d_8w = (t_date - timedelta(days=56)).isoformat()

        def _fake_fetch_hist(from_d, to_d, source="skidata", service=None):
            d_str = from_d.isoformat()
            if source == "skidata":
                if d_str == t_date.isoformat():
                    return pd.DataFrame([
                        {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                        for i in range(6)
                    ])
                if d_str == d_4w:
                    return pd.DataFrame([
                        {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                        for i in range(4)
                    ])
                if d_str == d_8w:
                    return pd.DataFrame([
                        {"Ticket_Number": f"3307202010502400{i}", "Date": d_str, "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
                        for i in range(6)
                    ])
            return pd.DataFrame(columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])

        eng = ThreeWayReconEngine(mock_mode=True)
        with patch.object(eng.odoo, "fetch_invoices_for_date_range", side_effect=_fake_fetch_hist):
            comp = eng.compare_current_vs_past_by_location(
                target_date=t_date,
                threshold_pct=5.0,
                include_historical_modes=True,
            )

        self.assertIn("modes", comp)
        self.assertEqual(set(comp["modes"].keys()), {"3w", "4w", "8w"})
        m4 = comp["modes"]["4w"]
        m8 = comp["modes"]["8w"]
        self.assertEqual(m4["past_dates"]["compare"], d_4w)
        self.assertEqual(m8["past_dates"]["compare"], d_8w)

        m4_map = {r["mall_name"]: r for r in m4["rows"]}
        m8_map = {r["mall_name"]: r for r in m8["rows"]}
        self.assertEqual(m4_map["01 - The View Mall Riyadh"]["compare_tickets"], 4)
        self.assertEqual(m4_map["01 - The View Mall Riyadh"]["revenue_deviation_pct"], 50.0)
        self.assertTrue(m4_map["01 - The View Mall Riyadh"]["is_flagged"])
        self.assertEqual(m8_map["01 - The View Mall Riyadh"]["compare_tickets"], 6)
        self.assertEqual(m8_map["01 - The View Mall Riyadh"]["revenue_deviation_pct"], 0.0)
        self.assertFalse(m8_map["01 - The View Mall Riyadh"]["is_flagged"])
