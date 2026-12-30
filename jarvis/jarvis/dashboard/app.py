"""Serve the privacy-friendly local dashboard without external CDNs."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

STATIC_DIR = Path(__file__).with_name("static")


def mount_dashboard(app: FastAPI) -> None:
    """Mount the dashboard at ``/ui`` on the existing control-plane origin."""
    if not (STATIC_DIR / "index.html").is_file():
        raise RuntimeError(f"dashboard static assets are missing: {STATIC_DIR}")
    app.mount(
        "/ui",
        StaticFiles(directory=str(STATIC_DIR), html=True),
        name="jarvis-dashboard",
    )
