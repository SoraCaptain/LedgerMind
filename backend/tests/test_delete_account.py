"""delete_account — tool + node (HITL confirm) + REST endpoint.

v1 rules: transactions referencing the account (payer account_id OR transfer
to_account_id) block deletion; balance adjustments cascade with the account."""

import json
from decimal import Decimal

from fastapi.testclient import TestClient

from app.agent.graphs.nodes.accounts import delete_account_node
from app.agent.tools.accounts_tools import delete_account_tool
from app.core import security
from app.database import SessionLocal
from app.main import app
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User

client = TestClient(app)
# REST endpoints require a Bearer token; this file's REST tests operate on
# _UID-owned accounts seeded via direct DB, so authenticate as that user
# (agent-tool tests pass user_id explicitly and don't use the token)
client.headers["Authorization"] = f"Bearer {security.create_token(773)}"

_UID = 773  # dedicated user; cleaned up in _cleanup


def _state(prelim: dict, **extra) -> dict:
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
        "intent": "delete_account",
        "preliminary_data": prelim,
    }
    s.update(extra)
    return s


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(BalanceAdjustment).filter(BalanceAdjustment.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_account(name: str, acc_type: str = "cash", balance: str = "0.00") -> Account:
    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+77300000000"))
        acc = Account(user_id=_UID, name=name, type=acc_type,
                      default_currency="CNY", balance=Decimal(balance))
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc
    finally:
        db.close()


def _mk_adjustment(account_id: int, amount: str = "10") -> None:
    db = SessionLocal()
    try:
        db.add(BalanceAdjustment(user_id=_UID, account_id=account_id,
                                 amount=Decimal(amount), previous_balance=Decimal("0"),
                                 new_balance=Decimal(amount), reason="DA test"))
        db.commit()
    finally:
        db.close()


def _mk_tx(account_id: int, to_account_id: int | None = None) -> None:
    """Attach one transaction to the user (ledger created on demand)."""
    db = SessionLocal()
    try:
        led = db.query(Ledger).filter(Ledger.owner_id == _UID).first()
        if not led:
            led = Ledger(owner_id=_UID, name="DA账本", currency="CNY")
            db.add(led)
            db.flush()
        ttype = TransactionType.transfer if to_account_id else TransactionType.expense
        db.add(Transaction(type=ttype, user_id=_UID, ledger_id=led.id,
                           account_id=account_id, to_account_id=to_account_id,
                           original_amount=Decimal("10"), currency="CNY",
                           base_amount=Decimal("10"), base_currency="CNY"))
        db.commit()
    finally:
        db.close()


# ── tool level ────────────────────────────────────────────────────────────────


async def test_tool_delete_unreferenced_cascades_adjustments():
    _cleanup()
    acc = _mk_account("DA钱包")
    _mk_adjustment(acc.id)
    _mk_adjustment(acc.id, "5")
    try:
        r = json.loads(delete_account_tool.invoke({"account_id": acc.id, "user_id": _UID}))
        assert r.get("ok"), r
        assert r["name"] == "DA钱包"
        assert r["adjustments_deleted"] == 2
        db = SessionLocal()
        try:
            assert db.get(Account, acc.id) is None
            assert db.query(BalanceAdjustment).filter(BalanceAdjustment.account_id == acc.id).count() == 0
        finally:
            db.close()
    finally:
        _cleanup()


async def test_tool_blocked_by_direct_transactions():
    _cleanup()
    acc = _mk_account("DA有交易")
    _mk_tx(acc.id)
    try:
        r = json.loads(delete_account_tool.invoke({"account_id": acc.id, "user_id": _UID}))
        assert not r.get("ok"), r
        assert "transaction" in r["error"]
        assert r["tx_count"] == 1
    finally:
        _cleanup()


async def test_tool_blocked_by_transfer_leg():
    """A transfer whose to_account_id points at this account also blocks."""
    _cleanup()
    payer = _mk_account("DA付款")
    target = _mk_account("DA收transfer")
    _mk_tx(payer.id, to_account_id=target.id)
    try:
        # payer (account_id) blocks
        r1 = json.loads(delete_account_tool.invoke({"account_id": payer.id, "user_id": _UID}))
        assert not r1.get("ok") and r1["tx_count"] == 1, r1
        # destination (to_account_id) also blocks
        r2 = json.loads(delete_account_tool.invoke({"account_id": target.id, "user_id": _UID}))
        assert not r2.get("ok") and r2["tx_count"] == 1, r2
    finally:
        _cleanup()


async def test_tool_other_users_account_not_found():
    _cleanup()
    acc = _mk_account("DA别人的")
    try:
        r = json.loads(delete_account_tool.invoke({"account_id": acc.id, "user_id": _UID + 999}))
        assert r.get("error") == "Account not found", r
    finally:
        _cleanup()


# ── node level (HITL confirm flow) ───────────────────────────────────────────


async def test_node_confirm_then_deleted():
    _cleanup()
    acc = _mk_account("DA确认")
    _mk_adjustment(acc.id)
    try:
        r1 = await delete_account_node(_state({"name": "DA确认"}))
        assert "pending_interrupt_reason" in r1, r1
        assert "确认删除账户「DA确认」" in r1["pending_interrupt_reason"]
        assert r1["asked_count"] == 1
        # adjustment is mentioned in the confirm prompt
        assert "余额调整记录" in r1["pending_interrupt_reason"]

        r2 = await delete_account_node(_state({"name": "DA确认"}, text="yes", asked_count=1))
        assert "已删除账户「DA确认」" in r2["reply"], r2
        assert "1 条余额调整记录" in r2["reply"]
        db = SessionLocal()
        try:
            assert db.get(Account, acc.id) is None
        finally:
            db.close()
    finally:
        _cleanup()


async def test_node_cancel():
    _cleanup()
    acc = _mk_account("DA取消")
    try:
        r1 = await delete_account_node(_state({"name": "DA取消"}))
        assert "pending_interrupt_reason" in r1, r1
        r2 = await delete_account_node(_state({"name": "DA取消"}, text="不", asked_count=1))
        assert r2["reply"] == "已取消删除账户。"
        db = SessionLocal()
        try:
            assert db.get(Account, acc.id) is not None
        finally:
            db.close()
    finally:
        _cleanup()


async def test_node_fuzzy_target_confirm_flow():
    _cleanup()
    _mk_account("DA渣打主卡")
    try:
        r1 = await delete_account_node(_state({"name": "渣打"}))
        assert "确认删除账户「DA渣打主卡」" in r1["pending_interrupt_reason"], r1
        r2 = await delete_account_node(_state({"name": "DA渣打主卡"}, text="确认", asked_count=1))
        assert "已删除账户「DA渣打主卡」" in r2["reply"], r2
    finally:
        _cleanup()


async def test_node_with_transactions_rejected():
    _cleanup()
    acc = _mk_account("DA有交易账户")
    _mk_tx(acc.id)
    try:
        r1 = await delete_account_node(_state({"name": "DA有交易账户"}))
        assert "❌" in r1["reply"] and "1 笔交易引用" in r1["reply"], r1
        assert "pending_interrupt_reason" not in r1  # no confirm asked
    finally:
        _cleanup()


async def test_node_missing_target_interrupts_with_list():
    _cleanup()
    _mk_account("DA列表A")
    try:
        r = await delete_account_node(_state({}))
        assert "要删除哪个账户" in r["pending_interrupt_reason"], r
        assert "DA列表A" in r["pending_interrupt_reason"]
    finally:
        _cleanup()


async def test_node_ambiguous_lists_candidates():
    _cleanup()
    _mk_account("DA多义港币")
    _mk_account("DA多义美元")
    try:
        r = await delete_account_node(_state({"name": "DA多义"}))
        assert "匹配到多个账户" in r["reply"], r
        assert "DA多义港币" in r["reply"] and "DA多义美元" in r["reply"]
    finally:
        _cleanup()


async def test_node_not_found():
    _cleanup()
    _mk_account("DA仅此")
    try:
        r = await delete_account_node(_state({"name": "DA不存在XYZ"}))
        assert "未找到账户「DA不存在XYZ」" in r["reply"], r
        assert "DA仅此" in r["reply"]
    finally:
        _cleanup()


async def test_node_no_accounts_at_all():
    _cleanup()
    try:
        r = await delete_account_node(_state({}))
        assert "你还没有任何账户" in r["reply"], r
    finally:
        _cleanup()


# ── REST endpoint ─────────────────────────────────────────────────────────────


async def test_rest_delete_no_content():
    _cleanup()
    acc = _mk_account("DA接口")
    try:
        resp = client.delete(f"/api/v1/accounts/{acc.id}?user_id={_UID}")
        assert resp.status_code == 204, resp.text
    finally:
        _cleanup()


async def test_rest_delete_conflict_with_transactions():
    _cleanup()
    acc = _mk_account("DA接口冲突")
    _mk_tx(acc.id)
    try:
        resp = client.delete(f"/api/v1/accounts/{acc.id}?user_id={_UID}")
        assert resp.status_code == 409, resp.text
        assert "transaction" in resp.json()["detail"]
    finally:
        _cleanup()


async def test_rest_delete_not_found():
    _cleanup()
    try:
        # the token user must exist for auth to pass before the 404 check
        from app.database import SessionLocal as _SL

        _db = _SL()
        try:
            if not _db.query(User).filter(User.id == _UID).first():
                _db.add(User(id=_UID, phone="+77300000000"))
                _db.commit()
        finally:
            _db.close()
        resp = client.delete(f"/api/v1/accounts/999999?user_id={_UID}")
        assert resp.status_code == 404, resp.text
    finally:
        _cleanup()


async def test_rest_delete_cascades_adjustments():
    _cleanup()
    acc = _mk_account("DA接口审计")
    _mk_adjustment(acc.id)
    try:
        resp = client.delete(f"/api/v1/accounts/{acc.id}?user_id={_UID}")
        assert resp.status_code == 204, resp.text
        db = SessionLocal()
        try:
            assert db.query(BalanceAdjustment).filter(BalanceAdjustment.account_id == acc.id).count() == 0
        finally:
            db.close()
    finally:
        _cleanup()


async def test_delete_account_resume_unresolved_target_clarifies():
    """Mirror of the ledger case: resume round, non-cancel/non-confirm
    answer, unresolved target → the unconditional clarify below."""
    _cleanup()
    _mk_account("DA某个")
    try:
        r = await delete_account_node(_state(
            {"name": "DA不存在XYZ"}, text="嗯那个吧", asked_count=1))
        assert "未找到账户" in r["reply"], r
        r = await delete_account_node(_state({}, text="随便说点什么", asked_count=1))
        assert "要删除哪个账户" in (r.get("pending_interrupt_reason") or ""), r
        assert r["asked_count"] == 2
    finally:
        _cleanup()
