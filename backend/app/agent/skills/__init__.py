"""Skills base + registry — composite workflows built on top of primitive tools."""

from langchain_core.tools import BaseTool


class BaseSkill:
    """Abstract base for composite skills."""
    @property
    def name(self) -> str:
        raise NotImplementedError

    @property
    def description(self) -> str:
        raise NotImplementedError

    def to_langchain_tool(self) -> BaseTool:
        """Convert this skill to a LangChain tool — to be overridden by subclasses."""
        raise NotImplementedError


class SkillRegistry:
    """Registry of available composite skills."""
    def __init__(self):
        self._skills: dict[str, BaseSkill] = {}

    def register(self, skill: BaseSkill):
        self._skills[skill.name] = skill

    def get_tools(self) -> list[BaseTool]:
        return [s.to_langchain_tool() for s in self._skills.values()]
