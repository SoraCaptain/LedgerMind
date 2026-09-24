"""LLM factory — OpenAI-compatible chat model for the agent.

Works with any OpenAI-compatible endpoint:
- local vLLM: leave LLM_API_KEY unset (a dummy key is sent)
- online token API: set LLM_API_URL / LLM_API_KEY / MODEL_NAME in .env
  (DeepSeek, SiliconFlow, OpenRouter, DashScope compatible-mode, OpenAI, …)
"""

from langchain_openai import ChatOpenAI

from app.agent.config import settings


def get_text_llm(temperature: float = 0.0):
    """Return a LangChain ChatOpenAI instance for the configured endpoint."""
    kwargs = {}
    if settings.llm_disable_thinking:
        # Qwen3-style thinking models burn thousands of reasoning tokens on a
        # simple JSON classification (~16s on the local vLLM); disabling the
        # chat-template thinking mode brings it back to ~1s.
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    return ChatOpenAI(
        model=settings.model_name,
        api_key=settings.llm_api_key or "dummy",
        base_url=settings.llm_api_url,
        temperature=temperature,
        request_timeout=settings.llm_request_timeout,
        **kwargs,
    )
