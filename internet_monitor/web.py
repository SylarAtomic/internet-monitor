"""
FastAPI routes, HTML template rendering, and standalone app factory for
Internet Monitor.

Can be run standalone via `create_app()` (see `app.py` / Docker), or mounted
into an existing FastAPI host application via `build_router(...)`.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import html
import io
import mimetypes
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import monitor

APP_VERSION = os.environ.get("APP_VERSION") or "dev"

STATIC_DIR = Path(__file__).with_name("static")
_THEME = STATIC_DIR / "theme.css"
THEME_URL = "/static/theme.css?v=" + hashlib.sha256(_THEME.read_bytes()).hexdigest()[:10]
_TEMPLATE = Path(__file__).with_name("index.html").read_text(encoding="utf-8")

_BRAND_HTML = (
    '<span class="brand" aria-hidden="true">'
    '<svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
    '<circle cx="10" cy="10" r="7"/><ellipse cx="10" cy="10" rx="3.1" ry="7"/>'
    '<path d="M3.4 7.7h13.2M3.4 12.3h13.2"/>'
    "</svg></span>"
)


def _default_build_line() -> str:
    if APP_VERSION == "dev":
        return ""
    return f" · Version {html.escape(APP_VERSION)}"


def render_page(
    *,
    api_prefix: str = "/api",
    title: str = "Internet Monitor",
    heading: str = "Internet Monitor",
    rail_html: str = "",
    theme_url: str | None = None,
    build_html: str = "",
    show_brand: bool = True,
) -> str:
    """Render the single-page dashboard HTML for standalone or embedded use."""
    prefix = api_prefix.rstrip("/")
    page = (
        _TEMPLATE
        .replace("<!--TITLE-->", html.escape(title))
        .replace('href="/static/theme.css"', f'href="{theme_url or THEME_URL}"')
        .replace("<!--SHELL_OPEN-->", '<div class="shell">' if rail_html else "")
        .replace("<!--RAIL-->", rail_html)
        .replace("<!--BRAND-->", _BRAND_HTML if show_brand else "")
        .replace("<!--HEADING-->", html.escape(heading))
        .replace("<!--SHELL_CLOSE-->", "</div>" if rail_html else "")
        .replace("<!--BUILD-->", build_html)
    )
    if prefix != "/api":
        page = page.replace('"/api/', f'"{prefix}/')
    return page


async def time_range(
    range: str | None = None,
    to: str | None = None,
    # `from` is a Python keyword, hence the alias.
    from_: str | None = Query(None, alias="from"),
) -> tuple[float, float]:
    """`?range=day` or `?from=YYYY-MM-DD&to=YYYY-MM-DD`, as unix seconds."""
    try:
        return await asyncio.to_thread(monitor.resolve_range, range, from_, to)
    except ValueError:
        raise HTTPException(400, "from/to must be YYYY-MM-DD")


def _range_endpoint(fn):
    async def handler(rng: tuple[float, float] = Depends(time_range)):
        return JSONResponse(await asyncio.to_thread(fn, *rng))
    return handler


def build_router(
    *,
    page_path: str = "/",
    api_prefix: str = "/api",
    title: str = "Internet Monitor",
    heading: str = "Internet Monitor",
    rail_html: str = "",
    theme_url: str | None = None,
    build_html: str = "",
    show_brand: bool = True,
) -> APIRouter:
    """Create a FastAPI APIRouter serving the dashboard page and JSON/CSV API."""
    prefix = api_prefix.rstrip("/")
    rendered = render_page(
        api_prefix=prefix,
        title=title,
        heading=heading,
        rail_html=rail_html,
        theme_url=theme_url,
        build_html=build_html,
        show_brand=show_brand,
    )
    router = APIRouter()

    @router.get(page_path, response_class=HTMLResponse)
    async def page() -> str:
        return rendered

    router.get(f"{prefix}/summary")(_range_endpoint(monitor.summary))
    router.get(f"{prefix}/series")(_range_endpoint(monitor.series))
    router.get(f"{prefix}/patterns")(_range_endpoint(monitor.patterns))
    router.get(f"{prefix}/outages")(_range_endpoint(
        lambda f, t: {"outages": monitor.outages(f, t), "gaps": monitor.gaps(f, t)}
    ))
    router.get(f"{prefix}/speedtests")(_range_endpoint(monitor.speedtests))

    @router.post(f"{prefix}/speedtest/run")
    async def run_speedtest_now() -> JSONResponse:
        status, retry_after = monitor.collector.trigger_speedtest()
        if status == "running":
            return JSONResponse(
                {"started": False, "reason": "already_running"}, status_code=409
            )
        if status == "cooldown":
            return JSONResponse(
                {"started": False, "reason": "cooldown", "retry_after_s": retry_after},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        return JSONResponse({"started": True}, status_code=202)

    @router.get(f"{prefix}/outages.csv")
    async def outages_csv(rng: tuple[float, float] = Depends(time_range)):
        frm, end = rng
        rows = await asyncio.to_thread(monitor.outages, frm, end)
        cfg = monitor.load_settings()
        zone = cfg["zone"]
        modem_configured = bool(cfg.get("hub"))
        local = lambda ts: ("" if ts is None else  # noqa: E731
                            datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M:%S"))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["type", "start_local", "end_local", "duration_seconds",
                    "modem_down", "notes"])
        for o in sorted(rows, key=lambda o: o["start"]):
            notes = []
            if o["ongoing"]:
                notes.append("ongoing")
            if o["truncated"]:
                notes.append("monitor stopped during outage; end approximate")
            modem_cell = "yes" if o["hub_down"] else ("no" if modem_configured else "")
            w.writerow([
                "ISP" if o["kind"] == "isp" else "home network",
                local(o["start"]),
                local(o["end"]),
                round(o["duration_s"]),
                modem_cell,
                "; ".join(notes),
            ])
        stamp = datetime.fromtimestamp(frm, zone).strftime("%Y%m%d")
        return Response(buf.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="outages-{stamp}.csv"',
        })

    return router


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # The monitor probes in the background for as long as the container runs.
    # One worker process only — see monitor.py.
    monitor.collector.start()
    yield
    await monitor.collector.stop()


def create_app() -> FastAPI:
    """Create the standalone FastAPI application."""
    app = FastAPI(title="Internet Monitor", lifespan=_lifespan)

    # python:3.12-slim has no mime.types, so .woff2 would go out as text/plain.
    mimetypes.add_type("font/woff2", ".woff2")

    # Self-hosted theme and font (no CDN: this page has to work while the
    # internet is down, which is exactly when it gets opened).
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "version": APP_VERSION})

    app.include_router(build_router(build_html=_default_build_line()))
    return app
