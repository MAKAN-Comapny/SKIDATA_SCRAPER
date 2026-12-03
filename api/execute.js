/**
 * Vercel Serverless Function: Execute 3-Way Reconciliation via GitHub Actions Dispatch
 * Endpoint: POST /api/execute (and GET /api/daily-cron for Vercel Cron / cron-job.org)
 * Targets branch: feat/reconcile_15days
 */

const { requireAuth, safeEqual } = require("./_auth");

const REPO_OWNER = process.env.REPO_OWNER || "MAKAN-Comapny";
const REPO_NAME = process.env.REPO_NAME || "SKIDATA_SCRAPER";
const TARGET_BRANCH = process.env.TARGET_BRANCH || "feat/reconcile_15days";
const WORKFLOW_ID = process.env.WORKFLOW_ID || "skidata-scraper.yml";

module.exports = async function handler(req, res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, Authorization");

  if (req.method === "OPTIONS") {
    return res.status(200).end();
  }

  // Allow external cron (/api/daily-cron) cleanly; require user session for interactive runs
  const reqUrl = String(req.url || "");
  const isDailyCronPath = req.method === "GET" && reqUrl.startsWith("/api/daily-cron");
  if (isDailyCronPath) {
    const cronSecret = process.env.CRON_SECRET || "";
    if (cronSecret) {
      const authHdr = String((req.headers && req.headers.authorization) || "").replace(/^Bearer\s+/i, "").trim();
      const qToken = String((req.query && req.query.token) || "").trim();
      if (!safeEqual(authHdr, cronSecret) && !safeEqual(qToken, cronSecret)) {
        return res.status(401).json({ detail: "Invalid cron token" });
      }
    }
  } else if (!requireAuth(req, res)) {
    return;
  }

  // Handle both POST and GET (for scheduled cron jobs)
  const isCronOrGet = req.method === "GET";
  const payload = req.body || {};

  const rawToken =
    process.env.GITHUB_TOKEN ||
    process.env.GITHUB_PAT ||
    process.env.GH_PAT ||
    process.env.GH_TOKEN ||
    process.env.PAT ||
    "";
  const ghToken = rawToken.replace(/^Bearer\s+/i, "").trim();

  if (!ghToken) {
    return res.status(500).json({
      detail: "GITHUB_TOKEN is not configured in Vercel environment variables.",
    });
  }

  // Determine whether this is a Daily 15-day rolling recon or Historical monthly recon
  const isDaily = isCronOrGet || payload.recon_type === "daily" || (!payload.month && payload.days_count);
  const reconMode = payload.recon_mode || "all";
  const mode = payload.mode || "three-way-recon";
  const month = isDaily ? "" : (payload.month || "2026-10");
  const daysCount = String(payload.days_count || 15);

  const ghInputs = {
    mode: mode,
    month: month,
    recon_mode: reconMode,
    days_count: daysCount,
  };

  try {
    const dispatchUrl = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/workflows/${WORKFLOW_ID}/dispatches`;
    const ghRes = await fetch(dispatchUrl, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${ghToken}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Makan-Vercel-Reconciliation-Hub",
      },
      body: JSON.stringify({
        ref: TARGET_BRANCH,
        inputs: ghInputs,
      }),
    });

    if (!ghRes.ok) {
      const errText = await ghRes.text();
      return res.status(ghRes.status).json({
        detail: `GitHub Actions dispatch failed (${ghRes.status}): ${errText}`,
      });
    }

    const typeLabel = isDaily ? "15-Day Rolling Daily Reconciliation" : `Monthly Reconciliation (${month})`;
    return res.status(200).json({
      ok: true,
      message: `Dispatched ${typeLabel} to ${REPO_OWNER}/${REPO_NAME} on branch '${TARGET_BRANCH}'.`,
      is_daily: isDaily,
      inputs: ghInputs,
      dispatched_at: new Date().toISOString(),
    });
  } catch (err) {
    return res.status(500).json({
      detail: `Dispatch request exception: ${err.message}`,
    });
  }
};
