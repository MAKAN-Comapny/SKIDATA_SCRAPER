/**
 * Shared HMAC-SHA256 stateless session authentication helper for Vercel Serverless Functions.
 * Reads credentials from PORTAL_USERNAME / PORTAL_PASSWORD (or AUTH_USERNAME / AUTH_PASSWORD).
 */

const crypto = require("crypto");

const COOKIE_NAME = "makan_recon_session";
const SESSION_TTL_MS = 24 * 60 * 60 * 1000; // 24 hours

function getConfiguredCredentials() {
  const username = (process.env.PORTAL_USERNAME || process.env.AUTH_USERNAME || "").trim();
  const password = process.env.PORTAL_PASSWORD || process.env.AUTH_PASSWORD || "";
  return { username, password, configured: Boolean(username && password) };
}

function getSigningSecret() {
  const explicit = process.env.PORTAL_AUTH_SECRET || process.env.AUTH_SECRET || "";
  if (explicit) return explicit;
  const { username, password } = getConfiguredCredentials();
  return crypto
    .createHash("sha256")
    .update(`makan-recon:${username}:${password}`)
    .digest("hex");
}

function safeEqual(a, b) {
  const bufA = Buffer.from(String(a || ""), "utf8");
  const bufB = Buffer.from(String(b || ""), "utf8");
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

function signSessionToken(username) {
  const exp = Date.now() + SESSION_TTL_MS;
  const payload = Buffer.from(JSON.stringify({ u: username, exp })).toString("base64url");
  const sig = crypto
    .createHmac("sha256", getSigningSecret())
    .update(payload)
    .digest("base64url");
  return `${payload}.${sig}`;
}

function verifySessionToken(token) {
  const { username, configured } = getConfiguredCredentials();
  if (!configured || !token || typeof token !== "string") return null;

  const dotIdx = token.indexOf(".");
  if (dotIdx <= 0) return null;

  const payload = token.slice(0, dotIdx);
  const sig = token.slice(dotIdx + 1);
  const expectedSig = crypto
    .createHmac("sha256", getSigningSecret())
    .update(payload)
    .digest("base64url");

  if (!safeEqual(sig, expectedSig)) return null;

  try {
    const parsed = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    if (!parsed || !parsed.u || !parsed.exp) return null;
    if (Date.now() > Number(parsed.exp)) return null;
    if (!safeEqual(parsed.u, username)) return null;
    return { username: parsed.u, exp: parsed.exp };
  } catch {
    return null;
  }
}

function parseCookies(req) {
  const header = (req && req.headers && req.headers.cookie) || "";
  const cookies = {};
  for (const part of header.split(";")) {
    const idx = part.indexOf("=");
    if (idx > 0) {
      const k = part.slice(0, idx).trim();
      const v = part.slice(idx + 1).trim();
      cookies[k] = decodeURIComponent(v);
    }
  }
  return cookies;
}

function getAuthenticatedUser(req) {
  const cookies = parseCookies(req);
  return verifySessionToken(cookies[COOKIE_NAME]);
}

function buildSessionCookieHeader(req, token, maxAgeSeconds = 86400) {
  const proto = (req && req.headers && req.headers["x-forwarded-proto"]) || "";
  const isHttps =
    proto === "https" ||
    process.env.VERCEL === "1" ||
    Boolean(process.env.WEBSITE_SITE_NAME) ||
    Boolean(process.env.AZURE_FUNCTIONS_ENVIRONMENT);
  const parts = [
    `${COOKIE_NAME}=${encodeURIComponent(token)}`,
    "Path=/",
    "HttpOnly",
    "SameSite=Lax",
    `Max-Age=${maxAgeSeconds}`,
  ];
  if (isHttps) parts.push("Secure");
  return parts.join("; ");
}

function requireAuth(req, res) {
  const { configured } = getConfiguredCredentials();
  if (!configured) {
    res.status(503).json({
      detail: "Portal authentication is not configured. Set PORTAL_USERNAME and PORTAL_PASSWORD in Environment Variables.",
      authenticated: false,
    });
    return null;
  }
  const user = getAuthenticatedUser(req);
  if (!user) {
    res.status(401).json({ detail: "Authentication required", authenticated: false });
    return null;
  }
  return user;
}

module.exports = {
  COOKIE_NAME,
  getConfiguredCredentials,
  safeEqual,
  signSessionToken,
  verifySessionToken,
  getAuthenticatedUser,
  buildSessionCookieHeader,
  requireAuth,
};
