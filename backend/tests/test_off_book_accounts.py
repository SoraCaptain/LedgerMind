"""Off-book accounts (公司卡/代付): funds not the user's — txns paying from
them are excluded from stats/asset totals by default, the account keeps its
own running balance, and the flag is settable via REST, agent create, and
agent update (with a txn-count notice). Uses a dedicated ledger so shared-
ledger residue from other test files cannot pollute the sums."""

from datetime import datetime
from decimal import Decimal

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import update_account_node
from app.agent.graphs.nodes.reports import report_summary_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType


def _mk_ledger(name: str) -> int:
    db = SessionLocal()
    try:
        led = Ledger(owner_id=1, name=name, currency="CNY")
        db.add(led)
        db.commit()
        db.refresh(led)
        return led.id
    finally:
        db.close()


def _rm_ledger(ledger_id: int) -> None:
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.ledger_id == ledger_id).delete(synchronize_session=False)
        led = db.get(Ledger, ledger_id)
        if led:
            db.delete(led)
        db.commit()
    finally:
        db.close()


def _mk_acc(name: str, off_book: bool = False, currency: str = "CNY") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type="cash", default_currency=currency, off_book=off_book)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_acc(acc_id: int) -> None:
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id)
        ).delete(synchronize_session=False)
        acc = db.get(Account, acc_id)
        if acc:
            db.delete(acc)
        db.commit()
    finally:
        db.close()


def _add_txn(account_id: int, amount: str, ledger_id: int) -> int:
    db = SessionLocal()
    try:
        tx = Transaction(
            type=TransactionType.expense, ledger_id=ledger_id, user_id=1,
            account_id=account_id, original_amount=Decimal(amount), currency="CNY",
            base_amount=Decimal(amount), base_currency="CNY",
            title="OB测试", txn_date=datetime(2026, 9, 15, 12),
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx.id
    finally:
        db.close()


@pytest.fixture()
def ledger_id():
    lid = _mk_ledger("OB专用账本")
    yield lid
    _rm_ledger(lid)


def _state(prelim: dict, ledger: int) -> dict:
    return {
        "text": "测试", "user_id": 1,
        "current_ledger_id": ledger, "current_ledger_currency": "CNY",
        "current_ledger_name": "OB专用账本", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": prelim,
    }


def test_rest_create_and_flag_roundtrip(client, db):
    resp = client.post("/api/v1/accounts/", json={
        "name": "OB公司卡", "type": "credit_card", "default_currency": "HKD", "off_book": True,
    })
    assert resp.status_code == 201, resp.text
    acc_id = resp.json()["id"]
    assert resp.json()["off_book"] is True

    resp = client.put(f"/api/v1/accounts/{acc_id}?user_id=1", json={"off_book": False})
    assert resp.status_code == 200
    assert resp.json()["off_book"] is False

    balances = client.get("/api/v1/reports/balance?user_id=1").json()
    row = next(b for b in balances if b["account_id"] == acc_id)
    assert row["off_book"] is False


def test_summary_and_monthly_exclude_off_book(client, db, ledger_id):
    normal = _mk_acc("OB普通钱包")
    company = _mk_acc("OB公司卡", off_book=True)
    _add_txn(normal, "100", ledger_id)   # counts
    _add_txn(company, "500", ledger_id)  # off-book: excluded by default
    try:
        s_default = client.get(f"/api/v1/reports/summary?ledger_id={ledger_id}").json()
        assert Decimal(str(s_default["groups"][0]["total_expense"])) == Decimal("100")

        s_all = client.get(f"/api/v1/reports/summary?ledger_id={ledger_id}&include_off_book=true").json()
        assert Decimal(str(s_all["groups"][0]["total_expense"])) == Decimal("600")

        m_default = client.get(f"/api/v1/reports/monthly?year=2026&ledger_id={ledger_id}").json()
        sep = next(m for m in m_default["series"][0]["months"] if m["month"] == 9)
        assert Decimal(str(sep["expense"])) == Decimal("100")

        m_all = client.get(f"/api/v1/reports/monthly?year=2026&ledger_id={ledger_id}&include_off_book=true").json()
        sep_all = next(m for m in m_all["series"][0]["months"] if m["month"] == 9)
        assert Decimal(str(sep_all["expense"])) == Decimal("600")
    finally:
        _rm_acc(normal)
        _rm_acc(company)


def test_off_book_account_keeps_own_balance(client, db, ledger_id):
    company = _mk_acc("OB公司卡2", off_book=True)
    _add_txn(company, "500", ledger_id)
    try:
        # excluded from stats…
        s = client.get(f"/api/v1/reports/summary?ledger_id={ledger_id}").json()
        assert s["groups"] == []  # its only txn is off-book → nothing counted
        # …but its own balance still accumulates
        balances = client.get("/api/v1/reports/balance?user_id=1").json()
        row = next(b for b in balances if b["account_id"] == company)
        assert row["balance"] == -500.0
    finally:
        _rm_acc(company)


async def test_agent_update_off_book_toggle_notifies(ledger_id):
    acc_id = _mk_acc("OB切换卡")
    _add_txn(acc_id, "80", ledger_id)
    try:
        r = await update_account_node(_state({"name": "OB切换卡", "updates": {"off_book": True}}, ledger_id))
        assert "转为表外账户" in r["reply"]
        assert "1 笔交易随之移出统计" in r["reply"]

        db = SessionLocal()
        try:
            assert db.get(Account, acc_id).off_book is True
        finally:
            db.close()

        r2 = await update_account_node(_state({"name": "OB切换卡", "updates": {"off_book": False}}, ledger_id))
        assert "转回普通账户" in r2["reply"]
        assert "1 笔交易随之纳入统计" in r2["reply"]

        # no-op toggle → 没有需要修改的字段
        r3 = await update_account_node(_state({"name": "OB切换卡", "updates": {"off_book": False}}, ledger_id))
        assert "没有需要修改的字段" in r3["reply"]
    finally:
        _rm_acc(acc_id)


async def test_agent_off_book_synonym_phrases(ledger_id):
    """「非个人账户」等说法与 off_book:true 等价；说「个人账户」转回普通。"""
    acc_id = _mk_acc("OB同义词卡")
    try:
        for phrase in ("非个人账户", "非本人账户", "公司的钱", "代付"):
            r = await update_account_node(_state({"name": "OB同义词卡", "updates": {"off_book": phrase}}, ledger_id))
            assert "转为表外账户" in r["reply"], (phrase, r)
            db = SessionLocal()
            try:
                assert db.get(Account, acc_id).off_book is True
            finally:
                db.close()
            # flip back so each phrase starts from normal
            back = await update_account_node(_state({"name": "OB同义词卡", "updates": {"off_book": "个人账户"}}, ledger_id))
            assert "转回普通账户" in back["reply"], (phrase, back)

        db = SessionLocal()
        try:
            assert db.get(Account, acc_id).off_book is False
        finally:
            db.close()
    finally:
        _rm_acc(acc_id)


async def test_agent_summary_excludes_with_note(ledger_id):
    normal = _mk_acc("OB普通钱包3")
    company = _mk_acc("OB公司卡3", off_book=True)
    _add_txn(normal, "100", ledger_id)
    _add_txn(company, "500", ledger_id)
    try:
        r = await report_summary_node(_state({"period": "all"}, ledger_id))
        assert "支出: 100.00" in r["reply"]
        assert "表外账户支出 500.00" in r["reply"]  # visible, not silent
    finally:
        _rm_acc(normal)
        _rm_acc(company)


async def test_agent_summary_include_off_book_flag(ledger_id):
    company = _mk_acc("OB公司卡4", off_book=True)
    _add_txn(company, "500", ledger_id)
    try:
        r = await report_summary_node(_state({"period": "all", "include_off_book": True}, ledger_id))
        assert "支出: 500.00" in r["reply"]
        assert "表外账户支出" not in r["reply"]
    finally:
        _rm_acc(company)
