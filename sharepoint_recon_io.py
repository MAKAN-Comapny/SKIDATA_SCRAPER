"""
sharepoint_recon_io.py - Dedicated SharePoint I/O Manager for 3-Way Reconciliation.

Handles:
  1. Reading daily 15-day rolling files from: 'Ski Data 5'
  2. Reading user-uploaded monthly files from: 'Recon_Input'
  3. Uploading daily & monthly audit reports to: 'Recon_Output(Daily + Monthly)'
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional
import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("sharepoint_recon_io")

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
FOLDER_DAILY_INPUT = "Ski Data 5"
FOLDER_MONTHLY_INPUT = "Recon_Input"
FOLDER_RECON_OUTPUT = "Recon_Output(Daily + Monthly)"


class SharePointReconIO:
    """Handles SharePoint folder reads, monthly downloads, and audit report uploads."""

    def __init__(self, mock_mode: bool = False):
        self.mock_mode = (
            mock_mode
            or os.getenv("MOCK_SHAREPOINT", "").lower() in ("true", "1", "yes")
            or not os.getenv("CLIENT_ID")
        )
        self.tenant_id = os.getenv("TENANT_ID")
        self.client_id = os.getenv("CLIENT_ID")
        self.client_secret = os.getenv("CLIENT_SECRET")
        self.site_name = os.getenv("SHAREPOINT_SITE_NAME")

    def _get_token(self) -> str:
        """Retrieves Microsoft Graph OAuth2 token."""
        if not (self.tenant_id and self.client_id and self.client_secret):
            raise ValueError("Missing TENANT_ID, CLIENT_ID, or CLIENT_SECRET for SharePoint.")
        token_url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        }
        r = requests.post(token_url, data=data, timeout=30)
        r.raise_for_status()
        return r.json()["access_token"]

    def _get_site_id(self, headers: dict) -> str:
        """Resolves SharePoint site ID."""
        site_input = (self.site_name or "").strip()
        url_match = re.match(r"https?://([^/]+)(/.*)?", site_input)
        if url_match:
            hostname = url_match.group(1)
            path = (url_match.group(2) or "/").rstrip("/") or "/"
            if not path.startswith("/"):
                path = "/" + path
            get_url = f"{GRAPH_BASE}/sites/{hostname}:{path}"
            r = requests.get(get_url, headers=headers, timeout=30)
            r.raise_for_status()
            return r.json()["id"]

        search_url = f"{GRAPH_BASE}/sites?search={requests.utils.quote(site_input)}"
        r = requests.get(search_url, headers=headers, timeout=30)
        r.raise_for_status()
        sites = r.json().get("value", [])
        if not sites:
            raise ValueError(f"No SharePoint site found matching '{site_input}'.")
        return sites[0]["id"]

    def list_folder_files(self, folder_path: str) -> List[dict]:
        """Lists files in the specified SharePoint folder."""
        if self.mock_mode:
            logger.info(f"[MOCK] Listing SharePoint folder: '{folder_path}'")
            return [
                {"name": "October-2026-Parking-Transactions.xlsx", "size": 15000000},
                {"name": "September-2026-Parking-Transactions.xlsx", "size": 14000000},
            ]

        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        site_id = self._get_site_id(headers)

        encoded_path = "/".join(
            requests.utils.quote(part, safe="") for part in folder_path.split("/") if part
        )
        url = f"{GRAPH_BASE}/sites/{site_id}/drive/root:/{encoded_path}:/children?$top=999"

        all_files = []
        while url:
            r = requests.get(url, headers=headers, timeout=30)
            if r.status_code == 404:
                logger.warning(f"SharePoint folder '{folder_path}' does not exist (404).")
                return []
            r.raise_for_status()
            body = r.json()
            all_files.extend(i for i in body.get("value", []) if "file" in i)
            url = body.get("@odata.nextLink")
        return all_files

    def download_file(self, folder_path: str, file_name: str, dest_dir: str) -> str:
        """Downloads a specific file from SharePoint folder to local disk."""
        os.makedirs(dest_dir, exist_ok=True)
        local_path = os.path.join(dest_dir, file_name)

        if self.mock_mode:
            logger.info(f"[MOCK] Downloaded file '{file_name}' to '{local_path}'.")
            if not os.path.exists(local_path):
                # Create a valid mock Excel file
                df_mock = pd.DataFrame({
                    "Facility": ["Mall of Arabia", "Red Sea Mall"],
                    "Car Park": ["Main CP", "North CP"],
                    "Entry Date/Time": ["2026-10-01 10:00:00", "2026-10-02 11:00:00"],
                    "Exit Date/Time": ["2026-10-01 12:00:00", "2026-10-02 13:00:00"],
                    "Serial Number": ["32612008105029300001001", "32612008105029300001002"],
                    "Payment": [40.0, 20.0],
                })
                with pd.ExcelWriter(local_path, engine="openpyxl") as writer:
                    df_mock.to_excel(writer, sheet_name="Parking-Transactions", index=False)
            return local_path

        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        site_id = self._get_site_id(headers)

        encoded_path = "/".join(
            requests.utils.quote(part, safe="")
            for part in f"{folder_path}/{file_name}".split("/")
            if part
        )
        url = f"{GRAPH_BASE}/sites/{site_id}/drive/root:/{encoded_path}:/content"

        logger.info(f"Downloading from SharePoint: [{folder_path}/{file_name}] -> {local_path}...")
        r = requests.get(url, headers=headers, stream=True, timeout=120)
        r.raise_for_status()

        with open(local_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

        logger.info(f"Download complete: {local_path} ({os.path.getsize(local_path):,} bytes).")
        return local_path

    def get_monthly_file_from_recon_input(
        self, year_month: str, dest_dir: str = "downloads"
    ) -> Optional[str]:
        """
        Locates and downloads the monthly raw SkiData file from 'Recon_Input' folder.
        Matches year_month e.g. '2026-10', 'October-2026', '10-2026', 'Oct-26'.
        """
        logger.info(
            f"Searching SharePoint folder '{FOLDER_MONTHLY_INPUT}' for month '{year_month}'..."
        )
        files = self.list_folder_files(FOLDER_MONTHLY_INPUT)
        if not files:
            logger.warning(f"No files found in SharePoint folder '{FOLDER_MONTHLY_INPUT}'.")
            return None

        # Determine search tokens
        # year_month format e.g. '2026-10' -> year='2026', month='10', month_name='October', month_abbr='Oct'
        try:
            dt = datetime.strptime(year_month, "%Y-%m")
            month_abbr = dt.strftime("%b").lower()  # oct
            month_full = dt.strftime("%B").lower()  # october
            yr_full = dt.strftime("%Y")  # 2026
            yr_short = dt.strftime("%y")  # 26
            tokens = [
                year_month,
                f"{month_abbr}-{yr_short}",
                f"{month_full}-{yr_full}",
                f"{month_abbr}_{yr_short}",
                f"{month_full}_{yr_full}",
                month_full,
                f"{dt.month:02d}-{yr_full}",
            ]
        except Exception:
            tokens = [year_month.lower()]

        candidates = []
        for f in files:
            name = f.get("name", "").lower()
            if "parking" in name and (name.endswith(".xlsx") or name.endswith(".xlsm")):
                if any(tok.lower() in name for tok in tokens):
                    candidates.append(f)

        if not candidates:
            # Fallback: check any parking transaction file in Recon_Input
            candidates = [
                f
                for f in files
                if "parking" in f.get("name", "").lower()
                and (f.get("name", "").endswith(".xlsx") or f.get("name", "").endswith(".xlsm"))
            ]

        if not candidates:
            logger.error(
                f"No matching Parking-Transactions file for '{year_month}' found in '{FOLDER_MONTHLY_INPUT}'."
            )
            return None

        # Pick largest file (contains full month)
        candidates.sort(key=lambda x: x.get("size", 0), reverse=True)
        chosen = candidates[0]
        logger.info(
            f"Selected monthly input file: '{chosen['name']}' ({chosen.get('size', 0):,} bytes)."
        )
        return self.download_file(FOLDER_MONTHLY_INPUT, chosen["name"], dest_dir)

    def upload_recon_output(
        self, local_file_path: str, target_folder: str = FOLDER_RECON_OUTPUT
    ) -> Dict[str, Any]:
        """
        Uploads the generated daily or monthly reconciliation Excel file to SharePoint folder:
        'Recon_Output(Daily + Monthly)'.
        """
        if self.mock_mode:
            logger.info(
                f"[MOCK] Uploaded '{local_file_path}' to SharePoint '{target_folder}'."
            )
            return {
                "webUrl": f"https://makanpak.sharepoint.com/{target_folder}/{os.path.basename(local_file_path)}",
                "name": os.path.basename(local_file_path),
            }

        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        site_id = self._get_site_id(headers)

        # 1. Ensure target folder exists
        self._ensure_folder(site_id, headers, target_folder)

        # 2. Upload file
        file_name = os.path.basename(local_file_path)
        encoded_folder = "/".join(
            requests.utils.quote(part, safe="") for part in target_folder.split("/") if part
        )
        encoded_file = requests.utils.quote(file_name, safe="")
        upload_url = f"{GRAPH_BASE}/sites/{site_id}/drive/root:/{encoded_folder}/{encoded_file}:/content"

        file_size = os.path.getsize(local_file_path)
        logger.info(
            f"Uploading reconciliation report '{file_name}' ({file_size:,} bytes) to SharePoint '{target_folder}'..."
        )

        with open(local_file_path, "rb") as f:
            r = requests.put(upload_url, headers=headers, data=f, timeout=120)

        r.raise_for_status()
        res = r.json()
        logger.info(f"Upload successful! WebUrl: {res.get('webUrl')}")
        return res

    def _ensure_folder(self, site_id: str, headers: dict, folder_name: str) -> None:
        """Ensures the destination SharePoint folder exists, creating it if needed."""
        url = f"{GRAPH_BASE}/sites/{site_id}/drive/root/children"
        payload = {
            "name": folder_name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "replace",
        }
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=30)
            if r.status_code in (200, 201, 409):
                return
        except Exception as exc:
            logger.debug(f"Note: folder creation check returned: {exc}")
