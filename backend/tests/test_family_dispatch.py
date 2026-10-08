"""Family dispatch — the second-level call behind the coarse front-door labels.

P3: the router picks among 11 intents; manage (13 members) and budget
(3 members) resolve to a member intent + thin slots in one focused call.
The graph/routing layer only ever sees member intents, so nodes, runtime,
and the frontend are untouched.
"""

import pytest

pytestmark = pytest.mark.asyncio


class _FakeLLM:
    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _state(**overrides) -> dict:
    base = {
        "text": "删除支付宝账户", "user_id": 1, "current_ledger_id": 1,
        "current_ledger_name": "日常", "current_ledger_currency": "HKD",
        "conversation_history": [],
    }
    base.update(overrides)
    return base


def _patch_dispatch_llm(monkeypatch, payload: str, capture: dict | None = None):
    class _CaptureLLM:
        async def ainvoke(self, messages):
            if capture is not None:
                capture["system"] = messages[0]["content"]

            class _Resp:
                content = payload

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.extractors.get_text_llm",
        lambda temperature=0.0: _CaptureLLM(),
    )


async def test_manage_dispatch_resolves_member(monkeypatch):
    from app.agent.graphs import classifier

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM('{"intent": "manage", "confidence": 0.95, "data": {}}'),
    )
    _patch_dispatch_llm(
        monkeypatch, '{"intent": "delete_account", "data": {"name": "支付宝"}}')
    out = await classifier.intent_classifier_node(_state())
    assert out["intent"] == "delete_account"
    assert out["preliminary_data"] == {"name": "支付宝"}


async def test_manage_dispatch_prompt_lists_members_unnumbered(monkeypatch):
    capture: dict = {}
    _patch_dispatch_llm(
        monkeypatch, '{"intent": "adjust_balance", "data": {}}', capture)
    from app.agent.graphs.extractors import dispatch_family
    await dispatch_family("manage", _state(text="支付宝余额加300"))

    system = capture["system"]
    for member in ("switch_ledger", "delete_ledger", "adjust_balance",
                   "query_accounts", "exchange_rate_query"):
        assert member in system
    # thin templates are embedded WITHOUT their historical number prefix —
    # sentinels are manage-family members' own prefixes (19=delete_account,
    # 20=query_accounts, 24=adjust_balance)
    assert "\n19 " not in system and "\n20 " not in system and "\n24 " not in system
    assert '"account"' in system and '"mode"' in system
    assert "delete_account（删支付账户）≠ delete_ledger（删整本账本）" in system


async def test_budget_dispatch_sanitizes_period(monkeypatch):
    from app.agent.graphs import classifier

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM('{"intent": "budget", "confidence": 0.95, "data": {}}'),
    )
    _patch_dispatch_llm(
        monkeypatch, '{"intent": "budget_set", "data": {"period": "202509", "total_limit": 8000}}')
    out = await classifier.intent_classifier_node(_state(text="9月预算8000"))
    assert out["intent"] == "budget_set"
    from datetime import date
    past = "202609" if date.today().month > 9 else "202509"
    assert out["preliminary_data"]["period"] == past


async def test_dispatch_garbage_falls_back_to_help(monkeypatch):
    _patch_dispatch_llm(monkeypatch, "not json at all")
    from app.agent.graphs.extractors import dispatch_family
    assert await dispatch_family("manage", _state()) == {"intent": "help", "data": {}}


async def test_member_intent_bypasses_dispatch(monkeypatch):
    """Canned member payloads (test seam) must not trigger a second call."""
    from app.agent.graphs import classifier

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(
            '{"intent": "create_account", "confidence": 0.9, '
            '"data": {"name": "汇丰", "currency": "HKD"}}'),
    )

    async def _boom(*a, **kw):
        raise AssertionError("member intents must not dispatch")

    monkeypatch.setattr("app.agent.graphs.classifier.dispatch_family", _boom)
    out = await classifier.intent_classifier_node(_state(text="新建账户 汇丰银行 HKD"))
    assert out["intent"] == "create_account"
    assert out["preliminary_data"]["name"] == "汇丰"


def test_front_door_prompt_has_no_thin_templates():
    from app.agent.graphs.classifier import INTENT_PROMPT
    for label in ("record_transaction", "query_transactions", "report_summary",
                  "report_period", "analysis", "update_or_delete_transaction",
                  "parse_receipt", "parse_statement", "budget", "manage", "help"):
        assert label in INTENT_PROMPT, f"front door missing {label}"
    # thin slot templates live in the dispatchers now, not the front door
    assert "target_name" not in INTENT_PROMPT
    assert "off_book" not in INTENT_PROMPT
    assert "total_limit" not in INTENT_PROMPT and "per_category_limits" not in INTENT_PROMPT
