"""OpsPilot's four MCP servers: metrics, logs, infra and knowledge.

Error handling rule for every tool: raise ToolError for failures we expect (a bad
service name, Prometheus unreachable). Its message goes back to the agent so it
can correct itself. Any other exception counts as a crash: the agent only sees
"Error executing tool", and the details stay in the server's own output.
"""

import logging

from mcp.server.mcpserver.exceptions import ToolError

from opspilot.config import SERVICES

# httpx logs every request at INFO level. Inside an MCP server that is just noise
# on stderr, so only show its warnings and errors.
logging.getLogger("httpx").setLevel(logging.WARNING)


def check_service(service: str) -> None:
    """Refuse anything that isn't a known ShopLite service, so tools can't be pointed elsewhere."""
    if service not in SERVICES:
        raise ToolError(f"unknown service {service!r}; choose from {sorted(SERVICES)}")
