"""query_ledger_currency intent — 查询账本货币（tool_node handler, 无 HITL）。"""

import json

from app.agent.graphs.ledger_graph import tool_node
from app.database import SessionLocal
from app.models.ledger import Ledger
from app.models.user import User

# asyncio_mode = "auto" (pyproject) — no module-level asyncio mark needed.


def _state(prelim: dict | None = None, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": 1,
        "current_ledger_id": None,
        "current_ledger_currency": None,
        "current_ledger_name": None,
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "intent": "query_ledger_currency",
        "preliminary_data": prelim or {},
    }
    s.update(extra)
    return s


def _mk_ledger(name: str, user_id: int = 1, currency: str = "HKD") -> int:
    db = SessionLocal()
    try:
        led = Ledger(owner_id=user_id, name=name, currency=currency)
        db.add(led)
        db.commit()
        db.refresh(led)
        return led.id
    finally:
        db.close()


def _cleanup_ql():
    db = SessionLocal()
    try:
        db.query(Ledger).filter(
            Ledger.owner_id == 1, Ledger.name.like("QL%")
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


async def test_query_ledger_currency_exact_name():
    _cleanup_ql()
    _mk_ledger("QL日常", currency="CNY")
    try:
        r = await tool_node(_state({"target_name": "QL日常"}))
        assert "账本 [QL日常] 的货币是 CNY" in r["reply"], r
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_fuzzy_match():
    _cleanup_ql()
    _mk_ledger("QL旅行账本", currency="JPY")
    try:
        r = await tool_node(_state({"target_name": "QL旅行"}))
        assert "账本 [QL旅行账本] 的货币是 JPY" in r["reply"], r
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_no_target_uses_current():
    _cleanup_ql()
    _mk_ledger("QL当前", currency="HKD")
    _mk_ledger("QL其他", currency="USD")
    try:
        r = await tool_node(_state(
            current_ledger_id=1, current_ledger_name="QL当前", current_ledger_currency="HKD",
        ))
        assert "当前账本 [QL当前] 的货币是 HKD" in r["reply"], r
        assert "QL其他(USD)" in r["reply"]  # others listed
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_no_target_single_ledger():
    """user 96 has exactly one ledger and no current-ledger hint in state."""
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=96, name="QL唯一", currency="EUR"))
        db.commit()
    finally:
        db.close()
    try:
        r = await tool_node(_state(user_id=96))
        assert "账本 [QL唯一] 的货币是 EUR" in r["reply"], r
        assert "当前账本" not in r["reply"]
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == 96).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def test_query_ledger_currency_no_target_multiple_lists_all():
    _cleanup_ql()
    _mk_ledger("QL甲", currency="HKD")
    _mk_ledger("QL乙", currency="JPY")
    try:
        r = await tool_node(_state())
        assert "你的账本：" in r["reply"], r
        assert "QL甲(HKD)" in r["reply"] and "QL乙(JPY)" in r["reply"]
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_not_found():
    _cleanup_ql()
    _mk_ledger("QL存在", currency="HKD")
    try:
        r = await tool_node(_state({"target_name": "QL不存在XYZ"}))
        assert "未找到账本" in r["reply"], r
        assert "QL存在(HKD)" in r["reply"]  # suggests available
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_ambiguous():
    _cleanup_ql()
    _mk_ledger("QL多A", currency="HKD")
    _mk_ledger("QL多B", currency="JPY")
    try:
        r = await tool_node(_state({"target_name": "QL多"}))
        assert "匹配到多个" in r["reply"], r
        assert "QL多A" in r["reply"] and "QL多B" in r["reply"]
    finally:
        _cleanup_ql()


async def test_query_ledger_currency_no_ledgers_at_all():
    r = await tool_node(_state(user_id=95))
    assert "还没有账本" in r["reply"], r


# ── E2E via agent_runtime.chat ───────────────────────────────────────────────


class _SeqLLM:
    def __init__(self, payloads: list[str]):
        self.payloads = payloads

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payloads.pop(0)

        return _Resp()


async def test_e2e_query_ledger_currency(monkeypatch):
    from app.agent.runtime import agent_runtime

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _SeqLLM([
            json.dumps({"intent": "query_ledger_currency", "confidence": 0.9,
                        "data": {"target_name": "QLE2E账本", "target_currency": ""},
                        "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        ]),
    )
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88953
    agent_runtime._pending.pop(str(uid), None)
    db = SessionLocal()
    try:
        if not db.get(User, uid):
            db.add(User(id=uid, phone="+88953"))
        led = Ledger(owner_id=uid, name="QLE2E账本", currency="JPY")
        db.add(led)
        db.flush()
        db.get(User, uid).last_ledger_id = led.id
        db.commit()
    finally:
        db.close()

    try:
        r = await agent_runtime.chat(text="QLE2E账本用什么货币", user_id=uid)
        assert "账本 [QLE2E账本] 的货币是 JPY" in r["reply"], r
        assert r["intent"] == "query_ledger_currency"
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == uid).delete(synchronize_session=False)
            db.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)
