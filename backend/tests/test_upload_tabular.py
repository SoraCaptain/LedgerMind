"""CSV/Excel upload + import-node routing (ledger import P1).

Mirrors test_upload_pdf.py: tabular documents store as-is with magic-number
checks where the binary format has one, serve with the right mime, delete
with their message, and route from parse_statement_node into the import
node instead of the PDF extractor.
"""

import io

import pytest

import app.agent.graphs.nodes.statements as stmt_mod
import app.routers.upload as upload_mod
from app.agent.graphs.nodes.statements import parse_statement_node
from app.database import SessionLocal
from app.models.chat_message import ChatMessage

CSV_BYTES = "时间,金额,收支,资产账户\n2026-09-01,10.0,支出,零钱\n".encode("utf-8")
XLSX_BYTES = b"PK\x03\x04" + b"fake-zip-body"
XLS_BYTES = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"fake-ole-body"


def _explode(*args, **kwargs):
    """Bomb on the PDF extractor — reaching it means the tabular bypass failed."""
    raise AssertionError("extract_pdf_text must not run for CSV/Excel files")


class _JunkLLM:
    async def ainvoke(self, messages):
        class _Resp:
            content = '{"date_col": 99}'
        return _Resp()

def _upload(client, content, filename, mime=None):
    return client.post(
        "/api/v1/upload/",
        files={"file": (filename, io.BytesIO(content), mime)},
    )


def test_upload_csv_stored_as_is(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, CSV_BYTES, "bill.csv", "text/csv")

    assert resp.status_code == 200
    body = resp.json()
    assert body["filename"].endswith(".csv")
    stored = tmp_path / body["filename"]
    assert stored.read_bytes() == CSV_BYTES

    served = client.get(body["url"])
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("text/csv")


def test_upload_csv_with_empty_mime_accepted(client, tmp_path, monkeypatch):
    """Browsers send no/generic MIME for CSVs — the extension carries it."""
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, CSV_BYTES, "bill.csv", mime=None)

    assert resp.status_code == 200
    assert resp.json()["filename"].endswith(".csv")


def test_upload_csv_mime_only_no_extension(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, CSV_BYTES, "bill", "text/csv")

    assert resp.status_code == 200
    assert resp.json()["filename"].endswith(".csv")


def test_upload_xlsx_stored_as_is(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(
        client, XLSX_BYTES, "wechat.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    assert resp.status_code == 200
    assert resp.json()["filename"].endswith(".xlsx")
    served = client.get(resp.json()["url"])
    assert served.status_code == 200
    assert served.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def test_upload_renamed_xlsx_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, b"<html>not a spreadsheet</html>", "bill.xlsx")

    assert resp.status_code == 422


def test_upload_xls_stored_as_is(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, XLS_BYTES, "old.xls", "application/vnd.ms-excel")

    assert resp.status_code == 200
    assert resp.json()["filename"].endswith(".xls")


def test_upload_renamed_xls_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, b"plain bytes", "old.xls")

    assert resp.status_code == 422


def test_upload_csv_size_cap(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload_mod, "DOC_MAX_BYTES", 8)

    resp = _upload(client, CSV_BYTES, "big.csv", "text/csv")

    assert resp.status_code == 413


def test_upload_txt_still_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))

    resp = _upload(client, b"plain text", "a.txt", "text/plain")

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_csv_routes_to_import_node_not_pdf_extractor(monkeypatch, tmp_path):
    """A tabular file_path must answer via the import pipeline without ever
    touching the PDF one — the extractor raising proves the bypass. (The
    generic CSV has no LLM mapping here, so the node fail-closes.)"""
    monkeypatch.setattr(stmt_mod, "extract_pdf_text", _explode)
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))
    import app.agent.graphs.nodes.ledger_import as li_mod
    monkeypatch.setattr(li_mod, "get_text_llm",
                        lambda temperature=0.0: _JunkLLM())
    bill = tmp_path / "aa.csv"
    bill.write_bytes(CSV_BYTES)

    r = await parse_statement_node({
        "file_path": str(bill), "text": "", "user_id": 1,
    })

    assert r["intent"] == "parse_statement"
    assert "无法确定" in r["reply"] or "列含义" in r["reply"]


@pytest.mark.asyncio
async def test_xlsx_routes_to_import_node(monkeypatch, tmp_path):
    """A bare fake zip named .xlsx fails closed inside the import pipeline
    (openpyxl cannot read it) — still never reaches the PDF extractor."""
    monkeypatch.setattr(stmt_mod, "extract_pdf_text", _explode)
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))
    bill = tmp_path / "aa.xlsx"
    bill.write_bytes(XLSX_BYTES)

    r = await parse_statement_node({
        "file_path": str(bill), "text": "帮我导入对账", "user_id": 1,
    })

    assert r["intent"] == "parse_statement"
    assert "重新导出" in r["reply"]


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


@pytest.mark.asyncio
async def test_chat_with_csv_gets_stub_reply_end_to_end(monkeypatch, tmp_path):
    """P1 acceptance: an uploaded CSV answered through the real runtime —
    deterministic file_path routing, no LLM call, no PDF extraction."""
    from app.agent.runtime import agent_runtime

    monkeypatch.setattr(stmt_mod, "extract_pdf_text", _explode)
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))
    import app.agent.graphs.nodes.ledger_import as li_mod
    monkeypatch.setattr(li_mod, "get_text_llm",
                        lambda temperature=0.0: _JunkLLM())
    bill = tmp_path / "e2e.csv"
    bill.write_bytes(CSV_BYTES)

    uid = "1"
    agent_runtime.memory_managers.pop(f"user:{uid}", None)
    agent_runtime._pending.pop(uid, None)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(text="", user_id=1, file_path=str(bill))
        # deterministic file_path routing, no LLM; generic csv with no
        # mapping capability fail-closes
        assert "列含义" in r["reply"] or "无法确定" in r["reply"]
        assert agent_runtime._pending.get(uid) is None
    finally:
        agent_runtime._pending.pop(uid, None)
        agent_runtime.memory_managers.pop(f"user:{uid}", None)


def test_delete_message_removes_unreferenced_csv(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    fname = "csvdead01.csv"
    (tmp_path / fname).write_bytes(CSV_BYTES)

    mid = _mk_msg(1, f"/api/v1/upload/{fname}")
    resp = client.delete(f"/api/v1/agent/messages/{mid}?user_id=1")

    assert resp.status_code == 204
    assert not (tmp_path / fname).exists()
