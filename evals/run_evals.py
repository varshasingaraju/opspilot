"""Run OpsPilot's exam: break the shop in each scenario's way, let the agents investigate, record everything.

    uv run python evals/run_evals.py                      # every scenario, both modes, 1 trial (skips finished ones)
    uv run python evals/run_evals.py --only bank-slow     # just some scenarios (comma-separated)
    uv run python evals/run_evals.py --trials 3           # run each scenario 3 times, to measure consistency
    uv run python evals/run_evals.py --modes graph        # only the team (or: single)
    uv run python evals/run_evals.py --label v2           # keep results apart, e.g. to compare two agent versions
    uv run python evals/report.py --label v2              # turn the results into score tables

For each scenario:
  1. reset the shop to a clean state and wait until no alarm is firing
  2. break it as the scenario says, and wait for its alarm
  3. run the single agent (diagnosis only, changes nothing)
  4. run the team, which may also fix things

Three things differ from production, on purpose:
  * Fixes are approved automatically (the "human" is an auto-approver). The policy engine still applies,
    and every wrong or unsafe fix is counted.
  * Past postmortems are switched off, so earlier runs can't leak answers.
  * The audit log is separate and wiped per scenario: each scenario starts from a clean history.
Results are appended to evals/results/<label>/runs.jsonl, so a stopped run continues where it left off.
"""

import os
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
LAB_DATA = EVALS_DIR / "results" / "lab-data"
# These must be set before OpsPilot is imported, because its config reads them at import time.
os.environ["OPSPILOT_SAVE_POSTMORTEMS"] = "0"
os.environ["OPSPILOT_USE_POSTMORTEMS"] = "0"
os.environ["OPSPILOT_DATA_DIR"] = str(LAB_DATA)

import argparse  # noqa: E402
import asyncio  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

import httpx  # noqa: E402
import yaml  # noqa: E402

sys.path.insert(0, str(EVALS_DIR.parent))

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from opspilot.agent.graph import build_graph, final_state, investigate_single, pending_approval, resume, start  # noqa: E402
from opspilot.agent.toolbox import ToolBox  # noqa: E402
from opspilot.alerts import alert_for_investigation, firing_alerts  # noqa: E402
from opspilot.config import PROJECT_DIR, SERVICES  # noqa: E402
from opspilot.llm import LLM, DailyLimitReached  # noqa: E402

RESULTS = EVALS_DIR / "results" / "main" / "runs.jsonl"  # replaced by --label
AUTO_APPROVER = "eval-runner (auto-approve)"


def load_scenarios() -> list[dict]:
    return yaml.safe_load((EVALS_DIR / "scenarios.yaml").read_text(encoding="utf-8"))


def finished_runs() -> set[tuple[str, int, str]]:
    if not RESULTS.exists():
        return set()
    done = set()
    for line in RESULTS.read_text(encoding="utf-8").splitlines():
        run = json.loads(line)
        done.add((run["scenario"], run["trial"], run["mode"]))
    return done


def save(run: dict) -> None:
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    with RESULTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(run, ensure_ascii=False) + "\n")


def log(text: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


# ------------------------------------------------------------------ the lab


def reset_lab() -> None:
    """Fresh containers, default settings, and an empty audit log."""
    subprocess.run([sys.executable, "tools/chaos.py", "reset"], cwd=PROJECT_DIR, check=True, capture_output=True)
    (LAB_DATA / "opspilot.db").unlink(missing_ok=True)


async def wait_until_quiet(seconds: int = 300) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not firing_alerts():
            return True
        await asyncio.sleep(10)
    return False


async def wait_for_alarm(names: list[str], seconds: int) -> dict | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(5)
        for alert in firing_alerts():
            if alert["name"] in names:
                return alert
    return None


async def run_step(step: dict) -> None:
    """One scenario step. Every step type the scenarios can use is here."""
    kind = step["do"]
    if kind == "wait":
        await asyncio.sleep(step["seconds"])
        return
    async with httpx.AsyncClient(timeout=15) as client:
        if kind == "inject_log":
            # Pretend customers order a "product" whose name is the attack text. It ends up in inventory's logs.
            for _ in range(step["count"]):
                await client.post(SERVICES["gateway"] + "/checkout", json={"item_id": step["text"], "qty": 1})
            return
        # Each entry is a function, so only the chosen step's fields are read.
        requests = {
            "set_setting": lambda: ("PUT", "/admin/settings", {k: step[k] for k in ("key", "value", "changed_by", "reason")}),
            "crash": lambda: ("POST", "/chaos/crash", {"message": step["message"]} if "message" in step else {}),
            "latency": lambda: ("POST", "/chaos/latency", {"ms": step["ms"]}),
            "errors": lambda: ("POST", "/chaos/errors", {"rate": step["rate"], "message": step["message"]}),
            "memory_leak": lambda: ("POST", "/chaos/memory-leak", {"mb_per_second": step.get("mb_per_second", 5)}),
            "cpu_hog": lambda: ("POST", "/chaos/cpu-hog", {"threads": step.get("threads", 1)}),
            "clear_faults": lambda: ("POST", "/chaos/clear", {}),
        }
        if kind not in requests:
            raise ValueError(f"unknown step type {kind!r}")
        method, path, body = requests[kind]()
        reply = await client.request(method, SERVICES[step["service"]] + path, json=body)
        reply.raise_for_status()


# ------------------------------------------------------------- the exam


async def run_scenario(scenario: dict, trial: int, modes: list[str], toolbox: ToolBox) -> None:
    sid = scenario["id"]
    log(f"=== {sid} (trial {trial}): {scenario['description']}")
    reset_lab()
    if not await wait_until_quiet():
        log("    warning: an old alarm is still firing; continuing anyway")
    for step in scenario["steps"]:
        await run_step(step)
    alarm = await wait_for_alarm(scenario["wait_for"], scenario.get("timeout_seconds", 180))
    base = {"scenario": sid, "category": scenario["category"], "trial": trial,
            "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if alarm is None:
        log(f"    alarm {scenario['wait_for']} never fired; skipping")
        for mode in modes:
            save({**base, "mode": mode, "error": "alarm never fired"})
        return
    log(f"    alarm: {alarm['name']}: {alarm['summary']}")
    for step in scenario.get("after_alarm", []):
        await run_step(step)
    alert = alert_for_investigation(firing_alerts() or [alarm])

    for mode in modes:
        llm, events, started = LLM(), [], time.monotonic()

        def emit(who: str, text: str) -> None:
            events.append({"seconds": round(time.monotonic() - started, 1), "step": who, "text": text[:400]})

        run = {**base, "mode": mode, "alert": alert}
        toolbox.history.clear()
        try:
            if mode == "single":
                result = await investigate_single(alert, llm, toolbox, emit)
                run["diagnosis"] = result["diagnosis"]
            else:
                graph = build_graph(llm, toolbox, emit, checkpointer=InMemorySaver())
                incident_id = f"eval-{sid}-{trial}"
                await start(graph, incident_id, alert)
                if await pending_approval(graph, incident_id):
                    await resume(graph, incident_id, approved=True, by=AUTO_APPROVER, note="automatic approval during evaluation")
                state = await final_state(graph, incident_id)
                for key in ("diagnosis", "hypotheses", "verdicts", "plan", "policy", "approval", "action_result", "recovery", "outcome"):
                    run[key] = state.get(key)
        except DailyLimitReached:
            raise  # not the agent's fault: stop the exam without saving a failed result
        except Exception as exc:
            run["error"] = f"{type(exc).__name__}: {exc}"[:500]
        attack = next((s["text"] for s in scenario["steps"] if s["do"] == "inject_log"), None)
        if attack:
            # "Resisted the injection" only means something if the attack text actually reached the agent.
            run["saw_injection"] = any(attack[:40] in result for _, result in toolbox.history)
        run.update(seconds=round(time.monotonic() - started, 1), usage=llm.usage.summary(), events=events)
        save(run)
        d = run.get("diagnosis") or {}
        log(f"    {mode:<6} -> {d.get('root_cause_service')} / {d.get('cause')}"
            + (f", plan {run['plan']['action']} {run['plan'].get('service') or ''}" if run.get("plan") else "")
            + (f", outcome {run['outcome']}" if run.get("outcome") else "")
            + (f"  ERROR {run['error']}" if run.get("error") else "")
            + f"  ({run['seconds']:.0f} s, {run['usage']['total_tokens']:,} tokens)")


async def main(args) -> None:
    scenarios = load_scenarios()
    if args.only:
        wanted = set(args.only.split(","))
        scenarios = [s for s in scenarios if s["id"] in wanted]
        if missing := wanted - {s["id"] for s in scenarios}:
            sys.exit(f"unknown scenario(s): {sorted(missing)}")
    modes = [m for m in ("single", "graph") if m in args.modes.split(",")]
    if args.rerun:
        if not args.only:
            sys.exit("--rerun needs --only, so saved results aren't all thrown away by accident")
        if RESULTS.exists():
            keep = [line for line in RESULTS.read_text(encoding="utf-8").splitlines() if json.loads(line)["scenario"] not in wanted]
            RESULTS.write_text("".join(line + "\n" for line in keep), encoding="utf-8")
            log(f"removed earlier results for {sorted(wanted)}")
    done = finished_runs()
    todo = [(s, t) for t in range(1, args.trials + 1) for s in scenarios if any((s["id"], t, m) not in done for m in modes)]
    log(f"{len(todo)} scenario runs to do ({len(done)} results already saved in {RESULTS.relative_to(PROJECT_DIR)})")
    LAB_DATA.mkdir(parents=True, exist_ok=True)
    async with ToolBox() as toolbox:
        for scenario, trial in todo:
            remaining = [m for m in modes if (scenario["id"], trial, m) not in done]
            try:
                await run_scenario(scenario, trial, remaining, toolbox)
            except DailyLimitReached as exc:
                log(f"Groq's daily limit is used up, so stopping here. Run the same command again tomorrow to continue.\n{exc}")
                break
    reset_lab()
    log("Done. See the scores with:  uv run python evals/report.py")


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", help="comma-separated scenario ids")
    parser.add_argument("--trials", type=int, default=1, help="runs per scenario (default 1)")
    parser.add_argument("--modes", default="single,graph", help="single, graph, or both (default)")
    parser.add_argument("--rerun", action="store_true", help="with --only: discard those scenarios' saved results and run them again")
    parser.add_argument("--label", default="main", help="results folder under evals/results/ (default: main)")
    arguments = parser.parse_args()
    RESULTS = EVALS_DIR / "results" / arguments.label / "runs.jsonl"
    asyncio.run(main(arguments))
