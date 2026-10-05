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
            Transaction.title.in_(("基线餐", "本月餐", "基线行", "本月行")),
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
    """Intents 3/10 must state their boundary — 「上个月的报告」 used to be
    free-guessed between them (report_period had zero trigger hints)."""
    from app.agent.graphs.classifier import intent_classifier_node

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

    await intent_classifier_node({
        "text": "上个月的报告", "user_id": TEST_USER_ID,
        "current_ledger_id": 1, "current_ledger_name": "T",
        "current_ledger_currency": "CNY", "conversation_history": [],
    })

    assert "【特定或过去月份】的报告" in captured["system"]
    assert "把相对月份换算成YYYYMM" in captured["system"]
    assert "【当前时段】汇总" in captured["system"]
