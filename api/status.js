/**
 * Vercel Serverless Function: Reconciliation Status & Results Provider
 * Endpoint: GET /api/status (and GET /api/daily-recon)
 * Queries GitHub Actions API + reconciliation-audit-reports artifact for branch: feat/reconcile_15days
 */

const zlib = require("zlib");
const { requireAuth } = require("./_auth");

const REPO_OWNER = process.env.REPO_OWNER || "MAKAN-Comapny";
const REPO_NAME = process.env.REPO_NAME || "SKIDATA_SCRAPER";
const TARGET_BRANCH = process.env.TARGET_BRANCH || "feat/reconcile_15days";
const WORKFLOW_ID = process.env.WORKFLOW_ID || "skidata-scraper.yml";

/**
 * Extract and parse a JSON file from a standard ZIP Buffer
 */
function extractJsonFromZipBuffer(buf, targetFilename = "latest_recon_result.json") {
  if (!Buffer.isBuffer(buf) || buf.length < 22) {
    return null;
  }

  // Locate End of Central Directory (PK\x05\x06) scanning backwards
  const minPos = Math.max(0, buf.length - 65557);
  let eocdOffset = -1;
  for (let i = buf.length - 22; i >= minPos; i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) {
      eocdOffset = i;
      break;
    }
  }
  if (eocdOffset === -1) {
    return null;
  }

  const cdSize = buf.readUInt32LE(eocdOffset + 12);
  const cdOffset = buf.readUInt32LE(eocdOffset + 16);
  const cdEnd = cdOffset + cdSize;
  if (cdOffset >= buf.length || cdEnd > buf.length) {
    return null;
  }

  let cursor = cdOffset;
  let fallbackEntry = null;
  let matchedEntry = null;

  while (cursor + 46 <= cdEnd) {
    if (buf.readUInt32LE(cursor) !== 0x02014b50) {
      break;
    }
    const method = buf.readUInt16LE(cursor + 10);
    const compressedSize = buf.readUInt32LE(cursor + 20);
    const nameLen = buf.readUInt16LE(cursor + 28);
    const extraLen = buf.readUInt16LE(cursor + 30);
    const commentLen = buf.readUInt16LE(cursor + 32);
    const localOffset = buf.readUInt32LE(cursor + 42);
    const nameStart = cursor + 46;
    const entryName = buf.toString("utf8", nameStart, nameStart + nameLen);

    const entry = { method, compressedSize, localOffset, entryName };
    if (
      entryName === targetFilename ||
      entryName.endsWith(`/${targetFilename}`) ||
      entryName.endsWith(`\\${targetFilename}`)
    ) {
      matchedEntry = entry;
      break;
    }
    if (!fallbackEntry && entryName.endsWith(".json")) {
      fallbackEntry = entry;
    }
    cursor = nameStart + nameLen + extraLen + commentLen;
  }

  const chosen = matchedEntry || fallbackEntry;
  if (!chosen || chosen.localOffset + 30 > buf.length) {
    return null;
  }
  if (buf.readUInt32LE(chosen.localOffset) !== 0x04034b50) {
    return null;
  }

  const lhNameLen = buf.readUInt16LE(chosen.localOffset + 26);
  const lhExtraLen = buf.readUInt16LE(chosen.localOffset + 28);
  const dataStart = chosen.localOffset + 30 + lhNameLen + lhExtraLen;
  const dataEnd = dataStart + chosen.compressedSize;
  if (dataEnd > buf.length) {
    return null;
  }

  const compressedPayload = buf.subarray(dataStart, dataEnd);
  let rawText = null;
  if (chosen.method === 0) {
    rawText = compressedPayload.toString("utf8");
  } else if (chosen.method === 8) {
    rawText = zlib.inflateRawSync(compressedPayload).toString("utf8");
  } else {
    return null;
  }

  return JSON.parse(rawText);
}

async function fetchReconReportArtifact(runId, ghToken) {
  try {
    const artifactsUrl = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/runs/${runId}/artifacts?per_page=10`;
    const aRes = await fetch(artifactsUrl, {
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${ghToken}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Makan-Vercel-Reconciliation-Hub",
      },
    });
    if (!aRes.ok) {
      return null;
    }

    const aData = await aRes.json();
    const artifact = (aData.artifacts || []).find(
      (a) =>
        (a.name === "reconciliation-audit-reports" || a.name.includes("reconciliation")) &&
        !a.expired
    );
    if (!artifact || !artifact.archive_download_url) {
      return null;
    }

    // Download ZIP (GitHub replies with 302 redirect)
    const dlInit = await fetch(artifact.archive_download_url, {
      redirect: "manual",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${ghToken}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Makan-Vercel-Reconciliation-Hub",
      },
    });

    let zipRes = dlInit;
    if ([301, 302, 303, 307, 308].includes(dlInit.status)) {
      const redirectUrl = dlInit.headers.get("location");
      if (!redirectUrl) return null;
      zipRes = await fetch(redirectUrl);
    }

    if (!zipRes.ok) return null;
    const arrBuf = await zipRes.arrayBuffer();
    return extractJsonFromZipBuffer(Buffer.from(arrBuf), "latest_recon_result.json");
  } catch (err) {
    console.warn("Could not download or parse artifact:", err.message);
    return null;
  }
}

module.exports = async function handler(req, res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "GET, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, Authorization");

  if (req.method === "OPTIONS") {
    return res.status(200).end();
  }

  if (!requireAuth(req, res)) {
    return;
  }

  const rawToken =
    process.env.GITHUB_TOKEN ||
    process.env.GITHUB_PAT ||
    process.env.GH_PAT ||
    process.env.GH_TOKEN ||
    process.env.PAT ||
    "";
  const ghToken = rawToken.replace(/^Bearer\s+/i, "").trim();

  if (!ghToken) {
    return res.status(200).json({
      status: "idle",
      warning: "GITHUB_TOKEN not configured in Vercel environment variables.",
      comparisons: {},
    });
  }

  try {
    const runsUrl = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/runs?branch=${encodeURIComponent(
      TARGET_BRANCH
    )}&per_page=5`;
    const rRes = await fetch(runsUrl, {
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${ghToken}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Makan-Vercel-Reconciliation-Hub",
      },
    });

    if (!rRes.ok) {
      return res.status(200).json({ status: "idle", error: `GitHub API error: ${rRes.status}` });
    }

    const data = await rRes.json();
    const runs = data.workflow_runs || [];
    if (runs.length === 0) {
      return res.status(200).json({ status: "idle", message: "No workflow runs found." });
    }

    const latestRun = runs[0];
    const isRunning = latestRun.status === "in_progress" || latestRun.status === "queued";

    if (isRunning) {
      return res.status(200).json({
        status: "running",
        run_id: latestRun.id,
        html_url: latestRun.html_url,
        run_status: latestRun.status,
        created_at: latestRun.created_at,
        message: "3-Way Reconciliation workflow is executing in GitHub Actions...",
      });
    }

    // Attempt to download the parsed result JSON from artifact
    const artifactReport = await fetchReconReportArtifact(latestRun.id, ghToken);
    if (artifactReport) {
      artifactReport.run_id = latestRun.id;
      artifactReport.run_status = latestRun.conclusion || latestRun.status;
      artifactReport.html_url = latestRun.html_url;
      return res.status(200).json(artifactReport);
    }

    return res.status(200).json({
      status: "completed",
      run_id: latestRun.id,
      conclusion: latestRun.conclusion,
      html_url: latestRun.html_url,
      message: `Workflow completed with conclusion '${latestRun.conclusion}'. Report artifact is available on SharePoint: Recon_Output(Daily + Monthly).`,
    });
  } catch (err) {
    return res.status(200).json({ status: "idle", error: err.message });
  }
};
