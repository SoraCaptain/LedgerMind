"""P2a — mid-walk side requests must not lose the parked flow.

Today (pre-P2a) any side request during a live pending kills it: a plain
side reply leaves nothing re-armed, a side HITL overwrites the slot. The
runtime now parks (⏸️) / re-arms (⏳) / restores (✅) instead.

Runtime e2e — classifier LLM mocked with a two-call dispatcher (gate call
identified by the 追问应答判定模块 marker); side nodes run for real.
"""

import json

import pytest

import app.agent.graphs.classifier as clf_mod
from app.database import SessionLocal
from app.models.account import Account, AccountType

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_WALK_Q = "这份账单里有 4 个支付账户还没对上：…回复：序号=系统账户名…"
_WALK_STATE = {
    "text": "", "intent": "parse_statement", "user_id": TEST_USER_ID,
    "preliminary_data": {
        "stage": "account_map",
        "chunk_keys": ["2026-09", "2026-08", "2026-07"], "chunk_index": 0,
        "account_map": {}, "skipped_labels": [],
    },
    "asked_count": 1, "pending_question": _WALK_Q,
}


def _classifier_fake(payload: str, gate: str = '{"answers": false, "data": {}}'):
    """Gate calls (追问应答判定模块) return `gate`; the main intent call
    returns `payload` — the detour sequence by default."""
    class _LLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = (gate if "追问应答判定模块" in messages[0]["content"]
                           else payload)
            return _Resp()
    return lambda temperature=0.0: _LLM()


_QUERY = json.dumps({
    "intent": "query_accounts", "confidence": 0.95,
    "data": {"action": "list"}, "detected_currency": None, "currency_mismatch": False,
})
_MERGE = json.dumps({
    "intent": "merge_accounts", "confidence": 0.95,
    "data": {"source": "侧路源", "target": "侧路目标"},
    "detected_currency": None, "currency_mismatch": False,
})


def _mk_accounts():
    db = SessionLocal()
    try:
        src = Account(user_id=TEST_USER_ID, name="侧路源", type=AccountType.bank,
                      default_currency="CNY")
        tgt = Account(user_id=TEST_USER_ID, name="侧路目标", type=AccountType.bank,
                      default_currency="CNY")
        db.add_all([src, tgt])
        db.commit()
    finally:
        db.close()


def _cleanup():
    from app.agent.runtime import agent_runtime
    agent_runtime._pending.pop(str(TEST_USER_ID), None)
    agent_runtime._suspended.pop(str(TEST_USER_ID), None)
    agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
    db = SessionLocal()
    try:
        db.query(Account).filter(Account.user_id == TEST_USER_ID,
                                 Account.name.in_(["侧路源", "侧路目标"])).delete()
        db.commit()
    finally:
        db.close()


async def _rt():
    from app.agent.runtime import agent_runtime
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    return agent_runtime


async def test_one_shot_side_query_rearms_walk(monkeypatch):
    """A side query mid-walk gets answered AND the walk stays armed."""
    rt = await _rt()
    _cleanup()
    _mk_accounts()
    rt._set_pending(str(TEST_USER_ID), dict(_WALK_STATE), "parse_statement", _WALK_Q)
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(_QUERY))
    try:
        r = await rt.chat(text="先看下我有哪些账户", user_id=TEST_USER_ID)
        assert "侧路目标" in r["reply"]                       # query answered
        assert "⏳ 对账还在进行（2026-09 块（1/3））" in r["reply"]
        pend = rt._pending[str(TEST_USER_ID)]
        assert pend["question"] == _WALK_Q                    # walk re-armed
        assert str(TEST_USER_ID) not in rt._suspended         # nothing parked
    finally:
        _cleanup()


async def test_side_hitl_parks_then_restores(monkeypatch):
    """A side merge mid-walk: park (⏸️) → side confirm → execute → restore (✅)."""
    rt = await _rt()
    _cleanup()
    _mk_accounts()
    rt._set_pending(str(TEST_USER_ID), dict(_WALK_STATE), "parse_statement", _WALK_Q)

    class _MergeThenYes:
        """main call: merge intent first, then (after the side interrupt is
        answered) the gate says answers=true on the merge question — with
        the MERGED data the real gate contract produces (slots preserved)"""
        def __init__(self):
            self.round = 0
        async def ainvoke(self, messages):
            class _Resp:
                def __init__(self, content):
                    self.content = content
            if "追问应答判定模块" in messages[0]["content"]:
                # round 1: the walk question is NOT answered by the merge request
                # round 2: 「删除」 answers the MERGE question, data merged per contract
                return _Resp(
                    "{\"answers\": false, \"data\": {}}" if self.round == 0
                    else "{\"answers\": true, \"intent\": \"merge_accounts\", "
                    "\"data\": {\"source\": \"侧路源\", \"target\": \"侧路目标\"}}")
            self.round += 1
            return _Resp(_MERGE)

    fake = _MergeThenYes()
    monkeypatch.setattr(clf_mod, "get_text_llm", lambda temperature=0.0: fake)
    try:
        r1 = await rt.chat(text="把侧路源合并到侧路目标", user_id=TEST_USER_ID)
        assert "⏸️ 对账先挂起（2026-09 块（1/3））" in r1["reply"]
        assert "迁移完成后是否删除源账户" in r1["reply"]       # side question owns the turn
        assert rt._pending[str(TEST_USER_ID)]["step"] == "merge_accounts"
        assert str(TEST_USER_ID) in rt._suspended

        r2 = await rt.chat(text="删除", user_id=TEST_USER_ID)
        assert "已合并" in r2["reply"]
        assert "✅ 已回到对账（2026-09 块（1/3））" in r2["reply"]
        pend = rt._pending[str(TEST_USER_ID)]
        assert pend["question"] == _WALK_Q                    # walk restored
        assert str(TEST_USER_ID) not in rt._suspended
    finally:
        _cleanup()


async def test_suspended_expiry_reports_recovery(monkeypatch):
    import time as _time
    from app.agent.runtime import SUSPEND_TTL_SEC
    rt = await _rt()
    _cleanup()
    _mk_accounts()
    rt._set_pending(str(TEST_USER_ID), dict(_WALK_STATE), "parse_statement", _WALK_Q)
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(_MERGE))
    await rt.chat(text="把侧路源合并到侧路目标", user_id=TEST_USER_ID)   # park + side HITL
    rt._suspended[str(TEST_USER_ID)]["ts"] = _time.monotonic() - SUSPEND_TTL_SEC - 1
    # answer the side merge; the parked walk is past its suspend TTL
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(
        "{}", gate='{"answers": true, "intent": "merge_accounts", '
                   '"data": {"source": "侧路源", "target": "侧路目标"}}'))
    try:
        r = await rt.chat(text="确认", user_id=TEST_USER_ID)
        assert "已超时" in r["reply"] and "找回" in r["reply"]
        assert str(TEST_USER_ID) not in rt._suspended
    finally:
        _cleanup()


async def test_fresh_path_restore_after_side_pending_died(monkeypatch):
    """Side pending TTL-died while the walk stayed parked: the next fresh
    plain reply brings the walk back (the leak-plug the review demanded)."""
    rt = await _rt()
    _cleanup()
    _mk_accounts()
    rt._set_pending(str(TEST_USER_ID), dict(_WALK_STATE), "parse_statement", _WALK_Q)
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(_MERGE))
    await rt.chat(text="把侧路源合并到侧路目标", user_id=TEST_USER_ID)   # park + side HITL
    assert str(TEST_USER_ID) in rt._suspended

    rt._pending.pop(str(TEST_USER_ID), None)        # side pending dies (TTL)
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(_QUERY))
    try:
        r = await rt.chat(text="看下账户", user_id=TEST_USER_ID)   # fresh path
        assert "侧路目标" in r["reply"]
        assert "✅ 已回到对账（2026-09 块（1/3））" in r["reply"]
        assert rt._pending[str(TEST_USER_ID)]["question"] == _WALK_Q
    finally:
        _cleanup()


async def test_suspend_single_slot_keeps_first_park(monkeypatch):
    """A second side HITL while suspended keeps the FIRST park — the walk
    stays put; only the conversation-handoff pending changes."""
    rt = await _rt()
    _cleanup()
    _mk_accounts()
    rt._set_pending(str(TEST_USER_ID), dict(_WALK_STATE), "parse_statement", _WALK_Q)
    monkeypatch.setattr(clf_mod, "get_text_llm", _classifier_fake(_MERGE))
    await rt.chat(text="把侧路源合并到侧路目标", user_id=TEST_USER_ID)   # park
    first_park_ts = rt._suspended[str(TEST_USER_ID)]["ts"]

    try:
        r2 = await rt.chat(text="把侧路源合并到侧路目标", user_id=TEST_USER_ID)
        # side-2 owns the turn; the park is untouched
        assert rt._suspended[str(TEST_USER_ID)]["ts"] == first_park_ts
        assert rt._suspended[str(TEST_USER_ID)]["question"] == _WALK_Q
        assert rt._pending[str(TEST_USER_ID)]["step"] == "merge_accounts"
    finally:
        _cleanup()
