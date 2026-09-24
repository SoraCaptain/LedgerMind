"""query_accounts intent — 条件查询账户 + 账户类型元信息（tool_node handler）。"""

import json

from app.agent.graphs.ledger_graph import tool_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.user import User

# asyncio_mode = "auto" (pyproject) — no module-level asyncio mark needed.

_UID = 771  # dedicated user for these tests; cleaned up in _cleanup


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
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_account(name: str, acc_type: str, balance: str = "0.00", currency: str = "CNY") -> None:
    from decimal import Decimal

    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+77100000000"))
        db.add(Account(user_id=_UID, name=name, type=acc_type,
                       default_currency=currency, balance=Decimal(balance)))
        db.commit()
    finally:
        db.close()


async def test_query_account_types():
    r = await tool_node(_state({"action": "types"}))
    assert "创建账户时可以选择以下类型" in r["reply"], r
    assert "credit_card" in r["reply"] and "信用卡" in r["reply"]
    assert "alipay" in r["reply"] and "支付宝" in r["reply"]
    assert "investment" in r["reply"]


async def test_query_accounts_list_all():
    _cleanup()
    _mk_account("QA招行", "credit_card", "1200.00")
    _mk_account("QA现金", "cash", "300.00")
    try:
        r = await tool_node(_state({"action": "list"}))
        assert "🏦 你的账户（2个）" in r["reply"], r
        assert "QA招行 [信用卡]" in r["reply"] and "1200.00" in r["reply"]
        assert "QA现金 [现金]" in r["reply"]
    finally:
        _cleanup()


async def test_query_accounts_filter_by_type():
    _cleanup()
    _mk_account("QAvisa", "credit_card")
    _mk_account("QA钱包", "alipay")
    try:
        r = await tool_node(_state({"action": "list", "type": "credit_card"}))
        assert "QAvisa" in r["reply"], r
        assert "QA钱包" not in r["reply"]
        assert "条件：信用卡" in r["reply"]
    finally:
        _cleanup()


async def test_query_accounts_filter_by_name():
    _cleanup()
    _mk_account("QA招商银行", "bank")
    _mk_account("QA渣打", "bank")
    try:
        r = await tool_node(_state({"action": "list", "name_contains": "招商"}))
        assert "QA招商银行" in r["reply"], r
        assert "QA渣打" not in r["reply"]
    finally:
        _cleanup()


async def test_query_accounts_filter_by_balance_range():
    _cleanup()
    _mk_account("QA富", "bank", "5000.00")
    _mk_account("QA穷", "bank", "10.00")
    try:
        r = await tool_node(_state({"action": "list", "min_balance": 1000}))
        assert "QA富" in r["reply"], r
        assert "QA穷" not in r["reply"]
        r = await tool_node(_state({"action": "list", "max_balance": 100}))
        assert "QA穷" in r["reply"] and "QA富" not in r["reply"], r
    finally:
        _cleanup()


async def test_query_accounts_no_match_with_filter():
    _cleanup()
    _mk_account("QA仅此", "bank")
    try:
        r = await tool_node(_state({"action": "list", "type": "investment"}))
        assert "没有匹配的账户" in r["reply"], r
        assert "我的账户" in r["reply"]  # suggests listing all
    finally:
        _cleanup()


async def test_query_accounts_no_accounts_at_all():
    _cleanup()
    try:
        r = await tool_node(_state({"action": "list"}))
        assert "还没有账户" in r["reply"], r
        assert "新建账户" in r["reply"]
    finally:
        _cleanup()


# ── E2E via agent_runtime.chat ───────────────────────────────────────────────


class _SeqLLM:
    def __init__(self, payloads: list[str]):
        self.payloads = payloads

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payloads.pop(0)

        return _Resp()


async def test_e2e_query_account_types(monkeypatch):
    from app.agent.runtime import agent_runtime
    from app.models.ledger import Ledger

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _SeqLLM([
            json.dumps({"intent": "query_accounts", "confidence": 0.9,
                        "data": {"action": "types"},
                        "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        ]),
    )
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+77100000000"))
        led = Ledger(owner_id=_UID, name="QA账本", currency="CNY")
        db.add(led)
        db.flush()
        db.get(User, _UID).last_ledger_id = led.id
        db.commit()
    finally:
        db.close()

    agent_runtime._pending.pop(str(_UID), None)
    try:
        r = await agent_runtime.chat(text="我可以添加哪些类型的账户", user_id=_UID)
        assert "创建账户时可以选择以下类型" in r["reply"], r
        assert r["intent"] == "query_accounts"
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
            db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
            db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(_UID), None)
