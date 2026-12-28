from datetime import datetime, timezone

import pytest

from internet_monitor import monitor, speedtest


def test_speedtest_config_defaults_and_overrides(tmp_path, monkeypatch):
    # Opt-in: disabled by default, default time 06:00.
    cfg = monitor.load_settings()
    assert cfg["speedtest_enabled"] is False
    assert cfg["speedtest_times"] == ["06:00"]

    # YAML nested speedtest block.
    cfg_file = tmp_path / "config.yml"
    cfg_file.write_text(
        """
speedtest:
  enabled: true
  times: ["20:00", "6:00", "bad", "25:99"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    cfg2 = monitor.load_settings()
    assert cfg2["speedtest_enabled"] is True
    assert cfg2["speedtest_times"] == ["06:00", "20:00"]

    # Env vars override YAML.
    monkeypatch.setenv("SPEEDTEST_ENABLED", "false")
    monkeypatch.setenv("SPEEDTEST_TIME", "04:30, 18:15, 04:30")
    cfg3 = monitor.load_settings()
    assert cfg3["speedtest_enabled"] is False
    assert cfg3["speedtest_times"] == ["04:30", "18:15"]


def test_run_speedtest_success_and_error_handling():
    res = speedtest.run_speedtest(
        trigger="manual",
        ts=1_760_000_000.0,
        _latency_fn=lambda host, timeout: (14.2, None),
        _download_fn=lambda host, timeout: (885.4, "LHR"),
        _upload_fn=lambda host, timeout: (98.7, "LHR"),
    )
    assert res == {
        "ts": 1_760_000_000.0,
        "download_mbps": 885.4,
        "upload_mbps": 98.7,
        "latency_ms": 14.2,
        "server": "Cloudflare (LHR)",
        "trigger": "manual",
        "ok": True,
        "error": None,
    }

    def boom(host, timeout):
        raise TimeoutError("timed out")

    err = speedtest.run_speedtest(
        trigger="scheduled",
        ts=1_760_000_010.0,
        _latency_fn=boom,
    )
    assert err["ok"] is False
    assert err["download_mbps"] is None
    assert "timed out" in err["error"]


def test_extract_colo():
    assert speedtest._extract_colo({"cf-meta-colo": "lhr"}) == "LHR"
    assert speedtest._extract_colo({"cf-ray": "987654321-MAN"}) == "MAN"
    assert speedtest._extract_colo({}) is None


def test_store_speedtest_and_suppress_gap():
    base = 1_760_000_000.0
    store = monitor.Store()
    try:
        store.record({
            "ts": base, "state": "up", "gateway_ok": True, "hub_ok": True,
            "ok_count": 4, "total": 4, "latency_ms": 12.0, "max_ms": 15.0,
            "targets": {},
        }, 5)
        store.record_speedtest({
            "ts": base + 5,
            "download_mbps": 512.5,
            "upload_mbps": 52.3,
            "latency_ms": 13.1,
            "server": "Cloudflare (LHR)",
            "trigger": "scheduled",
            "ok": True,
            "error": None,
        })
        # Next probe arrives 20s later (> 2.5 * 5s) with suppress_gap=True -> no gap.
        store.record({
            "ts": base + 20, "state": "up", "gateway_ok": True, "hub_ok": True,
            "ok_count": 4, "total": 4, "latency_ms": 11.0, "max_ms": 14.0,
            "targets": {},
        }, 5, suppress_gap=True)
        assert store.recent_scheduled_speedtest_ts() == base + 5
    finally:
        store.close()

    assert monitor.gaps(base, base + 100) == []
    sp = monitor.speedtests(base, base + 100)
    assert len(sp["results"]) == 1
    assert sp["latest"]["download_mbps"] == 512.5
    assert sp["latest"]["server"] == "Cloudflare (LHR)"


def test_collector_schedule_and_cooldown(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    monkeypatch.setenv("SPEEDTEST_ENABLED", "true")
    monkeypatch.setenv("SPEEDTEST_TIME", "06:00")
    cfg = monitor.load_settings()

    # 2026-07-10 05:00:10 UTC == 06:00:10 BST (Europe/London)
    t_6am = datetime(2026, 7, 10, 5, 0, 10, tzinfo=timezone.utc).timestamp()
    t_559 = t_6am - 60

    c = monitor.Collector()
    assert c._due_schedule_slot(cfg, t_559) is None
    slot = c._due_schedule_slot(cfg, t_6am)
    assert slot == ("2026-07-10", "06:00")
    c._ran_slots.add(slot)
    # Same minute doesn't fire twice.
    assert c._due_schedule_slot(cfg, t_6am + 20) is None

    # Next day prunes yesterday's slot and fires again.
    t_next = t_6am + 86400
    assert c._due_schedule_slot(cfg, t_next) == ("2026-07-11", "06:00")

    # Manual trigger respects running & cooldown guards.
    status, rem = c.trigger_speedtest()
    assert status == "started" and rem == 0
    assert c.trigger_speedtest() == ("running", 0)
    c._manual_requested = False
    status2, rem2 = c.trigger_speedtest()
    assert status2 == "cooldown" and rem2 > 0
