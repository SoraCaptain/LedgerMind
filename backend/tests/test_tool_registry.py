"""ToolRegistry is a frozen extension point for external MCP tools.

Empty and inert today, but runtime instantiates it at startup — it must
initialize cleanly and stay importable as the seam where a real MCP
loader lands (see tool_registry.py's module docstring).
"""

from app.agent.tools.tool_registry import ToolRegistry


async def test_registry_initializes_empty():
    reg = ToolRegistry()
    await reg.initialize()          # no MCP server configured — no raise
    assert reg.get_tools() == []
