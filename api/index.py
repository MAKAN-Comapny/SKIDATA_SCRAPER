"""
api/index.py - Serverless ASGI entrypoint for Vercel deployment.
Routes incoming HTTP requests to the FastAPI application.
"""

import sys
import os

# Ensure the root directory is on the Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from portal_server import app

# Vercel looks for the ASGI `app` variable
