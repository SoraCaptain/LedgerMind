"""Pending-answer gate — the dedicated resume-relevance call.

P2: the router prompt is out of the resume business; this gate decides
whether a message during a pending window answers the question. Answers
resume the interrupted flow at its own intent (thin merge here, fat merge
in the extractor); unrelated messages fall through to fresh classification
with answers_pending=False so merge points drop stale hitl_data.
"""

import pytest
from unittest.mock import patch

pytestmark = pytest.mark.asyncio


class _FakeLLM:
    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _patch_router(monkeypatch, payload: str):
    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )


def _base_state(**overrides) -> dict:
    base = {
        "text": "45", "user_id": 1, "current_ledger_id": 1,
        "current_ledger_name": "日常", "current_ledger_currency": "HKD",
        "conversation_history": [],
    }
    base.update(overrides)
    return base


async def test_refund_pick_id_bypass_beats_hostile_gate(monkeypatch):
    """The refund candidate-pick round answers with a bare #id — an option
    value the question itself offered. The gate can't see those options and
    may flip such answers to answers=false (temp=0 doesn't save it), after
    which the router's bare-#id rule reroutes the message to
    update_or_delete and an empty update reports ✅. The bypass must resume
    with ZERO LLM calls — even a hostile gate/router never runs."""
    from app.agent.graphs import classifier

    class _RaisingLLM:
        async def ainvoke(self, messages):
            raise AssertionError(
                "refund_pick #id answer must resume deterministically — no LLM call")

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _RaisingLLM(),
    )
    out = await classifier.intent_classifier_node(_base_state(
        text=" #279 ",
        intent="record_transaction",
        pending_question="退款对应哪笔支出？",
        pending_options=[{"label": "#279", "value": "#279"}],
        # on a real resume both keys hold the checkpoint's parked slots
        hitl_data={"type": "refund", "amount": 278.54, "user_choice": "refund_pick"},
        preliminary_data={"type": "refund", "amount": 278.54, "user_choice": "refund_pick"},
    ))
    assert out["intent"] == "record_transaction"
    assert out["intent_confidence"] == 1.0
    assert out["answers_pending"] is True
    # the checkpoint's slots ride through untouched — the record node
    # consumes the #id from state.text itself (original_ref)
    assert out["preliminary_data"]["user_choice"] == "refund_pick"


async def test_refund_pick_bypass_requires_hash_shape(monkeypatch):
    """The bypass is #id-shaped only: a bare "279" or prose keeps going
    through the gate (they may carry fresh info the extractor must see)."""
    from app.agent.graphs import classifier

    calls = []

    async def _extractor_spy(intent, state):
        calls.append(intent)
        return {"type": "refund", "amount": 279}

    monkeypatch.setattr("app.agent.graphs.classifier.extract_slots", _extractor_spy)
    _patch_router(monkeypatch, '{"answers": true, "data": {}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="279",
        intent="record_transaction",
        pending_question="退款对应哪笔支出？",
        hitl_data={"type": "refund", "user_choice": "refund_pick"},
    ))
    # the gate answered (true) and the fat-intent extractor ran — i.e. the
    # deterministic bypass did NOT fire on the hash-less number
    assert calls == ["record_transaction"]
    assert out["answers_pending"] is True
    assert out["intent"] == "record_transaction"


async def test_id_bypass_only_for_refund_pick(monkeypatch):
    """Other pending rounds with #id-looking answers (e.g. the generic
    amount question) still go through the gate — the bypass is scoped to
    the round whose question dictates a #id answer."""
    from app.agent.graphs import classifier

    _patch_router(monkeypatch,
        '{"answers": false, "intent": "query_transactions", "confidence": 0.9, "data": {"limit": 5}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="#279",
        intent="record_transaction",
        pending_question="这笔的金额是多少？",
        hitl_data={"type": "expense"},
    ))
    assert out["intent"] == "query_transactions"
    assert out["answers_pending"] is False


async def test_gate_prompt_lists_option_values():
    """The gate must see the option values the pending question offered —
    without them a bare "#279" is indistinguishable from a new txn id."""
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="record_transaction",
            pending_question="退款对应哪笔支出？",
            pending_options=[
                {"label": "#279", "value": "#279"},
                {"label": "#281", "value": "#281"},
            ],
            hitl_data={"type": "refund"},
        ))

    assert "快捷选项" in captured["system"]
    assert "#279、#281" in captured["system"]


async def test_gate_prompt_without_options_has_no_note():
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="record_transaction",
            pending_question="这笔的金额是多少？",
            hitl_data={"type": "expense"},
        ))

    assert "快捷选项" not in captured["system"]


async def test_gate_true_thin_merges_here(monkeypatch):
    """Thin pending intent: the gate itself outputs the merged data."""
    from app.agent.graphs import classifier

    _patch_router(monkeypatch,
        '{"answers": true, "intent": "create_account", '
        '"data": {"name": "招商银行", "type": "bank", "currency": "HKD"}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="港币",
        pending_question="账户「招商银行」使用哪种货币？回复3位货币码",
        hitl_data={"name": "招商银行", "type": "bank"},
    ))
    assert out["intent"] == "create_account"
    assert out["preliminary_data"]["currency"] == "HKD"
    assert out["preliminary_data"]["name"] == "招商银行"
    assert out["answers_pending"] is True


async def test_gate_true_fat_uses_extractor(monkeypatch):
    """Fat pending intent: gate data is ignored, the extractor merges."""
    from app.agent.graphs import classifier

    calls = []

    async def _extractor_spy(intent, state):
        calls.append(intent)
        return {"amount": 45, "type": "expense", "account": "支付宝"}

    monkeypatch.setattr("app.agent.graphs.classifier.extract_slots", _extractor_spy)
    _patch_router(monkeypatch, '{"answers": true, "data": {"garbage": True}}')
    out = await classifier.intent_classifier_node(_base_state(
        intent="record_transaction",
        pending_question="这笔的金额是多少？",
        hitl_data={"type": "expense", "account": "支付宝"},
    ))
    assert calls == ["record_transaction"]
    assert out["intent"] == "record_transaction"
    assert out["preliminary_data"] == {"amount": 45, "type": "expense", "account": "支付宝"}
    assert out["answers_pending"] is True


async def test_gate_false_routes_fresh(monkeypatch):
    """Unrelated message: router runs and answers_pending comes out False."""
    from app.agent.graphs import classifier

    _patch_router(monkeypatch,
        '{"answers": false, "intent": "report_summary", "confidence": 0.9, '
        '"data": {"period": "month"}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="先看看这个月花了多少",
        intent="record_transaction",
        pending_question="这笔的金额是多少？",
        hitl_data={"type": "expense"},
    ))
    assert out["intent"] == "report_summary"
    assert out["answers_pending"] is False
    assert out["preliminary_data"] == {"period": "month"}


async def test_gate_prompt_carries_thin_template():
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="create_account",
            pending_question="账户用哪种货币？",
            hitl_data={"name": "汇丰"},
        ))

    assert "是否是对该追问的直接回答" in captured["system"]
    assert "create_account" in captured["system"]
    # thin template line is embedded as the merge schema, single-braced —
    # a double-braced echo would leak {{}} into extracted data
    assert '"currency"' in captured["system"]
    assert "{{" not in captured["system"]


async def test_gate_prompt_fat_intent_has_no_template():
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="record_transaction",
            pending_question="金额多少？",
            hitl_data={},
        ))

    assert "无字段模板" in captured["system"]


async def test_gate_prompt_bounds_huge_import_payload():
    """A parked import_actions round carries the full statement + missing
    list (~54KB serialized) — the gate prompt must shrink it to samples and
    counts instead of paying ~18k tokens of prefill per prose reply."""
    from app.agent.graphs import classifier
    from app.agent.graphs.classifier import _pending_gate

    entry = {"type": "expense", "amount": "30.2", "currency": "HKD",
             "date": "2026-08-26T12:00:00", "merchant": "(无商户)",
             "title": "x", "notes": "导入对账补记", "ref": "42" * 10,
             "label": "八达通", "account_id": 3, "account_name": "八达通",
             "ledger_id": 2, "ledger_currency": "HKD", "line": "(无商户)"}
    parse_entry = {"date": "2026-08-31", "type": "expense", "amount": "8",
                   "currency": "CNY", "merchant": "饮料", "label": "招商银行(7211)",
                   "raw": {"ref": "x" * 40, "txn_dt": "2026-08-31T02:00:00",
                           "category": "餐饮", "ledger": None, "title": "饮料"},
                   "notes": ""}
    hitl = {"stage": "import_actions",
            "missing": [dict(entry) for _ in range(90)],
            "parse_result": {"entries": [dict(parse_entry) for _ in range(97)],
                             "excluded": [], "skipped_status": 3,
                             "bad_rows": 0, "truncated": False},
            "account_map": {"八达通": 3}, "fixes": [], "fills": []}

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="parse_statement",
            pending_question="…回复操作…",
            hitl_data=hitl,
        ))

    import json
    full = len(json.dumps(hitl, ensure_ascii=False, default=str))
    sys_prompt = captured["system"]
    assert full > 50_000                       # the payload really is huge
    assert len(sys_prompt) < 5_000             # …but the prompt stays small
    assert "import_actions" in sys_prompt      # stage survives
    assert "…共 90 项" in sys_prompt and "…共 97 项" in sys_prompt


async def test_gate_prompt_small_payload_untouched():
    """Thin-intent slots ride through byte-identical — the gate merges them
    into data, so shrinking must never touch values below the threshold."""
    from app.agent.graphs import classifier
    from app.agent.graphs.classifier import _pending_gate

    hitl = {"name": "招商银行", "type": "bank", "notes": "工资卡"}
    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="create_account",
            pending_question="账户「招商银行」使用哪种货币？",
            hitl_data=hitl,
        ))

    import json
    assert json.dumps(hitl, ensure_ascii=False) in captured["system"]
