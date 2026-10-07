"""PDF upload + file_path plumbing (reconcile step 3).

Covers: PDF branch of the upload endpoint (store-as-is, size cap, serving
mime), the ChatRequest → runtime passthrough, and delete-message cleanup
for PDFs (same refcount path as images — design §2.6).
"""

import io

import app.routers.agent as agent_mod
import app.routers.upload as upload_mod
from app.database import SessionLocal
from app.models.chat_message import ChatMessage

PDF_BYTES = b"%PDF-1.7 fake statement body"


def _upload(client, content=PDF_BYTES, filename="stmt.pdf", mime="application/pdf"):
    return client.post(
        "/api/v1/upload/",
        files={"file": (filename, io.BytesIO(content), mime)},
    )


def test_upload_pdf_stored_as_is(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client)

    assert resp.status_code == 200
    body = resp.json()
    assert body["filename"].endswith(".pdf")
    assert body["url"].endswith(body["filename"])
    stored = tmp_path / body["filename"]
    assert stored.read_bytes() == PDF_BYTES  # no normalization for PDFs

    served = client.get(body["url"])
    assert served.status_code == 200
    assert served.headers["content-type"] == "application/pdf"


def test_upload_pdf_size_cap(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload_mod, "PDF_MAX_BYTES", 16)

    resp = _upload(client, content=b"%PDF" + b"x" * 32)

    assert resp.status_code == 413


def test_upload_pdf_cap_boundary_passes(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload_mod, "PDF_MAX_BYTES", len(PDF_BYTES))

    assert _upload(client).status_code == 200


def test_upload_fake_pdf_rejected(client, tmp_path, monkeypatch):
    """Bytes must actually be a PDF — a renamed arbitrary file doesn't get
    stored and served inline as application/pdf."""
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, content=b"<html>not a pdf</html>")

    assert resp.status_code == 422


async def test_main_path_interrupt_preserves_file_path(monkeypatch, db):
    """The MAIN fresh-run HITL save (missing-account interrupt) must carry
    file_path into pending state — regression: 3 of 4 save points were
    patched and this, the only path ledger users hit, dropped it."""
    from app.agent.runtime import agent_runtime

    uid = "1"
    agent_runtime.memory_managers.pop(f"user:{uid}", None)
    agent_runtime._pending.pop(uid, None)

    class _FakeLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = (
                    '{"intent": "record_transaction", "confidence": 0.9, '
                    '"answers_pending": false, "data": {"type": "expense", '
                    '"amount": 50, "currency": null}, "detected_currency": null, '
                    '"currency_mismatch": false}'
                )
            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(),
    )
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(
            text="记个午餐 50", user_id=1, file_path="/srv/uploads/beef.pdf",
        )
        state = agent_runtime._pending.get(uid)
        assert state is not None, "expected a HITL interrupt on the main path"
        assert state["state"].get("file_path") == "/srv/uploads/beef.pdf"
    finally:
        agent_runtime._pending.pop(uid, None)
        agent_runtime.memory_managers.pop(f"user:{uid}", None)


def test_upload_non_image_non_pdf_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, content=b"plain text", filename="a.txt", mime="text/plain")

    assert resp.status_code == 422


def test_chat_request_passes_file_path_through(client, monkeypatch):
    captured = {}

    class _FakeRuntime:
        async def chat(self, **kw):
            captured.update(kw)
            return {"reply": "ok"}

    monkeypatch.setattr(agent_mod, "agent_runtime", _FakeRuntime())

    resp = client.post("/api/v1/agent/chat", json={
        "text": "对账", "file_path": "/srv/uploads/deadbeef.pdf", "tz_offset": -480,
    })

    assert resp.status_code == 200
    assert captured["file_path"] == "/srv/uploads/deadbeef.pdf"
    assert captured["image_path"] is None


def _mk_msg(user_id: int, image_url: str) -> int:
    db = SessionLocal()
    try:
        row = ChatMessage(user_id=user_id, session_id=f"user:{user_id}", role="user",
                          content="", image_url=image_url)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def test_delete_message_removes_unreferenced_pdf(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    fname = "beefcafe.pdf"
    (tmp_path / fname).write_bytes(PDF_BYTES)

    mid = _mk_msg(1, f"/api/v1/upload/{fname}")
    resp = client.delete(f"/api/v1/agent/messages/{mid}?user_id=1")

    assert resp.status_code == 204
    assert not (tmp_path / fname).exists()


def test_delete_message_keeps_shared_pdf(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    url = "/api/v1/upload/shared.pdf"
    (tmp_path / "shared.pdf").write_bytes(PDF_BYTES)

    a = _mk_msg(1, url)
    _mk_msg(1, url)
    resp = client.delete(f"/api/v1/agent/messages/{a}?user_id=1")

    assert resp.status_code == 204
    assert (tmp_path / "shared.pdf").exists()
