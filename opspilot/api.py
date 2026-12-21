"""The OpsPilot API: alarms come in, investigations run, and a human approves fixes here.

    uv run python -m opspilot.api          # http://127.0.0.1:8000   (interactive API docs: /docs)

Alertmanager already sends every alarm to http://host.docker.internal:8000/alerts (see
observability/alertmanager.yml), so while this runs, breaking the shop starts an
investigation automatically. Then:

    GET  /incidents                 all incidents and their status
    GET  /incidents/{id}            everything about one incident, including a fix waiting for approval
    POST /incidents/{id}/decision   {"approved": true, "by": "your name", "note": "optional"}

Other AI agents can use OpsPilot over A2A (see opspilot/a2a_agent.py):
    GET  /.well-known/agent-card.json   who OpsPilot is and what it can do
    POST /a2a                           send it a task (JSON-RPC)

Only one investigation runs at a time (the free LLM plan can't afford two). Alarms that
arrive while an incident is still open are attached to it instead of starting a new one.
If the API stops in the middle of an incident, it continues from the last save point
the next time it starts.
"""

import asyncio
import sys
import traceback
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

from opspilot import store
from opspilot.a2a_agent import mount as mount_a2a
from opspilot.agent.graph import build_graph, final_state, pending_approval, resume, start, thread
from opspilot.agent.toolbox import ToolBox
from opspilot.alerts import alert_for_investigation, firing_alerts, from_webhook, new_incident_id
from opspilot.config import DATA_DIR, PROJECT_DIR
from opspilot.llm import LLM

CHECKPOINTS = DATA_DIR / "checkpoints.db"
OPEN = {"investigating", "awaiting_approval", "fixing"}
live_events: dict[str, list[dict]] = {}  # the step-by-step log of each incident since the API started
current = {"incident": None}


def emit(who: str, text: str) -> None:
    incident_id = current["incident"]
    line = " ".join(text.split())
    print(f"[{incident_id}] {who:<12} {line[:200]}", flush=True)
    if incident_id:
        live_events.setdefault(incident_id, []).append({"time": store.now_utc(), "step": who, "text": text})


@asynccontextmanager
async def lifespan(app: FastAPI):
    DATA_DIR.mkdir(exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(CHECKPOINTS)) as saver, ToolBox() as toolbox:
        app.state.graph = build_graph(LLM(), toolbox, emit, checkpointer=saver)
        app.state.run_lock = asyncio.Lock()  # one investigation at a time
        app.state.new_incident_lock = asyncio.Lock()  # two alarms at once must not open two incidents
        app.state.tasks = set()
        # Durability: pick up incidents that were still running when the API last stopped.
        for incident in store.list_incidents():
            if incident["status"] in ("investigating", "fixing"):
                print(f"Continuing {incident['id']} from its last save point", flush=True)
                _in_background(app, incident["id"])
        print("OpsPilot API ready on http://127.0.0.1:8000  (docs: /docs)", flush=True)
        yield


app = FastAPI(title="OpsPilot", description="An AI on-call engineer with a human in the loop.", lifespan=lifespan)


def _in_background(app: FastAPI, incident_id: str, alert: dict | None = None, answer: dict | None = None) -> None:
    task = asyncio.create_task(_run(app, incident_id, alert, answer))
    app.state.tasks.add(task)  # keep a reference, or Python may garbage-collect the running task
    task.add_done_callback(app.state.tasks.discard)


async def _run(app: FastAPI, incident_id: str, alert: dict | None, answer: dict | None) -> None:
    """Start, resume or continue an incident, then record where it stopped."""
    graph = app.state.graph
    async with app.state.run_lock:
        current["incident"] = incident_id
        try:
            if alert is not None:
                await start(graph, incident_id, alert)
            elif answer is not None:
                await resume(graph, incident_id, **answer)
            else:
                await graph.ainvoke(None, thread(incident_id))  # continue from the last save point
            if await pending_approval(graph, incident_id):
                store.update_incident(incident_id, "awaiting_approval")
                emit("api", f"waiting for approval: POST /incidents/{incident_id}/decision")
            else:
                state = await final_state(graph, incident_id)
                d = state.get("diagnosis", {})
                store.update_incident(incident_id, state.get("outcome", "failed"), f"{d.get('root_cause_service')} / {d.get('cause')}")
        except Exception as exc:  # an investigation must never take the API down with it
            traceback.print_exc()
            store.update_incident(incident_id, "failed", f"{type(exc).__name__}: {exc}"[:300])
        finally:
            current["incident"] = None


@app.post("/alerts", summary="Alertmanager webhook: start or extend an investigation")
async def receive_alerts(request: Request) -> dict:
    firing = from_webhook(await request.json())
    if not firing:
        return {"started": None, "reason": "no firing alarms in this message"}
    async with app.state.new_incident_lock:
        open_incident = next((i for i in store.list_incidents() if i["status"] in OPEN), None)
        if open_incident:
            for a in firing:
                live_events.setdefault(open_incident["id"], []).append(
                    {"time": store.now_utc(), "step": "alarm", "text": f"also firing: {a['name']}: {a['summary']}"}
                )
            return {"started": None, "attached_to": open_incident["id"]}
        try:
            alerts = firing_alerts() or firing
        except Exception:
            alerts = firing  # Alertmanager busy: the webhook's own alarms are enough
        alert = alert_for_investigation(alerts)
        incident_id = new_incident_id()
        store.create_incident(incident_id, alert)
    _in_background(app, incident_id, alert=alert)
    return {"started": incident_id}


@app.get("/incidents", summary="All incidents, newest first")
async def list_incidents() -> list[dict]:
    return store.list_incidents()


@app.get("/incidents/{incident_id}", summary="Everything about one incident")
async def get_incident(incident_id: str) -> dict:
    incident = store.get_incident(incident_id)
    if incident is None:
        raise HTTPException(404, f"no incident {incident_id}")
    state = await final_state(app.state.graph, incident_id)
    keys = ("diagnosis", "plan", "policy", "approval", "action_result", "recovery", "outcome", "postmortem_path", "timeline")
    details = {k: state.get(k) for k in keys if state.get(k) is not None}
    if details.get("postmortem_path"):
        path = PROJECT_DIR / details["postmortem_path"]
        details["postmortem"] = path.read_text(encoding="utf-8") if path.is_file() else None
    return {
        **incident,
        **details,
        "waiting_for_approval": await pending_approval(app.state.graph, incident_id),
        "live_events": live_events.get(incident_id, []),
    }


class Decision(BaseModel):
    approved: bool
    by: str = Field(min_length=1, description="Name of the person deciding")
    note: str = ""


@app.post("/incidents/{incident_id}/decision", summary="Approve or reject the proposed fix")
async def decide(incident_id: str, decision: Decision) -> dict:
    incident = store.get_incident(incident_id)
    if incident is None:
        raise HTTPException(404, f"no incident {incident_id}")
    if incident["status"] != "awaiting_approval" or not await pending_approval(app.state.graph, incident_id):
        raise HTTPException(409, f"{incident_id} is not waiting for approval (status: {incident['status']})")
    store.update_incident(incident_id, "fixing" if decision.approved else "rejected")
    _in_background(app, incident_id, answer=decision.model_dump())
    return {"incident": incident_id, "approved": decision.approved, "by": decision.by}


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "running_incident": current["incident"]}


# ------------------------------------------------------------------------ A2A


async def investigate_report(report: str) -> dict:
    """What an A2A task does: investigate a problem another agent reported, and summarize the result.

    It uses the same queue, rules and approval process as alarms. If an incident is already
    open, the caller gets that incident's result instead of a second investigation.
    """
    async with app.state.new_incident_lock:
        open_incident = next((i for i in store.list_incidents() if i["status"] in OPEN), None)
        if open_incident:
            incident_id, alert = open_incident["id"], None
        else:
            try:
                alerts = firing_alerts()
            except Exception:
                alerts = []
            reported = {"name": "ReportedByAgent", "severity": "warning", "service": None,
                        "summary": f"Another agent reported: {report[:300]}", "started_at": store.now_utc()}
            # Firing alarms take priority; the report is kept as context. With no alarm, the report is the alert.
            alert = alert_for_investigation(alerts + [reported] if alerts else [reported])
            incident_id = new_incident_id()
            store.create_incident(incident_id, alert)
    if alert is not None:
        await _run(app, incident_id, alert, None)
    else:
        while store.get_incident(incident_id)["status"] == "investigating":
            await asyncio.sleep(5)

    details = await get_incident(incident_id)
    d, plan, waiting = details.get("diagnosis") or {}, details.get("plan") or {}, details.get("waiting_for_approval")
    summary = f"{incident_id}: root cause {d.get('root_cause_service')} / {d.get('cause')} (verified: {d.get('verified')})."
    if waiting:
        summary += (f" Proposed fix: {plan.get('action')} {plan.get('service') or ''} {plan.get('setting_key') or ''}."
                    f" A human must approve it: POST /incidents/{incident_id}/decision")
    elif details.get("outcome"):
        summary += f" Outcome: {details['outcome']}."
    return {
        "incident_id": incident_id,
        "status": details["status"],
        "summary": " ".join(summary.split()),
        "diagnosis": d,
        "proposed_fix": plan or None,
        "policy": details.get("policy"),
        "needs_human_approval": bool(waiting),
        "approve_with": f"POST /incidents/{incident_id}/decision" if waiting else None,
    }


mount_a2a(app, base_url="http://127.0.0.1:8000", investigate=investigate_report)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    # 127.0.0.1 only: this API can approve changes to the shop, so it must not be reachable from the network.
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
