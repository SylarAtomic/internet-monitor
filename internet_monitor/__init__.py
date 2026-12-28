"""Reusable internet connection monitor package."""

from . import monitor, speedtest
from .web import THEME_URL, build_router, create_app, render_page

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "THEME_URL",
    "build_router",
    "create_app",
    "monitor",
    "render_page",
    "speedtest",
]
