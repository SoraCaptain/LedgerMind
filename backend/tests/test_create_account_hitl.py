"""create_account HITL: missing name/currency must be asked; no silent currency default.

NOTE: accounts are created/asserted via SessionLocal() (engine-bound, durable
commits) instead of the `db` fixture — handler nodes open their own
engine-bound sessions whose close() rolls back the fixture's savepoint-only
transaction on the shared StaticPool connection, which would wipe
fixture-created rows mid-test.
"""

import json

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import create_account_node
from app.database import SessionLocal
from app.models.account import Account


# ── Helpers ──────────────────────────────────────────────────────────────────

def _find_acc(name: str, user_id: int = 1) -> Account | None:
    """Fresh read of an account (detached copy of current durable state)."""
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.user_id == user_id, Account.name == name).first()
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


# Node-level tests use this uid so they never pollute user 1's account list
# (test_update_account.py::test_build_entity_context asserts on its display cap).
_NODE_UID = 88921


@pytest.fixture(autouse=True)
def _cleanup_node_accounts():
    yield
    db = SessionLocal()
    try:
        db.query(Account).filter(Account.user_id == _NODE_UID).delete()
        db.commit()
    finally:
        db.close()


# ── Fake LLM helpers (pattern from tests/test_update_account.py) ─────────────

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


# ── E2E: runtime plumbing (pending question + hitl_data merge) ───────────────

async def test_e2e_create_account_asks_currency_then_merges_answer(monkeypatch):
    """chat「新建账户 招商银行」(no currency) → asks currency; chat「CNY」 →
    account created with the name preserved from the saved HITL state."""
    from app.agent.runtime import agent_runtime
    from app.models.ledger import Ledger

    _patch_llm_seq(monkeypatch, [
        json.dumps({"intent": "create_account", "confidence": 0.9,
                    "data": {"name": "招商银行", "type": "bank", "currency": ""},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
        json.dumps({"intent": "create_account", "confidence": 0.9,
                    "data": {"currency": "CNY"},
                    "detected_currency": None, "currency_mismatch": False}, ensure_ascii=False),
    ])
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = 88920
    agent_runtime._pending.pop(str(uid), None)
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=uid, name="CAHitlLedger", currency="HKD"))
        db.commit()
    finally:
        db.close()

    try:
        r1 = await agent_runtime.chat(text="新建账户 招商银行", user_id=uid)
        assert r1.get("pending") is True, r1
        assert "货币" in r1["reply"], r1
        assert _find_acc("招商银行", uid) is None

        r2 = await agent_runtime.chat(text="CNY", user_id=uid)
        assert "已创建" in r2["reply"], r2
        acc = _find_acc("招商银行", uid)
        assert acc is not None
        assert acc.default_currency == "CNY"
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == uid).delete()
            db.query(Ledger).filter(Ledger.owner_id == uid).delete()
            db.commit()
        finally:
            db.close()
        agent_runtime._pending.pop(str(uid), None)


# ── Node-level tests ─────────────────────────────────────────────────────────

async def test_missing_currency_asks_and_creates_nothing():
    name = "CAHitlNoCur"
    result = await create_account_node(_state({"name": name, "type": "bank"}, user_id=_NODE_UID))
    assert result["pending_interrupt_reason"]
    assert "货币" in result["pending_interrupt_reason"]
    assert result["intent"] == "create_account"
    assert result["asked_count"] == 1
    assert _find_acc(name, _NODE_UID) is None


async def test_missing_name_asks():
    result = await create_account_node(_state({"currency": "CNY"}, user_id=_NODE_UID))
    assert result["pending_interrupt_reason"]
    assert "名称" in result["pending_interrupt_reason"]
    assert result["asked_count"] == 1


async def test_missing_name_and_currency_asks_both():
    result = await create_account_node(_state({}, user_id=_NODE_UID))
    assert "名字" in result["pending_interrupt_reason"]
    assert "货币" in result["pending_interrupt_reason"]


async def test_invalid_currency_asks_again_and_creates_nothing():
    result = await create_account_node(_state({"name": "CAHitlBadCur", "currency": "YUAN"}, user_id=_NODE_UID))
    assert result["pending_interrupt_reason"]
    assert "货币" in result["pending_interrupt_reason"]
    assert _find_acc("CAHitlBadCur", _NODE_UID) is None


async def test_currency_alias_gangbi_creates_hkd():
    name = "CAHitlAliasHKD"
    result = await create_account_node(_state({"name": name, "currency": "港币"}, user_id=_NODE_UID))
    assert "已创建" in result["reply"]
    assert "HKD" in result["reply"]
    acc = _find_acc(name, _NODE_UID)
    assert acc is not None
    assert acc.default_currency == "HKD"


async def test_explicit_cny_creates():
    name = "CAHitlCny"
    result = await create_account_node(_state({"name": name, "type": "bank", "currency": "CNY"}, user_id=_NODE_UID))
    assert "已创建" in result["reply"]
    acc = _find_acc(name, _NODE_UID)
    assert acc is not None
    assert acc.default_currency == "CNY"


async def test_resume_merges_hitl_data_with_fresh_currency():
    """Regression: the classifier overwrites preliminary_data on resume — the
    node must merge the saved hitl_data (name/type) with the fresh answer."""
    name = "CAHitlMerge"
    result = await create_account_node(_state(
        {"currency": "CNY"},
        hitl_data={"name": name, "type": "bank"},
        user_id=_NODE_UID,
    ))
    assert "已创建" in result["reply"]
    acc = _find_acc(name, _NODE_UID)
    assert acc is not None
    assert acc.default_currency == "CNY"


async def test_safety_valve_gives_up_after_too_many_asks():
    result = await create_account_node(_state({"name": "CAHitlGiveUp"}, asked_count=4, user_id=_NODE_UID))
    assert "pending_interrupt_reason" not in result
    assert "3位货币码" in result["reply"]
    assert _find_acc("CAHitlGiveUp", _NODE_UID) is None


async def test_duplicate_name_friendly_reply():
    name = "CAHitlDup"
    r1 = await create_account_node(_state({"name": name, "currency": "CNY"}, user_id=_NODE_UID))
    assert "已创建" in r1["reply"]
    r2 = await create_account_node(_state({"name": name, "currency": "CNY"}, user_id=_NODE_UID))
    assert "已存在" in r2["reply"]
