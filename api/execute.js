/**
 * Vercel Serverless Function: Execute 3-Way Reconciliation via GitHub Actions Dispatch
 * Endpoint: POST /api/execute
 * Targets branch: feat/reconcile_15days
 */

const REPO_OWNER = process.env.REPO_OWNER || "MAKAN-Comapny";
const REPO_NAME = process.env.REPO_NAME || "SKIDATA_SCRAPER";
const TARGET_BRANCH = process.env.TARGET_BRANCH || "feat/reconcile_15days";
const WORKFLOW_ID = process.env.WORKFLOW_ID || "skidata-scraper.yml";

module.exports = async function handler(req, res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, Authorization");

  if (req.method === "OPTIONS") {
    return res.status(200).end();
  }

  if (req.method !== "POST") {
    return res.status(405).json({ error: "Method not allowed" });
  }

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

  const month = payload.month || "2026-10";
  const reconMode = payload.recon_mode || "all";
  const mode = payload.mode || "three-way-recon";

  const ghInputs = {
    mode: mode,
    month: month,
    recon_mode: reconMode,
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

    return res.status(200).json({
      ok: true,
      message: `3-Way Reconciliation workflow dispatched to ${REPO_OWNER}/${REPO_NAME} on branch '${TARGET_BRANCH}'. Target Month: '${month}', Mode: '${reconMode}'.`,
      inputs: ghInputs,
      dispatched_at: new Date().toISOString(),
    });
  } catch (err) {
    return res.status(500).json({
      detail: `Dispatch request exception: ${err.message}`,
    });
  }
};
