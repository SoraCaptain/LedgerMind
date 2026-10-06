"""Langfuse tracing (Python SDK v4, OpenTelemetry-based).

One global client (singleton per public key) owns the OTel span exporter and
its background threads. Each chat() call wraps the graph ainvoke in an
enclosing observation + ``propagate_attributes()`` — the v4-blessed root —
so every observation created inside (handler runs, cost-bearing generations)
inherits user_id/session_id. The correlating keys additionally ride the
langchain config metadata; the handler parses them at the root run.

Delivery semantics differ from the v2 SDK: spans are exported by the batch
processor on a flush interval, not synchronously per chat; ``shutdown_tracing()``
(fastapi lifespan) flushes and shuts the client down at app shutdown. The
client's resource manager cannot be revived after shutdown — tracing stays
off for the rest of the process lifetime once shut down.
"""

from __future__ import annotations

import structlog

from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Iterator, Optional

from app.agent.config import settings

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

logger = structlog.get_logger()

_client_ready = False
# One-way latch: the v4 client's resource manager is a singleton per public
# key and cannot be revived after shutdown (a second shutdown of a reused
# manager deadlocks in the SDK) — once shut down, tracing stays off for the
# process lifetime.
_client_dead = False


def _mask_sender(sender: str) -> str:
    """Keep region prefix + tail for diagnostics, drop the middle — the raw
    number is PII destined for an external tracing service."""
    return f"{sender[:4]}***{sender[-3:]}" if len(sender) > 8 else "***"


def _tracing_ready() -> bool:
    return (
        not _client_dead
        and settings.enable_langfuse
        and bool(settings.langfuse_public_key)
        and bool(settings.langfuse_secret_key)
    )


def _ensure_client() -> None:
    """Initialize the global Langfuse client from AgentSettings, once."""
    global _client_ready
    if _client_ready or _client_dead:
        return
    from langfuse import Langfuse

    Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_host or None,
    )
    _client_ready = True


@contextmanager
def trace_span(
    user_id: int, sender: Optional[str] = None
) -> Iterator[Optional[RunnableConfig]]:
    """Wrap one graph invocation in the v4 tracing root.

    Enters an enclosing observation + ``propagate_attributes()`` BEFORE the
    ainvoke call (context copies taken inside langchain/langgraph inherit
    the propagated attributes — setting them from the handler's root-run
    callback alone does not reach children on this stack). Yields the
    RunnableConfig (callbacks + langfuse_* metadata) for the ainvoke, or
    None when tracing is disabled/unconfigured. Never raises into the chat
    path (same contract as habit/profile context).

    Args:
        user_id: resolved chat user; becomes trace user_id and session_id
            (``user:{id}``, aligned with ChatMessage.session_id).
        sender: optional original sender (e.g. Signal phone), masked before
            it leaves the process.
    """
    if not _tracing_ready():
        yield None
        return
    stack = ExitStack()
    try:
        _ensure_client()
        from langfuse import get_client, propagate_attributes
        from langfuse.langchain import CallbackHandler

        metadata = {"sender": _mask_sender(sender)} if sender else None
        session_id = f"user:{user_id}"
        client = get_client()
        stack.enter_context(
            client.start_as_current_observation(
                as_type="span", name="agent-chat", metadata=metadata
            )
        )
        stack.enter_context(
            propagate_attributes(
                user_id=str(user_id),
                session_id=session_id,
                trace_name="agent-chat",
                metadata=metadata,
            )
        )
        config = {
            "callbacks": [CallbackHandler()],
            "metadata": {
                "langfuse_trace_name": "agent-chat",
                "langfuse_user_id": str(user_id),
                "langfuse_session_id": session_id,
                **(metadata or {}),
            },
        }
    except Exception as exc:
        stack.close()
        logger.warning("langfuse_trace_span_failed", user_id=user_id, error=str(exc))
        yield None
        return
    # setup succeeded — exceptions from the caller's ainvoke propagate
    # through the with-statement untouched
    with stack:
        yield config


def shutdown_tracing() -> None:
    """Flush pending spans and shut the global client down (one-way).

    Called from the fastapi lifespan shutdown path; a no-op when tracing
    was never initialized. Fail-soft — shutdown must not raise. After this,
    trace_span yields None for the rest of the process lifetime.
    """
    global _client_ready, _client_dead
    _client_dead = True
    if not _client_ready:
        return
    try:
        from langfuse import get_client

        get_client().shutdown()
    except Exception as exc:
        logger.warning("langfuse_shutdown_failed", error=str(exc))
    finally:
        _client_ready = False
