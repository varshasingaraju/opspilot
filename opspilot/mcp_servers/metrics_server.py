"""MCP server: answers questions about ShopLite's metrics by asking Prometheus.

All tools are read-only. Each one returns a small, labelled, rounded answer, so
the LLM reads a short table instead of raw Prometheus output.

Try it on its own:
    uv run python tools/try_mcp.py metrics                    # list the tools
    uv run python tools/try_mcp.py metrics service_overview   # call one
"""

import math
from datetime import datetime, timezone

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from opspilot.config import CPU_LIMIT_CORES, MEMORY_LIMIT_MB, PROMETHEUS_URL, SERVICES
from opspilot.mcp_servers import check_service

server = MCPServer(
    name="opspilot-metrics",
    log_level="WARNING",  # keep stderr quiet: only real problems
    instructions="Read-only tools for ShopLite's metrics, from Prometheus. Start with service_overview.",
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

# PromQL for each metric you can ask metric_history about. {s} is the service name.
HISTORY_QUERIES = {
    "error_percent": '100 * (sum(rate(http_requests_total{{service="{s}", status=~"5.."}}[1m])) or vector(0))'
    ' / sum(rate(http_requests_total{{service="{s}"}}[1m]))',
    "requests_per_second": 'sum(rate(http_requests_total{{service="{s}"}}[1m]))',
    "p95_latency_seconds": 'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{service="{s}"}}[1m])))',
    "cpu_cores": 'rate(process_cpu_seconds_total{{service="{s}"}}[1m])',
    "memory_mb": 'process_resident_memory_bytes{{service="{s}"}} / 1048576',
}


async def _prometheus(path: str, params: dict) -> list[dict]:
    """Ask Prometheus's HTTP API and return the "result" list, or a clear ToolError."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            reply = await client.get(f"{PROMETHEUS_URL}{path}", params=params)
    except httpx.HTTPError as exc:
        raise ToolError(f"Prometheus is not reachable at {PROMETHEUS_URL}: {type(exc).__name__}")
    if reply.status_code != 200:
        raise ToolError(f"Prometheus rejected the query: {reply.json().get('error', reply.text[:200])}")
    return reply.json()["data"]["result"]


async def _query(promql: str) -> list[dict]:
    """Run an instant PromQL query. Returns [{"labels": {...}, "value": float}, ...]."""
    results = await _prometheus("/api/v1/query", {"query": promql})
    return [{"labels": r["metric"], "value": float(r["value"][1])} for r in results]


def _round(value: float | None, digits: int = 3) -> float | None:
    """Round for readability; NaN (e.g. no traffic to divide by) becomes None."""
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round(value, digits)


def _by_service(rows: list[dict]) -> dict[str, float]:
    return {r["labels"].get("service"): r["value"] for r in rows}


@server.tool(annotations=READ_ONLY)
async def service_overview(minutes: int = 2) -> dict:
    """Health of every ShopLite service over the last few minutes: reachable or not, requests per
    second, error percent, 95th-percentile response time, CPU and memory use against their limits.
    The best first look during an incident."""
    window = f"{minutes}m"
    up = _by_service(await _query('up{job="shoplite"}'))
    rps = _by_service(await _query(f"sum by (service) (rate(http_requests_total[{window}]))"))
    errors = _by_service(await _query(f'sum by (service) (rate(http_requests_total{{status=~"5.."}}[{window}]))'))
    p95 = _by_service(
        await _query(f"histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[{window}])))")
    )
    cpu = _by_service(await _query(f'rate(process_cpu_seconds_total{{job="shoplite"}}[{window}])'))
    memory = _by_service(await _query('process_resident_memory_bytes{job="shoplite"}'))

    services = []
    for name in SERVICES:
        total = rps.get(name)
        services.append(
            {
                "service": name,
                "reachable": up.get(name) == 1,
                "requests_per_second": _round(total, 2),
                "error_percent": _round(100 * errors.get(name, 0) / total, 1) if total else None,
                "p95_latency_seconds": _round(p95.get(name)),
                "cpu_cores_used": _round(cpu.get(name), 2),
                "cpu_limit_cores": CPU_LIMIT_CORES,
                "memory_mb": _round(memory[name] / 1048576, 1) if name in memory else None,
                "memory_limit_mb": MEMORY_LIMIT_MB,
            }
        )
    return {"window_minutes": minutes, "services": services}


@server.tool(annotations=READ_ONLY)
async def current_health() -> dict:
    """Is the problem STILL happening? Error percent, 95th-percentile latency and CPU of every
    service over only the last 30 seconds, plus whether each service is reachable. Alarms look at
    a longer window and can keep firing after a problem has ended; check this before blaming a
    cause or proposing a fix."""
    up = _by_service(await _query('up{job="shoplite"}'))
    rps = _by_service(await _query("sum by (service) (rate(http_requests_total[30s]))"))
    errors = _by_service(await _query('sum by (service) (rate(http_requests_total{status=~"5.."}[30s]))'))
    p95 = _by_service(
        await _query("histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[30s])))")
    )
    cpu = _by_service(await _query('rate(process_cpu_seconds_total{job="shoplite"}[30s])'))
    services, problems = [], []
    for name in SERVICES:
        error_pct = _round(100 * errors.get(name, 0) / rps[name], 1) if rps.get(name) else None
        info = {"service": name, "reachable": up.get(name) == 1, "error_percent": error_pct,
                "p95_latency_seconds": _round(p95.get(name)), "cpu_cores_used": _round(cpu.get(name), 2)}
        services.append(info)
        if not info["reachable"]:
            problems.append(f"{name} is unreachable")
        if (error_pct or 0) >= 5:
            problems.append(f"{name} errors at {error_pct}%")
        if (info["cpu_cores_used"] or 0) >= 0.45:
            problems.append(f"{name} CPU at {info['cpu_cores_used']} of {CPU_LIMIT_CORES} cores")
    return {"window_seconds": 30, "healthy_now": not problems, "problems_now": problems, "services": services}


@server.tool(annotations=READ_ONLY)
async def service_errors(service: str, minutes: int = 2) -> dict:
    """Where a service's errors come from. Shows its requests per second by endpoint and HTTP status,
    and the outcome of every call it makes to other services (ok, timeout, connection_error,
    http_5xx, http_4xx). A caller with many 'timeout' or 'connection_error' calls to one target
    points at that target."""
    check_service(service)
    window = f"{minutes}m"
    requests = await _query(f'sum by (path, status) (rate(http_requests_total{{service="{service}"}}[{window}]))')
    calls = await _query(f'sum by (target, outcome) (rate(downstream_requests_total{{service="{service}"}}[{window}]))')
    return {
        "service": service,
        "window_minutes": minutes,
        "requests": sorted(
            ({"path": r["labels"]["path"], "status": r["labels"]["status"], "per_second": _round(r["value"], 2)} for r in requests),
            key=lambda row: (row["path"], row["status"]),
        ),
        "calls_to_other_services": sorted(
            ({"target": r["labels"]["target"], "outcome": r["labels"]["outcome"], "per_second": _round(r["value"], 2)} for r in calls),
            key=lambda row: (row["target"], row["outcome"]),
        ),
    }


@server.tool(annotations=READ_ONLY)
async def service_latency(service: str, minutes: int = 2) -> dict:
    """How slow a service is: median and 95th-percentile response time per endpoint, plus how long
    it spends waiting for each service it calls. Compare a dependency's own latency with the
    caller's timeout setting to tell 'the dependency is slow' from 'the timeout is too short'."""
    check_service(service)
    window = f"{minutes}m"
    rows = []
    for quantile in (0.5, 0.95):
        for r in await _query(
            f'histogram_quantile({quantile}, sum by (path, le) (rate(http_request_duration_seconds_bucket{{service="{service}"}}[{window}])))'
        ):
            rows.append((r["labels"]["path"], quantile, r["value"]))
    endpoints = {}
    for path, quantile, value in rows:
        endpoints.setdefault(path, {"path": path})[f"p{int(quantile * 100)}_seconds"] = _round(value)

    waiting = await _query(
        f'histogram_quantile(0.95, sum by (target, le) (rate(downstream_request_duration_seconds_bucket{{service="{service}"}}[{window}])))'
    )
    return {
        "service": service,
        "window_minutes": minutes,
        "endpoints": list(endpoints.values()),
        "p95_wait_for_other_services_seconds": {r["labels"]["target"]: _round(r["value"]) for r in waiting},
    }


@server.tool(annotations=READ_ONLY)
async def metric_history(service: str, metric: str, minutes: int = 15) -> dict:
    """How one metric of one service changed over time, as up to 30 points (times in UTC).
    Use it to find WHEN a problem started and line that up with recent changes.
    metric is one of: error_percent, requests_per_second, p95_latency_seconds, cpu_cores, memory_mb."""
    check_service(service)
    if metric not in HISTORY_QUERIES:
        raise ToolError(f"unknown metric {metric!r}; choose from {sorted(HISTORY_QUERIES)}")
    end = datetime.now(timezone.utc).timestamp()
    step = max(15, minutes * 60 // 30)
    result = await _prometheus(
        "/api/v1/query_range",
        {"query": HISTORY_QUERIES[metric].format(s=service), "start": end - minutes * 60, "end": end, "step": step},
    )
    points = [
        {"time": datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M:%S"), "value": _round(float(v))}
        for t, v in (result[0]["values"] if result else [])
    ]
    return {"service": service, "metric": metric, "points": points}


@server.tool(annotations=READ_ONLY)
async def run_promql(query: str) -> dict:
    """Advanced: run your own PromQL query against Prometheus (at most 20 results returned).
    Prefer the other tools; use this only for questions they can't answer.
    Useful metrics: http_requests_total, http_request_duration_seconds_bucket,
    downstream_requests_total, downstream_request_duration_seconds_bucket,
    process_cpu_seconds_total, process_resident_memory_bytes, up."""
    rows = await _query(query)
    return {"query": query, "result_count": len(rows), "results": [{**r, "value": _round(r["value"], 4)} for r in rows[:20]]}


if __name__ == "__main__":
    server.run()
