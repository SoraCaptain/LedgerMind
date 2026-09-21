"""switch_ledger intent — ledger resolution + tool_node routing.

NOTE: ledgers are created/asserted via SessionLocal() (engine-bound, durable
commits) instead of the `db` fixture — handler nodes open their own
engine-bound sessions, same pattern as tests/test_update_account.py.
"""

from app.agent.graphs.ledger_graph import _resolve_ledger, tool_node
from app.database import SessionLocal
from app.models.ledger import Ledger
from app.models.user import User

# asyncio_mode = "auto" (pyproject) — no module-level asyncio mark needed,
# it would warn on the sync _resolve_ledger unit tests below.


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


# ── _resolve_ledger (pure) ───────────────────────────────────────────────────

LEDGERS = [
    {"id": 1, "name": "日常", "currency": "HKD"},
    {"id": 2, "name": "日本旅行", "currency": "JPY"},
    {"id": 3, "name": "日本购物", "currency": "JPY"},
]


def test_resolve_ledger_exact_name_strips_whitespace():
    tgt, reason = _resolve_ledger(LEDGERS, " 日常 ", None)
    assert reason == "exact"
    assert tgt["id"] == 1


def test_resolve_ledger_currency_is_case_insensitive():
    tgt, reason = _resolve_ledger(LEDGERS, None, " hkd ")
    assert reason == "currency"
    assert tgt["id"] == 1


def test_resolve_ledger_ambiguous_currency_rejected():
    tgt, reason = _resolve_ledger(LEDGERS, None, "JPY")
    assert tgt is None
    assert reason == "ambiguous"


def test_resolve_ledger_fuzzy_unique_contains_match():
    tgt, reason = _resolve_ledger(LEDGERS, "旅行", None)
    assert reason == "fuzzy"
    assert tgt["id"] == 2


def test_resolve_ledger_fuzzy_ambiguous_rejected():
    tgt, reason = _resolve_ledger(LEDGERS, "日本", None)
    assert tgt is None
    assert reason == "ambiguous"


def test_resolve_ledger_no_target_and_not_found():
    assert _resolve_ledger(LEDGERS, None, None) == (None, "no_target")
    assert _resolve_ledger(LEDGERS, " ", "") == (None, "no_target")
    tgt, reason = _resolve_ledger(LEDGERS, "不存在", None)
    assert tgt is None
    assert reason == "not_found"


# ── tool_node routing ────────────────────────────────────────────────────────


async def test_switch_ledger_not_found_lists_available():
    result = await tool_node(_state({"target_name": "不存在XYZ"}, intent="switch_ledger"))
    assert "未找到" in result["reply"]
    assert "TestLedger" in result["reply"]  # lists available ledgers


async def test_switch_ledger_null_targets_prompt_not_crash():
    """Regression: target_currency=None used to raise AttributeError on .upper()."""
    result = await tool_node(
        _state({"target_name": None, "target_currency": None}, intent="switch_ledger")
    )
    assert "请告诉我要切换到哪个账本" in result["reply"]


async def test_switch_ledger_empty_target_lists_available():
    result = await tool_node(_state({}, intent="switch_ledger"))
    assert "请告诉我要切换到哪个账本" in result["reply"]
    assert "TestLedger" in result["reply"]


# ── durable isolation: fresh user with two ledgers ───────────────────────────

UID = 88921


def _seed_user_ledgers():
    db = SessionLocal()
    try:
        if db.get(User, UID) is None:
            db.add(User(id=UID, phone=f"+{UID}", name="SWLUser", base_currency="CNY"))
        db.add_all([
            Ledger(owner_id=UID, name="SWL日常", currency="HKD"),
            Ledger(owner_id=UID, name="SWL旅行", currency="JPY"),
        ])
        db.commit()
    finally:
        db.close()


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Ledger).filter(Ledger.owner_id == UID).delete()
        db.query(User).filter(User.id == UID).delete()
        db.commit()
    finally:
        db.close()


async def test_switch_ledger_fuzzy_currency_and_ambiguous():
    _seed_user_ledgers()
    try:
        # Fuzzy: 「SWL日」 only contains-matches 「SWL日常」
        r = await tool_node(_state({"target_name": "SWL日"}, user_id=UID, intent="switch_ledger"))
        assert "已切换到 [SWL日常] (HKD)" in r["reply"]
        assert r["current_ledger_id"] is not None

        # Ambiguous: 「SWL」 matches both ledgers
        r2 = await tool_node(_state({"target_name": "SWL"}, user_id=UID, intent="switch_ledger"))
        assert "匹配到多个" in r2["reply"]
        assert "SWL日常" in r2["reply"] and "SWL旅行" in r2["reply"]

        # Currency match, case-insensitive
        r3 = await tool_node(_state({"target_currency": "jpy"}, user_id=UID, intent="switch_ledger"))
        assert "已切换到 [SWL旅行] (JPY)" in r3["reply"]
    finally:
        _cleanup()
