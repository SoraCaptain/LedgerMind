"""Report ledger targeting — 「账本 日币」/「用港币统计 日币账本」。

Regression (chat 763→764): 「用港币统计一下九月底到十月初 账本 日币 的开销」
produced an active-ledger (港币日常) report displayed in JPY — report intents
had no ledger targeting and the display currency absorbed the ledger mention.
target_ledger now selects the aggregation ledger (a READ, never a switch);
display_currency converts from the TARGET ledger's currency.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture), mirroring test_report_insights.py.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.graphs.nodes.reports import report_period_node, report_summary_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_WINDOW = ("2026-09-20", "2026-10-10")


def _seed_target_ledger() -> tuple[int, int, int]:
    """(jpy_ledger_id, active_ledger_id, account_id) — a JPY ledger with one
    1000-JPY expense inside the window, plus an account on the active ledger."""
    db = SessionLocal()
    try:
        active_id = db.get(User, TEST_USER_ID).last_ledger_id
        jpy = Ledger(owner_id=TEST_USER_ID, name="日币TL", currency="JPY")
        db.add(jpy)
        db.flush()
        acc_jpy = Account(user_id=TEST_USER_ID, name="TL日元钱包", type="cash",
                          default_currency="JPY")
        acc_hkd = Account(user_id=TEST_USER_ID, name="TL港币钱包", type="cash",
                          default_currency="HKD")
        db.add_all([acc_jpy, acc_hkd])
        db.flush()
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=jpy.id, account_id=acc_jpy.id,
            original_amount=Decimal("1000"), currency="JPY",
            base_amount=Decimal("1000"), base_currency="JPY",
            title="TL日元支出", txn_date=datetime(2026, 10, 1),
        ))
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc_hkd.id,
            original_amount=Decimal("10"), currency="HKD",
            base_amount=Decimal("10"), base_currency="HKD",
            title="TL港币支出", txn_date=datetime(2026, 10, 1),
        ))
        db.commit()
        db.refresh(jpy)
        return jpy.id, active_id, acc_jpy.id
    finally:
        db.close()


def _cleanup(jpy_ledger_id: int):
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.title.in_(("TL日元支出", "TL港币支出"))
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.name.in_(("TL日元钱包", "TL港币钱包"))
        ).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.id == jpy_ledger_id).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _state(data: dict) -> dict:
    db = SessionLocal()
    try:
        user = db.get(User, TEST_USER_ID)
        active = db.get(Ledger, user.last_ledger_id)
        return {
            "text": "报告", "user_id": TEST_USER_ID,
            "current_ledger_id": active.id,
            "current_ledger_currency": active.currency,
            "current_ledger_name": active.name,
            "preliminary_data": data,
        }
    finally:
        db.close()


def _custom(**extra) -> dict:
    return {"type": "custom", "start_date": _WINDOW[0], "end_date": _WINDOW[1], **extra}


async def test_report_targets_named_ledger_without_switching():
    jpy_id, active_id, _acc = _seed_target_ledger()
    try:
        reply = (await report_period_node(_state(_custom(target_ledger="日币TL"))))["reply"]
        # aggregates the JPY ledger, not the active one; title names the ledger
        assert "（日币TL 账本）" in reply
        assert "1,000.00 JPY" in reply
        assert "TL港币支出" not in reply  # active-ledger row must not leak in
        # a targeted report is a read — active ledger unchanged
        db = SessionLocal()
        try:
            assert db.get(User, TEST_USER_ID).last_ledger_id == active_id
        finally:
            db.close()
    finally:
        _cleanup(jpy_id)


async def test_currency_alias_resolves_unique_ledger():
    """「日元」(alias) names the unique JPY ledger even when its name is 日币TL."""
    jpy_id, _active, _acc = _seed_target_ledger()
    try:
        reply = (await report_period_node(_state(_custom(target_ledger="日元"))))["reply"]
        assert "（日币TL 账本）" in reply and "1,000.00 JPY" in reply
    finally:
        _cleanup(jpy_id)


async def test_target_ledger_with_display_currency(monkeypatch):
    """The incident case: JPY ledger aggregated, displayed in HKD."""
    monkeypatch.setattr(
        "app.agent.graphs.nodes.reports.get_rate",
        lambda src, dst: 0.0496 if (src, dst) == ("JPY", "HKD") else None,
    )
    jpy_id, _active, _acc = _seed_target_ledger()
    try:
        reply = (await report_period_node(_state(
            _custom(target_ledger="日币TL", display_currency="HKD")
        )))["reply"]
        assert "1 JPY ≈ 0.0496 HKD" in reply
        assert "49.60 HKD" in reply  # 1000 JPY × 0.0496
    finally:
        _cleanup(jpy_id)


async def test_unknown_target_lists_available_ledgers():
    jpy_id, _active, _acc = _seed_target_ledger()
    try:
        reply = (await report_period_node(_state(_custom(target_ledger="不存在账本"))))["reply"]
        assert "不存在账本" in reply
        assert "日币TL(JPY)" in reply
    finally:
        _cleanup(jpy_id)


async def test_target_equal_to_current_has_no_scope_note():
    db = SessionLocal()
    try:
        active = db.get(Ledger, db.get(User, TEST_USER_ID).last_ledger_id)
        name = active.name
    finally:
        db.close()
    reply = (await report_summary_node(_state(
        {"period": "month", "target_ledger": name}
    )))["reply"]
    assert "账本）" not in reply  # same ledger — no scope annotation


async def test_summary_node_targets_ledger():
    jpy_id, _active, _acc = _seed_target_ledger()
    try:
        reply = (await report_summary_node(_state(
            {"period": "all", "target_ledger": "日币TL"}
        )))["reply"]
        assert "（日币TL 账本）" in reply
        assert "1,000.00 JPY" in reply
    finally:
        _cleanup(jpy_id)


async def test_ambiguous_currency_alias_lists_ledgers():
    """Two same-currency ledgers: 「日元」 can't pick one — actionable error."""
    db = SessionLocal()
    try:
        a = Ledger(owner_id=TEST_USER_ID, name="日币TL甲", currency="JPY")
        b = Ledger(owner_id=TEST_USER_ID, name="日币TL乙", currency="JPY")
        db.add_all([a, b])
        db.commit()
        db.refresh(a); db.refresh(b)
    finally:
        db.close()
    try:
        reply = (await report_period_node(_state(_custom(target_ledger="日元"))))["reply"]
        assert "两本JPY账本" in reply
        assert "日币TL甲" in reply and "日币TL乙" in reply
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.name.in_(("日币TL甲", "日币TL乙"))).delete(
                synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def test_zero_ledger_user_with_target_still_asks():
    """A user with NO ledgers gets the friendly ask even when target_ledger
    is filled — there is nothing to resolve against."""
    from app.models.user import User as UserModel
    db = SessionLocal()
    try:
        phantom = UserModel(phone="+TL0000", name="TL无账本用户")
        db.add(phantom)
        db.commit()
        db.refresh(phantom)
        uid = phantom.id
    finally:
        db.close()
    try:
        reply = (await report_period_node({
            "preliminary_data": _custom(target_ledger="日币"),
            "user_id": uid, "current_ledger_id": None,
            "current_ledger_currency": None,
        }))["reply"]
        assert "没有活跃账本" in reply
    finally:
        db = SessionLocal()
        try:
            db.query(UserModel).filter(UserModel.id == uid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
