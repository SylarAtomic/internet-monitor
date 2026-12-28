import csv
import io
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from internet_monitor import app as standalone_app
from internet_monitor import build_router, monitor, web


def test_index_and_static_assets():
    # No `with`: the lifespan (background collector) is not started.
    client = TestClient(standalone_app.app)

    r = client.get("/")
    assert r.status_code == 200
    assert "<title>Internet Monitor</title>" in r.text
    assert f'<link rel="stylesheet" href="{web.THEME_URL}">' in r.text
    assert 'rel="icon" href="/static/favicon.svg"' in r.text
    assert 'class="brand"' in r.text
    assert 'class="shell"' not in r.text
    assert "Virgin" not in r.text
    assert "UniFi" not in r.text

    css = client.get("/static/theme.css")
    assert css.status_code == 200 and "Inter-latin.woff2" in css.text

    font = client.get("/static/fonts/Inter-latin.woff2")
    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"
    assert font.content[:4] == b"wOF2"

    icon = client.get("/static/favicon.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")


def test_healthz(monkeypatch):
    monkeypatch.setattr(web, "APP_VERSION", "2026.12.27 · abc1234")
    r = TestClient(standalone_app.app).get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "version": "2026.12.27 · abc1234"}


def test_api_endpoints_empty_db(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    monkeypatch.setenv("GATEWAY_HOST", "192.168.1.1")
    monkeypatch.setenv("GATEWAY_LABEL", "Router")
    client = TestClient(standalone_app.app)

    summary = client.get("/api/summary?range=day").json()
    assert summary["current"] is None
    assert summary["timezone"] == "Europe/London"
    assert summary["config"] == {
        "interval": 10,
        "slow_ms": 150.0,
        "gateway_configured": True,
        "gateway_label": "Router",
        "modem_configured": False,
        "modem_label": "Modem",
        "speedtest_enabled": False,
        "speedtest_times": ["06:00"],
    }

    assert client.get("/api/series?range=hour").json()["points"] == []
    assert client.get("/api/patterns?range=week").json()["daily"] == []
    assert client.get("/api/outages?range=day").json() == {"outages": [], "gaps": []}
    sp = client.get("/api/speedtests?range=day").json()
    assert sp["enabled"] is False
    assert sp["times"] == ["06:00"]
    assert sp["results"] == []
    assert sp["latest"] is None
    assert client.get("/api/summary?from=bad-date").status_code == 400


def test_outages_csv_respects_modem_config_and_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    # 2026-07-10 12:00:00 UTC = 13:00:00 BST (Europe/London)
    t0 = datetime(2026, 7, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    store = monitor.Store()
    try:
        store.record({
            "ts": t0, "state": "down", "gateway_ok": True, "hub_ok": None,
            "ok_count": 0, "total": 4, "latency_ms": None, "max_ms": None,
            "targets": {},
        }, 10)
        store.record({
            "ts": t0 + 30, "state": "up", "gateway_ok": True, "hub_ok": None,
            "ok_count": 4, "total": 4, "latency_ms": 12.0, "max_ms": 15.0,
            "targets": {},
        }, 10)
    finally:
        store.close()

    client = TestClient(standalone_app.app)

    # Without MODEM_HOST configured, modem_down column is blank instead of "no".
    resp = client.get("/api/outages.csv?from=2026-07-10&to=2026-07-10")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(resp.text)))
    assert rows[0] == ["type", "start_local", "end_local", "duration_seconds",
                       "modem_down", "notes"]
    assert rows[1] == ["ISP", "2026-07-10 13:00:00", "2026-07-10 13:00:30",
                       "30", "", ""]

    # With MODEM_HOST configured, modem_down reports "no" since hub_down=0.
    monkeypatch.setenv("MODEM_HOST", "192.168.100.1")
    resp2 = client.get("/api/outages.csv?from=2026-07-10&to=2026-07-10")
    rows2 = list(csv.reader(io.StringIO(resp2.text)))
    assert rows2[1][4] == "no"


def test_speedtest_run_endpoint_status_codes():
    client = TestClient(standalone_app.app)

    r1 = client.post("/api/speedtest/run")
    assert r1.status_code == 202
    assert r1.json() == {"started": True}

    # Already queued/running -> 409
    r2 = client.post("/api/speedtest/run")
    assert r2.status_code == 409

    # Once finished, immediate re-trigger hits 429 cooldown with Retry-After.
    monitor.collector._manual_requested = False
    r3 = client.post("/api/speedtest/run")
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) > 0
    assert r3.json()["reason"] == "cooldown"


def test_embedded_router_with_custom_prefix_rail_and_config_fn(tmp_path):
    custom_cfg = tmp_path / "services.yml"
    custom_cfg.write_text(
        """
internet:
  timezone: Europe/London
  gateway: 192.168.2.1
  gateway_label: UniFi gateway
  hub: 192.168.100.1
  modem_label: Virgin hub
  speedtest:
    enabled: true
    time: "06:00"
""",
        encoding="utf-8",
    )
    monitor.set_config_path_fn(lambda: custom_cfg)

    host = FastAPI()
    host.include_router(
        build_router(
            page_path="/internet",
            api_prefix="/api/internet",
            title="Internet · Status",
            heading="Internet",
            rail_html='<nav class="rail"><a href="/updates">Updates</a></nav>',
            theme_url="/static/theme.css?v=custom1234",
            build_html='<span id="build">Version 2026.12.28 · abc1234</span>',
            show_brand=False,
        )
    )

    client = TestClient(host)
    page = client.get("/internet").text
    assert "<title>Internet · Status</title>" in page
    assert "<h1>Internet</h1>" in page
    assert '<div class="shell">' in page
    assert 'href="/updates"' in page
    assert 'href="/static/theme.css?v=custom1234"' in page
    assert 'id="build">Version 2026.12.28 · abc1234' in page
    assert 'class="brand"' not in page
    assert "/api/internet/summary" in page
    assert "/api/internet/speedtests" in page
    assert "/api/internet/speedtest/run" in page
    assert '"/api/speedtests"' not in page
    assert '"/api/speedtest/run"' not in page

    summary = client.get("/api/internet/summary?range=day").json()
    assert summary["timezone"] == "Europe/London"
    assert summary["config"]["gateway_label"] == "UniFi gateway"
    assert summary["config"]["modem_label"] == "Virgin hub"
    assert summary["config"]["speedtest_enabled"] is True

    r = client.post("/api/internet/speedtest/run")
    assert r.status_code == 202
