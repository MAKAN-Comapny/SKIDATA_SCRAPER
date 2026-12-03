/**
 * Vercel Serverless Function: Portal Login & Session Check
 *   - GET  /api/login -> { authenticated, configured, username? }
 *   - POST /api/login -> validates single username + password and sets HttpOnly session cookie
 */

const {
  getConfiguredCredentials,
  safeEqual,
  signSessionToken,
  getAuthenticatedUser,
  buildSessionCookieHeader,
} = require("./_auth");

module.exports = async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");

  if (req.method === "OPTIONS") {
    return res.status(200).end();
  }

  const { username, password, configured } = getConfiguredCredentials();

  if (req.method === "GET") {
    if (!configured) {
      return res.status(200).json({ authenticated: false, configured: false });
    }
    const user = getAuthenticatedUser(req);
    if (!user) {
      return res.status(200).json({ authenticated: false, configured: true });
    }
    return res.status(200).json({
      authenticated: true,
      configured: true,
      username: user.username,
    });
  }

  if (req.method !== "POST") {
    return res.status(405).json({ detail: "Method not allowed" });
  }

  if (!configured) {
    return res.status(503).json({
      detail: "Portal authentication is not configured. Set PORTAL_USERNAME and PORTAL_PASSWORD in Vercel Environment Variables.",
    });
  }

  const body = req.body || {};
  const inputUser = String(body.username || "").trim();
  const inputPass = String(body.password || "");

  if (!safeEqual(inputUser, username) || !safeEqual(inputPass, password)) {
    return res.status(401).json({ detail: "Invalid username or password" });
  }

  const token = signSessionToken(username);
  res.setHeader("Set-Cookie", buildSessionCookieHeader(req, token, 86400));
  return res.status(200).json({ ok: true, authenticated: true, username });
};
