/**
 * Azure Static Web Apps (Azure Functions v4) adapter for /api/* handlers.
 * Keeps existing Vercel-style (req, res) handlers working identically on Azure.
 */

const { app } = require("@azure/functions");

const loginHandler = require("../../login");
const logoutHandler = require("../../logout");
const statusHandler = require("../../status");
const executeHandler = require("../../execute");

function adaptHandler(handlerFn) {
  return async (request, context) => {
    const headers = {};
    if (request.headers && typeof request.headers.forEach === "function") {
      request.headers.forEach((value, key) => {
        headers[String(key).toLowerCase()] = value;
      });
    }

    const query = {};
    if (request.query && typeof request.query.forEach === "function") {
      request.query.forEach((value, key) => {
        query[key] = value;
      });
    }

    let parsedUrl;
    try {
      parsedUrl = new URL(request.url);
    } catch {
      parsedUrl = { pathname: "/api", search: "" };
    }

    let body = {};
    if (request.method && !["GET", "HEAD", "OPTIONS"].includes(request.method.toUpperCase())) {
      try {
        const rawText = await request.text();
        if (rawText && rawText.trim()) {
          body = JSON.parse(rawText);
        }
      } catch {
        body = {};
      }
    }

    const req = {
      method: request.method || "GET",
      url: `${parsedUrl.pathname}${parsedUrl.search}`,
      headers,
      query,
      body,
    };

    let statusCode = 200;
    const resHeaders = {};
    let responseBody = "";

    const res = {
      setHeader(name, value) {
        resHeaders[String(name)] = Array.isArray(value) ? value.join(", ") : String(value);
      },
      status(code) {
        statusCode = code;
        return res;
      },
      json(data) {
        if (!resHeaders["Content-Type"] && !resHeaders["content-type"]) {
          resHeaders["Content-Type"] = "application/json; charset=utf-8";
        }
        responseBody = JSON.stringify(data);
        return res;
      },
      end(data = "") {
        responseBody = typeof data === "string" ? data : JSON.stringify(data || "");
        return res;
      },
    };

    try {
      await handlerFn(req, res);
    } catch (err) {
      context.error("API handler error:", err);
      statusCode = 500;
      resHeaders["Content-Type"] = "application/json; charset=utf-8";
      responseBody = JSON.stringify({ detail: err.message || "Internal server error" });
    }

    return {
      status: statusCode,
      headers: resHeaders,
      body: responseBody,
    };
  };
}

app.http("login", {
  route: "login",
  methods: ["GET", "POST", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(loginHandler),
});

app.http("logout", {
  route: "logout",
  methods: ["POST", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(logoutHandler),
});

app.http("status", {
  route: "status",
  methods: ["GET", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(statusHandler),
});

app.http("daily-recon", {
  route: "daily-recon",
  methods: ["GET", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(statusHandler),
});

app.http("execute", {
  route: "execute",
  methods: ["GET", "POST", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(executeHandler),
});

app.http("daily-cron", {
  route: "daily-cron",
  methods: ["GET", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(executeHandler),
});

app.http("monthly-recon", {
  route: "monthly-recon",
  methods: ["POST", "OPTIONS"],
  authLevel: "anonymous",
  handler: adaptHandler(executeHandler),
});
