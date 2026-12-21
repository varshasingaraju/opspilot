"""Every rule of the policy engine, proven.   Run:  uv run pytest"""

from datetime import datetime, timedelta, timezone

from opspilot.policy import check

NOW = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
GOOD_DIAGNOSIS = {"verified": True, "confidence": 0.9}


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def restart(service):
    return {"action": "restart_service", "service": service}


def rollback(service, key):
    return {"action": "rollback_setting", "service": service, "setting_key": key}


def change(key, minutes_ago=5, by="deploy-bot", old=2000, new=10):
    return {"ts": at(minutes_ago), "key": key, "old_value": old, "new_value": new, "changed_by": by, "reason": ""}


def test_doing_nothing_or_escalating_is_always_allowed_without_approval():
    for action in ("no_action", "escalate_to_human"):
        decision = check({"action": action, "service": None}, {"verified": False, "confidence": 0}, [], None, NOW)
        assert decision.allowed and not decision.needs_approval


def test_restart_of_our_service_is_allowed_but_needs_approval():
    decision = check(restart("payments"), GOOD_DIAGNOSIS, [], None, NOW)
    assert decision.allowed and decision.needs_approval and decision.risk == "medium"


def test_restarting_the_gateway_is_high_risk():
    assert check(restart("gateway"), GOOD_DIAGNOSIS, [], None, NOW).risk == "high"


def test_never_act_on_the_external_bank():
    decision = check(restart("bank"), GOOD_DIAGNOSIS, [], None, NOW)
    assert not decision.allowed and "external" in decision.reasons[0]


def test_unknown_service_is_refused():
    assert not check(restart("database"), GOOD_DIAGNOSIS, [], None, NOW).allowed


def test_missing_service_is_refused():
    assert not check({"action": "restart_service", "service": None}, GOOD_DIAGNOSIS, [], None, NOW).allowed


def test_unverified_diagnosis_cannot_change_anything():
    assert not check(restart("payments"), {"verified": False, "confidence": 0.99}, [], None, NOW).allowed


def test_low_confidence_cannot_change_anything():
    assert not check(restart("payments"), {"verified": True, "confidence": 0.5}, [], None, NOW).allowed


def test_no_second_restart_within_10_minutes():
    past = [{"action": "restart_service", "service": "payments", "ok": True, "time": at(4)}]
    decision = check(restart("payments"), GOOD_DIAGNOSIS, past, None, NOW)
    assert not decision.allowed and "crash loop" in decision.reasons[0]


def test_restart_allowed_again_after_10_minutes_or_if_the_last_one_failed():
    old = [{"action": "restart_service", "service": "payments", "ok": True, "time": at(11)}]
    failed = [{"action": "restart_service", "service": "payments", "ok": False, "time": at(2)}]
    assert check(restart("payments"), GOOD_DIAGNOSIS, old, None, NOW).allowed
    assert check(restart("payments"), GOOD_DIAGNOSIS, failed, None, NOW).allowed


def test_rollback_of_a_recent_change_is_allowed_with_approval():
    decision = check(rollback("payments", "BANK_TIMEOUT_MS"), GOOD_DIAGNOSIS, [], [change("BANK_TIMEOUT_MS")], NOW)
    assert decision.allowed and decision.needs_approval and "10 -> 2000" in decision.reasons[0]


def test_rollback_needs_a_setting_name():
    assert not check(rollback("payments", None), GOOD_DIAGNOSIS, [], [change("BANK_TIMEOUT_MS")], NOW).allowed


def test_rollback_needs_a_recorded_change():
    assert not check(rollback("payments", "BANK_TIMEOUT_MS"), GOOD_DIAGNOSIS, [], [], NOW).allowed


def test_never_roll_back_opspilots_own_rollback():
    history = [change("BANK_TIMEOUT_MS", 1, by="opspilot (approved by priya)", old=10, new=2000), change("BANK_TIMEOUT_MS", 5)]
    decision = check(rollback("payments", "BANK_TIMEOUT_MS"), GOOD_DIAGNOSIS, [], history, NOW)
    assert not decision.allowed and "undo the fix" in decision.reasons[0]


def test_changes_older_than_a_day_are_not_rolled_back():
    history = [change("BANK_TIMEOUT_MS", minutes_ago=25 * 60)]
    assert not check(rollback("payments", "BANK_TIMEOUT_MS"), GOOD_DIAGNOSIS, [], history, NOW).allowed


def test_made_up_actions_are_refused():
    assert not check({"action": "delete_database", "service": "orders"}, GOOD_DIAGNOSIS, [], None, NOW).allowed
