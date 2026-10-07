"""parse_statement_node (5a) — extract → normalize → match → report + HITL stages.

extract_pdf_text and get_text_llm are mocked at the node's import site; the
reconciliation engine itself runs for real (its own tests cover it).
"""

import json

import pytest

import app.agent.graphs.nodes.statements as stmt_mod
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.transaction import Transaction
from app.services.pdf_extract import ExtractResult
from app.agent.graphs.nodes.statements import parse_statement_node

UID = 1

EXTRACTION = {
    "doc_type": "credit_card_statement",
    "statement_meta": {
        "bank": "SAMPLE BANK", "card_last4": "1234", "currency": "HKD",
        "period_start": "2026-09-01", "period_end": "2026-09-30",
        "has_running_balance": False,
    },
    "entries": [
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "currency": "HKD",
         "merchant": "WECHAT PAY", "kind": "purchase"},
        {"trade_date": "2026-09-30", "raw_amount": "1234.00", "currency": "HKD",
         "merchant": "AMZN MKTPLACE", "kind": "purchase"},
        {"trade_date": "2026-09-10", "raw_amount": "6618.44CR", "currency": "HKD",
         "merchant": "AUTOPAY PYMT", "kind": "repayment"},
    ],
}


def _extraction_json(bank: str = "SAMPLE BANK") -> str:
    import copy
    ext = copy.deepcopy(EXTRACTION)
    ext["statement_meta"]["bank"] = bank
    return json.dumps(ext, ensure_ascii=False)


class _Resp:
    def __init__(self, content):
        self.content = content


class _FakeLLM:
    def __init__(self, bank: str = "SAMPLE BANK"):
        self._content = _extraction_json(bank)

    async def ainvoke(self, messages):
        return _Resp(self._content)


def _patch(monkeypatch, extract_result=None, llm=None):
    if extract_result is None:
        extract_result = ExtractResult(text="anything", pages=1, total_pages=1)
    monkeypatch.setattr(stmt_mod, "extract_pdf_text", lambda *a, **kw: extract_result)
    monkeypatch.setattr(
        "app.agent.graphs.nodes.statements.get_text_llm",
        lambda temperature=0.0: llm or _FakeLLM(),
    )
    return llm


def _state(tmp_path, text="", **kw):
    pdf = tmp_path / "stmt.pdf"
    pdf.write_bytes(b"%PDF-fake")
    return {
        "file_path": str(pdf), "text": text, "user_id": UID,
        "current_ledger_currency": "HKD", **kw,
    }


@pytest.fixture(autouse=True)
def upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))


@pytest.fixture()
def seeded_account():
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name="SampleCard", type=AccountType.credit_card,
                      default_currency="HKD")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        yield acc
    finally:
        db.query(Account).filter(Account.user_id == UID, Account.name == "SampleCard").delete()
        db.commit()
        db.close()


def _mk_txn(account_id, amount, date_str, merchant, title=""):
    from datetime import datetime
    db = SessionLocal()
    try:
        tx = Transaction(
            user_id=UID, ledger_id=1, account_id=account_id, type="expense",
            original_amount=amount, currency="HKD", base_amount=amount,
            base_currency="HKD", merchant=merchant, title=title,
            txn_date=datetime.fromisoformat(date_str),
        )
        db.add(tx)
        db.commit()
        return tx.id
    finally:
        db.close()


def _cleanup_txns():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == UID).filter(
            Transaction.merchant.in_(["WECHAT PAY", "AMZN MKTPLACE"])
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


async def test_no_file_asks_for_pdf():
    r = await parse_statement_node({"user_id": UID})
    assert "月结单 PDF" in r["reply"]


async def test_invalid_path_rejected(tmp_path):
    r = await parse_statement_node({"user_id": UID, "file_path": "/etc/passwd"})
    assert "无效" in r["reply"]
    assert "pending_interrupt_reason" not in r


async def test_happy_path_report_and_pending(monkeypatch, tmp_path, seeded_account):
    _patch(monkeypatch)
    try:
        r = await parse_statement_node(_state(tmp_path))
    finally:
        _cleanup_txns()

    assert r["pending_interrupt_reason"]
    report = r["pending_interrupt_reason"]
    assert "月结单对账" in report and "SampleCard" in report
    assert "疑似漏记 2 笔" in report and "1. 2026-09-28 WECHAT PAY 128.00 HKD" in report
    assert "未核对 1 笔" in report            # repayment excluded
    assert "AUTOPAY PYMT" in report and "6618.44" in report   # details listed
    assert "全部补记" in r["interrupt_payload"]["options"][0]["value"]
    payload = r["preliminary_data"]
    assert payload["stage"] == "actions"
    assert payload["account_id"] == seeded_account.id
    assert len(payload["missing"]) == 2


async def test_all_matched_no_pending(monkeypatch, tmp_path, seeded_account):
    _patch(monkeypatch)
    ids = [
        _mk_txn(seeded_account.id, 128, "2026-09-28", "WECHAT PAY"),
        _mk_txn(seeded_account.id, 1234, "2026-09-30", "AMZN MKTPLACE"),
    ]
    try:
        r = await parse_statement_node(_state(tmp_path))
    finally:
        _cleanup_txns()

    assert "已记录 2 笔" in r["reply"]
    assert "pending_interrupt_reason" not in r      # nothing to confirm → no HITL


async def test_password_roundtrip(monkeypatch, tmp_path, seeded_account):
    calls = []

    def fake_extract(path, password=None, **kw):
        calls.append(password)
        if password != "900101":
            return ExtractResult(needs_pass=True, total_pages=1)
        return ExtractResult(text="ok", pages=1, total_pages=1)

    monkeypatch.setattr(stmt_mod, "extract_pdf_text", fake_extract)
    monkeypatch.setattr(
        "app.agent.graphs.nodes.statements.get_text_llm",
        lambda temperature=0.0: _FakeLLM(),
    )
    try:
        first = await parse_statement_node(_state(tmp_path))
        assert first["pending_interrupt_reason"] and "密码" in first["pending_interrupt_reason"]
        assert first["preliminary_data"] == {"stage": "password"}

        resume = _state(tmp_path, text="wrong-pass")
        resume.update({"asked_count": 1, "hitl_data": {"stage": "password"},
                       "pending_question": first["pending_interrupt_reason"]})
        second = await parse_statement_node(resume)
        assert "仍不正确" in second["reply"]
        assert "pending_interrupt_reason" not in second

        resume["text"] = "900101"
        third = await parse_statement_node(resume)
        assert third.get("pending_interrupt_reason") or "月结单对账" in third.get("reply", "")
        assert calls[-1] == "900101"
    finally:
        _cleanup_txns()


async def test_account_interrupt_and_resume(monkeypatch, tmp_path, seeded_account):
    db = SessionLocal()
    try:
        other = Account(user_id=UID, name="现金", type=AccountType.cash,
                        default_currency="HKD")
        db.add(other)
        db.commit()
    finally:
        db.close()
    # QQ BANK resolves to no account → interrupt; extraction carried for resume
    _patch(monkeypatch, llm=_FakeLLM(bank="QQ BANK"))
    try:
        first = await parse_statement_node(_state(tmp_path))
        assert "是哪个账户" in first["pending_interrupt_reason"]
        labels = [o["label"] for o in first["interrupt_payload"]["options"]]
        assert "SampleCard" in labels and "现金" in labels
        carried = first["preliminary_data"]["extraction"]
        assert carried["statement_meta"]["bank"] == "QQ BANK"

        resume = _state(tmp_path, text="SampleCard")
        resume.update({"asked_count": 1,
                       "hitl_data": first["preliminary_data"],
                       "pending_question": first["pending_interrupt_reason"]})
        r = await parse_statement_node(resume)
        assert r.get("pending_interrupt_reason", "").startswith("🔍 月结单对账（SampleCard")
        assert r["preliminary_data"]["account_name"] == "SampleCard"
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID, Account.name == "现金").delete()
            db.commit()
        finally:
            db.close()
        _cleanup_txns()


async def test_summary_only_pdf(monkeypatch, tmp_path, seeded_account):
    class _EmptyLLM:
        async def ainvoke(self, messages):
            return _Resp('{"doc_type": "other", "statement_meta": {}, "entries": []}')

    _patch(monkeypatch, llm=_EmptyLLM())
    r = await parse_statement_node(_state(tmp_path))
    assert "组合摘要" in r["reply"]
    assert "pending_interrupt_reason" not in r


# ── classifier deterministic routing (no LLM where short-circuited) ─────────

async def test_classifier_pdf_no_text_short_circuits():
    from app.agent.graphs.classifier import intent_classifier_node

    r = await intent_classifier_node({"file_path": "/u/a.pdf", "text": "", "user_id": UID})
    assert r["intent"] == "parse_statement" and r["intent_confidence"] == 1.0


async def test_classifier_statement_answer_routes_back():
    from app.agent.graphs.classifier import intent_classifier_node

    r = await intent_classifier_node({
        "file_path": "/u/a.pdf", "text": "改A", "user_id": UID,
        "intent": "parse_statement", "pending_question": "…回复操作…",
        "preliminary_data": {"stage": "actions"},
    })
    assert r["intent"] == "parse_statement"
    assert r["answers_pending"] is True
    assert r["preliminary_data"]["stage"] == "actions"


async def test_classifier_pdf_forces_statement_over_text_intent(monkeypatch):
    from app.agent.graphs import classifier as clf

    class _FakeLLM:
        async def ainvoke(self, messages):
            return _Resp('{"intent": "record_transaction", "confidence": 0.9}')

    monkeypatch.setattr(clf, "get_text_llm", lambda temperature=0.0: _FakeLLM())
    r = await clf.intent_classifier_node({
        "file_path": "/u/a.pdf", "text": "记个午餐 50", "user_id": UID,
    })
    assert r["intent"] == "parse_statement"


async def test_letter_pool_extends_past_26(monkeypatch, tmp_path, seeded_account):
    """Fill candidates alone can exceed 26 on a busy month (every matched
    txn with an empty merchant) — the keys must extend spreadsheet-style,
    not crash the report (regression: iter('ABC..Z') raised StopIteration)."""
    from datetime import datetime

    db = SessionLocal()
    try:
        for i in range(30):
            db.add(Transaction(
                user_id=UID, ledger_id=1, account_id=seeded_account.id,
                type="expense", original_amount=10 + i, currency="HKD",
                base_amount=10 + i, base_currency="HKD", merchant="", title=f"item{i}",
                txn_date=datetime(2026, 9, 1 + i % 28),
            ))
        db.commit()
    finally:
        db.close()

    class _WideLLM:
        async def ainvoke(self, messages):
            return _Resp(json.dumps({
                "doc_type": "credit_card_statement",
                "statement_meta": {"bank": "SAMPLE BANK", "card_last4": "1234",
                                   "currency": "HKD",
                                   "period_start": "2026-09-01",
                                   "period_end": "2026-09-30"},
                "entries": [
                    {"trade_date": f"2026-09-{1 + i % 28:02d}", "raw_amount": str(10 + i),
                     "currency": "HKD", "merchant": f"MERCHANT {i}", "kind": "purchase"}
                    for i in range(30)
                ],
            }))

    _patch(monkeypatch, llm=_WideLLM())
    try:
        r = await parse_statement_node(_state(tmp_path))
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.merchant == "").delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    keys = [f["key"] for f in r["preliminary_data"]["fills"]]
    assert len(keys) == 30
    assert keys[25] == "Z" and keys[26] == "AA" and keys[29] == "AD"
    assert "AD." in r["pending_interrupt_reason"]


# ── action round (5b): parse + execute + remaining re-park ──────────────────

from datetime import date as _date  # noqa: E402


def _actions_state(payload, text, asked=1):
    return {
        "user_id": UID, "text": text, "file_path": "/u/x.pdf",
        "current_ledger_id": 1, "current_ledger_currency": "HKD",
        "asked_count": asked, "hitl_data": payload, "pending_question": "…",
        "answers_pending": True,
    }


def _payload(missing=None, fixes=None, fills=None, account_id=1):
    return {
        "stage": "actions", "account_id": account_id, "account_name": "SampleCard",
        "period": ["2026-09-01", "2026-09-30"],
        "missing": missing or [], "fixes": fixes or [], "fills": fills or [],
    }


def _find_txns(merchant):
    db = SessionLocal()
    try:
        return db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == merchant
        ).all()
    finally:
        db.close()


def _del_txns(merchant):
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == merchant
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


async def test_actions_record_missing(monkeypatch, tmp_path, seeded_account):
    payload = _payload(missing=[
        {"type": "expense", "amount": 128, "currency": "HKD",
         "date": _date(2026, 9, 28), "merchant": "WECHAT PAY", "notes": ""},
        {"type": "expense", "amount": 1234, "currency": "HKD",
         "date": _date(2026, 9, 30), "merchant": "AMZN MKTPLACE", "notes": "入账 2026-10-01"},
    ], account_id=seeded_account.id)
    try:
        r = await parse_statement_node(_actions_state(payload, "1"))

        txns = _find_txns("WECHAT PAY")
        assert len(txns) == 1
        tx = txns[0]
        assert tx.account_id == seeded_account.id and tx.type == "expense"
        assert tx.original_amount == 128 and tx.currency == "HKD"
        assert tx.txn_date.date() == _date(2026, 9, 28)
        assert tx.title == "WECHAT PAY" and "账单对账补记" in tx.notes
        assert f"#{tx.id}" in r["pending_interrupt_reason"]
        # one entry remains → re-parked with the remaining payload
        assert len(r["preliminary_data"]["missing"]) == 1
        assert r["preliminary_data"]["missing"][0]["merchant"] == "AMZN MKTPLACE"
    finally:
        _del_txns("WECHAT PAY")


async def test_actions_record_all_and_close(monkeypatch, tmp_path, seeded_account):
    payload = _payload(missing=[
        {"type": "expense", "amount": 55, "currency": "HKD",
         "date": _date(2026, 9, 20), "merchant": "SEVEN", "notes": ""},
    ], account_id=seeded_account.id)
    try:
        r = await parse_statement_node(_actions_state(payload, "全部补记"))

        assert len(_find_txns("SEVEN")) == 1
        assert "对账完成" in r["reply"] and "删除原 PDF" in r["reply"]
        assert "pending_interrupt_reason" not in r      # nothing left → closed
    finally:
        _del_txns("SEVEN")


async def test_actions_apply_amount_fix(monkeypatch, tmp_path, seeded_account):
    tx_id = _mk_txn(seeded_account.id, 182, "2026-09-28", "WECHAT PAY")
    payload = _payload(fixes=[{
        "key": "A", "kind": "amount", "txn_id": tx_id,
        "fix": {"original_amount": 128}, "detail": "账单 128、记录 182",
    }])
    try:
        r = await parse_statement_node(_actions_state(payload, "改A"))

        db = SessionLocal()
        try:
            tx = db.get(Transaction, tx_id)
            assert tx.original_amount == 128
            assert tx.base_amount == tx.original_amount  # HKD ledger → 1:1
        finally:
            db.close()
        assert f"#{tx_id}" in r["reply"]
        # the only fix was consumed → the round closes with no parked payload
        assert "对账完成" in r["reply"]
        assert "pending_interrupt_reason" not in r
    finally:
        _del_txns("WECHAT PAY")


async def test_actions_delete_duplicate(monkeypatch, tmp_path, seeded_account):
    keep = _mk_txn(seeded_account.id, 250, "2026-09-28", "OCTOPUS DUP")
    dup = _mk_txn(seeded_account.id, 250, "2026-09-28", "OCTOPUS DUP")
    payload = _payload(fixes=[{
        "key": "A", "kind": "duplicate", "txn_id": keep,
        "fix": {"delete": dup}, "detail": "重复",
    }])
    try:
        r = await parse_statement_node(_actions_state(payload, "删A"))

        db = SessionLocal()
        try:
            assert db.get(Transaction, dup) is None
            assert db.get(Transaction, keep) is not None
        finally:
            db.close()
        # 改 on a duplicate is rejected with guidance
        r2 = await parse_statement_node(_actions_state(payload, "改A"))
        assert "请用「删A」" in r2["pending_interrupt_reason"]
    finally:
        _del_txns("OCTOPUS DUP")


async def test_actions_fill_merchant(monkeypatch, tmp_path, seeded_account):
    tx_id = _mk_txn(seeded_account.id, 11.73, "2026-09-11", "", title="便利店")
    payload = _payload(fills=[{
        "key": "C", "txn_id": tx_id, "mode": "fill", "merchant": "7-ELEVEN, HK",
    }])
    try:
        r = await parse_statement_node(_actions_state(payload, "填C"))

        db = SessionLocal()
        try:
            tx = db.get(Transaction, tx_id)
            assert tx.merchant == "7-ELEVEN, HK"
        finally:
            db.close()
        assert "已填入商户" in r["reply"]
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.title == "便利店").delete()
            db.commit()
        finally:
            db.close()


async def test_actions_mixed_with_invalid_tokens(monkeypatch, tmp_path, seeded_account):
    tx_id = _mk_txn(seeded_account.id, 300, "2026-09-15", "MTR FIX")
    payload = _payload(
        missing=[{"type": "expense", "amount": 42, "currency": "HKD",
                  "date": _date(2026, 9, 15), "merchant": "MTR NEW", "notes": ""}],
        fixes=[{"key": "A", "kind": "direction", "txn_id": tx_id,
                "fix": {"type": "income"}, "detail": "方向反"}],
        account_id=seeded_account.id,
    )
    try:
        r = await parse_statement_node(_actions_state(payload, "1 改A 改Z 填Q 随便"))

        assert len(_find_txns("MTR NEW")) == 1
        db = SessionLocal()
        try:
            assert db.get(Transaction, tx_id).type == "income"
        finally:
            db.close()
        reply = r["reply"]
        assert "没有 Z" in reply and "没有 Q" in reply and "随便" in reply
        # everything actionable was consumed → the round closes
        assert "对账完成" in reply
        assert "pending_interrupt_reason" not in r
    finally:
        _del_txns("MTR NEW")
        _del_txns("MTR FIX")


async def test_actions_range_and_ignore(monkeypatch, tmp_path, seeded_account):
    missing = [
        {"type": "expense", "amount": 10 + i, "currency": "HKD",
         "date": _date(2026, 9, 10 + i), "merchant": f"RANGE{i}", "notes": ""}
        for i in range(3)
    ]
    payload = _payload(missing=missing, account_id=seeded_account.id)
    try:
        r = await parse_statement_node(_actions_state(payload, "1-2"))
        assert len(_find_txns("RANGE0")) + len(_find_txns("RANGE1")) == 2
        assert len(_find_txns("RANGE2")) == 0
        assert len(r["preliminary_data"]["missing"]) == 1

        r2 = await parse_statement_node(_actions_state(r["preliminary_data"], "忽略"))
        assert "已忽略" in r2["reply"]
        assert "pending_interrupt_reason" not in r2
    finally:
        for i in range(3):
            _del_txns(f"RANGE{i}")


async def test_actions_unparseable_keeps_pending(monkeypatch, tmp_path, seeded_account):
    payload = _payload(missing=[
        {"type": "expense", "amount": 9, "currency": "HKD",
         "date": _date(2026, 9, 9), "merchant": "KEEPME", "notes": ""},
    ])
    r = await parse_statement_node(_actions_state(payload, "abc"))

    assert "没看懂" in r["pending_interrupt_reason"]
    assert r["preliminary_data"]["missing"][0]["merchant"] == "KEEPME"
    assert len(_find_txns("KEEPME")) == 0


async def test_actions_apply_account_fix(monkeypatch, tmp_path, seeded_account):
    """The account-kind fix moves the record to the statement account — the
    only fix branch that bypasses update_transaction (no account param)."""
    db = SessionLocal()
    try:
        wechat = Account(user_id=UID, name="微信", type=AccountType.wechat,
                         default_currency="HKD")
        db.add(wechat)
        db.commit()
        db.refresh(wechat)
        wechat_id = wechat.id
    finally:
        db.close()
    tx_id = _mk_txn(wechat_id, 38, "2026-09-28", "西瓜账户fix", title="西瓜")
    payload = _payload(fixes=[{
        "key": "A", "kind": "account", "txn_id": tx_id,
        "fix": {"account_id": seeded_account.id}, "detail": "记录挂在其他账户",
    }])
    try:
        r = await parse_statement_node(_actions_state(payload, "改A"))

        db = SessionLocal()
        try:
            tx = db.get(Transaction, tx_id)
            assert tx.account_id == seeded_account.id
        finally:
            db.close()
        assert f"#{tx_id}" in r["reply"]
    finally:
        _del_txns("西瓜账户fix")
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID, Account.name == "微信").delete()
            db.commit()
        finally:
            db.close()
