"""
Internet connection monitor: probes the line on a steady interval, keeps every
result in SQLite forever, and answers the questions the dashboard (and a
complaint to your ISP) needs: how much of the time was it down, when, and for
how long.

Each tick probes up to three layers at once, so a dead home network is never
blamed on the ISP:

    gateway   (optional) your local router/gateway on the LAN
    modem     (optional) your ISP modem/hub/ONT (e.g. 192.168.100.1)
    targets   public anycast hosts (Cloudflare, Google, Quad9) plus a DNS
              lookup — "can we get out at all"

Internet targets must prove they reached the real service, not just
"something answered": a TLS handshake whose certificate is verified for the
target's name, and a DNS reply carrying a public IPv4 A record. That matters
because some cable modems/routers, when the WAN line is down, answer or reject
traffic themselves or return a private IP on DNS; a bare TCP connect or any DNS
reply would read as online. The latency figure is the TCP connect time (one
round trip). The optional local gateway and modem are only checked for being
alive, where a TCP refusal does count.

Per-tick state:

    up        every target answered, latency under `slow_ms`
    degraded  some targets failed, or latency over `slow_ms`
    down      no target answered (and gateway answered, if configured) — ISP
    lan_down  no target AND no gateway — home network; not counted against ISP

Every "down" is confirmed by an immediate second round so one lost handshake
does not become an outage.

Storage (all times are unix seconds UTC; the page shows local time):

    samples        one row per tick, kept forever (~150 MB a year at 10s)
    minutes        per-minute rollup maintained as samples land, so a year of
                   history charts as fast as an hour
    outages        one row per incident, opened and closed live
    monitor_gaps   periods the monitor itself wasn't running (server off,
                   container restarting). Reported as "no data", never as up
                   or down — an honest report doesn't count a power cut at
                   home as the ISP's fault, or as uptime either.

Config comes from defaults, overridden by an optional YAML file (`CONFIG_PATH`,
default `/app/config.yml`), overridden by environment variables (`TZ`,
`GATEWAY_HOST`, `MODEM_HOST`, `INTERVAL`, `TIMEOUT`, `SLOW_MS`, etc.).
The collector runs inside the web process, so uvicorn must stay at one worker
or every worker would probe and write its own copy.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import random
import socket
import sqlite3
import ssl
import statistics
import struct
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import certifi
import yaml

from . import speedtest

log = logging.getLogger("internet-monitor")

DB_PATH = Path(os.getenv("INTERNET_DB", "/app/data/internet.db"))
DEFAULT_CONFIG_PATH = "/app/config.yml"
SPEEDTEST_COOLDOWN_S = 300

DEFAULT_TARGETS = [
    {"name": "Cloudflare", "host": "1.1.1.1", "port": 443, "tls_name": "one.one.one.one"},
    {"name": "Google", "host": "8.8.8.8", "port": 443, "tls_name": "dns.google"},
    {"name": "Quad9", "host": "9.9.9.9", "port": 443, "tls_name": "dns.quad9.net"},
    {"name": "DNS lookup", "kind": "dns", "host": "1.1.1.1",
     "query": "www.google.com"},
]

DEFAULTS = {
    "enabled": True,
    "interval": 10,
    "timeout": 2.0,
    "slow_ms": 150.0,
    "timezone": "UTC",
    "gateway": None,
    "gateway_label": "Gateway",
    "hub": None,
    "modem_label": "Modem",
    "targets": DEFAULT_TARGETS,
    "speedtest_enabled": False,
    "speedtest_times": ["06:00"],
}

STATES = ("up", "degraded", "down", "lan_down")

_ENV_KEYS = (
    "CONFIG_PATH",
    "ENABLED",
    "INTERVAL",
    "TIMEOUT",
    "SLOW_MS",
    "TIMEZONE",
    "TZ",
    "GATEWAY_HOST",
    "GATEWAY_LABEL",
    "MODEM_HOST",
    "MODEM_LABEL",
    "HUB_HOST",
    "HUB_LABEL",
    "SPEEDTEST_ENABLED",
    "SPEEDTEST_TIME",
)


# --------------------------------------------------------------------------
# config


_settings_cache: tuple[object, dict] | None = None


def _default_config_path() -> Path | None:
    raw = os.getenv("CONFIG_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_file() else None
    p = Path(DEFAULT_CONFIG_PATH)
    return p if p.is_file() else None


_config_path_fn: Callable[[], Path | None] = _default_config_path


def set_config_path_fn(fn: Callable[[], Path | None] | None):
    """Override how the config file is located (used when embedded in a host app)."""
    global _config_path_fn, _settings_cache
    _config_path_fn = fn or _default_config_path
    _settings_cache = None


def _config_path() -> Path | None:
    return _config_path_fn()


def _number(cfg: dict, key: str, cast):
    try:
        return cast(cfg[key])
    except (TypeError, ValueError):
        log.warning("%s = %r is not a number; using %r",
                    key, cfg[key], DEFAULTS[key])
        return cast(DEFAULTS[key])


def _parse_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _env_str(*names: str) -> str | None:
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip():
            return val.strip()
    return None


def _parse_times(raw) -> list[str]:
    """Parse one or more HH:MM local run times (string or list)."""
    if isinstance(raw, str):
        items = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(p).strip() for p in raw if str(p).strip()]
    else:
        items = []
    out: list[str] = []
    for item in items:
        parts = item.split(":")
        if len(parts) != 2:
            log.warning("speedtest_time entry %r is not HH:MM; ignoring", item)
            continue
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            log.warning("speedtest_time entry %r is not HH:MM; ignoring", item)
            continue
        if 0 <= h <= 23 and 0 <= m <= 59:
            out.append(f"{h:02d}:{m:02d}")
        else:
            log.warning("speedtest_time entry %r is out of range; ignoring", item)
    return sorted(set(out)) if out else list(DEFAULTS["speedtest_times"])


def _apply_yaml_block(cfg: dict, block: dict):
    # Accept both `modem` (preferred) and `hub` (legacy / Bot-Dashboard alias).
    for k, v in block.items():
        if v is None:
            continue
        if k == "modem":
            cfg["hub"] = str(v).strip() or None
        elif k == "hub_label":
            cfg["modem_label"] = str(v).strip() or DEFAULTS["modem_label"]
        elif k == "speedtest_time":
            cfg["speedtest_times"] = v
        elif k == "speedtest" and isinstance(v, dict):
            if v.get("enabled") is not None:
                cfg["speedtest_enabled"] = v["enabled"]
            if v.get("times") is not None:
                cfg["speedtest_times"] = v["times"]
            elif v.get("time") is not None:
                cfg["speedtest_times"] = v["time"]
        else:
            cfg[k] = v
    if block.get("modem") is not None:
        cfg["hub"] = str(block["modem"]).strip() or None
    if block.get("modem_label") is not None:
        cfg["modem_label"] = str(block["modem_label"]).strip() or DEFAULTS["modem_label"]


def load_settings() -> dict:
    """Defaults -> optional config.yml -> environment variables.

    Never raises: a typo in config or env falls back to the default for that
    key (with a warning) rather than stopping the monitor. Re-parsed only when
    the config file or relevant env vars change.
    """
    global _settings_cache
    path = _config_path()
    try:
        mtime = path.stat().st_mtime_ns if path else None
    except OSError:
        mtime = None
    env_sig = tuple(os.getenv(k) for k in _ENV_KEYS)
    key = (path, mtime, env_sig)
    if _settings_cache is not None and _settings_cache[0] == key:
        return _settings_cache[1]

    cfg = dict(DEFAULTS)
    if path is not None:
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            log.warning("Could not read %s: %s", path, exc)
            doc = {}
        if isinstance(doc, dict):
            # Support either top-level keys or an `internet:` nested block.
            block = doc.get("internet") if isinstance(doc.get("internet"), dict) else doc
            _apply_yaml_block(cfg, block)

    # Environment variables override YAML so Docker users need no config file.
    if (v := _env_str("ENABLED")) is not None:
        cfg["enabled"] = _parse_bool(v, True)
    if (v := _env_str("INTERVAL")) is not None:
        cfg["interval"] = v
    if (v := _env_str("TIMEOUT")) is not None:
        cfg["timeout"] = v
    if (v := _env_str("SLOW_MS")) is not None:
        cfg["slow_ms"] = v
    if (v := _env_str("TIMEZONE", "TZ")) is not None:
        cfg["timezone"] = v
    if (v := _env_str("GATEWAY_HOST")) is not None:
        cfg["gateway"] = v
    if (v := _env_str("GATEWAY_LABEL")) is not None:
        cfg["gateway_label"] = v
    if (v := _env_str("MODEM_HOST", "HUB_HOST")) is not None:
        cfg["hub"] = v
    if (v := _env_str("MODEM_LABEL", "HUB_LABEL")) is not None:
        cfg["modem_label"] = v
    if (v := _env_str("SPEEDTEST_ENABLED")) is not None:
        cfg["speedtest_enabled"] = _parse_bool(v, False)
    if (v := _env_str("SPEEDTEST_TIME")) is not None:
        cfg["speedtest_times"] = v

    cfg["enabled"] = _parse_bool(cfg["enabled"], True)
    cfg["speedtest_enabled"] = _parse_bool(cfg["speedtest_enabled"], False)
    cfg["speedtest_times"] = _parse_times(cfg["speedtest_times"])
    cfg["interval"] = max(5, _number(cfg, "interval", int))
    # A confirmed-down tick takes two rounds plus a 1s pause; it must finish
    # well inside the interval or ticks get skipped and downtime under-counted.
    ceiling = (cfg["interval"] * 0.8 - 1) / 2
    cfg["timeout"] = min(max(0.5, _number(cfg, "timeout", float)), ceiling)
    cfg["slow_ms"] = _number(cfg, "slow_ms", float)
    cfg["gateway"] = str(cfg["gateway"]).strip() if cfg.get("gateway") else None
    cfg["hub"] = str(cfg["hub"]).strip() if cfg.get("hub") else None
    cfg["gateway_label"] = str(cfg.get("gateway_label") or DEFAULTS["gateway_label"]).strip()
    cfg["modem_label"] = str(cfg.get("modem_label") or DEFAULTS["modem_label"]).strip()

    if not isinstance(cfg["targets"], list) or not cfg["targets"] or not all(
            isinstance(t, dict) and t.get("host") for t in cfg["targets"]):
        cfg["targets"] = DEFAULT_TARGETS

    try:
        cfg["zone"] = ZoneInfo(str(cfg["timezone"]))
    except Exception:
        log.warning("timezone = %r is unknown; using UTC", cfg["timezone"])
        cfg["timezone"], cfg["zone"] = "UTC", ZoneInfo("UTC")

    _settings_cache = (key, cfg)
    return cfg


def tz() -> ZoneInfo:
    return load_settings()["zone"]


def _has_fractional_hour_offset(zone: ZoneInfo) -> bool:
    """True for zones like Asia/Kolkata (+05:30) or Asia/Kathmandu (+05:45)."""
    for month in (1, 7):
        off = datetime(2026, month, 1, tzinfo=zone).utcoffset()
        if off is not None and int(off.total_seconds()) % 3600 != 0:
            return True
    return False


# --------------------------------------------------------------------------
# probes — each returns the round trip in ms, or None if nothing answered


async def tcp_probe(host: str, port: int, timeout: float) -> float | None:
    """Is a local box alive? A refusal counts: only the box itself sends it."""
    started = time.perf_counter()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout)
    except ConnectionRefusedError:
        return round((time.perf_counter() - started) * 1000, 1)
    except (OSError, asyncio.TimeoutError):
        return None
    ms = round((time.perf_counter() - started) * 1000, 1)
    await _close(writer)
    return ms


async def _close(writer: asyncio.StreamWriter):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        pass


_tls_context: ssl.SSLContext | None = None


def tls_context() -> ssl.SSLContext:
    global _tls_context
    if _tls_context is None:
        _tls_context = ssl.create_default_context(cafile=certifi.where())
    return _tls_context


async def tls_probe(host: str, port: int, name: str,
                    timeout: float) -> float | None:
    """Connect, then complete a TLS handshake verified for `name`.

    Only the real service holds that certificate, so anything in the way
    (a modem with no line, a captive portal) fails here even if it accepted or
    refused the connection. Returns the TCP connect time; nothing but the
    handshake is sent.
    """
    started = time.perf_counter()

    async def attempt():
        _, writer = await asyncio.open_connection(host, port)
        connect_ms = round((time.perf_counter() - started) * 1000, 1)
        try:
            await writer.start_tls(tls_context(), server_hostname=name)
        finally:
            await _close(writer)
        return connect_ms

    try:
        return await asyncio.wait_for(attempt(), timeout)
    except (OSError, ssl.SSLError, asyncio.TimeoutError):
        # ConnectionRefusedError is an OSError: from a public anycast host
        # on 443 a refusal means something else answered in its place.
        return None


def _skip_name(data: bytes, i: int) -> int:
    while True:
        n = data[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:      # compression pointer ends the name
            return i + 2
        i += n + 1


def _public_a_records(data: bytes) -> list[str]:
    """Public IPv4 addresses in a DNS response's answer section."""
    qd, an = struct.unpack(">HH", data[4:8])
    i = 12
    for _ in range(qd):
        i = _skip_name(data, i) + 4
    found = []
    for _ in range(an):
        i = _skip_name(data, i)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[i:i + 10])
        i += 10
        if rtype == 1 and rdlen == 4:
            ip = ipaddress.ip_address(data[i:i + 4])
            if ip.is_global:
                found.append(str(ip))
        i += rdlen
    return found


async def dns_probe(server: str, name: str, timeout: float) -> float | None:
    """One UDP A-record query, which must come back with a public address.

    "Any reply" isn't enough: a box intercepting DNS while the line is down
    answers with an error, or with its own private address.
    """
    qid = random.randrange(65536)
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".") if p)
    packet = (struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
              + qname + b"\0" + struct.pack(">HH", 1, 1))
    loop = asyncio.get_running_loop()
    answered: asyncio.Future = loop.create_future()

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            if (len(data) >= 12 and struct.unpack(">H", data[:2])[0] == qid
                    and not answered.done()):
                answered.set_result(data)

        def error_received(self, exc):
            if not answered.done():
                answered.set_exception(exc)

    started = time.perf_counter()
    transport = None
    try:
        transport, _ = await loop.create_datagram_endpoint(
            Proto, remote_addr=(server, 53), family=socket.AF_INET)
        transport.sendto(packet)
        data = await asyncio.wait_for(answered, timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        if transport is not None:
            transport.close()
    ms = round((time.perf_counter() - started) * 1000, 1)
    try:
        ok = data[3] & 0x0F == 0 and bool(_public_a_records(data))
    except (IndexError, struct.error, ValueError):
        ok = False                  # truncated or garbled: not a real answer
    return ms if ok else None


async def probe_target(t: dict, timeout: float) -> float | None:
    host = str(t["host"])
    if t.get("kind") == "dns":
        return await dns_probe(host, str(t.get("query", "www.google.com")), timeout)
    return await tls_probe(host, int(t.get("port", 443)),
                           str(t.get("tls_name") or host), timeout)


async def probe_device(host: str | None, ports: tuple[int, ...],
                       timeout: float) -> bool | None:
    """Is a local box answering on any of a few ports? None = not configured.

    Several ports so a firewall rule closing one doesn't read as the box
    being down.
    """
    if not host:
        return None
    results = await asyncio.gather(*(tcp_probe(host, p, timeout) for p in ports))
    return any(r is not None for r in results)


async def _round(cfg: dict) -> tuple[list, bool | None, bool | None]:
    t = cfg["timeout"]
    targets, gw, hub = await asyncio.gather(
        asyncio.gather(*(probe_target(x, t) for x in cfg["targets"])),
        probe_device(cfg.get("gateway"), (443, 80, 53), t),
        probe_device(cfg.get("hub"), (80, 443), t),
    )
    return list(targets), gw, hub


async def probe_once(cfg: dict, ts: float | None = None) -> dict:
    ts = time.time() if ts is None else ts
    lat, gw, hub = await _round(cfg)
    if all(x is None for x in lat):
        # Confirm before calling it an outage: one lost handshake isn't one.
        await asyncio.sleep(1)
        lat2, gw2, hub2 = await _round(cfg)
        if any(x is not None for x in lat2):
            lat, gw, hub = lat2, gw2, hub2
        else:
            # Answering in either round proves the box is up — a gateway that
            # was fine a second ago shouldn't turn this into a LAN fault.
            gw = None if gw is None else (gw or gw2)
            hub = None if hub is None else (hub or hub2)

    ok = [x for x in lat if x is not None]
    median = round(statistics.median(ok), 1) if ok else None
    if not ok:
        state = "lan_down" if gw is False else "down"
    elif len(ok) < len(lat) or (median is not None and median > cfg["slow_ms"]):
        state = "degraded"
    else:
        state = "up"
    return {
        "ts": ts, "state": state, "gateway_ok": gw, "hub_ok": hub,
        "ok_count": len(ok), "total": len(lat), "latency_ms": median,
        "max_ms": max(ok) if ok else None,
        "targets": {str(t.get("name", t["host"])): v
                    for t, v in zip(cfg["targets"], lat)},
    }


# --------------------------------------------------------------------------
# storage


SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY,
    state TEXT NOT NULL,
    interval_s INTEGER NOT NULL,
    gateway_ok INTEGER,
    hub_ok INTEGER,
    ok_count INTEGER NOT NULL,
    total INTEGER NOT NULL,
    latency_ms REAL,
    max_ms REAL,
    targets TEXT
);
CREATE TABLE IF NOT EXISTS minutes (
    ts INTEGER PRIMARY KEY,
    up_s REAL NOT NULL DEFAULT 0,
    degraded_s REAL NOT NULL DEFAULT 0,
    down_s REAL NOT NULL DEFAULT 0,
    lan_s REAL NOT NULL DEFAULT 0,
    lat_sum REAL NOT NULL DEFAULT 0,
    lat_n INTEGER NOT NULL DEFAULT 0,
    lat_max REAL,
    probes INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- 'isp' or 'lan'
    start_ts REAL NOT NULL,
    end_ts REAL,                     -- NULL while ongoing
    last_seen_ts REAL NOT NULL,      -- last failing sample
    hub_down INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0  -- monitor stopped mid-outage
);
CREATE INDEX IF NOT EXISTS outages_start ON outages(start_ts);
CREATE TABLE IF NOT EXISTS monitor_gaps (
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS gaps_start ON monitor_gaps(start_ts);
CREATE TABLE IF NOT EXISTS speedtests (
    ts REAL PRIMARY KEY,
    download_mbps REAL,
    upload_mbps REAL,
    latency_ms REAL,
    server TEXT,
    trigger TEXT NOT NULL DEFAULT 'scheduled',
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT
);
CREATE INDEX IF NOT EXISTS speedtests_ts ON speedtests(ts);
"""


def connect(shared: bool = False) -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # The collector's writer is used from whichever to_thread worker is free,
    # one call at a time; readers stay on the thread that opened them.
    db = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=not shared)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


_schema_ready_path: Path | None = None


@contextmanager
def reader():
    """A short-lived read connection, closed on exit."""
    global _schema_ready_path
    db = connect()
    try:
        if _schema_ready_path != DB_PATH:
            # The page can be opened before the collector's first write.
            db.executescript(SCHEMA)
            _schema_ready_path = DB_PATH
        yield db
    finally:
        db.close()


class Store:
    """The writer side. Only the collector holds one."""

    def __init__(self):
        self.db = connect(shared=True)
        self.db.executescript(SCHEMA)
        row = self.db.execute(
            "SELECT ts, interval_s FROM samples ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        self.last_ts: float | None = row["ts"] if row else None
        self.last_interval: int = row["interval_s"] if row else DEFAULTS["interval"]
        self._close_dangling()

    def close(self):
        self.db.close()

    def _close_dangling(self):
        """An outage still open at startup ended while we weren't watching.

        Close it at its last failing sample, flagged, rather than stretching
        it across however long the monitor was off.
        """
        rows = self.db.execute(
            "SELECT id, last_seen_ts FROM outages WHERE end_ts IS NULL").fetchall()
        for r in rows:
            self.db.execute(
                "UPDATE outages SET end_ts = ?, truncated = 1 WHERE id = ?",
                (r["last_seen_ts"] + self.last_interval, r["id"]))
        self.db.commit()

    def record(self, s: dict, interval: int, *, suppress_gap: bool = False):
        ts = s["ts"]
        db = self.db
        if self.last_ts is not None and not suppress_gap:
            # Judge against the longer of the old and new interval, so
            # changing it in config isn't mistaken for an outage of the
            # monitor.
            gap_start = self.last_ts + self.last_interval
            expected = max(interval, self.last_interval)
            if ts - self.last_ts > expected * 2.5 and gap_start < ts:
                db.execute("INSERT INTO monitor_gaps VALUES (?, ?)",
                           (gap_start, ts))
        self.last_ts, self.last_interval = ts, interval

        b = lambda v: None if v is None else int(v)  # noqa: E731
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, s["state"], interval, b(s["gateway_ok"]), b(s["hub_ok"]),
             s["ok_count"], s["total"], s["latency_ms"], s["max_ms"],
             _json(s["targets"])))

        col = {"up": "up_s", "degraded": "degraded_s",
               "down": "down_s", "lan_down": "lan_s"}[s["state"]]
        lat = s["latency_ms"]
        # Packet loss is an ISP figure: probes that failed because our own
        # gateway was down say nothing about the line.
        probes = 0 if s["state"] == "lan_down" else s["total"]
        failed = 0 if s["state"] == "lan_down" else s["total"] - s["ok_count"]
        db.execute(
            f"""INSERT INTO minutes (ts, {col}, lat_sum, lat_n, lat_max, probes, failed)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts) DO UPDATE SET
                  {col} = {col} + excluded.{col},
                  lat_sum = lat_sum + excluded.lat_sum,
                  lat_n = lat_n + excluded.lat_n,
                  lat_max = MAX(COALESCE(lat_max, 0), COALESCE(excluded.lat_max, 0)),
                  probes = probes + excluded.probes,
                  failed = failed + excluded.failed""",
            (int(ts // 60 * 60), interval, lat or 0, 1 if lat is not None else 0,
             s["max_ms"], probes, failed))

        self._track_outage(s)
        db.commit()

    def _track_outage(self, s: dict):
        db = self.db
        open_ = db.execute(
            "SELECT id, kind FROM outages WHERE end_ts IS NULL").fetchone()
        kind = {"down": "isp", "lan_down": "lan"}.get(s["state"])
        ts = s["ts"]
        if open_ and open_["kind"] != kind:
            # Recovered, or the cause changed (e.g. LAN back but line still
            # dead) — either way this incident ends here.
            db.execute("UPDATE outages SET end_ts = ? WHERE id = ?",
                       (ts, open_["id"]))
            open_ = None
        if kind is None:
            return
        hub_down = 1 if s["hub_ok"] is False else 0
        if open_:
            db.execute(
                "UPDATE outages SET last_seen_ts = ?, hub_down = MAX(hub_down, ?) "
                "WHERE id = ?", (ts, hub_down, open_["id"]))
        else:
            db.execute(
                "INSERT INTO outages (kind, start_ts, last_seen_ts, hub_down) "
                "VALUES (?, ?, ?, ?)", (kind, ts, ts, hub_down))

    def record_speedtest(self, r: dict):
        self.db.execute(
            """INSERT OR REPLACE INTO speedtests
               (ts, download_mbps, upload_mbps, latency_ms, server, trigger, ok, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                r["ts"],
                r["download_mbps"],
                r["upload_mbps"],
                r["latency_ms"],
                r["server"],
                r.get("trigger", "scheduled"),
                1 if r.get("ok") else 0,
                r.get("error"),
            ),
        )
        self.db.commit()

    def recent_scheduled_speedtest_ts(self) -> float | None:
        row = self.db.execute(
            "SELECT MAX(ts) FROM speedtests WHERE trigger = 'scheduled'"
        ).fetchone()
        return row[0] if row else None


def _json(v) -> str:
    return json.dumps(v, separators=(",", ":"))


# --------------------------------------------------------------------------
# collector loop


class Collector:
    def __init__(self):
        self.latest: dict | None = None
        self.task: asyncio.Task | None = None
        self.speedtest_running: bool = False
        self._wake: asyncio.Event | None = None
        self._manual_requested: bool = False
        self._last_manual_ts: float = 0.0
        self._ran_slots: set[tuple[str, str]] = set()
        self._pending_suppress_gap: bool = False

    def start(self):
        self._wake = asyncio.Event()
        self.task = asyncio.create_task(self._run(), name="internet-collector")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self._wake = None

    def cooldown_remaining(self, now: float | None = None) -> int:
        if self._last_manual_ts <= 0:
            return 0
        now = time.time() if now is None else now
        rem = SPEEDTEST_COOLDOWN_S - (now - self._last_manual_ts)
        return max(0, int(rem + 0.999))

    def trigger_speedtest(self) -> tuple[str, int]:
        """Request an immediate manual speed test.

        Returns `(status, retry_after_s)` where status is one of
        `"started"`, `"running"`, or `"cooldown"`.
        """
        if self.speedtest_running or self._manual_requested:
            return "running", 0
        rem = self.cooldown_remaining()
        if rem > 0:
            return "cooldown", rem
        self._manual_requested = True
        self._last_manual_ts = time.time()
        if self._wake is not None:
            self._wake.set()
        return "started", 0

    def _due_schedule_slot(self, cfg: dict, now: float) -> tuple[str, str] | None:
        if not cfg["speedtest_enabled"]:
            return None
        local = datetime.fromtimestamp(now, cfg["zone"])
        day = local.date().isoformat()
        hhmm = local.strftime("%H:%M")
        # Keep only today's slots in memory.
        if self._ran_slots:
            self._ran_slots = {s for s in self._ran_slots if s[0] == day}
        slot = (day, hhmm)
        if hhmm in cfg["speedtest_times"] and slot not in self._ran_slots:
            return slot
        return None

    async def _run_speedtest(self, store: Store, trigger: str):
        self.speedtest_running = True
        try:
            result = await asyncio.to_thread(speedtest.run_speedtest, trigger=trigger)
            await asyncio.to_thread(store.record_speedtest, result)
            if not result["ok"]:
                log.warning("speed test (%s) failed: %s", trigger, result["error"])
        finally:
            self.speedtest_running = False
            # Pausing regular probes during a speed test should never show up
            # as a "monitor off" gap on the next tick.
            self._pending_suppress_gap = True

    async def _run(self):
        # Everything inside the loop is guarded: if this task dies, the
        # monitor silently stops and a real outage gets recorded as "no data".
        if self._wake is None:
            self._wake = asyncio.Event()
        store: Store | None = None
        seeded = False
        interval = DEFAULTS["interval"]
        last_slot = 0
        try:
            while True:
                try:
                    cfg = load_settings()
                    interval = cfg["interval"]
                    if self._manual_requested:
                        self._manual_requested = False
                        self._wake.clear()
                        if store is None:
                            store = await asyncio.to_thread(Store)
                        await self._run_speedtest(store, "manual")
                        # Reset slot anchor so we don't fire back-to-back probes.
                        last_slot = int(time.time()) // interval * interval
                        continue

                    # Ticks run on wall-clock multiples of the interval, and
                    # each sample is stamped with the slot it was scheduled
                    # for, not the moment the timer fired.
                    slot = max((int(time.time()) // interval + 1) * interval,
                               last_slot + interval)
                    last_slot = slot
                    wait = max(slot - time.time(), 0)
                    if wait > 0:
                        self._wake.clear()
                        try:
                            await asyncio.wait_for(self._wake.wait(), timeout=wait)
                            if self._manual_requested:
                                continue
                        except asyncio.TimeoutError:
                            pass

                    if store is None and (cfg["enabled"] or cfg["speedtest_enabled"]):
                        store = await asyncio.to_thread(Store)
                    if store is not None and not seeded:
                        seeded = True
                        prev_ts = await asyncio.to_thread(store.recent_scheduled_speedtest_ts)
                        if prev_ts is not None and time.time() - prev_ts < 120:
                            prev_local = datetime.fromtimestamp(prev_ts, cfg["zone"])
                            self._ran_slots.add(
                                (prev_local.date().isoformat(), prev_local.strftime("%H:%M"))
                            )

                    if cfg["enabled"] and store is not None:
                        sample = await probe_once(cfg, ts=slot)
                        suppress = self._pending_suppress_gap
                        self._pending_suppress_gap = False
                        await asyncio.to_thread(
                            store.record, sample, interval, suppress_gap=suppress
                        )
                        self.latest = sample

                    sched = self._due_schedule_slot(cfg, time.time())
                    if sched is not None and store is not None:
                        self._ran_slots.add(sched)
                        # Don't run a speed test while the line is known offline.
                        if self.latest is None or self.latest["state"] not in ("down", "lan_down"):
                            await self._run_speedtest(store, "scheduled")
                            last_slot = int(time.time()) // interval * interval
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("internet monitor tick failed")
                    await asyncio.sleep(interval)
        finally:
            if store is not None:
                await asyncio.to_thread(store.close)


collector = Collector()


# --------------------------------------------------------------------------
# queries — each opens its own read connection; call via asyncio.to_thread

RANGES = {"hour": 3600, "day": 86400, "week": 7 * 86400,
          "month": 30 * 86400, "year": 365 * 86400}

# Bucket sizes a chart may use; the smallest giving <= MAX_POINTS wins.
BUCKETS = (10, 60, 300, 600, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600,
           86400, 7 * 86400)
MAX_POINTS = 400


def resolve_range(rng: str | None, frm: str | None, to: str | None) -> tuple[float, float]:
    """Preset name, or from/to as YYYY-MM-DD (local days, `to` inclusive)."""
    now = time.time()
    zone = tz()
    if frm:
        start = datetime.fromisoformat(frm).replace(tzinfo=zone).timestamp()
        end = now
        if to:
            day = datetime.fromisoformat(to).replace(tzinfo=zone) + timedelta(days=1)
            end = min(day.timestamp(), now)
        return start, max(end, start + 60)
    if rng == "all":
        with reader() as db:
            first = _first_ts(db)
        return (first or now - 3600), now
    return now - RANGES.get(rng or "day", 86400), now


def _first_ts(db) -> float | None:
    return db.execute("SELECT MIN(ts) FROM samples").fetchone()[0]


def summary(frm: float, to: float) -> dict:
    cfg = load_settings()
    with reader() as db:
        m = db.execute(
            """SELECT SUM(up_s) up, SUM(degraded_s) deg, SUM(down_s) down,
                      SUM(lan_s) lan, SUM(lat_sum) ls, SUM(lat_n) ln,
                      MAX(lat_max) lmax, SUM(probes) p, SUM(failed) f
               FROM minutes WHERE ts >= ? AND ts < ?""",
            (int(frm // 60 * 60), to)).fetchone()
        outs = _outages(db, frm, to)
        first = _first_ts(db)
        latest = db.execute(
            "SELECT * FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        open_ = db.execute(
            "SELECT * FROM outages WHERE end_ts IS NULL").fetchone()
        last_end = db.execute(
            "SELECT MAX(end_ts) FROM outages WHERE end_ts IS NOT NULL").fetchone()[0]
        last_gap = db.execute(
            "SELECT MAX(end_ts) FROM monitor_gaps").fetchone()[0]

    up, deg, down, lan = (m["up"] or 0, m["deg"] or 0, m["down"] or 0,
                          m["lan"] or 0)
    covered = up + deg + down + lan
    isp_time = covered - lan             # time the ISP was answerable for
    span_start = max(frm, first) if first else to
    span = max(to - span_start, 0)

    isp_outs = [o for o in outs if o["kind"] == "isp"]
    current = None
    if latest is not None:
        stale_after = max(60, cfg["interval"] * 3)
        stale = time.time() - latest["ts"] > stale_after
        since = (open_["start_ts"] if open_ else
                 max(x for x in (last_end, last_gap, first) if x is not None))
        current = {"state": "unknown" if stale else latest["state"],
                   "since": since, "checked_at": latest["ts"],
                   "latency_ms": latest["latency_ms"],
                   "gateway_ok": latest["gateway_ok"], "hub_ok": latest["hub_ok"],
                   "ok_count": latest["ok_count"], "total": latest["total"]}
    return {
        "from": frm, "to": to,
        "timezone": cfg["timezone"],
        "config": {
            "interval": cfg["interval"],
            "slow_ms": cfg["slow_ms"],
            "gateway_configured": bool(cfg.get("gateway")),
            "gateway_label": cfg["gateway_label"],
            "modem_configured": bool(cfg.get("hub")),
            "modem_label": cfg["modem_label"],
            "speedtest_enabled": cfg["speedtest_enabled"],
            "speedtest_times": cfg["speedtest_times"],
        },
        "current": current,
        "seconds": {"up": up, "degraded": deg, "down": down, "lan_down": lan,
                    "covered": covered, "span": span,
                    "no_data": max(span - covered, 0)},
        "uptime_pct": (100 * (1 - down / isp_time)) if isp_time else None,
        "coverage_pct": min(100.0, 100 * covered / span) if span else None,
        "outages": len(isp_outs),
        "lan_outages": len(outs) - len(isp_outs),
        "downtime_s": sum(o["clipped_s"] for o in isp_outs),
        "longest_s": max((o["duration_s"] for o in isp_outs), default=0),
        "latency_avg_ms": (m["ls"] / m["ln"]) if m["ln"] else None,
        "latency_max_ms": m["lmax"],
        "loss_pct": (100 * m["f"] / m["p"]) if m["p"] else None,
    }


def _outages(db, frm: float, to: float) -> list[dict]:
    now = time.time()
    rows = db.execute(
        """SELECT * FROM outages
           WHERE start_ts < ? AND COALESCE(end_ts, ?) > ?
           ORDER BY start_ts DESC""", (to, now, frm)).fetchall()
    out = []
    for r in rows:
        end = r["end_ts"] if r["end_ts"] is not None else now
        out.append({
            "id": r["id"], "kind": r["kind"], "start": r["start_ts"],
            "end": r["end_ts"], "ongoing": r["end_ts"] is None,
            "duration_s": end - r["start_ts"],
            "clipped_s": max(min(end, to) - max(r["start_ts"], frm), 0),
            "hub_down": bool(r["hub_down"]), "truncated": bool(r["truncated"]),
        })
    return out


def outages(frm: float, to: float) -> list[dict]:
    with reader() as db:
        return _outages(db, frm, to)


def gaps(frm: float, to: float) -> list[dict]:
    with reader() as db:
        rows = db.execute(
            "SELECT * FROM monitor_gaps WHERE start_ts < ? AND end_ts > ? "
            "ORDER BY start_ts DESC", (to, frm)).fetchall()
    return [{"start": r["start_ts"], "end": r["end_ts"],
             "duration_s": r["end_ts"] - r["start_ts"]} for r in rows]


def series(frm: float, to: float) -> dict:
    """Time buckets for the timeline and latency charts.

    Each point carries its own start `t`. Buckets of an hour or more are
    aligned to local time using each slot's own UTC offset, so a "day" starts
    at local midnight on both sides of a clock change (and is 23 or 25 hours
    long on the day itself).
    """
    span = to - frm
    bucket = next((b for b in BUCKETS if span / b <= MAX_POINTS), BUCKETS[-1])
    zone = tz()
    fractional = _has_fractional_hour_offset(zone)
    # 15-minute sub-buckets align cleanly for fractional-hour zones (e.g. +05:30).
    align_step = 900 if fractional else 3600
    with reader() as db:
        if bucket < 60:
            rows = db.execute(
                """SELECT CAST(ts / :b AS INTEGER) * :b AS t,
                      SUM(CASE WHEN state='up' THEN interval_s ELSE 0 END) up,
                      SUM(CASE WHEN state='degraded' THEN interval_s ELSE 0 END) deg,
                      SUM(CASE WHEN state='down' THEN interval_s ELSE 0 END) down,
                      SUM(CASE WHEN state='lan_down' THEN interval_s ELSE 0 END) lan,
                      SUM(COALESCE(latency_ms, 0)) ls,
                      SUM(latency_ms IS NOT NULL) ln, MAX(max_ms) lmax,
                      SUM(CASE WHEN state='lan_down' THEN 0 ELSE total END) p,
                      SUM(CASE WHEN state='lan_down' THEN 0
                               ELSE total - ok_count END) f
                    FROM samples WHERE ts >= :frm AND ts < :to
                    GROUP BY t ORDER BY t""",
                {"b": bucket, "frm": frm, "to": to}).fetchall()
        else:
            b_sql = min(bucket, align_step)
            rows = db.execute(
                """SELECT CAST(ts / :b AS INTEGER) * :b AS t,
                      SUM(up_s) up, SUM(degraded_s) deg, SUM(down_s) down,
                      SUM(lan_s) lan, SUM(lat_sum) ls, SUM(lat_n) ln,
                      MAX(lat_max) lmax, SUM(probes) p, SUM(failed) f
                    FROM minutes WHERE ts >= :frm AND ts < :to
                    GROUP BY t ORDER BY t""",
                {"b": b_sql, "frm": int(frm // 60 * 60), "to": to}).fetchall()
    rows = [dict(r) for r in rows]
    if bucket > align_step:
        rows = _regroup_local(rows, bucket, zone)
    points = [{
        "t": r["t"], "up": r["up"], "degraded": r["deg"], "down": r["down"],
        "lan_down": r["lan"],
        "latency_avg": round(r["ls"] / r["ln"], 1) if r["ln"] else None,
        "latency_max": r["lmax"] if r["ln"] else None,
        "loss_pct": round(100 * r["f"] / r["p"], 2) if r["p"] else None,
    } for r in rows]
    return {"from": frm, "to": to, "bucket_s": bucket, "points": points}


def _regroup_local(slots: list[dict], bucket: int, zone: ZoneInfo | None = None) -> list[dict]:
    """Merge sub-buckets into `bucket`-second buckets aligned to local time."""
    zone = zone or tz()
    out: dict[int, dict] = {}
    for r in slots:
        # Floor the local wall-clock time, then convert that wall time back
        # through the zone: the bucket uses the offset in force at its own
        # start (local midnight), not the offset of the slot being added.
        off = int(datetime.fromtimestamp(r["t"], zone).utcoffset().total_seconds())
        wall = (r["t"] + off) // bucket * bucket
        t = int(datetime.fromtimestamp(wall, timezone.utc)
                .replace(tzinfo=zone).timestamp())
        acc = out.get(t)
        if acc is None:
            out[t] = {**r, "t": t}
            continue
        for k in ("up", "deg", "down", "lan", "ls", "ln", "p", "f"):
            acc[k] = (acc[k] or 0) + (r[k] or 0)
        if r["lmax"] is not None:
            acc["lmax"] = max(acc["lmax"] or 0, r["lmax"])
    return [out[t] for t in sorted(out)]


def patterns(frm: float, to: float) -> dict:
    """Downtime by local hour-of-day x weekday, and uptime per local day."""
    zone = tz()
    step = 900 if _has_fractional_hour_offset(zone) else 3600
    with reader() as db:
        rows = db.execute(
            """SELECT CAST(ts / :s AS INTEGER) * :s AS h,
                      SUM(up_s) up, SUM(degraded_s) deg, SUM(down_s) down,
                      SUM(lan_s) lan
               FROM minutes WHERE ts >= :frm AND ts < :to GROUP BY h""",
            {"s": step, "frm": int(frm // 60 * 60), "to": to}).fetchall()
    down = [[0.0] * 24 for _ in range(7)]
    covered = [[0.0] * 24 for _ in range(7)]
    days: dict[str, dict] = {}
    for r in rows:
        local = datetime.fromtimestamp(r["h"], zone)
        wd, hr = local.weekday(), local.hour
        isp_time = r["up"] + r["deg"] + r["down"]
        down[wd][hr] += r["down"]
        covered[wd][hr] += isp_time
        d = days.setdefault(local.date().isoformat(),
                            {"down": 0.0, "degraded": 0.0, "lan_down": 0.0,
                             "covered": 0.0})
        d["down"] += r["down"]
        d["degraded"] += r["deg"]
        d["lan_down"] += r["lan"]
        d["covered"] += isp_time + r["lan"]
    daily = []
    for day, d in sorted(days.items()):
        isp_time = d["covered"] - d["lan_down"]
        daily.append({"date": day, **d,
                      "uptime_pct": (100 * (1 - d["down"] / isp_time))
                      if isp_time else None})
    return {"from": frm, "to": to, "heatmap_down_s": down,
            "heatmap_covered_s": covered, "daily": daily}


def _speedtest_row(r: sqlite3.Row) -> dict:
    return {
        "ts": r["ts"],
        "download_mbps": r["download_mbps"],
        "upload_mbps": r["upload_mbps"],
        "latency_ms": r["latency_ms"],
        "server": r["server"],
        "trigger": r["trigger"],
        "ok": bool(r["ok"]),
        "error": r["error"],
    }


def speedtests(frm: float, to: float) -> dict:
    """Speed test history in range plus latest result and scheduler state."""
    cfg = load_settings()
    with reader() as db:
        rows = db.execute(
            "SELECT * FROM speedtests WHERE ts >= ? AND ts < ? ORDER BY ts ASC",
            (frm, to),
        ).fetchall()
        latest_row = db.execute(
            "SELECT * FROM speedtests ORDER BY ts DESC LIMIT 1"
        ).fetchone()
    return {
        "from": frm,
        "to": to,
        "running": collector.speedtest_running or collector._manual_requested,
        "enabled": cfg["speedtest_enabled"],
        "times": cfg["speedtest_times"],
        "cooldown_remaining_s": collector.cooldown_remaining(),
        "latest": _speedtest_row(latest_row) if latest_row else None,
        "results": [_speedtest_row(r) for r in rows],
    }
