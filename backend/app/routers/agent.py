"""Agent REST endpoint — chat interface for the frontend."""

from datetime import datetime
from typing import Optional

import structlog
from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.agent.runtime import agent_runtime
from app.database import SessionLocal
from app.models.chat_message import ChatMessage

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


class ChatMessageOut(BaseModel):
    id: int
    role: str
    content: str
    intent: Optional[str] = None
    created_at: datetime
    model_config = {"from_attributes": True}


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


@router.get("/history", response_model=list[ChatMessageOut])
async def agent_history(user_id: int = Query(1), limit: int = Query(50, ge=1, le=200)):
    """Recent chat messages for a user, oldest first (ready for rendering)."""
    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.user_id == user_id)
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(limit)
            .all()
        )
        rows.reverse()
        return rows
    finally:
        db.close()


@router.get("/health")
async def agent_health():
    """Check if the agent runtime is initialized."""
    if agent_runtime.app is None:
        return {"status": "not_initialized"}
    return {"status": "ok", "sessions": len(agent_runtime.memory_managers)}
