"""MCP client stub — loads vision tools when MCP server is available."""

from langchain_core.tools import BaseTool
from mcp import ClientSession


async def load_vision_mcp_tools() -> tuple[ClientSession | None, list[BaseTool]]:
    """
    Connect to the vision_bridge MCP server and load OCR/VLM tools.
    Returns (client, tools) or (None, []) if unavailable.
    """
    # Full MCP integration requires server URL + transport setup — stubbed for now
    return None, []
