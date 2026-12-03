# Standalone Server Health & Million-User Scale Tester

A standalone, zero-dependency WebUI load-testing and health-monitoring tool (`tools/speed_tester`) built to benchmark live or local deployments holding **30k+ assets**, **10+ app instances**, and **million-user scale projections** — without sharing CPU/sockets with the production server or modifying production routes.

## Quick Start

Start your target server (or point at your live VM URL), then run the speed tester on a separate port:

```bash
PYTHONPATH=. .venv/bin/uvicorn tools.speed_tester.app:app --host 127.0.0.1 --port 8099
```

Open **http://127.0.0.1:8099** in your browser.

> **Note for Live VM Benchmarking:** Run `tools.speed_tester` from a separate machine (or your workstation / a sidecar VM) pointed at `https://your-vm-domain.com` so the load generator does not compete with your VM's Uvicorn workers or MongoDB CPU.

## What It Tests & Monitors

1. **Pre-Flight Server Health & App Discovery (`POST /api/probe`)**
   - Polls `/health` and `/ready` (MongoDB connectivity & latency).
   - Inspects all configured app instances (`10+` apps supported via UI rows or **Paste JSON**) and compares full `/catalog` vs `?compact=true` payload sizes, asset counts, and discovered media URLs.
2. **Five Traffic Profiles**
   - `multi_app_millions`: Weighted traffic across all configured apps using `?compact=true`, `?include_total=false`, warm `ETag` (`304`) revalidation, `/static/` media fetches, and simulated distributed mobile user IPs (`X-Forwarded-For`).
   - `heavy_30k_browse`: Deep pagination (`page=1..K`) and category filters across large asset collections.
   - `catalog_cold_and_warm`: Isolates cold JSON tree builds vs conditional `If-None-Match` -> `304 Not Modified` responses.
   - `media_cdn_cache`: Audits `/static/` media & thumbnail headers (`?v=`, `Cache-Control: immutable`, `s-maxage`, and unintended GZip on binary images/video).
   - `step_ramp`: Automatically ramps worker concurrency across stages (e.g. `10 -> 25 -> 50 -> 100 -> 200`) to locate your server's exact latency/error saturation knee.
3. **Million-User Capacity Projection**
   - Projects safe sustained origin RPS (70% SLA headroom) and translates observed throughput + ETag (`304`) + CDN offload multipliers into estimated **Origin-Only** and **With ETag + CDN** DAU / MAU capacity using adjustable Little's Law traffic assumptions.
4. **Live VM Safety Guardrails**
   - Strictly read-only by default (`allow_write_tracking` is OFF so live `views` / `downloads` counters are untouched).
   - Includes **Emergency Stop** (`POST /api/runs/{run_id}/stop`), request timeouts, and API key masking (`ak_...xxxx`) in exported JSON reports.
