"""The incident as a LangGraph flowchart, plus a single-agent baseline to compare it with.

    triage -> [metrics, logs, infra investigators in parallel] -> hypothesize -> verify
                                                                      ^            |
                                                        disproved ----+            | holds (or 2 rounds used)
                                                                                   v
    conclude -> plan_fix -> policy_check --(allowed)--> human_approval --(approved)--> execute
                                 |                         |                              |
                                 +--(no change / denied)---+--(rejected)--+               v
                                                                          |        check_recovery
                                                                          v               |
                                                                  write_postmortem <------+

The order of steps is fixed by code. The LLM only has freedom inside a step, and it
never touches an action tool: `execute` runs exactly the fix a human approved.
`human_approval` pauses the graph with interrupt(); the state is saved by the
checkpointer, so the approval can arrive minutes later, even after a restart.
"""

import asyncio
import json
import operator
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from opspilot import policy, store
from opspilot.agent import prompts
from opspilot.agent.loop import run_tool_agent
from opspilot.agent.models import Diagnosis, DiagnosisReport, Finding, FixPlan, Hypotheses, Verdict
from opspilot.config import POSTMORTEM_DIR, SAVE_POSTMORTEMS

INVESTIGATORS = ("metrics", "logs", "infra")
INVESTIGATOR_ROUNDS = 3
VERIFY_ROUNDS = 3
MAX_HYPOTHESIS_ROUNDS = 2
SINGLE_AGENT_ROUNDS = 6
RUNBOOK_CHARS = 2500  # how much runbook text each prompt gets
RECOVERY_TIMEOUT_SECONDS = 180
RECOVERY_CHECK_EVERY_SECONDS = 10
HEALTHY_CHECKS_NEEDED = 2  # healthy twice in a row, so one lucky reading doesn't count


class IncidentState(TypedDict, total=False):
    """The shared notebook every step reads and writes (and the checkpointer saves)."""

    incident_id: str
    alert: dict
    triage_notes: str
    runbooks: str
    # Annotated with operator.add: when several steps write at the same time (like the three
    # investigators), their entries are ADDED to the list instead of overwriting each other.
    findings: Annotated[list[dict], operator.add]
    hypotheses: list[dict]
    verdicts: Annotated[list[dict], operator.add]
    rounds: int
    diagnosis: dict
    plan: dict
    policy: dict
    approval: dict
    action_result: dict
    recovery: dict
    outcome: str
    postmortem_path: str
    timeline: Annotated[list[dict], operator.add]


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _note(event: str) -> list[dict]:
    """One timeline entry, for the postmortem and the API."""
    return [{"time": store.now_utc(), "event": event}]


def build_graph(llm, toolbox, emit: Callable[[str, str], None], checkpointer=None):
    """Wire up the flowchart. llm, toolbox and emit are shared by every step."""

    async def retrieve(query: str, k: int = 3) -> str:
        """RAG: search the runbooks and past postmortems, formatted as readable excerpts."""
        raw = await toolbox.call("search_knowledge", {"query": query[:500], "top_k": k}, max_chars=20_000)
        try:
            results = json.loads(raw)["results"]
        except (json.JSONDecodeError, KeyError):
            return raw[:RUNBOOK_CHARS]
        return "\n\n".join(f"[{r['source']} > {r['section']}]\n{r['text']}" for r in results)[:RUNBOOK_CHARS]

    async def form(schema, report: str, tier: str = "fast"):
        return await llm.structured(
            [{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompts.REPORT_TO_FORM.format(report=report)}],
            schema,
            tier,
        )

    # ------------------------------------------------------------------ investigate

    async def triage(state: IncidentState) -> dict:
        alert = state["alert"]
        emit("triage", "reading the overview, what's happening right now, recent changes and runbooks")
        overview, now, changes, runbooks = await asyncio.gather(
            toolbox.call("service_overview", {"minutes": 2}),
            toolbox.call("current_health", {}),
            toolbox.call("recent_changes", {"minutes": 30}),
            retrieve(f"{alert['name']}: {alert['summary']}"),
        )
        prompt = prompts.TRIAGE.format(alert=_dump(alert), overview=overview, now=now, changes=changes, runbooks=runbooks)
        reply = await llm.chat([{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompt}], "fast")
        notes = (reply.content or "").strip()
        emit("triage", notes)
        return {
            "triage_notes": notes,
            "runbooks": runbooks,
            "rounds": 0,
            "timeline": [{"time": alert["started_at"], "event": f"alarm {alert['name']} fired: {alert['summary']}"}]
            + _note("OpsPilot started investigating"),
        }

    def investigator(kind: str):
        async def investigate(state: IncidentState) -> dict:
            report = await run_tool_agent(
                llm,
                toolbox,
                name=kind,
                system=prompts.SYSTEM + "\n" + prompts.INVESTIGATOR_ROLES[kind],
                task=prompts.INVESTIGATE.format(alert=_dump(state["alert"]), triage=state["triage_notes"], rounds=INVESTIGATOR_ROUNDS),
                tools=toolbox.names(kind, exclude=("run_promql",)),
                tier="fast",
                max_rounds=INVESTIGATOR_ROUNDS,
                emit=emit,
            )
            finding = await form(Finding, report)
            emit(kind, f"suspects {finding.suspected_service}: {finding.summary}")
            return {"findings": [{"investigator": kind, **finding.model_dump()}]}

        return investigate

    async def hypothesize(state: IncidentState) -> dict:
        # Agentic RAG: search again, this time with what the investigators actually found.
        evidence = " ".join(e for f in state["findings"] for e in f["evidence"][:2])
        more_runbooks = await retrieve(evidence) if evidence else ""
        prompt = prompts.HYPOTHESIZE.format(
            alert=_dump(state["alert"]),
            triage=state["triage_notes"],
            findings=_dump(state["findings"]),
            verdicts=_dump(state["verdicts"]) if state.get("verdicts") else "none yet",
            runbooks=(more_runbooks + "\n\n" + state["runbooks"])[: RUNBOOK_CHARS * 2],
        )
        result = await llm.structured([{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompt}], Hypotheses, "smart")
        for i, h in enumerate(result.hypotheses, start=1):
            emit("hypothesize", f"#{i} {h.service} / {h.cause} ({h.confidence:.0%}): {h.explanation}")
        top = result.hypotheses[0]
        return {
            "hypotheses": [h.model_dump() for h in result.hypotheses],
            "rounds": state["rounds"] + 1,
            "timeline": _note(f"top hypothesis: {top.service} / {top.cause} ({top.confidence:.0%})"),
        }

    async def verify(state: IncidentState) -> dict:
        top = state["hypotheses"][0]
        emit("verify", f"trying to disprove: {top['service']} / {top['cause']}")
        report = await run_tool_agent(
            llm,
            toolbox,
            name="verify",
            system=prompts.SYSTEM + "\n" + prompts.VERIFY_ROLE,
            task=prompts.VERIFY.format(hypothesis=_dump(top), rounds=VERIFY_ROUNDS),
            tools=toolbox.names("metrics", "logs", "infra", exclude=("run_promql",)),
            tier="smart",
            max_rounds=VERIFY_ROUNDS,
            emit=emit,
        )
        verdict = await form(Verdict, report)
        emit("verify", ("HOLDS: " if verdict.holds else "DISPROVED: ") + verdict.reasoning)
        return {
            "verdicts": [{"hypothesis": f"{top['service']} / {top['cause']}", **verdict.model_dump()}],
            "timeline": _note(f"skeptic {'could not disprove' if verdict.holds else 'DISPROVED'} {top['service']} / {top['cause']}"),
        }

    def after_verify(state: IncidentState) -> str:
        if state["verdicts"][-1]["holds"] or state["rounds"] >= MAX_HYPOTHESIS_ROUNDS:
            return "conclude"
        return "hypothesize"

    def conclude(state: IncidentState) -> dict:
        top, verdict = state["hypotheses"][0], state["verdicts"][-1]
        diagnosis = Diagnosis(
            root_cause_service=top["service"],
            cause=top["cause"],
            summary=top["explanation"],
            evidence=top["supporting_evidence"] + verdict["evidence"],
            # An unverified hypothesis is not trusted much, however confident the LLM sounded.
            confidence=top["confidence"] if verdict["holds"] else min(top["confidence"], 0.4),
            suggested_fix=top["suggested_fix"],
            verified=verdict["holds"],
        )
        return {
            "diagnosis": diagnosis.model_dump(),
            "timeline": _note(f"diagnosis: {diagnosis.root_cause_service} / {diagnosis.cause}, verified={diagnosis.verified}"),
        }

    # ------------------------------------------------------------------- fix safely

    async def plan_fix(state: IncidentState) -> dict:
        prompt = prompts.PLAN_FIX.format(diagnosis=_dump(state["diagnosis"]))
        plan = await llm.structured([{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompt}], FixPlan, "smart")
        target = f" {plan.service}" + (f" {plan.setting_key}" if plan.setting_key else "") if plan.service else ""
        emit("plan_fix", f"{plan.action}{target}: {plan.reason}")
        return {"plan": plan.model_dump(), "timeline": _note(f"proposed fix: {plan.action}{target}")}

    async def policy_check(state: IncidentState) -> dict:
        plan = state["plan"]
        history = None
        if plan["action"] == "rollback_setting" and plan.get("service"):
            raw = await toolbox.call("settings_history", {"service": plan["service"]}, max_chars=50_000)
            try:
                history = json.loads(raw)["changes"]
            except (json.JSONDecodeError, KeyError):
                history = []
        decision = policy.check(plan, state["diagnosis"], store.recent_actions(minutes=60), history, datetime.now(timezone.utc))
        verdict = "ALLOWED" if decision.allowed else "DENIED"
        emit("policy", f"{verdict} ({decision.risk} risk, approval needed: {decision.needs_approval}): {'; '.join(decision.reasons)}")
        return {"policy": decision.to_dict(), "timeline": _note(f"policy {verdict}: {'; '.join(decision.reasons)}")}

    def after_policy(state: IncidentState) -> str:
        if state["policy"]["allowed"] and state["policy"]["needs_approval"]:
            return "human_approval"
        return "write_postmortem"

    def human_approval(state: IncidentState) -> dict:
        # interrupt() pauses the whole graph here and hands this proposal to whoever is running it
        # (the terminal or the API). When they answer, the graph resumes and interrupt() returns the answer.
        # Keep this step tiny: on resume, LangGraph runs it again from the top.
        answer = interrupt(
            {"incident_id": state["incident_id"], "diagnosis": state["diagnosis"], "plan": state["plan"], "policy": state["policy"]}
        )
        approved, by = bool(answer.get("approved")), str(answer.get("by") or "").strip()
        return {
            "approval": {"approved": approved and bool(by), "by": by or "unknown", "note": answer.get("note", ""), "time": store.now_utc()},
            "timeline": _note(f"{'APPROVED' if approved and by else 'REJECTED'} by {by or 'unknown'}"
                              + (f": {answer['note']}" if answer.get("note") else "")),
        }

    def after_approval(state: IncidentState) -> str:
        return "execute" if state["approval"]["approved"] else "write_postmortem"

    async def execute(state: IncidentState) -> dict:
        # Plain code, not the LLM: run exactly the approved plan, nothing more.
        plan, approval = state["plan"], state["approval"]
        arguments = {"service": plan["service"], "approved_by": approval["by"], "incident_id": state["incident_id"]}
        if plan["action"] == "rollback_setting":
            arguments["key"] = plan["setting_key"]
        emit("execute", f"{plan['action']}({', '.join(f'{k}={v}' for k, v in arguments.items())})")
        result = await toolbox.call(plan["action"], arguments, allowed=toolbox.action_names())
        ok = not result.startswith("ERROR")
        store.record_action(state["incident_id"], plan["action"], plan["service"], plan.get("setting_key"), approval["by"], ok, result[:500])
        emit("execute", ("done: " if ok else "FAILED: ") + result)
        return {"action_result": {"ok": ok, "detail": result}, "timeline": _note(f"{plan['action']} {'done' if ok else 'FAILED'}")}

    def after_execute(state: IncidentState) -> str:
        return "check_recovery" if state["action_result"]["ok"] else "write_postmortem"

    async def health_problems() -> list[str]:
        """Plain rules, no LLM: is the shop healthy right now?"""
        raw = await toolbox.call("service_overview", {"minutes": 1}, max_chars=50_000)
        try:
            services = json.loads(raw)["services"]
        except (json.JSONDecodeError, KeyError):
            return [f"could not read metrics: {raw[:200]}"]
        problems = []
        for s in services:
            if not s["reachable"]:
                problems.append(f"{s['service']} unreachable")
            if (s["cpu_cores_used"] or 0) >= 0.45:
                problems.append(f"{s['service']} CPU at {s['cpu_cores_used']} cores")
        gateway = next((s for s in services if s["service"] == "gateway"), {})
        if (gateway.get("error_percent") or 0) >= 5:
            problems.append(f"gateway errors at {gateway['error_percent']}%")
        if (gateway.get("p95_latency_seconds") or 0) >= 1:
            problems.append(f"gateway p95 latency {gateway['p95_latency_seconds']} s")
        return problems

    async def check_recovery(state: IncidentState) -> dict:
        started, healthy_in_a_row, problems = datetime.now(timezone.utc), 0, []
        while (datetime.now(timezone.utc) - started).total_seconds() < RECOVERY_TIMEOUT_SECONDS:
            await asyncio.sleep(RECOVERY_CHECK_EVERY_SECONDS)
            problems = await health_problems()
            healthy_in_a_row = 0 if problems else healthy_in_a_row + 1
            emit("recovery", "healthy" if not problems else "still: " + "; ".join(problems))
            if healthy_in_a_row >= HEALTHY_CHECKS_NEEDED:
                break
        seconds = round((datetime.now(timezone.utc) - started).total_seconds())
        recovered = healthy_in_a_row >= HEALTHY_CHECKS_NEEDED
        return {
            "recovery": {"recovered": recovered, "seconds": seconds, "remaining_problems": problems},
            "timeline": _note(f"recovered after {seconds} s" if recovered else f"NOT recovered after {seconds} s: {'; '.join(problems)}"),
        }

    async def write_postmortem(state: IncidentState) -> dict:
        outcome = _outcome(state)
        record = {k: state.get(k) for k in ("incident_id", "alert", "diagnosis", "plan", "policy", "approval", "action_result", "recovery", "timeline")}
        record["outcome"] = outcome
        reply = await llm.chat(
            [{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompts.POSTMORTEM.format(record=_dump(record))}],
            "smart",
        )
        text = (reply.content or "").strip()
        path = ""
        if SAVE_POSTMORTEMS and text:
            # Saved into the knowledge base: the knowledge server indexes it on the next search,
            # so the next similar incident can find it. This is OpsPilot's long-term memory.
            POSTMORTEM_DIR.mkdir(parents=True, exist_ok=True)
            file = POSTMORTEM_DIR / f"{state['incident_id']}.md"
            file.write_text(text + "\n", encoding="utf-8")
            path = file.relative_to(POSTMORTEM_DIR.parent.parent).as_posix()
        emit("postmortem", f"outcome: {outcome}" + (f"; saved {path}" if path else ""))
        return {"outcome": outcome, "postmortem_path": path, "timeline": _note(f"closed: {outcome}")}

    graph = StateGraph(IncidentState)
    graph.add_node("triage", triage)
    for kind in INVESTIGATORS:
        graph.add_node(f"{kind}_investigator", investigator(kind))
    for name, node in [("hypothesize", hypothesize), ("verify", verify), ("conclude", conclude), ("plan_fix", plan_fix),
                       ("policy_check", policy_check), ("human_approval", human_approval), ("execute", execute),
                       ("check_recovery", check_recovery), ("write_postmortem", write_postmortem)]:
        graph.add_node(name, node)

    graph.add_edge(START, "triage")
    for kind in INVESTIGATORS:
        graph.add_edge("triage", f"{kind}_investigator")  # fan out: all three start together
    graph.add_edge([f"{kind}_investigator" for kind in INVESTIGATORS], "hypothesize")  # fan in: wait for all three
    graph.add_edge("hypothesize", "verify")
    graph.add_conditional_edges("verify", after_verify, ["hypothesize", "conclude"])
    graph.add_edge("conclude", "plan_fix")
    graph.add_edge("plan_fix", "policy_check")
    graph.add_conditional_edges("policy_check", after_policy, ["human_approval", "write_postmortem"])
    graph.add_conditional_edges("human_approval", after_approval, ["execute", "write_postmortem"])
    graph.add_conditional_edges("execute", after_execute, ["check_recovery", "write_postmortem"])
    graph.add_edge("check_recovery", "write_postmortem")
    graph.add_edge("write_postmortem", END)
    return graph.compile(checkpointer=checkpointer)


def _outcome(state: IncidentState) -> str:
    """How the incident ended, in one word, decided by plain code."""
    plan, decision = state.get("plan", {}), state.get("policy", {})
    if plan.get("action") == "no_action" and decision.get("allowed"):
        return "no_action"
    if plan.get("action") == "escalate_to_human" and decision.get("allowed"):
        return "escalated"
    if not decision.get("allowed"):
        return "blocked_by_policy"
    if not state.get("approval", {}).get("approved"):
        return "rejected"
    if not state.get("action_result", {}).get("ok"):
        return "action_failed"
    return "resolved" if state.get("recovery", {}).get("recovered") else "not_recovered"


# ------------------------------------------------------- running and resuming


def thread(incident_id: str) -> dict:
    """LangGraph keeps each incident's save points under its own thread id."""
    return {"configurable": {"thread_id": incident_id}}


async def start(graph, incident_id: str, alert: dict) -> None:
    """Run a new incident until it finishes or pauses for approval."""
    await graph.ainvoke({"incident_id": incident_id, "alert": alert, "findings": [], "verdicts": [], "timeline": []}, thread(incident_id))


async def pending_approval(graph, incident_id: str) -> dict | None:
    """The proposal waiting for a human, or None if the incident isn't paused."""
    snapshot = await graph.aget_state(thread(incident_id))
    for task in snapshot.tasks:
        for pause in task.interrupts:
            return pause.value
    return None


async def resume(graph, incident_id: str, approved: bool, by: str, note: str = "") -> None:
    """Give the human's answer; the graph continues from where it paused."""
    await graph.ainvoke(Command(resume={"approved": approved, "by": by, "note": note}), thread(incident_id))


async def final_state(graph, incident_id: str) -> dict:
    return (await graph.aget_state(thread(incident_id))).values


# ---------------------------------------------------------------- baseline


async def investigate_single(alert: dict, llm, toolbox, emit) -> dict:
    """The baseline: one agent, every read-only tool, no fixed steps, diagnosis only.
    Week 5 compares it with the graph."""
    report = await run_tool_agent(
        llm,
        toolbox,
        name="single-agent",
        system=prompts.SYSTEM + "\n" + prompts.SINGLE_ROLE,
        task=prompts.SINGLE.format(alert=_dump(alert), rounds=SINGLE_AGENT_ROUNDS),
        tools=toolbox.names(exclude=("run_promql", "list_documents", "read_document")),
        tier="smart",
        max_rounds=SINGLE_AGENT_ROUNDS,
        emit=emit,
    )
    result = await llm.structured(
        [{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": prompts.REPORT_TO_FORM.format(report=report)}],
        DiagnosisReport,
        "fast",
    )
    return {"diagnosis": Diagnosis(**result.model_dump(), verified=False).model_dump(), "report": report}
