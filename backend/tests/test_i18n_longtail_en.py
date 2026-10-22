"""Slice-5 EN migration (I18N_DESIGN.md): the reconcile/import/receipts
long tail renders English when reply_lang="en", Chinese byte-for-byte as
before otherwise; the small EN parser gaps the EN display relies on (bare
letter fills, bare YYYY-MM month batch, new:USD create answers, EN confirm
words, EN quarter granularity) are covered alongside.

Node-level tests follow tests/test_statement_node.py and
tests/test_ledger_import_node.py (mocked extraction/LLM at the node's
import site, real SQLite session).
"""

import pytest
from datetime import datetime
from decimal import Decimal

import app.agent.graphs.nodes.ledger_import as li_mod
import app.agent.graphs.nodes.receipts as receipts_mod
import app.agent.graphs.nodes.statements as stmt_mod
from app.agent.graphs.nodes.reconcile_common import _parse_actions
from app.agent.graphs.nodes.ledger_import import (
    _apply_category_answers,
    import_ledger_node,
)
from app.agent.graphs.ledger_graph import parse_receipt_node
from app.agent.graphs.nodes.statements import parse_statement_node
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from tests.test_ledger_import_node import CARD as WX_CARD
from tests.test_ledger_import_node import _run, _wechat_file
from tests.test_statement_node import _patch, _state as _st_state
from tests.test_transfer_and_receipt import (
    _EmptyLLM,
    _fake_image,
    _state as _rc_state,
)

UID = 1
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def upload_dir(tmp_path, monkeypatch):
    """parse_statement_node validates file paths against UPLOAD_DIR."""
    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))


# ── statement flow: EN report + EN action round; zh byte anchor ─────────

@pytest.fixture()
def seeded_ledgers():
    db = SessionLocal()
    try:
        made = [Ledger(owner_id=UID, name="对账港币本EN", currency="HKD"),
                Ledger(owner_id=UID, name="对账日圆本EN", currency="JPY")]
        db.add_all(made)
        db.commit()
        yield made
    finally:
        db.query(Ledger).filter(Ledger.owner_id == UID,
                                Ledger.name.in_(["对账港币本EN", "对账日圆本EN"])).delete()
        db.commit()
        db.close()


@pytest.fixture()
def seeded_account(seeded_ledgers):
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name="SampleCardEN", type=AccountType.credit_card,
                      default_currency="HKD", number="5289 0000 0000 0001")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        yield acc
    finally:
        db.query(Account).filter(Account.user_id == UID, Account.name == "SampleCardEN").delete()
        db.query(Transaction).filter(Transaction.user_id == UID,
                                     Transaction.merchant.in_(["WECHAT PAY", "AMZN MKTPLACE"])).delete()
        db.commit()
        db.close()


def _resume(path, parked, text, lang=None, asked=2):
    st = {"file_path": path, "text": text, "user_id": UID}
    if lang:
        st["reply_lang"] = lang
    st.update({"asked_count": asked, "hitl_data": dict(parked),
               "pending_question": "上一条追问"})
    return st


def _actions_state(payload, text, lang=None, asked=1):
    state = {
        "user_id": UID, "text": text, "file_path": "/u/x.pdf",
        "current_ledger_id": 1, "current_ledger_currency": "HKD",
        "asked_count": asked, "hitl_data": payload, "pending_question": "…",
        "answers_pending": True,
    }
    if lang:
        state["reply_lang"] = lang
    return state


async def test_en_statement_report_and_actions(monkeypatch, tmp_path, seeded_account):
    _patch(monkeypatch)
    try:
        r = await parse_statement_node(_st_state(tmp_path, reply_lang="en"))
        report = r["pending_interrupt_reason"]
        assert "🔍 Statement reconcile (SampleCardEN(HKD)" in report
        assert "🕳 2 look missing:" in report
        assert "WECHAT PAY" in report and "AMZN MKTPLACE" in report
        # repayment leg surfaces in English (service-layer reason localized)
        assert "repayment" in report
        assert 'Reply: "1 2" to record missing' in report
        assert [o["value"] for o in r["interrupt_payload"]["options"]] == ["全部补记", "忽略"]

        payload = r["preliminary_data"]
        r2 = await parse_statement_node(_actions_state(payload, "1", lang="en"))
        assert "✅ Recorded 1" in r2["pending_interrupt_reason"]
        assert "Still actionable:" in r2["pending_interrupt_reason"]
        db = SessionLocal()
        try:
            assert db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.merchant == "WECHAT PAY").count() == 1
        finally:
            db.close()
    finally:
        pass


async def test_en_statement_account_ask_unmatched_number(monkeypatch, tmp_path, seeded_account, seeded_ledgers):
    """Regression (fresh review): the account ask inside
    _resolve_statement_accounts dropped lang — an EN session whose statement
    number matches no account got the zh ask."""
    from tests.test_statement_node import _bank_llm
    entries = [{"trade_date": "2026-09-28", "raw_amount": "100.00",
                "col_direction": "expense", "currency": "HKD",
                "merchant": "ENASK SHOP", "kind": "purchase"}]
    _patch(monkeypatch, llm=_bank_llm(entries, number="9999000000007777"))
    r = await parse_statement_node(_st_state(tmp_path, reply_lang="en"))
    q = r["pending_interrupt_reason"]
    assert "Which account is this statement (HSBC) for?" in q
    assert "Available accounts: SampleCardEN" in q


async def test_en_import_file_error_replies(monkeypatch, tmp_path):
    """Regression (fresh review): file-level TabularImportError messages
    (prepare/parse stage) reached EN sessions in hardcoded zh — they render
    through the catalog now, threaded via prepare_tabular/parse_prepared."""
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    r = await _run(str(empty), reply_lang="en")
    assert r["reply"] == "The file is empty."

    # zh default unchanged
    r2 = await _run(str(empty))
    assert r2["reply"] == "文件是空的。"

    # unknown-schema file whose LLM mapping fails validation (mapping=None)
    import app.agent.graphs.nodes.ledger_import as lim

    bad = tmp_path / "generic.csv"
    bad.write_text("col_a,col_b\n1,2\n", encoding="utf-8")

    class _BadMapLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = "not json"
            return _Resp()

    monkeypatch.setattr(lim, "get_text_llm", lambda temperature=0.0: _BadMapLLM())
    r3 = await _run(str(bad), reply_lang="en")
    assert r3["reply"] == (
        "Couldn't determine what the columns mean (auto-mapping failed validation). "
        "Use a standard export format, or tell me what each column is.")


async def test_zh_statement_report_unchanged_anchor(monkeypatch, tmp_path, seeded_account):
    """zh sessions render the exact pre-migration bytes (zero behavior
    change pin for the statements flow)."""
    _patch(monkeypatch)
    try:
        r = await parse_statement_node(_st_state(tmp_path))
        report = r["pending_interrupt_reason"]
        assert "🔍 月结单对账（SampleCardEN(HKD)" in report
        assert "🕳 疑似漏记 2 笔：" in report
        assert "（还款" in report            # excluded-kind label stays zh
        assert "回复操作：「1 2」补记漏记；「改A」修正记错" in report

        r2 = await parse_statement_node(_actions_state(r["preliminary_data"], "1"))
        assert "✅ 已补记 1 笔（分类默认「未分类」，可稍后修改）：" in r2["pending_interrupt_reason"]
        assert "剩余可操作：" in r2["pending_interrupt_reason"]
    finally:
        pass


# ── import flow: EN walk end-to-end (ask → report → record → done) ──────

def _cleanup_import(created_names=()):
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == UID).filter(
            Transaction.notes.like("导入对账补记%")).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == UID,
                                 Account.name.in_(created_names)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


async def test_en_import_walk_new_usd_account(monkeypatch, tmp_path):
    """EN session on a WeChat bill: EN account ask → `1=new:USD` create with
    an inline currency → EN ledger ask → EN report → "1" records → EN
    completion."""
    path = _wechat_file(tmp_path, [WX_CARD])
    try:
        r = await _run(path, reply_lang="en")
        ask = r["pending_interrupt_reason"]
        assert "1 payment accounts in this file are still unmapped:" in ask
        assert "no account with that card number" in ask          # EN auto-resolve reason
        assert 'Reply: N=system account name (e.g. 1=CMB), N=new' in ask

        r = await import_ledger_node(_resume(path, r["preliminary_data"], "1=new:USD", lang="en"))
        q = r["pending_interrupt_reason"]
        assert "Which ledger should the statement's CNY transactions go to?" in q

        r = await import_ledger_node(_resume(path, r["preliminary_data"], "TestLedger", lang="en"))
        report = r["pending_interrupt_reason"]
        assert "📥 WeChat bill import reconcile" in report
        assert "💳 Payment accounts: 招商银行储蓄卡(7211)→招商银行储蓄卡 (new USD)" in report
        assert "🕳 1 look missing (indexes 1-1):" in report
        assert 'Reply: "1 3-5" to record' in report

        done = await import_ledger_node(_resume(path, r["preliminary_data"], "1", lang="en"))
        assert "✅ Recorded 1" in done["reply"]
        assert "Import reconciliation complete." in done["reply"]

        db = SessionLocal()
        try:
            acc = db.query(Account).filter(Account.user_id == UID,
                                           Account.name == "招商银行储蓄卡").one()
            assert acc.default_currency == "USD" and acc.number == "7211"
            assert "招商银行储蓄卡(7211)" in (acc.aliases or [])
        finally:
            db.close()
    finally:
        _cleanup_import(("招商银行储蓄卡",))


async def test_en_month_batch_and_ignore_bare_yyyy_mm(tmp_path):
    """Bare "2026-08" (EN twin of 补2026-08) records only that month; the
    remaining round exits via EN "ignore"."""
    db = SessionLocal()
    try:
        db.add(Account(user_id=UID, name="零钱", type=AccountType.wechat,
                       default_currency="CNY"))
        db.add(Account(user_id=UID, name="招行", type=AccountType.bank,
                       default_currency="CNY", number="00007211"))
        db.commit()
    finally:
        db.close()
    aug = [46237.5, "商户消费", "八月店EN", "东西", "支出", 30.0,
           "零钱", "支付成功", "4200003225202610088", "/", "/"]
    path = _wechat_file(tmp_path, [WX_CARD, aug])
    try:
        r = await _run(path, reply_lang="en")
        assert "Which ledger should the statement's CNY transactions go to?" \
            in r["pending_interrupt_reason"]
        r = await import_ledger_node(_resume(path, r["preliminary_data"], "TestLedger", lang="en"))
        report = r["pending_interrupt_reason"]
        assert "🕳 2 look missing (indexes 1-2):" in report

        r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "2026-08", lang="en"))
        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.user_id == UID,
                                              Transaction.merchant == "八月店EN").one()
            assert tx.original_amount == Decimal("30.0")
            assert db.query(Transaction).filter(
                Transaction.user_id == UID,
                Transaction.merchant == "株式会社ＮＡＡ").count() == 0
        finally:
            db.close()
        assert "Still actionable: 1 missing" in r2["pending_interrupt_reason"]

        r3 = await import_ledger_node(_resume(path, r2["preliminary_data"], "ignore", lang="en"))
        assert "Import reconciliation ignored." in r3["reply"]
    finally:
        _cleanup_import(("零钱", "招行"))


async def test_en_chunk_ask_and_quarter_word(monkeypatch, tmp_path):
    """EN chunk-granularity ask; the EN word "quarter" picks quarter blocks
    (zh 按季度's twin), newest-first."""
    db = SessionLocal()
    try:
        db.add(Account(user_id=UID, name="零钱", type=AccountType.wechat,
                       default_currency="CNY"))
        db.add(Account(user_id=UID, name="招行", type=AccountType.bank,
                       default_currency="CNY", number="00007211"))
        db.commit()
    finally:
        db.close()
    aug = [46237.5, "商户消费", "八月块EN", "东西", "支出", 30.0,
           "零钱", "支付成功", "4200003225202610088", "/", "/"]
    path = _wechat_file(tmp_path, [WX_CARD, aug])
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 1)
    try:
        r = await _run(path, reply_lang="en")
        r = await import_ledger_node(_resume(path, r["preliminary_data"], "TestLedger", lang="en"))
        ask = r["pending_interrupt_reason"]
        assert "This file spans a lot (2026-08-03~2026-10-05)" in ask
        assert "Month by month, or quarter by quarter?" in ask

        r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "quarter", lang="en"))
        payload = r2["preliminary_data"]
        assert payload["chunk_keys"] == ["2026-Q4", "2026-Q3"]   # newest first
        assert "2026-Q4 block (1/2, 1 txns)" in r2["pending_interrupt_reason"]
    finally:
        _cleanup_import(("零钱", "招行"))


# ── category mapping round: EN confirm word ─────────────────────────────

async def test_en_category_confirm_word():
    db = SessionLocal()
    try:
        target = Category(user_id=UID, name="EN确认分类", type="expense")
        db.add(target)
        db.commit()
        db.refresh(target)
        proposals = [{"source": "EN确认源", "count": 2, "suggestion": "EN确认分类"}]
        category_map = {}
        errors = await _apply_category_answers(db, UID, "confirm", proposals,
                                               category_map, "en")
        assert errors == []
        assert category_map == {"EN确认源": target.id}
        db.refresh(target)
        assert "EN确认源" in (target.aliases or [])   # confirmed mapping persists
        db.rollback()
        db.delete(target)
        db.commit()
    finally:
        db.close()


# ── receipts flow: EN ask / record / clarify ────────────────────────────

def _receipt_state(prelim: dict, image_path: str, **extra) -> dict:
    return _rc_state(prelim, image_path=image_path, asked_count=1, **extra)


def _patch_receipt_llm(monkeypatch):
    monkeypatch.setattr(receipts_mod, "get_text_llm",
                        lambda temperature=0.0: _EmptyLLM())


async def test_en_receipt_record_reply(monkeypatch, tmp_path):
    _patch_receipt_llm(monkeypatch)
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name="EN小票账户", type=AccountType.cash,
                      default_currency="CNY")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        try:
            r = await parse_receipt_node(_receipt_state({
                "type": "expense", "amount": 88, "currency": "CNY",
                "category": "其它", "account": "EN小票账户", "merchant": "EN商家",
                "item_lines": [{"name": "x", "total": 88}],
            }, _fake_image(tmp_path), text="EN小票账户", reply_lang="en"))
            assert "📸 Recognized from receipt and recorded" in r["reply"], r
            assert "💳 EN小票账户 (CNY, matching the receipt's payment method)" in r["reply"]
            assert "(1 line items)" in r["reply"]
        finally:
            db.query(Transaction).filter(Transaction.user_id == UID,
                                         Transaction.merchant == "EN商家").delete()
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name == "EN小票账户").delete()
            db.commit()
    finally:
        db.close()


async def test_en_receipt_account_ask(monkeypatch, tmp_path):
    _patch_receipt_llm(monkeypatch)
    db = SessionLocal()
    try:
        db.add(Account(user_id=UID, name="EN小票甲", type=AccountType.cash,
                       default_currency="CNY"))
        db.commit()
        try:
            r = await parse_receipt_node(_receipt_state({
                "type": "expense", "amount": 88, "currency": "CNY",
                "account": "ZZZNoSuchAccount", "merchant": "EN商家2",
            }, _fake_image(tmp_path), text="", reply_lang="en"))
            q = r["pending_interrupt_reason"]
            assert "Which account should this 88 CNY go to?" in q
            assert "doesn't fully match an account" in q
            assert "Available accounts: EN小票甲(CNY)" in q
        finally:
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name == "EN小票甲").delete()
            db.commit()
    finally:
        db.close()


async def test_en_receipt_amount_reask(monkeypatch, tmp_path):
    _patch_receipt_llm(monkeypatch)
    r = await parse_receipt_node(_receipt_state({
        "type": "expense", "amount": None, "currency": "CNY",
        "merchant": "EN商家3",
    }, _fake_image(tmp_path), text="", reply_lang="en"))
    assert "I still can't determine the amount" in r["pending_interrupt_reason"]


# ── parser EN additions ─────────────────────────────────────────────────

def test_parse_actions_bare_letter_fills():
    """A bare letter naming a fill item fills it (EN rounds advertise bare
    letters); a letter outside the fills stays a fix reference exactly as
    before."""
    payload = {"missing": [], "fixes": [], "fills": [{"key": "C"}, {"key": "D"}]}
    parsed = _parse_actions("C D", payload)
    assert parsed["fills"] == {"C", "D"}
    assert parsed["fixes"] == {}
    # unknown letter keeps the pre-change path: a fix that errors on validate
    parsed2 = _parse_actions("Z", payload)
    assert parsed2["fixes"] == {"Z": ""}
    # verb-prefixed fills are unaffected
    parsed3 = _parse_actions("填C", payload)
    assert parsed3["fills"] == {"C"}
