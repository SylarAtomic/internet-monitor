"""
Standalone internet connection monitor web app.

    GET /                  HTML dashboard (offline-first, inline SVG charts)
    GET /healthz           Liveness check ({ok, version})
    GET /api/summary       Current status, uptime %, outage totals, config labels
    GET /api/series        Time-bucketed state, latency, and packet loss series
    GET /api/patterns      Hour-of-day x weekday heatmap and daily uptime
    GET /api/outages       Outage log and monitor-off gaps
    GET /api/outages.csv   Outage log exported as CSV in local time
    GET /api/speedtests    Scheduled/manual speed test history and status
    POST /api/speedtest/run Trigger an on-demand speed test (rate-limited)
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

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

import monitor

APP_VERSION = os.environ.get("APP_VERSION") or "dev"

_STATIC_DIR = Path(__file__).with_name("static")
_THEME = _STATIC_DIR / "theme.css"
THEME_URL = "/static/theme.css?v=" + hashlib.sha256(_THEME.read_bytes()).hexdigest()[:10]


def _build_line() -> str:
    if APP_VERSION == "dev":
        return ""
    return f' · Version {html.escape(APP_VERSION)}'


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The monitor probes in the background for as long as the container runs.
    # One worker process only — see monitor.py.
    monitor.collector.start()
    yield
    await monitor.collector.stop()


app = FastAPI(title="Internet Monitor", lifespan=lifespan)

# python:3.12-slim has no mime.types, so .woff2 would go out as text/plain.
mimetypes.add_type("font/woff2", ".woff2")

# Self-hosted theme and font (no CDN: this page has to work while the internet
# is down, which is exactly when it gets opened).
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

INDEX_PAGE = (
    Path(__file__).with_name("index.html").read_text(encoding="utf-8")
    .replace('href="/static/theme.css"', f'href="{THEME_URL}"')
    .replace("<!--BUILD-->", _build_line())
)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "version": APP_VERSION})


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return INDEX_PAGE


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


app.get("/api/summary")(_range_endpoint(monitor.summary))
app.get("/api/series")(_range_endpoint(monitor.series))
app.get("/api/patterns")(_range_endpoint(monitor.patterns))
app.get("/api/outages")(_range_endpoint(
    lambda f, t: {"outages": monitor.outages(f, t), "gaps": monitor.gaps(f, t)}
))
app.get("/api/speedtests")(_range_endpoint(monitor.speedtests))


@app.post("/api/speedtest/run")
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


@app.get("/api/outages.csv")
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
