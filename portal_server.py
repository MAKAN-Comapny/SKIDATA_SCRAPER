"""
portal_server.py - FastAPI application for Makan 3-Way Reconciliation Hub.

Serves:
  - UI Web Dashboard (static files in portal/)
  - GET  /api/daily-recon: Automated 15-day rolling reconciliation
  - POST /api/monthly-recon: On-demand historical monthly reconciliation
  - GET  /api/recon-input-files: Lists uploaded files in SharePoint 'Recon_Input'
  - GET  /api/health: Health check status
"""

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from three_way_recon_engine import ThreeWayReconEngine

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


class MonthlyReconRequest(BaseModel):
    month: str = Field(..., description="Target month in YYYY-MM format (e.g. 2026-10)")
    recon_mode: str = Field(default="all", description="Mode: all | skidata_vs_odoo | skidata_vs_fabric | fabric_vs_odoo")


@app.get("/api/health")
def health_check() -> Dict[str, str]:
    return {
        "status": "healthy",
        "service": "Makan Reconciliation Hub",
        "version": "2.0.0",
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/daily-recon")
def get_daily_recon(refresh: bool = Query(default=False)) -> Dict[str, Any]:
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


@app.post("/api/monthly-recon")
def post_monthly_recon(req: MonthlyReconRequest) -> Dict[str, Any]:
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
def list_recon_input_files() -> Dict[str, Any]:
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
