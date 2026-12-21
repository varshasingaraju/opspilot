"""The policy engine: fixed rules, in plain Python, that every proposed fix must pass.

The LLM proposes a fix; this code decides whether it may even be shown to a human
for approval. An LLM can be talked out of a rule (for example by a prompt injection
hidden in the logs); an `if` statement can't. tests/test_policy.py proves each rule.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

RESTARTABLE = {"gateway", "orders", "payments", "inventory"}
EXTERNAL = {"bank"}  # not ours: OpsPilot must never act on it
HIGH_RISK = {"gateway"}  # every customer request goes through it, so restarting it drops them all briefly
RESTART_COOLDOWN = timedelta(minutes=10)
ROLLBACK_MAX_AGE = timedelta(hours=24)
MIN_CONFIDENCE = 0.6


@dataclass
class PolicyDecision:
    allowed: bool
    risk: str  # low, medium or high
    needs_approval: bool
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _deny(reason: str) -> PolicyDecision:
    return PolicyDecision(allowed=False, risk="high", needs_approval=False, reasons=[reason])


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def check(
    plan: dict, diagnosis: dict, recent_actions: list[dict], setting_history: list[dict] | None, now: datetime
) -> PolicyDecision:
    """Decide whether a fix plan may be proposed to a human.

    plan:            the FixPlan (action, service, setting_key, ...)
    diagnosis:       the Diagnosis (needs verified and confidence)
    recent_actions:  OpsPilot's audit log entries, newest first
    setting_history: the service's settings changes, newest first (needed for rollbacks)
    """
    action, service = plan["action"], plan.get("service")

    if action in ("no_action", "escalate_to_human"):
        return PolicyDecision(allowed=True, risk="low", needs_approval=False, reasons=["changes nothing"])

    if not service:
        return _deny("the plan does not say which service to act on")
    if service in EXTERNAL:
        return _deny(f"{service} is an external provider; OpsPilot never acts on it (escalate instead)")
    if service not in RESTARTABLE:
        return _deny(f"unknown service {service!r}")
    if not diagnosis.get("verified"):
        return _deny("the diagnosis was not verified, so OpsPilot will not change anything (escalate instead)")
    if diagnosis.get("confidence", 0) < MIN_CONFIDENCE:
        return _deny(f"confidence {diagnosis.get('confidence', 0):.0%} is below the {MIN_CONFIDENCE:.0%} needed to act")

    if action == "restart_service":
        for past in recent_actions:
            if (
                past["action"] == "restart_service"
                and past["service"] == service
                and past["ok"]
                and now - _time(past["time"]) < RESTART_COOLDOWN
            ):
                return _deny(
                    f"{service} was already restarted at {past['time']}; restarting again this soon suggests "
                    "a crash loop, which needs a human"
                )
        risk = "high" if service in HIGH_RISK else "medium"
        return PolicyDecision(allowed=True, risk=risk, needs_approval=True, reasons=[f"restart of {service} ({risk} risk)"])

    if action == "rollback_setting":
        key = plan.get("setting_key")
        if not key:
            return _deny("a rollback must name the setting to roll back")
        last = next((c for c in (setting_history or []) if c["key"] == key), None)
        if last is None:
            return _deny(f"{key} on {service} has no recorded change to roll back")
        if str(last["changed_by"]).startswith("opspilot"):
            return _deny(f"the last change to {key} was OpsPilot's own rollback; rolling it back would undo the fix")
        if now - _time(last["ts"]) > ROLLBACK_MAX_AGE:
            return _deny(f"{key} last changed at {last['ts']}, over 24 hours ago, so it's unlikely to be the new cause")
        return PolicyDecision(
            allowed=True,
            risk="medium",
            needs_approval=True,
            reasons=[f"roll back {key} on {service}: {last['new_value']} -> {last['old_value']} (changed by {last['changed_by']})"],
        )

    return _deny(f"unknown action {action!r}")
