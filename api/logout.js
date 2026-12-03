/**
 * Vercel Serverless Function: Portal Logout
 * Clears the HttpOnly session cookie.
 */

const { buildSessionCookieHeader } = require("./_auth");

module.exports = async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  if (req.method === "OPTIONS") {
    return res.status(200).end();
  }
  res.setHeader("Set-Cookie", buildSessionCookieHeader(req, "", 0));
  return res.status(200).json({ ok: true, authenticated: false });
};
