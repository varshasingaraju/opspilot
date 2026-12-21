"""OpsPilot as an A2A agent: other AI agents can report a problem and get a diagnosis back.

MCP connects an agent to TOOLS. A2A (Agent2Agent) connects an agent to other AGENTS,
possibly built by other teams or companies:
  * OpsPilot publishes an "agent card" at /.well-known/agent-card.json saying who it is
    and what it can do (its skills), so other agents can discover it.
  * Other agents send it a task over JSON-RPC at /a2a, and receive status updates and a
    result (an "artifact") back.

Safety: another agent can ASK for an investigation, but it can never approve a fix.
If OpsPilot proposes a change, the task ends with the diagnosis and says that a human
must approve it through the OpsPilot API. Text from other agents is untrusted, like
log text: it only becomes the incident's description, and the policy engine and the
human approval still guard every change.

Try it (with the API running):  uv run python tools/ask_opspilot.py "customers say checkout is failing"
"""

import json
from collections.abc import Awaitable, Callable

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import add_a2a_routes_to_fastapi, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol
from fastapi import FastAPI

A2A_PATH = "/a2a"


def agent_card(base_url: str) -> AgentCard:
    return AgentCard(
        name="OpsPilot",
        description="An AI on-call engineer for the ShopLite online shop. It investigates incidents with a team of "
        "agents and proposes a fix, which a human must approve.",
        version="0.6.0",
        supported_interfaces=[
            AgentInterface(url=base_url + A2A_PATH, protocol_binding=TransportProtocol.JSONRPC.value, protocol_version=PROTOCOL_VERSION_1_0)
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id="investigate_incident",
                name="Investigate an incident",
                description="Describe a problem with ShopLite (or just ask OpsPilot to look at the alarms that are "
                "firing). Returns the root cause, the evidence and the proposed fix. Fixes are never applied without "
                "a human's approval.",
                tags=["sre", "incident", "diagnosis", "root-cause"],
                examples=["Customers say checkout is failing", "Is anything wrong with payments right now?"],
            )
        ],
    )


class OpsPilotExecutor(AgentExecutor):
    """Runs one A2A task: investigate what the other agent reported and send back the result."""

    def __init__(self, investigate: Callable[[str], Awaitable[dict]]):
        self.investigate = investigate  # provided by the API, so A2A shares its one-incident-at-a-time queue

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        report = context.get_user_input().strip() or "Please check the alarms that are firing."
        await updater.start_work(updater.new_agent_message([Part(text="OpsPilot is investigating; this usually takes 1-4 minutes.")]))

        result = await self.investigate(report)

        await updater.add_artifact(
            [Part(text=json.dumps(result, indent=2, ensure_ascii=False), media_type="application/json")], name="incident"
        )
        await updater.complete(updater.new_agent_message([Part(text=result["summary"])]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # An investigation can't be stopped halfway through a step; say so instead of pretending.
        raise NotImplementedError("OpsPilot investigations cannot be cancelled over A2A")


def mount(app: FastAPI, base_url: str, investigate: Callable[[str], Awaitable[dict]]) -> None:
    """Add the agent card and the A2A endpoint to the OpsPilot API."""
    card = agent_card(base_url)
    handler = DefaultRequestHandler(agent_executor=OpsPilotExecutor(investigate), task_store=InMemoryTaskStore(), agent_card=card)
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url=A2A_PATH),
    )
