"""P3-1 chat() split — helper contracts.

_build_saved_state / _reattach_suspended are the seams extracted from the
former 323-line chat() god method; these tests pin their contracts so the
three call sites (resume / no-ledger / fresh) can't drift apart silently.
Pure-unit — no DB, no graph.
"""

import time

from app.agent.runtime import SUSPEND_TTL_SEC, LedgerGraphRuntime, _TurnCtx
from app.agent.memory.memory_manager import MemoryManager


def _rt() -> LedgerGraphRuntime:
    return LedgerGraphRuntime()  # bare — helpers never touch self.app


def _ctx():
    mem = MemoryManager("user:1")
    mem.add_user_message("记一笔午餐 30")
    return _TurnCtx(text="记一笔午餐 30", user_id=1, uid="1", sender=None,
                    mem=mem, persist=lambda *a, **k: None, ids={})


def test_build_saved_state_base_wins_context_result_wins_fresh_bits():
    base = {
        "text": "stale",  # ctx.text must win, not the base's
        "current_ledger_id": 7, "current_ledger_currency": "HKD",
        "current_ledger_name": "日常", "has_any_ledger": True,
        "habit_context": "h", "profile_context": "p",
        "image_path": "/tmp/r.jpg", "file_path": "/tmp/s.pdf",
        "tz_offset": 8,
    }
    result = {"intent": "record_transaction",
              "preliminary_data": {"amount": 30}, "asked_count": 2}
    state = _rt()._build_saved_state(_ctx(), result, base)

    assert state["text"] == "记一笔午餐 30"
    assert state["user_id"] == 1
    # freshly classified bits come from the graph result
    assert state["intent"] == "record_transaction"
    assert state["preliminary_data"] == {"amount": 30}
    assert state["asked_count"] == 3  # +1 every park, asked_count drives HITL menus
    # context bits come from the round's base, untouched by the result
    assert state["current_ledger_id"] == 7
    assert state["current_ledger_currency"] == "HKD"
    assert state["current_ledger_name"] == "日常"
    assert state["has_any_ledger"] is True
    assert state["habit_context"] == "h"
    assert state["image_path"] == "/tmp/r.jpg"
    assert state["file_path"] == "/tmp/s.pdf"
    assert state["tz_offset"] == 8
    assert state["conversation_history"][-1]["content"] == "记一笔午餐 30"


def test_build_saved_state_defaults_when_base_lacks_keys():
    # a minimal checkpoint (e.g. correction-window state {}) must still
    # produce a parkable dict — no KeyError, has_any_ledger defaults False
    state = _rt()._build_saved_state(_ctx(), {}, {})
    assert state["intent"] is None
    assert state["preliminary_data"] == {}
    assert state["asked_count"] == 1
    assert state["has_any_ledger"] is False
    assert state["image_path"] is None


def test_reattach_suspended_restores_into_pending_with_note():
    rt = _rt()
    rt._suspended["1"] = {"state": {"stage": "chunk"}, "step": "parse_statement",
                          "question": "继续吗？", "ts": time.monotonic(),
                          "desc": "2026-09 块（2/3）"}
    note = rt._reattach_suspended("1")

    assert note.startswith("\n\n✅ 已回到对账（2026-09 块（2/3））")
    assert "1" not in rt._suspended
    pending = rt._pending["1"]
    assert pending["state"] == {"stage": "chunk"}
    assert pending["step"] == "parse_statement"
    assert pending["question"] == "继续吗？"


def test_reattach_suspended_expired_park_reports_recovery_no_rearm():
    rt = _rt()
    rt._suspended["1"] = {"state": {"stage": "chunk"}, "step": "parse_statement",
                          "question": "继续吗？",
                          "ts": time.monotonic() - SUSPEND_TTL_SEC - 1,
                          "desc": "旧块"}
    note = rt._reattach_suspended("1")

    assert note.startswith("\n\n⏸️ 之前挂起的对账已超时")
    assert "1" not in rt._suspended
    assert "1" not in rt._pending  # expired park must not hijack the slot


def test_reattach_suspended_nothing_parked_is_silent():
    rt = _rt()
    assert rt._reattach_suspended("1") == ""
    assert "1" not in rt._pending
