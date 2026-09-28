"""Chat history must carry image_url so reloaded sessions can render the
image thumbnails again (data-URL previews die with the page)."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models.chat_message import ChatMessage


def test_history_includes_image_url(client, db):
    db.add(ChatMessage(
        user_id=1, session_id="user:1", role="user",
        content="", image_url="/api/v1/upload/abc123.jpg",
        created_at=datetime.utcnow(),
    ))
    db.commit()

    today = datetime.utcnow().strftime("%Y-%m-%d")
    resp = client.get(f"/api/v1/agent/history?user_id=1&date={today}&tz_offset=0")
    assert resp.status_code == 200
    items = resp.json()
    assert any(i.get("image_url") == "/api/v1/upload/abc123.jpg" for i in items)
