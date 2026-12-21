"""MCP server: searches OpsPilot's knowledge base (runbooks and past postmortems).

This is the "retrieval" in RAG: the agent asks a question, gets back the most
relevant sections, and reasons with them. See opspilot/knowledge.py for how the
search works.

Try it:  uv run python tools/try_mcp.py knowledge search_knowledge query="payments timing out"
"""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from opspilot.config import KNOWLEDGE_DIR
from opspilot.knowledge import KnowledgeBase

server = MCPServer(
    name="opspilot-knowledge",
    log_level="WARNING",  # keep stderr quiet: only real problems
    instructions="Search ShopLite's runbooks and past incident postmortems. Use search_knowledge first.",
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
knowledge = KnowledgeBase()


@server.tool(annotations=READ_ONLY)
def search_knowledge(query: str, top_k: int = 3) -> dict:
    """Search the runbooks and past postmortems. Returns the most relevant sections, best first,
    each with its source document. Ask specific questions ('what does exit code 137 mean',
    'payments timing out calling the bank') or paste an error message."""
    return {"query": query, "results": knowledge.search(query, k=max(1, min(top_k, 10)))}


@server.tool(annotations=READ_ONLY)
def list_documents() -> dict:
    """Every document in the knowledge base with its title. Runbooks are how-to guides;
    postmortems are reports of past incidents."""
    documents = {}
    for chunk in knowledge.chunks.values():
        documents.setdefault(chunk.source, chunk.title)
    return {"documents": [{"source": s, "title": t} for s, t in sorted(documents.items())]}


@server.tool(annotations=READ_ONLY)
def read_document(source: str) -> dict:
    """The full text of one document, e.g. source='runbooks/service-down.md'."""
    path = (KNOWLEDGE_DIR / source).resolve()
    # Refuse paths outside the knowledge folder, e.g. '../../.env', so this tool can't read other files.
    if KNOWLEDGE_DIR.resolve() not in path.parents or path.suffix != ".md" or not path.is_file():
        raise ToolError(f"no document {source!r}; see list_documents")
    return {"source": source, "text": path.read_text(encoding="utf-8")}


if __name__ == "__main__":
    server.run()
