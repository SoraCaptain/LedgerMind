"""Recording from a receipt image binds the image to the created txn.

The receipt flow's Step 5 attaches the uploaded/normalized image as the
txn's first TxnAttachment (best-effort — recording never fails because of
it), so the image shows up in the txn's edit-dialog strip. image_path must
also survive the HITL pending rounds (runtime saves it into the pending
state), else the bind silently never happens after a clarify round.
"""

import io
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

pytestmark = pytest.mark.asyncio

from app.agent.graphs.nodes.receipts import parse_receipt_node
from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account
from app.models.transaction import Transaction
from app.models.txn_attachment import TxnAttachment


@pytest.fixture(autouse=True)
def _tmp_attachment_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ATTACHMENT_DIR", str(tmp_path / "atts"))
    yield


def _mk_acc(name="RB钱包") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type="cash", default_currency="CNY")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_txns(db, *filters) -> None:
    """Delete txns matching the filters PLUS their attachment rows — orphaned
    attachments collide with the next test when SQLite reuses rowids."""
    q = db.query(Transaction).filter(*filters)
    tx_ids = [r[0] for r in q.with_entities(Transaction.id).all()]
    if tx_ids:
        db.query(TxnAttachment).filter(TxnAttachment.txn_id.in_(tx_ids)).delete(synchronize_session=False)
    q.delete(synchronize_session=False)


def _rm_all(acc_id: int) -> None:
    db = SessionLocal()
    try:
        _rm_txns(db, (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id))
        acc = db.get(Account, acc_id)
        if acc:
            db.delete(acc)
        db.commit()
    finally:
        db.close()


def _state(ledger: int, prelim: dict, image_path=None, asked=1) -> dict:
    return {
        "text": "现金", "user_id": 1,
        "current_ledger_id": ledger, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": asked, "image_path": image_path,
        "preliminary_data": prelim,
    }


def _mk_ledger() -> int:
    db = SessionLocal()
    try:
        from app.models.ledger import Ledger
        led = Ledger(owner_id=1, name="RB专用账本", currency="CNY")
        db.add(led)
        db.commit()
        db.refresh(led)
        return led.id
    finally:
        db.close()


def _rm_ledger(lid: int) -> None:
    db = SessionLocal()
    try:
        from app.models.ledger import Ledger
        _rm_txns(db, Transaction.ledger_id == lid)
        led = db.get(Ledger, lid)
        if led:
            db.delete(led)
        db.commit()
    finally:
        db.close()


async def _run_record(state, merged_fields=None):
    """Run parse_receipt_node at the record step with the merge-LLM mocked to
    echo the given fields (identity of preliminary_data by default)."""
    prelim = state["preliminary_data"]
    echo = merged_fields or prelim
    fake = AsyncMock()

    async def ainvoke(prompt):
        return type("R", (), {"content": __import__("json").dumps(echo, ensure_ascii=False)})()

    fake.ainvoke = ainvoke
    with patch("app.agent.graphs.nodes.receipts.get_text_llm", return_value=fake):
        return await parse_receipt_node(state)


async def test_record_binds_receipt_image(ledger_from):
    acc_id = _mk_acc()
    lid = ledger_from
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "white").save(buf, "JPEG")
    img = "/tmp/rb_receipt.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        r = await _run_record(_state(lid, {
            "amount": 190, "currency": "CNY", "account": "RB钱包",
            "category": "饮食", "merchant": "GOZZO",
        }, image_path=img))
        assert "已从小票识别并记录" in r["reply"], r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            att = db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx.id).all()
            assert len(att) == 1
            assert att[0].sort_order == 1 and att[0].mime == "image/jpeg"
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


async def test_missing_image_asks_again(ledger_from):
    """The node guards on the image file at every round — a missing file
    re-asks instead of recording."""
    acc_id = _mk_acc("RB钱包2")
    try:
        r = await _run_record(_state(ledger_from, {
            "amount": 50, "currency": "CNY", "account": "RB钱包2", "category": "饮食",
        }, image_path="/no/such/file.jpeg"))
        assert "请发送一张小票" in r["reply"]

        db = SessionLocal()
        try:
            assert db.query(Transaction).filter(Transaction.account_id == acc_id).count() == 0
        finally:
            db.close()
    finally:
        _rm_all(acc_id)


async def test_undecodable_image_still_records(ledger_from):
    """A corrupt image file → the bind fails, but recording succeeds and the
    txn carries no attachment (best-effort guard)."""
    acc_id = _mk_acc("RB钱包3")
    bad = "/tmp/rb_bad_receipt.jpg"
    with open(bad, "wb") as f:
        f.write(b"this is not an image")
    try:
        r = await _run_record(_state(ledger_from, {
            "amount": 50, "currency": "CNY", "account": "RB钱包3", "category": "饮食",
        }, image_path=bad))
        assert "已从小票识别并记录" in r["reply"], r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            assert db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx.id).count() == 0
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(bad) and _os.remove(bad)


@pytest.fixture()
def ledger_from():
    lid = _mk_ledger()
    yield lid
    _rm_ledger(lid)


async def test_record_transaction_node_also_binds_image(ledger_from):
    """The HITL resume may re-classify the receipt flow to record_transaction —
    that node must bind the image it finds in state too."""
    from app.agent.graphs.nodes.transactions import record_transaction_node

    acc_id = _mk_acc("RB钱包4")
    buf = io.BytesIO()
    Image.new("RGB", (500, 400), "blue").save(buf, "JPEG")
    img = "/tmp/rb_receipt2.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        r = await record_transaction_node({
            "text": "现金", "user_id": 1,
            "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
            "current_ledger_name": "RB专用账本", "has_any_ledger": True,
            "conversation_history": [], "retry_count": 0, "max_retries": 2,
            "asked_count": 0, "image_path": img,
            "preliminary_data": {
                "type": "expense", "amount": 100, "currency": "CNY",
                "account": "RB钱包4", "category": "饮食",
            },
        })
        assert "已记录" in r["reply"], r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            assert db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx.id).count() == 1
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)
