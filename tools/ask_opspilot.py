"""A tiny "ChatOps agent" that asks OpsPilot for help over A2A, like a Slack or Discord bot would.

    uv run python tools/ask_opspilot.py "customers say checkout is failing"

It finds OpsPilot through its agent card, sends the report as an A2A task, prints the
status updates as they stream in, then prints the result. It cannot approve fixes:
that stays with humans, through the OpsPilot API.
"""

import asyncio
import json
import sys
from uuid import uuid4

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.types import Message, Part, Role, SendMessageRequest, TaskState

OPSPILOT = "http://127.0.0.1:8000"


def texts(parts) -> str:
    return " ".join(p.text for p in parts if p.text)


async def main(report: str) -> None:
    # Investigations take minutes, so allow long waits for streamed updates.
    http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))
    # Discovery: read OpsPilot's agent card (/.well-known/agent-card.json) to learn its skills and address.
    card = await A2ACardResolver(http, OPSPILOT).get_agent_card()
    print(f"Found agent: {card.name}. Skills: {', '.join(s.name for s in card.skills)}")
    client = await create_client(card, client_config=ClientConfig(httpx_client=http))
    print(f"Sending: {report!r}\n")

    request = SendMessageRequest(message=Message(message_id=uuid4().hex, role=Role.ROLE_USER, parts=[Part(text=report)]))
    async for response in client.send_message(request):
        if response.HasField("status_update"):
            status = response.status_update.status
            print(f"[status] {TaskState.Name(status.state)}: {texts(status.message.parts)}")
        elif response.HasField("artifact_update"):
            result = json.loads(texts(response.artifact_update.artifact.parts))
            print("\n=== OpsPilot's answer ===")
            print(result["summary"])
            if result["needs_human_approval"]:
                print(f"\nNote: this agent can't approve fixes. A human must: {result['approve_with']}")
        elif response.HasField("task"):
            print(f"[task] {response.task.id}")
        elif response.HasField("message"):
            print(f"[message] {texts(response.message.parts)}")
    await http.aclose()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(" ".join(sys.argv[1:])))
