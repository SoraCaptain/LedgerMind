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
        "bank": "SAMPLE BANK", "account_number": "5289000000000001",
        "card_last4": "1234", "currency": "HKD",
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


def _extraction_json(bank: str = "SAMPLE BANK", number: str | None = "5289000000000001") -> str:
    import copy
    ext = copy.deepcopy(EXTRACTION)
    ext["statement_meta"]["bank"] = bank
    ext["statement_meta"]["account_number"] = number
    return json.dumps(ext, ensure_ascii=False)


def _extract_fn(bank: str = "SAMPLE BANK", number: str | None = "5289000000000001"):
    """Callable standing in for the DeepSeek extraction call."""
    content = _extraction_json(bank, number)
    return lambda prompt_text: content


def _patch(monkeypatch, extract_result=None, llm=None):
    if extract_result is None:
        extract_result = ExtractResult(text="anything", pages=1, total_pages=1)
    monkeypatch.setattr(stmt_mod, "extract_pdf_text", lambda *a, **kw: extract_result)
    sync_fn = llm or _extract_fn()

    async def _async_extract(prompt_text):   # node awaits the real HTTP call
        return sync_fn(prompt_text)

    monkeypatch.setattr(stmt_mod, "_llm_extract_raw", _async_extract)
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
def seeded_ledgers():
    """Statement currencies resolve ledgers independently of the CNY
    TestLedger — unique HKD/JPY ledgers keep the flow silent."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        made = [Ledger(owner_id=UID, name="对账港币本", currency="HKD"),
                Ledger(owner_id=UID, name="对账日圆本", currency="JPY")]
        db.add_all(made)
        db.commit()
        yield made
    finally:
        db.query(Ledger).filter(Ledger.owner_id == UID,
                                Ledger.name.in_(["对账港币本", "对账日圆本"])).delete()
        db.commit()
        db.close()


@pytest.fixture()
def seeded_account(seeded_ledgers):
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name="SampleCard", type=AccountType.credit_card,
                      default_currency="HKD", number="5289 0000 0000 0001")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        yield acc
    finally:
        db.query(Account).filter(Account.user_id == UID, Account.name == "SampleCard").delete()
        db.commit()
        db.close()


def _mk_txn(account_id, amount, date_str, merchant, title="", currency="HKD", type_="expense"):
    from datetime import datetime
    db = SessionLocal()
    try:
        tx = Transaction(
            user_id=UID, ledger_id=1, account_id=account_id, type=type_,
            original_amount=amount, currency=currency, base_amount=amount,
            base_currency=currency, merchant=merchant, title=title,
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
    async def _async_extract(prompt_text):
        return _extract_fn()(prompt_text)
    monkeypatch.setattr(stmt_mod, "_llm_extract_raw", _async_extract)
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
    _patch(monkeypatch, llm=_extract_fn(bank="QQ BANK", number=None))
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
    _patch(monkeypatch, llm=lambda prompt_text: '{"doc_type": "other", "statement_meta": {}, "entries": []}')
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


async def test_classifier_spaced_equals_answer_routes_back():
    # regression (chat 2026-10-13 msg 989): "22 = 奖金" whitespace used to
    # break the shape check, the pending gate then misjudged an obvious
    # mapping answer and the whole walk was dropped
    from app.agent.graphs.classifier import intent_classifier_node

    r = await intent_classifier_node({
        "text": "2=银行利息，22 = 奖金 ，8=生活，10=医保报销， 15=工作",
        "user_id": UID, "intent": "parse_statement",
        "pending_question": "建议的分类映射…序号=你的分类名 / 序号=跳过",
        "preliminary_data": {"stage": "category_map"},
    })
    assert r["intent"] == "parse_statement"
    assert r["answers_pending"] is True
    assert r["preliminary_data"]["stage"] == "category_map"


def test_statement_answer_shaped_rejects_equals_prose():
    # prose that merely contains '=' still fails the grammar and goes to
    # the pending gate — collapsing separators must not over-capture
    from app.agent.graphs.classifier import _statement_answer_shaped

    assert not _statement_answer_shaped("今天的开销 = 500 吗")
    assert _statement_answer_shaped("2 = 跳过")


async def test_classifier_page_nav_routes_back():
    # report paging vocabulary (下页/第N页/本页全补 + compositions) must take
    # the zero-LLM resume bypass — the gate misjudging it would drop the walk
    from app.agent.graphs.classifier import intent_classifier_node

    for text in ("下页", "第3页", "本页全补 改A"):
        r = await intent_classifier_node({
            "text": text, "user_id": UID, "intent": "parse_statement",
            "pending_question": "…回复操作…",
            "preliminary_data": {"stage": "import_actions"},
        })
        assert r["intent"] == "parse_statement"
        assert r["answers_pending"] is True
        assert r["preliminary_data"]["stage"] == "import_actions"


async def test_classifier_pdf_forces_statement_over_text_intent(monkeypatch):
    from app.agent.graphs import classifier as clf

    class _FakeLLM:
        async def ainvoke(self, messages):
            class _R:
                content = '{"intent": "record_transaction", "confidence": 0.9}'
            return _R()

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

    def _wide(prompt_text):
        return json.dumps({
            "doc_type": "credit_card_statement",
            "statement_meta": {"bank": "SAMPLE BANK",
                               "account_number": "5289000000000001",
                               "card_last4": "1234",
                               "currency": "HKD",
                               "period_start": "2026-09-01",
                               "period_end": "2026-09-30"},
            "entries": [
                {"trade_date": f"2026-09-{1 + i % 28:02d}", "raw_amount": str(10 + i),
                 "currency": "HKD", "merchant": f"MERCHANT {i}", "kind": "purchase"}
                for i in range(30)
            ],
        })

    _patch(monkeypatch, llm=_wide)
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
        {"type": "expense", "amount": 88.43, "currency": "HKD",
         "date": _date(2026, 9, 18), "merchant": "",
         "notes": "YODO FEDEX 8843 入账 2026-09-19"},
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
        # two entries remain → re-parked with the remaining payload
        assert len(r["preliminary_data"]["missing"]) == 2
        assert r["preliminary_data"]["missing"][0]["merchant"] == "AMZN MKTPLACE"

        # notes-only entry (no merchant on the statement line): notes
        # becomes the title instead of the generic 账单补记 fallback
        await parse_statement_node(_actions_state(r["preliminary_data"], "2"))
        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(
                Transaction.user_id == UID,
                Transaction.title == "YODO FEDEX 8843").one()
            assert tx.merchant is None
            assert "账单对账补记；YODO FEDEX 8843 入账 2026-09-19" in tx.notes
        finally:
            db.close()
    finally:
        _del_txns("WECHAT PAY")
        db = SessionLocal()
        try:
            db.query(Transaction).filter(
                Transaction.user_id == UID,
                Transaction.title == "YODO FEDEX 8843").delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def test_actions_record_missing_rate_unavailable(monkeypatch, tmp_path, seeded_account):
    """Cross-currency entry + rate service down → refuse the write (never
    convert at 1.0): the error names the entry, nothing lands in the DB,
    and the entry stays in the re-parked missing list (re-askable)."""
    from app.agent.tools import transactions_tools as tt
    monkeypatch.setattr(tt, "get_rate", lambda *a, **k: None)
    payload = _payload(missing=[
        {"type": "expense", "amount": 128, "currency": "USD",
         "date": _date(2026, 9, 28), "merchant": "RATEFAIL PAY", "notes": ""},
    ], account_id=seeded_account.id)
    try:
        r = await parse_statement_node(_actions_state(payload, "1"))
        rep = r.get("pending_interrupt_reason") or r.get("reply") or ""
        assert "第 1 笔汇率不可得，未补记（留在漏记清单）" in rep
        assert "已补记" not in rep
        assert not _find_txns("RATEFAIL PAY")
        assert len(r["preliminary_data"]["missing"]) == 1
    finally:
        _del_txns("RATEFAIL PAY")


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


# ── G2: number-first resolution, per-currency split, orphan currencies ──────

def _bank_llm(entries, number="123-456789-001", bank="HSBC"):
    content = json.dumps({
        "doc_type": "bank_statement",
        "statement_meta": {"bank": bank, "account_number": number,
                           "currency": "HKD",
                           "period_start": "2026-08-17", "period_end": "2026-09-17"},
        "entries": entries,
    }, ensure_ascii=False)
    return lambda prompt_text: content


_BANK_ENTRIES = [
    {"trade_date": "2026-08-24", "raw_amount": "2,000.00", "col_direction": "expense",
     "currency": "HKD", "merchant": "FX LEG", "kind": "other"},
    {"trade_date": "2026-08-24", "raw_amount": "2,000.00", "col_direction": "expense",
     "currency": "HKD", "merchant": "FUND", "kind": "other"},
    {"trade_date": "2026-08-24", "raw_amount": "40,232", "col_direction": "income",
     "currency": "JPY", "merchant": "DEPOSIT", "kind": "other"},
]


@pytest.fixture()
def dual_currency_accounts(seeded_account):
    db = SessionLocal()
    try:
        jpy = Account(user_id=UID, name="汇丰日圆", type=AccountType.bank,
                      default_currency="JPY", number="123456789001")
        db.add(jpy)
        hkd = Account(user_id=UID, name="汇丰港元", type=AccountType.bank,
                      default_currency="HKD", number="123-456789-001")
        db.add(hkd)
        db.commit()
        db.refresh(jpy); db.refresh(hkd)
        yield hkd.id, jpy.id
    finally:
        db.query(Account).filter(Account.user_id == UID,
                                 Account.name.in_(["汇丰日圆", "汇丰港元"])).delete()
        db.commit()
        db.close()


async def test_same_number_multi_currency_split_and_fx_transfer(monkeypatch, tmp_path, dual_currency_accounts):
    """The one_account shape: the FX leg + JPY DEPOSIT pair into ONE
    suggested transfer (转), the FUND leg stays a plain missing entry."""
    hkd_id, jpy_id = dual_currency_accounts
    _patch(monkeypatch, llm=_bank_llm(_BANK_ENTRIES))
    try:
        r = await parse_statement_node(_state(tmp_path))

        report = r["pending_interrupt_reason"]
        assert "汇丰港元(HKD)" in report and "汇丰日圆(JPY)" in report
        payload = r["preliminary_data"]
        assert payload["accounts"]["HKD"]["id"] == hkd_id
        assert payload["accounts"]["JPY"]["id"] == jpy_id
        assert "币种无对应账户" not in report
        assert [m["merchant"] for m in payload["missing"]] == ["FUND"]   # FX legs paired off
        fx = [f for f in payload["fixes"] if f["kind"] == "fx_transfer"]
        assert len(fx) == 1 and fx[0]["fix"]["from_amount"] == "2000.00"
        assert fx[0]["fix"]["to_amount"] == "40232"
        assert "疑似换汇转账 1 笔" in report and "转" in report
        assert payload["ledgers"]["HKD"] and payload["ledgers"]["JPY"]

        # 转 creates the transfer: 2000 HKD → 40232 JPY, ledger = OUT currency's
        r2 = await parse_statement_node(_actions_state(payload, f"转{fx[0]['key']}"))
        db = SessionLocal()
        try:
            from app.models.ledger import Ledger
            tx = db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.type == "transfer").one()
            assert tx.original_amount == 2000 and tx.currency == "HKD"
            assert tx.to_amount == 40232 and tx.to_currency == "JPY"
            assert tx.account_id == hkd_id and tx.to_account_id == jpy_id
            hkd_ledger = db.query(Ledger).filter(
                Ledger.owner_id == UID, Ledger.currency == "HKD").one()
            assert tx.ledger_id == hkd_ledger.id
            assert tx.base_currency == "HKD"
        finally:
            db.close()
        assert "已记转账" in r2["pending_interrupt_reason"]
    finally:
        _del_txns("FUND")
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.type == "transfer").delete()
            db.commit()
        finally:
            db.close()


async def test_orphan_currency_not_recordable(monkeypatch, tmp_path, seeded_account):
    # same number, but ONLY an HKD account exists — the JPY leg is an orphan
    db = SessionLocal()
    try:
        hkd = Account(user_id=UID, name="汇丰港元", type=AccountType.bank,
                      default_currency="HKD", number="123-456789-001")
        db.add(hkd); db.commit(); db.refresh(hkd)
        hkd_id = hkd.id
    finally:
        db.close()
    _patch(monkeypatch, llm=_bank_llm(_BANK_ENTRIES))
    try:
        r = await parse_statement_node(_state(tmp_path))

        report = r["pending_interrupt_reason"]
        assert "币种无对应账户" in report and "DEPOSIT" in report and "40232" in report
        payload = r["preliminary_data"]
        assert len(payload["missing"]) == 2               # HKD legs only
        assert all(m["currency"] == "HKD" for m in payload["missing"])

        r2 = await parse_statement_node(_actions_state(payload, "全部补记"))
        db = SessionLocal()
        try:
            assert db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.merchant == "DEPOSIT").count() == 0
        finally:
            db.close()
        assert "对账完成" in r2["reply"]
    finally:
        _del_txns("FX LEG"); _del_txns("FUND")
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID, Account.name == "汇丰港元").delete()
            db.commit()
        finally:
            db.close()


async def test_create_account_node_passes_number(db):
    from app.agent.graphs.nodes.accounts import create_account_node
    from app.database import SessionLocal

    r = await create_account_node({
        "user_id": UID,
        "preliminary_data": {"name": "卡号测试户", "type": "bank", "currency": "HKD",
                             "number": "4557 0000 0000 0002"},
    })
    assert "已创建" in r["reply"]
    db2 = SessionLocal()
    try:
        acc = db2.query(Account).filter(Account.user_id == UID,
                                        Account.name == "卡号测试户").one()
        assert acc.number == "4557000000000002"     # spaces stripped
    finally:
        db2.query(Account).filter(Account.user_id == UID, Account.name == "卡号测试户").delete()
        db2.commit()
        db2.close()


async def test_duplicate_same_number_same_currency_asks(monkeypatch, tmp_path, seeded_account):
    """Two HKD accounts sharing one number is a setup typo — never pick one
    silently, ask the user (regression: next() picked the lower id)."""
    db = SessionLocal()
    try:
        for name in ("汇丰A", "汇丰B"):
            db.add(Account(user_id=UID, name=name, type=AccountType.bank,
                           default_currency="HKD", number="123-456789-001"))
        db.commit()
    finally:
        db.close()
    _patch(monkeypatch, llm=_bank_llm(_BANK_ENTRIES))
    try:
        r = await parse_statement_node(_state(tmp_path))
        assert "是哪个账户的" in r["pending_interrupt_reason"]
        assert not r.get("preliminary_data", {}).get("accounts")
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name.in_(["汇丰A", "汇丰B"])).delete()
            db.commit()
        finally:
            db.close()


async def test_update_account_number_via_agent(db):
    from app.agent.graphs.nodes.accounts import update_account_node

    db2 = SessionLocal()
    try:
        acc = Account(user_id=UID, name="卡号更新测试", type=AccountType.bank,
                      default_currency="HKD")
        db2.add(acc); db2.commit(); db2.refresh(acc)
        acc_id = acc.id
    finally:
        db2.close()

    r = await update_account_node({
        "user_id": UID,
        "preliminary_data": {"name": "卡号更新测试",
                             "updates": {"number": "123 456789 001"}},
    })
    assert "卡号" in r["reply"]
    r2 = await update_account_node({
        "user_id": UID,
        "preliminary_data": {"name": "卡号更新测试", "updates": {"number": ""}},
    })
    db2 = SessionLocal()
    try:
        acc = db2.get(Account, acc_id)
        assert acc.number is None           # 空串 = 清除
    finally:
        db2.query(Account).filter(Account.user_id == UID, Account.name == "卡号更新测试").delete()
        db2.commit()
        db2.close()


# ── anti-merge: opening-balance anchor + evidence-backed repair round ──────

_MERGED_EXTRACTION = {
    "doc_type": "bank_statement",
    "statement_meta": {"bank": "HSBC", "account_number": "123-456789-001",
                       "currency": "HKD", "period_start": "2026-08-17",
                       "period_end": "2026-09-17",
                       "opening_balances": {"HKD": "405000.00"}},
    "entries": [
        {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
         "col_direction": "expense", "currency": "HKD",
         "merchant": "FUND+FX MERGED", "balance_after": "401,000.00"},
        {"trade_date": "2026-09-07", "raw_amount": "30,000.00",
         "col_direction": "income", "currency": "HKD",
         "merchant": "CHEQUE IN", "balance_after": "431,000.00"},
    ],
}

_SPLIT_EXTRACTION = {
    **_MERGED_EXTRACTION,
    "entries": [
        {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
         "col_direction": "expense", "currency": "HKD",
         "merchant": "FUND", "balance_after": None},
        {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
         "col_direction": "expense", "currency": "HKD",
         "merchant": "FX LEG", "balance_after": "401,000.00"},
        {"trade_date": "2026-09-07", "raw_amount": "30,000.00",
         "col_direction": "income", "currency": "HKD",
         "merchant": "CHEQUE IN", "balance_after": "431,000.00"},
    ],
}


async def test_merged_group_repaired_by_second_round(monkeypatch, tmp_path, dual_currency_accounts):
    calls = []

    def fake(prompt_text):
        calls.append(prompt_text)
        return json.dumps(_MERGED_EXTRACTION if len(calls) == 1 else _SPLIT_EXTRACTION,
                          ensure_ascii=False)

    _patch(monkeypatch, llm=fake)
    try:
        r = await parse_statement_node(_state(tmp_path))

        assert len(calls) == 2                       # repair round fired
        assert "余额校验" in calls[1] or "并成了一笔" in calls[1]   # evidence in the nudge
        merchants = [m["merchant"] for m in r["preliminary_data"]["missing"]]
        assert "FUND" in merchants and "FX LEG" in merchants
    finally:
        _del_txns("FUND"); _del_txns("FX LEG"); _del_txns("CHEQUE IN")


async def test_repair_failure_keeps_flags_visible(monkeypatch, tmp_path, dual_currency_accounts):
    def always_merged(prompt_text):
        return json.dumps(_MERGED_EXTRACTION, ensure_ascii=False)

    _patch(monkeypatch, llm=always_merged)
    try:
        r = await parse_statement_node(_state(tmp_path))

        # repair couldn't fix it — the mismatched row surfaces as 待确认
        report = r["pending_interrupt_reason"]
        assert "余额校验不符" in report
        merchants = [m["merchant"] for m in r["preliminary_data"]["missing"]]
        assert "FUND+FX MERGED" not in merchants       # mismatched row is uncertain, not a record suggestion
    finally:
        _del_txns("CHEQUE IN")


async def test_record_missing_lands_in_currency_ledger(monkeypatch, tmp_path, seeded_account, seeded_ledgers):
    """Ledger choice is decoupled from the ACTIVE ledger: the payload's
    per-currency resolution wins (active CNY TestLedger never claims them)."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        hkd_id = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账港币本").one().id
        jpy_id = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账日圆本").one().id
    finally:
        db.close()

    payload = _payload(missing=[
        {"type": "expense", "amount": 2000, "currency": "HKD",
         "date": _date(2026, 8, 24), "merchant": "LEDGER FX", "notes": ""},
        {"type": "income", "amount": 40232, "currency": "JPY",
         "date": _date(2026, 8, 24), "merchant": "LEDGER JPY", "notes": ""},
    ], account_id=seeded_account.id)
    payload["ledgers"] = {"HKD": hkd_id, "JPY": jpy_id}
    state = _actions_state(payload, "1-2")
    state["current_ledger_id"] = 1                 # ACTIVE ledger is CNY
    state["current_ledger_currency"] = "CNY"
    try:
        await parse_statement_node(state)

        db = SessionLocal()
        try:
            fx = db.query(Transaction).filter(Transaction.user_id == UID,
                                              Transaction.merchant == "LEDGER FX").one()
            jpy_tx = db.query(Transaction).filter(Transaction.user_id == UID,
                                                  Transaction.merchant == "LEDGER JPY").one()
            assert fx.ledger_id == hkd_id
            assert fx.base_currency == "HKD" and fx.base_amount == fx.original_amount
            assert jpy_tx.ledger_id == jpy_id
        finally:
            db.close()
    finally:
        _del_txns("LEDGER FX"); _del_txns("LEDGER JPY")


async def test_match_on_statement_account_not_demoted(monkeypatch, tmp_path, dual_currency_accounts):
    """Regression: the node passed a set of Account OBJECTS where int ids were
    compared — every tier-1 match got falsely demoted to 账户记错 and 改A
    rewrote the same account_id (looked like nothing changed)."""
    hkd_id, jpy_id = dual_currency_accounts
    _mk_txn(jpy_id, 40232, "2026-08-24", "已入账日圆", currency="JPY", type_="income")
    entries = [
        {"trade_date": "2026-08-24", "raw_amount": "40,232", "col_direction": "income",
         "currency": "JPY", "merchant": "DEPOSIT", "kind": "other"},
    ]
    _patch(monkeypatch, llm=_bank_llm(entries))
    try:
        r = await parse_statement_node(_state(tmp_path))

        assert "已记录 1 笔" in r["pending_interrupt_reason"]
        assert not r["preliminary_data"]["fixes"]           # no false account mismatch
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.merchant == "已入账日圆").delete()
            db.commit()
        finally:
            db.close()


async def test_account_mismatch_detail_names_both_accounts(monkeypatch, tmp_path, seeded_account):
    """The 记错 detail must say WHICH accounts (账单走「X」，记录挂在「Y」) —
    not 本账户/其他账户."""
    db = SessionLocal()
    try:
        wrong = Account(user_id=UID, name="现金", type=AccountType.cash, default_currency="JPY")
        db.add(wrong); db.commit(); db.refresh(wrong)
        wrong_id = wrong.id
    finally:
        db.close()
    tx_id = _mk_txn(wrong_id, 40232, "2026-08-24", "挂错户")
    payload = _payload(fixes=[{
        "key": "A", "kind": "account", "txn_id": tx_id,
        "fix": {"account_id": seeded_account.id},
        "detail": "记录挂在「现金」，月结单显示应为「SampleCard」（#%d）" % tx_id,
    }])
    try:
        r = await parse_statement_node(_actions_state(payload, "改A"))
        db = SessionLocal()
        try:
            assert db.get(Transaction, tx_id).account_id == seeded_account.id
        finally:
            db.close()
        assert "现金" in r["reply"] and "SampleCard" in r["reply"]
    finally:
        _del_txns("挂错户")
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID, Account.name == "现金",
                                     Account.id == wrong_id).delete()
            db.commit()
        finally:
            db.close()


async def test_ambiguous_currency_ledger_asks_then_resumes(monkeypatch, tmp_path, dual_currency_accounts, seeded_ledgers):
    """Two JPY ledgers → ask which one; the answer rides into the payload's
    ledgers map (decoupled from the ACTIVE ledger)."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        extra = Ledger(owner_id=UID, name="日本旅游", currency="JPY")
        db.add(extra); db.commit(); db.refresh(extra)
        extra_id = extra.id
    finally:
        db.close()

    entries = [{"trade_date": "2026-08-24", "raw_amount": "40,232",
                "col_direction": "income", "currency": "JPY",
                "merchant": "纯入账", "kind": "other"}]
    _patch(monkeypatch, llm=_bank_llm(entries))
    try:
        first = await parse_statement_node(_state(tmp_path))
        q = first["pending_interrupt_reason"]
        assert "JPY" in q and "对账日圆本" in q and "日本旅游" in q
        assert first["preliminary_data"]["stage"] == "ledger"

        resume = _state(tmp_path, text="日本旅游")
        resume.update({"asked_count": 1,
                       "hitl_data": first["preliminary_data"],
                       "pending_question": q})
        r = await parse_statement_node(resume)
        payload = r["preliminary_data"]
        assert payload["ledgers"]["JPY"] == extra_id
        assert [m["merchant"] for m in payload["missing"]] == ["纯入账"]
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == UID, Ledger.name == "日本旅游").delete()
            db.commit()
        finally:
            db.close()
        _del_txns("纯入账")


async def test_booked_fx_transfer_consumed_without_false_repair(
        monkeypatch, tmp_path, dual_currency_accounts):
    """An already-booked transfer consumes its legs silently; a second
    fx-looking deposit within ±1d must NOT re-pair with the spent out leg
    (no false 转X suggestion) — it stays a plain missing entry."""
    from datetime import datetime
    hkd_id, jpy_id = dual_currency_accounts
    db = SessionLocal()
    try:
        db.add(Transaction(user_id=UID, ledger_id=1, type="transfer",
                           account_id=hkd_id, to_account_id=jpy_id,
                           original_amount=2000, currency="HKD",
                           to_amount=40232, to_currency="JPY",
                           base_amount=2000, base_currency="HKD",
                           merchant="BOOKED FX", txn_date=datetime(2026, 8, 24)))
        db.commit()
    finally:
        db.close()

    entries = [
        {"trade_date": "2026-08-24", "raw_amount": "2,000.00", "col_direction": "expense",
         "currency": "HKD", "merchant": "FX LEG", "kind": "fx"},
        {"trade_date": "2026-08-24", "raw_amount": "40,232", "col_direction": "income",
         "currency": "JPY", "merchant": "DEPOSIT", "kind": "fx"},
        {"trade_date": "2026-08-24", "raw_amount": "50,000", "col_direction": "income",
         "currency": "JPY", "merchant": "DEPOSIT", "kind": "fx"},
    ]
    _patch(monkeypatch, llm=_bank_llm(entries))
    try:
        r = await parse_statement_node(_state(tmp_path))
        report = r["pending_interrupt_reason"]
        assert "疑似换汇转账" not in report
        payload = r["preliminary_data"]
        assert not [f for f in payload["fixes"] if f["kind"] == "fx_transfer"]
        assert [m["merchant"] for m in payload["missing"]] == ["DEPOSIT"]
        assert str(payload["missing"][0]["amount"]) == "50000"
    finally:
        _del_txns("BOOKED FX")


async def test_two_round_actions_keep_currency_ledger_mapping(
        monkeypatch, tmp_path, dual_currency_accounts, seeded_ledgers):
    """The re-parked action payload must carry the per-currency account and
    ledger maps: a JPY entry confirmed in round 2 lands in the JPY ledger and
    JPY account — not the active (HKD) pair."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        hkd_lg = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账港币本").one().id
        jpy_lg = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账日圆本").one().id
    finally:
        db.close()
    hkd_id, jpy_id = dual_currency_accounts

    payload = _payload(missing=[
        {"type": "expense", "amount": 100, "currency": "HKD",
         "date": _date(2026, 8, 24), "merchant": "ROUND1 HKD", "notes": ""},
        {"type": "income", "amount": 5000, "currency": "JPY",
         "date": _date(2026, 8, 24), "merchant": "ROUND2 JPY", "notes": ""},
    ], account_id=hkd_id)
    payload["accounts"] = {"HKD": {"id": hkd_id, "name": "汇丰港元"},
                           "JPY": {"id": jpy_id, "name": "汇丰日圆"}}
    payload["primary_id"] = hkd_id
    payload["ledgers"] = {"HKD": hkd_lg, "JPY": jpy_lg}

    try:
        r1 = await parse_statement_node(_actions_state(payload, "1"))
        re_parked = r1["preliminary_data"]
        assert re_parked["ledgers"] == payload["ledgers"]
        assert re_parked["accounts"] == payload["accounts"]

        r2 = await parse_statement_node(_actions_state(re_parked, "1"))
        assert "对账完成" in r2["reply"]
        db = SessionLocal()
        try:
            jpy_tx = db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.merchant == "ROUND2 JPY").one()
            assert jpy_tx.ledger_id == jpy_lg
            assert jpy_tx.account_id == jpy_id
            assert jpy_tx.currency == "JPY"
        finally:
            db.close()
    finally:
        _del_txns("ROUND1 HKD"); _del_txns("ROUND2 JPY")


async def test_ledger_ask_loops_over_currencies(
        monkeypatch, tmp_path, dual_currency_accounts, seeded_ledgers):
    """Two ambiguous currencies ask one at a time; both answers land in the
    payload's ledgers map."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        extra = [Ledger(owner_id=UID, name="港币二号", currency="HKD"),
                 Ledger(owner_id=UID, name="日本旅游", currency="JPY")]
        db.add_all(extra); db.commit(); db.refresh(extra[0]); db.refresh(extra[1])
        hkd2, jpy2 = extra[0].id, extra[1].id
    finally:
        db.close()

    entries = [
        {"trade_date": "2026-08-24", "raw_amount": "100.00", "col_direction": "expense",
         "currency": "HKD", "merchant": "DUAL HKD", "kind": "other"},
        {"trade_date": "2026-08-24", "raw_amount": "5,000", "col_direction": "expense",
         "currency": "JPY", "merchant": "DUAL JPY", "kind": "other"},
    ]
    _patch(monkeypatch, llm=_bank_llm(entries))
    try:
        first = await parse_statement_node(_state(tmp_path))
        assert "HKD" in first["pending_interrupt_reason"]
        resume1 = _state(tmp_path, text="港币二号")
        resume1.update({"asked_count": 1, "hitl_data": first["preliminary_data"],
                        "pending_question": first["pending_interrupt_reason"]})
        second = await parse_statement_node(resume1)
        assert "JPY" in second["pending_interrupt_reason"]
        resume2 = _state(tmp_path, text="日本旅游")
        resume2.update({"asked_count": 2, "hitl_data": second["preliminary_data"],
                        "pending_question": second["pending_interrupt_reason"]})
        r = await parse_statement_node(resume2)
        payload = r["preliminary_data"]
        assert payload["ledgers"] == {"HKD": hkd2, "JPY": jpy2}
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == UID,
                                    Ledger.name.in_(["港币二号", "日本旅游"])).delete()
            db.commit()
        finally:
            db.close()
        _del_txns("DUAL HKD"); _del_txns("DUAL JPY")


async def test_ledger_resume_keeps_hint_resolved_account(
        monkeypatch, tmp_path, seeded_account, seeded_ledgers):
    """No card number on the PDF: the account came from the user's note. The
    ledger answer must not be mistaken for an account hint and re-ask."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        extra = Ledger(owner_id=UID, name="港币二号", currency="HKD")
        db.add(extra); db.commit(); db.refresh(extra)
        extra_id = extra.id
    finally:
        db.close()

    entries = [{"trade_date": "2026-08-24", "raw_amount": "88.00",
                "col_direction": "expense", "currency": "HKD",
                "merchant": "HINT LEG", "kind": "other"}]
    _patch(monkeypatch, llm=_bank_llm(entries, number=None))
    try:
        first = await parse_statement_node(_state(tmp_path, text="SampleCard"))
        assert "HKD" in first["pending_interrupt_reason"]   # ledger ask, not account
        resume = _state(tmp_path, text="港币二号")
        resume.update({"asked_count": 1, "hitl_data": first["preliminary_data"],
                       "pending_question": first["pending_interrupt_reason"]})
        r = await parse_statement_node(resume)
        assert "是哪个账户" not in r["pending_interrupt_reason"]
        payload = r["preliminary_data"]
        assert payload["accounts"]["HKD"]["id"] == seeded_account.id
        assert payload["ledgers"]["HKD"] == extra_id
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == UID, Ledger.name == "港币二号").delete()
            db.commit()
        finally:
            db.close()
        _del_txns("HINT LEG")


async def test_wrong_verb_on_fx_transfer_is_polite_not_crash(monkeypatch, tmp_path, seeded_account):
    """Regression: 改A on an fx item crashed with 'str' has no isoformat —
    the skip condition let it reach _apply_fix. Must be a polite error."""
    payload = _payload(fixes=[{
        "key": "A", "kind": "fx_transfer", "txn_id": None,
        "fix": {"from_account_id": 1, "to_account_id": 2,
                "from_amount": "2000.00", "from_currency": "HKD",
                "to_amount": "40232", "to_currency": "JPY",
                "txn_date": "2026-08-24"},
        "detail": "换汇",
    }])
    r = await parse_statement_node(_actions_state(payload, "改A"))
    reply = r["pending_interrupt_reason"]
    assert "请用「转A」" in reply
    assert "未执行" in reply


async def test_bare_letter_uses_suggested_verb(monkeypatch, tmp_path, seeded_account, seeded_ledgers):
    """Bare "A" executes the report's suggested verb — 转 for fx items,
    删 for duplicates — instead of "没看懂"."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        hkd_id = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账港币本").one().id
        jpy_acc = Account(user_id=UID, name="裸字母日圆户", type=AccountType.bank,
                          default_currency="JPY")
        db.add(jpy_acc); db.commit(); db.refresh(jpy_acc)
        jpy_acc_id = jpy_acc.id
    finally:
        db.close()
    payload = _payload(fixes=[{
        "key": "A", "kind": "fx_transfer", "txn_id": None,
        "fix": {"from_account_id": seeded_account.id, "to_account_id": jpy_acc_id,
                "from_amount": "2000.00", "from_currency": "HKD",
                "to_amount": "40232", "to_currency": "JPY",
                "txn_date": "2026-08-24"},
        "detail": "换汇",
    }])
    payload["ledgers"] = {"HKD": hkd_id}
    try:
        r = await parse_statement_node(_actions_state(payload, "A"))
        assert "已记转账 A" in r["reply"]
        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.type == "transfer").one()
            assert tx.to_amount == 40232 and tx.to_currency == "JPY"
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.type == "transfer").delete()
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name == "裸字母日圆户").delete()
            db.commit()
        finally:
            db.close()


async def test_multi_unresolved_ledgers_ask_queue(monkeypatch, tmp_path, dual_currency_accounts, seeded_ledgers):
    """Two currencies BOTH unresolved (ambiguous HKD, missing TWD) must ask
    one by one — never silently fall back to the active ledger for the
    second (regression: the queue only handled one)."""
    from app.models.ledger import Ledger
    db = SessionLocal()
    try:
        second_hkd = Ledger(owner_id=UID, name="第二个港币本", currency="HKD")
        twd_acc = Account(user_id=UID, name="台币户", type=AccountType.bank,
                          default_currency="TWD", number="123456789001")
        db.add_all([second_hkd, twd_acc]); db.commit()
        db.refresh(second_hkd); db.refresh(twd_acc)
        second_hkd_id = second_hkd.id
    finally:
        db.close()

    entries = [
        {"trade_date": "2026-08-24", "raw_amount": "1,000.00", "col_direction": "expense",
         "currency": "HKD", "merchant": "QUEUE HKD", "kind": "other"},
        {"trade_date": "2026-08-25", "raw_amount": "5,000", "col_direction": "income",
         "currency": "TWD", "merchant": "QUEUE TWD", "kind": "other"},
    ]
    _patch(monkeypatch, llm=_bank_llm(entries))
    try:
        first = await parse_statement_node(_state(tmp_path))
        q1 = first["pending_interrupt_reason"]
        assert "HKD" in q1 and "第二个港币本" in q1
        carry = first["preliminary_data"]
        assert carry["pending_currencies"] == ["HKD", "TWD"] and carry["pending_currency"] == "HKD"

        resume1 = _state(tmp_path, text="第二个港币本")
        resume1.update({"asked_count": 1, "hitl_data": carry, "pending_question": q1})
        second = await parse_statement_node(resume1)
        q2 = second["pending_interrupt_reason"]
        assert "TWD" in q2                              # the NEXT currency asks
        assert second["preliminary_data"]["ledgers"]["HKD"] == second_hkd_id

        resume2 = _state(tmp_path, text="对账日圆本")   # any ledger answers TWD
        resume2.update({"asked_count": 2, "hitl_data": second["preliminary_data"],
                        "pending_question": q2})
        r = await parse_statement_node(resume2)
        payload = r["preliminary_data"]
        assert payload["ledgers"]["TWD"] is not None
        assert {m["merchant"] for m in payload["missing"]} == {"QUEUE HKD", "QUEUE TWD"}
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == UID, Ledger.name == "第二个港币本").delete()
            db.query(Account).filter(Account.user_id == UID, Account.name == "台币户").delete()
            db.commit()
        finally:
            db.close()
        _del_txns("QUEUE HKD"); _del_txns("QUEUE TWD")


async def test_fx_pair_already_booked_consumes_legs(monkeypatch, tmp_path, dual_currency_accounts, seeded_ledgers):
    """An existing transfer with the same amounts on the same account pair
    consumes both legs silently — no 🔁 suggestion, no missing, counted as
    已记录 (regression: the branch had zero coverage)."""
    hkd_id, jpy_id = dual_currency_accounts
    from datetime import datetime as _dt
    db = SessionLocal()
    try:
        from app.models.ledger import Ledger
        hkd_lg = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "对账港币本").one()
        db.add(Transaction(
            user_id=UID, ledger_id=hkd_lg.id, type="transfer",
            account_id=hkd_id, to_account_id=jpy_id,
            original_amount=2000, currency="HKD", to_amount=40232, to_currency="JPY",
            base_amount=2000, base_currency="HKD",
            txn_date=_dt(2026, 8, 24), title="已记的换汇",
        ))
        db.commit()
    finally:
        db.close()

    _patch(monkeypatch, llm=_bank_llm(_BANK_ENTRIES))
    try:
        r = await parse_statement_node(_state(tmp_path))
        report = r["pending_interrupt_reason"]
        assert "疑似换汇转账" not in report            # no duplicate suggestion
        assert "DEPOSIT" not in report                  # both legs consumed
        assert "已记录 1 笔" in report
        payload = r["preliminary_data"]
        assert [m["merchant"] for m in payload["missing"]] == ["FUND"]
        assert not [f for f in payload["fixes"] if f["kind"] == "fx_transfer"]
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.title == "已记的换汇").delete()
            db.commit()
        finally:
            db.close()
        _del_txns("FUND")


# ── file recovery: a bare parse_statement re-offers the latest upload ───

import os as _os
import shutil as _shutil
from datetime import datetime as _dt, timedelta as _td

from app.models.chat_message import ChatMessage as _ChatMessage
from tests.test_ledger_import_node import CARD as _WXCARD, _wechat_file as _wx_file


@pytest.fixture()
def recover_env(tmp_path, monkeypatch):
    """One recent WeChat-bill upload on disk + its chat row; cleaned after."""
    up = tmp_path / "uploads"
    up.mkdir()
    name = "a1b2c3d4e5f6.xlsx"
    _shutil.copy(_wx_file(tmp_path, [_WXCARD]), up / name)
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(up))
    url = f"/api/v1/upload/{name}"
    db = SessionLocal()
    try:
        db.add(_ChatMessage(user_id=UID, role="user", content="[文件]",
                            image_url=url, created_at=_dt.utcnow()))
        db.commit()
    finally:
        db.close()
    yield _os.path.realpath(str(up / name))
    db = SessionLocal()
    try:
        db.query(_ChatMessage).filter(_ChatMessage.user_id == UID,
                                      _ChatMessage.image_url == url).delete()
        db.commit()
    finally:
        db.close()


async def test_recent_upload_offered(recover_env):
    r = await parse_statement_node({"user_id": UID})
    reason = r.get("pending_interrupt_reason") or ""
    assert "要用它继续对账吗" in reason and "a1b2c3d4" in reason
    assert r["preliminary_data"]["stage"] == "file_recover"
    assert r["preliminary_data"]["recover_candidate"] == recover_env
    assert [o["value"] for o in r["interrupt_payload"]["options"]] == ["用", "不用"]


async def test_recent_upload_yes_resumes_import(recover_env):
    r = await parse_statement_node(
        {"user_id": UID, "text": "用", "pending_question": "要用它继续对账吗？",
         "hitl_data": {"stage": "file_recover", "recover_candidate": recover_env}})
    reason = r.get("pending_interrupt_reason") or r.get("reply", "")
    assert "还没对上" in reason            # the recovered file really ran through import


async def test_recent_upload_replay_resets_ask_budget(recover_env):
    """Regression (chat 2026-10-13, msgs 989-994): the recover replay carried
    the dead walk's asked_count; at 3 the fresh walk skipped its account ask,
    fell through every give-up gate and silently dropped the mapping rounds."""
    r = await parse_statement_node(
        {"user_id": UID, "text": "用", "asked_count": 3,
         "pending_question": "要用它继续对账吗？",
         "hitl_data": {"stage": "file_recover", "recover_candidate": recover_env}})
    reason = r.get("pending_interrupt_reason") or r.get("reply", "")
    assert "支付账户还没对上" in reason      # the fresh walk asks instead of giving up


async def test_recent_upload_declined(recover_env):
    r = await parse_statement_node(
        {"user_id": UID, "text": "不用", "pending_question": "要用它继续对账吗？",
         "hitl_data": {"stage": "file_recover", "recover_candidate": recover_env}})
    assert "月结单 PDF" in r["reply"]
    assert "pending_interrupt_reason" not in r


async def test_recent_upload_expired_or_image_only(tmp_path, monkeypatch):
    up = tmp_path / "uploads"
    up.mkdir()
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(up))
    (up / "ff001.jpeg").write_bytes(b"x")            # receipt image → never offered
    (up / "ff002.xlsx").write_bytes(b"x")            # on disk but 25h old
    url_j, url_old = "/api/v1/upload/ff001.jpeg", "/api/v1/upload/ff002.xlsx"
    db = SessionLocal()
    try:
        db.add(_ChatMessage(user_id=UID, role="user", content="x",
                            image_url=url_j, created_at=_dt.utcnow()))
        db.add(_ChatMessage(user_id=UID, role="user", content="x",
                            image_url=url_old,
                            created_at=_dt.utcnow() - _td(hours=25)))
        db.commit()
    finally:
        db.close()
    try:
        r = await parse_statement_node({"user_id": UID})
        assert "月结单 PDF" in r["reply"]            # no offer, plain ask
    finally:
        db = SessionLocal()
        try:
            db.query(_ChatMessage).filter(
                _ChatMessage.image_url.in_([url_j, url_old])).delete()
            db.commit()
        finally:
            db.close()


async def test_recover_pending_new_file_wins(recover_env):
    from pathlib import Path
    fresh = _wx_file(Path(recover_env).parent, [_WXCARD], name="9999fresh.xlsx")
    r = await parse_statement_node(
        {"user_id": UID, "text": "", "file_path": fresh,
         "hitl_data": {"stage": "file_recover", "recover_candidate": recover_env}})
    reason = r.get("pending_interrupt_reason") or r.get("reply", "")
    assert "还没对上" in reason                # new file processed, no recovery loop


async def test_recovery_chain_survives_next_round(recover_env, monkeypatch):
    """Regression (chat 2026-10-12, msgs 936-940): the file replayed by the
    recovery round must ride the parked state — the NEXT resume used to see
    file_path=None and fell back to 请发送文件, killing the import mid-flow."""
    from app.agent.runtime import agent_runtime

    class _FakeLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = ('{"intent": "parse_statement", "confidence": 0.9, '
                           '"data": {}, "detected_currency": null, '
                           '"currency_mismatch": false}')
            return _Resp()

    monkeypatch.setattr("app.agent.graphs.classifier.get_text_llm",
                        lambda temperature=0.0: _FakeLLM())
    agent_runtime.memory_managers.pop(f"user:{UID}", None)
    agent_runtime._pending.pop(str(UID), None)
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    db = SessionLocal()
    try:
        base_id = db.query(_ChatMessage.id).filter(
            _ChatMessage.user_id == UID).order_by(_ChatMessage.id.desc()).first()
        base_id = base_id[0] if base_id else 0
    finally:
        db.close()

    try:
        r1 = await agent_runtime.chat(text="确认", user_id=UID)      # fresh → offer
        assert "要用它继续对账吗" in r1["reply"]
        r2 = await agent_runtime.chat(text="用", user_id=UID)        # resume → replay
        assert "还没对上" in r2["reply"]                              # account ask ran
        r3 = await agent_runtime.chat(text="1=跳过 2=跳过", user_id=UID)
        assert "请发送银行" not in r3["reply"]                        # THE regression
        # past the account round into the ledger round (ask or its give-up)
        assert "记到哪个账本" in r3["reply"] or "还是没对上账本" in r3["reply"]
    finally:
        agent_runtime._pending.pop(str(UID), None)
        agent_runtime.memory_managers.pop(f"user:{UID}", None)
        db = SessionLocal()
        try:
            db.query(_ChatMessage).filter(_ChatMessage.user_id == UID,
                                          _ChatMessage.id > base_id).delete()
            db.commit()
        finally:
            db.close()


def test_ledger_answer_or_rescan_paths(seeded_ledgers):
    """Name match wins; a name miss rescans a unique same-currency ledger
    (created after the ask); ambiguous stays None."""
    from app.models.ledger import Ledger

    db = SessionLocal()
    try:
        u1 = Ledger(owner_id=UID, name="美元U1", currency="USD")
        db.add(u1)
        db.commit()
        db.refresh(u1)
        assert stmt_mod._ledger_answer_or_rescan(db, UID, "美元U1", None).id == u1.id
        assert stmt_mod._ledger_answer_or_rescan(db, UID, "已新建", "USD").id == u1.id
        assert stmt_mod._ledger_answer_or_rescan(db, UID, "已新建", None) is None

        db.add(Ledger(owner_id=UID, name="美元U2", currency="USD"))
        db.commit()
        assert stmt_mod._ledger_answer_or_rescan(db, UID, "已新建", "USD") is None
    finally:
        db.query(Ledger).filter(Ledger.owner_id == UID,
                                Ledger.name.in_(["美元U1", "美元U2"])).delete()
        db.commit()
        db.close()


async def test_account_round_prose_hint_via_llm(monkeypatch, tmp_path, seeded_account):
    """The account ask's answer is prose（「就用那张红色的汇丰卡」）— one L2
    pass maps it onto an account name instead of re-asking forever (P1c)."""
    from app.models.account import Account as Acc
    db = SessionLocal()
    try:
        red = Acc(user_id=UID, name="汇丰红卡P1c", type=AccountType.credit_card,
                  default_currency="HKD")   # no number — the statement's must match nothing
        db.add(red)
        db.commit()
    finally:
        db.close()

    entries = [{"trade_date": "2026-09-28", "raw_amount": "100.00",
                "col_direction": "expense", "currency": "HKD",
                "merchant": "P1C SHOP", "kind": "purchase"}]
    _patch(monkeypatch, llm=_bank_llm(entries, number="9999000000007777"))
    try:
        first = await parse_statement_node(_state(tmp_path))
        q = first["pending_interrupt_reason"]
        assert "是哪个账户的" in q and "汇丰红卡P1c" in q

        async def _l2(text, items, kind):
            # realistic contract: keyed by the target's MENU ordinal, not 1
            return {items.index("汇丰红卡P1c") + 1: "汇丰红卡P1c"}
        monkeypatch.setattr(stmt_mod, "_normalize_answers_llm", _l2)

        resume = _state(tmp_path, text="就用那张红色的汇丰卡")
        resume.update({"asked_count": 1, "hitl_data": first["preliminary_data"],
                       "pending_question": q})
        r = await parse_statement_node(resume)
        report = r.get("pending_interrupt_reason") or r.get("reply", "")
        assert "汇丰红卡P1c" in report            # resolved, report rendered
        assert "疑似漏记 1 笔" in report or "P1C SHOP" in report
    finally:
        db = SessionLocal()
        try:
            db.query(Acc).filter(Acc.user_id == UID, Acc.name == "汇丰红卡P1c").delete()
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.merchant == "P1C SHOP").delete()
            db.commit()
        finally:
            db.close()


async def test_account_note_prose_first_run_via_llm(monkeypatch, tmp_path, seeded_account):
    """A prose attachment note on the FIRST upload（「对一下这张，应该是
    红色的汇丰卡」）— the first-run hint branch gets the same L2 pass."""
    from app.models.account import Account as Acc2
    db = SessionLocal()
    try:
        db.add(Acc2(user_id=UID, name="汇丰红注P1c", type=AccountType.credit_card,
                    default_currency="HKD"))
        db.commit()
    finally:
        db.close()

    entries = [{"trade_date": "2026-09-28", "raw_amount": "100.00",
                "col_direction": "expense", "currency": "HKD",
                "merchant": "P1C NOTE SHOP", "kind": "purchase"}]
    _patch(monkeypatch, llm=_bank_llm(entries, number="9999000000007777"))

    async def _l2(text, items, kind):
        return {items.index("汇丰红注P1c") + 1: "汇丰红注P1c"}
    monkeypatch.setattr(stmt_mod, "_normalize_answers_llm", _l2)
    try:
        r = await parse_statement_node(_state(tmp_path, text="对一下这张，应该是红色的汇丰卡"))
        out = r.get("pending_interrupt_reason") or r.get("reply", "")
        assert "汇丰红注P1c" in out                  # note resolved, no account ask
        assert "是哪个账户的" not in out
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name == "汇丰红注P1c").delete()
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.merchant == "P1C NOTE SHOP").delete()
            db.commit()
        finally:
            db.close()


async def test_ledger_round_prose_answer_via_llm(monkeypatch, tmp_path, seeded_account):
    """「就记到默认那本好了」at the ledger round — the L2 pass lands the
    name the deterministic resolver missed (P1c)."""
    db = SessionLocal()
    try:
        from app.models.account import Account as AccUsd
        db.add(AccUsd(user_id=UID, name="美元户P1c", type=AccountType.bank,
                      default_currency="USD", number="5289 0000 0000 0001"))
        db.commit()
    finally:
        db.close()
    entries = [{"trade_date": "2026-08-24", "raw_amount": "40,232",
                "col_direction": "income", "currency": "USD",
                "merchant": "纯入账P1c", "kind": "other"}]
    _patch(monkeypatch, llm=_bank_llm(entries, number="5289000000000001"))
    try:
        first = await parse_statement_node(_state(tmp_path))
        q = first["pending_interrupt_reason"]
        assert "USD" in q and "记到哪个账本" in q          # no USD ledger → ask

        async def _l2(text, items, kind):
            assert "TestLedger" in items and kind == "ledger"
            return {items.index("TestLedger") + 1: "TestLedger"}
        monkeypatch.setattr(stmt_mod, "_normalize_answers_llm", _l2)

        resume = _state(tmp_path, text="就记到默认那本好了")
        resume.update({"asked_count": 1, "hitl_data": first["preliminary_data"],
                       "pending_question": q})
        r = await parse_statement_node(resume)
        assert r["preliminary_data"]["ledgers"]["USD"] is not None
        assert [m["merchant"] for m in r["preliminary_data"]["missing"]] == ["纯入账P1c"]
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name == "美元户P1c").delete()
            db.commit()
        finally:
            db.close()
        _cleanup_txns()
