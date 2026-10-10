"""Phase 8 report insights — month-vs-baseline comparison + profile line.

Regression: the monthly report used to be bare numbers; it now compares each
category against its pre-report-month 90-day monthly average (deterministic
SQL — the report month never inflates its own baseline), flags ±10% changes,
and appends the L2 profile line when present. budget_advice carries the
profile line too.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture).
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.user import User
from app.models.user_profile import UserProfile

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_THIS_MONTH = datetime.utcnow().strftime("%Y%m")
_CAT_PREFIX = "洞察"


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID,
            Transaction.title.in_((
                "基线餐", "本月餐", "基线行", "本月行",
                "区间内上月", "区间内本月", "区间前", "区间后", "年内",
                "双月餐一", "双月餐二", "双月基", "折算餐", "摘要折算",
                "三月内", "三月前",
            )),
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name == "洞察账户"
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID,
            Category.name.in_(("洞察饮食", "洞察交通")),
        ).delete(synchronize_session=False)
        db.query(UserProfile).filter(UserProfile.user_id == TEST_USER_ID).delete(
            synchronize_session=False
        )
        db.commit()
    finally:
        db.close()


def _seed(txns: list[tuple[str, str, str, Decimal, datetime]]):
    """(category, title, account-independent amount, ...) — rows: (cat_name, title, amount, date)."""
    db = SessionLocal()
    try:
        ledger_id = db.get(User, TEST_USER_ID).last_ledger_id
        cats = {}
        for name in ("洞察饮食", "洞察交通"):
            c = Category(user_id=TEST_USER_ID, name=name, type="expense")
            db.add(c)
            cats[name] = c
        acct = Account(user_id=TEST_USER_ID, name="洞察账户", type="alipay",
                       default_currency="CNY", balance=Decimal("0"))
        db.add(acct)
        db.flush()
        for cat_name, title, amount, date in txns:
            db.add(Transaction(
                type="expense", user_id=TEST_USER_ID, ledger_id=ledger_id,
                category_id=cats[cat_name].id, account_id=acct.id,
                original_amount=amount, currency="CNY",
                base_amount=amount, base_currency="CNY",
                title=title, txn_date=date,
            ))
        db.commit()
    finally:
        db.close()


def _report_state(**extra) -> dict:
    from app.database import SessionLocal as _S

    db = _S()
    try:
        ledger = db.get(User, TEST_USER_ID).last_ledger_id
        currency = db.query(Account).filter(Account.user_id == TEST_USER_ID).first()
        return {
            "preliminary_data": {"period": _THIS_MONTH, "type": "monthly"},
            "user_id": TEST_USER_ID,
            "current_ledger_id": ledger,
            "current_ledger_currency": currency.default_currency if currency else "CNY",
            **extra,
        }
    finally:
        db.close()


async def test_report_flags_over_baseline_and_includes_profile():
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = []
    # 饮食 baseline: 3 prior months × 1400
    for back in (1, 2, 3):
        d = (month_start - timedelta(days=15 * back))
        rows.append(("洞察饮食", "基线餐", Decimal("1400"), d))
    # this month: 饮食 1850 (+32%), 交通 320 vs avg 500 (-36%)
    rows.append(("洞察饮食", "本月餐", Decimal("1850"), now - timedelta(days=1)))
    rows.append(("洞察交通", "基线行", Decimal("500"), month_start - timedelta(days=20)))
    rows.append(("洞察交通", "基线行", Decimal("500"), month_start - timedelta(days=50)))
    rows.append(("洞察交通", "基线行", Decimal("500"), month_start - timedelta(days=80)))
    rows.append(("洞察交通", "本月行", Decimal("320"), now - timedelta(days=1)))
    _seed(rows)

    db = SessionLocal()
    try:
        db.add(UserProfile(user_id=TEST_USER_ID, summary="月均饮食约1400。",
                           updated_at=datetime.utcnow()))
        db.commit()
    finally:
        db.close()

    try:
        result = await report_period_node(_report_state(profile_context="月均饮食约1400。"))
        reply = result["reply"]
        assert "↑ 高于月均" in reply
        assert "↓ 低于月均" in reply
        assert "🔍 洞察：洞察交通比平时月均低 36%" in reply  # largest |change| wins
        assert "👤 平时画像：月均饮食约1400。" in reply
    finally:
        _cleanup()


async def test_report_without_baseline_or_profile_stays_plain():
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    now = datetime.utcnow()
    _seed([("洞察饮食", "本月餐", Decimal("100"), now - timedelta(days=1))])

    try:
        result = await report_period_node(_report_state())  # no profile_context
        reply = result["reply"]
        assert "↑" not in reply and "↓" not in reply
        assert "🔍 洞察" not in reply          # no baseline at all
        assert "👤 平时画像" not in reply       # no profile
        assert "洞察饮食: 100.00" in reply      # plain breakdown still there
    finally:
        _cleanup()


async def test_budget_advice_includes_profile(monkeypatch):
    from app.agent.graphs.nodes.reports import budget_node

    _cleanup()

    class _FakeSplitTool:
        def invoke(self, payload):
            return '{"recommended": {"饮食": 3000}}'

    monkeypatch.setattr(
        "app.agent.graphs.nodes.reports.recommend_category_split_tool", _FakeSplitTool()
    )
    try:
        result = await budget_node({
            "intent": "budget_advice",
            "preliminary_data": {"total_limit": 5000},
            "user_id": TEST_USER_ID,
            "current_ledger_id": 1,
            "current_ledger_currency": "CNY",
            "profile_context": "房租每月8000固定。",
        })
        assert "👤 你的画像：房租每月8000固定。" in result["reply"]
    finally:
        _cleanup()


async def test_classifier_prompt_carries_period_routing_hints(monkeypatch):
    """Summary(3)/period(4) boundary must stay in the router; the period
    expressiveness (monthly/annual/custom, display currency) lives in the
    report_period extractor now."""
    from app.agent.graphs import classifier
    from app.agent.graphs.extractors import _REPORT_PERIOD, _REPORT_SUMMARY

    captured: dict = {}

    class _FakeLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = ('{"intent": "help", "confidence": 0.9, "data": {}, '
                           '"detected_currency": null, "currency_mismatch": false}')

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(),
    )

    await classifier.intent_classifier_node({
        "text": "上个月的报告", "user_id": TEST_USER_ID,
        "current_ledger_id": 1, "current_ledger_name": "T",
        "current_ledger_currency": "CNY", "conversation_history": [],
    })

    # Router: the 3/4 boundary — 「上个月的报告」 used to be free-guessed
    system = captured["system"]
    assert "当前时段汇总" in system
    assert "过去或特定时段的报告" in system
    assert "「9月账单」是本意图不是对账" in system
    # Extractor: monthly/annual/custom must stay expressible — 「九月底到十月初」
    # used to collapse into a single YYYYMM and silently produce a one-month report
    assert "monthly" in _REPORT_PERIOD and "annual" in _REPORT_PERIOD and "custom" in _REPORT_PERIOD
    assert "start_date" in _REPORT_PERIOD and "end_date" in _REPORT_PERIOD
    assert "月初≈当月10日" in _REPORT_PERIOD
    # target-currency stats must be expressible too (「用日元统计…」)
    assert "display_currency" in _REPORT_PERIOD and "display_currency" in _REPORT_SUMMARY
    assert "换成X币看" in _REPORT_SUMMARY


async def test_report_period_display_currency_converts(monkeypatch):
    """display_currency ≠ ledger currency → all amounts scaled by the live
    rate, labels switched, rate stated in the title."""
    from app.agent.graphs.nodes.reports import report_period_node

    monkeypatch.setattr(
        "app.agent.graphs.nodes.reports.get_rate",
        lambda frm, to: 20.0 if (frm, to) == ("CNY", "JPY") else None,
    )
    _cleanup()
    _seed([("洞察饮食", "折算餐", Decimal("100"),
            datetime.utcnow() - timedelta(days=1))])

    try:
        result = await report_period_node(_report_state(preliminary_data={
            "period": _THIS_MONTH, "type": "monthly", "display_currency": "JPY",
        }))
        reply = result["reply"]
        assert "支出: 2,000.00 JPY" in reply
        assert "洞察饮食: 2,000.00 JPY" in reply
        assert "1 CNY ≈ 20.0000 JPY" in reply
    finally:
        _cleanup()


async def test_report_period_display_currency_same_as_ledger_skips_fetch(monkeypatch):
    from app.agent.graphs.nodes.reports import report_period_node

    def _boom(frm, to):
        raise AssertionError("get_rate must not be called when display == ledger")

    monkeypatch.setattr("app.agent.graphs.nodes.reports.get_rate", _boom)
    _cleanup()
    _seed([("洞察饮食", "折算餐", Decimal("100"),
            datetime.utcnow() - timedelta(days=1))])

    try:
        result = await report_period_node(_report_state(preliminary_data={
            # lowercase must normalize to the ledger currency without a fetch
            "period": _THIS_MONTH, "type": "monthly", "display_currency": "cny",
        }))
        reply = result["reply"]
        assert "支出: 100.00 CNY" in reply
        assert "💱" not in reply
    finally:
        _cleanup()


async def test_report_period_display_currency_unavailable_rate(monkeypatch):
    """No rate → honest failure message, never a half/un-converted report."""
    from app.agent.graphs.nodes.reports import report_period_node

    monkeypatch.setattr(
        "app.agent.graphs.nodes.reports.get_rate", lambda frm, to: None)

    result = await report_period_node(_report_state(preliminary_data={
        "period": _THIS_MONTH, "type": "monthly", "display_currency": "JPY",
    }))
    assert "拿不到" in result["reply"] and "汇率" in result["reply"]
    assert "账单报告" not in result["reply"]


async def test_report_period_display_currency_bad_code_asks():
    from app.agent.graphs.nodes.reports import report_period_node

    for bad in ("日元", "人民币"):  # 3 CJK chars pass isalpha — must still be rejected
        result = await report_period_node(_report_state(preliminary_data={
            "period": _THIS_MONTH, "type": "monthly", "display_currency": bad,
        }))
        assert "3位货币码" in result["reply"], bad


async def test_report_period_display_currency_without_ledger_asks():
    """Zero-ledger users have current_ledger_currency=None in state — must
    get the friendly ask, not an AttributeError leaking from .upper()."""
    from app.agent.graphs.nodes.reports import report_period_node

    result = await report_period_node({
        "preliminary_data": {"period": _THIS_MONTH, "type": "monthly",
                              "display_currency": "JPY"},
        "user_id": TEST_USER_ID, "current_ledger_id": None,
        "current_ledger_currency": None,
    })
    assert "账本" in result["reply"]
    assert "AttributeError" not in result["reply"]


async def test_report_summary_display_currency_converts(monkeypatch):
    from app.agent.graphs.nodes.reports import report_summary_node

    monkeypatch.setattr(
        "app.agent.graphs.nodes.reports.get_rate",
        lambda frm, to: 0.5 if (frm, to) == ("CNY", "HKD") else None,
    )
    _cleanup()
    _seed([("洞察饮食", "摘要折算", Decimal("100"),
            datetime.utcnow() - timedelta(days=1))])

    try:
        result = await report_summary_node(_report_state(preliminary_data={
            "period": "month", "display_currency": "HKD",
        }))
        reply = result["reply"]
        assert "支出: 50.00 HKD" in reply
        assert "1 CNY ≈ 0.5000 HKD" in reply
        assert "CNY" not in reply.replace("1 CNY ≈", "")  # labels all switched
    finally:
        _cleanup()


async def test_report_summary_3m_period():
    """「目前」→ period=3m（近三个月＝上上月1号起）：窗口内计入，窗口外排除，
    回复带「近三个月」标签而非裸数字。"""
    from app.agent.graphs.nodes.reports import report_summary_node

    _cleanup()
    now = datetime.utcnow()
    month1 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    m2_start = ((month1 - timedelta(days=1)).replace(day=1) - timedelta(days=1)).replace(day=1)
    _seed([
        ("洞察饮食", "三月内", Decimal("100"), m2_start + timedelta(days=1)),
        ("洞察交通", "三月前", Decimal("999"), m2_start - timedelta(days=5)),
    ])

    try:
        result = await report_summary_node(_report_state(preliminary_data={"period": "3m"}))
        reply = result["reply"]
        assert "近三个月" in reply
        assert "999" not in reply   # 上上月1号之前的交易不得计入
        assert "100.00" in reply
    finally:
        _cleanup()


async def test_report_summary_vague_asks():
    """裸「目前/最近」→ HITL 反问具体范围；已抽的其他字段随 pending 保留。"""
    from app.agent.graphs.nodes.reports import report_summary_node

    _cleanup()
    try:
        result = await report_summary_node(_report_state(
            text="目前花了多少",
            preliminary_data={"period": "month", "display_currency": "JPY"},
        ))
        assert result.get("pending_interrupt_reason")
        assert result["intent"] == "report_summary"
        values = {o["value"] for o in result["interrupt_payload"]["options"]}
        assert values == {"近三个月", "本月", "上个月", "今年"}
        assert result["preliminary_data"]["display_currency"] == "JPY"
    finally:
        _cleanup()


async def test_report_summary_vague_answer_defaults_3m():
    """反问后回答仍模糊（问过一次不再问）→ 兑现为近三个月。"""
    from app.agent.graphs.nodes.reports import report_summary_node

    _cleanup()
    now = datetime.utcnow()
    month1 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    m2_start = ((month1 - timedelta(days=1)).replace(day=1) - timedelta(days=1)).replace(day=1)
    _seed([
        ("洞察饮食", "三月内", Decimal("100"), m2_start + timedelta(days=1)),
        ("洞察交通", "三月前", Decimal("999"), m2_start - timedelta(days=5)),
    ])

    try:
        result = await report_summary_node(_report_state(
            text="就最近吧",
            pending_question="「目前/最近」具体指哪个时间范围？",
        ))
        assert not result.get("pending_interrupt_reason")
        assert "近三个月" in result["reply"]
        assert "999" not in result["reply"]
    finally:
        _cleanup()


async def test_report_summary_delegates_unreachable_answer():
    """反问后用户答「上个月」— summary 枚举表达不了 → 委派 period 节点出月报。"""
    from app.agent.graphs.nodes.reports import report_summary_node

    _cleanup()
    try:
        result = await report_summary_node(_report_state(
            text="上个月",
            pending_question="「目前/最近」具体指哪个时间范围？",
        ))
        reply = result["reply"]
        last = (datetime.utcnow().replace(day=1) - timedelta(days=1))
        assert f"{last.year}年{last.month}月 账单报告" in reply  # period-node title, not summary
    finally:
        _cleanup()


async def test_report_summary_vague_unrelated_new_topic_asks_again():
    """pending 窗口内 gate 判为无关的新 vague 消息（answers_pending=False）
    是新话题——重新反问，不静默兑成 3m 默认。"""
    from app.agent.graphs.nodes.reports import report_summary_node

    _cleanup()
    try:
        result = await report_summary_node(_report_state(
            text="最近花了多少",
            pending_question="这笔的金额是多少？",
            answers_pending=False,
        ))
        assert result.get("pending_interrupt_reason")
    finally:
        _cleanup()


async def test_report_period_vague_asks():
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    try:
        result = await report_period_node(_report_state(
            text="最近的报告",
            preliminary_data={"period": None, "type": None},
        ))
        assert result.get("pending_interrupt_reason")
        assert result["intent"] == "report_period"
    finally:
        _cleanup()


async def test_report_period_custom_range_spans_months():
    """Regression: 「九月底到十月初」 classified as report_period(type=custom)
    produced a full single-month report — the node only parsed YYYYMM windows."""
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = month_start - timedelta(days=5)
    end = now
    _seed([
        ("洞察饮食", "区间内上月", Decimal("100"), month_start - timedelta(days=3)),
        ("洞察交通", "区间内本月", Decimal("50"), now - timedelta(days=1)),
        ("洞察饮食", "区间前", Decimal("999"), start - timedelta(days=10)),
        ("洞察交通", "区间后", Decimal("888"), end + timedelta(days=5)),
    ])

    try:
        result = await report_period_node(_report_state(preliminary_data={
            "type": "custom",
            "start_date": start.strftime("%Y-%m-%d"),
            "end_date": end.strftime("%Y-%m-%d"),
        }))
        reply = result["reply"]
        assert f"📊 {start:%Y-%m-%d} ~ {end:%Y-%m-%d} 时段报告" in reply
        assert "支出: 150.00" in reply          # 100 + 50 — both inside the window
        assert "999" not in reply and "888" not in reply  # outside stays out
    finally:
        _cleanup()


async def test_report_period_custom_missing_dates_asks_not_month_report():
    from app.agent.graphs.nodes.reports import report_period_node

    result = await report_period_node(_report_state(preliminary_data={
        "type": "custom", "period": _THIS_MONTH,
    }))
    assert "起止日期" in result["reply"]
    assert "账单报告" not in result["reply"]  # never silently degrade to a month


async def test_report_period_annual_whole_year():
    """type=annual is advertised in the schema — period=YYYY used to crash
    on int(period[4:6]) with an empty slice."""
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    now = datetime.utcnow()
    # day 1 of the current month: never crosses the year boundary (Jan 1 UTC flake)
    _seed([("洞察饮食", "年内", Decimal("100"), now.replace(day=1, hour=12))])

    try:
        result = await report_period_node(_report_state(preliminary_data={
            "type": "annual", "period": f"{now.year}",
        }))
        reply = result["reply"]
        assert f"📊 {now.year}年 账单报告" in reply
        assert "支出: 100.00" in reply
    finally:
        _cleanup()


async def test_report_period_rejects_bad_type_and_month():
    """Unknown type / out-of-range month must ask, not silently produce a
    monthly report (the exact failure mode this fix targets) or crash."""
    from app.agent.graphs.nodes.reports import report_period_node

    result = await report_period_node(_report_state(preliminary_data={"type": "weekly"}))
    assert "还不支持" in result["reply"]

    result = await report_period_node(_report_state(preliminary_data={
        "type": "monthly", "period": "202613",
    }))
    assert "月份没解析出来" in result["reply"]


async def test_report_period_multimonth_window_compares_monthly_rate():
    """Multi-month windows must compare a per-month rate against the monthly
    baseline — raw sums would flag every category ↑~100% on constant spend."""
    from app.agent.graphs.nodes.reports import report_period_node

    _cleanup()
    now = datetime.utcnow()
    this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = (this_month_start - timedelta(days=32)).replace(day=1)  # 2 full months back
    end = this_month_start - timedelta(days=1)                       # last day of last month
    rows = [("洞察饮食", "双月基", Decimal("300"), start - timedelta(days=d)) for d in (10, 40, 70)]
    rows += [
        ("洞察饮食", "双月餐一", Decimal("300"), start + timedelta(days=10)),
        ("洞察饮食", "双月餐二", Decimal("300"), start + timedelta(days=40)),
    ]
    _seed(rows)

    try:
        result = await report_period_node(_report_state(preliminary_data={
            "type": "custom",
            "start_date": start.strftime("%Y-%m-%d"),
            "end_date": end.strftime("%Y-%m-%d"),
        }))
        reply = result["reply"]
        assert "支出: 600.00" in reply            # both months counted
        assert "↑" not in reply and "↓" not in reply  # 300/mo vs 300 baseline → 相当
    finally:
        _cleanup()
