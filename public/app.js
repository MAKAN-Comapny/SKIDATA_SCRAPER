/**
 * Makan Parking - 3-Way Reconciliation Hub (Frontend Controller)
 * Connects with FastAPI (Local) OR Vercel Serverless (GitHub Actions Dispatch / Polling):
 *   - GET  /api/daily-recon / /api/status
 *   - POST /api/monthly-recon / /api/execute
 */

// State
let dailyData = null;
let pollInterval = null;
let locCompMode = "3w";
let locCompCache = {};

// Initialize on DOM load
document.addEventListener("DOMContentLoaded", () => {
  initAuthAndDashboard();

  const refreshBtn = document.getElementById("refreshDailyBtn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      loadDailyRecon(true);
    });
  }
});

function showLoginScreen(errorMsg = "") {
  const overlay = document.getElementById("loginOverlay");
  const dashboard = document.getElementById("dashboardContent");
  const errEl = document.getElementById("loginError");
  const userInput = document.getElementById("loginUsername");

  if (dashboard) dashboard.style.display = "none";
  if (overlay) overlay.style.display = "flex";
  if (errEl) {
    if (errorMsg) {
      errEl.textContent = errorMsg;
      errEl.style.display = "block";
    } else {
      errEl.style.display = "none";
    }
  }
  if (userInput) userInput.focus();
}

function showDashboardScreen() {
  const overlay = document.getElementById("loginOverlay");
  const dashboard = document.getElementById("dashboardContent");
  if (overlay) overlay.style.display = "none";
  if (dashboard) dashboard.style.display = "block";
}

async function initAuthAndDashboard() {
  try {
    const res = await fetch(`/api/login?_t=${Date.now()}`, { credentials: "same-origin" });
    if (res.ok) {
      const data = await res.json();
      if (data.authenticated) {
        showDashboardScreen();
        loadDailyRecon();
        return;
      }
      if (data.configured === false) {
        showLoginScreen("Portal credentials are not configured yet (set PORTAL_USERNAME and PORTAL_PASSWORD).");
        return;
      }
    }
  } catch (err) {
    console.warn("Auth status check error:", err);
  }
  showLoginScreen();
}

async function handleLoginSubmit(event) {
  event.preventDefault();
  const userInput = document.getElementById("loginUsername");
  const passInput = document.getElementById("loginPassword");
  const submitBtn = document.getElementById("loginSubmitBtn");
  const errEl = document.getElementById("loginError");

  const username = userInput ? userInput.value.trim() : "";
  const password = passInput ? passInput.value : "";

  if (errEl) errEl.style.display = "none";
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "Verifying...";
  }

  try {
    const res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ username, password }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.authenticated) {
      showLoginScreen(data.detail || "Invalid username or password");
      return;
    }
    if (passInput) passInput.value = "";
    showDashboardScreen();
    loadDailyRecon();
  } catch (err) {
    showLoginScreen("Unable to reach authentication server.");
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = "Log In";
    }
  }
}

async function logoutPortal() {
  try {
    await fetch("/api/logout", { method: "POST", credentials: "same-origin" });
  } catch (err) {
    console.warn("Logout warning:", err);
  }
  dailyData = null;
  if (pollInterval) {
    clearInterval(pollInterval);
    pollInterval = null;
  }
  showLoginScreen();
}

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
  ["skidataOdoo", "skidataFabric", "fabricOdoo", "paidpassOdoo"].forEach((key) => {
    const metricsEl = document.getElementById(
      "metrics" + key.charAt(0).toUpperCase() + key.slice(1)
    );
    if (metricsEl) {
      metricsEl.innerHTML = `<span class="badge badge-loading">Fetching...</span>`;
    }
  });

  try {
    const url = forceRefresh ? "/api/daily-recon?refresh=true" : "/api/daily-recon";
    const response = await fetch(url, { credentials: "same-origin" });
    if (response.status === 401 || response.status === 503) {
      showLoginScreen();
      return;
    }
    if (!response.ok) {
      throw new Error(`Server returned HTTP ${response.status}`);
    }

    const data = await response.json();
    dailyData = data;

    // If workflow is currently running in GitHub Actions
    if (data.status === "running") {
      if (syncTimeEl) {
        syncTimeEl.textContent = "⏳ GitHub Actions workflow is executing live reconciliation... Auto-refreshing...";
      }
      setTimeout(() => loadDailyRecon(false), 5000);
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
      if (data.comparisons.paidpass_vs_odoo) {
        renderComparisonSection("paidpassOdoo", data.comparisons.paidpass_vs_odoo, "PaidPass", "Odoo");
      } else {
        const metricsEl = document.getElementById("metricsPaidpassOdoo");
        if (metricsEl) {
          metricsEl.innerHTML = `<span class="badge badge-warning">Awaiting PaidPass Sync</span>`;
        }
        const tbody = document.querySelector("#tablePaidpassOdoo tbody");
        if (tbody) {
          tbody.innerHTML = `<tr><td colspan="8" class="text-center" style="color: var(--text-muted);">PaidPass comparison not included in this synced run yet. Trigger Daily Recon with PaidPass credentials configured.</td></tr>`;
        }
      }
    } else {
      // No report artifact yet from a 3-way recon run
      ["skidataOdoo", "skidataFabric", "fabricOdoo", "paidpassOdoo"].forEach((key) => {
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

    // Render PASS Valet Gap Recon + "Compare Current vs Past Tickets by Location"
    renderValetGapSection(data.valet_gap);
    locCompCache = {};
    if (data.location_comparison) {
      if (data.location_comparison.modes) {
        Object.assign(locCompCache, data.location_comparison.modes);
      }
      if (!locCompCache["3w"]) {
        locCompCache["3w"] = data.location_comparison;
      }
    }
    renderLocationComparison(locCompCache[locCompMode] || data.location_comparison);

  } catch (err) {
    console.error("Failed to load daily reconciliation:", err);
    if (syncTimeEl) {
      syncTimeEl.textContent = `Sync status: Ready (Awaiting GitHub Actions trigger).`;
    }
    ["skidataOdoo", "skidataFabric", "fabricOdoo", "paidpassOdoo"].forEach((key) => {
      const metricsEl = document.getElementById(
        "metrics" + key.charAt(0).toUpperCase() + key.slice(1)
      );
      if (metricsEl) {
        metricsEl.innerHTML = `<span class="badge badge-warning">Awaiting Sync</span>`;
      }
    });
    renderValetGapSection(null);
    renderLocationComparison(null);
  }
}

let cachedValetGapTickets = [];

function renderValetGapSection(valetGap) {
  const metricsEl = document.getElementById("metricsValetGap");
  const kpiEl = document.getElementById("kpiValetGap");
  const tableEl = document.getElementById("tableValetGap");
  const drilldownEl = document.getElementById("drilldownValetGap");
  const propFilter = document.getElementById("valetPropFilter");

  if (!tableEl) return;
  const tbody = tableEl.querySelector("tbody");

  if (!valetGap || !Array.isArray(valetGap.by_property) || valetGap.by_property.length === 0) {
    if (metricsEl) {
      metricsEl.innerHTML = `<span class="badge badge-warning">Awaiting Valet Sync</span>`;
    }
    if (kpiEl) kpiEl.innerHTML = "";
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="10" class="text-center" style="color: var(--text-muted);">Valet gap data not included in this synced run yet. Trigger Daily Recon with Valet/PaidPass credentials configured.</td></tr>`;
    }
    if (drilldownEl) drilldownEl.style.display = "none";
    return;
  }

  const s = valetGap.summary || {};
  const isParity = (s.total_gap_tickets || 0) === 0;
  if (metricsEl) {
    const badgeClass = isParity ? "badge-match" : ((s.total_gap_tickets || 0) > 25 ? "badge-mismatch" : "badge-warning");
    const badgeText = isParity
      ? `✅ 100% Parity (${s.matched_count || 0} Matched)`
      : `⚠️ ${s.parity_percentage || 0}% Parity (${s.total_gap_tickets || 0} Gap Tickets)`;
    metricsEl.innerHTML = `<span class="badge ${badgeClass}">${badgeText}</span>`;
  }

  if (kpiEl) {
    kpiEl.innerHTML = `
      <div class="kpi-chip">
        <div class="kpi-chip-title">PASS Valet Tickets</div>
        <div class="kpi-chip-value">${Number(s.pass_tickets || 0).toLocaleString()}</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Odoo Valet Invoices</div>
        <div class="kpi-chip-value">${Number(s.odoo_invoices || 0).toLocaleString()}</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Missing in Odoo</div>
        <div class="kpi-chip-value" style="color:${(s.missing_count || 0) > 0 ? '#dc2626' : '#059669'};">${s.missing_count || 0}</div>
      </div>
      <div class="kpi-chip">
        <div class="kpi-chip-title">Dup / Amt / Day / Extra</div>
        <div class="kpi-chip-value">${s.duplicate_count || 0} / ${s.wrong_amount_count || 0} / ${s.wrong_day_count || 0} / ${s.extra_in_odoo_count || 0}</div>
      </div>
    `;
  }

  if (tbody) {
    const fmtSar = (v) => Number(v || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    tbody.innerHTML = valetGap.by_property.map((r) => {
      const cls = r.is_total ? "row-total" : "";
      const badgeCls = r.gap_total === 0 ? "badge-match" : "badge-mismatch";
      const clickAttr = r.is_total ? "" : `style="cursor:pointer;" onclick="selectValetProperty('${String(r.property_name).replace(/'/g, "\\'")}')"`;
      return `
        <tr class="${cls}" ${clickAttr}>
          <td><strong>${r.property_name}</strong></td>
          <td>${Number(r.pass_tickets || 0).toLocaleString()}<span class="sub-metric">${fmtSar(r.pass_revenue)} SAR</span></td>
          <td>${Number(r.odoo_invoices || 0).toLocaleString()}<span class="sub-metric">${fmtSar(r.odoo_revenue)} SAR</span></td>
          <td>${Number(r.matched || 0).toLocaleString()}</td>
          <td style="${r.missing > 0 ? 'font-weight:700; color:#dc2626;' : ''}">${r.missing || 0}</td>
          <td style="${r.duplicate > 0 ? 'font-weight:700; color:#b45309;' : ''}">${r.duplicate || 0}</td>
          <td style="${r.wrong_amount > 0 ? 'font-weight:700; color:#b45309;' : ''}">${r.wrong_amount || 0}</td>
          <td style="${r.wrong_day > 0 ? 'font-weight:700; color:#b45309;' : ''}">${r.wrong_day || 0}</td>
          <td style="${r.extra_in_odoo > 0 ? 'font-weight:700; color:#b45309;' : ''}">${r.extra_in_odoo || 0}</td>
          <td><span class="badge ${badgeCls}">${r.status}</span></td>
        </tr>
      `;
    }).join("");
  }

  cachedValetGapTickets = Array.isArray(valetGap.gap_tickets_sample) ? valetGap.gap_tickets_sample : [];
  if (propFilter) {
    const props = valetGap.by_property.filter(r => !r.is_total && r.gap_total > 0).map(r => r.property_name);
    propFilter.innerHTML = `<option value="ALL">All Properties</option>` +
      props.map(p => `<option value="${p}">${p}</option>`).join("");
  }

  if (drilldownEl) {
    drilldownEl.style.display = cachedValetGapTickets.length > 0 ? "block" : "none";
  }
  filterValetGapTickets();
}

function selectValetProperty(propName) {
  const propFilter = document.getElementById("valetPropFilter");
  if (propFilter) {
    propFilter.value = propName;
    filterValetGapTickets();
  }
}

function filterValetGapTickets() {
  const tableEl = document.getElementById("tableValetGapTickets");
  if (!tableEl) return;
  const tbody = tableEl.querySelector("tbody");
  if (!tbody) return;

  const propVal = (document.getElementById("valetPropFilter") || {}).value || "ALL";
  const typeVal = (document.getElementById("valetTypeFilter") || {}).value || "ALL";

  const filtered = cachedValetGapTickets.filter((t) => {
    if (propVal !== "ALL" && t.property_name !== propVal) return false;
    if (typeVal !== "ALL" && t.gap_type !== typeVal) return false;
    return true;
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="text-center" style="color: var(--text-muted);">No matching gap tickets.</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered.map((t) => `
    <tr>
      <td><span class="badge ${t.gap_type === 'missing' ? 'badge-mismatch' : 'badge-warning'}">${t.gap_type}</span></td>
      <td>${t.property_name || ""}</td>
      <td><code>${t.ticket_sequence || ""}</code></td>
      <td>${t.pass_date || "-"}</td>
      <td>${t.odoo_date || "-"}</td>
      <td>${Number(t.pass_amount || 0).toFixed(2)}</td>
      <td>${Number(t.odoo_amount || 0).toFixed(2)}</td>
      <td>${t.invoice_number || "-"}</td>
      <td>${t.detail || ""}</td>
    </tr>
  `).join("");
}

/**
 * Switch "Compare Current vs Past Tickets by Location" mode (3w | 4w | 8w) with client & server cache
 */
async function setLocationCompMode(mode) {
  const modeNorm = ["3w", "4w", "8w"].includes(mode) ? mode : "3w";
  locCompMode = modeNorm;

  document.querySelectorAll("#locModePills .mode-pill").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === modeNorm);
  });

  if (locCompCache[modeNorm]) {
    renderLocationComparison(locCompCache[modeNorm]);
    return;
  }

  const badgeEl = document.getElementById("locationCompBadge");
  const baseLoc = (dailyData && dailyData.location_comparison) || {};
  const targetDate = baseLoc.target_date || "";

  if (badgeEl) {
    badgeEl.innerHTML = `<span class="badge badge-loading">Fetching ${modeNorm}...</span>`;
  }

  try {
    const qs = new URLSearchParams({ mode: modeNorm });
    if (targetDate) qs.set("target_date", targetDate);
    const res = await fetch(`/api/location-comparison?${qs.toString()}`, {
      credentials: "same-origin",
    });
    if (res.status === 401 || res.status === 503) {
      showLoginScreen();
      return;
    }
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    locCompCache[modeNorm] = data;
    if (locCompMode === modeNorm) {
      renderLocationComparison(data);
    }
  } catch (err) {
    console.warn(`Location comparison mode ${modeNorm} unavailable:`, err);
    if (badgeEl) {
      badgeEl.innerHTML = `<span class="badge badge-warning">Re-run Daily Recon to cache ${modeNorm}</span>`;
    }
  }
}

/**
 * Render "Compare Current vs Past Tickets by Location" (3w / 4w / 8w Odoo ERP Comparison)
 */
function renderLocationComparison(locComp) {
  const badgeEl = document.getElementById("locationCompBadge");
  const descEl = document.getElementById("locationCompDesc");
  const tableEl = document.getElementById("tableLocationComp");

  if (!tableEl) return;
  const tbody = tableEl.querySelector("tbody");

  const mode = (locComp && locComp.compare_mode) || locCompMode || "3w";
  const is3w = mode === "3w";

  document.querySelectorAll("#locModePills .mode-pill").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === mode);
  });

  const thCur = document.getElementById("thLocCurrent");
  const thW1 = document.getElementById("thLocWeek1");
  const thW2 = document.getElementById("thLocWeek2");
  const thW3 = document.getElementById("thLocWeek3");
  const thAvgOrDiff = document.getElementById("thLocAvgOrDiff");

  if (thW2) thW2.style.display = is3w ? "" : "none";
  if (thW3) thW3.style.display = is3w ? "" : "none";

  if (!locComp || !Array.isArray(locComp.rows) || locComp.rows.length === 0) {
    if (badgeEl) {
      badgeEl.innerHTML = `<span class="badge badge-warning">Awaiting Recon Run</span>`;
    }
    if (tbody) {
      const colSpan = is3w ? 8 : 6;
      tbody.innerHTML = `<tr><td colspan="${colSpan}" class="text-center" style="padding:20px; color: var(--text-muted);">No location comparison data yet. Run Daily Recon to fetch Odoo location breakdown.</td></tr>`;
    }
    return;
  }

  const past = locComp.past_dates || {};
  const tDate = locComp.target_date || "Current";
  const tWeekday = locComp.target_weekday ? ` (${locComp.target_weekday})` : "";
  const threshold = locComp.threshold_pct ?? 5;

  if (descEl) {
    if (is3w) {
      descEl.textContent = `Live Odoo ERP (SkiData + PaidPass + Valet) comparison for ${tDate}${tWeekday} vs. past 3 same-weekdays (${past.week_1 || "Wk1"}, ${past.week_2 || "Wk2"}, ${past.week_3 || "Wk3"}). Deviations > ±${threshold}% are flagged in red.`;
    } else {
      const cmpLabel = mode === "8w" ? "8 weeks back (-56d)" : "4 weeks back (-28d)";
      descEl.textContent = `Live Odoo ERP (SkiData + PaidPass + Valet) comparison for ${tDate}${tWeekday} vs. same weekday ${cmpLabel} (${past.compare || ""}). Deviations > ±${threshold}% are flagged in red.`;
    }
  }

  if (thCur) thCur.textContent = `Current (${tDate})`;
  if (is3w) {
    if (thW1 && past.week_1) thW1.textContent = `Past Wk 1 (${past.week_1})`;
    if (thW2 && past.week_2) thW2.textContent = `Past Wk 2 (${past.week_2})`;
    if (thW3 && past.week_3) thW3.textContent = `Past Wk 3 (${past.week_3})`;
    if (thAvgOrDiff) thAvgOrDiff.textContent = "3-Week Avg";
  } else {
    const cmpTag = mode === "8w" ? "8 wks back" : "4 wks back";
    if (thW1) thW1.textContent = `${cmpTag} (${past.compare || ""})`;
    if (thAvgOrDiff) thAvgOrDiff.textContent = "Diff (Qty / SAR)";
  }

  if (badgeEl) {
    if (locComp.has_alert) {
      const flaggedLabel = locComp.flagged_count > 0
        ? `${locComp.flagged_count} Mall(s) Flagged`
        : "Total Flagged";
      badgeEl.innerHTML = `<span class="badge badge-mismatch">🚨 Alert (&gt;${threshold}%): ${flaggedLabel}</span>`;
    } else {
      badgeEl.innerHTML = `<span class="badge badge-match">✅ All Locations Within ±${threshold}%</span>`;
    }
  }

  if (tbody) {
    const fmtSar = (v) =>
      Number(v || 0).toLocaleString(undefined, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });

    tbody.innerHTML = locComp.rows
      .map((row) => {
        const classes = [];
        if (row.is_total) classes.push("row-total");
        if (row.is_flagged) classes.push("row-flagged");
        const badgeClass = row.is_flagged ? "badge-mismatch" : "badge-match";
        const devColor = row.is_flagged ? "#b91c1c" : "#059669";

        const middleCells = is3w
          ? `
            <td>
              ${Number(row.week1_tickets || 0).toLocaleString()}
              <span class="sub-metric">${fmtSar(row.week1_revenue)} SAR</span>
            </td>
            <td>
              ${Number(row.week2_tickets || 0).toLocaleString()}
              <span class="sub-metric">${fmtSar(row.week2_revenue)} SAR</span>
            </td>
            <td>
              ${Number(row.week3_tickets || 0).toLocaleString()}
              <span class="sub-metric">${fmtSar(row.week3_revenue)} SAR</span>
            </td>
            <td>
              <strong>${Number(row.avg_3w_tickets || 0).toLocaleString(undefined, { maximumFractionDigits: 1 })}</strong>
              <span class="sub-metric">${fmtSar(row.avg_3w_revenue)} SAR</span>
            </td>
          `
          : `
            <td>
              ${Number(row.compare_tickets || 0).toLocaleString()}
              <span class="sub-metric">${fmtSar(row.compare_revenue)} SAR</span>
            </td>
            <td>
              <strong>${Number(row.diff_tickets || 0) >= 0 ? "+" : ""}${Number(row.diff_tickets || 0).toLocaleString()}</strong>
              <span class="sub-metric">${Number(row.diff_revenue || 0) >= 0 ? "+" : ""}${fmtSar(row.diff_revenue)} SAR</span>
            </td>
          `;

        return `
          <tr class="${classes.join(" ")}">
            <td><strong>${row.mall_name}</strong></td>
            <td>
              <strong>${Number(row.current_tickets || 0).toLocaleString()}</strong>
              <span class="sub-metric">${fmtSar(row.current_revenue)} SAR</span>
            </td>
            ${middleCells}
            <td style="font-weight: 700; color: ${devColor};">
              ${Number(row.ticket_deviation_pct || 0) >= 0 ? "+" : ""}${Number(row.ticket_deviation_pct || 0).toFixed(1)}% Qty
              <span class="sub-metric" style="color: ${devColor}; font-weight: 600;">
                ${Number(row.revenue_deviation_pct || 0) >= 0 ? "+" : ""}${Number(row.revenue_deviation_pct || 0).toFixed(1)}% SAR
              </span>
            </td>
            <td><span class="badge ${badgeClass}">${row.performance_status}</span></td>
          </tr>
        `;
      })
      .join("");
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
        paidpass_vs_odoo: "PaidPass vs. Live Odoo ERP",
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

  if (comparisonsWrapper && result.valet_gap && Array.isArray(result.valet_gap.by_property)) {
    const vg = result.valet_gap;
    const s = vg.summary || {};
    const isParity = (s.total_gap_tickets || 0) === 0;
    const card = document.createElement("div");
    card.className = "accordion-item open";
    card.style.marginTop = "20px";
    card.innerHTML = `
      <div class="accordion-header" style="cursor: default;">
        <div class="acc-title-group">
          <span class="acc-icon">🚘</span>
          <div>
            <h3>${vg.title || "PASS Valet Gap Recon (Per Property)"}</h3>
            <span class="acc-desc">Ticket-by-ticket breakdown: Missing, Duplicate, Wrong Amount, Wrong Day, Extra in Odoo</span>
          </div>
        </div>
        <div class="acc-metrics">
          <span class="badge ${isParity ? 'badge-match' : 'badge-warning'}">
            ${isParity ? '✅ 100% Parity' : `⚠️ ${s.total_gap_tickets || 0} Gap Tickets`}
          </span>
        </div>
      </div>
      <div class="accordion-body" style="display: block;">
        <div class="table-wrapper">
          <table class="recon-table">
            <thead>
              <tr>
                <th>Property</th><th>PASS</th><th>Odoo</th><th>Matched</th>
                <th>Missing</th><th>Dup</th><th>Wrong Amt</th><th>Wrong Day</th><th>Extra</th><th>Status</th>
              </tr>
            </thead>
            <tbody>
              ${vg.by_property.map(r => `
                <tr class="${r.is_total ? 'row-total' : ''}">
                  <td><strong>${r.property_name}</strong></td>
                  <td>${r.pass_tickets}</td><td>${r.odoo_invoices}</td><td>${r.matched}</td>
                  <td>${r.missing}</td><td>${r.duplicate}</td><td>${r.wrong_amount}</td>
                  <td>${r.wrong_day}</td><td>${r.extra_in_odoo}</td>
                  <td><span class="badge ${r.gap_total === 0 ? 'badge-match' : 'badge-warning'}">${r.status}</span></td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;
    comparisonsWrapper.appendChild(card);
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
      const dispatchedAt = Date.now();
      const prevSyncTime = dailyData && dailyData.execution_time ? String(dailyData.execution_time) : null;
      const prevRunId = dailyData && dailyData.run_id ? dailyData.run_id : null;
      let sawRunningState = false;

      if (syncTimeEl) {
        syncTimeEl.textContent = "⏳ 15-day rolling recon running in GitHub Actions...";
      }
      let seconds = 0;
      const poll = setInterval(async () => {
        seconds += 4;
        if (btnText) btnText.textContent = `⏳ Running (${seconds}s)...`;
        try {
          const sRes = await fetch(`/api/status?_t=${Date.now()}`);
          if (sRes.ok) {
            const sData = await sRes.json();
            if (sData.status === "running") {
              sawRunningState = true;
            } else if (sData.comparisons && Object.keys(sData.comparisons).length > 0) {
              const newExecMs = sData.execution_time ? Date.parse(sData.execution_time) : 0;
              const isNewerRun =
                (prevRunId && sData.run_id && sData.run_id !== prevRunId) ||
                (prevSyncTime && sData.execution_time && String(sData.execution_time) !== prevSyncTime) ||
                (newExecMs > dispatchedAt - 15000) ||
                sawRunningState;

              if (isNewerRun) {
                clearInterval(poll);
                if (btn) btn.disabled = false;
                if (btnText) btnText.textContent = "↻ Run Daily Recon";
                loadDailyRecon(true);
                return;
              }
            }
          }
        } catch (pollErr) {
          console.warn("Daily recon poll warning:", pollErr);
        }
        if (seconds >= 600) {
          clearInterval(poll);
          if (btn) btn.disabled = false;
          if (btnText) btnText.textContent = "↻ Run Daily Recon";
        }
      }, 4000);
    } else {
      throw new Error(data.detail || data.error || "Unknown dispatch response");
    }
  } catch (err) {
    alert(`Could not trigger daily recon: ${err.message}`);
    if (btn) btn.disabled = false;
    if (btnText) btnText.textContent = "↻ Run Daily Recon";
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
