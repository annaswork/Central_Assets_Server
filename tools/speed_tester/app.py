"""Standalone server health & million-user scale load-testing WebUI backend.

Run independently from the production server so load generation does not compete
with the target FastAPI process or touch production databases:

    PYTHONPATH=. .venv/bin/uvicorn tools.speed_tester.app:app --host 0.0.0.0 --port 8099
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import random
import time
from typing import Any, Callable, Literal
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
import httpx
from pydantic import BaseModel, Field, field_validator

_UI_FILE = Path(__file__).resolve().parent / "index.html"
_MAX_RUN_HISTORY = 25
_MAX_LATENCY_RESERVOIR = 25000
_MAX_SERIES_POINTS = 600
_MAX_RECENT_ERRORS = 40

ScenarioType = Literal[
    "catalog_cold_and_warm",
    "heavy_30k_browse",
    "multi_app_millions",
    "media_cdn_cache",
    "step_ramp",
]


class AppTargetInput(BaseModel):
    label: str = Field(default="App", min_length=1, max_length=80)
    instance_id: str = Field(..., min_length=1, max_length=128)
    api_key: str = Field(..., min_length=4, max_length=256)
    weight: int = Field(default=1, ge=1, le=100)


class ProjectionAssumptions(BaseModel):
    dau_of_mau_pct: float = Field(default=12.0, ge=0.1, le=100.0)
    requests_per_dau_per_day: float = Field(default=18.0, ge=1.0, le=500.0)
    peak_to_avg_ratio: float = Field(default=3.0, ge=1.0, le=20.0)
    etag_304_hit_ratio_pct: float = Field(default=75.0, ge=0.0, le=99.0)
    cdn_media_offload_pct: float = Field(default=92.0, ge=0.0, le=99.9)
    sla_p95_ms: float = Field(default=250.0, ge=20.0, le=5000.0)


class ProbeRequest(BaseModel):
    base_url: str = Field(..., min_length=4, max_length=512)
    apps: list[AppTargetInput] = Field(default_factory=list, max_length=50)
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, val: str) -> str:
        return _normalize_base_url(val)


class DiscoverAppsRequest(BaseModel):
    base_url: str = Field(..., min_length=4, max_length=512)
    management_api_key: str = Field(..., min_length=4, max_length=256)
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, val: str) -> str:
        return _normalize_base_url(val)


class StartRunRequest(BaseModel):
    base_url: str = Field(..., min_length=4, max_length=512)
    apps: list[AppTargetInput] = Field(..., min_length=1, max_length=50)
    scenario: ScenarioType = Field(default="multi_app_millions")
    concurrency: int = Field(default=40, ge=1, le=1000)
    duration_seconds: int = Field(default=20, ge=2, le=600)
    max_requests: int | None = Field(default=None, ge=10, le=2_000_000)
    request_timeout_seconds: float = Field(default=10.0, ge=0.5, le=60.0)
    page_size: int = Field(default=50, ge=5, le=200)
    simulate_unique_ips: bool = Field(default=True)
    virtual_user_ip_pool: int = Field(default=10000, ge=1, le=1_000_000)
    use_compact_mode: bool = Field(default=True)
    skip_exact_totals: bool = Field(default=True)
    warm_etag_ratio_pct: float = Field(default=55.0, ge=0.0, le=95.0)
    include_media_fetch: bool = Field(default=True)
    allow_write_tracking: bool = Field(default=False)
    health_poll_interval_seconds: float = Field(default=1.0, ge=0.25, le=10.0)
    stage_concurrencies: list[int] = Field(default_factory=lambda: [10, 25, 50, 100, 200])
    stage_duration_seconds: int = Field(default=5, ge=2, le=120)
    projection: ProjectionAssumptions = Field(default_factory=ProjectionAssumptions)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, val: str) -> str:
        return _normalize_base_url(val)

    @field_validator("stage_concurrencies")
    @classmethod
    def _validate_stages(cls, val: list[int]) -> list[int]:
        clean = [max(1, min(1000, int(v))) for v in val if int(v) > 0]
        return clean[:12] or [10, 25, 50]


def _normalize_base_url(val: str) -> str:
    clean = (val or "").strip().rstrip("/")
    parsed = urlsplit(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be a valid http:// or https:// URL")
    return clean


def _mask_api_key(key: str) -> str:
    clean = (key or "").strip()
    if len(clean) <= 10:
        return "***"
    return f"{clean[:8]}...{clean[-4:]}"


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    rank = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = rank - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _read_local_host_metrics() -> dict[str, Any]:
    """Read lightweight Linux load average and RAM availability without extra dependencies."""
    load_1m = None
    mem_used_pct = None
    mem_avail_mb = None
    try:
        load_1m = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" in line:
                    k, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if parts and parts[0].isdigit():
                        vals[k] = int(parts[0])
            total_kb = vals.get("MemTotal", 0)
            avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
            if total_kb > 0:
                mem_avail_mb = round(avail_kb / 1024.0, 1)
                mem_used_pct = round(((total_kb - avail_kb) / total_kb) * 100.0, 1)
        except OSError:
            pass
    return {
        "cpu_count": os.cpu_count() or 1,
        "load_1m": load_1m,
        "mem_used_pct": mem_used_pct,
        "mem_avail_mb": mem_avail_mb,
    }


def _extract_items(payload: Any, keys: tuple[str, ...] = ("items", "data")) -> list[dict[str, Any]]:
    """Extract list of item dicts from either a raw JSON array or an envelope dict."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _extract_media_urls(node: Any, out: list[str], limit: int = 80) -> None:
    """Recursively collect distinct media URLs from catalog payloads up to *limit*."""
    if len(out) >= limit:
        return
    if isinstance(node, str):
        if "/static/" in node or node.startswith(("http://", "https://")):
            if node not in out and not node.endswith("/thumbnail_default.png"):
                out.append(node)
        return
    if isinstance(node, list):
        for item in node:
            if len(out) >= limit:
                return
            _extract_media_urls(item, out, limit)
    elif isinstance(node, dict):
        for key in ("thumbnail_url", "image_url", "url", "imageUrl", "thumbnailUrl"):
            val = node.get(key)
            if isinstance(val, str):
                _extract_media_urls(val, out, limit)
        for key in ("categories", "subcategories", "assets", "files", "variants", "more_fields", "items"):
            if key in node:
                _extract_media_urls(node[key], out, limit)


@dataclass
class DiscoveredAppContext:
    target: AppTargetInput
    masked_key: str
    category_ids: list[str] = field(default_factory=list)
    asset_ids: list[str] = field(default_factory=list)
    media_urls: list[str] = field(default_factory=list)
    total_assets: int = 0
    total_categories: int = 0
    catalog_etag: str | None = None
    catalog_bytes: int = 0
    compact_catalog_bytes: int = 0
    probe_error: str | None = None


@dataclass
class EndpointStats:
    name: str
    requests: int = 0
    status_2xx: int = 0
    status_304: int = 0
    status_429: int = 0
    status_4xx: int = 0
    status_5xx: int = 0
    network_errors: int = 0
    bytes_received: int = 0
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=4000))
    latency_sum_ms: float = 0.0
    max_ms: float = 0.0

    def record(self, status_code: int | None, latency_ms: float, byte_len: int) -> None:
        self.requests += 1
        self.bytes_received += byte_len
        self.latencies_ms.append(latency_ms)
        self.latency_sum_ms += latency_ms
        if latency_ms > self.max_ms:
            self.max_ms = latency_ms
        if status_code is None:
            self.network_errors += 1
        elif status_code == 304:
            self.status_304 += 1
        elif 200 <= status_code < 300:
            self.status_2xx += 1
        elif status_code == 429:
            self.status_429 += 1
        elif 400 <= status_code < 500:
            self.status_4xx += 1
        else:
            self.status_5xx += 1

    def to_dict(self) -> dict[str, Any]:
        vals = sorted(self.latencies_ms)
        avg = round(self.latency_sum_ms / self.requests, 2) if self.requests else 0.0
        return {
            "endpoint": self.name,
            "requests": self.requests,
            "ok_2xx": self.status_2xx,
            "cached_304": self.status_304,
            "rate_limited_429": self.status_429,
            "client_err_4xx": self.status_4xx,
            "server_err_5xx": self.status_5xx,
            "network_errors": self.network_errors,
            "avg_ms": avg,
            "p50_ms": _percentile(vals, 50),
            "p95_ms": _percentile(vals, 95),
            "p99_ms": _percentile(vals, 99),
            "max_ms": round(self.max_ms, 2),
            "mb_transferred": round(self.bytes_received / (1024 * 1024), 3),
        }


@dataclass
class ActiveSecondBucket:
    second_idx: int
    requests: int = 0
    ok_2xx: int = 0
    cached_304: int = 0
    rate_limited_429: int = 0
    errors: int = 0
    bytes_received: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    active_concurrency: int = 0

    def to_dict(self) -> dict[str, Any]:
        vals = sorted(self.latencies_ms)
        return {
            "t": self.second_idx,
            "rps": self.requests,
            "ok_2xx": self.ok_2xx,
            "cached_304": self.cached_304,
            "rate_limited_429": self.rate_limited_429,
            "errors": self.errors,
            "mb_per_s": round(self.bytes_received / (1024 * 1024), 3),
            "p50_ms": _percentile(vals, 50),
            "p95_ms": _percentile(vals, 95),
            "p99_ms": _percentile(vals, 99),
            "concurrency": self.active_concurrency,
        }


@dataclass
class RunState:
    run_id: str
    config: StartRunRequest
    status: Literal["queued", "running", "completed", "stopped", "failed"] = "queued"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    started_at_monotonic: float = 0.0
    finished_at: str | None = None
    elapsed_seconds: float = 0.0
    error_message: str | None = None
    user_stopped: bool = False
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    contexts: list[DiscoveredAppContext] = field(default_factory=list)

    # Aggregate counters
    total_requests: int = 0
    status_2xx: int = 0
    status_304: int = 0
    status_429: int = 0
    status_4xx: int = 0
    status_5xx: int = 0
    network_errors: int = 0
    bytes_received: int = 0
    current_concurrency: int = 0
    latencies_reservoir: deque[float] = field(default_factory=lambda: deque(maxlen=_MAX_LATENCY_RESERVOIR))
    latency_sum_ms: float = 0.0
    endpoint_stats: dict[str, EndpointStats] = field(default_factory=dict)
    second_buckets: dict[int, ActiveSecondBucket] = field(default_factory=dict)
    health_timeline: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=300))
    stage_summaries: list[dict[str, Any]] = field(default_factory=list)
    recent_errors: deque[str] = field(default_factory=lambda: deque(maxlen=_MAX_RECENT_ERRORS))
    media_header_findings: dict[str, int] = field(
        default_factory=lambda: {
            "versioned_q_v": 0,
            "immutable_header": 0,
            "public_cdn_smaxage": 0,
            "no_cache_or_missing": 0,
            "gzipped_binary_media": 0,
        }
    )


class SpeedTestManager:
    """Manages probes, concurrent async load runs, telemetry snapshots, and capacity projections."""

    def __init__(self, transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None) -> None:
        self._runs: dict[str, RunState] = {}
        self._run_order: deque[str] = deque(maxlen=_MAX_RUN_HISTORY)
        self.transport_factory = transport_factory

    def _build_client(self, timeout_s: float, max_conns: int = 100) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_s),
            "follow_redirects": True,
            "limits": httpx.Limits(
                max_connections=max(20, max_conns + 20),
                max_keepalive_connections=max(20, max_conns),
            ),
        }
        if self.transport_factory is not None:
            kwargs["transport"] = self.transport_factory()
        return httpx.AsyncClient(**kwargs)

    async def probe_target(self, req: ProbeRequest) -> dict[str, Any]:
        """Inspect health endpoints, DB readiness, per-app counts, ETag, and media cache headers."""
        async with self._build_client(req.timeout_seconds, max_conns=max(10, len(req.apps) * 4)) as client:
            health_res, ready_res = await asyncio.gather(
                self._single_probe(client, f"{req.base_url}/health"),
                self._single_probe(client, f"{req.base_url}/ready"),
            )
            contexts = await asyncio.gather(
                *[self._discover_app_context(client, req.base_url, app_cfg) for app_cfg in req.apps]
            )

        app_summaries = []
        recommendations = []
        for ctx in contexts:
            ratio = (
                round(ctx.compact_catalog_bytes / ctx.catalog_bytes, 2)
                if ctx.catalog_bytes > 0 and ctx.compact_catalog_bytes > 0
                else None
            )
            app_summaries.append(
                {
                    "label": ctx.target.label,
                    "instance_id": ctx.target.instance_id,
                    "api_key_masked": ctx.masked_key,
                    "total_assets": ctx.total_assets,
                    "total_categories": ctx.total_categories,
                    "sample_assets_discovered": len(ctx.asset_ids),
                    "sample_media_urls_discovered": len(ctx.media_urls),
                    "catalog_etag": ctx.catalog_etag,
                    "catalog_bytes": ctx.catalog_bytes,
                    "compact_catalog_bytes": ctx.compact_catalog_bytes,
                    "compact_ratio": ratio,
                    "error": ctx.probe_error,
                }
            )
            if ctx.probe_error:
                recommendations.append(f"[{ctx.target.label}] Probe failed: {ctx.probe_error}")
            elif ratio is not None and ratio < 0.65:
                recommendations.append(
                    f"[{ctx.target.label}] Compact catalog cuts payload size by {round((1 - ratio) * 100)}% "
                    f"({ctx.catalog_bytes:,}B -> {ctx.compact_catalog_bytes:,}B); prefer ?compact=true for lists."
                )

        if not ready_res["ok"]:
            recommendations.append(
                f"Target /ready failed (status={ready_res['status_code']}): verify MongoDB connection and pool size."
            )

        return {
            "base_url": req.base_url,
            "probed_at": datetime.now(timezone.utc).isoformat(),
            "health": health_res,
            "ready": ready_res,
            "apps": app_summaries,
            "tester_host": _read_local_host_metrics(),
            "recommendations": recommendations,
        }

    async def discover_apps(self, req: DiscoverAppsRequest) -> dict[str, Any]:
        """Discover app instances via an unbound keys:manage API key."""
        async with self._build_client(req.timeout_seconds, max_conns=10) as client:
            resp = await client.get(
                f"{req.base_url}/api/v1/app-instances",
                params={"page": 1, "page_size": 100},
                headers={"X-API-Key": req.management_api_key},
            )
            if resp.status_code >= 400:
                raise HTTPException(
                    status_code=400,
                    detail=f"App discovery failed with HTTP {resp.status_code}: {resp.text[:250]}",
                )
            items = _extract_items(resp.json(), ("items", "data", "instances"))
            return {
                "count": len(items),
                "instances": [
                    {
                        "id": str(item.get("id") or item.get("_id") or ""),
                        "name": item.get("name") or item.get("app_name") or "App",
                        "package_name": item.get("package_name") or "",
                        "total_assets": item.get("asset_count") or item.get("total_assets") or 0,
                    }
                    for item in items
                ],
            }

    async def start_run(self, req: StartRunRequest) -> dict[str, Any]:
        """Start an asynchronous load test run and return initial metadata."""
        if len(self._runs) >= _MAX_RUN_HISTORY and self._run_order:
            oldest_id = self._run_order[0]
            old_run = self._runs.get(oldest_id)
            if old_run and old_run.status != "running":
                self._run_order.popleft()
                self._runs.pop(oldest_id, None)

        run_id = uuid.uuid4().hex[:12]
        run = RunState(run_id=run_id, config=req, status="running", started_at_monotonic=time.perf_counter())
        self._runs[run_id] = run
        self._run_order.append(run_id)
        run.task = asyncio.create_task(self._execute_run(run))
        return self.build_snapshot(run)

    async def stop_run(self, run_id: str) -> dict[str, Any]:
        run = self._get_run_or_404(run_id)
        run.user_stopped = True
        run.stop_event.set()
        if run.status == "running" and run.task:
            try:
                await asyncio.wait_for(asyncio.shield(run.task), timeout=2.5)
            except asyncio.TimeoutError:
                pass
        return self.build_snapshot(run)

    def list_runs(self) -> list[dict[str, Any]]:
        return [
            {
                "run_id": self._runs[rid].run_id,
                "status": self._runs[rid].status,
                "scenario": self._runs[rid].config.scenario,
                "base_url": self._runs[rid].config.base_url,
                "apps_count": len(self._runs[rid].config.apps),
                "total_requests": self._runs[rid].total_requests,
                "created_at": self._runs[rid].created_at,
                "elapsed_seconds": round(self._runs[rid].elapsed_seconds, 2),
            }
            for rid in reversed(self._run_order)
            if rid in self._runs
        ]

    def _get_run_or_404(self, run_id: str) -> RunState:
        run = self._runs.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return run

    async def _single_probe(self, client: httpx.AsyncClient, url: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            resp = await client.get(url)
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body: Any = None
            try:
                body = resp.json()
            except Exception:
                body = resp.text[:160]
            return {
                "ok": resp.status_code < 400,
                "status_code": resp.status_code,
                "latency_ms": ms,
                "body": body,
            }
        except Exception as exc:
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "error": str(exc),
            }

    async def _discover_app_context(
        self, client: httpx.AsyncClient, base_url: str, target: AppTargetInput
    ) -> DiscoveredAppContext:
        ctx = DiscoveredAppContext(target=target, masked_key=_mask_api_key(target.api_key))
        headers = {"X-API-Key": target.api_key}
        iid = target.instance_id

        try:
            cat_resp, assets_resp, full_cat_resp, compact_cat_resp = await asyncio.gather(
                client.get(f"{base_url}/api/v1/instance/{iid}/categories", params={"page": 1, "page_size": 50}, headers=headers),
                client.get(
                    f"{base_url}/api/v1/instance/{iid}/assets",
                    params={"page": 1, "page_size": 50, "compact": "true", "include_total": "true"},
                    headers=headers,
                ),
                client.get(f"{base_url}/api/v1/instance/{iid}/catalog", params={"compact": "false"}, headers=headers),
                client.get(f"{base_url}/api/v1/instance/{iid}/catalog", params={"compact": "true"}, headers=headers),
            )

            for r in (cat_resp, assets_resp, compact_cat_resp):
                if r.status_code == 401 or r.status_code == 403:
                    ctx.probe_error = f"HTTP {r.status_code} (check API key/instance scope)"
                    return ctx

            if cat_resp.status_code == 200:
                cat_items = _extract_items(cat_resp.json(), ("items", "categories", "data"))
                ctx.category_ids = [str(c.get("id") or c.get("_id")) for c in cat_items if c.get("id") or c.get("_id")]
                ctx.total_categories = int(cat_resp.headers.get("x-total-count") or len(ctx.category_ids))

            if assets_resp.status_code == 200:
                a_items = _extract_items(assets_resp.json(), ("items", "assets", "data"))
                ctx.asset_ids = [str(a.get("id") or a.get("_id")) for a in a_items if a.get("id") or a.get("_id")]
                x_total = assets_resp.headers.get("x-total-count")
                if x_total and x_total.lstrip("-").isdigit() and int(x_total) >= 0:
                    ctx.total_assets = int(x_total)
                else:
                    ctx.total_assets = len(ctx.asset_ids)
                _extract_media_urls(a_items, ctx.media_urls, limit=60)

            if full_cat_resp.status_code == 200:
                ctx.catalog_bytes = len(full_cat_resp.content)
                _extract_media_urls(full_cat_resp.json(), ctx.media_urls, limit=80)
                if not ctx.catalog_etag:
                    ctx.catalog_etag = full_cat_resp.headers.get("etag")

            if compact_cat_resp.status_code == 200:
                ctx.compact_catalog_bytes = len(compact_cat_resp.content)
                if not ctx.catalog_etag:
                    ctx.catalog_etag = compact_cat_resp.headers.get("etag")
                _extract_media_urls(compact_cat_resp.json(), ctx.media_urls, limit=80)
        except Exception as exc:
            ctx.probe_error = str(exc)

        return ctx

    async def _execute_run(self, run: RunState) -> None:
        cfg = run.config
        max_conns = cfg.concurrency if cfg.scenario != "step_ramp" else max(cfg.stage_concurrencies)
        try:
            async with self._build_client(cfg.request_timeout_seconds, max_conns=max_conns) as client:
                run.contexts = list(
                    await asyncio.gather(
                        *[self._discover_app_context(client, cfg.base_url, app_cfg) for app_cfg in cfg.apps]
                    )
                )
                valid_contexts = [c for c in run.contexts if not c.probe_error]
                if not valid_contexts:
                    # Fall back to configured targets even if discovery failed so HTTP status errors are observable
                    valid_contexts = run.contexts

                health_task = asyncio.create_task(self._health_monitor_loop(run, client))
                try:
                    if cfg.scenario == "step_ramp":
                        await self._run_step_ramp(run, client, valid_contexts)
                    else:
                        await self._run_constant_load(
                            run,
                            client,
                            valid_contexts,
                            concurrency=cfg.concurrency,
                            duration_s=float(cfg.duration_seconds),
                        )
                finally:
                    run.stop_event.set()
                    await health_task

            run.elapsed_seconds = time.perf_counter() - run.started_at_monotonic
            run.status = "stopped" if run.user_stopped else "completed"
        except Exception as exc:
            run.status = "failed"
            run.error_message = str(exc)
            run.elapsed_seconds = time.perf_counter() - run.started_at_monotonic
        finally:
            run.finished_at = datetime.now(timezone.utc).isoformat()

    async def _health_monitor_loop(self, run: RunState, client: httpx.AsyncClient) -> None:
        cfg = run.config
        while not run.stop_event.is_set():
            elapsed = round(time.perf_counter() - run.started_at_monotonic, 2)
            health_probe, ready_probe = await asyncio.gather(
                self._single_probe(client, f"{cfg.base_url}/health"),
                self._single_probe(client, f"{cfg.base_url}/ready"),
            )
            db_status = "unknown"
            if isinstance(ready_probe.get("body"), dict):
                db_status = str(ready_probe["body"].get("database") or ready_probe["body"].get("status") or "unknown")
            run.health_timeline.append(
                {
                    "t": elapsed,
                    "health_ok": health_probe["ok"],
                    "health_ms": health_probe["latency_ms"],
                    "ready_ok": ready_probe["ok"],
                    "ready_ms": ready_probe["latency_ms"],
                    "database": db_status,
                    "host": _read_local_host_metrics(),
                }
            )
            try:
                await asyncio.wait_for(run.stop_event.wait(), timeout=cfg.health_poll_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _run_constant_load(
        self,
        run: RunState,
        client: httpx.AsyncClient,
        contexts: list[DiscoveredAppContext],
        *,
        concurrency: int,
        duration_s: float,
    ) -> None:
        run.current_concurrency = concurrency
        deadline = time.perf_counter() + duration_s
        weighted_pool = [ctx for ctx in contexts for _ in range(ctx.target.weight)] or contexts
        stage_stop = asyncio.Event()

        async def _worker(worker_idx: int) -> None:
            rng = random.Random(worker_idx + 17)
            etag_cache: dict[str, str] = {}
            while not run.stop_event.is_set() and not stage_stop.is_set():
                if time.perf_counter() >= deadline:
                    break
                if run.config.max_requests and run.total_requests >= run.config.max_requests:
                    run.stop_event.set()
                    break
                ctx = rng.choice(weighted_pool)
                await self._execute_single_operation(run, client, ctx, rng, etag_cache)

        workers = [asyncio.create_task(_worker(i)) for i in range(concurrency)]
        await asyncio.gather(*workers)

    async def _run_step_ramp(
        self,
        run: RunState,
        client: httpx.AsyncClient,
        contexts: list[DiscoveredAppContext],
    ) -> None:
        cfg = run.config
        for conc in cfg.stage_concurrencies:
            if run.stop_event.is_set():
                break
            start_reqs = run.total_requests
            start_err = run.status_5xx + run.network_errors
            start_429 = run.status_429
            lat_snapshot_start = len(run.latencies_reservoir)
            t_stage_start = time.perf_counter()

            await self._run_constant_load(
                run,
                client,
                contexts,
                concurrency=conc,
                duration_s=float(cfg.stage_duration_seconds),
            )
            stage_elapsed = max(0.01, time.perf_counter() - t_stage_start)
            stage_reqs = run.total_requests - start_reqs
            stage_err = (run.status_5xx + run.network_errors) - start_err
            stage_429 = run.status_429 - start_429
            # Take trailing window latencies proportional to stage request count
            recent_slice = list(run.latencies_reservoir)[-max(1, min(stage_reqs, len(run.latencies_reservoir) - lat_snapshot_start or stage_reqs)):]
            recent_sorted = sorted(recent_slice) if recent_slice else []
            run.stage_summaries.append(
                {
                    "concurrency": conc,
                    "duration_s": round(stage_elapsed, 2),
                    "requests": stage_reqs,
                    "rps": round(stage_reqs / stage_elapsed, 1),
                    "p50_ms": _percentile(recent_sorted, 50),
                    "p95_ms": _percentile(recent_sorted, 95),
                    "p99_ms": _percentile(recent_sorted, 99),
                    "rate_limited_429": stage_429,
                    "errors_5xx_net": stage_err,
                }
            )
            if cfg.max_requests and run.total_requests >= cfg.max_requests:
                break

    async def _execute_single_operation(
        self,
        run: RunState,
        client: httpx.AsyncClient,
        ctx: DiscoveredAppContext,
        rng: random.Random,
        etag_cache: dict[str, str],
    ) -> None:
        cfg = run.config
        iid = ctx.target.instance_id
        headers: dict[str, str] = {"X-API-Key": ctx.target.api_key}
        if cfg.simulate_unique_ips:
            uid = rng.randint(1, cfg.virtual_user_ip_pool)
            headers["X-Forwarded-For"] = f"10.{(uid >> 16) & 255}.{(uid >> 8) & 255}.{max(1, uid & 255)}"

        op_name, url, params, method, json_body = self._choose_operation(run, ctx, rng, headers, etag_cache)
        t0 = time.perf_counter()
        status_code: int | None = None
        byte_len = 0
        try:
            if method == "POST":
                resp = await client.post(url, params=params, headers=headers, json=json_body)
            else:
                resp = await client.get(url, params=params, headers=headers)
            status_code = resp.status_code
            byte_len = len(resp.content)

            if status_code == 200:
                etag_val = resp.headers.get("etag")
                if etag_val and op_name in ("GET /catalog", "GET /categories", "GET /assets"):
                    etag_cache[f"{iid}:{op_name}"] = etag_val
                if op_name.startswith("GET /static"):
                    self._inspect_media_headers(run, url, resp)
            elif status_code >= 500 or (status_code == 404 and len(run.recent_errors) < 5):
                run.recent_errors.append(f"HTTP {status_code} on {op_name} ({ctx.target.label})")
        except Exception as exc:
            run.recent_errors.append(f"{type(exc).__name__} on {op_name}: {str(exc)[:100]}")

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self._record_sample(run, op_name, status_code, latency_ms, byte_len)

    def _choose_operation(
        self,
        run: RunState,
        ctx: DiscoveredAppContext,
        rng: random.Random,
        headers: dict[str, str],
        etag_cache: dict[str, str],
    ) -> tuple[str, str, dict[str, Any] | None, str, dict[str, Any] | None]:
        cfg = run.config
        base = cfg.base_url
        iid = ctx.target.instance_id
        compact_str = "true" if cfg.use_compact_mode else "false"
        total_str = "false" if cfg.skip_exact_totals else "true"
        max_page = max(1, (ctx.total_assets // cfg.page_size) + 1)

        if cfg.scenario == "media_cdn_cache" and ctx.media_urls:
            media_url = rng.choice(ctx.media_urls)
            full_media_url = media_url if media_url.startswith(("http://", "https://")) else f"{base}{media_url}"
            return "GET /static media", full_media_url, None, "GET", None

        roll = rng.random()
        if cfg.scenario == "catalog_cold_and_warm":
            use_warm = (roll * 100.0) < cfg.warm_etag_ratio_pct
            cached_etag = etag_cache.get(f"{iid}:GET /catalog") or ctx.catalog_etag
            if use_warm and cached_etag:
                headers["If-None-Match"] = cached_etag
                return "GET /catalog (304/warm)", f"{base}/api/v1/instance/{iid}/catalog", {"compact": compact_str}, "GET", None
            return "GET /catalog", f"{base}/api/v1/instance/{iid}/catalog", {"compact": compact_str}, "GET", None

        # Balanced mobile traffic mix for heavy_30k_browse / multi_app_millions / step_ramp
        if cfg.include_media_fetch and ctx.media_urls and roll < 0.25:
            media_url = rng.choice(ctx.media_urls)
            full_media_url = media_url if media_url.startswith(("http://", "https://")) else f"{base}{media_url}"
            return "GET /static media", full_media_url, None, "GET", None

        if roll < 0.45:
            cached_etag = etag_cache.get(f"{iid}:GET /catalog") or ctx.catalog_etag
            if (rng.random() * 100.0) < cfg.warm_etag_ratio_pct and cached_etag:
                headers["If-None-Match"] = cached_etag
                return "GET /catalog (304/warm)", f"{base}/api/v1/instance/{iid}/catalog", {"compact": compact_str}, "GET", None
            return "GET /catalog", f"{base}/api/v1/instance/{iid}/catalog", {"compact": compact_str}, "GET", None

        if roll < 0.72:
            page = rng.randint(1, min(max_page, 50))
            params: dict[str, Any] = {
                "page": page,
                "page_size": cfg.page_size,
                "compact": compact_str,
                "include_total": total_str,
            }
            if ctx.category_ids and rng.random() < 0.5:
                params["categoryId"] = rng.choice(ctx.category_ids)
            return "GET /assets", f"{base}/api/v1/instance/{iid}/assets", params, "GET", None

        if roll < 0.86:
            return (
                "GET /categories",
                f"{base}/api/v1/instance/{iid}/categories",
                {"page": 1, "page_size": 50},
                "GET",
                None,
            )

        if roll < 0.96 and ctx.asset_ids:
            aid = rng.choice(ctx.asset_ids)
            return "GET /assets/{id}", f"{base}/api/v1/instance/{iid}/assets/{aid}", None, "GET", None

        if cfg.allow_write_tracking and ctx.asset_ids:
            aid = rng.choice(ctx.asset_ids)
            return (
                "POST /track/batch",
                f"{base}/api/v1/instance/{iid}/track/batch",
                None,
                "POST",
                {"events": [{"assetId": aid, "event": "view", "count": 1}]},
            )

        return (
            "GET /assets",
            f"{base}/api/v1/instance/{iid}/assets",
            {"page": 1, "page_size": cfg.page_size, "compact": compact_str, "include_total": total_str},
            "GET",
            None,
        )

    def _inspect_media_headers(self, run: RunState, url: str, resp: httpx.Response) -> None:
        findings = run.media_header_findings
        if "v=" in url:
            findings["versioned_q_v"] += 1
        cc = (resp.headers.get("cache-control") or "").lower()
        if "immutable" in cc:
            findings["immutable_header"] += 1
        if "public" in cc and "s-maxage=" in cc:
            findings["public_cdn_smaxage"] += 1
        if not cc or "no-cache" in cc or "no-store" in cc:
            findings["no_cache_or_missing"] += 1
        ce = (resp.headers.get("content-encoding") or "").lower()
        lower_path = url.split("?")[0].lower()
        if "gzip" in ce and lower_path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm")):
            findings["gzipped_binary_media"] += 1

    def _record_sample(
        self,
        run: RunState,
        op_name: str,
        status_code: int | None,
        latency_ms: float,
        byte_len: int,
    ) -> None:
        run.total_requests += 1
        run.bytes_received += byte_len
        run.latency_sum_ms += latency_ms
        run.latencies_reservoir.append(latency_ms)

        if status_code is None:
            run.network_errors += 1
        elif status_code == 304:
            run.status_304 += 1
        elif 200 <= status_code < 300:
            run.status_2xx += 1
        elif status_code == 429:
            run.status_429 += 1
        elif 400 <= status_code < 500:
            run.status_4xx += 1
        else:
            run.status_5xx += 1

        ep = run.endpoint_stats.get(op_name)
        if ep is None:
            ep = EndpointStats(name=op_name)
            run.endpoint_stats[op_name] = ep
        ep.record(status_code, latency_ms, byte_len)

        sec_idx = int(max(0.0, time.perf_counter() - run.started_at_monotonic))
        bucket = run.second_buckets.get(sec_idx)
        if bucket is None:
            if len(run.second_buckets) >= _MAX_SERIES_POINTS:
                oldest = min(run.second_buckets)
                del run.second_buckets[oldest]
            bucket = ActiveSecondBucket(second_idx=sec_idx, active_concurrency=run.current_concurrency)
            run.second_buckets[sec_idx] = bucket

        bucket.active_concurrency = run.current_concurrency
        bucket.requests += 1
        bucket.bytes_received += byte_len
        bucket.latencies_ms.append(latency_ms)
        if status_code is None or status_code >= 500 or (400 <= status_code < 500 and status_code != 429):
            bucket.errors += 1
        elif status_code == 429:
            bucket.rate_limited_429 += 1
        elif status_code == 304:
            bucket.cached_304 += 1
        else:
            bucket.ok_2xx += 1

    def compute_capacity_projection(
        self, run: RunState, overrides: ProjectionAssumptions | None = None
    ) -> dict[str, Any]:
        """Project origin-only and ETag+CDN edge-cached DAU/MAU scalability from observed throughput."""
        assumptions = overrides or run.config.projection
        elapsed = run.elapsed_seconds if run.status != "running" else max(0.5, time.perf_counter() - run.started_at_monotonic)
        elapsed = max(0.2, elapsed)

        successful = run.status_2xx + run.status_304
        observed_rps = round(run.total_requests / elapsed, 2)
        success_rps = round(successful / elapsed, 2)
        # Apply 70% sustained headroom factor for tail-latency safety
        safe_origin_rps = round(success_rps * 0.70, 2)

        vals = sorted(run.latencies_reservoir)
        p95 = _percentile(vals, 95)
        latency_penalty = min(1.0, assumptions.sla_p95_ms / max(p95, 1.0)) if p95 > assumptions.sla_p95_ms else 1.0
        sla_adjusted_rps = round(safe_origin_rps * latency_penalty, 2)

        # Effective client requests served per origin request with ETag + CDN cache hit rate
        api_miss_ratio = max(0.05, 1.0 - (assumptions.etag_304_hit_ratio_pct / 100.0))
        # Typically ~75% of mobile traffic is media/thumbs + ~25% catalog/assets JSON
        media_miss_ratio = max(0.005, 1.0 - (assumptions.cdn_media_offload_pct / 100.0))
        blended_origin_fraction = (0.25 * api_miss_ratio) + (0.75 * media_miss_ratio)
        offload_multiplier = round(1.0 / max(0.02, blended_origin_fraction), 2)

        avg_rps_per_dau = assumptions.requests_per_dau_per_day / 86400.0
        peak_rps_per_dau = avg_rps_per_dau * assumptions.peak_to_avg_ratio
        dau_fraction = max(0.001, assumptions.dau_of_mau_pct / 100.0)

        origin_only_dau = int(sla_adjusted_rps / max(1e-9, peak_rps_per_dau))
        origin_only_mau = int(origin_only_dau / dau_fraction)

        with_cdn_rps = round(sla_adjusted_rps * offload_multiplier, 1)
        with_cdn_dau = int(with_cdn_rps / max(1e-9, peak_rps_per_dau))
        with_cdn_mau = int(with_cdn_dau / dau_fraction)

        verdict = "READY_FOR_MILLIONS" if with_cdn_mau >= 1_000_000 and (run.status_5xx + run.network_errors) == 0 else (
            "NEEDS_CDN_OR_SCALING" if origin_only_mau < 1_000_000 else "HEALTHY_HIGH_CAPACITY"
        )

        return {
            "verdict": verdict,
            "observed_total_rps": observed_rps,
            "observed_success_rps": success_rps,
            "sla_safe_origin_rps": sla_adjusted_rps,
            "cdn_etag_offload_multiplier": offload_multiplier,
            "effective_client_rps_with_cdn": with_cdn_rps,
            "origin_only_estimated_dau": origin_only_dau,
            "origin_only_estimated_mau": origin_only_mau,
            "with_cdn_estimated_dau": with_cdn_dau,
            "with_cdn_estimated_mau": with_cdn_mau,
            "assumptions": assumptions.model_dump(),
        }

    def build_diagnostics(self, run: RunState) -> list[dict[str, str]]:
        """Identify actionable bottlenecks from status codes, tail latencies, and cache headers."""
        notes: list[dict[str, str]] = []
        total = max(1, run.total_requests)
        rate_429_pct = (run.status_429 / total) * 100.0
        err_pct = ((run.status_5xx + run.network_errors) / total) * 100.0
        vals = sorted(run.latencies_reservoir)
        p95 = _percentile(vals, 95)

        if rate_429_pct >= 5.0:
            notes.append(
                {
                    "level": "warn",
                    "title": f"Rate Limiting Triggered ({round(rate_429_pct, 1)}% HTTP 429)",
                    "detail": (
                        "Requests hit user IP or app surge ceiling. Enable X-Forwarded-For IP simulation "
                        "or raise rate_limit_per_min / app_surge_ceiling_per_min if simulating >10k req/min on origin."
                    ),
                }
            )
        if err_pct > 1.0:
            notes.append(
                {
                    "level": "error",
                    "title": f"High Origin Error Rate ({round(err_pct, 1)}% 5xx/network)",
                    "detail": "Check Uvicorn worker count, MongoDB connection pool exhaustion, or request timeouts.",
                }
            )
        if p95 > run.config.projection.sla_p95_ms:
            notes.append(
                {
                    "level": "warn",
                    "title": f"Tail Latency Above SLA (p95={p95}ms > {run.config.projection.sla_p95_ms}ms)",
                    "detail": "Run multiple Uvicorn workers, verify ?compact=true & ?include_total=false, and enable CDN edge caching.",
                }
            )

        mh = run.media_header_findings
        if mh["gzipped_binary_media"] > 0:
            notes.append(
                {
                    "level": "warn",
                    "title": "Binary Media Returned GZip-Compressed",
                    "detail": "Pre-compressed PNG/JPG/WebP/MP4 should skip GZip to save CPU.",
                }
            )
        if mh["no_cache_or_missing"] > 0 and mh["immutable_header"] == 0:
            notes.append(
                {
                    "level": "warn",
                    "title": "Media URLs Missing Immutable Cache Headers",
                    "detail": "Run scripts/backfill_media_version_urls.py so images carry ?v=<hash> and Cache-Control: immutable.",
                }
            )
        if mh["immutable_header"] > 0:
            notes.append(
                {
                    "level": "ok",
                    "title": "Immutable Media Caching Active",
                    "detail": f"Observed {mh['immutable_header']} media responses with immutable Cache-Control.",
                }
            )
        if not notes:
            notes.append(
                {
                    "level": "ok",
                    "title": "Server Healthy Within Configured SLA",
                    "detail": f"0% 5xx/network errors with p95={p95}ms across {run.total_requests:,} requests.",
                }
            )
        return notes

    def build_snapshot(self, run: RunState) -> dict[str, Any]:
        elapsed = run.elapsed_seconds if run.status != "running" else max(0.01, time.perf_counter() - run.started_at_monotonic)
        vals = sorted(run.latencies_reservoir)
        avg_ms = round(run.latency_sum_ms / run.total_requests, 2) if run.total_requests else 0.0
        series = [run.second_buckets[k].to_dict() for k in sorted(run.second_buckets)]
        return {
            "run_id": run.run_id,
            "status": run.status,
            "error_message": run.error_message,
            "created_at": run.created_at,
            "finished_at": run.finished_at,
            "elapsed_seconds": round(elapsed, 2),
            "config": {
                "base_url": run.config.base_url,
                "scenario": run.config.scenario,
                "concurrency": run.config.concurrency,
                "duration_seconds": run.config.duration_seconds,
                "simulate_unique_ips": run.config.simulate_unique_ips,
                "use_compact_mode": run.config.use_compact_mode,
                "skip_exact_totals": run.config.skip_exact_totals,
                "allow_write_tracking": run.config.allow_write_tracking,
                "apps": [
                    {
                        "label": app_cfg.label,
                        "instance_id": app_cfg.instance_id,
                        "api_key_masked": _mask_api_key(app_cfg.api_key),
                    }
                    for app_cfg in run.config.apps
                ],
            },
            "summary": {
                "total_requests": run.total_requests,
                "rps": round(run.total_requests / max(0.05, elapsed), 2),
                "ok_2xx": run.status_2xx,
                "cached_304": run.status_304,
                "rate_limited_429": run.status_429,
                "client_err_4xx": run.status_4xx,
                "server_err_5xx": run.status_5xx,
                "network_errors": run.network_errors,
                "error_rate_pct": round(((run.status_5xx + run.network_errors) / max(1, run.total_requests)) * 100.0, 2),
                "mb_transferred": round(run.bytes_received / (1024 * 1024), 3),
                "avg_ms": avg_ms,
                "p50_ms": _percentile(vals, 50),
                "p95_ms": _percentile(vals, 95),
                "p99_ms": _percentile(vals, 99),
                "current_concurrency": run.current_concurrency,
            },
            "discovered_apps": [
                {
                    "label": c.target.label,
                    "instance_id": c.target.instance_id,
                    "total_assets": c.total_assets,
                    "total_categories": c.total_categories,
                    "catalog_bytes": c.catalog_bytes,
                    "compact_catalog_bytes": c.compact_catalog_bytes,
                    "probe_error": c.probe_error,
                }
                for c in run.contexts
            ],
            "endpoints": [ep.to_dict() for ep in sorted(run.endpoint_stats.values(), key=lambda e: e.requests, reverse=True)],
            "series": series,
            "stage_summaries": run.stage_summaries,
            "health_timeline": list(run.health_timeline),
            "media_headers": dict(run.media_header_findings),
            "capacity_projection": self.compute_capacity_projection(run),
            "diagnostics": self.build_diagnostics(run),
            "recent_errors": list(run.recent_errors),
        }


def create_speed_tester_app(
    transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
) -> FastAPI:
    """Create the standalone Server Health & Million-User Scale Speed Tester FastAPI app."""
    tester_app = FastAPI(
        title="Server Health & Scale Speed Tester",
        description="Standalone WebUI load generator and health monitor for live deployments.",
        version="1.0.0",
    )
    manager = SpeedTestManager(transport_factory=transport_factory)
    tester_app.state.speed_manager = manager

    @tester_app.get("/", include_in_schema=False)
    async def ui_home() -> FileResponse:
        return FileResponse(str(_UI_FILE), headers={"Cache-Control": "no-store"})

    @tester_app.get("/health")
    async def tester_health() -> dict[str, str]:
        return {"status": "ok", "tool": "speed_tester"}

    @tester_app.post("/api/probe")
    async def probe_target_endpoint(payload: ProbeRequest) -> dict[str, Any]:
        return await manager.probe_target(payload)

    @tester_app.post("/api/discover-apps")
    async def discover_apps_endpoint(payload: DiscoverAppsRequest) -> dict[str, Any]:
        return await manager.discover_apps(payload)

    @tester_app.get("/api/runs")
    async def list_runs_endpoint() -> dict[str, Any]:
        return {"runs": manager.list_runs()}

    @tester_app.post("/api/runs/start")
    async def start_run_endpoint(payload: StartRunRequest) -> dict[str, Any]:
        return await manager.start_run(payload)

    @tester_app.get("/api/runs/{run_id}")
    async def get_run_endpoint(run_id: str) -> dict[str, Any]:
        run = manager._get_run_or_404(run_id)
        return manager.build_snapshot(run)

    @tester_app.post("/api/runs/{run_id}/stop")
    async def stop_run_endpoint(run_id: str) -> dict[str, Any]:
        return await manager.stop_run(run_id)

    @tester_app.post("/api/runs/{run_id}/project")
    async def reproject_capacity_endpoint(run_id: str, assumptions: ProjectionAssumptions) -> dict[str, Any]:
        run = manager._get_run_or_404(run_id)
        return manager.compute_capacity_projection(run, assumptions)

    @tester_app.get("/api/runs/{run_id}/stream")
    async def stream_run_endpoint(run_id: str, interval: float = Query(default=0.75, ge=0.25, le=5.0)) -> StreamingResponse:
        run = manager._get_run_or_404(run_id)

        async def _event_stream():
            while True:
                snap = manager.build_snapshot(run)
                yield f"data: {json.dumps(snap)}\n\n"
                if run.status in ("completed", "stopped", "failed"):
                    break
                await asyncio.sleep(interval)

        return StreamingResponse(_event_stream(), media_type="text/event-stream")

    @tester_app.get("/api/runs/{run_id}/report")
    async def download_report_endpoint(run_id: str) -> JSONResponse:
        run = manager._get_run_or_404(run_id)
        snap = manager.build_snapshot(run)
        return JSONResponse(
            content=snap,
            headers={"Content-Disposition": f'attachment; filename="speed-report-{run_id}.json"'},
        )

    return tester_app


app = create_speed_tester_app()
