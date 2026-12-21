"""Talk to an OpsPilot MCP server from the command line, the same way the agent will.

    uv run python tools/try_mcp.py metrics                                  # list its tools
    uv run python tools/try_mcp.py metrics service_overview                 # call a tool
    uv run python tools/try_mcp.py logs error_summary service=payments minutes=5

Servers: metrics, logs, infra, knowledge. Arguments are key=value pairs.

This starts the server as a separate program and talks to it over stdin/stdout
(the MCP "stdio" transport), exactly like an MCP client such as Claude Desktop,
VS Code, or our own agent in week 3.
"""

import asyncio
import json
import sys
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

PROJECT_DIR = Path(__file__).resolve().parent.parent
SERVERS = ("metrics", "logs", "infra", "knowledge")


def parse_value(text: str):
    """'5' -> 5, '0.5' -> 0.5, 'true' -> True, anything else stays text."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def main(server_name: str, tool: str | None, arguments: dict) -> None:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", f"opspilot.mcp_servers.{server_name}_server"], cwd=PROJECT_DIR
    )
    async with Client(params) as client:
        if tool is None:
            for t in (await client.list_tools()).tools:
                print(f"\n{t.name}({', '.join(t.input_schema.get('properties', {}))})")
                print(f"    {' '.join((t.description or '').split())}")
            return
        result = await client.call_tool(tool, arguments)
        if result.is_error:
            print("TOOL ERROR:", " ".join(c.text for c in result.content if hasattr(c, "text")))
        elif result.structured_content is not None:
            print(json.dumps(result.structured_content, indent=2))
        else:
            print("\n".join(c.text for c in result.content if hasattr(c, "text")))


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in SERVERS:
        sys.exit(__doc__)
    args = dict(pair.split("=", 1) for pair in sys.argv[3:])
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None, {k: parse_value(v) for k, v in args.items()}))
