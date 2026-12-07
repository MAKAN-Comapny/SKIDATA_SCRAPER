"""
portal_server.py - FastAPI application for Makan 3-Way Reconciliation Hub.

Serves:
  - UI Web Dashboard (static files in portal/)
  - GET  /api/daily-recon: Automated 15-day rolling reconciliation
  - POST /api/monthly-recon: On-demand historical monthly reconciliation
  - GET  /api/recon-input-files: Lists uploaded files in SharePoint 'Recon_Input'
  - GET  /api/health: Health check status
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from three_way_recon_engine import ThreeWayReconEngine

COOKIE_NAME = "makan_recon_session"
SESSION_TTL_SECONDS = 86400


def _get_configured_credentials():
    username = (os.getenv("PORTAL_USERNAME") or os.getenv("AUTH_USERNAME") or "").strip()
    password = os.getenv("PORTAL_PASSWORD") or os.getenv("AUTH_PASSWORD") or ""
    return username, password, bool(username and password)


def _get_signing_secret() -> str:
    explicit = os.getenv("PORTAL_AUTH_SECRET") or os.getenv("AUTH_SECRET") or ""
    if explicit:
        return explicit
    username, password, _ = _get_configured_credentials()
    return hashlib.sha256(f"makan-recon:{username}:{password}".encode("utf-8")).hexdigest()


def _sign_session_token(username: str) -> str:
    exp = int(time.time() * 1000) + SESSION_TTL_SECONDS * 1000
    raw = json.dumps({"u": username, "exp": exp}).encode("utf-8")
    payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(
        _get_signing_secret().encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"


def _verify_session_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    username, _, configured = _get_configured_credentials()
    if not configured or not token or "." not in token:
        return None
    payload, sig = token.split(".", 1)
    expected = hmac.new(
        _get_signing_secret().encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    expected_b64 = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig, expected_b64):
        return None
    try:
        padded = payload + "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time() * 1000):
            return None
        if not hmac.compare_digest(str(data.get("u", "")), username):
            return None
        return data
    except Exception:
        return None


def _require_portal_auth(request: Request) -> Dict[str, Any]:
    _, _, configured = _get_configured_credentials()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail="Portal authentication is not configured. Set PORTAL_USERNAME and PORTAL_PASSWORD.",
        )
    token = request.cookies.get(COOKIE_NAME)
    user = _verify_session_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("portal_server")

app = FastAPI(
    title="Makan Parking - 3-Way Reconciliation Hub",
    description="Parity and audit engine between SkiData, Odoo ERP, and Microsoft Fabric",
    version="2.0.0",
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Engine instance
engine = ThreeWayReconEngine()

# In-memory cache for daily 15-day rolling recon
_daily_cache: Dict[str, Any] = {}
_cache_expiry: Optional[datetime] = None

# 24h TTL LRU cache for location comparison lookups (3w / 4w / 8w)
AST_TZ = timezone(timedelta(hours=3))
LOCATION_COMP_CACHE_MAX = 32
_location_comp_cache: "OrderedDict[Tuple[str, str], Tuple[datetime, Dict[str, Any]]]" = OrderedDict()


def _prune_location_comp_cache(now: Optional[datetime] = None) -> None:
    cur = now or datetime.now(AST_TZ)
    expired = [k for k, (exp, _) in _location_comp_cache.items() if cur >= exp]
    for k in expired:
        _location_comp_cache.pop(k, None)
    while len(_location_comp_cache) > LOCATION_COMP_CACHE_MAX:
        _location_comp_cache.popitem(last=False)


class MonthlyReconRequest(BaseModel):
    month: str = Field(..., description="Target month in YYYY-MM format (e.g. 2026-10)")
    recon_mode: str = Field(
        default="all",
        description="Mode: all | skidata_vs_odoo | skidata_vs_fabric | fabric_vs_odoo | paidpass_vs_odoo | valet_gap",
    )


class LoginRequest(BaseModel):
    username: str
    password: str


@app.get("/api/login")
def check_auth_status(request: Request) -> Dict[str, Any]:
    _, _, configured = _get_configured_credentials()
    if not configured:
        return {"authenticated": False, "configured": False}
    user = _verify_session_token(request.cookies.get(COOKIE_NAME))
    if not user:
        return {"authenticated": False, "configured": True}
    return {"authenticated": True, "configured": True, "username": user.get("u")}


@app.post("/api/login")
def login(req: LoginRequest, response: Response) -> Dict[str, Any]:
    username, password, configured = _get_configured_credentials()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail="Portal authentication is not configured. Set PORTAL_USERNAME and PORTAL_PASSWORD.",
        )
    if not (
        hmac.compare_digest(req.username.strip(), username)
        and hmac.compare_digest(req.password, password)
    ):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    token = _sign_session_token(username)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return {"ok": True, "authenticated": True, "username": username}


@app.post("/api/logout")
def logout(response: Response) -> Dict[str, Any]:
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True, "authenticated": False}


@app.get("/api/health")
def health_check() -> Dict[str, str]:
    return {
        "status": "healthy",
        "service": "Makan Reconciliation Hub",
        "version": "2.0.0",
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/daily-recon")
def get_daily_recon(
    refresh: bool = Query(default=False),
    _user: Dict[str, Any] = Depends(_require_portal_auth),
) -> Dict[str, Any]:
    """
    Returns automated 15-day rolling reconciliation results across:
      1. SkiData vs. Odoo
      2. SkiData vs. Fabric
      3. Fabric vs. Odoo
    """
    global _daily_cache, _cache_expiry

    now = datetime.now()
    if not refresh and _daily_cache and _cache_expiry and now < _cache_expiry:
        logger.info("Serving daily reconciliation from in-memory cache.")
        return _daily_cache

    try:
        logger.info(f"Computing daily 15-day rolling reconciliation (force_refresh={refresh})...")
        result = engine.run_daily_15days_recon(days=15)
        _daily_cache = result
        _cache_expiry = now + timedelta(minutes=30)
        return result
    except Exception as e:
        logger.error(f"Error computing daily reconciliation: {e}", exc_info=True)
        # If cache exists even if expired, return it as fallback
        if _daily_cache:
            return _daily_cache
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/location-comparison")
def get_location_comparison(
    target_date: Optional[str] = Query(default=None, description="Target date YYYY-MM-DD (default: latest completed AST day)"),
    mode: str = Query(default="3w", description="Comparison mode: 3w | 4w | 8w"),
    refresh: bool = Query(default=False),
    _user: Dict[str, Any] = Depends(_require_portal_auth),
) -> Dict[str, Any]:
    """
    Returns Odoo location comparison (SkiData + PaidPass + Valet) for 3w (default),
    4w (-28d), or 8w (-56d), backed by a 24-hour server cache for closed dates.
    """
    mode_norm = (mode or "3w").strip().lower()
    if mode_norm not in ("3w", "4w", "8w"):
        raise HTTPException(status_code=400, detail="Invalid mode. Expected 3w, 4w, or 8w.")

    today_ast = datetime.now(AST_TZ).date()
    if target_date:
        try:
            t_date = date.fromisoformat(target_date.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid target_date: {exc}")
    else:
        t_date = today_ast - timedelta(days=1)

    t_str = t_date.isoformat()
    now_ast = datetime.now(AST_TZ)
    _prune_location_comp_cache(now_ast)

    # 1. Check precomputed modes inside active daily cache
    if not refresh and _daily_cache:
        loc = _daily_cache.get("location_comparison") or {}
        if loc.get("target_date") == t_str:
            modes = loc.get("modes") or {}
            if mode_norm in modes:
                return {**modes[mode_norm], "cached": True}
            if mode_norm == "3w" and loc.get("rows"):
                return {**loc, "cached": True}

    # 2. Check 24h LRU cache
    cache_key = (t_str, mode_norm)
    if not refresh and cache_key in _location_comp_cache:
        exp, payload = _location_comp_cache[cache_key]
        if now_ast < exp:
            _location_comp_cache.move_to_end(cache_key)
            return {**payload, "cached": True}

    try:
        threshold_pct = float(os.getenv("ANOMALY_THRESHOLD_PCT", "5.0"))
        payload = engine.compare_current_vs_past_by_location(
            target_date=t_date,
            threshold_pct=threshold_pct,
            compare_mode=mode_norm,
        )
        ttl = timedelta(seconds=86400) if t_date < today_ast else timedelta(minutes=30)
        _location_comp_cache[cache_key] = (now_ast + ttl, payload)
        _location_comp_cache.move_to_end(cache_key)
        _prune_location_comp_cache(now_ast)
        return {**payload, "cached": False}
    except Exception as exc:
        logger.error(f"Error computing location comparison ({t_str}, {mode_norm}): {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/monthly-recon")
def post_monthly_recon(
    req: MonthlyReconRequest,
    _user: Dict[str, Any] = Depends(_require_portal_auth),
) -> Dict[str, Any]:
    """
    Executes on-demand monthly reconciliation for the specified month.
    Reads SkiData from SharePoint 'Recon_Input', Odoo via API, and Fabric Lakehouse.
    Uploads resulting audit workbook to 'Recon_Output(Daily + Monthly)'.
    """
    logger.info(f"Running monthly reconciliation for month={req.month}, mode={req.recon_mode}...")
    try:
        result = engine.run_monthly_recon(
            year_month=req.month,
            recon_mode=req.recon_mode,
        )
        return result
    except Exception as e:
        logger.error(f"Error executing monthly reconciliation: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/recon-input-files")
def list_recon_input_files(
    _user: Dict[str, Any] = Depends(_require_portal_auth),
) -> Dict[str, Any]:
    """Lists files currently available in SharePoint 'Recon_Input' folder."""
    try:
        files = engine.sharepoint.list_folder_files("Recon_Input")
        return {"folder": "Recon_Input", "files": files}
    except Exception as e:
        logger.warning(f"Could not list Recon_Input files: {e}")
        return {"folder": "Recon_Input", "files": [], "error": str(e)}


# Mount static assets from portal/ directory
portal_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portal")
if os.path.isdir(portal_dir):
    app.mount("/static", StaticFiles(directory=portal_dir), name="static")

    @app.get("/")
    def serve_index():
        return FileResponse(os.path.join(portal_dir, "index.html"))

    @app.get("/style.css")
    def serve_css():
        return FileResponse(os.path.join(portal_dir, "style.css"), media_type="text/css")

    @app.get("/app.js")
    def serve_js():
        return FileResponse(os.path.join(portal_dir, "app.js"), media_type="application/javascript")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("portal_server:app", host="0.0.0.0", port=8000, reload=True)
