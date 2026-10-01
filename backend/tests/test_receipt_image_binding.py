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


def _mk_acc(name="RB钱包", currency="CNY") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type="cash", default_currency=currency)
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


def _state(ledger: int, prelim: dict, image_path=None, asked=1, text: str = "现金") -> dict:
    return {
        "text": text, "user_id": 1,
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


async def test_complete_fields_record_directly_without_clarify(ledger_from):
    """Regression: with amount AND account extracted from the receipt, the
    flow used to hang on an EMPTY pending question — the clarify text had no
    ⚠️ section, so the user saw a bare result and nothing ever recorded.
    Complete fields now record immediately."""
    from unittest.mock import patch as _patch

    import app.agent.graphs.nodes.receipts as receipts_mod

    acc_id = _mk_acc("RB完整钱包")
    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_complete.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())

    complete_fields = {
        "type": "expense", "amount": 190, "currency": "CNY",
        "account": "RB完整钱包", "category": "饮食", "merchant": "GOZZO",
        "item_lines": [{"name": "咖啡", "qty": 1, "total": 190}],
    }

    fake_llm = AsyncMock()
    fake_llm.ainvoke.return_value = type("R", (), {"content": __import__("json").dumps(complete_fields, ensure_ascii=False)})()

    class FakeOCR:
        @staticmethod
        def invoke(payload):
            return __import__("json").dumps({"text": "GOZZO TOTAL 190"})

    try:
        with _patch.object(receipts_mod, "get_text_llm", return_value=fake_llm), \
             _patch.object(receipts_mod, "ocr_image_tool", FakeOCR):
            r = await receipts_mod.parse_receipt_node({
                "text": "", "user_id": 1,
                "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
                "current_ledger_name": "TestLedger", "has_any_ledger": True,
                "conversation_history": [], "retry_count": 0, "max_retries": 2,
                "asked_count": 0, "image_path": img,
                "preliminary_data": {},
            })
        # recorded — no pending round-trip
        assert "已从小票识别并记录" in r["reply"], r
        assert "pending_interrupt_reason" not in r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            assert tx.original_amount == 190
            assert db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx.id).count() == 1
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


async def test_missing_account_asks_with_suggestions(ledger_from):
    """No account on the receipt → ask which account, offering the
    most-recently-used one as the suggestion (default is no longer silent)."""
    from unittest.mock import patch as _patch

    import app.agent.graphs.nodes.receipts as receipts_mod

    # seed a last-used account with one prior txn (deterministic suggestion)
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name="RB上笔账户", type="cash", default_currency="CNY")
        db.add(acc)
        db.flush()
        db.add(Transaction(
            type="expense", ledger_id=ledger_from, user_id=1, account_id=acc.id,
            original_amount=5, currency="CNY", base_amount=5, base_currency="CNY",
            title="seed",
        ))
        db.commit()
        acc_id = acc.id
    finally:
        db.close()

    no_account = {"type": "expense", "amount": 100, "currency": "CNY", "merchant": "X"}
    fake_llm = AsyncMock()
    fake_llm.ainvoke.return_value = type("R", (), {"content": __import__("json").dumps(no_account, ensure_ascii=False)})()

    class FakeOCR:
        @staticmethod
        def invoke(payload):
            return __import__("json").dumps({"text": "TOTAL 100"})

    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_default.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        with _patch.object(receipts_mod, "get_text_llm", return_value=fake_llm), \
             _patch.object(receipts_mod, "ocr_image_tool", FakeOCR):
            r = await receipts_mod.parse_receipt_node({
                "text": "", "user_id": 1,
                "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
                "current_ledger_name": "TestLedger", "has_any_ledger": True,
                "conversation_history": [], "retry_count": 0, "max_retries": 2,
                "asked_count": 0, "image_path": img,
                "preliminary_data": {},
            })
        question = r.get("pending_interrupt_reason") or ""
        assert "用哪个账户记" in question and "未注明支付方式" in question
        assert "建议：RB上笔账户（CNY）" in question
        assert r.get("asked_count") == 1
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


@pytest.fixture()
def ledger_from():
    lid = _mk_ledger()
    yield lid
    _rm_ledger(lid)


async def test_resume_merges_hitl_backup_fields(ledger_from):
    """Regression: on HITL resume the classifier overwrites preliminary_data
    with an empty extraction; hitl_data carries the fields saved at interrupt
    time. The merge must keep the amount (and record) instead of asking again."""
    acc_id = _mk_acc("RB恢复钱包")
    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_resume.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        # user answered the clarify with the account; classifier ran first and
        # produced an EMPTY preliminary_data — only hitl_data has the fields
        merged = {
            "type": "expense", "amount": 190, "currency": "CNY",
            "account": "RB恢复钱包", "category": "饮食",
        }
        fake_llm = AsyncMock()

        async def ainvoke(prompt):
            return type("R", (), {"content": __import__("json").dumps(merged, ensure_ascii=False)})()

        fake_llm.ainvoke = ainvoke
        with patch("app.agent.graphs.nodes.receipts.get_text_llm", return_value=fake_llm):
            r = await parse_receipt_node({
                "text": "RB恢复钱包", "user_id": 1,
                "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
                "current_ledger_name": "TestLedger", "has_any_ledger": True,
                "conversation_history": [], "retry_count": 0, "max_retries": 2,
                "asked_count": 1, "image_path": img,
                "hitl_data": {"type": "expense", "amount": 190, "currency": "CNY", "category": "饮食"},
                "preliminary_data": {},  # classifier clobbered it
            })
        assert "已从小票识别并记录" in r["reply"], r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None and tx.original_amount == 190
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


async def test_receipt_time_converted_to_utc(ledger_from):
    """A receipt-printed LOCAL time ("11:42", tz UTC+9) stores as naive UTC
    02:42, and the reply shows the printed local form."""
    from app.agent.graphs.nodes.receipts import _fields_complete, _record_receipt_txn

    acc_id = _mk_acc("RB时间钱包")
    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_time.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        fields = {
            "type": "expense", "amount": 190, "currency": "CNY",
            "account": "RB时间钱包", "category": "饮食", "date": "2026-09-28 11:42",
        }
        assert _fields_complete(fields)
        result = _record_receipt_txn(
            fields,
            {
                "text": "", "user_id": 1, "tz_offset": -540,
                "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
                "image_path": img,
            },
            ledger_from, "CNY",
        )
        assert "已从小票识别并记录" in result["reply"], result
        assert "2026-09-28 11:42" in result["reply"]  # printed local form shown

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            assert tx.txn_date.strftime("%Y-%m-%d %H:%M") == "2026-09-28 02:42"  # UTC
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


async def test_record_transaction_resume_keeps_receipt_date(ledger_from):
    """HITL resume (classifier clobbered preliminary_data) keeps the receipt
    date via the hitl_data base — record_transaction_node must not lose it."""
    from app.agent.graphs.nodes.transactions import record_transaction_node

    acc_id = _mk_acc("RB恢复时间钱包")
    try:
        r = await record_transaction_node({
            "text": "RB恢复时间钱包", "user_id": 1, "tz_offset": -540,
            "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
            "current_ledger_name": "TestLedger", "has_any_ledger": True,
            "conversation_history": [], "retry_count": 0, "max_retries": 2,
            "asked_count": 1,
            "hitl_data": {
                "type": "expense", "amount": 190, "currency": "CNY",
                "category": "饮食", "date": "2026-09-28 11:42",
                "item_lines": [{"name": "コーヒー", "qty": 1, "total": 190}],
            },
            # classifier's fresh extraction: explicit template nulls (date:null,
            # merchant:"") must NOT erase the hitl fields, non-empty values override
            "preliminary_data": {"type": "expense", "amount": 190, "account": "RB恢复时间钱包", "date": None, "merchant": ""},
        })
        assert "已记录" in r["reply"], r

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id == acc_id).order_by(Transaction.id.desc()).first()
            assert tx is not None
            assert tx.txn_date.strftime("%Y-%m-%d %H:%M") == "2026-09-28 02:42"
            # line items survive the resume path (previously dropped here)
            assert tx.item_lines == [{"name": "コーヒー", "qty": 1, "total": 190}]
        finally:
            db.close()
    finally:
        _rm_all(acc_id)


async def test_null_item_lines_does_not_crash(ledger_from):
    """Regression: extraction JSON with an explicit "item_lines": null made
    len(None) crash the record (小票记账失败: object of type 'NoneType' has
    no len()). Present-but-null must behave like no items."""
    from unittest.mock import patch as _patch

    import app.agent.graphs.nodes.receipts as receipts_mod

    acc_id = _mk_acc("RB空明细钱包")
    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_nullitems.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())

    fields_with_null = {
        "type": "expense", "amount": 100, "currency": "CNY",
        "account": "RB空明细钱包", "category": "饮食",
        "item_lines": None,  # ← explicit null from the extraction JSON
    }
    fake_llm = AsyncMock()
    fake_llm.ainvoke.return_value = type(
        "R", (), {"content": __import__("json").dumps(fields_with_null, ensure_ascii=False)}
    )()

    class FakeOCR:
        @staticmethod
        def invoke(payload):
            return __import__("json").dumps({"text": "TOTAL 100"})

    try:
        with _patch.object(receipts_mod, "get_text_llm", return_value=fake_llm), \
             _patch.object(receipts_mod, "ocr_image_tool", FakeOCR):
            r = await receipts_mod.parse_receipt_node({
                "text": "", "user_id": 1,
                "current_ledger_id": ledger_from, "current_ledger_currency": "CNY",
                "current_ledger_name": "TestLedger", "has_any_ledger": True,
                "conversation_history": [], "retry_count": 0, "max_retries": 2,
                "asked_count": 0, "image_path": img,
                "preliminary_data": {},
            })
        assert "已从小票识别并记录" in r["reply"], r  # no NoneType crash

        db = SessionLocal()
        try:
            tx = (
                db.query(Transaction).filter(Transaction.account_id == acc_id)
                .order_by(Transaction.id.desc()).first()
            )
            assert tx is not None and (tx.item_lines in (None, [], "null"))
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


async def test_user_answered_account_books_despite_currency_mismatch(ledger_from):
    """Regression: answering the account ask with 「汇丰 Red」 (HKD account,
    JPY receipt) re-asked the SAME question forever — the resume path re-ran
    the receipt-label currency check on the user's explicit answer. A typed
    answer is the final choice: record there."""
    acc_id = _mk_acc("RB汇丰Red", currency="HKD")
    buf = io.BytesIO()
    Image.new("RGB", (600, 500), "red").save(buf, "JPEG")
    img = "/tmp/rb_confirmed.jpg"
    with open(img, "wb") as f:
        f.write(buf.getvalue())
    try:
        r = await _run_record(
            _state(ledger_from, {
                "type": "expense", "amount": 500, "currency": "CNY",
                "account": "RB汇丰Red", "category": "饮食",
            }, image_path=img, asked=1, text="汇丰 Red"),
            merged_fields={
                "type": "expense", "amount": 500, "currency": "CNY",
                "account": "RB汇丰Red", "category": "饮食",
            },
        )
        assert "已从小票识别并记录" in r["reply"], r
        assert "按你的确认记账" in r["reply"]

        db = SessionLocal()
        try:
            tx = (
                db.query(Transaction).filter(Transaction.account_id == acc_id)
                .order_by(Transaction.id.desc()).first()
            )
            assert tx is not None and tx.original_amount == 500
        finally:
            db.close()
    finally:
        _rm_all(acc_id)
        import os as _os
        _os.path.exists(img) and _os.remove(img)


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


def test_deleting_txn_keeps_chat_copy_but_removes_attachment_copy(client, db, ledger_from):
    """Two independent lifecycles, by design:

    - receipt image bound via the chat flow = a COPY in the attachment store;
      deleting the txn removes the copy, but the chat upload (uploads dir)
      must survive — it belongs to the conversation, not the txn.
    - a manually attached image has its ONLY copy in the attachment store;
      deleting the txn removes it entirely.
    """
    import os

    from app.services import attachment_storage

    acc = Account(user_id=1, name="RB生命周期", type="cash", default_currency="CNY")
    db.add(acc)
    db.flush()
    tx = Transaction(
        type="expense", ledger_id=ledger_from, user_id=1, account_id=acc.id,
        original_amount=10, currency="CNY", base_amount=10, base_currency="CNY",
        title="生命周期",
    )
    db.add(tx)
    db.flush()

    # the "chat upload" file (normalized jpeg) the receipt flow would bind
    chat_img = os.path.join(attachment_storage.root_dir(), "fakechat.jpeg")
    attachment_storage.root_dir().mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (700, 500), "green").save(buf, "JPEG")
    with open(chat_img, "wb") as f:
        f.write(buf.getvalue())

    assert attachment_storage.bind_image_to_txn(db, tx.id, 1, chat_img) is True
    att_row = db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx.id).one()
    key = att_row.storage_key
    assert attachment_storage.file_path(key).is_file()  # copy exists
    tx_id = tx.id
    db.commit()

    resp = client.delete(f"/api/v1/transactions/{tx_id}")
    assert resp.status_code == 204

    db.expire_all()
    assert db.get(Transaction, tx_id) is None
    assert db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx_id).count() == 0
    assert not attachment_storage.file_path(key).exists()      # copy removed
    assert not attachment_storage.file_path(key, thumb=True).exists()
    assert os.path.isfile(chat_img)                             # chat copy survives
    os.remove(chat_img)
