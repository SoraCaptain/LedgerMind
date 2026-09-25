"""query_accounts action=balance — 查询单个账户余额（tool + tool_node handler）。"""

import json
from decimal import Decimal

from app.agent.graphs.ledger_graph import tool_node
from app.agent.tools.accounts_tools import get_account_balance_tool
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User

_UID = 772  # dedicated user for these tests; cleaned up in _cleanup


def _state(prelim: dict | None = None, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": _UID,
        "current_ledger_id": None,
        "current_ledger_currency": None,
        "current_ledger_name": None,
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "intent": "query_accounts",
        "preliminary_data": prelim or {},
    }
    s.update(extra)
    return s


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_account(name: str, acc_type: str, balance: str = "0.00", currency: str = "CNY") -> Account:
    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+77200000000"))
        acc = Account(user_id=_UID, name=name, type=acc_type,
                      default_currency=currency, balance=Decimal(balance))
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc
    finally:
        db.close()


# ── tool level ────────────────────────────────────────────────────────────────


async def test_tool_exact_name_with_transaction_flows():
    _cleanup()
    acc = _mk_account("QB支付宝", "alipay", "100.00")
    db = SessionLocal()
    try:
        led = Ledger(owner_id=_UID, name="QB账本", currency="CNY")
        db.add(led)
        db.flush()
        db.add(Transaction(type=TransactionType.expense, user_id=_UID, ledger_id=led.id,
                           account_id=acc.id, original_amount=Decimal("30"),
                           currency="CNY", base_amount=Decimal("30"), base_currency="CNY"))
        db.commit()
    finally:
        db.close()

    try:
        r = json.loads(get_account_balance_tool.invoke({"name": "QB支付宝", "user_id": _UID}))
        assert r.get("ok"), r
        assert r["account_id"] == acc.id
        assert r["opening_balance"] == 100.0
        assert r["transaction_flow"] == -30.0
        assert r["balance"] == 70.0
    finally:
        _cleanup()


async def test_tool_fuzzy_unique_match():
    _cleanup()
    _mk_account("QB招商银行", "bank", "500.00")
    try:
        r = json.loads(get_account_balance_tool.invoke({"name": "招商", "user_id": _UID}))
        assert r.get("ok"), r
        assert r["name"] == "QB招商银行"
        assert r["balance"] == 500.0
    finally:
        _cleanup()


async def test_tool_ambiguous_returns_candidates():
    _cleanup()
    _mk_account("QB招行储蓄卡", "savings_card")
    _mk_account("QB招行信用卡", "credit_card")
    try:
        r = json.loads(get_account_balance_tool.invoke({"name": "QB招行", "user_id": _UID}))
        assert r.get("error") == "ambiguous", r
        assert set(r["candidates"]) == {"QB招行储蓄卡", "QB招行信用卡"}
    finally:
        _cleanup()


async def test_tool_not_found_lists_available():
    _cleanup()
    _mk_account("QB仅此", "cash")
    try:
        r = json.loads(get_account_balance_tool.invoke({"name": "不存在的", "user_id": _UID}))
        assert r.get("error") == "not_found", r
        assert "QB仅此" in r["available"]
    finally:
        _cleanup()


# ── tool_node handler level ──────────────────────────────────────────────────


async def test_node_balance_reply():
    _cleanup()
    _mk_account("QB钱包", "alipay", "80.00")
    try:
        r = await tool_node(_state({"action": "balance", "account": "QB钱包"}))
        assert "QB钱包" in r["reply"], r
        assert "80.00" in r["reply"]
        assert "期初" in r["reply"] and "交易流水" in r["reply"]
    finally:
        _cleanup()


async def test_node_balance_ambiguous_reply():
    _cleanup()
    _mk_account("QB渣打港币", "bank")
    _mk_account("QB渣打美元", "bank")
    try:
        r = await tool_node(_state({"action": "balance", "account": "QB渣打"}))
        assert "匹配到多个账户" in r["reply"], r
        assert "QB渣打港币" in r["reply"] and "QB渣打美元" in r["reply"]
    finally:
        _cleanup()


async def test_node_balance_not_found_reply():
    _cleanup()
    _mk_account("QB现金", "cash")
    try:
        r = await tool_node(_state({"action": "balance", "account": "没有的账户"}))
        assert "未找到账户「没有的账户」" in r["reply"], r
        assert "QB现金" in r["reply"]
    finally:
        _cleanup()


async def test_node_balance_no_account_specified():
    _cleanup()
    _mk_account("QB现金", "cash")
    try:
        r = await tool_node(_state({"action": "balance", "account": ""}))
        assert "请告诉我要用哪个账户" in r["reply"], r
        assert "可用账户" in r["reply"] and "QB现金" in r["reply"], r
    finally:
        _cleanup()
