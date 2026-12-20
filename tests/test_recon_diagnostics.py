import os
import sys
from datetime import date, timedelta
from unittest.mock import MagicMock

import openpyxl
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import notifier
import recon_diagnostics
from skidata_trans_processor import SkiDataTransactionProcessor
from three_way_recon_engine import ThreeWayReconEngine


def _make_df(rows):
    return pd.DataFrame(rows, columns=["Ticket_Number", "Date", "Payment", "Mall_Name"])


def test_clean_100_percent_parity_zero_false_positives():
    df_a = _make_df(
        [
            {"Ticket_Number": f"10000{i}", "Date": "2026-10-01", "Payment": 11.5, "Mall_Name": "01 - The View Mall Riyadh"}
            for i in range(1, 26)
        ]
        + [
            {"Ticket_Number": f"20000{i}", "Date": "2026-10-01", "Payment": 23.0, "Mall_Name": "02 - Nakheel Mall Dammam"}
            for i in range(1, 26)
        ]
    )
    df_b = df_a.copy()

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        df_a,
        df_b,
        "SkiData",
        "Odoo",
        scope="skidata_vs_odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 1),
    )
    tri = recon_diagnostics.triangulate_three_way(df_a, df_b, df_a)
    port = recon_diagnostics.build_portfolio_diagnostics(
        {"skidata_vs_odoo": {"diagnostics": out["diagnostics"]}},
        triangulation=tri,
    )

    assert out["diagnostics"]["status"] == "ALL_CLEAR"
    assert out["diagnostics"]["findings_count"] == 0
    assert port["overall_health"] == "ALL_CLEAR"
    assert port["findings_count"] == 0
    assert all(r["Status"] == "MATCH" for r in out["mall_matrix"])
    assert tri["matched_all_three_count"] == 50


def test_mall_data_not_received_and_entirely_absent():
    rows_a = [
        {"Ticket_Number": f"1000{i}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(1, 16)
    ] + [
        {"Ticket_Number": f"2000{i}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "02 - Nakheel Mall Dammam"}
        for i in range(1, 16)
    ] + [
        {"Ticket_Number": f"2100{i}", "Date": "2026-10-02", "Payment": 10.0, "Mall_Name": "02 - Nakheel Mall Dammam"}
        for i in range(1, 16)
    ] + [
        {"Ticket_Number": f"6000{i}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "06 - Al Noor Mall Madinah"}
        for i in range(1, 16)
    ]
    # Odoo misses Nakheel on Oct 02 only, and misses Al Noor across the entire window
    rows_b = [r for r in rows_a if not (r["Mall_Name"] == "02 - Nakheel Mall Dammam" and r["Date"] == "2026-10-02")]
    rows_b = [r for r in rows_b if r["Mall_Name"] != "06 - Al Noor Mall Madinah"]

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        _make_df(rows_a),
        _make_df(rows_b),
        "SkiData",
        "Odoo",
        scope="skidata_vs_odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 2),
    )
    rules = {(f["rule_code"], f["mall_name"]): f for f in out["diagnostics"]["findings"]}
    assert ("MALL_ENTIRELY_ABSENT_IN_WINDOW", "06 - Al Noor Mall Madinah") in rules
    assert rules[("MALL_ENTIRELY_ABSENT_IN_WINDOW", "06 - Al Noor Mall Madinah")]["severity"] == "CRITICAL"
    assert ("MALL_DATA_NOT_RECEIVED", "02 - Nakheel Mall Dammam") in rules
    assert rules[("MALL_DATA_NOT_RECEIVED", "02 - Nakheel Mall Dammam")]["dates"] == ["2026-10-02"]


def test_mall_abnormally_small_partial_drop_and_both_zero():
    rows_a = [
        {"Ticket_Number": f"A{i:05d}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(100)
    ] + [
        {"Ticket_Number": f"B{i:05d}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "02 - Nakheel Mall Dammam"}
        for i in range(100)
    ]
    # Small volume (<50%) at The View (30 vs 100); partial drop (70 vs 100) at Nakheel
    rows_b = rows_a[:30] + rows_a[100:170]
    baseline = {
        "01 - The View Mall Riyadh": 95.0,
        "02 - Nakheel Mall Dammam": 95.0,
        "03 - Arab Mall Jeddah": 50.0,
    }

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        _make_df(rows_a),
        _make_df(rows_b),
        "SkiData",
        "Odoo",
        scope="skidata_vs_odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 1),
        mall_baseline_map=baseline,
    )
    rules = {(f["rule_code"], f["mall_name"]): f for f in out["diagnostics"]["findings"]}
    assert ("MALL_VOLUME_ABNORMALLY_SMALL", "01 - The View Mall Riyadh") in rules
    assert ("MALL_PARTIAL_DROP", "02 - Nakheel Mall Dammam") in rules
    assert ("MALL_BOTH_SIDES_ZERO_VS_BASELINE", "03 - Arab Mall Jeddah") in rules


def test_unmapped_car_park_and_dimlocation_fallback():
    raw_df = pd.DataFrame(
        [
            {
                "Serial Number": "9001001",
                "Car Park": "Mystery Annex Gate",
                "Revenue": 15.0,
                "Payment": 15.0,
                "Txn_Date": date(2026, 10, 1),
            }
        ]
    )
    trans_df = SkiDataTransactionProcessor.transform_for_odoo_comparison(raw_df)
    tel_a = trans_df.attrs.get("skidata_load_telemetry") or {}
    assert "Mystery Annex Gate" in (tel_a.get("unmapped_car_parks") or {})

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        trans_df,
        _make_df([{"Ticket_Number": "9001001", "Date": "2026-10-01", "Payment": 15.0, "Mall_Name": "01 - The View Mall Riyadh"}]),
        "SkiData",
        "Fabric",
        telemetry_a=tel_a,
        telemetry_b={"dim_join_fallback": True},
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 1),
    )
    codes = {f["rule_code"] for f in out["diagnostics"]["findings"]}
    assert "MALL_UNMAPPED_FACILITY_NAME" in codes
    assert "MALL_DIMLOCATION_JOIN_MISS" in codes


def test_api_outage_blocks_false_missing_mall_alert():
    rows_a = [
        {"Ticket_Number": f"10{i:04d}", "Date": "2026-10-05", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(25)
    ] + [
        {"Ticket_Number": f"20{i:04d}", "Date": "2026-10-04", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(25)
    ]
    rows_b = [r for r in rows_a if r["Date"] == "2026-10-04"]

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        _make_df(rows_a),
        _make_df(rows_b),
        "SkiData",
        "Odoo",
        start_d=date(2026, 10, 4),
        end_d=date(2026, 10, 5),
        telemetry_b={
            "missing_api_key": False,
            "failed_dates": ["2026-10-05"],
            "http_errors": {"2026-10-05": "HTTP 502"},
        },
    )
    codes = [f["rule_code"] for f in out["diagnostics"]["findings"]]
    assert "INGEST_API_FETCH_FAILED" in codes
    assert "MALL_DATA_NOT_RECEIVED" not in codes

    out_key = recon_diagnostics.analyze_pairwise_discrepancies(
        _make_df(rows_a),
        pd.DataFrame(),
        "SkiData",
        "Odoo",
        telemetry_b={"missing_api_key": True},
        start_d=date(2026, 10, 4),
        end_d=date(2026, 10, 5),
    )
    assert "INGEST_API_KEY_MISSING" in {f["rule_code"] for f in out_key["diagnostics"]["findings"]}


def test_stale_file_wrong_export_qlik_truncation_and_sync_lag():
    rows_a = [
        {"Ticket_Number": f"100{i:03d}", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(30)
    ] + [
        {"Ticket_Number": f"900{i:03d}", "Date": "2026-10-04", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}
        for i in range(20)
    ]
    rows_b = rows_a[:30]
    rev_summary = pd.DataFrame(
        [{"Date": "2026-10-01", "Mall_Name": "01 - The View Mall Riyadh", "SkiData_Tickets": 60, "SkiData_Revenue": 600.0}]
    )

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        _make_df(rows_a),
        _make_df(rows_b),
        "SkiData",
        "Fabric",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 4),
        telemetry_a={"file_name": "Parking-Transactions.xlsx", "date_max_in_file": "2026-10-02", "mock_mode": False},
        revenue_summary_df=rev_summary,
    )
    codes = {f["rule_code"] for f in out["diagnostics"]["findings"]}
    assert "INGEST_STALE_OR_INCOMPLETE_FILE" in codes
    assert "INGEST_QLIK_EXPORT_TRUNCATED" in codes
    assert "INGEST_SYNC_LAG_LATEST_DAY" in codes


def test_date_boundary_shift_window_bleed_and_duplicates():
    df_a = _make_df(
        [
            {"Ticket_Number": "T_SHIFT_1", "Date": "2026-10-02", "Payment": 15.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "T_SHIFT_1", "Date": "2026-10-02", "Payment": 15.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "T_EDGE_1", "Date": "2026-10-01", "Payment": 20.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )
    df_b = _make_df(
        [
            {"Ticket_Number": "T_SHIFT_1", "Date": "2026-10-03", "Payment": 15.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )
    df_b_adj = _make_df(
        [
            {"Ticket_Number": "T_EDGE_1", "Date": "2026-09-30", "Payment": 20.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        df_a,
        df_b,
        "SkiData",
        "Odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 3),
        df_b_adjacent=df_b_adj,
        missing_in_b_sample=[{"Ticket_Number": "T_EDGE_1", "Date": "2026-10-01", "Payment": 20.0}],
    )
    codes = {f["rule_code"] for f in out["diagnostics"]["findings"]}
    assert "DUPLICATE_TICKETS_IN_SOURCE" in codes
    assert "DATE_BOUNDARY_SHIFT_UTC_AST" in codes
    assert "WINDOW_EDGE_BLEED" in codes
    assert out["missing_in_b_sample"][0]["Reason_Code"] == "WINDOW_EDGE_BLEED"


def test_device_outage_time_cluster_and_batch_50_drop():
    # Device cluster + exact 50 batch drop on 2026-10-02 at Nakheel
    rows_a = [
        {
            "Ticket_Number": f"DEV{i:04d}",
            "Date": "2026-10-02",
            "Payment": 10.0,
            "Mall_Name": "02 - Nakheel Mall Dammam",
            "Exit_Device": "EXIT_04" if i < 40 else "EXIT_01",
            "Txn_Time": "2026-10-02 14:15:00",
        }
        for i in range(50)
    ] + [
        {
            "Ticket_Number": f"TM{i:04d}",
            "Date": "2026-10-03",
            "Payment": 10.0,
            "Mall_Name": "03 - Arab Mall Jeddah",
            "Exit_Device": "",
            "Txn_Time": f"2026-10-03 0{2 + (i % 2)}:10:00",
        }
        for i in range(16)
    ]
    df_a = pd.DataFrame(rows_a)
    df_b = _make_df([])

    out = recon_diagnostics.analyze_pairwise_discrepancies(
        df_a,
        df_b,
        "SkiData",
        "Odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 5),
    )
    findings = out["diagnostics"]["findings"]
    codes = {f["rule_code"] for f in findings}
    assert "DEVICE_OR_TIME_WINDOW_OUTAGE" in codes
    assert "BATCH_CHUNK_DROP_PATTERN" in codes
    assert any("02:00" in f["title"] for f in findings if f["rule_code"] == "DEVICE_OR_TIME_WINDOW_OUTAGE")


def test_vat_15_per_ticket_variance_zero_leak_corrupt_serial_and_unposted_odoo():
    # VAT 1.15x test
    df_vat_a = _make_df(
        [{"Ticket_Number": f"V{i}", "Date": "2026-10-01", "Payment": 115.0, "Mall_Name": "01 - The View Mall Riyadh"} for i in range(5)]
    )
    df_vat_b = _make_df(
        [{"Ticket_Number": f"V{i}", "Date": "2026-10-01", "Payment": 100.0, "Mall_Name": "01 - The View Mall Riyadh"} for i in range(5)]
        + [{"Ticket_Number": "FREE_1", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"}]
    )
    raw_skidata = pd.DataFrame(
        [{"Serial Number": "FREE_1", "Payment": 0.0, "Date": "2026-10-01", "Mall_Name": "01 - The View Mall Riyadh"}]
    )
    out_vat = recon_diagnostics.analyze_pairwise_discrepancies(
        df_vat_a,
        df_vat_b,
        "SkiData",
        "Fabric",
        raw_skidata_df=raw_skidata,
        telemetry_a={"corrupted_sci_serial_count": 3, "invalid_serial_count": 2},
        telemetry_b={"unposted_count": 4, "unpaid_count": 1},
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 1),
    )
    codes = {f["rule_code"] for f in out_vat["diagnostics"]["findings"]}
    assert "AMOUNT_VAT_15_NET_VS_GROSS" in codes
    assert "ZERO_OR_NEGATIVE_PAYMENT_LEAK" in codes
    assert "INVALID_OR_TRUNCATED_SERIAL" in codes
    assert "ODOO_UNPOSTED_OR_UNPAID_RISK" in codes

    # Non-1.15x variance
    df_amt_b = _make_df(
        [{"Ticket_Number": f"V{i}", "Date": "2026-10-01", "Payment": 15.0, "Mall_Name": "01 - The View Mall Riyadh"} for i in range(3)]
    )
    out_amt = recon_diagnostics.analyze_pairwise_discrepancies(
        df_vat_a.head(3),
        df_amt_b,
        "SkiData",
        "Odoo",
        start_d=date(2026, 10, 1),
        end_d=date(2026, 10, 1),
    )
    assert "AMOUNT_PER_TICKET_VARIANCE" in {f["rule_code"] for f in out_amt["diagnostics"]["findings"]}


def test_triangulate_three_way_and_valet_diagnostics():
    df_s = _make_df(
        [
            {"Ticket_Number": "COMMON", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_ODOO", "Date": "2026-10-01", "Payment": 20.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_FAB", "Date": "2026-10-01", "Payment": 30.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )
    df_o = _make_df(
        [
            {"Ticket_Number": "COMMON", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_FAB", "Date": "2026-10-01", "Payment": 30.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_SKI", "Date": "2026-10-01", "Payment": 40.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )
    df_f = _make_df(
        [
            {"Ticket_Number": "COMMON", "Date": "2026-10-01", "Payment": 10.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_ODOO", "Date": "2026-10-01", "Payment": 20.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "DROP_SKI", "Date": "2026-10-01", "Payment": 40.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )
    tri = recon_diagnostics.triangulate_three_way(df_s, df_o, df_f)
    assert tri["matched_all_three_count"] == 1
    assert tri["guilty_odoo_count"] == 1
    assert tri["guilty_fabric_count"] == 1
    assert tri["guilty_skidata_count"] == 1
    tri_codes = {f["rule_code"] for f in tri["findings"]}
    assert {"TRI_GUILTY_ODOO_INGESTION", "TRI_GUILTY_FABRIC_ETL", "TRI_GUILTY_SKIDATA_EXPORT"} <= tri_codes

    valet_gap = {
        "by_property": [
            {
                "property_name": "KAFD",
                "pass_tickets": 20,
                "odoo_invoices": 0,
                "missing": 20,
                "missing_amount": 1000.0,
                "duplicate": 2,
                "duplicate_amount": 100.0,
                "wrong_amount": 4,
                "wrong_amount_diff": 60.0,
                "wrong_day": 3,
                "gap_total": 29,
                "is_total": False,
            }
        ],
        "gap_tickets_sample": [
            {"property_name": "KAFD", "gap_type": "wrong_amount", "pass_amount": 115.0, "odoo_amount": 100.0}
            for _ in range(4)
        ],
    }
    v_findings = recon_diagnostics.analyze_valet_gap_root_causes(valet_gap)
    v_codes = {f["rule_code"] for f in v_findings}
    assert {
        "MALL_DATA_NOT_RECEIVED",
        "DUPLICATE_TICKETS_IN_SOURCE",
        "AMOUNT_VAT_15_NET_VS_GROSS",
        "DATE_BOUNDARY_SHIFT_UTC_AST",
    } <= v_codes


def test_non_mock_empty_skidata_does_not_fake_parity_and_ignores_derived_files(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_RECON", "false")
    monkeypatch.setenv("MOCK_ODOO", "false")
    monkeypatch.setenv("MOCK_FABRIC", "false")

    # Create a fake derived Odoo file in source_dir that must be ignored
    source_dir = tmp_path / "Cleaned-Exports"
    source_dir.mkdir()
    pd.DataFrame([{"Ticket_Number": "FAKE1", "Payment": 999}]).to_excel(
        source_dir / "parking_odoo_export.xlsx", index=False
    )

    odoo_mock = MagicMock()
    odoo_mock.last_fetch_telemetry = {"raw_count": 2, "failed_dates": []}
    odoo_mock.fetch_invoices_for_date_range.return_value = _make_df(
        [
            {"Ticket_Number": "880001", "Date": date.today().isoformat(), "Payment": 50.0, "Mall_Name": "01 - The View Mall Riyadh"},
            {"Ticket_Number": "880002", "Date": date.today().isoformat(), "Payment": 50.0, "Mall_Name": "01 - The View Mall Riyadh"},
        ]
    )

    fabric_mock = MagicMock()
    fabric_mock.last_fetch_telemetry = {"raw_count": 0}
    fabric_mock.get_ticket_details_range.return_value = _make_df([])

    sp_mock = MagicMock()
    sp_mock.list_folder_files.return_value = [{"name": "parking_audit_report.xlsx"}]
    sp_mock.get_monthly_file_from_recon_input.return_value = None
    sp_mock.upload_recon_output.return_value = {"webUrl": ""}

    engine = ThreeWayReconEngine(mock_mode=False)
    engine.odoo = odoo_mock
    engine.fabric = fabric_mock
    engine.sharepoint = sp_mock
    engine.paidpass = MagicMock(is_configured=MagicMock(return_value=False))
    engine.valet = MagicMock(is_configured=MagicMock(return_value=False))

    res = engine.run_daily_15days_recon(
        days=2,
        target_end_date=date.today(),
        source_dir=str(source_dir),
        output_dir=str(tmp_path / "out"),
    )

    sk_odoo = res["comparisons"]["skidata_vs_odoo"]
    assert sk_odoo["summary"]["parity_percentage"] == 0.0
    assert sk_odoo["summary"]["matched_days"] == 0
    assert res["diagnostics"]["overall_health"] == "CRITICAL_ISSUES"
    assert "INGEST_WRONG_OR_FILTERED_EXPORT" in {f["rule_code"] for f in res["diagnostics"]["findings"]}

    # Verify Excel workbook includes new diagnostics and mall parity tabs
    wb = openpyxl.load_workbook(res["report_path"])
    assert "Root_Cause_Diagnostics" in wb.sheetnames
    assert "Mall_Parity_Matrix" in wb.sheetnames

    # Verify HTML alert builder renders safely
    html_out = notifier.build_three_way_diagnostics_html(res)
    assert "3-Way Reconciliation Root-Cause Alert" in html_out
    assert notifier.dispatch_three_way_diagnostics_alert(
        res,
        dry_run=True,
        output_html_path=str(tmp_path / "diag_alert.html"),
    )
    assert (tmp_path / "diag_alert.html").exists()

    # Verify monthly live empty file also never synthesizes mock parity
    res_m = engine.run_monthly_recon(
        year_month=date.today().strftime("%Y-%m"),
        recon_mode="skidata_vs_odoo",
        output_dir=str(tmp_path / "out_m"),
    )
    assert res_m["comparisons"]["skidata_vs_odoo"]["summary"]["parity_percentage"] < 100.0
    assert "INGEST_WRONG_OR_FILTERED_EXPORT" in {f["rule_code"] for f in res_m["diagnostics"]["findings"]}
