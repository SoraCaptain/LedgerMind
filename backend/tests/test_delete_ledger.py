"""delete_ledger intent — HITL confirm flow via _resolve_ledger + delete_ledger_tool.

Mirrors tests/test_update_ledger.py: ledgers created via SessionLocal() (durable)
because handler nodes open their own engine-bound sessions.
"""

import json

from app.agent.graphs.ledger_graph import delete_ledger_node
from app.agent.tools.ledgers_tools import delete_ledger_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.budget import Budget, BudgetAlert
from app.models.ledger import Ledger
from app.models.transaction import Transaction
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
    db = SessionLocal()
    try:
        led = db.get(Ledger, ledger_id)
        if led is not None:
            db.refresh(led)
            db.expunge(led)
        return led
    finally:
        db.close()


def _cleanup_dl():
    """Remove DL-prefixed ledgers (and any transactions) created by this module."""
    db = SessionLocal()
    try:
        lids = [r[0] for r in db.query(Ledger.id).filter(
            Ledger.owner_id == 1, Ledger.name.like("DL%")
        ).all()]
        if lids:
            db.query(Transaction).filter(Transaction.ledger_id.in_(lids)).delete(synchronize_session=False)
            db.query(Ledger).filter(Ledger.id.in_(lids)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


# ── Node-level tests ─────────────────────────────────────────────────────────


async def test_delete_ledger_confirm_then_deleted():
    _cleanup_dl()
    lid = _mk_ledger("DL日常")
    try:
        # Round 1: resolved target → must ask for confirmation, not delete
        r1 = await delete_ledger_node(_state({"target_name": "DL日常"}))
        assert "确认删除" in r1["pending_interrupt_reason"], r1
        assert r1["intent"] == "delete_ledger"
        assert r1["asked_count"] == 1
        assert r1["preliminary_data"]["target_name"] == "DL日常"
        assert _get_ledger(lid) is not None  # still alive

        # Round 2 (resume): user answers yes → deleted
        r2 = await delete_ledger_node(_state(
            {"target_name": "DL日常"}, text="yes", asked_count=1,
        ))
        assert "已删除账本" in r2["reply"], r2
        assert _get_ledger(lid) is None
    finally:
        _cleanup_dl()


async def test_delete_ledger_fuzzy_target_confirm_flow():
    _cleanup_dl()
    lid = _mk_ledger("DL旅行账本")
    try:
        r1 = await delete_ledger_node(_state({"target_name": "DL旅行"}))
        assert "确认删除" in r1["pending_interrupt_reason"], r1
        assert r1["preliminary_data"]["target_name"] == "DL旅行账本"  # exact name stored

        r2 = await delete_ledger_node(_state(
            {"target_name": "DL旅行账本"}, text="确认", asked_count=1,
        ))
        assert "已删除账本" in r2["reply"], r2
        assert _get_ledger(lid) is None
    finally:
        _cleanup_dl()


async def test_delete_ledger_cancel():
    _cleanup_dl()
    lid = _mk_ledger("DL取消")
    try:
        r1 = await delete_ledger_node(_state({"target_name": "DL取消"}))
        assert "确认删除" in r1["pending_interrupt_reason"]
        r2 = await delete_ledger_node(_state(
            {"target_name": "DL取消"}, text="不", asked_count=1,
        ))
        assert "已取消" in r2["reply"], r2
        assert _get_ledger(lid) is not None
    finally:
        _cleanup_dl()


async def test_delete_ledger_missing_target_interrupts_with_list():
    _cleanup_dl()
    _mk_ledger("DL甲")
    try:
        r = await delete_ledger_node(_state({}))
        assert "要删除哪个账本" in r["pending_interrupt_reason"], r
        assert "DL甲" in r["pending_interrupt_reason"]  # shows available ledgers
        assert r["intent"] == "delete_ledger"
    finally:
        _cleanup_dl()


async def test_delete_ledger_no_ledgers_at_all():
    db = SessionLocal()
    try:
        # user 95 has no ledgers
        r = await delete_ledger_node(_state({}, user_id=95))
        assert "没有任何账本" in r["reply"], r
    finally:
        db.close()


async def test_delete_ledger_ambiguous_lists_candidates():
    _cleanup_dl()
    _mk_ledger("DL模糊A")
    _mk_ledger("DL模糊B")
    try:
        r = await delete_ledger_node(_state({"target_name": "DL模糊"}))
        assert "匹配到多个" in r["reply"], r
        assert "DL模糊A" in r["reply"] and "DL模糊B" in r["reply"]
    finally:
        _cleanup_dl()


async def test_delete_ledger_not_found():
    _cleanup_dl()
    try:
        r = await delete_ledger_node(_state({"target_name": "DL不存在XYZ"}))
        assert "未找到账本" in r["reply"], r
    finally:
        _cleanup_dl()


async def test_delete_ledger_active_ledger_unset_and_state_cleared():
    _cleanup_dl()
    lid = _mk_ledger("DL激活")
    db = SessionLocal()
    try:
        u = db.get(User, 1)
        old_active = u.last_ledger_id
        u.last_ledger_id = lid
        db.commit()
    finally:
        db.close()
    try:
        r = await delete_ledger_node(_state(
            {"target_name": "DL激活"}, text="yes", asked_count=1,
            current_ledger_id=lid, current_ledger_name="DL激活", current_ledger_currency="HKD",
        ))
        assert "已删除账本" in r["reply"], r
        assert "已自动取消激活" in r["reply"]
        assert r["current_ledger_id"] is None
        assert r["current_ledger_name"] is None

        db = SessionLocal()
        try:
            assert db.get(User, 1).last_ledger_id is None
        finally:
            db.close()
    finally:
        # restore user 1's active pointer
        db = SessionLocal()
        try:
            if old_active is not None:
                db.get(User, 1).last_ledger_id = old_active
                db.commit()
        finally:
            db.close()
        _cleanup_dl()


async def test_delete_ledger_with_transactions_rejected():
    _cleanup_dl()
    lid = _mk_ledger("DL有交易")
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name="DL临时账户", type=AccountType.cash, default_currency="HKD")
        db.add(acc)
        db.flush()
        db.add(Transaction(
            type="expense", ledger_id=lid, user_id=1, account_id=acc.id,
            original_amount=10, currency="HKD", base_amount=10, base_currency="HKD",
        ))
        db.commit()
    finally:
        db.close()
    try:
        # confirm round short-circuits with a clear refusal — no pointless yes/no ask
        r1 = await delete_ledger_node(_state({"target_name": "DL有交易"}))
        assert "笔交易" in r1["reply"] and "先清空" in r1["reply"], r1
        assert r1.get("pending_interrupt_reason") is None
        assert _get_ledger(lid) is not None

        # tool level: transactions still block
        r = json.loads(delete_ledger_tool.invoke({"ledger_id": lid, "user_id": 1}))
        assert r.get("error") and "transaction" in r["error"]
        assert _get_ledger(lid) is not None
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == 1, Account.name == "DL临时账户").delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _cleanup_dl()


async def test_delete_ledger_budgets_auto_deleted():
    """预算随账本级联删除；确认文案明示预算数量。"""
    _cleanup_dl()
    lid = _mk_ledger("DL有预算")
    db = SessionLocal()
    try:
        db.add(Budget(user_id=1, ledger_id=lid, period="202609", total_limit=5000))
        db.add(Budget(user_id=1, ledger_id=lid, period="202610", total_limit=8000))
        db.add(BudgetAlert(user_id=1, ledger_id=lid, period="202609", category="饮食",
                           used_amount=100, limit_amount=80))
        db.commit()
    finally:
        db.close()
    try:
        r1 = await delete_ledger_node(_state({"target_name": "DL有预算"}))
        assert "将同时删除 2 个预算" in r1["pending_interrupt_reason"], r1

        r2 = await delete_ledger_node(_state(
            {"target_name": "DL有预算"}, text="yes", asked_count=1,
        ))
        assert "已删除账本" in r2["reply"] and "2 个预算" in r2["reply"], r2

        db = SessionLocal()
        try:
            assert db.get(Ledger, lid) is None
            assert db.query(Budget).filter(Budget.ledger_id == lid).count() == 0
            assert db.query(BudgetAlert).filter(BudgetAlert.ledger_id == lid).count() == 0
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            db.query(BudgetAlert).filter(BudgetAlert.ledger_id == lid).delete(synchronize_session=False)
            db.query(Budget).filter(Budget.ledger_id == lid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _cleanup_dl()


async def test_delete_ledger_confirm_text_without_budgets():
    """无预算时确认文案不应出现预算字样。"""
    _cleanup_dl()
    _mk_ledger("DL空账")
    try:
        r = await delete_ledger_node(_state({"target_name": "DL空账"}))
        assert "预算" not in r["pending_interrupt_reason"], r
        assert "确认删除账本 [DL空账] (HKD)" in r["pending_interrupt_reason"]
    finally:
        _cleanup_dl()


async def test_delete_ledger_after_deleting_its_transactions():
    """删交易 → 再删账本：清空关联数据后应允许删除（用户提问的场景）。"""
    _cleanup_dl()
    lid = _mk_ledger("DL先删交易")
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name="DL临时账户2", type=AccountType.cash, default_currency="HKD")
        db.add(acc)
        db.flush()
        tx = Transaction(
            type="expense", ledger_id=lid, user_id=1, account_id=acc.id,
            original_amount=10, currency="HKD", base_amount=10, base_currency="HKD",
        )
        db.add(tx)
        db.commit()
        tx_id = tx.id
    finally:
        db.close()

    from app.agent.tools.transactions_tools import delete_transaction

    try:
        # 1) 删掉那笔交易（hard delete）
        rt = json.loads(delete_transaction.invoke({"tx_id": tx_id, "user_id": 1}))
        assert rt.get("ok"), rt

        # 2) 账本此时无交易无预算 → count 检查通过 → 删除成功
        r1 = await delete_ledger_node(_state({"target_name": "DL先删交易"}))
        assert "确认删除" in r1["pending_interrupt_reason"]  # 有目标 → 直接进入确认
        r2 = await delete_ledger_node(_state(
            {"target_name": "DL先删交易"}, text="yes", asked_count=1,
        ))
        assert "已删除账本" in r2["reply"], r2
        assert _get_ledger(lid) is None
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == 1, Account.name == "DL临时账户2").delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _cleanup_dl()


async def test_delete_ledger_tool_ownership_scoped():
    """user 2 cannot delete user 1's ledger."""
    _cleanup_dl()
    lid = _mk_ledger("DL归属")
    try:
        r = json.loads(delete_ledger_tool.invoke({"ledger_id": lid, "user_id": 2}))
        assert r.get("error") == "Ledger not found"
        assert _get_ledger(lid) is not None
    finally:
        _cleanup_dl()


# ── E2E via agent_runtime.chat (fake classifier LLM) ─────────────────────────


class _SeqLLM:
    """Pops the next canned classifier payload on each ainvoke (shared queue)."""

    def __init__(self, payloads: list[str]):
        self.payloads = payloads  # shared, mutated via pop(0)

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payloads.pop(0)

        return _Resp()


def _patch_llm_seq(monkeypatch, payloads: list[str]):
    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _SeqLLM(payloads),
    )


async def test_e2e_delete_ledger_confirm_flow(monkeypatch):
    """chat: 删除账本 → pending confirm → 'yes' → deleted."""
    from app.agent.runtime import agent_runtime

    _patch_llm_seq(monkeypatch, [
        json.dumps({"intent": "delete_ledger", "confidence": 0.9,
                    "data": {"target_name": "DLE2E账本", "target_currency": ""},}, ensure_ascii=False),
        # resume round: classifier merges saved fields with the "yes" answer
        json.dumps({"intent": "delete_ledger", "confidence": 0.9,
                    "data": {"target_name": "DLE2E账本", "target_currency": ""},}, ensure_ascii=False),
    ])
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88952
    agent_runtime._pending.pop(str(uid), None)

    db = SessionLocal()
    try:
        # user + ledger exist before the delete request
        if not db.get(User, uid):
            db.add(User(id=uid, phone="+88952"))
        led = Ledger(owner_id=uid, name="DLE2E账本", currency="HKD")
        db.add(led)
        db.flush()
        db.get(User, uid).last_ledger_id = led.id
        db.commit()
        lid = led.id
    finally:
        db.close()

    try:
        r1 = await agent_runtime.chat(text="删除账本 DLE2E账本", user_id=uid)
        assert "确认删除" in r1["reply"], r1
        assert r1.get("pending") is True

        r2 = await agent_runtime.chat(text="yes", user_id=uid)
        assert "已删除账本" in r2["reply"], r2

        db = SessionLocal()
        try:
            assert db.get(Ledger, lid) is None
            assert db.get(User, uid).last_ledger_id is None
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == uid).delete(synchronize_session=False)
            db.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)


async def test_delete_ledger_resume_unresolved_target_clarifies():
    """A resume round with a non-cancel, non-confirm answer and an
    unresolved target lands on the same clarify as the first round — the
    resume branch owns only the cancel check, everything else falls
    through to the unconditional block."""
    _cleanup_dl()
    try:
        # not_found: the saved target still doesn't resolve
        r = await delete_ledger_node(_state(
            {"target_name": "DL不存在XYZ"}, text="嗯那本吧", asked_count=1))
        assert "未找到账本" in r["reply"], r
        # no_target: nothing merged — explicit re-ask interrupt
        r = await delete_ledger_node(_state({}, text="随便说点什么", asked_count=1))
        assert "要删除哪个账本" in (r.get("pending_interrupt_reason") or ""), r
        assert r["asked_count"] == 2
    finally:
        _cleanup_dl()
