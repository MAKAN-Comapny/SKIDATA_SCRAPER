"""
recon_diagnostics.py - Deterministic Rule-Based Root-Cause Diagnostics Engine.

Pure Python / pandas rules engine (zero AI/LLM calls) that inspects:
  Layer 1 (INGEST_*): API outages, stale/truncated exports, Qlik Revenue-In-Depth cross-checks, ETL lag.
  Layer 2 (MALL_*):   Missing mall feeds, abnormally small mall volumes vs. peer / 3-week baseline,
                      unmapped Car Park / Facility / PASS IDs, DimLocation join fallbacks.
  Layer 3 (TICKET_*): Date-boundary shifts (+/-1d UTC vs. AST / overnight exits), window edge bleed,
                      source duplicates, device/hour outage clusters, Odoo batch-50 drop patterns.
  Layer 4 (VALUE_*):  15% VAT Net-vs-Gross mismatches, per-ticket rate variance, zero/negative payment leaks,
                      scientific-notation / corrupted serial numbers, Odoo draft/unpaid status gaps.
  Layer 5 (TRI_*):    3-way set-intersection triangulation (SkiData ∩ Fabric ∩ Odoo) proving exact guilty system.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

logger = logging.getLogger("recon_diagnostics")

SKIDATA_CANONICAL_MALLS: Set[str] = {
    "01 - The View Mall Riyadh",
    "02 - Nakheel Mall Dammam",
    "03 - Arab Mall Jeddah",
    "06 - Al Noor Mall Madinah",
}

PAIDPASS_CANONICAL_MALLS: Set[str] = {
    "Al-Hamra-KSA",
    "Olaya",
    "03 - Salam Mall Jeddah",
}

UNMAPPED_MALL_MARKERS: Set[str] = {
    "",
    "Unknown",
    "Unknown Mall",
    "All Malls",
    "PaidPass Unknown",
    "Unknown Property",
}

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "INFO": 3}

SMALL_VOLUME_CRITICAL_RATIO = 0.50
PARTIAL_DROP_RATIO = 0.85
MIN_TICKETS_FOR_MISSING_MALL = 10
MIN_TICKETS_FOR_SMALL_MALL = 20
MIN_BASELINE_FOR_BOTH_ZERO = 25


def _canonical_malls_for_pair(name_a: str, name_b: str) -> Set[str]:
    names_lower = {str(name_a).lower(), str(name_b).lower()}
    if "paidpass" in names_lower:
        return set(PAIDPASS_CANONICAL_MALLS)
    return set(SKIDATA_CANONICAL_MALLS)


def _is_unmapped_mall(mall_name: object) -> bool:
    s = str(mall_name or "").strip()
    if s in UNMAPPED_MALL_MARKERS:
        return True
    if s.startswith("PaidPass Location ") or s.isdigit():
        return True
    return False


def _prep_dataset(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Normalize a transaction DataFrame to consistent diagnostic columns."""
    cols = ["Ticket_Number", "Date", "Payment", "Mall_Name"]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols)

    work = df.copy()
    work["Ticket_Number"] = work.get("Ticket_Number", pd.Series("", index=work.index)).astype(str).str.strip()
    work["Date"] = work.get("Date", pd.Series("", index=work.index)).astype(str).str.strip().str.slice(0, 10)
    work["Payment"] = pd.to_numeric(work.get("Payment", 0.0), errors="coerce").fillna(0.0).astype(float)
    if "Mall_Name" in work.columns:
        work["Mall_Name"] = work["Mall_Name"].fillna("Unknown").astype(str).str.strip()
    else:
        work["Mall_Name"] = "All Malls"

    for opt_col in ("Exit_Device", "In_Time", "Out_Time", "Txn_Time", "State", "Payment_State", "Raw_Car_Park"):
        if opt_col in work.columns:
            work[opt_col] = work[opt_col].fillna("").astype(str).str.strip()
    return work


def _format_dates_label(dates: List[str]) -> str:
    clean = sorted({str(d)[:10] for d in dates if d})
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    return f"{clean[0]} to {clean[-1]} ({len(clean)}d)"


def _make_finding(
    *,
    rule_code: str,
    severity: str,
    scope: str,
    category: str,
    title: str,
    explanation: str,
    recommended_action: str,
    date_label: str = "",
    dates: Optional[List[str]] = None,
    mall_name: str = "Portfolio",
    impact_tickets: int = 0,
    impact_revenue: float = 0.0,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "rule_code": rule_code,
        "severity": severity,
        "scope": scope,
        "category": category,
        "date": date_label,
        "dates": sorted(set(dates or ([date_label] if date_label and len(date_label) == 10 else []))),
        "mall_name": mall_name,
        "impact_tickets": int(abs(impact_tickets)),
        "impact_revenue": round(abs(float(impact_revenue)), 2),
        "share_of_variance_pct": 0.0,
        "title": title,
        "explanation": explanation,
        "recommended_action": recommended_action,
        "evidence": evidence or {},
    }


def _evaluate_ingestion_rules(
    name_a: str,
    name_b: str,
    scope: str,
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    start_d: date,
    end_d: date,
    telemetry_a: Dict[str, Any],
    telemetry_b: Dict[str, Any],
    revenue_summary_df: Optional[pd.DataFrame] = None,
) -> List[Dict[str, Any]]:
    """Layer 1: Upstream API outages, stale/empty exports, Qlik truncation, sync lag."""
    findings: List[Dict[str, Any]] = []

    for sys_name, tel in ((name_a, telemetry_a or {}), (name_b, telemetry_b or {})):
        if tel.get("missing_api_key"):
            findings.append(
                _make_finding(
                    rule_code="INGEST_API_KEY_MISSING",
                    severity="CRITICAL",
                    scope=scope,
                    category="ingestion_outage",
                    title=f"{sys_name} API key is not configured",
                    explanation=(
                        f"{sys_name} credentials/function key were empty during this run, "
                        f"so {sys_name} returned 0 live records."
                    ),
                    recommended_action=f"Verify GitHub Secrets for {sys_name} API key/credentials and re-run.",
                )
            )

        failed_dates = tel.get("failed_dates") or []
        http_errors = tel.get("http_errors") or {}
        if failed_dates:
            sample_err = "; ".join(f"{d}: {http_errors.get(d, 'HTTP error')}" for d in failed_dates[:3])
            findings.append(
                _make_finding(
                    rule_code="INGEST_API_FETCH_FAILED",
                    severity="CRITICAL",
                    scope=scope,
                    category="ingestion_outage",
                    date_label=_format_dates_label(failed_dates),
                    dates=list(failed_dates),
                    title=f"{sys_name} API fetch failed on {len(failed_dates)} day(s)",
                    explanation=(
                        f"{sys_name} API returned errors/timeouts after retries on {', '.join(failed_dates[:5])}. "
                        f"Apparent zero/low data on those dates reflects an API outage rather than missing transactions. ({sample_err})"
                    ),
                    recommended_action=f"Check {sys_name} endpoint health/keys and re-trigger reconciliation once reachable.",
                    evidence={"failed_dates": failed_dates, "http_errors": http_errors},
                )
            )

        if tel.get("query_error"):
            findings.append(
                _make_finding(
                    rule_code="INGEST_API_FETCH_FAILED",
                    severity="CRITICAL",
                    scope=scope,
                    category="ingestion_outage",
                    title=f"{sys_name} upstream query error",
                    explanation=f"Fetching data from {sys_name} failed cleanly with error: {tel['query_error']}",
                    recommended_action=f"Check {sys_name} credentials, network/ODBC connectivity, and workflow logs.",
                    evidence={"query_error": tel["query_error"]},
                )
            )

        if tel.get("sharepoint_missing_or_empty"):
            findings.append(
                _make_finding(
                    rule_code="INGEST_WRONG_OR_FILTERED_EXPORT",
                    severity="CRITICAL",
                    scope=scope,
                    category="ingestion_outage",
                    date_label=f"{start_d} to {end_d}",
                    title=f"No valid {sys_name} export file loaded from SharePoint",
                    explanation=(
                        f"{sys_name} returned 0 rows for {start_d} to {end_d} (file missing, wrong date window, "
                        f"or non-raw file excluded)."
                    ),
                    recommended_action=(
                        "Verify the latest raw Parking-Transactions Excel file is present in SharePoint "
                        "'Ski Data 5' (daily) or 'Recon_Input' (monthly) covering this exact window."
                    ),
                    evidence=dict(tel),
                )
            )

        date_max = tel.get("date_max_in_file")
        if date_max and not tel.get("mock_mode"):
            try:
                max_d = date.fromisoformat(str(date_max)[:10])
                if max_d < end_d:
                    lag_days = (end_d - max_d).days
                    findings.append(
                        _make_finding(
                            rule_code="INGEST_STALE_OR_INCOMPLETE_FILE",
                            severity="CRITICAL",
                            scope=scope,
                            category="stale_source",
                            date_label=end_d.isoformat(),
                            dates=[end_d.isoformat()],
                            title=f"Source file in SharePoint is {lag_days} day(s) behind ({date_max} < {end_d})",
                            explanation=(
                                f"Loaded file '{tel.get('file_name', 'SharePoint export')}' only has transactions up to "
                                f"{date_max}, while reconciliation expects data through {end_d}."
                            ),
                            recommended_action="Run the daily SKIDATA scraper ('scrape-only' or 'daily') to upload fresh transactions to 'Ski Data 5'.",
                            evidence={"file_name": tel.get("file_name"), "date_max": date_max, "expected_end": end_d.isoformat()},
                        )
                    )
            except ValueError:
                pass

    # Whole-feed empty check (if other side has data)
    if df_a.empty and not df_b.empty and not (telemetry_a or {}).get("sharepoint_missing_or_empty"):
        findings.append(
            _make_finding(
                rule_code="INGEST_EMPTY_SOURCE_FEED",
                severity="CRITICAL",
                scope=scope,
                category="ingestion_outage",
                date_label=f"{start_d} to {end_d}",
                title=f"{name_a} returned 0 tickets across the entire window",
                explanation=(
                    f"{name_b} recorded {df_b['Ticket_Number'].nunique():,} tickets ({df_b['Payment'].sum():,.2f} SAR), "
                    f"whereas {name_a} returned 0 records."
                ),
                recommended_action=f"Verify {name_a} source file/API availability for {start_d} to {end_d}.",
                impact_tickets=int(df_b["Ticket_Number"].nunique()),
                impact_revenue=float(df_b["Payment"].sum()),
            )
        )
    elif df_b.empty and not df_a.empty and not (telemetry_b or {}).get("failed_dates") and not (telemetry_b or {}).get("query_error"):
        findings.append(
            _make_finding(
                rule_code="INGEST_EMPTY_SOURCE_FEED",
                severity="CRITICAL",
                scope=scope,
                category="ingestion_outage",
                date_label=f"{start_d} to {end_d}",
                title=f"{name_b} returned 0 records across the entire window",
                explanation=(
                    f"{name_a} recorded {df_a['Ticket_Number'].nunique():,} tickets ({df_a['Payment'].sum():,.2f} SAR), "
                    f"whereas {name_b} returned 0 records."
                ),
                recommended_action=f"Verify {name_b} ingestion job and API/database connectivity for {start_d} to {end_d}.",
                impact_tickets=int(df_a["Ticket_Number"].nunique()),
                impact_revenue=float(df_a["Payment"].sum()),
            )
        )

    # Cross-check Qlik Revenue-In-Depth vs Parking-Transactions if supplied (for raw SkiData vs Fabric)
    if revenue_summary_df is not None and not revenue_summary_df.empty and name_a == "SkiData" and not df_a.empty:
        rev_work = revenue_summary_df.copy()
        rev_work["Date"] = rev_work["Date"].astype(str).str.slice(0, 10)
        txn_grouped = (
            df_a.groupby(["Date", "Mall_Name"], as_index=False)
            .agg(Txn_Tickets=("Ticket_Number", "count"), Txn_Rev=("Payment", "sum"))
        )
        merged_rev = pd.merge(
            rev_work,
            txn_grouped,
            on=["Date", "Mall_Name"],
            how="left",
        ).fillna(0)
        for _, r in merged_rev.iterrows():
            q_tkts = int(r.get("SkiData_Tickets", 0) or 0)
            t_tkts = int(r.get("Txn_Tickets", 0) or 0)
            if q_tkts >= 20 and t_tkts < q_tkts * 0.98 and (q_tkts - t_tkts) >= 5:
                gap = q_tkts - t_tkts
                rev_gap = float(r.get("SkiData_Revenue", 0.0) or 0.0) - float(r.get("Txn_Rev", 0.0) or 0.0)
                findings.append(
                    _make_finding(
                        rule_code="INGEST_QLIK_EXPORT_TRUNCATED",
                        severity="HIGH",
                        scope=scope,
                        category="truncated_export",
                        date_label=str(r["Date"]),
                        dates=[str(r["Date"])],
                        mall_name=str(r["Mall_Name"]),
                        impact_tickets=gap,
                        impact_revenue=rev_gap,
                        title=f"Qlik Parking-Transactions truncated vs. Revenue-In-Depth ({r['Mall_Name']} on {r['Date']})",
                        explanation=(
                            f"SharePoint Revenue-In-Depth reports {q_tkts:,} transactions for {r['Mall_Name']} on {r['Date']}, "
                            f"but Parking-Transactions only contains {t_tkts:,} rows (-{gap:,} missing from raw export)."
                        ),
                        recommended_action="Re-scrape Qlik Parking-Transactions for this date (export likely hit Qlik download/timeout limit).",
                    )
                )

    return findings


def _build_mall_day_matrix(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    name_a: str,
    name_b: str,
    mall_baseline_map: Optional[Dict[str, float]] = None,
) -> pd.DataFrame:
    """Build (Date, Mall_Name) parity matrix comparing unique tickets & revenue."""
    g_a = (
        df_a.groupby(["Date", "Mall_Name"], as_index=False)
        .agg(Tickets_A=("Ticket_Number", "nunique"), Revenue_A=("Payment", "sum"))
        if not df_a.empty
        else pd.DataFrame(columns=["Date", "Mall_Name", "Tickets_A", "Revenue_A"])
    )
    g_b = (
        df_b.groupby(["Date", "Mall_Name"], as_index=False)
        .agg(Tickets_B=("Ticket_Number", "nunique"), Revenue_B=("Payment", "sum"))
        if not df_b.empty
        else pd.DataFrame(columns=["Date", "Mall_Name", "Tickets_B", "Revenue_B"])
    )

    merged = pd.merge(g_a, g_b, on=["Date", "Mall_Name"], how="outer").fillna(0)
    if merged.empty:
        return pd.DataFrame(
            columns=[
                "Date",
                "Mall_Name",
                "Tickets_A",
                "Tickets_B",
                "Diff_Tickets",
                "Revenue_A",
                "Revenue_B",
                "Diff_Revenue",
                "Baseline_Tickets",
                "Status",
                "Primary_Reason_Code",
                "Primary_Reason_Label",
            ]
        )

    merged["Tickets_A"] = merged["Tickets_A"].astype(int)
    merged["Tickets_B"] = merged["Tickets_B"].astype(int)
    merged["Revenue_A"] = merged["Revenue_A"].astype(float).round(2)
    merged["Revenue_B"] = merged["Revenue_B"].astype(float).round(2)
    merged["Diff_Tickets"] = merged["Tickets_A"] - merged["Tickets_B"]
    merged["Diff_Revenue"] = (merged["Revenue_A"] - merged["Revenue_B"]).round(2)

    # Compute per-mall median across other dates as internal baseline when external baseline unavailable
    internal_median: Dict[str, float] = {}
    for mall, grp in merged.groupby("Mall_Name"):
        nonzero = pd.concat([grp["Tickets_A"], grp["Tickets_B"]])
        nonzero = nonzero[nonzero > 0]
        internal_median[str(mall)] = float(nonzero.median()) if not nonzero.empty else 0.0

    baselines: List[float] = []
    statuses: List[str] = []
    reason_codes: List[str] = []
    reason_labels: List[str] = []

    for _, row in merged.iterrows():
        mall = str(row["Mall_Name"])
        ta = int(row["Tickets_A"])
        tb = int(row["Tickets_B"])
        diff_t = int(row["Diff_Tickets"])
        diff_r = float(row["Diff_Revenue"])
        base = float((mall_baseline_map or {}).get(mall) or internal_median.get(mall, 0.0))
        baselines.append(round(base, 1))

        if ta == tb and abs(diff_r) < 1.0:
            statuses.append("MATCH")
            reason_codes.append("MATCH")
            reason_labels.append("In Sync")
            continue

        if ta > 0 and tb == 0:
            statuses.append(f"MISSING_IN_{name_b.upper()}")
            reason_codes.append("MALL_DATA_NOT_RECEIVED")
            reason_labels.append(f"No {name_b} data for mall")
        elif tb > 0 and ta == 0:
            statuses.append(f"MISSING_IN_{name_a.upper()}")
            reason_codes.append("MALL_DATA_NOT_RECEIVED")
            reason_labels.append(f"No {name_a} data for mall")
        elif _is_unmapped_mall(mall):
            statuses.append("UNMAPPED_MALL")
            reason_codes.append("MALL_UNMAPPED_FACILITY_NAME")
            reason_labels.append("Unmapped Car Park / Facility")
        elif ta > 0 and tb > 0 and (
            (tb < ta * SMALL_VOLUME_CRITICAL_RATIO and (ta - tb) >= MIN_TICKETS_FOR_SMALL_MALL)
            or (ta < tb * SMALL_VOLUME_CRITICAL_RATIO and (tb - ta) >= MIN_TICKETS_FOR_SMALL_MALL)
        ):
            statuses.append("SMALL_VOLUME")
            short_side = name_b if tb < ta else name_a
            reason_codes.append("MALL_VOLUME_ABNORMALLY_SMALL")
            reason_labels.append(f"{short_side} mall volume abnormally small")
        elif diff_t == 0 and abs(diff_r) >= 1.0:
            statuses.append("AMOUNT_MISMATCH")
            reason_codes.append("AMOUNT_PER_TICKET_VARIANCE")
            reason_labels.append("Ticket counts match; SAR amount differs")
        else:
            statuses.append("MISMATCH")
            reason_codes.append("PARTIAL_MISMATCH")
            reason_labels.append(f"Variance of {diff_t:+d} tickets")

    merged["Baseline_Tickets"] = baselines
    merged["Status"] = statuses
    merged["Primary_Reason_Code"] = reason_codes
    merged["Primary_Reason_Label"] = reason_labels
    return merged.sort_values(by=["Date", "Mall_Name"], ascending=[False, True]).reset_index(drop=True)


def _evaluate_mall_rules(
    mall_df: pd.DataFrame,
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    name_a: str,
    name_b: str,
    scope: str,
    canonical_malls: Set[str],
    mall_baseline_map: Optional[Dict[str, float]],
    telemetry_a: Dict[str, Any],
    telemetry_b: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Layer 2: Missing mall feeds, small/partial mall volumes, unmapped car parks."""
    findings: List[Dict[str, Any]] = []
    if df_a.empty and df_b.empty:
        return findings

    # 1. Check canonical malls completely missing across the entire window on one or both sides
    malls_a = set(df_a["Mall_Name"].unique()) if not df_a.empty else set()
    malls_b = set(df_b["Mall_Name"].unique()) if not df_b.empty else set()
    for mall in sorted(canonical_malls):
        in_a = mall in malls_a
        in_b = mall in malls_b
        if in_a and not in_b and not df_b.empty:
            cnt_a = int(df_a[df_a["Mall_Name"] == mall]["Ticket_Number"].nunique())
            rev_a = float(df_a[df_a["Mall_Name"] == mall]["Payment"].sum())
            if cnt_a >= MIN_TICKETS_FOR_MISSING_MALL:
                findings.append(
                    _make_finding(
                        rule_code="MALL_ENTIRELY_ABSENT_IN_WINDOW",
                        severity="CRITICAL",
                        scope=scope,
                        category="missing_mall",
                        mall_name=mall,
                        impact_tickets=cnt_a,
                        impact_revenue=rev_a,
                        title=f"No {name_b} data received for {mall} across entire period",
                        explanation=(
                            f"{name_a} has {cnt_a:,} tickets ({rev_a:,.2f} SAR) for {mall}, "
                            f"but {name_b} has 0 records for this mall on every date in the window."
                        ),
                        recommended_action=f"Check {name_b} facility/car-park mapping and ingestion pipeline specifically for {mall}.",
                        evidence={"missing_side": name_b, "peer_tickets": cnt_a},
                    )
                )
        elif in_b and not in_a and not df_a.empty:
            cnt_b = int(df_b[df_b["Mall_Name"] == mall]["Ticket_Number"].nunique())
            rev_b = float(df_b[df_b["Mall_Name"] == mall]["Payment"].sum())
            if cnt_b >= MIN_TICKETS_FOR_MISSING_MALL:
                findings.append(
                    _make_finding(
                        rule_code="MALL_ENTIRELY_ABSENT_IN_WINDOW",
                        severity="CRITICAL",
                        scope=scope,
                        category="missing_mall",
                        mall_name=mall,
                        impact_tickets=cnt_b,
                        impact_revenue=rev_b,
                        title=f"No {name_a} data received for {mall} across entire period",
                        explanation=(
                            f"{name_b} has {cnt_b:,} tickets ({rev_b:,.2f} SAR) for {mall}, "
                            f"but {name_a} has 0 records for this mall on every date in the window."
                        ),
                        recommended_action=f"Verify {name_a} export/query filter includes {mall}.",
                        evidence={"missing_side": name_a, "peer_tickets": cnt_b},
                    )
                )

    # 2. Per-(Date, Mall) missing and small-volume diagnostics (consolidated by Mall + Side + Rule)
    absent_whole_malls = {
        f["mall_name"] for f in findings if f["rule_code"] == "MALL_ENTIRELY_ABSENT_IN_WINDOW"
    }

    missing_day_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    small_day_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    partial_day_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    failed_a = set((telemetry_a or {}).get("failed_dates") or [])
    failed_b = set((telemetry_b or {}).get("failed_dates") or [])

    if not mall_df.empty:
        for _, row in mall_df.iterrows():
            mall = str(row["Mall_Name"])
            d_str = str(row["Date"])
            ta = int(row["Tickets_A"])
            tb = int(row["Tickets_B"])
            ra = float(row["Revenue_A"])
            rb = float(row["Revenue_B"])
            base = float(row["Baseline_Tickets"] or 0.0)

            if mall in absent_whole_malls or _is_unmapped_mall(mall):
                continue

            if ta >= MIN_TICKETS_FOR_MISSING_MALL and tb == 0 and d_str not in failed_b:
                missing_day_buckets.setdefault((mall, name_b), []).append(
                    {"date": d_str, "expected": ta, "actual": 0, "rev": ra, "baseline": base}
                )
                continue
            if tb >= MIN_TICKETS_FOR_MISSING_MALL and ta == 0 and d_str not in failed_a:
                missing_day_buckets.setdefault((mall, name_a), []).append(
                    {"date": d_str, "expected": tb, "actual": 0, "rev": rb, "baseline": base}
                )
                continue

            # Small volume checks on either side vs peer or historical baseline
            if ta > 0 and tb > 0:
                if tb < ta * SMALL_VOLUME_CRITICAL_RATIO and (ta - tb) >= MIN_TICKETS_FOR_SMALL_MALL:
                    small_day_buckets.setdefault((mall, name_b), []).append(
                        {"date": d_str, "expected": ta, "actual": tb, "rev": ra - rb, "baseline": base}
                    )
                elif ta < tb * SMALL_VOLUME_CRITICAL_RATIO and (tb - ta) >= MIN_TICKETS_FOR_SMALL_MALL:
                    small_day_buckets.setdefault((mall, name_a), []).append(
                        {"date": d_str, "expected": tb, "actual": ta, "rev": rb - ra, "baseline": base}
                    )
                elif tb < ta * PARTIAL_DROP_RATIO and (ta - tb) >= MIN_TICKETS_FOR_SMALL_MALL:
                    partial_day_buckets.setdefault((mall, name_b), []).append(
                        {"date": d_str, "expected": ta, "actual": tb, "rev": ra - rb, "baseline": base}
                    )
                elif ta < tb * PARTIAL_DROP_RATIO and (tb - ta) >= MIN_TICKETS_FOR_SMALL_MALL:
                    partial_day_buckets.setdefault((mall, name_a), []).append(
                        {"date": d_str, "expected": tb, "actual": ta, "rev": rb - ra, "baseline": base}
                    )

    # Check whether any canonical mall had BOTH A=0 and B=0 on active days despite strong baseline
    all_dates = sorted(set(mall_df["Date"].unique())) if not mall_df.empty else []
    if all_dates and mall_baseline_map:
        present_pairs = set(zip(mall_df["Date"], mall_df["Mall_Name"]))
        for mall in sorted(canonical_malls):
            base = float(mall_baseline_map.get(mall, 0.0) or 0.0)
            if base < MIN_BASELINE_FOR_BOTH_ZERO or mall in absent_whole_malls:
                continue
            zero_both_dates = [d for d in all_dates if (d, mall) not in present_pairs]
            if zero_both_dates:
                findings.append(
                    _make_finding(
                        rule_code="MALL_BOTH_SIDES_ZERO_VS_BASELINE",
                        severity="MEDIUM",
                        scope=scope,
                        category="missing_mall",
                        date_label=_format_dates_label(zero_both_dates),
                        dates=zero_both_dates,
                        mall_name=mall,
                        impact_tickets=int(round(base * len(zero_both_dates))),
                        impact_revenue=0.0,
                        title=f"No data for {mall} in either {name_a} or {name_b} on {len(zero_both_dates)} day(s)",
                        explanation=(
                            f"Both {name_a} and {name_b} recorded 0 tickets for {mall} on {', '.join(zero_both_dates[:4])} "
                            f"(3-week baseline averages ~{base:,.0f} tickets/day)."
                        ),
                        recommended_action=f"Check whether {mall} gate system or scheduled export was offline on these date(s).",
                        evidence={"dates": zero_both_dates, "baseline_tickets": base},
                    )
                )

    for (mall, missing_side), items in sorted(missing_day_buckets.items()):
        dates_list = [x["date"] for x in items]
        tot_t = sum(x["expected"] for x in items)
        tot_r = sum(x["rev"] for x in items)
        peer_side = name_a if missing_side == name_b else name_b
        findings.append(
            _make_finding(
                rule_code="MALL_DATA_NOT_RECEIVED",
                severity="CRITICAL",
                scope=scope,
                category="missing_mall",
                date_label=_format_dates_label(dates_list),
                dates=dates_list,
                mall_name=mall,
                impact_tickets=tot_t,
                impact_revenue=tot_r,
                title=f"Did not receive {mall} data in {missing_side} ({_format_dates_label(dates_list)})",
                explanation=(
                    f"{peer_side} recorded {tot_t:,} tickets ({tot_r:,.2f} SAR) for {mall} across "
                    f"{', '.join(dates_list[:5])}, while {missing_side} received 0 tickets."
                ),
                recommended_action=f"Check {missing_side} pipeline logs for {mall} on {_format_dates_label(dates_list)} and re-ingest.",
                evidence={"missing_side": missing_side, "dates": dates_list},
            )
        )

    for (mall, short_side), items in sorted(small_day_buckets.items()):
        dates_list = [x["date"] for x in items]
        tot_exp = sum(x["expected"] for x in items)
        tot_act = sum(x["actual"] for x in items)
        tot_gap = tot_exp - tot_act
        tot_rev_gap = sum(x["rev"] for x in items)
        pct_short = ((tot_exp - tot_act) / tot_exp * 100.0) if tot_exp > 0 else 0.0
        peer_side = name_a if short_side == name_b else name_b
        base_avg = max((x["baseline"] for x in items), default=0.0)
        base_note = f" (historical baseline ~{base_avg:,.0f}/day)" if base_avg > 0 else ""
        findings.append(
            _make_finding(
                rule_code="MALL_VOLUME_ABNORMALLY_SMALL",
                severity="HIGH",
                scope=scope,
                category="small_mall_data",
                date_label=_format_dates_label(dates_list),
                dates=dates_list,
                mall_name=mall,
                impact_tickets=tot_gap,
                impact_revenue=tot_rev_gap,
                title=f"{mall} data in {short_side} is unusually small ({pct_short:.0f}% lower)",
                explanation=(
                    f"{short_side} received only {tot_act:,} tickets for {mall} vs. {tot_exp:,} in {peer_side} "
                    f"({pct_short:.1f}% smaller; {tot_gap:,} tickets / {tot_rev_gap:,.2f} SAR missing){base_note}."
                ),
                recommended_action=f"Audit {short_side} partial export or stopped batch ingestion for {mall} on {_format_dates_label(dates_list)}.",
                evidence={"short_side": short_side, "actual": tot_act, "expected": tot_exp, "dates": dates_list},
            )
        )

    for (mall, short_side), items in sorted(partial_day_buckets.items()):
        dates_list = [x["date"] for x in items]
        tot_exp = sum(x["expected"] for x in items)
        tot_act = sum(x["actual"] for x in items)
        tot_gap = tot_exp - tot_act
        tot_rev_gap = sum(x["rev"] for x in items)
        pct_short = ((tot_exp - tot_act) / tot_exp * 100.0) if tot_exp > 0 else 0.0
        peer_side = name_a if short_side == name_b else name_b
        findings.append(
            _make_finding(
                rule_code="MALL_PARTIAL_DROP",
                severity="MEDIUM",
                scope=scope,
                category="small_mall_data",
                date_label=_format_dates_label(dates_list),
                dates=dates_list,
                mall_name=mall,
                impact_tickets=tot_gap,
                impact_revenue=tot_rev_gap,
                title=f"Partial volume shortfall for {mall} in {short_side} (-{pct_short:.1f}%)",
                explanation=(
                    f"{short_side} has {tot_act:,} tickets vs. {tot_exp:,} in {peer_side} for {mall} "
                    f"on {_format_dates_label(dates_list)} (gap: {tot_gap:,} tickets / {tot_rev_gap:,.2f} SAR)."
                ),
                recommended_action=f"Inspect ticket-level drilldown for {mall} to determine if gaps are failed batches or date shifts.",
                evidence={"short_side": short_side, "actual": tot_act, "expected": tot_exp, "dates": dates_list},
            )
        )

    # 3. Unmapped mall / DimLocation join fallback diagnostics
    for side_name, df_side, tel in ((name_a, df_a, telemetry_a or {}), (name_b, df_b, telemetry_b or {})):
        if df_side.empty:
            continue
        raw_names = tel.get("unmapped_car_parks") or {}
        unmapped_mask = df_side["Mall_Name"].map(_is_unmapped_mall)
        if raw_names:
            unmapped_mask = unmapped_mask | df_side["Mall_Name"].isin(set(raw_names.keys()))
        unmapped_cnt = max(int(unmapped_mask.sum()), sum(int(v) for v in raw_names.values()))
        if unmapped_cnt > 0:
            sample_raw = ", ".join(f"'{k}' ({v})" for k, v in list(raw_names.items())[:4])
            if not sample_raw:
                sample_vals = df_side.loc[unmapped_mask, "Mall_Name"].value_counts().head(4).to_dict()
                sample_raw = ", ".join(f"'{k}' ({v})" for k, v in sample_vals.items())
            impact_rev = float(df_side.loc[unmapped_mask, "Payment"].sum()) if unmapped_mask.any() else 0.0
            findings.append(
                _make_finding(
                    rule_code="MALL_UNMAPPED_FACILITY_NAME",
                    severity="HIGH" if unmapped_cnt >= 10 else "MEDIUM",
                    scope=scope,
                    category="mapping_mismatch",
                    mall_name="Unmapped / Unknown",
                    impact_tickets=unmapped_cnt,
                    impact_revenue=impact_rev,
                    title=f"{unmapped_cnt:,} ticket(s) in {side_name} have unmapped mall/facility names",
                    explanation=(
                        f"{side_name} contains {unmapped_cnt:,} tickets whose facility/car-park could not map to a canonical mall "
                        f"({sample_raw}), causing canonical mall totals to appear short."
                    ),
                    recommended_action="Add the missing facility/prefix mapping in skidata_reader.py, odoo_reader.py, or paidpass_reader.py.",
                    evidence={"side": side_name, "unmapped_samples": sample_raw},
                )
            )
        if tel.get("dim_join_fallback"):
            findings.append(
                _make_finding(
                    rule_code="MALL_DIMLOCATION_JOIN_MISS",
                    severity="MEDIUM",
                    scope=scope,
                    category="mapping_mismatch",
                    title=f"{side_name} DimLocation SQL JOIN failed and fell back to raw IDs",
                    explanation="Fabric could not join DimLocation, so mall attribution relied on raw location IDs.",
                    recommended_action="Check Fabric DimLocation/DimMalls table schema and permissions.",
                )
            )

    return findings


def _parse_hour_safe(ts_str: str) -> Optional[int]:
    if not ts_str:
        return None
    ts = pd.to_datetime(ts_str, errors="coerce")
    if pd.isna(ts):
        return None
    return int(ts.hour)


def _evaluate_ticket_and_date_rules(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    name_a: str,
    name_b: str,
    scope: str,
    start_d: date,
    end_d: date,
    df_a_adjacent: Optional[pd.DataFrame] = None,
    df_b_adjacent: Optional[pd.DataFrame] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, str]], Dict[str, Any]]:
    """
    Layer 3: Cross-date (+/-1d) shift detection, duplicate rows, device/hour clustering, batch-drop patterns.
    Returns (findings, ticket_reasons_map, summary_counters).
    """
    findings: List[Dict[str, Any]] = []
    ticket_reasons: Dict[str, Dict[str, str]] = {}

    # 1. Source duplicate checks (multiple rows per unique Ticket_Number within [start_d, end_d])
    dup_a = int(df_a.duplicated(subset=["Ticket_Number"]).sum()) if not df_a.empty else 0
    dup_b = int(df_b.duplicated(subset=["Ticket_Number"]).sum()) if not df_b.empty else 0
    for side_name, df_side, dup_cnt in ((name_a, df_a, dup_a), (name_b, df_b, dup_b)):
        if dup_cnt > 0:
            dup_rows = df_side[df_side.duplicated(subset=["Ticket_Number"], keep="first")]
            findings.append(
                _make_finding(
                    rule_code="DUPLICATE_TICKETS_IN_SOURCE",
                    severity="HIGH" if dup_cnt >= 5 else "MEDIUM",
                    scope=scope,
                    category="duplicates",
                    date_label=_format_dates_label(dup_rows["Date"].tolist()),
                    dates=dup_rows["Date"].tolist(),
                    impact_tickets=dup_cnt,
                    impact_revenue=float(dup_rows["Payment"].sum()),
                    title=f"{dup_cnt:,} duplicate ticket row(s) detected inside {side_name}",
                    explanation=(
                        f"{side_name} contains {dup_cnt:,} extra duplicate row(s) sharing the same Ticket_Number "
                        f"(inflating {side_name} revenue by {float(dup_rows['Payment'].sum()):,.2f} SAR)."
                    ),
                    recommended_action=f"Check deduplication or duplicate invoice posting in {side_name}.",
                )
            )

    # Deduplicate on [Ticket_Number] for global ticket set alignment
    dedup_a = df_a.drop_duplicates(subset=["Ticket_Number"], keep="last") if not df_a.empty else df_a
    dedup_b = df_b.drop_duplicates(subset=["Ticket_Number"], keep="last") if not df_b.empty else df_b

    full_a = (
        pd.concat([dedup_a, _prep_dataset(df_a_adjacent)], ignore_index=True).drop_duplicates(
            subset=["Ticket_Number"], keep="first"
        )
        if df_a_adjacent is not None and not df_a_adjacent.empty
        else dedup_a
    )
    full_b = (
        pd.concat([dedup_b, _prep_dataset(df_b_adjacent)], ignore_index=True).drop_duplicates(
            subset=["Ticket_Number"], keep="first"
        )
        if df_b_adjacent is not None and not df_b_adjacent.empty
        else dedup_b
    )

    map_a_dates = dict(zip(full_a["Ticket_Number"], full_a["Date"])) if not full_a.empty else {}
    map_b_dates = dict(zip(full_b["Ticket_Number"], full_b["Date"])) if not full_b.empty else {}

    set_a = set(dedup_a["Ticket_Number"]) if not dedup_a.empty else set()
    set_b = set(dedup_b["Ticket_Number"]) if not dedup_b.empty else set()

    # Global sets missing across the window vs present on adjacent dates (date shifts)
    missing_in_b_ids = set_a - set_b
    missing_in_a_ids = set_b - set_a

    # Also detect tickets present in BOTH sets within the window, but booked on DIFFERENT Date!
    in_both = set_a & set_b
    same_window_date_shifted_count = 0
    if in_both:
        merged_dates = pd.merge(
            dedup_a[["Ticket_Number", "Date", "Mall_Name", "Payment"]],
            dedup_b[["Ticket_Number", "Date"]],
            on="Ticket_Number",
            suffixes=("_A", "_B"),
        )
        diff_date_df = merged_dates[merged_dates["Date_A"] != merged_dates["Date_B"]]
        same_window_date_shifted_count = int(len(diff_date_df))
        if same_window_date_shifted_count > 0:
            shifted_dates = diff_date_df["Date_A"].tolist()
            findings.append(
                _make_finding(
                    rule_code="DATE_BOUNDARY_SHIFT_UTC_AST",
                    severity="HIGH" if same_window_date_shifted_count >= 10 else "MEDIUM",
                    scope=scope,
                    category="date_shift",
                    date_label=_format_dates_label(shifted_dates),
                    dates=shifted_dates,
                    impact_tickets=same_window_date_shifted_count,
                    impact_revenue=float(diff_date_df["Payment"].sum()),
                    title=f"{same_window_date_shifted_count:,} matched ticket(s) shifted across adjacent calendar days",
                    explanation=(
                        f"{same_window_date_shifted_count:,} tickets exist in both {name_a} and {name_b} but appear under "
                        f"different calendar dates (typically 00:00–03:00 AM UTC+3 midnight shift or overnight exit date difference)."
                    ),
                    recommended_action=f"Align date extraction to AST Transaction Date/Time between {name_a} and {name_b}.",
                )
            )
            for _, dr in diff_date_df.iterrows():
                ticket_reasons[str(dr["Ticket_Number"])] = {
                    "code": "DATE_SHIFT",
                    "detail": f"{name_a} {dr['Date_A']} vs {name_b} {dr['Date_B']}",
                }

    # Check missing_in_b against adjacent dates in full_b (window-edge bleed!)
    edge_bleed_b_df = (
        dedup_a[dedup_a["Ticket_Number"].isin(missing_in_b_ids & set(map_b_dates.keys()))]
        if missing_in_b_ids
        else pd.DataFrame()
    )
    if not edge_bleed_b_df.empty:
        bleed_cnt = int(len(edge_bleed_b_df))
        bleed_rev = float(edge_bleed_b_df["Payment"].sum())
        for _, br in edge_bleed_b_df.iterrows():
            tkt = str(br["Ticket_Number"])
            ticket_reasons[tkt] = {
                "code": "WINDOW_EDGE_BLEED",
                "detail": f"Present in {name_b} on adjacent boundary date {map_b_dates.get(tkt)}",
            }
        findings.append(
            _make_finding(
                rule_code="WINDOW_EDGE_BLEED",
                severity="MEDIUM",
                scope=scope,
                category="date_shift",
                date_label=_format_dates_label(edge_bleed_b_df["Date"].tolist()),
                dates=edge_bleed_b_df["Date"].tolist(),
                impact_tickets=bleed_cnt,
                impact_revenue=bleed_rev,
                title=f"{bleed_cnt:,} ticket(s) shifted outside window boundary in {name_b}",
                explanation=(
                    f"{bleed_cnt:,} tickets in {name_a} near {start_d} / {end_d} are actually recorded in {name_b} "
                    f"on the adjacent day just outside [{start_d}..{end_d}] (cutoff/midnight shift)."
                ),
                recommended_action="No missing revenue — window boundary date difference between systems.",
            )
        )

    edge_bleed_a_df = (
        dedup_b[dedup_b["Ticket_Number"].isin(missing_in_a_ids & set(map_a_dates.keys()))]
        if missing_in_a_ids
        else pd.DataFrame()
    )
    if not edge_bleed_a_df.empty:
        bleed_cnt = int(len(edge_bleed_a_df))
        bleed_rev = float(edge_bleed_a_df["Payment"].sum())
        for _, br in edge_bleed_a_df.iterrows():
            tkt = str(br["Ticket_Number"])
            ticket_reasons[tkt] = {
                "code": "WINDOW_EDGE_BLEED",
                "detail": f"Present in {name_a} on adjacent boundary date {map_a_dates.get(tkt)}",
            }
        findings.append(
            _make_finding(
                rule_code="WINDOW_EDGE_BLEED",
                severity="MEDIUM",
                scope=scope,
                category="date_shift",
                date_label=_format_dates_label(edge_bleed_a_df["Date"].tolist()),
                dates=edge_bleed_a_df["Date"].tolist(),
                impact_tickets=bleed_cnt,
                impact_revenue=bleed_rev,
                title=f"{bleed_cnt:,} ticket(s) in {name_b} shifted outside window boundary of {name_a}",
                explanation=(
                    f"{bleed_cnt:,} tickets in {name_b} near {start_d} / {end_d} exist in {name_a} on the adjacent "
                    f"boundary day outside [{start_d}..{end_d}]."
                ),
                recommended_action="No missing revenue — window boundary date difference between systems.",
            )
        )

    # Genuine missing tickets (neither in window nor in adjacent day)
    true_missing_in_b = missing_in_b_ids - set(map_b_dates.keys())
    true_missing_df = dedup_a[dedup_a["Ticket_Number"].isin(true_missing_in_b)].copy() if true_missing_in_b else pd.DataFrame()

    for tkt in true_missing_in_b:
        ticket_reasons.setdefault(str(tkt), {"code": "TRUE_MISSING", "detail": f"Absent in {name_b}"})

    # Check if variance is strictly concentrated on end_d (latest-day sync lag)
    if not true_missing_df.empty and (end_d - start_d).days >= 2:
        end_str = end_d.isoformat()
        on_end_cnt = int((true_missing_df["Date"] == end_str).sum())
        if on_end_cnt >= 10 and (on_end_cnt / len(true_missing_df)) >= 0.85:
            findings.append(
                _make_finding(
                    rule_code="INGEST_SYNC_LAG_LATEST_DAY",
                    severity="HIGH",
                    scope=scope,
                    category="sync_lag",
                    date_label=end_str,
                    dates=[end_str],
                    impact_tickets=on_end_cnt,
                    impact_revenue=float(true_missing_df.loc[true_missing_df["Date"] == end_str, "Payment"].sum()),
                    title=f"{(on_end_cnt / len(true_missing_df) * 100):.0f}% of missing {name_b} tickets are on latest day ({end_str})",
                    explanation=(
                        f"{on_end_cnt:,} of {len(true_missing_df):,} missing tickets occur strictly on the most recent day "
                        f"({end_str}), while earlier days match — typical downstream {name_b} ingestion sync lag."
                    ),
                    recommended_action=f"Check if {name_b} scheduled sync finished for {end_str} and re-run after sync completes.",
                )
            )

    # Check device clustering & batch-50 drops per (Date, Mall)
    if not true_missing_df.empty:
        has_dev = "Exit_Device" in true_missing_df.columns
        has_time = "Txn_Time" in true_missing_df.columns or "Out_Time" in true_missing_df.columns
        for (d_str, mall), grp in true_missing_df.groupby(["Date", "Mall_Name"]):
            g_cnt = int(len(grp))
            g_rev = float(grp["Payment"].sum())
            if g_cnt >= 10 and has_dev:
                devs = grp["Exit_Device"][grp["Exit_Device"] != ""]
                if not devs.empty:
                    top_dev = devs.value_counts().index[0]
                    top_cnt = int(devs.value_counts().iloc[0])
                    if top_cnt >= 5 and (top_cnt / g_cnt) >= 0.60:
                        findings.append(
                            _make_finding(
                                rule_code="DEVICE_OR_TIME_WINDOW_OUTAGE",
                                severity="HIGH",
                                scope=scope,
                                category="device_outage",
                                date_label=str(d_str),
                                dates=[str(d_str)],
                                mall_name=str(mall),
                                impact_tickets=top_cnt,
                                impact_revenue=float(grp.loc[grp["Exit_Device"] == top_dev, "Payment"].sum()),
                                title=f"{top_cnt}/{g_cnt} missing tickets clustered on device '{top_dev}' ({mall})",
                                explanation=(
                                    f"On {d_str} at {mall}, {top_cnt} of {g_cnt} tickets missing in {name_b} originated "
                                    f"from a single exit/payment lane ('{top_dev}')."
                                ),
                                recommended_action=f"Verify connectivity/sync for lane '{top_dev}' at {mall} on {d_str}.",
                            )
                        )

            if g_cnt >= 25 and (g_cnt % 50 == 0 or (45 <= g_cnt <= 55 and name_b == "Odoo")):
                findings.append(
                    _make_finding(
                        rule_code="BATCH_CHUNK_DROP_PATTERN",
                        severity="MEDIUM",
                        scope=scope,
                        category="batch_failure",
                        date_label=str(d_str),
                        dates=[str(d_str)],
                        mall_name=str(mall),
                        impact_tickets=g_cnt,
                        impact_revenue=g_rev,
                        title=f"Missing {name_b} count ({g_cnt}) matches ~50-ticket batch chunk size ({mall} on {d_str})",
                        explanation=(
                            f"{mall} on {d_str} is missing {g_cnt} tickets ({g_rev:,.2f} SAR), matching SKIDATA-Odoo batch_size=50 failure pattern."
                        ),
                        recommended_action="Re-run SKIDATA-Odoo importer for this date (auto-heal retries failed 50-record RPC chunks).",
                    )
                )
            elif g_cnt >= 10 and has_time:
                t_col = "Txn_Time" if ("Txn_Time" in grp.columns and grp["Txn_Time"].astype(bool).any()) else "Out_Time"
                hrs = grp[t_col].map(_parse_hour_safe).dropna()
                if not hrs.empty:
                    hr_span = int(hrs.max() - hrs.min())
                    if hr_span <= 2 and g_cnt >= 15:
                        findings.append(
                            _make_finding(
                                rule_code="DEVICE_OR_TIME_WINDOW_OUTAGE",
                                severity="MEDIUM",
                                scope=scope,
                                category="device_outage",
                                date_label=str(d_str),
                                dates=[str(d_str)],
                                mall_name=str(mall),
                                impact_tickets=g_cnt,
                                impact_revenue=g_rev,
                                title=f"All {g_cnt} missing tickets occurred within {int(hrs.min()):02d}:00–{int(hrs.max()):02d}:59 ({mall})",
                                explanation=(
                                    f"Missing {name_b} tickets for {mall} on {d_str} are tightly concentrated inside a "
                                    f"{hr_span + 1}-hour window ({int(hrs.min()):02d}:00 to {int(hrs.max()):02d}:59)."
                                ),
                                recommended_action=f"Check {name_b} ingestion logs around {int(hrs.min()):02d}:00 AST on {d_str}.",
                            )
                        )

    counters = {
        "duplicate_count": dup_a + dup_b,
        "date_shifted_count": same_window_date_shifted_count + len(edge_bleed_b_df) + len(edge_bleed_a_df),
        "true_missing_in_b_count": len(true_missing_in_b),
        "true_missing_in_a_count": len(missing_in_a_ids - set(map_a_dates.keys())),
    }
    return findings, ticket_reasons, counters


def _evaluate_value_and_format_rules(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    name_a: str,
    name_b: str,
    scope: str,
    raw_skidata_df: Optional[pd.DataFrame],
    telemetry_a: Dict[str, Any],
    telemetry_b: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, str]], Dict[str, int]]:
    """Layer 4: Matched-ticket amount/VAT ratios, zero/negative payment leaks, corrupted serials, Odoo states."""
    findings: List[Dict[str, Any]] = []
    ticket_reasons: Dict[str, Dict[str, str]] = {}

    dedup_a = df_a.drop_duplicates(subset=["Ticket_Number"], keep="last") if not df_a.empty else df_a
    dedup_b = df_b.drop_duplicates(subset=["Ticket_Number"], keep="last") if not df_b.empty else df_b

    matched_amount_diff_count = 0
    zero_leak_count = 0

    # 1. Per-ticket amount variance on matched tickets (T in A ∩ B)
    if not dedup_a.empty and not dedup_b.empty:
        both = pd.merge(
            dedup_a[["Ticket_Number", "Date", "Mall_Name", "Payment"]],
            dedup_b[["Ticket_Number", "Payment"]],
            on="Ticket_Number",
            suffixes=("_A", "_B"),
        )
        both["Amt_Diff"] = (both["Payment_A"] - both["Payment_B"]).round(2)
        diff_df = both[both["Amt_Diff"].abs() >= 0.01].copy()
        matched_amount_diff_count = int(len(diff_df))

        if matched_amount_diff_count > 0:
            # Check for systematic 15% VAT Net-vs-Gross discrepancy (ratio ~ 1.15)
            pos = diff_df[(diff_df["Payment_A"] > 0) & (diff_df["Payment_B"] > 0)].copy()
            vat_mask = pd.Series(False, index=pos.index)
            if not pos.empty:
                r_ab = pos["Payment_A"] / pos["Payment_B"]
                r_ba = pos["Payment_B"] / pos["Payment_A"]
                vat_mask = (r_ab - 1.15).abs().le(0.02) | (r_ba - 1.15).abs().le(0.02)

            vat_cnt = int(vat_mask.sum())
            if vat_cnt >= 3 and (vat_cnt / matched_amount_diff_count) >= 0.70:
                net_diff_sar = float(diff_df["Amt_Diff"].sum())
                findings.append(
                    _make_finding(
                        rule_code="AMOUNT_VAT_15_NET_VS_GROSS",
                        severity="HIGH",
                        scope=scope,
                        category="value_mismatch",
                        date_label=_format_dates_label(diff_df["Date"].tolist()),
                        dates=diff_df["Date"].tolist(),
                        impact_tickets=matched_amount_diff_count,
                        impact_revenue=abs(net_diff_sar),
                        title=f"15% VAT Net vs. Gross mismatch across {vat_cnt:,} matched ticket(s)",
                        explanation=(
                            f"Ticket IDs match across {name_a} and {name_b}, but {vat_cnt:,} of {matched_amount_diff_count:,} "
                            f"amount-differing tickets show an exact ~1.15x (15% VAT) ratio (net variance {net_diff_sar:+,.2f} SAR)."
                        ),
                        recommended_action="Verify tax inclusion/exclusion settings in the downstream importer/query.",
                    )
                )
                for tkt in diff_df["Ticket_Number"].head(200):
                    ticket_reasons[str(tkt)] = {"code": "VAT_1.15X", "detail": "15% VAT net-vs-gross ratio"}
            else:
                for mall, mgrp in diff_df.groupby("Mall_Name"):
                    m_cnt = int(len(mgrp))
                    m_rev = float(mgrp["Amt_Diff"].sum())
                    findings.append(
                        _make_finding(
                            rule_code="AMOUNT_PER_TICKET_VARIANCE",
                            severity="MEDIUM" if abs(m_rev) < 500 else "HIGH",
                            scope=scope,
                            category="value_mismatch",
                            date_label=_format_dates_label(mgrp["Date"].tolist()),
                            dates=mgrp["Date"].tolist(),
                            mall_name=str(mall),
                            impact_tickets=m_cnt,
                            impact_revenue=abs(m_rev),
                            title=f"{m_cnt:,} matched ticket(s) have differing SAR amounts at {mall}",
                            explanation=(
                                f"{m_cnt:,} identical ticket sequences exist in both {name_a} and {name_b} at {mall}, "
                                f"but their collected amounts differ (net variance {m_rev:+,.2f} SAR)."
                            ),
                            recommended_action=f"Audit tariff overrides or rounded/partial amounts for {mall}.",
                        )
                    )
                for _, dr in diff_df.head(200).iterrows():
                    ticket_reasons[str(dr["Ticket_Number"])] = {
                        "code": "WRONG_AMOUNT",
                        "detail": f"{name_a} {dr['Payment_A']:.2f} vs {name_b} {dr['Payment_B']:.2f} SAR",
                    }

    # 2. Check if extra tickets in B (or A) match raw SkiData rows with Payment <= 0 (free exits / refunds)
    if raw_skidata_df is not None and not raw_skidata_df.empty and "Serial Number" in raw_skidata_df.columns:
        raw_zero = raw_skidata_df[pd.to_numeric(raw_skidata_df["Payment"], errors="coerce").fillna(0.0) <= 0]
        if not raw_zero.empty:
            zero_serials = set(raw_zero["Serial Number"].astype(str).str.strip())
            if name_a == "SkiData":
                extra_in_b = set(dedup_b["Ticket_Number"]) - set(dedup_a["Ticket_Number"]) if not dedup_b.empty else set()
                leaked = extra_in_b & zero_serials
                if leaked:
                    zero_leak_count = len(leaked)
                    leak_df = dedup_b[dedup_b["Ticket_Number"].isin(leaked)]
                    findings.append(
                        _make_finding(
                            rule_code="ZERO_OR_NEGATIVE_PAYMENT_LEAK",
                            severity="MEDIUM",
                            scope=scope,
                            category="filter_mismatch",
                            date_label=_format_dates_label(leak_df["Date"].tolist()),
                            dates=leak_df["Date"].tolist(),
                            impact_tickets=zero_leak_count,
                            impact_revenue=float(leak_df["Payment"].sum()),
                            title=f"{zero_leak_count:,} extra {name_b} ticket(s) are 0-SAR/refund rows in raw SkiData",
                            explanation=(
                                f"{zero_leak_count:,} tickets flagged as extra in {name_b} exist in raw SkiData with "
                                f"Payment <= 0 (filtered out by Payment > 0 rule)."
                            ),
                            recommended_action="Check whether free-exit/zero-SAR or refunded tickets were imported into peer system.",
                        )
                    )
                    for tkt in leaked:
                        ticket_reasons[str(tkt)] = {
                            "code": "ZERO_PAYMENT_LEAK",
                            "detail": "Present in raw SkiData with Payment <= 0",
                        }

    # 3. Corrupted serial numbers / dropped invalid sequences
    sci_cnt = int((telemetry_a or {}).get("corrupted_sci_serial_count", 0) or 0) + int(
        (telemetry_b or {}).get("corrupted_sci_serial_count", 0) or 0
    )
    dropped_seq = int((telemetry_a or {}).get("invalid_serial_count", 0) or 0) + int(
        (telemetry_b or {}).get("dropped_invalid_sequences", 0) or 0
    )
    if sci_cnt > 0 or dropped_seq > 0:
        findings.append(
            _make_finding(
                rule_code="INVALID_OR_TRUNCATED_SERIAL",
                severity="HIGH" if (sci_cnt + dropped_seq) >= 10 else "MEDIUM",
                scope=scope,
                category="format_corruption",
                impact_tickets=sci_cnt + dropped_seq,
                title=f"Corrupted/invalid ticket serial numbers detected ({sci_cnt} E+ sci-notation, {dropped_seq} blank/False)",
                explanation=(
                    f"Detected {sci_cnt:,} scientific-notation serials (precision lost in Excel) and "
                    f"{dropped_seq:,} blank/'False'/'None' ticket sequences dropped during load."
                ),
                recommended_action="Re-export raw source with Serial Number preserved as text (never Excel general numeric format).",
            )
        )

    # 4. Unposted / unpaid Odoo invoices if present in response
    for sys_name, tel in ((name_a, telemetry_a or {}), (name_b, telemetry_b or {})):
        unposted = int(tel.get("unposted_count", 0) or 0)
        unpaid = int(tel.get("unpaid_count", 0) or 0)
        if unposted > 0 or unpaid > 0:
            findings.append(
                _make_finding(
                    rule_code="ODOO_UNPOSTED_OR_UNPAID_RISK",
                    severity="HIGH",
                    scope=scope,
                    category="erp_state",
                    impact_tickets=max(unposted, unpaid),
                    title=f"{sys_name} returned {unposted} unposted / {unpaid} unpaid invoice(s)",
                    explanation=(
                        f"{sys_name} included invoices not in posted+paid state (unposted={unposted}, unpaid={unpaid}). "
                        f"Draft or unpaid invoices cause revenue/ticket mismatches."
                    ),
                    recommended_action="Run Odoo post/payment auto-heal for affected invoice dates.",
                )
            )

    return findings, ticket_reasons, {
        "matched_amount_diff_count": matched_amount_diff_count,
        "zero_payment_leak_count": zero_leak_count,
        "corrupted_serial_count": sci_cnt + dropped_seq,
    }


def _enrich_sample_records(
    sample_records: List[Dict[str, Any]],
    ticket_reasons: Dict[str, Dict[str, str]],
) -> List[Dict[str, Any]]:
    enriched: List[Dict[str, Any]] = []
    for rec in sample_records:
        copy_rec = dict(rec)
        tkt = str(copy_rec.get("Ticket_Number", ""))
        rinfo = ticket_reasons.get(tkt)
        if rinfo:
            copy_rec["Reason_Code"] = rinfo["code"]
            copy_rec["Reason_Detail"] = rinfo["detail"]
        else:
            copy_rec.setdefault("Reason_Code", "TRUE_MISSING")
            copy_rec.setdefault("Reason_Detail", "Missing from peer dataset")
        enriched.append(copy_rec)
    return enriched


def analyze_pairwise_discrepancies(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    name_a: str,
    name_b: str,
    *,
    scope: str = "",
    start_d: Optional[date] = None,
    end_d: Optional[date] = None,
    telemetry_a: Optional[Dict[str, Any]] = None,
    telemetry_b: Optional[Dict[str, Any]] = None,
    raw_skidata_df: Optional[pd.DataFrame] = None,
    revenue_summary_df: Optional[pd.DataFrame] = None,
    mall_baseline_map: Optional[Dict[str, float]] = None,
    df_a_adjacent: Optional[pd.DataFrame] = None,
    df_b_adjacent: Optional[pd.DataFrame] = None,
    missing_in_b_sample: Optional[List[Dict[str, Any]]] = None,
    missing_in_a_sample: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Runs deterministic root-cause rules (Layers 1–4) for a single system comparison pair.
    Returns structured `diagnostics`, `mall_matrix`, and enriched ticket sample lists.
    """
    prep_a = _prep_dataset(df_a)
    prep_b = _prep_dataset(df_b)
    scope_id = scope or f"{name_a.lower()}_vs_{name_b.lower()}"
    tel_a = telemetry_a or {}
    tel_b = telemetry_b or {}

    all_dates = sorted(
        set(prep_a["Date"].tolist() if not prep_a.empty else [])
        | set(prep_b["Date"].tolist() if not prep_b.empty else [])
    )
    eff_start = start_d or (date.fromisoformat(all_dates[0]) if all_dates else date.today())
    eff_end = end_d or (date.fromisoformat(all_dates[-1]) if all_dates else eff_start)

    mall_df = _build_mall_day_matrix(prep_a, prep_b, name_a, name_b, mall_baseline_map=mall_baseline_map)
    canonical = _canonical_malls_for_pair(name_a, name_b)

    findings: List[Dict[str, Any]] = []
    findings.extend(
        _evaluate_ingestion_rules(
            name_a, name_b, scope_id, prep_a, prep_b, eff_start, eff_end, tel_a, tel_b, revenue_summary_df
        )
    )
    findings.extend(
        _evaluate_mall_rules(
            mall_df, prep_a, prep_b, name_a, name_b, scope_id, canonical, mall_baseline_map, tel_a, tel_b
        )
    )
    t_findings, t_reasons, t_counters = _evaluate_ticket_and_date_rules(
        prep_a, prep_b, name_a, name_b, scope_id, eff_start, eff_end, df_a_adjacent, df_b_adjacent
    )
    findings.extend(t_findings)
    v_findings, v_reasons, v_counters = _evaluate_value_and_format_rules(
        prep_a, prep_b, name_a, name_b, scope_id, raw_skidata_df, tel_a, tel_b
    )
    findings.extend(v_findings)

    merged_reasons = {**t_reasons, **v_reasons}

    # Compute share of variance % and rank findings deterministically
    total_gap_tkts = max(
        t_counters["true_missing_in_b_count"] + t_counters["true_missing_in_a_count"] + v_counters["matched_amount_diff_count"],
        sum(f["impact_tickets"] for f in findings),
        1,
    )
    for f in findings:
        f["share_of_variance_pct"] = min(100.0, round((f["impact_tickets"] / total_gap_tkts) * 100.0, 1))

    findings.sort(
        key=lambda f: (
            SEVERITY_ORDER.get(f["severity"], 9),
            -f["impact_tickets"],
            -f["impact_revenue"],
            f["rule_code"],
        )
    )

    headline = (
        findings[0]["title"]
        if findings
        else f"100% Parity — No root-cause anomalies detected between {name_a} and {name_b}."
    )

    # Cap mall_matrix for compact JSON payload (keep all non-MATCH rows first, then latest matched rows)
    non_match = mall_df[mall_df["Status"] != "MATCH"]
    matches = mall_df[mall_df["Status"] == "MATCH"].head(max(0, 250 - len(non_match)))
    capped_mall_df = (
        pd.concat([non_match, matches], ignore_index=True)
        .sort_values(by=["Date", "Mall_Name"], ascending=[False, True])
        .reset_index(drop=True)
    )

    return {
        "diagnostics": {
            "status": "ISSUES_FOUND" if findings else "ALL_CLEAR",
            "headline": headline,
            "findings_count": len(findings),
            "findings": findings[:25],
            "counters": {**t_counters, **v_counters},
        },
        "mall_matrix_df": mall_df,
        "mall_matrix": capped_mall_df.to_dict(orient="records"),
        "missing_in_b_sample": _enrich_sample_records(missing_in_b_sample or [], merged_reasons),
        "missing_in_a_sample": _enrich_sample_records(missing_in_a_sample or [], merged_reasons),
    }


def triangulate_three_way(
    df_skidata_paid: Optional[pd.DataFrame],
    df_odoo: Optional[pd.DataFrame],
    df_fabric_paid: Optional[pd.DataFrame],
) -> Dict[str, Any]:
    """
    Layer 5: Set triangulation across SkiData Paid (S), Odoo (O), and Fabric Paid (F)
    to prove mathematically which pipeline dropped tickets.
    """
    s_df = _prep_dataset(df_skidata_paid).drop_duplicates(subset=["Ticket_Number"], keep="last")
    o_df = _prep_dataset(df_odoo).drop_duplicates(subset=["Ticket_Number"], keep="last")
    f_df = _prep_dataset(df_fabric_paid).drop_duplicates(subset=["Ticket_Number"], keep="last")

    set_s = set(s_df["Ticket_Number"]) if not s_df.empty else set()
    set_o = set(o_df["Ticket_Number"]) if not o_df.empty else set()
    set_f = set(f_df["Ticket_Number"]) if not f_df.empty else set()

    guilty_odoo = (set_s & set_f) - set_o          # In S and F, missing ONLY in Odoo
    guilty_fabric = (set_s & set_o) - set_f        # In S and O, missing ONLY in Fabric
    guilty_skidata = (set_o & set_f) - set_s       # In O and F, missing ONLY in SkiData
    only_skidata = set_s - (set_o | set_f)
    only_odoo = set_o - (set_s | set_f)
    only_fabric = set_f - (set_s | set_o)
    all_three = set_s & set_o & set_f

    findings: List[Dict[str, Any]] = []

    def _subset_rev(df: pd.DataFrame, ids: Set[str]) -> float:
        if df.empty or not ids:
            return 0.0
        return float(df[df["Ticket_Number"].isin(ids)]["Payment"].sum())

    if guilty_odoo:
        cnt = len(guilty_odoo)
        rev = _subset_rev(s_df, guilty_odoo)
        findings.append(
            _make_finding(
                rule_code="TRI_GUILTY_ODOO_INGESTION",
                severity="CRITICAL",
                scope="three_way_triangulation",
                category="triangulation",
                impact_tickets=cnt,
                impact_revenue=rev,
                title=f"3-Way Proof: {cnt:,} ticket(s) present in SkiData & Fabric are missing ONLY in Odoo",
                explanation=(
                    f"Both source SkiData and Fabric Warehouse contain these {cnt:,} paid tickets ({rev:,.2f} SAR), "
                    f"proving the gap is strictly inside Odoo ERP ingestion / unposted-unpaid invoice state."
                ),
                recommended_action="Run SKIDATA-Odoo import/auto-heal to create, post, and mark paid these missing invoices.",
            )
        )

    if guilty_fabric:
        cnt = len(guilty_fabric)
        rev = _subset_rev(s_df, guilty_fabric)
        findings.append(
            _make_finding(
                rule_code="TRI_GUILTY_FABRIC_ETL",
                severity="CRITICAL",
                scope="three_way_triangulation",
                category="triangulation",
                impact_tickets=cnt,
                impact_revenue=rev,
                title=f"3-Way Proof: {cnt:,} ticket(s) present in SkiData & Odoo are missing ONLY in Fabric",
                explanation=(
                    f"Both SkiData and Live Odoo ERP recorded these {cnt:,} tickets ({rev:,.2f} SAR), "
                    f"proving Microsoft Fabric Skidata15 ingestion missed them."
                ),
                recommended_action="Re-run Microsoft Fabric ETL pipeline for affected dates.",
            )
        )

    if guilty_skidata:
        cnt = len(guilty_skidata)
        rev = _subset_rev(o_df, guilty_skidata)
        findings.append(
            _make_finding(
                rule_code="TRI_GUILTY_SKIDATA_EXPORT",
                severity="CRITICAL",
                scope="three_way_triangulation",
                category="triangulation",
                impact_tickets=cnt,
                impact_revenue=rev,
                title=f"3-Way Proof: {cnt:,} ticket(s) in Odoo & Fabric are missing ONLY in SkiData export",
                explanation=(
                    f"Both Odoo ERP and Fabric Warehouse have these {cnt:,} tickets ({rev:,.2f} SAR), "
                    f"proving the SharePoint SkiData Excel export was truncated or missing a mall."
                ),
                recommended_action="Re-run the SKIDATA Qlik scraper or re-upload the complete monthly export to SharePoint.",
            )
        )

    if only_skidata and not guilty_odoo and not guilty_fabric:
        cnt = len(only_skidata)
        rev = _subset_rev(s_df, only_skidata)
        findings.append(
            _make_finding(
                rule_code="TRI_ONLY_IN_SKIDATA",
                severity="HIGH",
                scope="three_way_triangulation",
                category="triangulation",
                impact_tickets=cnt,
                impact_revenue=rev,
                title=f"3-Way Proof: {cnt:,} SkiData ticket(s) have not reached either Odoo or Fabric",
                explanation=(
                    f"{cnt:,} paid tickets ({rev:,.2f} SAR) exist in SkiData only (absent from both Odoo and Fabric) "
                    f"— typical downstream sync lag for latest date(s)."
                ),
                recommended_action="Wait for downstream Odoo/Fabric scheduled jobs or trigger both pipelines.",
            )
        )

    if not any((guilty_odoo, guilty_fabric, guilty_skidata, only_skidata, only_odoo, only_fabric)):
        summary_msg = f"All 3 systems agree 100% across {len(all_three):,} unique paid ticket(s)."
    else:
        parts = []
        if guilty_odoo:
            parts.append(f"Odoo gap={len(guilty_odoo):,}")
        if guilty_fabric:
            parts.append(f"Fabric gap={len(guilty_fabric):,}")
        if guilty_skidata:
            parts.append(f"SkiData export gap={len(guilty_skidata):,}")
        if only_skidata:
            parts.append(f"SkiData-only={len(only_skidata):,}")
        summary_msg = "3-Way Attribution: " + " | ".join(parts)

    return {
        "matched_all_three_count": len(all_three),
        "guilty_odoo_count": len(guilty_odoo),
        "guilty_fabric_count": len(guilty_fabric),
        "guilty_skidata_count": len(guilty_skidata),
        "only_skidata_count": len(only_skidata),
        "only_odoo_count": len(only_odoo),
        "only_fabric_count": len(only_fabric),
        "summary": summary_msg,
        "findings": findings,
    }


def analyze_valet_gap_root_causes(
    valet_gap: Optional[Dict[str, Any]],
    valet_telemetry: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Synthesize plain-English root causes from PASS Valet gap breakdown & telemetry."""
    findings: List[Dict[str, Any]] = []
    tel = valet_telemetry or {}
    if tel.get("query_error"):
        findings.append(
            _make_finding(
                rule_code="INGEST_API_FETCH_FAILED",
                severity="CRITICAL",
                scope="valet_gap",
                category="ingestion_outage",
                title="PASS Valet API fetch failed",
                explanation=f"Valet API error: {tel['query_error']}",
                recommended_action="Check VALET_USERNAME / VALET_PASSWORD secrets and api/valet endpoint.",
            )
        )
        return findings

    if not valet_gap:
        return findings

    by_prop = [r for r in (valet_gap.get("by_property") or []) if not r.get("is_total")]
    tickets = valet_gap.get("gap_tickets_sample") or []

    for r in by_prop:
        pname = str(r.get("property_name", "Unknown Property"))
        if int(r.get("pass_tickets", 0) or 0) >= 5 and int(r.get("odoo_invoices", 0) or 0) == 0:
            findings.append(
                _make_finding(
                    rule_code="MALL_DATA_NOT_RECEIVED",
                    severity="CRITICAL",
                    scope="valet_gap",
                    category="missing_mall",
                    mall_name=pname,
                    impact_tickets=int(r["pass_tickets"]),
                    impact_revenue=float(r.get("pass_revenue", 0.0)),
                    title=f"No Odoo Valet invoices received for {pname}",
                    explanation=(
                        f"PASS Valet has {r['pass_tickets']} paid tickets ({float(r.get('pass_revenue', 0.0)):,.2f} SAR) "
                        f"at {pname}, while Odoo Valet returned 0 invoices."
                    ),
                    recommended_action=f"Check PASS-to-Odoo Valet sync/mapping for '{pname}'.",
                )
            )
        elif int(r.get("missing", 0) or 0) > 0:
            findings.append(
                _make_finding(
                    rule_code="VALET_MISSING_IN_ODOO",
                    severity="HIGH" if int(r["missing"]) >= 5 else "MEDIUM",
                    scope="valet_gap",
                    category="valet_gap",
                    mall_name=pname,
                    impact_tickets=int(r["missing"]),
                    impact_revenue=float(r.get("missing_amount", 0.0)),
                    title=f"{r['missing']} PASS Valet ticket(s) missing in Odoo at {pname}",
                    explanation=(
                        f"{pname} has {r['missing']} paid Valet tickets ({float(r.get('missing_amount', 0.0)):,.2f} SAR) "
                        f"absent from Odoo Valet."
                    ),
                    recommended_action=f"Check Valet gap drilldown for {pname} and re-sync missing PVTP tickets.",
                )
            )

        if int(r.get("duplicate", 0) or 0) > 0:
            findings.append(
                _make_finding(
                    rule_code="DUPLICATE_TICKETS_IN_SOURCE",
                    severity="HIGH",
                    scope="valet_gap",
                    category="duplicates",
                    mall_name=pname,
                    impact_tickets=int(r["duplicate"]),
                    impact_revenue=float(r.get("duplicate_amount", 0.0)),
                    title=f"{r['duplicate']} duplicate Valet invoice(s) in Odoo at {pname}",
                    explanation=f"Odoo created multiple invoices for the same Valet ticket ID at {pname}.",
                    recommended_action="Cancel duplicate Odoo Valet draft/posted invoices.",
                )
            )

        if int(r.get("wrong_amount", 0) or 0) > 0:
            prop_wamt = [t for t in tickets if t.get("property_name") == pname and t.get("gap_type") == "wrong_amount"]
            vat_hits = sum(
                1
                for t in prop_wamt
                if float(t.get("pass_amount") or 0) > 0
                and float(t.get("odoo_amount") or 0) > 0
                and (
                    abs((float(t["pass_amount"]) / float(t["odoo_amount"])) - 1.15) <= 0.02
                    or abs((float(t["odoo_amount"]) / float(t["pass_amount"])) - 1.15) <= 0.02
                )
            )
            is_vat = bool(prop_wamt and vat_hits / len(prop_wamt) >= 0.70)
            findings.append(
                _make_finding(
                    rule_code="AMOUNT_VAT_15_NET_VS_GROSS" if is_vat else "AMOUNT_PER_TICKET_VARIANCE",
                    severity="HIGH" if is_vat else "MEDIUM",
                    scope="valet_gap",
                    category="value_mismatch",
                    mall_name=pname,
                    impact_tickets=int(r["wrong_amount"]),
                    impact_revenue=abs(float(r.get("wrong_amount_diff", 0.0))),
                    title=(
                        f"Valet 15% VAT mismatch at {pname} ({r['wrong_amount']} ticket(s))"
                        if is_vat
                        else f"Valet amount mismatch on {r['wrong_amount']} ticket(s) at {pname}"
                    ),
                    explanation=f"Net amount difference at {pname}: {float(r.get('wrong_amount_diff', 0.0)):+,.2f} SAR.",
                    recommended_action="Verify PASS Valet tax/tariff settings vs Odoo Valet invoice lines.",
                )
            )

        if int(r.get("wrong_day", 0) or 0) > 0:
            findings.append(
                _make_finding(
                    rule_code="DATE_BOUNDARY_SHIFT_UTC_AST",
                    severity="MEDIUM",
                    scope="valet_gap",
                    category="date_shift",
                    mall_name=pname,
                    impact_tickets=int(r["wrong_day"]),
                    title=f"{r['wrong_day']} Valet ticket(s) shifted >1 day at {pname}",
                    explanation=f"Valet delivery timestamp and Odoo invoice date differ by > 1 day at {pname}.",
                    recommended_action="Verify delivered_at_time vs invoice_date mapping for delayed exits.",
                )
            )

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), -f["impact_tickets"], -f["impact_revenue"]))
    return findings


def build_portfolio_diagnostics(
    comparisons_payloads: Dict[str, Dict[str, Any]],
    triangulation: Optional[Dict[str, Any]] = None,
    valet_findings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Consolidate per-comparison, 3-way triangulation, and valet findings into top-level portfolio diagnostics."""
    all_findings: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str, str, str]] = set()

    if triangulation:
        for tf in triangulation.get("findings", []):
            key = (tf["scope"], tf["rule_code"], tf["mall_name"], tf["date"])
            if key not in seen_keys:
                seen_keys.add(key)
                all_findings.append(tf)

    for comp_key, comp_data in comparisons_payloads.items():
        diag = comp_data.get("diagnostics") or {}
        for f in diag.get("findings", []):
            key = (f.get("scope", comp_key), f["rule_code"], f["mall_name"], f["date"])
            if key not in seen_keys:
                seen_keys.add(key)
                all_findings.append(f)

    for vf in valet_findings or []:
        key = (vf["scope"], vf["rule_code"], vf["mall_name"], vf["date"])
        if key not in seen_keys:
            seen_keys.add(key)
            all_findings.append(vf)

    all_findings.sort(
        key=lambda f: (
            SEVERITY_ORDER.get(f["severity"], 9),
            -f["impact_tickets"],
            -f["impact_revenue"],
            f["rule_code"],
        )
    )

    crit_cnt = sum(1 for f in all_findings if f["severity"] == "CRITICAL")
    high_cnt = sum(1 for f in all_findings if f["severity"] == "HIGH")

    if not all_findings:
        overall = "ALL_CLEAR"
        headline = "All systems verified — 0 root-cause anomalies detected across SkiData, Odoo, Fabric, PaidPass & Valet."
    else:
        overall = "CRITICAL_ISSUES" if crit_cnt > 0 else "ISSUES_FOUND"
        top_titles = "; ".join(f["title"] for f in all_findings[:2])
        headline = f"{len(all_findings)} root-cause finding(s) ({crit_cnt} critical, {high_cnt} high): {top_titles}"

    out: Dict[str, Any] = {
        "overall_health": overall,
        "headline": headline,
        "findings_count": len(all_findings),
        "critical_count": crit_cnt,
        "high_count": high_cnt,
        "findings": all_findings[:30],
    }
    if triangulation is not None:
        out["triangulation"] = {
            k: v for k, v in triangulation.items() if k != "findings"
        }
    return out
