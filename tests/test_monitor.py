import asyncio
import socket
import struct
import time
from datetime import datetime, timezone

import pytest

from internet_monitor import monitor


# --------------------------------------------------------------------------
# config loading


def test_load_settings_defaults():
    cfg = monitor.load_settings()
    assert cfg["enabled"] is True
    assert cfg["interval"] == 10
    assert cfg["timeout"] == 2.0
    assert cfg["slow_ms"] == 150.0
    assert cfg["timezone"] == "UTC"
    assert cfg["gateway"] is None
    assert cfg["gateway_label"] == "Gateway"
    assert cfg["hub"] is None
    assert cfg["modem_label"] == "Modem"
    assert len(cfg["targets"]) == 4


def test_load_settings_yaml_and_env_precedence(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yml"
    cfg_file.write_text(
        """
interval: 15
timeout: 3.0
slow_ms: 200
timezone: Europe/London
gateway: 192.168.1.1
gateway_label: Router
modem: 192.168.100.1
modem_label: Cable Modem
targets:
  - {name: Cloudflare, host: 1.1.1.1, port: 443, tls_name: one.one.one.one}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))

    cfg = monitor.load_settings()
    assert cfg["interval"] == 15
    assert cfg["timeout"] == 3.0
    assert cfg["slow_ms"] == 200.0
    assert cfg["timezone"] == "Europe/London"
    assert cfg["gateway"] == "192.168.1.1"
    assert cfg["gateway_label"] == "Router"
    assert cfg["hub"] == "192.168.100.1"
    assert cfg["modem_label"] == "Cable Modem"
    assert len(cfg["targets"]) == 1

    # Env vars override YAML values cleanly.
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setenv("GATEWAY_HOST", "10.0.0.1")
    monkeypatch.setenv("MODEM_LABEL", "ONT")
    monkeypatch.setenv("INTERVAL", "20")
    monkeypatch.setenv("ENABLED", "false")

    cfg2 = monitor.load_settings()
    assert cfg2["timezone"] == "America/New_York"
    assert cfg2["gateway"] == "10.0.0.1"
    assert cfg2["modem_label"] == "ONT"
    assert cfg2["interval"] == 20
    assert cfg2["enabled"] is False
    # Targets still come from YAML.
    assert len(cfg2["targets"]) == 1


def test_load_settings_supports_nested_internet_block(tmp_path, monkeypatch):
    cfg_file = tmp_path / "services.yml"
    cfg_file.write_text(
        """
internet:
  interval: 12
  gateway: 192.168.2.1
  hub: 192.168.100.1
  hub_label: ISP Hub
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))

    cfg = monitor.load_settings()
    assert cfg["interval"] == 12
    assert cfg["gateway"] == "192.168.2.1"
    assert cfg["hub"] == "192.168.100.1"
    assert cfg["modem_label"] == "ISP Hub"


def test_load_settings_bad_values_fall_back_and_clamp(monkeypatch):
    monkeypatch.setenv("INTERVAL", "2")      # below min 5 -> clamped to 5
    monkeypatch.setenv("TIMEOUT", "99")      # clamped to (5*0.8 - 1)/2 = 1.5
    monkeypatch.setenv("SLOW_MS", "nope")    # invalid -> default 150.0
    monkeypatch.setenv("TZ", "Mars/Olympus") # unknown -> UTC

    cfg = monitor.load_settings()
    assert cfg["interval"] == 5
    assert cfg["timeout"] == pytest.approx(1.5)
    assert cfg["slow_ms"] == 150.0
    assert cfg["timezone"] == "UTC"


# --------------------------------------------------------------------------
# DNS A-record verification


def _build_dns_reply(ips: list[str], rcode: int = 0) -> bytes:
    header = struct.pack(">HHHHHH", 0x1234, 0x8180 | rcode, 1, len(ips), 0, 0)
    qname = b"\x03www\x06google\x03com\x00"
    question = qname + struct.pack(">HH", 1, 1)
    answers = b""
    for ip in ips:
        # Compression pointer 0xC00C points back to qname at offset 12.
        answers += (
            b"\xc0\x0c"
            + struct.pack(">HHIH", 1, 1, 60, 4)
            + socket.inet_aton(ip)
        )
    return header + question + answers


def test_public_a_records_filters_private_and_loopback():
    private_reply = _build_dns_reply(["192.168.100.1", "10.0.0.1", "127.0.0.1"])
    assert monitor._public_a_records(private_reply) == []

    mixed_reply = _build_dns_reply(["192.168.100.1", "142.250.180.4"])
    assert monitor._public_a_records(mixed_reply) == ["142.250.180.4"]


# --------------------------------------------------------------------------
# probe_once state classification & 2nd-round confirmation


def _sample_cfg(**overrides):
    cfg = monitor.load_settings()
    cfg = dict(cfg)
    cfg.update(overrides)
    return cfg


def test_probe_once_up_and_degraded_states(monkeypatch):
    cfg = _sample_cfg(slow_ms=100.0)

    async def fake_round_up(_cfg):
        return [12.0, 14.0, 16.0, 18.0], True, True

    monkeypatch.setattr(monitor, "_round", fake_round_up)
    s = asyncio.run(monitor.probe_once(cfg, ts=1000.0))
    assert s["state"] == "up"
    assert s["ok_count"] == 4 and s["total"] == 4
    assert s["latency_ms"] == 15.0 and s["max_ms"] == 18.0

    # High median latency -> degraded.
    async def fake_round_slow(_cfg):
        return [120.0, 130.0, 140.0, 150.0], True, True

    monkeypatch.setattr(monitor, "_round", fake_round_slow)
    s = asyncio.run(monitor.probe_once(cfg, ts=1010.0))
    assert s["state"] == "degraded"

    # Partial target loss -> degraded.
    async def fake_round_partial(_cfg):
        return [10.0, None, 12.0, 14.0], True, True

    monkeypatch.setattr(monitor, "_round", fake_round_partial)
    s = asyncio.run(monitor.probe_once(cfg, ts=1020.0))
    assert s["state"] == "degraded"
    assert s["ok_count"] == 3 and s["total"] == 4


def test_probe_once_confirmation_retry_and_lan_vs_isp(monkeypatch):
    async def no_sleep(_s):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    cfg = _sample_cfg(gateway="192.168.1.1", hub="192.168.100.1")

    # Transient single-round drop -> recovered on 2nd round, NOT down.
    rounds = iter([
        ([None, None, None, None], True, True),
        ([11.0, 12.0, 13.0, 14.0], True, True),
    ])

    async def fake_round(_cfg):
        return next(rounds)

    monkeypatch.setattr(monitor, "_round", fake_round)
    s = asyncio.run(monitor.probe_once(cfg, ts=2000.0))
    assert s["state"] == "up"

    # Both rounds fail, gateway up -> ISP down.
    rounds = iter([
        ([None, None, None, None], True, False),
        ([None, None, None, None], False, False),  # gateway ok in round 1 proves LAN up
    ])
    s = asyncio.run(monitor.probe_once(cfg, ts=2010.0))
    assert s["state"] == "down"
    assert s["gateway_ok"] is True
    assert s["hub_ok"] is False

    # Both rounds fail AND gateway fails both -> lan_down.
    rounds = iter([
        ([None, None, None, None], False, False),
        ([None, None, None, None], False, False),
    ])
    s = asyncio.run(monitor.probe_once(cfg, ts=2020.0))
    assert s["state"] == "lan_down"

    # No gateway configured -> all targets failing is ISP down.
    cfg_no_gw = _sample_cfg(gateway=None, hub=None)
    rounds = iter([
        ([None, None, None, None], None, None),
        ([None, None, None, None], None, None),
    ])
    s = asyncio.run(monitor.probe_once(cfg_no_gw, ts=2030.0))
    assert s["state"] == "down"
    assert s["gateway_ok"] is None and s["hub_ok"] is None


# --------------------------------------------------------------------------
# storage, outages, gaps, and rollups


def _mk_sample(ts: float, state: str, *, gw=True, hub=True, ok=4, total=4,
               lat=15.0, mx=20.0):
    if state in ("down", "lan_down"):
        ok, lat, mx = 0, None, None
    return {
        "ts": ts, "state": state, "gateway_ok": gw, "hub_ok": hub,
        "ok_count": ok, "total": total, "latency_ms": lat, "max_ms": mx,
        "targets": {"Cloudflare": lat},
    }


def test_store_outages_gaps_and_summary():
    base = 1_760_000_040.0  # exact multiple of 60
    store = monitor.Store()
    try:
        # 2 up samples
        store.record(_mk_sample(base + 0, "up", lat=10.0, mx=15.0), 10)
        store.record(_mk_sample(base + 10, "up", lat=20.0, mx=30.0), 10)
        # 2 ISP-down samples (modem drops on the 2nd)
        store.record(_mk_sample(base + 20, "down", gw=True, hub=True), 10)
        store.record(_mk_sample(base + 30, "down", gw=True, hub=False), 10)
        # Recover
        store.record(_mk_sample(base + 40, "up", lat=12.0, mx=18.0), 10)
        # LAN outage -> transitions directly to ISP outage -> recovers
        store.record(_mk_sample(base + 50, "lan_down", gw=False, hub=False), 10)
        store.record(_mk_sample(base + 60, "down", gw=True, hub=True), 10)
        store.record(_mk_sample(base + 70, "up", lat=14.0, mx=19.0), 10)
        # Monitor gap: jump forward 120s (> 2.5 * 10s)
        store.record(_mk_sample(base + 190, "up", lat=11.0, mx=16.0), 10)
    finally:
        store.close()

    outs = monitor.outages(base, base + 300)
    # Returned newest-first: ISP (60->70), LAN (50->60), ISP (20->40).
    assert len(outs) == 3
    assert outs[0]["kind"] == "isp" and outs[0]["duration_s"] == 10.0
    assert outs[0]["hub_down"] is False
    assert outs[1]["kind"] == "lan" and outs[1]["duration_s"] == 10.0
    assert outs[2]["kind"] == "isp" and outs[2]["duration_s"] == 20.0
    assert outs[2]["hub_down"] is True

    g = monitor.gaps(base, base + 300)
    assert len(g) == 1
    assert g[0]["start"] == base + 80
    assert g[0]["end"] == base + 190

    s = monitor.summary(base, base + 200)
    assert s["outages"] == 2
    assert s["lan_outages"] == 1
    assert s["downtime_s"] == 30.0
    assert s["longest_s"] == 20.0
    # 5 up (50s) + 3 down (30s) = 80s ISP time (10s lan_down excluded) -> 62.5%
    assert s["uptime_pct"] == pytest.approx(62.5)
    # Packet loss excludes lan_down: 5 up (20/20) + 3 down (0/12) => 12/32 = 37.5%
    assert s["loss_pct"] == pytest.approx(37.5)
    assert s["latency_max_ms"] == 30.0
    assert s["coverage_pct"] <= 100.0

    # Right after the very first sample, coverage_pct must stay capped at 100%.
    s_short = monitor.summary(base, base + 0.5)
    assert s_short["coverage_pct"] == 100.0


def test_store_closes_dangling_outage_on_restart():
    base = 1_760_001_000.0
    s1 = monitor.Store()
    s1.record(_mk_sample(base, "down", gw=True, hub=True), 15)
    s1.record(_mk_sample(base + 15, "down", gw=True, hub=True), 15)
    s1.close()

    # Opening a new Store simulates restart after monitor stopped mid-outage.
    s2 = monitor.Store()
    s2.close()

    outs = monitor.outages(base - 10, base + 500)
    assert len(outs) == 1
    assert outs[0]["ongoing"] is False
    assert outs[0]["truncated"] is True
    # Closed at last_seen_ts + last_interval (15s), not at current wall clock.
    assert outs[0]["end"] == base + 30


def test_series_and_patterns_with_fractional_hour_timezone(monkeypatch):
    # Asia/Kolkata is UTC+05:30: 2026-06-15 18:30:00Z is 2026-06-16 00:00:00 IST.
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    t_midnight_ist = datetime(2026, 6, 15, 18, 30, tzinfo=timezone.utc).timestamp()

    store = monitor.Store()
    try:
        # 18:15 UTC = 23:45 IST on 2026-06-15 (Monday)
        store.record(_mk_sample(t_midnight_ist - 900, "down", gw=True, hub=True), 10)
        # 18:30 UTC = 00:00 IST on 2026-06-16 (Tuesday)
        store.record(_mk_sample(t_midnight_ist, "up"), 10)
    finally:
        store.close()

    pat = monitor.patterns(t_midnight_ist - 3600, t_midnight_ist + 3600)
    by_day = {d["date"]: d for d in pat["daily"]}
    assert "2026-06-15" in by_day and by_day["2026-06-15"]["down"] == 10.0
    assert "2026-06-16" in by_day and by_day["2026-06-16"]["down"] == 0.0
    # Monday (weekday 0) hour 23 should hold the 10s downtime.
    assert pat["heatmap_down_s"][0][23] == 10.0

    # Daily series bucket (300 days -> 86400s bucket) should split at local IST midnight.
    ser = monitor.series(t_midnight_ist - 300 * 86400, t_midnight_ist + 86400)
    assert ser["bucket_s"] == 86400
    assert len(ser["points"]) == 2
    assert ser["points"][0]["down"] == 10.0
    assert ser["points"][1]["up"] == 10.0


def test_resolve_range_presets_and_dates():
    now = time.time()
    f, t = monitor.resolve_range("hour", None, None)
    assert pytest.approx(t - f, abs=2) == 3600
    assert abs(t - now) < 2

    f, t = monitor.resolve_range(None, "2026-01-01", "2026-01-02")
    assert t - f == 2 * 86400

    with pytest.raises(ValueError):
        monitor.resolve_range(None, "not-a-date", None)
