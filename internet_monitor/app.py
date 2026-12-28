"""Standalone ASGI entrypoint (`uvicorn internet_monitor.app:app`)."""

from .web import APP_VERSION, THEME_URL, create_app

app = create_app()

__all__ = ["APP_VERSION", "THEME_URL", "app"]
