/**
 * Makan Parking - 3-Way Reconciliation Hub (Frontend Controller)
 * Connects with FastAPI (Local) OR Vercel Serverless (GitHub Actions Dispatch / Polling):
 *   - GET  /api/daily-recon / /api/status
 *   - POST /api/monthly-recon / /api/execute
 */

// State
let dailyData = null;
let pollInterval = null;

// Initialize on DOM load
document.addEventListener("DOMContentLoaded", () => {
  loadDailyRecon();

  const refreshBtn = document.getElementById("refreshDailyBtn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      loadDailyRecon(true);
    });
  }
});

/**
 * Toggle accordion collapse/expand
 */
function toggleAccordion(id) {
  const elId = id.startsWith("accordion")
    ? id
    : "accordion" + id.charAt(0).toUpperCase() + id.slice(1);
  const item = document.getElementById(elId);
  if (item) {
    item.classList.toggle("open");
  }
}

/**
 * Fetch and render daily 15-day rolling reconciliation
 */
async function loadDailyRecon(forceRefresh = false) {
  const syncTimeEl = document.getElementById("dailySyncTime");
  if (syncTimeEl) {
    syncTimeEl.textContent = forceRefresh ? "Refreshing live data..." : "Loading latest sync...";
  }

  // Set loading status in badges
  ["skidataOdoo", "skidataFabric", "fabricOdoo"].forEach((key) => {
    const metricsEl = document.getElementById(
      "metrics" + key.charAt(0).toUpperCase() + key.slice(1)
    );
    if (metricsEl) {
      metricsEl.innerHTML = `<span class="badge badge-loading">Fetching...</span>`;
    }
  });

  try {
    const url = forceRefresh ? "/api/daily-recon?refresh=true" : "/api/daily-recon";
    const response = await fetch(url);
    if (!response.ok) {
      throw new Error(`Server returned HTTP ${response.status}`);
    }

    const data = await response.json();
    dailyData = data;

    // If workflow is currently running in GitHub Actions
    if (data.status === "running") {
      if (syncTimeEl) {
        syncTimeEl.textContent = "⏳ GitHub Actions workflow is executing live reconciliation...";
      }
      return;
    }

    // Update execution timestamp
    if (syncTimeEl && data.execution_time) {
      const dt = new Date(data.execution_time);
      syncTimeEl.textContent = `Last sync: ${dt.toLocaleDateString()} ${dt.toLocaleTimeString()} (${data.start_date || ""} to ${data.end_date || ""})`;
    } else if (syncTimeEl && data.message) {
      syncTimeEl.textContent = data.message;
    }

    // Render each comparison
    if (data.comparisons && Object.keys(data.comparisons).length > 0) {
      if (data.comparisons.skidata_vs_odoo) {
        renderComparisonSection("skidataOdoo", data.comparisons.skidata_vs_odoo, "SkiData", "Odoo");
      }
      if (data.comparisons.skidata_vs_fabric) {
        renderComparisonSection("skidataFabric", data.comparisons.skidata_vs_fabric, "SkiData", "Fabric");
      }
      if (data.comparisons.fabric_vs_odoo) {
        renderComparisonSection("fabricOdoo", data.comparisons.fabric_vs_odoo, "Fabric", "Odoo");
      }
    } else {
      // No report artifact yet from a 3-way recon run
      ["skidataOdoo", "skidataFabric", "fabricOdoo"].forEach((key) => {
        const metricsEl = document.getElementById(
          "metrics" + key.charAt(0).toUpperCase() + key.slice(1)
        );
        if (metricsEl) {
          metricsEl.innerHTML = `<span class="badge badge-warning">Awaiting Recon Run</span>`;
        }
        const bodyEl = document.getElementById("matrix" + key.charAt(0).toUpperCase() + key.slice(1) + "Body");
        if (bodyEl) {
          bodyEl.innerHTML = `<tr><td colspan="8" style="text-align:center; padding: 24px; color: var(--text-muted);">
            No reconciliation data yet. Select a month below and click <strong>'Start Monthly Reconciliation'</strong> to trigger the engine.
          </td></tr>`;
        }
      });
    }

    // Auto-open first accordion by default
    const firstAcc = document.getElementById("accordionSkidataOdoo");
    if (firstAcc && !firstAcc.classList.contains("open")) {
      firstAcc.classList.add("open");
    }

  } catch (err) {
    console.error("Failed to load daily reconciliation:", err);
    if (syncTimeEl) {
      syncTimeEl.textContent = `Sync status: Ready (Awaiting GitHub Actions trigger).`;
    }
    ["skidataOdoo", "skidataFabric", "fabricOdoo"].forEach((key) => {
      const metricsEl = document.getElementById(
        "metrics" + key.charAt(0).toUpperCase() + key.slice(1)
      );
      if (metricsEl) {
        metricsEl.innerHTML = `<span class="badge badge-warning">Awaiting Sync</span>`;
      }
    });
  }
}

/**
 * Render KPI chips, metrics badge, matrix table, and ticket tags for a section
 */
function renderComparisonSection(key, compData, nameA, nameB) {
  const capKey = key.charAt(0).toUpperCase() + key.slice(1);
  const metricsEl = document.getElementById("metrics" + capKey);
  const kpiEl = document.getElementById("kpi" + capKey);
  const tableEl = document.getElementById("table" + capKey);
  const drilldownEl = document.getElementById("drilldown" + capKey);
  const tagsEl = document.getElementById("tags" + capKey);

  const summary = compData.summary || {};
  const isParity = summary.parity_percentage >= 99.0 && summary.total_ticket_variance === 0;

  // 1. Header Badge
  if (metricsEl) {
    const badgeClass = isParity ? "badge-match" : (summary.total_ticket_variance > 50 ? "badge-mismatch" : "badge-warning");
    const badgeText = isParity
      ? `✅ 100% Parity (${summary.matched_days}/${summary.total_days} Days)`
      : `⚠️ ${summary.parity_percentage}% Parity (${summary.total_ticket_variance} Ticket Variance)`;
    metricsEl.innerHTML = `<span class="badge ${badgeClass}">${badgeText}</span>`;
  }

  // 2. KPI Grid
  if (kpiEl) {
    kpiEl.innerHTML = `
      <div class="kpi-chip">
        <div class="kpi-chip-title">Total Monitored Days</div>
        <div class="kpi-chip-value">${summary.total_days || 0}</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Parity Rate</div>
        <div class="kpi-chip-value" style="color: ${isParity ? '#059669' : '#dc2626'};">${summary.parity_percentage || 0}%</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Net Ticket Variance</div>
        <div class="kpi-chip-value" style="color: ${summary.total_ticket_variance === 0 ? '#059669' : '#dc2626'};">${summary.total_ticket_variance || 0}</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Revenue Variance (SAR)</div>
        <div class="kpi-chip-value">${Number(summary.total_revenue_variance || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</div>
      </div>
    `;
  }

  // 3. Daily Matrix Table
  if (tableEl && compData.daily_matrix) {
    const tbody = tableEl.querySelector("tbody");
    if (tbody) {
      if (compData.daily_matrix.length === 0) {
        tbody.innerHTML = `<tr><td colspan="8" class="text-center">No transactions recorded for this window.</td></tr>`;
      } else {
        tbody.innerHTML = compData.daily_matrix
          .map((row) => {
            const statusClass =
              row.Status === "MATCH"
                ? "badge-match"
                : row.Status && row.Status.startsWith("MISSING")
                ? "badge-mismatch"
                : "badge-warning";
            const diffClass = row.Diff_Tickets === 0 ? "" : "font-weight: 700; color: #dc2626;";
            return `
              <tr>
                <td><strong>${row.Date}</strong></td>
                <td>${Number(row.Tickets_A || 0).toLocaleString()}</td>
                <td>${Number(row.Tickets_B || 0).toLocaleString()}</td>
                <td style="${diffClass}">${row.Diff_Tickets > 0 ? "+" : ""}${row.Diff_Tickets}</td>
                <td>${Number(row.Revenue_A || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                <td>${Number(row.Revenue_B || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                <td>${Number(row.Diff_Revenue || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                <td><span class="badge ${statusClass}">${row.Status}</span></td>
              </tr>
            `;
          })
          .join("");
      }
    }
  }

  // 4. Missing Tickets Drilldown
  const missingB = compData.missing_in_b_sample || [];
  const missingA = compData.missing_in_a_sample || [];
  const totalMissing = (compData.missing_in_b_count || 0) + (compData.missing_in_a_count || 0);

  if (drilldownEl && tagsEl) {
    if (totalMissing > 0) {
      drilldownEl.style.display = "block";
      const tagsHtml = [];

      if (compData.missing_in_b_count > 0) {
        tagsHtml.push(`<div style="width: 100%; margin-bottom: 6px; font-weight: 600; font-size: 12px; color: #b91c1c;">Missing in ${nameB} (${compData.missing_in_b_count} total):</div>`);
        missingB.forEach((t) => {
          tagsHtml.push(`<span class="ticket-tag" title="Date: ${t.Date} | Amount: ${t.Payment || 0} SAR">${t.Ticket_Number}</span>`);
        });
      }

      if (compData.missing_in_a_count > 0) {
        tagsHtml.push(`<div style="width: 100%; margin-top: 10px; margin-bottom: 6px; font-weight: 600; font-size: 12px; color: #b45309;">Missing in ${nameA} (${compData.missing_in_a_count} total):</div>`);
        missingA.forEach((t) => {
          tagsHtml.push(`<span class="ticket-tag" title="Date: ${t.Date} | Amount: ${t.Payment || 0} SAR">${t.Ticket_Number}</span>`);
        });
      }

      tagsEl.innerHTML = tagsHtml.join("");
    } else {
      drilldownEl.style.display = "none";
    }
  }
}

/**
 * Run on-demand monthly reconciliation
 */
async function runMonthlyRecon() {
  const monthSelect = document.getElementById("monthSelect");
  const reconTypeSelect = document.getElementById("reconTypeSelect");
  const runBtn = document.getElementById("runMonthlyBtn");
  const resultsContainer = document.getElementById("monthlyResultsContainer");
  const bannerTitle = document.getElementById("bannerTitle");
  const bannerSub = document.getElementById("bannerSub");
  const sharepointBadge = document.getElementById("sharepointUploadBadge");
  const comparisonsWrapper = document.getElementById("monthlyComparisonsWrapper");

  const month = monthSelect ? monthSelect.value : "2026-10";
  const reconMode = reconTypeSelect ? reconTypeSelect.value : "all";

  // UI Loading State
  if (runBtn) {
    runBtn.disabled = true;
    const btnText = runBtn.querySelector(".btn-text");
    const btnSpinner = runBtn.querySelector(".btn-spinner");
    if (btnText) btnText.textContent = "⏳ Triggering Workflow...";
    if (btnSpinner) btnSpinner.style.display = "inline-block";
  }

  try {
    const response = await fetch("/api/monthly-recon", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        month: month,
        recon_mode: reconMode,
        mode: "three-way-recon",
      }),
    });

    if (!response.ok) {
      throw new Error(`Server returned HTTP ${response.status}`);
    }

    const result = await response.json();

    // Mode A: Direct Execution (FastAPI local server)
    if (result.comparisons) {
      renderMonthlyResults(result, resultsContainer, bannerTitle, bannerSub, sharepointBadge, comparisonsWrapper, month, reconMode);
      resetRunButton();
      return;
    }

    // Mode B: Dispatched to GitHub Actions (Vercel Serverless)
    if (result.ok) {
      const btnText = runBtn ? runBtn.querySelector(".btn-text") : null;
      if (btnText) btnText.textContent = "⚡ Dispatched to GitHub Actions! Polling status...";

      if (resultsContainer) resultsContainer.style.display = "block";
      if (bannerTitle) bannerTitle.textContent = `Reconciliation In Progress (${month})`;
      if (bannerSub) bannerSub.textContent = `GitHub Actions workflow is running in MAKAN-Comapny organization. Checking status...`;

      pollWorkflowForResults(resultsContainer, bannerTitle, bannerSub, sharepointBadge, comparisonsWrapper, month, reconMode);
    } else {
      throw new Error(result.detail || result.error || "Unknown dispatch response");
    }

  } catch (err) {
    console.error("Monthly reconciliation run failed:", err);
    alert(`Monthly reconciliation trigger failed: ${err.message}`);
    resetRunButton();
  }
}

/**
 * Polls GitHub Actions workflow via /api/status until artifact is ready
 */
function pollWorkflowForResults(resultsContainer, bannerTitle, bannerSub, sharepointBadge, comparisonsWrapper, month, reconMode) {
  if (pollInterval) clearInterval(pollInterval);
  let seconds = 0;

  pollInterval = setInterval(async () => {
    seconds += 3;
    const btnText = document.querySelector("#runMonthlyBtn .btn-text");
    if (btnText) btnText.textContent = `⏳ Running in GitHub Actions (${seconds}s)...`;

    try {
      const sRes = await fetch("/api/status");
      if (sRes.ok) {
        const data = await sRes.json();

        if (data.comparisons && Object.keys(data.comparisons).length > 0) {
          clearInterval(pollInterval);
          renderMonthlyResults(data, resultsContainer, bannerTitle, bannerSub, sharepointBadge, comparisonsWrapper, month, reconMode);
          resetRunButton();
        } else if (data.status === "completed" && !data.comparisons) {
          clearInterval(pollInterval);
          if (bannerTitle) bannerTitle.textContent = `Workflow Completed: ${month}`;
          if (bannerSub) bannerSub.textContent = data.message || "Excel report uploaded to SharePoint.";
          resetRunButton();
        }
      }
    } catch (e) {
      console.warn("Polling error:", e);
    }

    if (seconds >= 300) { // 5 minutes timeout
      clearInterval(pollInterval);
      resetRunButton();
      alert("Workflow execution is taking longer than expected. Please check GitHub Actions in your organization.");
    }
  }, 3000);
}

function renderMonthlyResults(result, resultsContainer, bannerTitle, bannerSub, sharepointBadge, comparisonsWrapper, month, reconMode) {
  if (resultsContainer) {
    resultsContainer.style.display = "block";
  }

  if (bannerTitle) {
    bannerTitle.textContent = `Monthly Audit Complete: ${month}`;
  }

  if (bannerSub) {
    bannerSub.textContent = `Reconciliation executed for ${result.start_date || month} to ${result.end_date || ""} (Mode: ${reconMode.toUpperCase()})`;
  }

  if (sharepointBadge) {
    const filename = result.report_file || `Monthly_Reconciliation_${month}.xlsx`;
    sharepointBadge.innerHTML = `📁 Audit Excel uploaded to SharePoint: <strong>Recon_Output(Daily + Monthly)/${filename}</strong>`;
  }

  if (comparisonsWrapper && result.comparisons) {
    comparisonsWrapper.innerHTML = "";

    Object.entries(result.comparisons).forEach(([compKey, compData]) => {
      const titleMap = {
        skidata_vs_odoo: "SkiData vs. Live Odoo ERP",
        skidata_vs_fabric: "SkiData vs. Microsoft Fabric",
        fabric_vs_odoo: "Microsoft Fabric vs. Live Odoo ERP",
      };
      const title = titleMap[compKey] || compData.name;
      const summary = compData.summary || {};
      const isParity = summary.parity_percentage >= 99.0 && summary.total_ticket_variance === 0;

      const card = document.createElement("div");
      card.className = "accordion-item open";
      card.style.marginTop = "20px";

      card.innerHTML = `
        <div class="accordion-header" style="cursor: default;">
          <div class="acc-title-group">
            <span class="acc-icon">📑</span>
            <div>
              <h3>${title}</h3>
              <span class="acc-desc">Monthly transaction parity breakdown</span>
            </div>
          </div>
          <div class="acc-metrics">
            <span class="badge ${isParity ? 'badge-match' : 'badge-warning'}">
              ${isParity ? '✅ 100% Parity' : `⚠️ ${summary.parity_percentage}% Parity`}
            </span>
          </div>
        </div>
        <div class="accordion-body" style="display: block;">
          <div class="kpi-grid">
            <div class="kpi-chip">
              <div class="kpi-chip-title">Audited Days</div>
              <div class="kpi-chip-value">${summary.total_days || 0}</div>
            </div>
            <div class="kpi-chip">
              <div class="kpi-chip-title">Parity Rate</div>
              <div class="kpi-chip-value" style="color: ${isParity ? '#059669' : '#dc2626'};">${summary.parity_percentage || 0}%</div>
            </div>
            <div class="kpi-chip">
              <div class="kpi-chip-title">Total Ticket Variance</div>
              <div class="kpi-chip-value" style="color: ${summary.total_ticket_variance === 0 ? '#059669' : '#dc2626'};">${summary.total_ticket_variance || 0}</div>
            </div>
            <div class="kpi-chip">
              <div class="kpi-chip-title">Revenue Variance (SAR)</div>
              <div class="kpi-chip-value">${Number(summary.total_revenue_variance || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</div>
            </div>
          </div>

          <div class="table-wrapper">
            <table class="recon-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>System A Tickets</th>
                  <th>System B Tickets</th>
                  <th>Diff (Tickets)</th>
                  <th>System A SAR</th>
                  <th>System B SAR</th>
                  <th>Diff (SAR)</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                ${(compData.daily_matrix || [])
                  .map((row) => `
                    <tr>
                      <td><strong>${row.Date}</strong></td>
                      <td>${Number(row.Tickets_A || 0).toLocaleString()}</td>
                      <td>${Number(row.Tickets_B || 0).toLocaleString()}</td>
                      <td style="${row.Diff_Tickets !== 0 ? 'font-weight:700; color:#dc2626;' : ''}">
                        ${row.Diff_Tickets > 0 ? '+' : ''}${row.Diff_Tickets}
                      </td>
                      <td>${Number(row.Revenue_A || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                      <td>${Number(row.Revenue_B || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                      <td>${Number(row.Diff_Revenue || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
                      <td><span class="badge ${row.Status === 'MATCH' ? 'badge-match' : 'badge-warning'}">${row.Status}</span></td>
                    </tr>
                  `)
                  .join("")}
              </tbody>
            </table>
          </div>

          ${(compData.missing_in_b_count > 0 || compData.missing_in_a_count > 0) ? `
            <div class="drilldown-box">
              <h4>⚠️ Discrepancy Ticket Drill-Down (${(compData.missing_in_b_count || 0) + (compData.missing_in_a_count || 0)} Total)</h4>
              <div class="tickets-tag-cloud">
                ${(compData.missing_in_b_sample || []).map(t => `<span class="ticket-tag" title="${t.Date}">${t.Ticket_Number}</span>`).join("")}
                ${(compData.missing_in_a_sample || []).map(t => `<span class="ticket-tag" style="border-color:#f59e0b;" title="${t.Date}">${t.Ticket_Number}</span>`).join("")}
              </div>
            </div>
          ` : ''}
        </div>
      `;

      comparisonsWrapper.appendChild(card);
    });
  }
}

/**
 * Triggers on-demand 15-day rolling daily reconciliation
 */
async function triggerDailyRecon() {
  const btn = document.getElementById("runDailyBtn");
  const btnText = btn ? btn.querySelector(".btn-text") : null;
  const syncTimeEl = document.getElementById("dailySyncTime");

  if (btn) btn.disabled = true;
  if (btnText) btnText.textContent = "⏳ Triggering Daily Recon...";

  try {
    const res = await fetch("/api/execute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mode: "three-way-recon",
        recon_type: "daily",
        days_count: 15,
        recon_mode: "all",
      }),
    });

    if (!res.ok) {
      throw new Error(`Server returned HTTP ${res.status}`);
    }

    const data = await res.json();
    if (data.ok) {
      if (syncTimeEl) {
        syncTimeEl.textContent = "⏳ 15-day rolling recon running in GitHub Actions...";
      }
      let seconds = 0;
      const poll = setInterval(async () => {
        seconds += 3;
        if (btnText) btnText.textContent = `⏳ Running (${seconds}s)...`;
        const sRes = await fetch("/api/status");
        if (sRes.ok) {
          const sData = await sRes.json();
          if (sData.comparisons && Object.keys(sData.comparisons).length > 0) {
            clearInterval(poll);
            if (btn) btn.disabled = false;
            if (btnText) btnText.textContent = "↻ Run Daily Recon";
            loadDailyReconciliation(true);
          }
        }
        if (seconds >= 300) {
          clearInterval(poll);
          if (btn) btn.disabled = false;
          if (btnText) btnText.textContent = "↻ Run Daily Recon";
        }
      }, 3000);
    } else {
      throw new Error(data.detail || data.error || "Unknown dispatch response");
    }
  } catch (err) {
    alert(`Could not trigger daily recon: ${err.message}`);
    if (btn) btn.disabled = false;
    if (btnText) btnText.textContent = "↻ Run Daily Recon";
  }
}

  if (resultsContainer) {
    resultsContainer.scrollIntoView({ behavior: "smooth" });
  }
}

function resetRunButton() {
  const runBtn = document.getElementById("runMonthlyBtn");
  if (runBtn) {
    runBtn.disabled = false;
    const btnText = runBtn.querySelector(".btn-text");
    const btnSpinner = runBtn.querySelector(".btn-spinner");
    if (btnText) btnText.textContent = "▶ Run Monthly Reconciliation";
    if (btnSpinner) btnSpinner.style.display = "none";
  }
}
