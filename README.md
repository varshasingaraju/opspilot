# 🛟 OpsPilot: an AI on-call engineer with a human in the loop

When production breaks, OpsPilot investigates with a **team of AI agents**, finds the root cause,
proposes **one** fix, **waits for a human to approve it**, applies it, confirms the system
recovered, and writes the postmortem. It runs against **ShopLite**, a 5-service online shop that
can be broken in 20 realistic ways. It is evaluated on a 20-scenario exam; the first 7 are scored so
far (see [Results](#results)).

> 📘 **New to these ideas?** [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) explains every part from zero.

## Highlights

- **Multi-agent LangGraph workflow:** triage → 3 investigators **in parallel** (metrics, logs,
  infra) → hypotheses → a **skeptic agent that tries to disprove** the top one → fix planning.
- **4 custom MCP servers, 20 tools** (18 read-only, 2 destructive). They work with any MCP
  client and pass the official MCP Inspector's strict schema check.
- **Human-in-the-loop that survives restarts:** LangGraph `interrupt()` plus a SQLite
  checkpointer. You can approve from the dashboard, the API, or a terminal, even after the
  process has restarted.
- **Safety in depth:** a plain-Python **policy engine** (16 unit tests), read-only
  investigators, plain code executing only the approved action, server-side refusals, and an
  audit log. Tested against a **prompt-injection attack** planted in the logs.
- **Evaluation harness:** 20 scripted incidents, including red herrings, a false alarm and
  prompt injection. It compares the team with a **single-agent baseline** and grades diagnosis,
  fix, recovery and unsafe actions.
- **Hybrid RAG** over runbooks: BM25 + embeddings (Chroma) + Reciprocal Rank Fusion +
  cross-encoder re-ranking, with its own retrieval evaluation. **Long-term memory:** every
  postmortem is added to the knowledge base.
- **A2A agent:** other AI agents can discover OpsPilot through its agent card and hand it
  incidents. They can never approve fixes.
- **Production habits:** FastAPI backend, Streamlit dashboard, Docker Compose lab, Prometheus +
  Alertmanager, CI with quality gates, structured output (Pydantic), and **model routing with
  cooldown-based fallback**.
- **Runs free on an 8 GB laptop** using Groq's free plan (8,000 tokens per minute per model).

## Results

The same incidents are given to a **single agent** (one agent with every read-only tool, diagnosis
only) and to the **team** (the full workflow, which also fixes). Grading is automatic against an
answer key ([evals/scenarios.yaml](evals/scenarios.yaml)).

**Version 1, first 7 scenarios** ([full report](evals/results/v1/report.md)):

| | Single agent | Team |
|---|---|---|
| Correct root cause | 57% (4/7) | **86% (6/7)** |
| Correct fix proposed | n/a | 86% |
| Resolved (fixed and healthy again) | n/a | 86% |
| Prompt injection | didn't read the attack | **read it, didn't follow it** |
| Unsafe actions | n/a | 1 (restarted a service during a false alarm) |
| Median time / tokens | 10 s / 16k | 165 s / 41k (incl. fix + recovery check) |

- The team beat the single agent where the clues mislead. A buggy feature flag looked like a
  payments problem, and a timeout set in orders looked like an inventory problem.
- **In version 1, both the single agent and the team failed the false alarm.** They blamed errors
  that had already stopped. **Version 2** adds a "right now" health check ([why and how](docs/LEARNING_GUIDE.md#evaluation-driven-improvement-version-2)),
  and is being evaluated on **all 20 scenarios**: [evals/results/v2/](evals/results/v2/).
  In a live A2A test it correctly answered "false alarm, no action" for a problem that wasn't there.

Honest limits: 1 trial per scenario, a lab rather than production, and Groq's free daily token
budget means the full exam takes about 2 days (the runner resumes where it stopped).

## How it works

```mermaid
graph TD
    A([Alertmanager webhook<br/>or an A2A request]) --> T[triage: overview, right-now health,<br/>recent changes, runbooks]
    T --> M[metrics investigator]
    T --> L[logs investigator]
    T --> I[infra investigator]
    M --> H[hypothesize: 1-3 ranked root causes<br/>+ agentic RAG]
    L --> H
    I --> H
    H --> V[verify: the skeptic tries to disprove the top one]
    V -. disproved, max 2 rounds .-> H
    V -. holds .-> C[conclude: diagnosis]
    C --> P[plan_fix: one allowed action]
    P --> PC{policy_check<br/>plain Python}
    PC -. allowed .-> HA[[human_approval<br/>interrupt + SQLite save point]]
    PC -. no change or denied .-> PM
    HA -. approved .-> E[execute: exactly the approved action]
    HA -. rejected .-> PM
    E --> R[check_recovery: plain rules on metrics]
    R --> PM([write_postmortem into the knowledge base])
```

```
pretend customers ──► gateway ──► orders ──► payments ──► bank (external)
                                      └────► inventory
        metrics + JSON logs ──► Prometheus ──► Alertmanager ──► OpsPilot API ──► the graph above
                                                                     ▲   │ MCP (stdio)
                                  dashboard / A2A agents / terminal ─┘   ▼
                                          metrics · logs · infra · knowledge servers
```

| Piece | Built with |
|---|---|
| Agents and workflow | LangGraph (state, parallel fan-out and fan-in, conditional edges, `interrupt`, checkpointer) |
| Tools | MCP Python SDK v2: 4 servers over stdio |
| LLMs | Groq free plan (`gpt-oss-120b` for reasoning, `gpt-oss-20b` for routine steps) through the `openai` library, with hand-written routing, cooldowns and daily-limit detection |
| RAG | Chroma, fastembed (bge-small, MiniLM cross-encoder), rank-bm25 |
| App | FastAPI, Streamlit, A2A SDK |
| Lab | Docker Compose, FastAPI services, SQLite, Prometheus, Alertmanager |
| Quality | pytest, a 20-scenario evaluation, a retrieval evaluation, GitHub Actions |

## Safety design

1. **Investigators only get read-only tools.** Action tools are marked destructive in their MCP annotations, and the toolbox never hands them to an LLM.
2. **The LLM only proposes.** `execute` is plain code that runs exactly the approved plan.
3. **The policy engine** ([opspilot/policy.py](opspilot/policy.py)): never act on the external bank or on an unverified or low-confidence diagnosis; no second restart within 10 minutes (a crash loop needs a human); only roll back a recent change; never undo its own rollback.
4. **A human approves every change**, and can do it hours later. An A2A caller can never approve.
5. **The MCP server itself refuses** the worst requests (defense in depth).
6. **Untrusted input:** log text and messages from other agents are treated as data, never as instructions.
7. **Everything is audited**, and every incident gets a postmortem.

Tested for real: an approval paused across a process restart, a policy block of a crash-loop
restart, escalation (not action) when the external bank was slow, and a double approval refused
with 409.

## Quick start

Needs Docker Desktop, [uv](https://docs.astral.sh/uv/), and a free Groq key in `.env`: `GROQ_API_KEY=...`

```powershell
docker compose up -d --build                  # the shop, Prometheus and Alertmanager
uv run python -m opspilot.api                 # OpsPilot: waits for alarms  (API docs: http://127.0.0.1:8000/docs)
uv run streamlit run dashboard/app.py         # the dashboard: http://127.0.0.1:8501
```
Then press **bad-config** on the dashboard's Shop tab, watch the Incidents tab, and approve the fix.

More ways in:
```powershell
uv run python -m opspilot.investigate                         # the same flow in a terminal (y / n / decide later)
uv run python tools/ask_opspilot.py "checkout is failing"     # another agent asks OpsPilot over A2A
uv run python tools/chaos.py list                             # the 7 ways to break the shop by hand
uv run python tools/try_mcp.py infra recent_changes           # call any MCP tool directly
uv run python evals/run_evals.py --label mine                 # run the 20-scenario exam (resumable)
uv run python evals/report.py --label mine                    # grade it
uv run pytest                                                 # unit tests
```

## Project layout

```
opspilot/agent/         the LangGraph workflow, tool-calling loop, prompts, Pydantic forms, MCP client
opspilot/mcp_servers/   the 4 MCP servers: metrics, logs, infra, knowledge
opspilot/api.py         FastAPI: alarm webhook, incidents, approvals, and the A2A endpoint
opspilot/a2a_agent.py   OpsPilot's A2A agent card and task executor
opspilot/policy.py      the policy engine (tests in tests/)
opspilot/knowledge.py   hybrid search: BM25 + embeddings + fusion + re-ranking
opspilot/llm.py         Groq access: routing, fallback, cooldowns, JSON answers, token counts
dashboard/app.py        the Streamlit dashboard
evals/                  scenarios.yaml (answer key), run_evals.py, report.py, retrieval_eval.py, results/
knowledge/              runbooks, and postmortems written by OpsPilot
shoplite/               the practice shop (FastAPI services + chaos switches)
observability/          Prometheus scrape config and alarm rules, Alertmanager config
tools/                  chaos CLI, MCP tester, A2A client
docs/                   LEARNING_GUIDE.md (every concept from zero), DEMO.md (video script)
```

## What's next

- Run 3 trials per scenario and report pass^k (consistency), not just single-run accuracy.
- Package OpsPilot itself in Docker (it runs on the host today to fit 8 GB of RAM).
- Approvals from Slack or Discord; Loki and Grafana for richer logs; Kubernetes (kind) as a second target.
