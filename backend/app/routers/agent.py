"""Agent REST endpoint — chat interface for the frontend."""

from collections import Counter
from datetime import datetime, timedelta
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent.runtime import agent_runtime
from app.core.deps import get_current_user
from app.database import SessionLocal, get_db
from app.models.chat_message import ChatMessage
from app.models.user import User
from app.models.user_profile import UserProfile
from app.services.suggestions import build_entities, build_suggestions, build_time_hints
from app.services.user_profile import refresh_profile

router = APIRouter(prefix="/agent", tags=["agent"])
logger = structlog.get_logger()


class ChatRequest(BaseModel):
    text: str
    user_id: Optional[int] = None
    sender: Optional[str] = None       # Signal phone number
    image_path: Optional[str] = None
    file_path: Optional[str] = None    # PDF statement upload (reconcile flow)
    # JS getTimezoneOffset() convention (minutes to ADD to local to get UTC,
    # e.g. UTC+9 → -540): receipt-printed local times are stored as naive UTC
    tz_offset: Optional[int] = None


class ClarifyOptionOut(BaseModel):
    """One HITL clarify quick option — buttons are additive; free-typing an
    answer stays fully supported."""

    label: str
    value: str


class ChatResponse(BaseModel):
    reply: str
    intent: Optional[str] = None
    confidence: Optional[float] = None
    ledger_id: Optional[int] = None
    needs_ledger: Optional[bool] = False
    # quick options attached to a clarify question (top-N by habit), if any
    options: Optional[list[ClarifyOptionOut]] = None
    # persisted chat_message row ids — lets the client delete a just-sent
    # message without reloading history first
    user_msg_id: Optional[int] = None
    assistant_msg_id: Optional[int] = None


class ChatMessageOut(BaseModel):
    id: int
    role: str
    content: str
    intent: Optional[str] = None
    image_url: Optional[str] = None
    created_at: datetime
    model_config = {"from_attributes": True}


class ChatSessionOut(BaseModel):
    """One chat 'session' = one local calendar day with >=1 message."""

    date: str  # local YYYY-MM-DD
    count: int


class UserProfileOut(BaseModel):
    summary: str
    updated_at: Optional[datetime] = None


def _reply_lang(accept_language: Optional[str]) -> str:
    """Accept-Language header → reply language (pin 1, I18N_DESIGN.md):
    en* → "en"; zh*, absent, or anything else → "zh" (today's behavior).
    One language per turn, from the header — never persisted, never sniffed
    from the message text."""
    first = (accept_language or "").split(",")[0].strip().lower()
    return "en" if first.startswith("en") else "zh"


@router.post("/chat", response_model=ChatResponse)
async def agent_chat(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    accept_language: Optional[str] = Header(default=None),
):
    """
    Send a text message to the ledger assistant agent.
    Identity comes from the Bearer token — the payload user_id is ignored.
    The frontend's Accept-Language (zh|en, sent on every request) picks the
    reply language.
    Returns a text reply + intent metadata.
    """
    result = await agent_runtime.chat(
        text=payload.text,
        sender=payload.sender,
        user_id=user.id,  # identity from the token, never the payload
        image_path=payload.image_path,
        file_path=payload.file_path,
        tz_offset=payload.tz_offset,
        reply_lang=_reply_lang(accept_language),
    )
    return ChatResponse(**result)


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_message(
    message_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete one chat message (scoped to the token's user). Its uploaded
    image file (and thumbnail) goes with it when no other message still
    references the same URL — uploads are content-deduped, so several
    messages can share one file; it dies with its last reference.
    Transaction attachments are separate copies and are never touched."""
    row = db.query(ChatMessage).filter(
        ChatMessage.id == message_id, ChatMessage.user_id == user.id
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Message not found")

    image_url = row.image_url
    db.delete(row)
    db.commit()

    if image_url:
        still_referenced = db.query(ChatMessage.id).filter(
            ChatMessage.image_url == image_url
        ).first()
        if not still_referenced:
            import os

            from app.routers.upload import UPLOAD_DIR

            filename = os.path.basename(image_url)          # <sha256>.jpeg
            base = filename.rsplit(".", 1)[0]
            for name in (filename, f"{base}.thumb.jpeg"):
                try:
                    os.remove(os.path.join(UPLOAD_DIR, name))
                except OSError:
                    pass  # already gone — deleting the message still succeeds

    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _local_day_window_utc(date: str, tz_offset: int) -> tuple[datetime, datetime]:
    """Local calendar day [date 00:00, date+1d) expressed as a naive-UTC window.

    tz_offset uses the JS ``getTimezoneOffset()`` convention (minutes to add to
    local time to get UTC; e.g. UTC+8 → -480), matching the frontend caller.
    """
    day = datetime.strptime(date, "%Y-%m-%d")
    start = day + timedelta(minutes=tz_offset)  # UTC = local + offset
    return start, start + timedelta(days=1)


class SuggestionOut(BaseModel):
    """One quick-entry chip: label renders, text is what gets sent."""

    label: str
    text: str


class SuggestionCompletionOut(BaseModel):
    """One insertable token of an input-assist chip."""

    label: str
    insert: str
    kind: str  # "category" | "amount"


class SuggestionEntityOut(BaseModel):
    """Trigger word → completions the frontend matches against locally."""

    trigger: str
    kind: str  # "account" | "title"
    completions: list[SuggestionCompletionOut]


@router.get("/suggestions", response_model=list[SuggestionOut])
async def agent_suggestions(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    tz_offset: int = Query(0, ge=-1440, le=1440),
):
    """Recurring-expense quick entries derived from the user's own history."""
    return build_suggestions(db, user, tz_offset)


@router.get("/suggestions/entities", response_model=list[SuggestionEntityOut])
async def agent_suggestion_entities(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    tz_offset: int = Query(0, ge=-1440, le=1440),
):
    """Input-assist trigger entities — typed locally, zero per-keystroke cost."""
    return build_entities(db, user, tz_offset)


@router.get("/suggestions/hints", response_model=list[SuggestionOut])
async def agent_suggestion_hints(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    tz_offset: int = Query(0, ge=-1440, le=1440),
):
    """Patterns historically due around now (JS getTimezoneOffset convention)."""
    return build_time_hints(db, user, tz_offset)


@router.get("/history", response_model=list[ChatMessageOut])
async def agent_history(
    user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=200),
    date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    tz_offset: int = Query(0, ge=-1440, le=1440),
):
    """Chat messages for a user, oldest first.

    With ``date``: all messages of that local calendar day (tz_offset applied).
    Without: the latest ``limit`` messages overall.
    """
    db = SessionLocal()
    try:
        q = db.query(ChatMessage).filter(ChatMessage.user_id == user.id)
        if date:
            start, end = _local_day_window_utc(date, tz_offset)
            q = q.filter(ChatMessage.created_at >= start, ChatMessage.created_at < end)
            rows = q.order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc()).all()
        else:
            rows = (
                q.order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                .limit(limit)
                .all()
            )
            rows.reverse()
        return rows
    finally:
        db.close()


@router.get("/history/dates", response_model=list[ChatSessionOut])
async def agent_history_dates(
    user: User = Depends(get_current_user),
    tz_offset: int = Query(0, ge=-1440, le=1440),
):
    """Distinct local days that have chat messages, newest first, with counts.

    Days without any conversation simply don't appear.
    """
    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage.created_at)
            .filter(ChatMessage.user_id == user.id)
            .order_by(ChatMessage.created_at.desc())
            .all()
        )
        # local = UTC - tz_offset (JS convention: offset is UTC - local in minutes)
        counts = Counter(
            (ts - timedelta(minutes=tz_offset)).date().isoformat() for (ts,) in rows
        )
        return [
            ChatSessionOut(date=d, count=n) for d, n in sorted(counts.items(), reverse=True)
        ]
    finally:
        db.close()


@router.get("/profile", response_model=UserProfileOut)
async def agent_profile(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Current L2 profile (empty summary before the first refresh)."""
    row = db.get(UserProfile, user.id)
    return UserProfileOut(
        summary=row.summary if row else "",
        updated_at=row.updated_at if row else None,
    )


@router.post("/profile/refresh", response_model=UserProfileOut)
async def agent_profile_refresh(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Regenerate the profile from transaction history (LLM call)."""
    summary = await refresh_profile(db, user)
    return UserProfileOut(summary=summary, updated_at=datetime.utcnow())


@router.get("/health")
async def agent_health():
    """Check if the agent runtime is initialized."""
    if agent_runtime.app is None:
        return {"status": "not_initialized"}
    return {"status": "ok", "sessions": len(agent_runtime.memory_managers)}
