"""Reading alarms from Alertmanager and turning them into the alert the agent investigates."""

from datetime import datetime, timezone

import httpx

from opspilot.config import ALERTMANAGER_URL

SEVERITY_ORDER = {"critical": 0, "warning": 1}


def _simplify(alert: dict) -> dict:
    return {
        "name": alert["labels"]["alertname"],
        "severity": alert["labels"].get("severity", "unknown"),
        "service": alert["labels"].get("service"),
        "summary": alert.get("annotations", {}).get("summary", ""),
        "started_at": alert["startsAt"][:19] + "Z",
    }


def firing_alerts() -> list[dict]:
    """The active alarms from Alertmanager, most severe and oldest first."""
    reply = httpx.get(f"{ALERTMANAGER_URL}/api/v2/alerts", params={"active": "true", "silenced": "false"}, timeout=5)
    reply.raise_for_status()
    return sorted((_simplify(a) for a in reply.json()), key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["started_at"]))


def from_webhook(payload: dict) -> list[dict]:
    """The firing alarms in an Alertmanager webhook message."""
    return [_simplify(a) for a in payload.get("alerts", []) if a.get("status") == "firing"]


def alert_for_investigation(alerts: list[dict]) -> dict:
    """The most severe alarm, with the others attached as context."""
    alert = dict(alerts[0])
    alert["other_active_alerts"] = [f"{a['name']}: {a['summary']}" for a in alerts[1:]]
    alert["now"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # so the agent can judge how old evidence is
    return alert


def new_incident_id() -> str:
    return f"inc-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
