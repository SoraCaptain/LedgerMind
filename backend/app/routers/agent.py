"""Agent REST endpoint — chat interface for the frontend."""

from typing import Optional

import structlog
from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.agent.runtime import agent_runtime

router = APIRouter(prefix="/agent", tags=["agent"])
logger = structlog.get_logger()


class ChatRequest(BaseModel):
    text: str
    user_id: Optional[int] = None
    sender: Optional[str] = None       # Signal phone number
    image_path: Optional[str] = None


class ChatResponse(BaseModel):
    reply: str
    intent: Optional[str] = None
    confidence: Optional[float] = None
    ledger_id: Optional[int] = None
    needs_ledger: Optional[bool] = False


@router.post("/chat", response_model=ChatResponse)
async def agent_chat(payload: ChatRequest):
    """
    Send a text message to the ledger assistant agent.
    If user_id is unknown, use sender (phone) to upsert.
    Returns a text reply + intent metadata.
    """
    result = await agent_runtime.chat(
        text=payload.text,
        sender=payload.sender,
        user_id=payload.user_id,
        image_path=payload.image_path,
    )
    return ChatResponse(**result)


@router.get("/health")
async def agent_health():
    """Check if the agent runtime is initialized."""
    if agent_runtime.app is None:
        return {"status": "not_initialized"}
    return {"status": "ok", "sessions": len(agent_runtime.memory_managers)}
