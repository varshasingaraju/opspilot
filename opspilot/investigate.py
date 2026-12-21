"""Investigate the alarm that is firing right now, propose a fix, and ask YOU to approve it.

    uv run python -m opspilot.investigate                 # investigate, then ask for approval in this terminal
    uv run python -m opspilot.investigate --resume ID     # continue a paused incident (even after a restart)
    uv run python -m opspilot.investigate --single        # baseline: one agent, diagnosis only, no fixing

Break something first and wait for its alarm:  uv run python tools/chaos.py break bad-config
The OpsPilot API (python -m opspilot.api) does the same automatically when an alarm arrives.
Every run is also saved in runs/ (steps, diagnosis, tokens used) for the evaluation in week 5.
"""

import argparse
import asyncio
import getpass
import json
import sys
import time
from datetime import datetime

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from opspilot import store
from opspilot.agent.graph import build_graph, final_state, investigate_single, pending_approval, resume, start
from opspilot.agent.toolbox import ToolBox
from opspilot.alerts import alert_for_investigation, firing_alerts, new_incident_id
from opspilot.config import DATA_DIR, PROJECT_DIR
from opspilot.llm import LLM

CHECKPOINTS = DATA_DIR / "checkpoints.db"


def print_diagnosis(d: dict) -> None:
    print("\n================ DIAGNOSIS ================")
    print(f"Root cause : {d['root_cause_service']} / {d['cause']}  (confidence {d['confidence']:.0%}, verified: {d['verified']})")
    print(f"Summary    : {d['summary']}")
    print("Evidence   :")
    for item in d["evidence"]:
        print(f"  - {item}")


def ask_human(proposal: dict) -> tuple[bool, str] | None:
    """Show the proposed fix and ask. Returns (approved, note), or None to decide later."""
    plan, decision = proposal["plan"], proposal["policy"]
    print_diagnosis(proposal["diagnosis"])
    print("\n============= APPROVAL NEEDED =============")
    target = plan["service"] + (f" {plan['setting_key']}" if plan.get("setting_key") else "")
    print(f"Proposed fix : {plan['action']} {target}")
    print(f"Why          : {plan['reason']}")
    print(f"Expect       : {plan['expected_outcome']}")
    print(f"Policy check : allowed, {decision['risk']} risk: {'; '.join(decision['reasons'])}")
    while True:
        try:
            # lstrip("﻿"): Windows PowerShell adds an invisible marker when text is piped in.
            choice = input("\nApprove this fix?  [y] approve   [n] reject   [l] decide later : ").strip().lstrip("﻿").lower()
        except EOFError:
            return None  # no one is there to answer: never approve by default, just keep the incident paused
        if choice in ("y", "yes"):
            return True, ""
        if choice in ("n", "no"):
            try:
                return False, input("Reason for rejecting (optional): ").strip().lstrip("﻿")
            except EOFError:
                return False, ""
        if choice in ("l", "later"):
            return None


async def run(args) -> None:
    started, events = time.monotonic(), []

    def emit(who: str, text: str) -> None:
        seconds = time.monotonic() - started
        events.append({"seconds": round(seconds, 1), "step": who, "text": text})
        shown = " ".join(text.split())
        print(f"[{seconds:5.0f}s] {who:<12} {shown[:220] + ('...' if len(shown) > 220 else '')}", flush=True)

    llm = LLM()
    DATA_DIR.mkdir(exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(CHECKPOINTS)) as saver, ToolBox() as toolbox:
        if args.single:
            alerts = firing_alerts()
            if not alerts:
                sys.exit("No alarms are firing. Break something first: uv run python tools/chaos.py break bad-config")
            alert = alert_for_investigation(alerts)
            print(f"Investigating {alert['name']}: {alert['summary']}  (mode: single-agent, diagnosis only)\n")
            result = await investigate_single(alert, llm, toolbox, emit)
            print_diagnosis(result["diagnosis"])
            save_run("single-agent", None, {"alert": alert, "diagnosis": result["diagnosis"]}, llm, events, started)
            return

        graph = build_graph(llm, toolbox, emit, checkpointer=saver)
        if args.resume:
            incident_id = args.resume
            if store.get_incident(incident_id) is None:
                sys.exit(f"No incident called {incident_id}. See data/opspilot.db, or the API's /incidents.")
            print(f"Resuming {incident_id}")
        else:
            alerts = firing_alerts()
            if not alerts:
                sys.exit("No alarms are firing. Break something first: uv run python tools/chaos.py break bad-config")
            alert = alert_for_investigation(alerts)
            incident_id = new_incident_id()
            store.create_incident(incident_id, alert)
            print(f"{incident_id}: investigating {alert['name']}: {alert['summary']}\n")
            await start(graph, incident_id, alert)

        proposal = await pending_approval(graph, incident_id)
        if proposal:
            store.update_incident(incident_id, "awaiting_approval")
            answer = ask_human(proposal)
            if answer is None:
                print(f"\nPaused and saved. Continue any time with:  uv run python -m opspilot.investigate --resume {incident_id}")
                return
            approved, note = answer
            store.update_incident(incident_id, "fixing" if approved else "rejected")
            await resume(graph, incident_id, approved, by=getpass.getuser(), note=note)

        state = await final_state(graph, incident_id)
        if not state.get("outcome"):
            print(f"\n{incident_id} is not finished yet; resume it with --resume {incident_id}")
            return
        d = state["diagnosis"]
        store.update_incident(incident_id, state["outcome"], f"{d['root_cause_service']} / {d['cause']}")
        if not proposal:
            print_diagnosis(d)
        print("\n================= OUTCOME =================")
        print(f"{incident_id}: {state['outcome']}")
        if state.get("recovery"):
            r = state["recovery"]
            print(f"Recovery: {'healthy again' if r['recovered'] else 'NOT healthy'} after {r['seconds']} s")
        if state.get("postmortem_path"):
            print(f"Postmortem: {state['postmortem_path']}")
        save_run("graph", incident_id, state, llm, events, started)


def save_run(mode: str, incident_id: str | None, state: dict, llm: LLM, events: list, started: float) -> None:
    seconds = time.monotonic() - started
    usage = llm.usage.summary()
    print(f"\nTook {seconds:.0f} s, {usage['llm_calls']} LLM calls, {usage['total_tokens']:,} tokens, "
          f"{usage['fallbacks']} fallbacks, {usage['timeouts']} timeouts, "
          f"{usage['seconds_waiting_for_rate_limits']} s waiting for rate limits")
    runs = PROJECT_DIR / "runs"
    runs.mkdir(exist_ok=True)
    record = {
        "mode": mode, "incident_id": incident_id, "alert": state.get("alert"), "diagnosis": state.get("diagnosis"),
        "plan": state.get("plan"), "policy": state.get("policy"), "approval": state.get("approval"),
        "action_result": state.get("action_result"), "recovery": state.get("recovery"), "outcome": state.get("outcome"),
        "seconds": round(seconds, 1), "usage": usage, "events": events,
    }
    path = runs / f"{datetime.now():%Y%m%d-%H%M%S}-{mode}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved: {path.relative_to(PROJECT_DIR)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # LLM text can contain characters the console can't show
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--single", action="store_true", help="baseline: one agent, diagnosis only")
    parser.add_argument("--resume", metavar="INCIDENT_ID", help="continue a paused incident")
    asyncio.run(run(parser.parse_args()))
