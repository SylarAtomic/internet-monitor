# Internet Monitor

A lightweight, self-hosted internet connection monitor that runs in Docker, probes your line every 10 seconds, keeps the full history in SQLite forever, and gives you concrete numbers (and CSV exports) when you need to complain to your ISP.

## Features

- **3-layer outage diagnosis** — probes your local router/gateway (optional), your ISP modem/hub (optional), and multiple public targets at once so a home-network glitch is never blamed on your ISP.
- **Verified probes, not bare ping** — uses verified TLS handshakes (Cloudflare `1.1.1.1`, Google `8.8.8.8`, Quad9 `9.9.9.9`) plus a UDP DNS query that must return a public IPv4 address. Cable modems/routers that intercept traffic or hand out private IPs when the WAN drops won't fool it into reporting "online".
- **No elevated privileges** — no `NET_RAW`, no root ICMP sockets, no `--network=host` required.
- **Outage confirmation** — every apparent drop is re-checked 1 second later before opening an outage, filtering out single lost packets.
- **Honest downtime accounting** — periods when the container or host was off are recorded as **no data**, never counted as up or down.
- **Offline-first UI** — single page with inline SVG charts and a self-hosted font (zero CDN dependencies), because you open this page *when the internet is down*.
- **Long-term SQLite storage** — keeps every sample plus per-minute rollups, outages, and monitor gaps in a single file (~150 MB/year at 10s intervals) so a year of history charts as fast as an hour.
- **Optional daily speed test** — opt-in (off by default) multi-stream Cloudflare speed test at a configurable off-peak time (e.g. `06:00` local time), plus a rate-limited **Run now** button. Pauses regular probes briefly during the test so upload bufferbloat never causes false degraded ticks.
- **CSV export & JSON API** — export outages in local time for ISP support tickets, or query `/api/*` from scripts.

## Quick start (Docker Compose)

Create a `docker-compose.yml` (or copy the one in this repo):

```yaml
services:
  internet-monitor:
    image: ghcr.io/sylaratomic/internet-monitor:latest
    container_name: internet-monitor
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      - TZ=Europe/London          # your IANA timezone
      - GATEWAY_HOST=192.168.1.1  # optional: your router IP
      - MODEM_HOST=192.168.100.1  # optional: your modem/ONT IP
    volumes:
      - ./data:/app/data
```

Start it:

```bash
docker compose up -d
```

Open **http://localhost:8080** — the first sample appears within 10 seconds.

### Or with `docker run`

```bash
docker run -d \
  --name internet-monitor \
  --restart unless-stopped \
  -p 8080:8080 \
  -e TZ=Europe/London \
  -e GATEWAY_HOST=192.168.1.1 \
  -v "$(pwd)/data:/app/data" \
  ghcr.io/sylaratomic/internet-monitor:latest
```

### Building locally

```bash
git clone https://github.com/SylarAtomic/internet-monitor.git
cd internet-monitor
docker compose up -d --build
```

*(Uncomment `build: .` and comment out `image:` in `docker-compose.yml` to build from source.)*

## Configuration

Everything works out of the box with zero configuration. To customise it, set environment variables in `docker-compose.yml`:

| Variable | Default | Description |
|---|---|---|
| `TZ` (or `TIMEZONE`) | `UTC` | IANA timezone used for charts, heatmaps, daily buckets, and CSV exports (e.g. `Europe/London`, `America/New_York`). |
| `GATEWAY_HOST` | *(unset)* | IP/hostname of your local router/gateway. If both internet targets and the gateway fail, the outage is logged as **home network** rather than **ISP**. |
| `GATEWAY_LABEL` | `Gateway` | Display name for the gateway in the UI (e.g. `UniFi Gateway`, `Router`). |
| `MODEM_HOST` | *(unset)* | IP/hostname of your ISP modem/hub/ONT (e.g. `192.168.100.1` in modem mode). Records whether the modem itself went silent during an ISP outage. |
| `MODEM_LABEL` | `Modem` | Display name for the modem in the UI (e.g. `ISP Hub`, `Cable Modem`). |
| `INTERVAL` | `10` | Seconds between probes (minimum `5`). |
| `TIMEOUT` | `2.0` | Probe timeout in seconds (automatically capped to fit inside `INTERVAL` with confirmation retry). |
| `SLOW_MS` | `150` | Median TCP connect latency (ms) above which a tick is marked **degraded**. |
| `SPEEDTEST_ENABLED` | `false` | Opt-in scheduled speed test via Cloudflare (`speed.cloudflare.com`). Off by default so metered connections aren't surprised. |
| `SPEEDTEST_TIME` | `06:00` | Local `HH:MM` run time in `TZ` (or comma-separated list, e.g. `06:00,20:00`). |
| `ENABLED` | `true` | Set to `false` to pause probing while keeping historical data viewable. |
| `INTERNET_DB` | `/app/data/internet.db` | Path to the SQLite database file inside the container. |
| `CONFIG_PATH` | `/app/config.yml` | Path to an optional YAML config file. |

### Custom probe targets (`config.yml`)

If you want to change the public probe targets, copy [config.example.yml](config.example.yml) to `config.yml`, edit it, and mount it in `docker-compose.yml`:

```yaml
volumes:
  - ./data:/app/data
  - ./config.yml:/app/config.yml:ro
```

Changes to `config.yml` are picked up automatically on the next probe tick — no restart needed. Environment variables always take precedence over `config.yml`.

### Note on LAN probing & Docker Desktop

On Linux Docker hosts (Proxmox, Raspberry Pi, Unraid, Synology, Ubuntu, etc.), bridge-mode containers can reach `GATEWAY_HOST` and `MODEM_HOST` on your LAN out of the box. On **Docker Desktop (Windows/macOS)**, container networking runs inside a VM and routing to a modem IP like `192.168.100.1` may not work; if you run into that, leave `MODEM_HOST` unset (or run the monitor on an always-on Linux box/Pi, which is better for 24/7 monitoring anyway).

## How states are classified

| State | Meaning |
|---|---|
| **Up** | Every public target answered with median latency ≤ `SLOW_MS`. |
| **Degraded** | Some targets failed, or median latency exceeded `SLOW_MS`. |
| **Down (ISP)** | All public targets failed on two consecutive rounds (1s apart), while the gateway still answered (or no gateway is configured). |
| **Down (home network)** | All public targets **and** `GATEWAY_HOST` failed — excluded from ISP uptime and packet loss. |
| **No data** | The monitor wasn't running (host off, container stopped). Shown separately in the coverage tile. |

## API endpoints

All data endpoints accept `?range=hour|day|week|month|year|all` or `?from=YYYY-MM-DD&to=YYYY-MM-DD`:

- `GET /` — web dashboard
- `GET /healthz` — liveness check (`{"ok": true, "version": "..."}`)
- `GET /api/summary` — current status, uptime %, outage counts, latency, packet loss, data coverage
- `GET /api/series` — time-bucketed state durations, latency avg/peak, and packet loss
- `GET /api/patterns` — 7×24 local hour-of-day/weekday downtime heatmap and daily uptime
- `GET /api/outages` — outage log and monitor-off gaps
- `GET /api/outages.csv` — outage log as CSV in local time
- `GET /api/speedtests` — speed test history, latest result, and scheduler state
- `POST /api/speedtest/run` — trigger an on-demand speed test (5-minute cooldown)

> **Important:** Always run uvicorn with a single worker (`--workers 1`, the default). The probe collector runs inside the web process; multiple workers would duplicate probes and fight over SQLite writes.

## Embedding in another FastAPI app

`internet-monitor` is also an installable Python package:

```bash
pip install "internet-monitor @ https://github.com/SylarAtomic/internet-monitor/archive/refs/tags/v0.2.0.tar.gz"
```

Mount it into an existing FastAPI app with custom paths, rail markup, or config loader:

```python
from internet_monitor import build_router, monitor

monitor.set_config_path_fn(your_config_path_fn)  # optional
app.include_router(build_router(page_path="/internet", api_prefix="/api/internet"))
```

Start and stop `monitor.collector` in your app's FastAPI lifespan.

## Development & tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

To run locally without Docker:

```bash
INTERNET_DB=./data/internet.db uvicorn internet_monitor.app:app --host 0.0.0.0 --port 8080
```

## License

[MIT](LICENSE)
