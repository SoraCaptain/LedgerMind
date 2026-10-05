"""Cold-start memory restore — SessionMemory backfilled from chat_messages.

Regression: a process restart used to wipe the classifier's conversation
context entirely because MemoryManager history lived only in-process. The
runtime now backfills it from the persisted chat_messages table when a user's
memory is first touched.
"""

from datetime import datetime, timedelta

from app.agent.runtime import agent_runtime
from app.database import SessionLocal
from app.models.chat_message import ChatMessage

UID = 88910  # unique per-file, outside the seeded TEST_USER_ID


def _seed_messages(uid: int, n: int, base: datetime | None = None):
    base = base or datetime(2026, 9, 10, 8, 0, 0)
    db = SessionLocal()
    try:
        db.add_all(
            ChatMessage(
                user_id=uid,
                session_id=f"user:{uid}",
                role="user" if i % 2 == 0 else "assistant",
                content=f"msg-{i:02d}",
                created_at=base + timedelta(minutes=i),
            )
            for i in range(n)
        )
        db.commit()
    finally:
        db.close()


def _drop_memory(uid: int = UID):
    agent_runtime.memory_managers.pop(f"user:{uid}", None)
    agent_runtime._pending.pop(str(uid), None)


class _FakeLLM:
    """Canned classifier — mirrors the stand-in in test_chat_history."""

    payload = '{"intent": "help", "confidence": 0.9, "data": {}, "detected_currency": null, "currency_mismatch": false}'

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _patch_llm(monkeypatch):
    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(),
    )


async def test_cold_start_backfills_and_keeps_current_message_once(monkeypatch):
    """Pre-existing DB rows load into memory; the just-sent message is NOT
    double-counted (backfill runs before the current row is persisted)."""
    _patch_llm(monkeypatch)
    _drop_memory()
    _seed_messages(UID, 3)
    try:
        if agent_runtime.app is None:
            await agent_runtime.initialize()

        result = await agent_runtime.chat(text="today-question", user_id=UID)
        assert "reply" in result

        history = agent_runtime.memory_managers[f"user:{UID}"].get_conversation_history()
        # 3 backfilled + current user message, then the assistant reply
        assert [m["content"] for m in history[:3]] == ["msg-00", "msg-01", "msg-02"]
        assert history[-2] == {"role": "user", "content": "today-question"}
        assert history[-1]["role"] == "assistant"
        # exactly-once: the current message must not appear twice
        assert [m for m in history if m["content"] == "today-question"] == [history[-2]]
    finally:
        _drop_memory()


async def test_backfill_is_capped_at_window():
    """Only the newest max_turns rows load — the window stays fixed."""
    _drop_memory()
    _seed_messages(UID + 1, 25)
    try:
        mem = agent_runtime._get_memory(UID + 1)
        contents = [m["content"] for m in mem.get_conversation_history()]
        assert len(contents) == mem.session.max_turns
        # oldest 5 dropped, newest 20 kept, in chronological order
        assert contents[0] == "msg-05"
        assert contents[-1] == "msg-24"
    finally:
        agent_runtime.memory_managers.pop(f"user:{UID + 1}", None)


async def test_get_memory_reuses_warm_instance():
    """Second fetch returns the same in-memory object — no re-backfill."""
    _drop_memory()
    _seed_messages(UID + 2, 2)
    try:
        first = agent_runtime._get_memory(UID + 2)
        first.add_user_message("in-flight")
        second = agent_runtime._get_memory(UID + 2)
        assert second is first
        # no duplicate backfill: each seeded row appears exactly once
        contents = [m["content"] for m in second.get_conversation_history()]
        assert contents.count("msg-00") == 1
        assert contents.count("in-flight") == 1
    finally:
        agent_runtime.memory_managers.pop(f"user:{UID + 2}", None)


async def test_cold_start_with_no_history_starts_empty():
    """A user with zero persisted rows gets an empty memory (no error)."""
    _drop_memory()
    try:
        mem = agent_runtime._get_memory(UID + 3)
        assert mem.get_conversation_history() == []
    finally:
        agent_runtime.memory_managers.pop(f"user:{UID + 3}", None)
