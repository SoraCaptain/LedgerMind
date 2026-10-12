"""ToolRegistry — hybrid tool loading (native + mcp + skills)."""

from typing import Optional

from langchain_core.tools import BaseTool

from app.agent.config import settings as agent_settings
from app.agent.tools import (
    record_transaction,
    find_duplicates_tool,
    suggest_category_tool,
    monthly_summary_tool,
    compare_periods_tool,
    spend_forecast_tool,
    find_recurring_tool,
    calculator_tool,
    query_transactions,
    update_transaction,
    delete_transaction,
    create_ledger_tool,
    list_ledgers_tool,
    get_active_ledger_tool,
    switch_ledger_tool,
    update_ledger_tool,
    delete_ledger_tool,
    create_account_tool,
    list_accounts_tool,
    get_account_balance_tool,
    get_account_types_tool,
    adjust_account_balance_tool,
    delete_account_tool,
    merge_accounts_tool,
    create_category_tool,
    list_categories_tool,
    update_category_tool,
    delete_category_tool,
    add_currency_tool,
    list_currencies_tool,
    get_exchange_rate_tool,
    historical_exchange_rate_tool,
    set_budget_tool,
    get_budget_tool,
    get_budget_status_tool,
    recommend_category_split_tool,
    ocr_image_tool,
    vlm_understand_image_tool,
)

NATIVE_TOOLS: list[BaseTool] = [
    record_transaction,
    find_duplicates_tool,
    suggest_category_tool,
    monthly_summary_tool,
    compare_periods_tool,
    spend_forecast_tool,
    find_recurring_tool,
    calculator_tool,
    query_transactions,
    update_transaction,
    delete_transaction,
    create_ledger_tool,
    list_ledgers_tool,
    get_active_ledger_tool,
    switch_ledger_tool,
    update_ledger_tool,
    delete_ledger_tool,
    create_account_tool,
    list_accounts_tool,
    get_account_balance_tool,
    get_account_types_tool,
    adjust_account_balance_tool,
    delete_account_tool,
    merge_accounts_tool,
    create_category_tool,
    list_categories_tool,
    update_category_tool,
    delete_category_tool,
    add_currency_tool,
    list_currencies_tool,
    get_exchange_rate_tool,
    historical_exchange_rate_tool,
    set_budget_tool,
    get_budget_tool,
    get_budget_status_tool,
    recommend_category_split_tool,
    ocr_image_tool,
    vlm_understand_image_tool,
]


class ToolRegistry:
    """Unified tool registry — hybrid mode (native + optional mcp + skills)."""

    def __init__(self):
        self.mode = agent_settings.tool_execution_mode
        self._native_tools: list[BaseTool] = NATIVE_TOOLS
        self._mcp_tools: list[BaseTool] = []
        self._skill_tools: list[BaseTool] = []
        self._initialized = False

    async def initialize(self):
        if self._initialized:
            return

        # MCP loading (when vision_source=mcp and a vision_mcp_server is available)
        if agent_settings.vision_source == "mcp":
            try:
                from app.agent.mcp_clients.vision_mcp_client import load_vision_mcp_tools
                _, mcp_tools = await load_vision_mcp_tools()
                self._mcp_tools = list(mcp_tools) if mcp_tools else []
            except Exception:
                self._mcp_tools = []

        # Skills loading (when enable_skills is True)
        if agent_settings.enable_skills:
            try:
                from app.agent.skills.registry import SkillRegistry
                registry = SkillRegistry()
                self._skill_tools = registry.get_tools()
            except Exception:
                pass

        self._initialized = True

    def get_tools(self) -> list[BaseTool]:
        """Return all tools based on current mode."""
        if not self._initialized:
            raise RuntimeError("ToolRegistry must be initialized first")

        all_tools: dict[str, BaseTool] = {}
        for tool in self._native_tools:
            all_tools[tool.name] = tool
        for tool in self._skill_tools:
            if tool.name not in all_tools:
                all_tools[tool.name] = tool
        for tool in self._mcp_tools:
            if tool.name not in all_tools:
                all_tools[tool.name] = tool
        return list(all_tools.values())
