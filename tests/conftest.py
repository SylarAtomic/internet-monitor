import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Never touch /app/data/internet.db during tests.
os.environ.setdefault("INTERNET_DB", str(ROOT / "tests" / ".tmp" / "internet.db"))

import pytest  # noqa: E402
from internet_monitor import monitor  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_monitor(tmp_path, monkeypatch):
    """Give every test its own SQLite DB and clean config/env state."""
    for key in monitor._ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "nonexistent.yml"))
    monkeypatch.setattr(monitor, "_config_path_fn", monitor._default_config_path)
    monkeypatch.setattr(monitor, "DB_PATH", tmp_path / "internet.db")
    monkeypatch.setattr(monitor, "_settings_cache", None)
    monkeypatch.setattr(monitor, "_schema_ready_path", None)
    # Reset global collector state so tests don't leak cooldown or run flags.
    monkeypatch.setattr(monitor.collector, "speedtest_running", False)
    monkeypatch.setattr(monitor.collector, "_manual_requested", False)
    monkeypatch.setattr(monitor.collector, "_last_manual_ts", 0.0)
    monkeypatch.setattr(monitor.collector, "_ran_slots", set())
    monkeypatch.setattr(monitor.collector, "_pending_suppress_gap", False)
    yield
