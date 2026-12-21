"""The think -> act -> observe loop from Part 2 of the learning guide, written out by hand.

1. Send the conversation and the tool descriptions to the LLM.
2. If it asks for tools, run them (in parallel) and add the results to the conversation.
3. Repeat until it answers without asking for tools, or its rounds run out.

The LLM never runs anything itself: it only asks. ToolBox.call decides, and it
refuses any tool that isn't on this agent's list.
"""

import asyncio
import json
from collections.abc import Callable

# About 3,000 tokens of conversation. With the tool descriptions and the reply, each request
# then stays under the free plan's 8,000 tokens per minute.
CONTEXT_BUDGET_CHARS = 12_000
SHORTENED_CHARS = 400


async def run_tool_agent(
    llm,
    toolbox,
    *,
    name: str,
    system: str,
    task: str,
    tools: list[str],
    tier: str = "fast",
    max_rounds: int = 3,
    emit: Callable[[str, str], None] = lambda who, text: None,
) -> str:
    """Let one agent investigate with its tools; return its final written report."""
    schemas = toolbox.schemas(tools)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    for _ in range(max_rounds):
        _fit_budget(messages)
        reply = await llm.chat(messages, tier, tools=schemas)
        if not reply.tool_calls:
            return reply.content or ""
        calls = [{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments} for tc in reply.tool_calls]
        messages.append(
            {
                "role": "assistant",
                "content": reply.content or "",
                "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in calls
                ],
            }
        )
        for c in calls:
            emit(name, f"-> {c['name']}({_short_args(c['arguments'])})")
        results = await asyncio.gather(*(toolbox.call(c["name"], c["arguments"], allowed=tools) for c in calls))
        for c, result in zip(calls, results):
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})

    messages.append({"role": "user", "content": "You have used all your tool calls. Write your final report now, from what you found."})
    _fit_budget(messages)
    reply = await llm.chat(messages, tier)
    return reply.content or ""


def _fit_budget(messages: list[dict]) -> None:
    """Context management: if the conversation is too long, shorten the OLDEST tool results
    first. Recent results matter most for the next step."""
    for message in messages:
        if sum(len(json.dumps(m)) for m in messages) <= CONTEXT_BUDGET_CHARS:
            return
        if message["role"] == "tool" and len(message["content"]) > SHORTENED_CHARS:
            message["content"] = message["content"][:SHORTENED_CHARS] + " ... [older result shortened to save space]"


def _short_args(arguments: str) -> str:
    try:
        return ", ".join(f"{k}={v}" for k, v in json.loads(arguments or "{}").items())
    except (json.JSONDecodeError, AttributeError):
        return arguments[:80]
