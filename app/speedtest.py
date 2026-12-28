"""
Lightweight pure-Python speed test against Cloudflare's edge speed endpoints
(`speed.cloudflare.com/__down` and `/__up`).

No external binaries, no proprietary EULA, and zero extra dependencies beyond
`certifi` + Python stdlib. Uses 4 parallel HTTPS connections with adaptive
transfer sizing so both modest broadband lines and gigabit connections finish
in ~10-12 seconds total without excessive bandwidth or stalling.
"""

from __future__ import annotations

import concurrent.futures
import http.client
import socket
import ssl
import statistics
import threading
import time
from typing import Callable

import certifi

HOST = "speed.cloudflare.com"
STREAMS = 4
DOWNLOAD_SECONDS = 5.0
WARMUP_SECONDS = 0.5
UPLOAD_SECONDS = 5.0
REQUEST_TIMEOUT = 10.0

# Reused immutable buffers keep memory usage flat even under a 256 MB limit.
_READ_CHUNK = 65536
# Standard decimal step sizes accepted by Cloudflare's speed endpoint
# (arbitrary non-standard sizes > 10 MB like 16 MiB return HTTP 403).
_DOWNLOAD_STEPS = (1_000_000, 10_000_000, 25_000_000, 50_000_000)
_UPLOAD_STEPS = (250_000, 1_000_000, 5_000_000, 10_000_000)
_UPLOAD_PAYLOAD = b"\x00" * _UPLOAD_STEPS[-1]
_USER_AGENT = "internet-monitor-speedtest/1.0"

_tls_ctx: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    global _tls_ctx
    if _tls_ctx is None:
        _tls_ctx = ssl.create_default_context(cafile=certifi.where())
    return _tls_ctx


def _open_conn(host: str, timeout: float) -> http.client.HTTPSConnection:
    return http.client.HTTPSConnection(
        host, 443, timeout=timeout, context=_ssl_context()
    )


def _extract_colo(headers) -> str | None:
    colo = headers.get("cf-meta-colo")
    if colo:
        return colo.strip().upper()
    ray = headers.get("cf-ray") or ""
    if "-" in ray:
        tail = ray.rsplit("-", 1)[-1].strip().upper()
        if tail:
            return tail
    return None


def _measure_latency(host: str, timeout: float) -> tuple[float | None, str | None]:
    """TCP connect RTT (median of 3 connects) — avoids Worker cold-start jitter."""
    samples: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        with socket.create_connection((host, 443), timeout=timeout):
            samples.append((time.perf_counter() - t0) * 1000.0)
    return (round(statistics.median(samples), 1) if samples else None), None


def _download_worker(
    host: str,
    warmup_end: float,
    deadline: float,
    timeout: float,
    lock: threading.Lock,
    totals: dict,
):
    """Pull adaptive chunks over one keep-alive HTTPS stream until `deadline`."""
    conn = _open_conn(host, timeout)
    step_idx = 1  # start at 10 MB; ramp to 25 MB / 50 MB on fast lines
    try:
        while time.perf_counter() < deadline:
            chunk_bytes = _DOWNLOAD_STEPS[step_idx]
            t_req = time.perf_counter()
            try:
                conn.request(
                    "GET",
                    f"/__down?bytes={chunk_bytes}",
                    headers={"User-Agent": _USER_AGENT},
                )
                resp = conn.getresponse()
            except http.client.RemoteDisconnected:
                conn.close()
                conn = _open_conn(host, timeout)
                continue
            if resp.status != 200:
                raise RuntimeError(f"download returned HTTP {resp.status}")
            if not totals["colo"]:
                colo = _extract_colo(resp.headers)
                if colo:
                    with lock:
                        totals["colo"] = totals["colo"] or colo

            aborted = False
            while True:
                buf = resp.read(_READ_CHUNK)
                if not buf:
                    break
                now = time.perf_counter()
                n = len(buf)
                with lock:
                    totals["all_bytes"] += n
                    if now >= warmup_end:
                        if totals["steady_start"] is None:
                            totals["steady_start"] = now
                        totals["steady_bytes"] += n
                        totals["steady_end"] = now
                if now >= deadline:
                    aborted = True
                    break

            if aborted:
                break

            req_dt = max(time.perf_counter() - t_req, 0.01)
            if req_dt < 1.0 and step_idx < len(_DOWNLOAD_STEPS) - 1:
                step_idx += 1
    finally:
        conn.close()


def _measure_download(
    host: str,
    streams: int = STREAMS,
    duration: float = DOWNLOAD_SECONDS,
    warmup: float = WARMUP_SECONDS,
    timeout: float = REQUEST_TIMEOUT,
) -> tuple[float, str | None]:
    start = time.perf_counter()
    warmup_end = start + warmup
    deadline = warmup_end + duration
    lock = threading.Lock()
    totals = {
        "all_bytes": 0,
        "steady_bytes": 0,
        "steady_start": None,
        "steady_end": None,
        "colo": None,
    }
    errors: list[Exception] = []

    def run():
        try:
            _download_worker(host, warmup_end, deadline, timeout, lock, totals)
        except Exception as exc:
            with lock:
                errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=streams) as pool:
        futs = [pool.submit(run) for _ in range(streams)]
        for f in futs:
            f.result()

    end = time.perf_counter()
    if totals["steady_bytes"] > 0 and totals["steady_start"] is not None:
        dt = max((totals["steady_end"] or end) - totals["steady_start"], 0.1)
        mbps = totals["steady_bytes"] * 8.0 / dt / 1_000_000.0
    elif totals["all_bytes"] > 0:
        dt = max(end - start, 0.1)
        mbps = totals["all_bytes"] * 8.0 / dt / 1_000_000.0
    else:
        raise RuntimeError(str(errors[0]) if errors else "no bytes downloaded")
    return round(mbps, 2), totals["colo"]


def _upload_worker(
    host: str,
    deadline: float,
    timeout: float,
    lock: threading.Lock,
    totals: dict,
):
    """Send adaptive POST chunks to `/__up` until `deadline`."""
    conn = _open_conn(host, timeout)
    step_idx = 0  # start at 250 KB, ramp up to 10 MB on fast uplinks
    view = memoryview(_UPLOAD_PAYLOAD)
    try:
        while time.perf_counter() < deadline:
            size = _UPLOAD_STEPS[step_idx]
            t_req = time.perf_counter()
            try:
                conn.request(
                    "POST",
                    "/__up",
                    body=view[:size],
                    headers={
                        "User-Agent": _USER_AGENT,
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                )
                resp = conn.getresponse()
                resp.read()
            except http.client.RemoteDisconnected:
                conn.close()
                conn = _open_conn(host, timeout)
                continue
            now = time.perf_counter()
            if resp.status != 200:
                raise RuntimeError(f"upload returned HTTP {resp.status}")
            with lock:
                totals["bytes"] += size
                totals["end"] = now
                if not totals["colo"]:
                    totals["colo"] = _extract_colo(resp.headers)
            req_dt = max(now - t_req, 0.01)
            # Aim for ~0.5-1.5s per POST so the loop finishes promptly past deadline.
            if req_dt < 0.4 and step_idx < len(_UPLOAD_STEPS) - 1:
                step_idx += 1
            elif req_dt > 2.5 and step_idx > 0:
                step_idx -= 1
    finally:
        conn.close()


def _measure_upload(
    host: str,
    streams: int = STREAMS,
    duration: float = UPLOAD_SECONDS,
    timeout: float = REQUEST_TIMEOUT,
) -> tuple[float, str | None]:
    start = time.perf_counter()
    deadline = start + duration
    lock = threading.Lock()
    totals = {"bytes": 0, "end": start, "colo": None}
    errors: list[Exception] = []

    def run():
        try:
            _upload_worker(host, deadline, timeout, lock, totals)
        except Exception as exc:
            with lock:
                errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=streams) as pool:
        futs = [pool.submit(run) for _ in range(streams)]
        for f in futs:
            f.result()

    if totals["bytes"] <= 0:
        raise RuntimeError(str(errors[0]) if errors else "no bytes uploaded")
    dt = max(totals["end"] - start, 0.1)
    mbps = totals["bytes"] * 8.0 / dt / 1_000_000.0
    return round(mbps, 2), totals["colo"]


def run_speedtest(
    *,
    trigger: str = "scheduled",
    host: str = HOST,
    timeout: float = REQUEST_TIMEOUT,
    ts: float | None = None,
    _latency_fn: Callable = _measure_latency,
    _download_fn: Callable = _measure_download,
    _upload_fn: Callable = _measure_upload,
) -> dict:
    """Run one full speed test (latency + download + upload). Never raises."""
    stamp = time.time() if ts is None else ts
    try:
        latency_ms, colo = _latency_fn(host, timeout)
        dl_mbps, dl_colo = _download_fn(host, timeout=timeout)
        ul_mbps, ul_colo = _upload_fn(host, timeout=timeout)
        edge = colo or dl_colo or ul_colo
        return {
            "ts": stamp,
            "download_mbps": dl_mbps,
            "upload_mbps": ul_mbps,
            "latency_ms": latency_ms,
            "server": f"Cloudflare ({edge})" if edge else "Cloudflare",
            "trigger": trigger,
            "ok": True,
            "error": None,
        }
    except Exception as exc:
        return {
            "ts": stamp,
            "download_mbps": None,
            "upload_mbps": None,
            "latency_ms": None,
            "server": "Cloudflare",
            "trigger": trigger,
            "ok": False,
            "error": str(exc)[:240] or type(exc).__name__,
        }
