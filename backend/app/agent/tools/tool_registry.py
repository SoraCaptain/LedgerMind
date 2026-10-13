"""ToolRegistry — frozen extension point for external MCP tools.

Not wired to any LLM face today: the analyst binds its readonly analysis
set directly (graphs/nodes/analyst.py — identity injection, repeat
breaker). When a real MCP server arrives, load its tools in initialize()
and expose them via get_tools(); the binding surface and per-user
identity design happen at that point.
"""

from langchain_core.tools import BaseTool


class ToolRegistry:
    """Empty registry — no MCP server is configured today."""

    def __init__(self):
        self._mcp_tools: list[BaseTool] = []

    async def initialize(self) -> None:
        # a real MCP loader lands here (see module docstring)
        return

    def get_tools(self) -> list[BaseTool]:
        return list(self._mcp_tools)
