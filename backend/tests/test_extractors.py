"""Unit tests for per-intent slot extractors + deterministic date rules."""

from datetime import date, timedelta

import pytest

from app.agent.graphs.extractors import (
    _resolve_period_fields,
    _resolve_single_date,
    extract_slots,
    sanitize_budget_period,
    sanitize_date_fields,
)

TODAY = date(2026, 10, 8)  # Thursday


class TestSingleDateRules:
    def test_today(self):
        assert _resolve_single_date("今天午饭50", TODAY) == date(2026, 10, 8)

    def test_yesterday_daybefore(self):
        assert _resolve_single_date("昨天打车28", TODAY) == date(2026, 10, 7)
        assert _resolve_single_date("前天午饭花了50", TODAY) == date(2026, 10, 6)
        assert _resolve_single_date("大前天买菜", TODAY) == date(2026, 10, 5)

    def test_n_days_ago(self):
        assert _resolve_single_date("5天前的一笔", TODAY) == date(2026, 10, 3)

    def test_last_week_weekday(self):
        # last Monday = 2026-09-28; Friday = +4
        assert _resolve_single_date("上周五吃饭", TODAY) == date(2026, 10, 2)
        assert _resolve_single_date("上周日聚餐", TODAY) == date(2026, 10, 4)

    def test_week_before_last(self):
        # that Monday = 2026-09-21; Wednesday = +2
        assert _resolve_single_date("上上周三", TODAY) == date(2026, 9, 23)

    def test_month_day_past(self):
        assert _resolve_single_date("8月3号买机票", TODAY) == date(2026, 8, 3)

    def test_month_day_future_wraps_to_last_year(self):
        assert _resolve_single_date("12月25号聚餐", TODAY) == date(2025, 12, 25)

    def test_this_month_day(self):
        assert _resolve_single_date("本月2号交房租", TODAY) == date(2026, 10, 2)

    def test_no_match(self):
        assert _resolve_single_date("午饭45块", TODAY) is None


class TestPeriodRules:
    def test_last_year(self):
        assert _resolve_period_fields("去年的报告", TODAY) == {"type": "annual", "period": "2025"}

    def test_explicit_year(self):
        assert _resolve_period_fields("2025年的报告", TODAY) == {"type": "annual", "period": "2025"}

    def test_last_week_range(self):
        assert _resolve_period_fields("上周的报告", TODAY) == {
            "type": "custom", "start_date": "2026-09-28", "end_date": "2026-10-04"}

    def test_last_month(self):
        assert _resolve_period_fields("上个月的报告", TODAY) == {"type": "monthly", "period": "202609"}

    def test_bare_month_past(self):
        assert _resolve_period_fields("9月账单", TODAY) == {"type": "monthly", "period": "202609"}

    def test_bare_month_future_is_last_year(self):
        assert _resolve_period_fields("11月汇总", TODAY) == {"type": "monthly", "period": "202511"}

    def test_explicit_date_range(self):
        assert _resolve_period_fields("8月20日到9月5日的开销", TODAY) == {
            "type": "custom", "start_date": "2026-08-20", "end_date": "2026-09-05"}

    def test_no_match(self):
        assert _resolve_period_fields("随便看看", TODAY) == {}

    def test_next_month(self):
        nm = (TODAY.replace(day=28) + timedelta(days=5)).replace(day=1)
        assert _resolve_period_fields("下个月预算", TODAY) == {
            "type": "monthly", "period": nm.strftime("%Y%m")}


class TestLeakedSlotSanitization:
    """Router leaks fat-intent slots against instructions — deterministic rules
    must correct them without burning an extractor call."""

    def test_sanitize_report_period_leak(self):
        data = {"period": "202509", "type": None}  # wrong year + missing type
        sanitize_date_fields("report_period", "9月账单", data)
        past = "202609" if date.today().month > 9 else "202509"
        assert data == {"period": past, "type": "monthly"}

    def test_sanitize_budget_period(self):
        data = {"period": "202509"}
        sanitize_budget_period("9月的预算执行情况", data)
        past = "202609" if date.today().month > 9 else "202509"
        assert data["period"] == past
        data2 = {}
        sanitize_budget_period("下个月预算8000", data2)
        nm = ((date.today().replace(day=28) + timedelta(days=5)).replace(day=1)).strftime("%Y%m")
        assert data2["period"] == nm


class _FakeLLM:
    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


@pytest.fixture
def patch_extractor_llm(monkeypatch):
    def _patch(payload: str):
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(payload),
        )
    return _patch


async def test_leaked_data_sanitized_not_extracted(monkeypatch):
    """Router leaks fat-intent slots against instructions — the leak is kept
    (no second call) but deterministic period rules correct it."""
    from app.agent.graphs import classifier

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(
            '{"intent":"report_period","confidence":0.9,'
            '"data":{"period":"202509","type":null}}'),
    )

    async def _boom(*a, **kw):
        raise AssertionError("leaked router data must skip the extractor")

    monkeypatch.setattr("app.agent.graphs.classifier.extract_slots", _boom)
    out = await classifier.intent_classifier_node({
        "text": "上个月的报告", "user_id": 1, "current_ledger_id": 1,
        "current_ledger_name": "日常", "current_ledger_currency": "HKD",
        "conversation_history": []})
    last = date.today().replace(day=1) - timedelta(days=1)
    assert out["preliminary_data"]["period"] == last.strftime("%Y%m")
    assert out["preliminary_data"]["type"] == "monthly"


class TestInvalidUserDates:
    """Hand-typo dates must fall through to no-match, never raise."""

    def test_month_31_in_30_day_month(self):
        # April has 30 days
        assert _resolve_single_date("本月31号交房租", date(2026, 4, 15)) is None

    def test_april_31(self):
        assert _resolve_single_date("4月31日记一笔", TODAY) is None

    def test_feb_29_non_leap(self):
        assert _resolve_single_date("2月29日聚餐", TODAY) is None  # 2026 not leap

    def test_range_with_invalid_day(self):
        assert _resolve_period_fields("2月30日到3月5日的开销", TODAY) == {}

    def test_leap_feb29_range_no_crash(self):
        # start is Feb 29; shifting back hits non-leap 2027 → give up, no raise
        assert _resolve_period_fields("2月29日到3月5日的开销", date(2028, 1, 15)) == {}


class TestCrossYearAndExplicitYear:
    def test_range_crossing_year_end_monotonic(self):
        # spoken in Oct 2026 → most-recent-past window: 2025-12-20..2026-01-10
        assert _resolve_period_fields("12月20日到1月10日", TODAY) == {
            "type": "custom", "start_date": "2025-12-20", "end_date": "2026-01-10"}

    def test_explicit_year_month_not_recent_past(self):
        assert _resolve_period_fields("2025年9月的报告", TODAY) == {
            "type": "monthly", "period": "202509"}

    def test_explicit_year_range_keeps_range(self):
        assert _resolve_period_fields("2025年8月20日到9月5日的开销", TODAY) == {
            "type": "custom", "start_date": "2025-08-20", "end_date": "2025-09-05"}

    def test_last_year_with_month_is_monthly(self):
        assert _resolve_period_fields("去年9月的账单", TODAY) == {
            "type": "monthly", "period": "202509"}

    def test_bare_last_year_is_annual(self):
        assert _resolve_period_fields("去年的报告", TODAY) == {
            "type": "annual", "period": "2025"}


async def test_extract_slots_rule_overrides_llm_date(patch_extractor_llm):
    patch_extractor_llm('{"type":"expense","amount":50,"date":null}')
    state = {"text": "前天午饭花了50", "user_id": 1, "current_ledger_id": 1,
             "current_ledger_name": "日常", "current_ledger_currency": "HKD",
             "conversation_history": []}
    data = await extract_slots("record_transaction", state)
    assert data["date"] == (date.today() - timedelta(days=2)).isoformat()


async def test_extract_slots_period_rules_applied(patch_extractor_llm):
    patch_extractor_llm('{"period":null,"type":"monthly","start_date":null,"end_date":null}')
    state = {"text": "上个月的报告", "conversation_history": []}
    data = await extract_slots("report_period", state)
    last = date.today().replace(day=1) - timedelta(days=1)
    assert data["period"] == last.strftime("%Y%m")
    assert data["type"] == "monthly"


class TestRouterExtractorSeam:
    """classifier_node must skip the extractor when the router payload
    already carries data (unit-test seam), and call it otherwise."""

    async def test_router_data_skips_extractor(self, monkeypatch):
        from app.agent.graphs import classifier

        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _FakeLLM(
                '{"intent":"query_transactions","confidence":0.9,"data":{"limit":5}}'),
        )

        def _boom(*a, **kw):
            raise AssertionError("extractor must not run when router returned data")

        monkeypatch.setattr("app.agent.graphs.classifier.extract_slots", _boom)
        out = await classifier.intent_classifier_node({
            "text": "最近5笔", "user_id": 1, "current_ledger_id": 1,
            "current_ledger_name": "日常", "current_ledger_currency": "HKD",
            "conversation_history": []})
        assert out["preliminary_data"] == {"limit": 5}

    async def test_empty_data_calls_extractor(self, monkeypatch):
        from app.agent.graphs import classifier

        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _FakeLLM(
                '{"intent":"query_transactions","confidence":0.9,"data":{}}'),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM('{"limit":10,"type":null,"category":"","target_ledger":""}'),
        )
        out = await classifier.intent_classifier_node({
            "text": "最近的消费", "user_id": 1, "current_ledger_id": 1,
            "current_ledger_name": "日常", "current_ledger_currency": "HKD",
            "conversation_history": []})
        assert out["intent"] == "query_transactions"
        assert out["preliminary_data"]["limit"] == 10
