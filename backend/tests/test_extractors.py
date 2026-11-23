"""Unit tests for per-intent slot extractors + deterministic date rules."""

from datetime import date, timedelta

import pytest

from app.agent.graphs.extractors import (
    _resolve_dotted_date,
    _resolve_period_fields,
    _resolve_single_date,
    extract_slots,
    period_is_vague,
    resolve_ref_date,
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

    def test_month_day_bare_suffix(self):
        # 号/日 optional: 「8月15那笔」is a day on both the record and the ref path
        assert _resolve_single_date("8月15午饭", TODAY) == date(2026, 8, 15)
        assert _resolve_single_date("12月25聚餐", TODAY) == date(2025, 12, 25)
        assert _resolve_single_date("2024年8月15那笔", TODAY) == date(2024, 8, 15)
        # a money unit / another digit after the day is an amount, not a date
        assert _resolve_single_date("8月15块那笔", TODAY) is None
        assert _resolve_single_date("8月15刀那笔", TODAY) is None
        assert _resolve_single_date("8月1500那笔", TODAY) is None
        assert _resolve_single_date("8月15元", TODAY) is None

    def test_month_day_future_wraps_to_last_year(self):
        assert _resolve_single_date("12月25号聚餐", TODAY) == date(2025, 12, 25)

    def test_year_pinned_month_day(self):
        # 去年/前年/明年 with a month-day must not fall into the current-year
        # bucket (regression: 去年6月1号 used to resolve to this year's 6月1日)
        assert _resolve_single_date("去年6月1号午饭花了50", TODAY) == date(2025, 6, 1)
        assert _resolve_single_date("前年8月15日聚餐", TODAY) == date(2024, 8, 15)
        assert _resolve_single_date("大前年8月15日聚餐", TODAY) == date(2023, 8, 15)
        assert _resolve_single_date("明年3月1号交押金", TODAY) == date(2027, 3, 1)
        assert _resolve_single_date("后年3月1号交押金", TODAY) == date(2028, 3, 1)
        # explicit 4-digit year wins; 今年 (even a future date) is respected
        assert _resolve_single_date("2025年6月1号买机票", TODAY) == date(2025, 6, 1)
        assert _resolve_single_date("今年12月1号聚餐", TODAY) == date(2026, 12, 1)
        # same date text a year apart: last-year past date stays last-year
        assert _resolve_single_date("去年12月25号聚餐", TODAY) == date(2025, 12, 25)

    def test_this_month_day(self):
        assert _resolve_single_date("本月2号交房租", TODAY) == date(2026, 10, 2)

    def test_no_match(self):
        assert _resolve_single_date("午饭45块", TODAY) is None


class TestDottedDates:
    """点分/斜杠日期（10.10、10/10、2026.10.10）——年份语义同裸月日。"""

    def test_dotted_past(self):
        assert _resolve_dotted_date("9.20 午餐 30", TODAY) == date(2026, 9, 20)

    def test_dotted_future_is_last_year(self):
        assert _resolve_dotted_date("10.10 午餐 30", TODAY) == date(2025, 10, 10)

    def test_dotted_explicit_year(self):
        assert _resolve_dotted_date("2025.10.10 午餐", TODAY) == date(2025, 10, 10)

    def test_slash_date(self):
        assert _resolve_dotted_date("10/10 午餐30", TODAY) == date(2025, 10, 10)

    def test_relative_year_prefix(self):
        assert _resolve_dotted_date("去年9.20午餐30", TODAY) == date(2025, 9, 20)
        assert _resolve_dotted_date("前年9.20聚餐", TODAY) == date(2024, 9, 20)
        assert _resolve_dotted_date("去年10.10聚餐", TODAY) == date(2025, 10, 10)
        # 今年 pins even a future date — no last-year shift
        assert _resolve_dotted_date("今年10.10聚餐", TODAY) == date(2026, 10, 10)
        assert _resolve_dotted_date("明年1.5交押金", TODAY) == date(2027, 1, 5)

    def test_explicit_year_word_hybrid(self):
        assert _resolve_dotted_date("2025年9.20的午餐", TODAY) == date(2025, 9, 20)

    def test_amount_consumed_token_is_money(self):
        # LLM 已把 10.10 抽成金额 → 是钱不是日期（打车10.10 = 10块1）
        assert _resolve_dotted_date("打车 10.10", TODAY, amount=10.1) is None

    def test_money_suffix_or_prefix_is_not_date(self):
        assert _resolve_dotted_date("10.10元买水", TODAY) is None
        assert _resolve_dotted_date("打了9.9折", TODAY) is None
        assert _resolve_dotted_date("花了¥10.5", TODAY) is None
        assert _resolve_dotted_date("10.10刀的午餐", TODAY) is None

    def test_invalid_day_falls_through(self):
        assert _resolve_dotted_date("4.31记一笔", TODAY) is None

    def test_later_token_after_blocked_one(self):
        assert _resolve_dotted_date("9.9折优惠，9.20聚餐", TODAY) == date(2026, 9, 20)

    def test_record_sanitize_sets_date(self):
        data = {"amount": 30}
        sanitize_date_fields("record_transaction", "记10.10的午餐30块", data)
        t = date.today()  # sanitize uses the real clock, not TODAY
        expected = date(t.year, 10, 10) if date(t.year, 10, 10) <= t else date(t.year - 1, 10, 10)
        assert data["date"] == expected.isoformat()

    def test_record_sanitize_keeps_amount_reading(self):
        data = {"amount": 10.1}
        sanitize_date_fields("record_transaction", "打车 10.10", data)
        assert "date" not in data

    def test_period_single_day(self):
        assert _resolve_period_fields("10.10的支出报表", TODAY) == {
            "type": "custom", "start_date": "2025-10-10", "end_date": "2025-10-10"}

    def test_period_rel_year_single_day(self):
        assert _resolve_period_fields("去年9.20的支出", TODAY) == {
            "type": "custom", "start_date": "2025-09-20", "end_date": "2025-09-20"}

    def test_period_dotted_range_left_to_llm(self):
        # two dotted tokens = a range — the rule must not collapse it to the first day
        assert _resolve_period_fields("10.10-10.20的支出", TODAY) == {}


class TestRefDate:
    """original_ref 日期信号（AA_REPAY_DESIGN §3.5）：the day named in a
    refund's reference — ISO + the single-date rules + dotted/slash."""

    def test_month_day_with_amount_noise(self):
        assert resolve_ref_date("8月15号100块那笔", TODAY) == date(2026, 8, 15)
        assert resolve_ref_date("8月15那笔", TODAY) == date(2026, 8, 15)
        assert resolve_ref_date("8月15块那笔", TODAY) is None  # money, not a day
        # a bare future 12月25号 already happened → last year's (record-rule logic)
        assert resolve_ref_date("12月25号那笔", TODAY) == date(2025, 12, 25)

    def test_iso(self):
        assert resolve_ref_date("2024-08-15 那笔", TODAY) == date(2024, 8, 15)
        assert resolve_ref_date("2024-8-5那笔", TODAY) == date(2024, 8, 5)
        # an impossible day is no signal — neither a crash nor a wrong day
        assert resolve_ref_date("2026-13-45那笔", TODAY) is None

    def test_relative_days(self):
        assert resolve_ref_date("昨天那笔", TODAY) == date(2026, 10, 7)
        assert resolve_ref_date("前天午饭", TODAY) == date(2026, 10, 6)

    def test_dotted_and_slash(self):
        assert resolve_ref_date("8.15那笔", TODAY) == date(2026, 8, 15)
        assert resolve_ref_date("8/15 那笔", TODAY) == date(2026, 8, 15)
        assert resolve_ref_date("去年9.20那单", TODAY) == date(2025, 9, 20)

    def test_short_hyphen_is_not_a_date(self):
        # 「10-10」 reads as a range / arithmetic; only the full ISO form uses
        # hyphens (a 7-11 merchant must never become July 11)
        assert resolve_ref_date("10-10那笔", TODAY) is None
        assert resolve_ref_date("7-11便利店那笔", TODAY) is None

    def test_amount_token_is_money(self):
        assert resolve_ref_date("8.15那笔", TODAY, amount=8.15) is None
        assert resolve_ref_date("100.5那笔", TODAY) is None

    def test_no_date(self):
        assert resolve_ref_date("亚马逊那笔", TODAY) is None
        assert resolve_ref_date("", TODAY) is None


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

    def test_range_to_now(self):
        # 反问文案自己建议的答案格式，必须能确定性解析
        assert _resolve_period_fields("8月20日到今天", TODAY) == {
            "type": "custom", "start_date": "2026-08-20", "end_date": "2026-10-08"}
        assert _resolve_period_fields("9月1日至今", TODAY) == {
            "type": "custom", "start_date": "2026-09-01", "end_date": "2026-10-08"}
        assert _resolve_period_fields("从12月20日到今天", TODAY) == {
            "type": "custom", "start_date": "2025-12-20", "end_date": "2026-10-08"}

    def test_explicit_date_range(self):
        assert _resolve_period_fields("8月20日到9月5日的开销", TODAY) == {
            "type": "custom", "start_date": "2026-08-20", "end_date": "2026-09-05"}

    def test_no_match(self):
        assert _resolve_period_fields("随便看看", TODAY) == {}

    def test_next_month(self):
        nm = (TODAY.replace(day=28) + timedelta(days=5)).replace(day=1)
        assert _resolve_period_fields("下个月预算", TODAY) == {
            "type": "monthly", "period": nm.strftime("%Y%m")}

    def test_duration_months(self):
        assert _resolve_period_fields("近三个月花了多少", TODAY) == {
            "type": "custom", "start_date": "2026-08-01", "end_date": "2026-10-08"}
        assert _resolve_period_fields("最近6个月", TODAY) == {
            "type": "custom", "start_date": "2026-05-01", "end_date": "2026-10-08"}
        assert _resolve_period_fields("半年报告", TODAY) == {
            "type": "custom", "start_date": "2026-05-01", "end_date": "2026-10-08"}

    def test_duration_days_weeks(self):
        assert _resolve_period_fields("最近30天", TODAY) == {
            "type": "custom", "start_date": "2026-09-09", "end_date": "2026-10-08"}
        assert _resolve_period_fields("近两周", TODAY) == {
            "type": "custom", "start_date": "2026-09-25", "end_date": "2026-10-08"}

    def test_duration_does_not_swallow_calendar_forms(self):
        # 「12月」是日历月不是时长；「2025年」是年份不是窗口；「3天前」是时点
        assert _resolve_period_fields("12月账单", TODAY) == {"type": "monthly", "period": "202512"}
        assert _resolve_period_fields("2025年的报告", TODAY) == {"type": "annual", "period": "2025"}
        assert _resolve_period_fields("3天前的开销", TODAY) == {}
        assert _resolve_period_fields("两个月前的报告", TODAY) == {}

    def test_this_year(self):
        assert _resolve_period_fields("今年的报告", TODAY) == {"type": "annual", "period": "2026"}

    def test_xiangmu_qianqi_is_not_current(self):
        # 「项目前期」内含子串「目前」，必须不触发
        assert _resolve_period_fields("项目前期的开销", TODAY) == {}


class TestVaguePeriodWords:
    """裸「目前/最近」无具体范围 → 节点反问；带任何具体 token 则不反问。"""

    def test_vague(self):
        assert period_is_vague("目前花了多少")
        assert period_is_vague("最近的报告")
        assert period_is_vague("最近收支怎么样")

    def test_concrete_ranges_do_not_ask(self):
        assert not period_is_vague("近三个月花了多少")
        assert not period_is_vague("最近30天")
        assert not period_is_vague("最近三周")
        assert not period_is_vague("本月汇总")
        assert not period_is_vague("目前这个月")

    def test_xiangmu_qianqi_is_not_vague(self):
        assert not period_is_vague("项目前期的开销")


class TestLeakedSlotSanitization:
    """Router leaks fat-intent slots against instructions — deterministic rules
    must correct them without burning an extractor call."""

    def test_sanitize_report_period_leak(self):
        data = {"period": "202509", "type": None}  # wrong year + missing type
        sanitize_date_fields("report_period", "9月账单", data)
        past = "202609" if date.today().month > 9 else "202509"
        assert data == {"period": past, "type": "monthly"}

    def test_sanitize_report_summary_duration(self):
        data = {"period": "month"}
        sanitize_date_fields("report_summary", "近三个月花了多少", data)
        assert data["period"] == "3m"
        data = {"period": "3m"}
        sanitize_date_fields("report_summary", "最近三个月", data)
        assert data["period"] == "3m"
        data = {}
        sanitize_date_fields("report_summary", "近一个月花销", data)
        assert data["period"] == "month"
        data = {}
        sanitize_date_fields("report_summary", "近一天", data)
        assert data["period"] == "today"
        data = {}
        sanitize_date_fields("report_summary", "最近一年", data)
        assert data["period"] == "year"

    def test_sanitize_budget_period(self):
        data = {"period": "202509"}
        sanitize_budget_period("9月的预算执行情况", data)
        past = "202609" if date.today().month > 9 else "202509"
        assert data["period"] == past
        data2 = {}
        sanitize_budget_period("下个月预算8000", data2)
        nm = ((date.today().replace(day=28) + timedelta(days=5)).replace(day=1)).strftime("%Y%m")
        assert data2["period"] == nm

    def test_sanitize_budget_period_skips_annual(self):
        # 今年/去年 → annual "2026"，写进 YYYYMM 字段就是脏行
        data = {"period": "202610"}
        sanitize_budget_period("今年的预算", data)
        assert data["period"] == "202610"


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


class TestScheduledAnchorRules:
    """Deterministic 每月N号/每周X anchors — rule output overrides the LLM."""

    def test_monthly_day_in_long_month(self):
        from app.agent.graphs.extractors import _apply_date_rules
        data = {}
        # the 15th is still ahead this month → anchors this month
        _apply_date_rules("scheduled_txn", "每月15号自动记3500房租", data, date(2026, 10, 8))
        assert data["start_date"] == "2026-10-15"

    def test_monthly_day_passed_goes_next_month(self):
        from app.agent.graphs.extractors import _apply_date_rules
        data = {}
        _apply_date_rules("scheduled_txn", "每月7号自动记一笔", data, date(2026, 10, 8))
        assert data["start_date"] == "2026-11-07"

    def test_monthly_31_in_short_month_keeps_day_31(self):
        # October has 30... 31 days; use November: anchor must be 12-31,
        # NOT clamped to a wrong day inside a 30-day month
        from app.agent.graphs.extractors import _apply_date_rules
        data = {}
        _apply_date_rules("scheduled_txn", "每月31号自动记一笔", data, date(2026, 11, 8))
        assert data["start_date"] == "2026-12-31"

    def test_monthly_30_in_february_march_anchor(self):
        from app.agent.graphs.extractors import _apply_date_rules
        data = {}
        _apply_date_rules("scheduled_txn", "每个月30号交房租", data, date(2026, 2, 10))
        assert data["start_date"] == "2026-03-30"

    def test_weekly_day_strictly_after_today(self):
        from app.agent.graphs.extractors import _apply_date_rules
        data = {}
        # TODAY (2026-10-08) IS a Thursday — anchor goes to next Thursday
        _apply_date_rules("scheduled_txn", "每周四定时记50地铁", data, TODAY)
        assert data["start_date"] == "2026-10-15"
        data = {}
        _apply_date_rules("scheduled_txn", "每周三定时记50地铁", data, TODAY)
        assert data["start_date"] == "2026-10-14"

    def test_no_day_mentioned_no_rule(self):
        data = {}
        sanitize_date_fields("scheduled_txn", "每月自动记3500房租", data)
        assert "start_date" not in data
