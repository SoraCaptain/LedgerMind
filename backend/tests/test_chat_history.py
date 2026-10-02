"""Chat message persistence — history endpoint + runtime persistence."""

from datetime import datetime, timedelta

from app.models.user import User

from tests.conftest import TEST_USER_ID, token_for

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
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )


def test_history_endpoint_returns_rows_ascending(client, db):
    """Latest N messages returned oldest-first, only `limit` rows, all fields present."""
    from app.models.chat_message import ChatMessage

    uid = TEST_USER_ID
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

    resp = client.get(f"{HISTORY_URL}?limit=2")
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


def test_history_endpoint_empty(client, db):
    """A user with no messages → 200 with an empty list (own token only)."""
    stranger = User(phone="+77711100001")
    db.add(stranger)
    db.flush()
    resp = client.get(
        f"{HISTORY_URL}?limit=50",
        headers={"Authorization": f"Bearer {token_for(stranger.id)}"},
    )
    assert resp.status_code == 200
    assert resp.json() == []


def test_history_endpoint_filters_by_local_date(client, db):
    """?date=&tz_offset= returns only that local calendar day's messages."""
    from app.models.chat_message import ChatMessage

    uid = TEST_USER_ID
    # tz_offset=-480 → UTC+8 (local = UTC + 8h)
    # Local day 2026-09-09 spans UTC [2026-09-08T16:00, 2026-09-09T16:00)
    db.add_all([
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="late-utc-prev-day-but-local-9th",
                    created_at=datetime(2026, 9, 8, 17, 0, 0)),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="assistant",
                    content="morning-local-9th",
                    created_at=datetime(2026, 9, 9, 1, 0, 0)),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="local-10th",
                    created_at=datetime(2026, 9, 9, 17, 0, 0)),
    ])
    db.commit()

    resp = client.get(f"{HISTORY_URL}?date=2026-09-09&tz_offset=-480")
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["content"] for r in rows] == [
        "late-utc-prev-day-but-local-9th",
        "morning-local-9th",
    ]


def test_history_dates_endpoint_groups_by_local_day(client, db):
    """Distinct local days with counts, newest first; days without chats absent."""
    from app.models.chat_message import ChatMessage

    uid = TEST_USER_ID
    base = datetime(2026, 9, 9, 18, 0, 0)  # UTC 18:00 → local (UTC+8) 9/10 02:00
    db.add_all([
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="a", created_at=base),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="assistant",
                    content="b", created_at=base + timedelta(minutes=5)),
        ChatMessage(user_id=uid, session_id=f"user:{uid}", role="user",
                    content="c", created_at=datetime(2026, 9, 8, 3, 0, 0)),
    ])
    db.commit()

    resp = client.get(f"{HISTORY_URL}/dates?tz_offset=-480")
    assert resp.status_code == 200
    sessions = resp.json()
    assert sessions == [
        {"date": "2026-09-10", "count": 2},
        {"date": "2026-09-08", "count": 1},
    ]


def test_history_dates_endpoint_empty(client, db):
    """A user with no messages → 200 with an empty list (no sessions)."""
    stranger = User(phone="+77711100002")
    db.add(stranger)
    db.flush()
    resp = client.get(
        f"{HISTORY_URL}/dates",
        headers={"Authorization": f"Bearer {token_for(stranger.id)}"},
    )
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
