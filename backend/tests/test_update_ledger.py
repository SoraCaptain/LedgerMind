"""update_ledger intent — ledger rename via _resolve_ledger + update_ledger_tool.

NOTE: ledgers are created/asserted via SessionLocal() (engine-bound, durable
commits) instead of the `db` fixture — handler nodes open their own
engine-bound sessions, same pattern as tests/test_update_account.py.
"""

import json

from app.agent.graphs.ledger_graph import update_ledger_node
from app.agent.tools.ledgers_tools import update_ledger_tool
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.user import User

# asyncio_mode = "auto" (pyproject) — no module-level asyncio mark needed.


def _state(prelim: dict, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": 1,
        "current_ledger_id": 1,
        "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger",
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "preliminary_data": prelim,
    }
    s.update(extra)
    return s


def _mk_ledger(name: str, user_id: int = 1, currency: str = "HKD") -> int:
    """Create a ledger durably; return its id."""
    db = SessionLocal()
    try:
        led = Ledger(owner_id=user_id, name=name, currency=currency)
        db.add(led)
        db.commit()
        db.refresh(led)
        return led.id
    finally:
        db.close()


def _get_ledger(ledger_id: int) -> Ledger | None:
    """Fresh read of a ledger (detached copy of current durable state)."""
    db = SessionLocal()
    try:
        led = db.get(Ledger, ledger_id)
        if led is not None:
            db.refresh(led)
            db.expunge(led)
        return led
    finally:
        db.close()


def _cleanup_ul():
    """Remove all user-1 ledgers created by this module (UL-prefixed)."""
    db = SessionLocal()
    try:
        db.query(Ledger).filter(
            Ledger.owner_id == 1, Ledger.name.like("UL%")
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


# ── Node-level tests ─────────────────────────────────────────────────────────


async def test_update_ledger_rename_success():
    _cleanup_ul()
    lid = _mk_ledger("UL原账本")
    try:
        r = await update_ledger_node(_state({"target_name": "UL原账本", "new_name": "UL新账本"}))
        assert "已改名" in r["reply"], r
        assert "UL原账本" in r["reply"] and "UL新账本" in r["reply"]
        assert _get_ledger(lid).name == "UL新账本"
    finally:
        _cleanup_ul()


async def test_update_ledger_fuzzy_unique_match():
    _cleanup_ul()
    lid = _mk_ledger("UL工资卡")
    try:
        r = await update_ledger_node(_state({"target_name": "UL工资", "new_name": "UL工资卡2"}))
        assert "已改名" in r["reply"], r
        assert _get_ledger(lid).name == "UL工资卡2"
    finally:
        _cleanup_ul()


async def test_update_ledger_ambiguous_lists_candidates():
    _cleanup_ul()
    a = _mk_ledger("UL日常A")
    b = _mk_ledger("UL日常B")
    try:
        r = await update_ledger_node(_state({"target_name": "UL日常", "new_name": "UL日常C"}))
        assert "匹配到多个" in r["reply"], r
        assert "UL日常A" in r["reply"] and "UL日常B" in r["reply"]
        assert _get_ledger(a).name == "UL日常A"
        assert _get_ledger(b).name == "UL日常B"
    finally:
        _cleanup_ul()


async def test_update_ledger_not_found():
    _cleanup_ul()
    try:
        r = await update_ledger_node(_state({"target_name": "UL不存在XYZ", "new_name": "UL新名"}))
        assert "未找到账本" in r["reply"], r
    finally:
        _cleanup_ul()


async def test_update_ledger_missing_new_name_interrupts():
    _cleanup_ul()
    lid = _mk_ledger("UL缺名")
    try:
        r = await update_ledger_node(_state({"target_name": "UL缺名"}))
        assert "改成什么名字" in r["pending_interrupt_reason"], r
        assert r["intent"] == "update_ledger"
        assert _get_ledger(lid).name == "UL缺名"  # nothing renamed
    finally:
        _cleanup_ul()


async def test_update_ledger_duplicate_name_rejected():
    _cleanup_ul()
    a = _mk_ledger("UL甲")
    _mk_ledger("UL乙")
    try:
        r = await update_ledger_node(_state({"target_name": "UL甲", "new_name": "UL乙"}))
        assert "失败" in r["reply"] or "已存在" in r["reply"], r
        assert _get_ledger(a).name == "UL甲"  # unchanged
    finally:
        _cleanup_ul()


async def test_update_ledger_tool_ownership_scoped():
    """user 2 cannot rename user 1's ledger."""
    _cleanup_ul()
    lid = _mk_ledger("UL归属")
    try:
        r = json.loads(update_ledger_tool.invoke({"ledger_id": lid, "name": "X", "user_id": 2}))
        assert r.get("error") == "Ledger not found"
        assert _get_ledger(lid).name == "UL归属"
    finally:
        _cleanup_ul()


# ── E2E via agent_runtime.chat (fake classifier LLM) ─────────────────────────


class _SeqLLM:
    """Pops the next canned classifier payload on each ainvoke.

    Holds a SHARED reference to the payload list — the graph calls
    get_text_llm() fresh per node run, so all instances must consume
    from the same queue for multi-turn sequences.
    """

    def __init__(self, payloads: list[str]):
        self.payloads = payloads  # shared, mutated via pop(0)

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payloads.pop(0)

        return _Resp()


def _patch_llm_seq(monkeypatch, payloads: list[str]):
    monkeypatch.setattr(
        "app.agent.graphs.ledger_graph.get_text_llm",
        lambda temperature=0.0: _SeqLLM(payloads),
    )


async def test_e2e_create_then_update_ledger(monkeypatch):
    """chat: create_ledger(ULE2E账本/HKD) → update_ledger(→ULE2E新名)."""
    from app.agent.runtime import agent_runtime

    _patch_llm_seq(monkeypatch, [
        json.dumps({"intent": "create_ledger", "confidence": 0.9,
                    "data": {"name": "ULE2E账本", "currency": "HKD"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        json.dumps({"intent": "update_ledger", "confidence": 0.9,
                    "data": {"target_name": "ULE2E账本", "new_name": "ULE2E新名"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
    ])
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88941
    agent_runtime._pending.pop(str(uid), None)

    try:
        r1 = await agent_runtime.chat(text="创建账本 ULE2E账本 HKD", user_id=uid)
        assert "已创建" in r1["reply"], r1

        r2 = await agent_runtime.chat(text="把账本 ULE2E账本 改名为 ULE2E新名", user_id=uid)
        assert "已改名" in r2["reply"], r2

        db = SessionLocal()
        try:
            led = db.query(Ledger).filter(
                Ledger.owner_id == uid, Ledger.name == "ULE2E新名"
            ).first()
            assert led is not None
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            # create_ledger seeds default accounts/categories for a fresh user
            db.query(Account).filter(Account.user_id == uid).delete(synchronize_session=False)
            db.query(Category).filter(Category.user_id == uid).delete(synchronize_session=False)
            db.query(Ledger).filter(Ledger.owner_id == uid).delete(synchronize_session=False)
            db.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)
