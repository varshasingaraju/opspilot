"""Connects the agent to the four MCP servers and lets it call their tools by name.

This is the MCP *client* side: each server is started as a separate program and
spoken to over stdin/stdout, exactly like tools/try_mcp.py does.
"""

import json
import os
import sys
from contextlib import AsyncExitStack

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from opspilot.config import PROJECT_DIR

SERVERS = ("metrics", "logs", "infra", "knowledge")
MAX_RESULT_CHARS = 2500  # about 600 tokens; longer tool results are cut to protect the context window


def _strip_titles(schema):
    """Remove the 'title' fields Pydantic adds to every parameter. The LLM doesn't need them,
    and on a budget of 8,000 tokens per minute every token counts."""
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


class ToolBox:
    """Usage:
        async with ToolBox() as tools:
            tools.names("logs")                           # the logs server's tool names
            await tools.call("error_summary", {"service": "payments"})
    """

    async def __aenter__(self):
        self._stack = AsyncExitStack()
        self._tools = {}  # tool name -> (server name, client, tool definition)
        self.history: list[tuple[str, str]] = []  # (tool, result) of every call; the evaluation inspects it
        # MCP servers only inherit a small safe set of environment variables (least privilege: they
        # never see the Groq key). Pass on OpsPilot's own switches, such as the evaluation's memory switch.
        switches = {k: v for k, v in os.environ.items() if k.startswith("OPSPILOT_")}
        for server in SERVERS:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", f"opspilot.mcp_servers.{server}_server"],
                cwd=PROJECT_DIR,
                env=switches or None,
            )
            client = await self._stack.enter_async_context(Client(params))
            for tool in (await client.list_tools()).tools:
                self._tools[tool.name] = (server, client, tool)
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    def is_read_only(self, name: str) -> bool:
        """What the server declared in the tool's MCP annotations (readOnlyHint)."""
        annotations = self._tools[name][2].annotations
        return bool(annotations and annotations.read_only_hint)

    def names(self, *servers: str, exclude: tuple[str, ...] = ()) -> list[str]:
        """READ-ONLY tool names from the given servers (all servers if none are given).
        Action tools are never included, so no LLM can be handed one by accident."""
        wanted = servers or SERVERS
        return [
            name
            for name, (server, _, _) in self._tools.items()
            if server in wanted and name not in exclude and self.is_read_only(name)
        ]

    def action_names(self) -> list[str]:
        """Tools that change the system. Only the execute step uses these, after human approval."""
        return [name for name in self._tools if not self.is_read_only(name)]

    def schemas(self, names: list[str]) -> list[dict]:
        """Tool descriptions in the format the LLM API expects (OpenAI "function" tools)."""
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": " ".join((self._tools[name][2].description or "").split()),
                    "parameters": _strip_titles(self._tools[name][2].input_schema),
                },
            }
            for name in names
        ]

    async def call(
        self, name: str, arguments: dict | str, allowed: list[str] | None = None, max_chars: int = MAX_RESULT_CHARS
    ) -> str:
        """Run a tool and return its result as compact text for the LLM.
        Problems come back as text starting with 'ERROR', so the agent can react instead of crashing."""
        if allowed is not None and name not in allowed:
            return f"ERROR: tool {name!r} is not available to you. Available: {allowed}"
        if name not in self._tools:
            return f"ERROR: there is no tool called {name!r}"
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError:
                return "ERROR: the tool arguments were not valid JSON"
        result = await self._tools[name][1].call_tool(name, arguments)
        if result.structured_content is not None:
            text = json.dumps(result.structured_content, separators=(",", ":"), ensure_ascii=False)
        else:
            text = "\n".join(c.text for c in result.content if hasattr(c, "text"))
        if result.is_error:
            text = "ERROR: " + text
        if len(text) > max_chars:
            text = text[:max_chars] + f"... [cut: result was {len(text)} characters]"
        self.history.append((name, text))
        return text
