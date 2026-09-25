"""Conversational entity resolution + update_account intent tests.

NOTE: accounts are created/asserted via SessionLocal() (engine-bound, durable
commits) instead of the `db` fixture — handler nodes open their own
engine-bound sessions whose close() rolls back the fixture's savepoint-only
transaction on the shared StaticPool connection, which would wipe
fixture-created rows mid-test.
"""

import json

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import (
    _build_entity_context,
    _resolve_account,
    update_account_node,
)
from app.database import SessionLocal
from app.models.account import Account, AccountType


def _mk_acc(name: str, type_: AccountType = AccountType.bank, currency: str = "HKD", user_id: int = 1) -> int:
    """Create an account durably; return its id."""
    db = SessionLocal()
    try:
        acc = Account(user_id=user_id, name=name, type=type_, default_currency=currency)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _get_acc(account_id: int) -> Account:
    """Fresh read of an account (detached copy of current durable state)."""
    db = SessionLocal()
    try:
        acc = db.get(Account, account_id)
        if acc is not None:
            db.refresh(acc)
            db.expunge(acc)
        return acc
    finally:
        db.close()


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


# ── Fake LLM helpers (pattern from tests/test_agent.py) ──────────────────────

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
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _SeqLLM(payloads),
    )


# ── E2E (defined first so it runs on a fresh DB; cleans up its names) ────────

async def test_e2e_create_then_update_account(monkeypatch):
    """chat: create_ledger → create_account(招商银行/HKD) → update_account(currency CNY)."""
    from app.agent.runtime import agent_runtime
    from app.models.ledger import Ledger

    _patch_llm_seq(monkeypatch, [
        json.dumps({"intent": "create_ledger", "confidence": 0.9,
                    "data": {"name": "日常", "currency": "HKD"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        json.dumps({"intent": "create_account", "confidence": 0.9,
                    "data": {"name": "招商银行", "type": "bank", "currency": "HKD"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        json.dumps({"intent": "update_account", "confidence": 0.9,
                    "data": {"name": "招商银行", "updates": {"currency": "CNY"}},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
    ])
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88901
    agent_runtime._pending.pop(str(uid), None)

    try:
        r0 = await agent_runtime.chat(text="创建账本 日常 HKD", user_id=uid)
        assert "已创建" in r0["reply"]

        r1 = await agent_runtime.chat(text="新建账户 招商银行 类型银行 港币", user_id=uid)
        assert "已创建" in r1["reply"], r1

        r2 = await agent_runtime.chat(text="把招商银行的默认货币改成CNY", user_id=uid)
        assert "✅ 已更新" in r2["reply"], r2
        assert "HKD→CNY" in r2["reply"]

        acc = next(a for a in _all_accounts() if a.name == "招商银行")
        assert acc.default_currency == "CNY"
    finally:
        # Free up the shared names so node-level tests get a clean slate
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.name == "招商银行").delete()
            db.query(Ledger).filter(Ledger.owner_id == uid).delete()
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)


def _all_accounts() -> list[Account]:
    db = SessionLocal()
    try:
        accs = db.query(Account).all()
        for a in accs:
            db.expunge(a)
        return accs
    finally:
        db.close()


# ── Node-level tests ─────────────────────────────────────────────────────────

async def test_update_account_exact_match():
    acc_id = _mk_acc("UAExactBank", currency="HKD")
    result = await update_account_node(_state({"name": "UAExactBank", "updates": {"currency": "CNY"}}))
    assert "✅" in result["reply"]
    assert "HKD→CNY" in result["reply"]
    assert _get_acc(acc_id).default_currency == "CNY"


async def test_update_account_fuzzy_unique():
    """Query '招商' resolves the single contains-match 招商银行."""
    acc_id = _mk_acc("招商银行", currency="HKD")

    db = SessionLocal()
    try:
        resolver_acc, reason = _resolve_account(db, "招商", 1)
        assert reason == "fuzzy"
        assert resolver_acc.id == acc_id
    finally:
        db.close()

    result = await update_account_node(_state({"name": "招商", "updates": {"currency": "JPY"}}))
    assert "✅" in result["reply"]
    assert "招商银行" in result["reply"]
    assert "HKD→JPY" in result["reply"]
    assert _get_acc(acc_id).default_currency == "JPY"


async def test_update_account_not_found_lists_accounts():
    _mk_acc("UAListed1", currency="HKD")
    result = await update_account_node(_state({"name": "不存在的账户XYZ", "updates": {"currency": "CNY"}}))
    assert "未找到" in result["reply"]
    assert "UAListed1" in result["reply"]  # lists existing accounts


async def test_update_account_ambiguous_lists_candidates():
    _mk_acc("招行UAB一", currency="HKD")
    _mk_acc("招行UAB二", currency="HKD")
    result = await update_account_node(_state({"name": "招行UAB", "updates": {"currency": "CNY"}}))
    assert "匹配到多个" in result["reply"]
    assert "招行UAB一" in result["reply"]
    assert "招行UAB二" in result["reply"]

    db = SessionLocal()
    try:
        _, reason = _resolve_account(db, "招行UAB", 1)
        assert reason == "ambiguous"
    finally:
        db.close()


async def test_update_account_invalid_type_no_partial_commit():
    acc_id = _mk_acc("UABadType", currency="HKD")
    result = await update_account_node(
        _state({"name": "UABadType", "updates": {"currency": "CNY", "type": "bogus_type"}})
    )
    assert "无效" in result["reply"]
    # Currency must NOT have been committed alongside the rejected type
    assert _get_acc(acc_id).default_currency == "HKD"


async def test_update_account_rename_collision_rejected():
    acc_id = _mk_acc("UARenameA", currency="HKD")
    _mk_acc("UARenameB", currency="HKD")
    result = await update_account_node(
        _state({"name": "UARenameA", "updates": {"name": "UARenameB"}})
    )
    assert "已存在" in result["reply"]
    assert _get_acc(acc_id).name == "UARenameA"


async def test_update_account_rename_persists():
    """Regression: a successful rename must be written to the DB (previously the
    reply claimed success but account.name was never assigned)."""
    acc_id = _mk_acc("UARenamePersistA", currency="HKD")
    result = await update_account_node(
        _state({"name": "UARenamePersistA", "updates": {"name": "UARenamePersistB"}})
    )
    assert "✅" in result["reply"]
    assert "UARenamePersistA→UARenamePersistB" in result["reply"]
    assert _get_acc(acc_id).name == "UARenamePersistB"


async def test_update_account_unknown_key_ignored_and_mentioned():
    acc_id = _mk_acc("UAUnknownKey", currency="HKD")
    result = await update_account_node(
        _state({"name": "UAUnknownKey", "updates": {"currency": "CNY", "fav_color": "red"}})
    )
    assert "✅" in result["reply"]
    assert "fav_color" in result["reply"]  # mentioned as ignored
    assert _get_acc(acc_id).default_currency == "CNY"


async def test_update_account_missing_name_or_updates():
    r1 = await update_account_node(_state({"name": "", "updates": {"currency": "CNY"}}))
    assert "哪个账户" in r1["reply"]
    r2 = await update_account_node(_state({"name": "SomeAcc", "updates": {}}))
    assert "哪个" in r2["reply"]


async def test_build_entity_context():
    """Cap behavior. Counts use user-1-only rows to match the user-filtered
    query inside _build_entity_context (order-independent across files)."""
    db = SessionLocal()
    try:
        base = db.query(Account).filter(Account.user_id == 1).count()
    finally:
        db.close()
    for i in range(45):
        _mk_acc(f"ctx_acc_{i:02d}", currency="HKD")
    db = SessionLocal()
    try:
        total = db.query(Account).filter(Account.user_id == 1).count()
    finally:
        db.close()
    assert total == base + 45

    try:
        ctx = _build_entity_context(user_id=1, current_ledger_id=1, current_ledger_name="TestLedger")

        assert "ctx_acc_00" in ctx              # includes account names…
        assert "ctx_acc_00(bank/HKD)" in ctx    # …with type+currency
        assert "TestLedger(CNY,当前)" in ctx     # active ledger marked
        assert f"…还有{total - 40}个" in ctx     # capped at 40
        assert "ctx_acc_42" not in ctx          # beyond the cap
    finally:
        # Don't leave user 1's list past the display cap for later tests
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.name.like("ctx_acc_%")).delete()
            db.commit()
        finally:
            db.close()


# ── user scoping + create_ledger seeding/shadowing ───────────────────────────

async def test_resolve_account_scoped_by_user():
    """user 1 cannot resolve user 2's account even with an exact name match."""
    acc_id = _mk_acc("UAScopeSecret", currency="HKD", user_id=2)
    db = SessionLocal()
    try:
        acc, reason = _resolve_account(db, "UAScopeSecret", 1)
        assert acc is None
        assert reason == "not_found"
        acc2, reason2 = _resolve_account(db, "UAScopeSecret", 2)
        assert reason2 == "exact"
        assert acc2.id == acc_id
    finally:
        db.close()


async def test_build_entity_context_scoped_to_user():
    """Fresh uids: each user sees only their own accounts (deterministic —
    user 1 accumulates accounts from earlier tests, which could hit the
    15-item display cap)."""
    uid_a, uid_b = 88911, 88912
    _mk_acc("UACtxUser1Only", currency="HKD", user_id=uid_a)
    _mk_acc("UACtxUser2Only", currency="HKD", user_id=uid_b)

    try:
        ctx1 = _build_entity_context(user_id=uid_a, current_ledger_id=None, current_ledger_name=None)
        ctx2 = _build_entity_context(user_id=uid_b, current_ledger_id=None, current_ledger_name=None)

        assert "UACtxUser1Only" in ctx1
        assert "UACtxUser2Only" not in ctx1
        assert "UACtxUser2Only" in ctx2
        assert "UACtxUser1Only" not in ctx2
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(
                Account.user_id.in_([uid_a, uid_b]),
                Account.name.in_(["UACtxUser1Only", "UACtxUser2Only"]),
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def test_first_ledger_seeds_default_accounts(monkeypatch):
    """First ledger creation seeds 支付宝/微信/现金 for a user with no accounts."""
    from app.agent.runtime import agent_runtime
    from app.models.ledger import Ledger

    _patch_llm_seq(monkeypatch, [
        json.dumps({"intent": "create_ledger", "confidence": 0.9,
                    "data": {"name": "新账本A", "currency": "HKD"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
    ])
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88902
    agent_runtime._pending.pop(str(uid), None)
    try:
        r = await agent_runtime.chat(text="创建账本 新账本A HKD", user_id=uid)
        assert "已创建" in r["reply"]
        assert "新账本A" in r["reply"]  # shadowing regression: reply names the LEDGER

        names = {a.name for a in _all_accounts() if a.user_id == uid}
        assert {"支付宝", "微信", "现金"} <= names
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == uid).delete()
            db.query(Ledger).filter(Ledger.owner_id == uid).delete()
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)


async def test_create_ledger_reply_contains_ledger_name():
    """Regression: category loop must not shadow the ledger name in the reply."""
    from app.agent.graphs.ledger_graph import create_ledger_node
    from app.models.ledger import Ledger

    try:
        r = await create_ledger_node(_state({"name": "影分身账本", "currency": "HKD"}))
        assert "已创建" in r["reply"]
        assert "影分身账本" in r["reply"]
        assert "current_ledger_name" not in r or r["current_ledger_name"] == "影分身账本"
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == 1, Ledger.name == "影分身账本").delete()
            db.commit()
        finally:
            db.close()


# ── typo-tolerant resolution (自贡强基金 → 自贡强积金 case) ───────────────────

async def test_resolve_account_similar_typo_autopick():
    """A one-char typo (积→基) still resolves via the similarity tier."""
    acc_id = _mk_acc("UATypo强积金", currency="HKD")

    db = SessionLocal()
    try:
        acc, reason = _resolve_account(db, "UATypo强基金", 1)
        assert reason == "similar"
        assert acc is not None and acc.id == acc_id
    finally:
        db.close()

    result = await update_account_node(_state({"name": "UATypo强基金", "updates": {"name": "UATypo自供强积金"}}))
    assert "✅" in result["reply"]
    assert "UATypo强积金" in result["reply"]          # resolved old name echoed
    assert "最接近" in result["reply"]                # fuzzy pick is disclosed
    assert _get_acc(acc_id).name == "UATypo自供强积金"


async def test_resolve_account_similar_tied_no_autopick():
    """Two equally-similar accounts must NOT auto-pick; the not-found reply
    offers both as suggestions instead of a flat refusal."""
    _mk_acc("UASim银行一", currency="HKD")
    _mk_acc("UASim银行二", currency="HKD")

    db = SessionLocal()
    try:
        acc, reason = _resolve_account(db, "UASim银行三", 1)
        assert acc is None
        assert reason == "not_found"
    finally:
        db.close()

    result = await update_account_node(_state({"name": "UASim银行三", "updates": {"currency": "CNY"}}))
    assert "未找到" in result["reply"]
    assert "你是不是指" in result["reply"]
    assert "UASim银行一" in result["reply"] and "UASim银行二" in result["reply"]


async def test_update_account_not_found_searches_other_tables():
    """When no account matches, the search extends to ledgers and categories —
    the reference may point at a different entity type."""
    from app.models.category import Category, CategoryType
    from app.models.ledger import Ledger

    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=1, name="UAX账本金", currency="CNY"))
        db.add(Category(user_id=1, name="UAX基类", type=CategoryType.expense))
        db.commit()
    finally:
        db.close()

    try:
        result = await update_account_node(_state({"name": "UAX账本基", "updates": {"currency": "CNY"}}))
        assert "未找到账户" in result["reply"]
        assert "账本「UAX账本金」" in result["reply"]
        assert "分类「UAX基类」" in result["reply"]
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == 1, Ledger.name == "UAX账本金").delete()
            db.query(Category).filter(Category.user_id == 1, Category.name == "UAX基类").delete()
            db.commit()
        finally:
            db.close()
