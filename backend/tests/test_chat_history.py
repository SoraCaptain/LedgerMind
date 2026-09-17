"""Chat message persistence — history endpoint + runtime persistence."""

from datetime import datetime, timedelta

HISTORY_URL = "/api/v1/agent/history"


class _FakeLLM:
    """Minimal stand-in for the ChatOpenAI client — returns canned classifier JSON."""

    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _patch_llm(monkeypatch, payload: str):
    monkeypatch.setattr(
        "app.agent.graphs.ledger_graph.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )


def test_history_endpoint_returns_rows_ascending(client, db):
    """Latest N messages returned oldest-first, only `limit` rows, all fields present."""
    from app.models.chat_message import ChatMessage

    uid = 777001
    base = datetime(2026, 9, 9, 12, 0, 0)
    db.add_all([
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="first", created_at=base),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="assistant",
                    content="second", created_at=base + timedelta(seconds=1)),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="third", created_at=base + timedelta(seconds=2)),
    ])
    db.commit()

    resp = client.get(f"{HISTORY_URL}?user_id={uid}&limit=2")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 2
    # The 2 most recent rows, ascending (oldest first)
    assert [r["content"] for r in rows] == ["second", "third"]
    assert [r["role"] for r in rows] == ["assistant", "user"]
    for r in rows:
        assert isinstance(r["id"], int)
        assert "intent" in r
        assert r["created_at"]


def test_history_endpoint_empty(client):
    """Unknown user_id → 200 with an empty list."""
    resp = client.get(f"{HISTORY_URL}?user_id=987654321&limit=50")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_runtime_chat_persists_messages(monkeypatch):
    """agent_runtime.chat() persists the user message and the assistant reply."""
    from app.agent.runtime import agent_runtime
    from app.database import SessionLocal
    from app.models.chat_message import ChatMessage

    _patch_llm(
        monkeypatch,
        '{"intent": "help", "confidence": 0.9, "data": {}, '
        '"detected_currency": null, "currency_mismatch": false}',
    )
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88801
    agent_runtime._pending.pop(str(uid), None)

    result = await agent_runtime.chat(text="hello", user_id=uid)
    assert "reply" in result

    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.user_id == uid)
            .all()
        )
        user_rows = [r for r in rows if r.role == "user"]
        assistant_rows = [r for r in rows if r.role == "assistant"]
        assert any(r.content == "hello" for r in user_rows)
        assert len(assistant_rows) >= 1
        for r in rows:
            assert r.session_id == f"user:{uid}"
    finally:
        db.close()
