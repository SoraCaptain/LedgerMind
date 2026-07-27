"""LLM factory — OpenAI-compatible text model for the agent."""

from langchain_openai import ChatOpenAI

from app.agent.config import settings


def get_text_llm(temperature: float = 0.0):
    """Return a LangChain ChatOpenAI instance targeting the local vLLM."""
    return ChatOpenAI(
        model=settings.model_name,
        api_key="dummy",
        base_url=settings.llm_api_url,
        temperature=temperature,
        request_timeout=settings.llm_request_timeout,
    )
