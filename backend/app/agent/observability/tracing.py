"""Langfuse tracing factory.

Each ``runtime.chat()`` call builds one handler → one Langfuse trace covering
classifier → router → handler nodes (callbacks propagate through langgraph's
RunnableConfig into nested LLM/tool calls). The handler owns a private
langfuse client whose consumer threads ``runtime._invoke`` reaps via
``langfuse.shutdown()`` after each run.
"""

from __future__ import annotations

import structlog

from typing import TYPE_CHECKING

from app.agent.config import settings

if TYPE_CHECKING:
    from langfuse.callback import CallbackHandler

logger = structlog.get_logger()


def _mask_sender(sender: str) -> str:
    """Keep region prefix + tail for diagnostics, drop the middle — the raw
    number is PII destined for an external tracing service."""
    return f"{sender[:4]}***{sender[-3:]}" if len(sender) > 8 else "***"


def get_tracing_handler(user_id: int, sender: str | None = None):
    """Build a Langfuse CallbackHandler for one chat invocation.

    Returns None when tracing is disabled or keys are missing — the caller
    then invokes the graph without callbacks. Never raises: observability
    must not take down the chat path (same contract as habit/profile context).

    Args:
        user_id: resolved chat user; becomes trace user_id and session_id
            (``user:{id}``, aligned with ChatMessage.session_id).
        sender: optional original sender (e.g. Signal phone), masked before
            it leaves the process.

    Returns:
        A ``langfuse.callback.CallbackHandler`` or None.
    """
    if not (
        settings.enable_langfuse
        and settings.langfuse_public_key
        and settings.langfuse_secret_key
    ):
        return None
    try:
        from langfuse.callback import CallbackHandler

        return CallbackHandler(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host or "https://cloud.langfuse.com",
            trace_name="agent-chat",
            user_id=str(user_id),
            session_id=f"user:{user_id}",
            metadata={"sender": _mask_sender(sender)} if sender else None,
        )
    except Exception as exc:
        logger.warning("langfuse_handler_init_failed", user_id=user_id, error=str(exc))
        return None
