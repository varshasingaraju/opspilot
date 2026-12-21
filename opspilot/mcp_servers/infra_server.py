"""MCP server: what's running, what stopped and why, what changed recently, and two fixes.

Read tools are marked readOnlyHint=True. The two ACTION tools (restart_service,
rollback_setting) are marked destructive. OpsPilot never hands action tools to an
LLM: only the graph's execute step calls them, with exactly the fix a human approved.
They still refuse the most dangerous requests themselves (defense in depth), in case
anything else ever calls them.

Try it:  uv run python tools/try_mcp.py infra list_services
"""

from datetime import datetime, timedelta, timezone

import docker
import httpx
from docker.errors import DockerException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from opspilot.config import COMPOSE_PROJECT, SERVICES
from opspilot.mcp_servers import check_service

server = MCPServer(
    name="opspilot-infra",
    log_level="WARNING",  # keep stderr quiet: only real problems
    instructions="Tools for ShopLite's containers and settings. Start with list_services and recent_changes. "
    "restart_service and rollback_setting change the system and need human approval.",
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
ACTION = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
EXTERNAL = {"bank"}  # an outside provider: we may look, never touch


def _containers() -> dict:
    """Map service name -> Docker container, for every ShopLite service (running or stopped)."""
    try:
        found = docker.from_env().containers.list(all=True, filters={"label": f"com.docker.compose.project={COMPOSE_PROJECT}"})
    except DockerException as exc:
        raise ToolError(f"cannot talk to Docker: {exc}")
    by_service = {c.labels.get("com.docker.compose.service"): c for c in found}
    return {name: by_service[name] for name in SERVICES if name in by_service}


def _time(docker_time: str) -> datetime | None:
    """Docker times look like '2026-09-26T07:10:48.123456789Z'. Unset ones start with year 0001."""
    if not docker_time or docker_time.startswith("0001"):
        return None
    return datetime.fromisoformat(docker_time[:19]).replace(tzinfo=timezone.utc)


def _explain_exit(state: dict) -> str:
    """Turn Docker's exit details into plain words, so the agent doesn't have to guess."""
    code = state.get("ExitCode")
    if state.get("OOMKilled"):
        return "killed by Docker for using more memory than its limit (out of memory)"
    if code == 137:
        return "killed forcefully (SIGKILL), not because of memory"
    if code == 143:
        return "stopped on request (SIGTERM)"
    if code == 0:
        return "exited normally (shut down on purpose)"
    return f"crashed: the application exited with error code {code}"


@server.tool(annotations=READ_ONLY)
def list_services() -> dict:
    """Every ShopLite container: running or stopped, since when, and for stopped ones the exit
    code, whether it was killed for using too much memory, and what that means in plain words.
    Services are NOT restarted automatically, so a crashed service stays down."""
    services = []
    for name, container in _containers().items():
        state = container.attrs["State"]
        host = container.attrs["HostConfig"]
        info = {
            "service": name,
            "status": state["Status"],
            "started_at": state.get("StartedAt", "")[:19] + "Z",
            "restart_count": container.attrs.get("RestartCount", 0),
            "memory_limit_mb": round(host.get("Memory", 0) / 1048576) or None,
            "cpu_limit_cores": host.get("NanoCpus", 0) / 1e9 or None,
        }
        if state["Status"] != "running":
            info.update(
                finished_at=state.get("FinishedAt", "")[:19] + "Z",
                exit_code=state.get("ExitCode"),
                killed_for_memory=state.get("OOMKilled", False),
                what_happened=_explain_exit(state),
            )
        services.append(info)
    return {"checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "services": services}


@server.tool(annotations=READ_ONLY)
def resource_usage(service: str) -> dict:
    """Live CPU and memory use of a service's container, measured by Docker itself. Unlike the
    metrics server, this still works when the application is too busy to answer Prometheus."""
    check_service(service)
    container = _containers().get(service)
    if container is None or container.status != "running":
        raise ToolError(f"{service} is not running, so it has no live usage; see list_services")
    stats = container.stats(stream=False)
    cpu_delta = stats["cpu_stats"]["cpu_usage"]["total_usage"] - stats["precpu_stats"]["cpu_usage"]["total_usage"]
    system_delta = stats["cpu_stats"].get("system_cpu_usage", 0) - stats["precpu_stats"].get("system_cpu_usage", 0)
    cpus = stats["cpu_stats"].get("online_cpus", 1)
    memory = stats["memory_stats"]
    return {
        "service": service,
        "cpu_cores_used": round(cpu_delta / system_delta * cpus, 2) if system_delta > 0 else None,
        "cpu_limit_cores": container.attrs["HostConfig"].get("NanoCpus", 0) / 1e9,
        "memory_mb": round(memory.get("usage", 0) / 1048576, 1),
        "memory_limit_mb": round(memory.get("limit", 0) / 1048576),
    }


def _admin(service: str, path: str):
    try:
        reply = httpx.get(SERVICES[service] + path, timeout=3)
        reply.raise_for_status()
    except httpx.HTTPError as exc:
        raise ToolError(f"{service} did not answer ({type(exc).__name__}); it may be down, see list_services")
    return reply.json()


@server.tool(annotations=READ_ONLY)
def get_settings(service: str) -> dict:
    """A service's current settings (timeouts, feature flags) and their values."""
    check_service(service)
    return {"service": service, "settings": _admin(service, "/admin/settings")}


@server.tool(annotations=READ_ONLY)
def settings_history(service: str) -> dict:
    """Every recorded settings change of one service, newest first: key, old value, new value,
    when (UTC), who changed it and why."""
    check_service(service)
    return {"service": service, "changes": _admin(service, "/admin/settings/history")}


@server.tool(annotations=READ_ONLY)
def recent_changes(minutes: int = 60) -> dict:
    """Everything that changed across ShopLite in the last N minutes, newest first: settings and
    feature-flag changes (old value, new value, who and why) and container starts. Most incidents
    begin shortly after a change, so compare these times with when the errors started."""
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    changes, unreachable = [], []
    for name, container in _containers().items():
        started = _time(container.attrs["State"].get("StartedAt", ""))
        if started and started >= since:
            changes.append({"time": started.strftime("%Y-%m-%dT%H:%M:%SZ"), "service": name, "change": "container started"})
        if container.status != "running":
            unreachable.append(name)
            continue
        try:
            history = _admin(name, "/admin/settings/history")
        except ToolError:
            unreachable.append(name)
            continue
        for item in history:
            when = datetime.fromisoformat(item["ts"])
            if when >= since:
                changes.append(
                    {
                        "time": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "service": name,
                        "change": f"setting {item['key']}: {item['old_value']} -> {item['new_value']}",
                        "changed_by": item["changed_by"],
                        "reason": item["reason"],
                    }
                )
    changes.sort(key=lambda c: c["time"], reverse=True)
    result = {"window_minutes": minutes, "changes": changes}
    if unreachable:
        result["could_not_check_settings_of"] = unreachable
    return result


def _require_approval(approved_by: str, service: str) -> None:
    check_service(service)
    if not approved_by.strip():
        raise ToolError("refused: actions need the name of the human who approved them")
    if service in EXTERNAL:
        raise ToolError(f"refused: {service} is an external provider; OpsPilot never acts on it")


@server.tool(annotations=ACTION)
def restart_service(service: str, approved_by: str, incident_id: str) -> dict:
    """ACTION (needs human approval): restart one ShopLite service, or start it if it has stopped.
    Clears crashes, memory leaks, stuck CPU work and stuck connections. Does NOT undo a bad
    setting: settings are stored on disk and survive restarts."""
    _require_approval(approved_by, service)
    container = _containers().get(service)
    if container is None:
        raise ToolError(f"no container found for {service}")
    was = container.status
    container.restart(timeout=10)
    container.reload()
    return {"service": service, "action": "restart_service", "status_before": was, "status_after": container.status,
            "approved_by": approved_by, "incident_id": incident_id}


@server.tool(annotations=ACTION)
def rollback_setting(service: str, key: str, approved_by: str, incident_id: str) -> dict:
    """ACTION (needs human approval): put one setting back to the value it had before its most
    recent change. Refuses if that change was OpsPilot's own rollback (that would undo the fix)."""
    _require_approval(approved_by, service)
    history = _admin(service, "/admin/settings/history")
    last = next((change for change in history if change["key"] == key), None)
    if last is None:
        raise ToolError(f"refused: {key} on {service} has no recorded change to roll back")
    if str(last["changed_by"]).startswith("opspilot"):
        raise ToolError(f"refused: the last change to {key} was already an OpsPilot rollback")
    try:
        reply = httpx.put(
            SERVICES[service] + "/admin/settings",
            json={"key": key, "value": last["old_value"], "changed_by": f"opspilot (approved by {approved_by})",
                  "reason": f"rollback during incident {incident_id}"},
            timeout=5,
        )
        reply.raise_for_status()
    except httpx.HTTPError as exc:
        raise ToolError(f"{service} did not accept the rollback ({type(exc).__name__})")
    return {"service": service, "action": "rollback_setting", "key": key, "from": last["new_value"],
            "to": last["old_value"], "approved_by": approved_by, "incident_id": incident_id}


if __name__ == "__main__":
    server.run()
