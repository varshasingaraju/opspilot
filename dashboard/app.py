"""The OpsPilot dashboard: watch the shop, follow incidents live, and approve or reject fixes.

    uv run streamlit run dashboard/app.py        # opens http://localhost:8501

It needs the OpsPilot API running (uv run python -m opspilot.api). The dashboard only
talks to the API, Prometheus and Alertmanager; all the decisions happen in the API.
"""

import sys
from pathlib import Path

import httpx
import streamlit as st

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from opspilot.config import ALERTMANAGER_URL, PROMETHEUS_URL, SERVICES  # noqa: E402
from tools.chaos import BREAKS  # noqa: E402
from tools.chaos import reset as reset_shop  # noqa: E402

API = "http://127.0.0.1:8000"
STATUS_ICONS = {
    "investigating": "🔎", "awaiting_approval": "⏸️", "fixing": "🔧", "resolved": "✅", "not_recovered": "⚠️",
    "blocked_by_policy": "🛑", "escalated": "📣", "rejected": "✋", "no_action": "➖", "action_failed": "❌", "failed": "❌",
}

st.set_page_config(page_title="OpsPilot", page_icon="🛟", layout="wide")


def get(url: str, **params):
    try:
        reply = httpx.get(url, params=params, timeout=5)
        reply.raise_for_status()
        return reply.json()
    except httpx.HTTPError:
        return None


def promql(query: str) -> dict[str, float]:
    data = get(f"{PROMETHEUS_URL}/api/v1/query", query=query)
    return {r["metric"].get("service"): float(r["value"][1]) for r in (data or {}).get("data", {}).get("result", [])}


# ------------------------------------------------------------------- the shop


@st.fragment(run_every="5s")
def shop_health() -> None:
    up = promql('up{job="shoplite"}')
    rps = promql("sum by (service) (rate(http_requests_total[1m]))")
    errors = promql('sum by (service) (rate(http_requests_total{status=~"5.."}[1m]))')
    cpu = promql('rate(process_cpu_seconds_total{job="shoplite"}[1m])')
    columns = st.columns(len(SERVICES))
    for column, service in zip(columns, SERVICES):
        with column:
            reachable = up.get(service) == 1
            error_pct = 100 * errors.get(service, 0) / rps[service] if rps.get(service) else 0
            st.metric(f"{'🟢' if reachable and error_pct < 5 else '🔴'} {service}", f"{error_pct:.1f}% errors")
            st.caption(f"{cpu.get(service, 0):.2f} of 0.5 CPU cores" if reachable else "unreachable")
    alarms = get(f"{ALERTMANAGER_URL}/api/v2/alerts", active="true") or []
    if alarms:
        for a in alarms:
            st.error(f"🚨 **{a['labels']['alertname']}**: {a['annotations'].get('summary', '')}")
    else:
        st.success("No alarms firing")


def shop_tab() -> None:
    st.subheader("ShopLite right now")
    shop_health()
    st.divider()
    st.subheader("Break it (for demos)")
    st.caption("Each button copies a real kind of incident. With the API running, the alarm starts an investigation by itself.")
    columns = st.columns(4)
    for i, (name, (service, method, path, body, description)) in enumerate(BREAKS.items()):
        with columns[i % 4]:
            if st.button(name, help=description, use_container_width=True):
                reply = httpx.request(method, SERVICES[service] + path, json=body, timeout=10)
                st.toast(f"Broke {service}: {description}" if reply.is_success else f"Failed: {reply.text[:100]}")
    if st.button("Reset the shop to normal", type="secondary"):
        with st.spinner("Recreating the ShopLite containers..."):
            reset_shop()
        st.toast("Shop reset. Alarms clear within about a minute.")


# -------------------------------------------------------------- incidents


def decision_form(incident_id: str, proposal: dict) -> None:
    plan, policy = proposal["plan"], proposal["policy"]
    target = f"{plan['service']} {plan.get('setting_key') or ''}".strip()
    st.warning(f"### ⏸️ Approval needed: `{plan['action']}` on **{target}**")
    st.write(f"**Why:** {plan['reason']}")
    st.write(f"**Expected outcome:** {plan['expected_outcome']}")
    st.write(f"**Policy check:** allowed, **{policy['risk']} risk**. {'; '.join(policy['reasons'])}")
    with st.form(f"decide-{incident_id}"):
        name = st.text_input("Your name (recorded in the audit log)")
        note = st.text_input("Note (optional)")
        approve, reject = st.columns(2)
        approved = approve.form_submit_button("✅ Approve", type="primary", use_container_width=True)
        rejected = reject.form_submit_button("✋ Reject", use_container_width=True)
    if approved or rejected:
        if not name.strip():
            st.error("Please enter your name: every decision is recorded.")
            return
        reply = httpx.post(f"{API}/incidents/{incident_id}/decision",
                           json={"approved": approved, "by": name.strip(), "note": note}, timeout=10)
        st.toast("Decision sent" if reply.is_success else f"Refused: {reply.json().get('detail')}")


@st.fragment(run_every="4s")
def incident_detail(incident_id: str) -> None:
    incident = get(f"{API}/incidents/{incident_id}")
    if incident is None:
        st.error("Can't load this incident. Is the API running?")
        return
    alert = incident["alert"]
    st.markdown(f"### {STATUS_ICONS.get(incident['status'], '•')} {incident_id}: **{incident['status']}**")
    st.caption(f"Alarm: {alert['name']}: {alert['summary']}")

    if incident.get("waiting_for_approval"):
        decision_form(incident_id, incident["waiting_for_approval"])

    left, right = st.columns([3, 2])
    with left:
        d = incident.get("diagnosis")
        if d:
            st.markdown(f"**Root cause:** `{d['root_cause_service']}` / `{d['cause']}` "
                        f"(confidence {d['confidence']:.0%}, {'verified ✔' if d['verified'] else 'NOT verified'})")
            st.write(d["summary"])
            with st.expander("Evidence"):
                for item in d["evidence"]:
                    st.write(f"- {item}")
        if incident.get("recovery"):
            r = incident["recovery"]
            (st.success if r["recovered"] else st.error)(
                f"Recovery: {'healthy again' if r['recovered'] else 'NOT healthy'} after {r['seconds']} s")
        if incident.get("postmortem"):
            with st.expander("📄 Postmortem", expanded=incident["status"] not in ("investigating", "fixing")):
                st.markdown(incident["postmortem"])
    with right:
        st.markdown("**Timeline**")
        for entry in incident.get("timeline") or []:
            st.write(f"`{entry['time'][11:19]}` {entry['event']}")
        with st.expander(f"Agent steps ({len(incident.get('live_events', []))})",
                         expanded=incident["status"] == "investigating"):
            for e in incident.get("live_events", [])[-40:]:
                st.caption(f"`{e['time'][11:19]}` **{e['step']}** {e['text'][:300]}")


def incidents_tab() -> None:
    incidents = get(f"{API}/incidents")
    if incidents is None:
        st.error("The OpsPilot API isn't reachable. Start it with:  uv run python -m opspilot.api")
        return
    if not incidents:
        st.info("No incidents yet. Break something on the Shop tab.")
        return
    labels = {i["id"]: f"{STATUS_ICONS.get(i['status'], '•')} {i['id']}: {i['alert']['name']} ({i['status']})" for i in incidents}
    chosen = st.selectbox("Incident", list(labels), format_func=labels.get)
    incident_detail(chosen)


# -------------------------------------------------------------- evaluation


def evaluation_tab() -> None:
    reports = {p.parent.name: p for p in sorted((PROJECT_DIR / "evals" / "results").glob("*/report.md"))}
    if not reports:
        st.info("No evaluation yet. Run: uv run python evals/run_evals.py, then: uv run python evals/report.py")
        return
    label = st.radio("Results", list(reports), index=len(reports) - 1, horizontal=True)
    st.markdown(reports[label].read_text(encoding="utf-8"))


st.title("🛟 OpsPilot")
st.caption("An AI on-call engineer. It investigates, proposes a fix, and waits for a human to approve it.")
shop, incidents, evaluation = st.tabs(["🏪 Shop", "🚨 Incidents", "📊 Evaluation"])
with shop:
    shop_tab()
with incidents:
    incidents_tab()
with evaluation:
    evaluation_tab()
