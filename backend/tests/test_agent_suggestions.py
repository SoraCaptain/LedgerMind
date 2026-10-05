"""GET /api/v1/agent/suggestions — recurring-expense quick-entry chips.

Regression: the endpoint derives chips from the user's own history in the
ACTIVE ledger only, requires >= 2 recurrences, and uses the median amount.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.services import suggestions as suggestions_mod

from tests.conftest import TEST_USER_ID, token_for

URL = "/api/v1/agent/suggestions"
NOW = datetime(2026, 9, 10, 12, 0, 0)


@pytest.fixture(autouse=True)
def _clear_cache():
    suggestions_mod._groups_cache.clear()
    yield
    suggestions_mod._groups_cache.clear()


def _set_active_ledger(db, uid: int, ledger_id: int):
    db.get(User, uid).last_ledger_id = ledger_id
    db.commit()


def _txn(db, *, uid, ledger_id, account_id, category_id=None, title="午餐",
         amount="30", currency="CNY", days_ago=1, type_="expense", txn_date=None):
    db.add(
        Transaction(
            type=type_,
            user_id=uid,
            ledger_id=ledger_id,
            category_id=category_id,
            account_id=account_id,
            original_amount=Decimal(amount),
            currency=currency,
            base_amount=Decimal(amount),
            base_currency="CNY",
            title=title,
            txn_date=txn_date or (NOW - timedelta(days=days_ago)),
        )
    )


def test_no_history_returns_empty(client, db):
    resp = client.get(URL)
    assert resp.status_code == 200
    assert resp.json() == []


def test_recurring_pattern_becomes_chip_with_median(client, db):
    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="饮食", type="expense")
    acct = Account(user_id=uid, name="支付宝", type="bank", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="SuggL1", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)

    # same (title, category, account): 10, 30, 50 → median 30
    for i, amt in enumerate(["10", "30", "50"]):
        _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id,
             category_id=cat.id, amount=amt, days_ago=1 + i)
    db.commit()

    resp = client.get(URL)
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["label"] == "午餐 · 30 CNY · 支付宝"
    assert rows[0]["text"] == "支出 午餐 30 CNY 支付宝"


def test_single_occurrence_and_other_scopes_excluded(client, db):
    """One-off txns, other ledgers, income, and other users' txns don't count."""
    uid = TEST_USER_ID

    other = User(phone="+77889900112", base_currency="CNY")
    db.add(other)
    db.flush()
    acct = Account(user_id=uid, name="现金", type="cash", default_currency="CNY", balance=Decimal("0"))
    db.add(acct)
    db.flush()
    active = Ledger(owner_id=uid, name="SuggActive", currency="CNY")
    inactive = Ledger(owner_id=uid, name="SuggOther", currency="CNY")
    db.add_all([active, inactive])
    db.flush()
    _set_active_ledger(db, uid, active.id)

    # single occurrence in active ledger — below MIN_GROUP_COUNT
    _txn(db, uid=uid, ledger_id=active.id, account_id=acct.id, title="咖啡", amount="20")
    # twice, but in a different ledger
    _txn(db, uid=uid, ledger_id=inactive.id, account_id=acct.id, title="晚餐", amount="40")
    _txn(db, uid=uid, ledger_id=inactive.id, account_id=acct.id, title="晚餐", amount="60")
    # twice in active ledger, but income
    _txn(db, uid=uid, ledger_id=active.id, account_id=acct.id, title="工资", amount="9000", type_="income")
    _txn(db, uid=uid, ledger_id=active.id, account_id=acct.id, title="工资", amount="9000", type_="income")
    # someone else's txns in MY active ledger id
    _txn(db, uid=other.id, ledger_id=active.id, account_id=acct.id, title="外卖", amount="25")
    _txn(db, uid=other.id, ledger_id=active.id, account_id=acct.id, title="外卖", amount="25")
    db.commit()

    assert client.get(URL).json() == []


def test_no_active_ledger_returns_empty(client, db):
    stranger = User(phone="+77889900113", base_currency="CNY")
    db.add(stranger)
    db.flush()
    resp = client.get(URL, headers={"Authorization": f"Bearer {token_for(stranger.id)}"})
    assert resp.status_code == 200
    assert resp.json() == []


def test_requires_auth(client):
    resp = client.get(URL, headers={"Authorization": ""})
    assert resp.status_code == 401


def test_cache_hit_returns_same_payload(client, db, monkeypatch):
    uid = TEST_USER_ID
    acct = Account(user_id=uid, name="八达通", type="debit_card", default_currency="CNY", balance=Decimal("0"))
    db.add(acct)
    db.flush()
    ledger = Ledger(owner_id=uid, name="SuggCache", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)
    _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id, title="地铁", amount="8")
    _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id, title="地铁", amount="8")
    db.commit()

    first = client.get(URL).json()
    # add a new recurring pattern after the cached call — cache must mask it
    _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id, title="巴士", amount="5")
    _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id, title="巴士", amount="5")
    db.commit()
    second = client.get(URL).json()
    assert first == second == [{"label": "地铁 · 8 CNY · 八达通", "text": "支出 地铁 8 CNY 八达通"}]


# ── GET /agent/suggestions/entities — input-assist triggers ──────────────────

def test_entities_account_trigger_with_alias_and_top_category(client, db):
    """Account '八达通' (alias octopus) mostly used for 交通 → both triggers
    complete with the top category and the account's overall median amount."""
    uid = TEST_USER_ID
    cat_traffic = Category(user_id=uid, name="交通", type="expense")
    cat_other = Category(user_id=uid, name="日用", type="expense")
    acct = Account(user_id=uid, name="八达通", type="debit_card",
                   default_currency="CNY", balance=Decimal("0"), aliases=["octopus"])
    db.add_all([cat_traffic, cat_other, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="EntL1", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)

    for _ in range(3):
        _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id,
             category_id=cat_traffic.id, title="地铁", amount="8")
    for _ in range(2):
        _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id,
             category_id=cat_other.id, title="纸巾", amount="10")
    db.commit()

    rows = client.get(f"{URL}/entities").json()
    by_trigger = {r["trigger"]: r for r in rows}
    for trigger in ("八达通", "octopus"):
        ent = by_trigger[trigger]
        assert ent["kind"] == "account"
        # top category by count (3×交通 vs 2×日用); median(8,8,8,10,10) = 8
        assert [c["label"] for c in ent["completions"]] == ["交通", "8 CNY"]
        assert all(c["insert"] == c["label"] for c in ent["completions"])


def test_entities_title_trigger(client, db):
    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="饮食", type="expense")
    acct = Account(user_id=uid, name="支付宝", type="bank", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="EntL2", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)
    for amt in ("10", "30", "50"):
        _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id,
             category_id=cat.id, title="午餐", amount=amt)
    db.commit()

    rows = client.get(f"{URL}/entities").json()
    title_ent = next(r for r in rows if r["kind"] == "title" and r["trigger"] == "午餐")
    assert [c["label"] for c in title_ent["completions"]] == ["饮食", "30 CNY"]
    assert all(c["insert"] == c["label"] for c in title_ent["completions"])


def test_entities_empty_without_history(client, db):
    assert client.get(f"{URL}/entities").json() == []


# ── GET /agent/suggestions/hints — time-based patterns ──────────────────────

def _seed_weekly_pattern(db, uid, ledger_id, account_id, category_id, *, weeks, hour_shift=0):
    """Same weekday as today, one tx per week, median hour ≈ now."""
    from datetime import datetime, timedelta

    base = datetime.utcnow()
    for w in weeks:
        _txn(db, uid=uid, ledger_id=ledger_id, account_id=account_id,
             category_id=category_id, title="地铁", amount="8",
             txn_date=base - timedelta(weeks=w) - timedelta(hours=hour_shift))
    db.commit()


def test_hint_weekly_due_now(client, db):
    """3 txns on this weekday within the hour window → hint chip."""
    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="交通", type="expense")
    acct = Account(user_id=uid, name="八达通", type="debit_card", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="HintL1", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)

    _seed_weekly_pattern(db, uid, ledger.id, acct.id, cat.id, weeks=(1, 2, 3))

    rows = client.get(f"{URL}/hints?tz_offset=0").json()
    assert len(rows) == 1
    assert rows[0]["label"] == "地铁 · 8 CNY · 八达通"
    assert rows[0]["text"] == "支出 地铁 8 CNY 八达通"


def test_hint_weekly_not_due_now(client, db):
    """Same weekday but 6h away from the median hour, count < daily threshold
    → no hint."""
    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="交通", type="expense")
    acct = Account(user_id=uid, name="八达通", type="debit_card", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="HintL2", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)

    _seed_weekly_pattern(db, uid, ledger.id, acct.id, cat.id, weeks=(1, 2, 3), hour_shift=6)

    assert client.get(f"{URL}/hints?tz_offset=0").json() == []


def test_hint_monthly_due(client, db):
    """Fixed-clock service test: rent on ~the same dom in each prior month
    is due today regardless of weekday or hour."""
    from app.services.suggestions import build_time_hints

    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="住房", type="expense")
    acct = Account(user_id=uid, name="银行", type="bank", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    ledger = Ledger(owner_id=uid, name="HintL3", currency="CNY")
    db.add(ledger)
    db.flush()
    _set_active_ledger(db, uid, ledger.id)

    # clock fixed at 2026-09-10 12:00; rent paid on the 11th of each prior month
    now = datetime(2026, 9, 10, 12, 0, 0)
    for month_start in (datetime(2026, 8, 11, 12, 0, 0), datetime(2026, 7, 11, 12, 0, 0)):
        _txn(db, uid=uid, ledger_id=ledger.id, account_id=acct.id,
             category_id=cat.id, title="房租", amount="3000", txn_date=month_start)
    db.commit()

    hints = build_time_hints(db, db.get(User, uid), tz_offset=0, now_utc=now)
    assert len(hints) == 1
    assert hints[0]["text"] == "支出 房租 3000 CNY 银行"

    # 3 days early → not due
    assert build_time_hints(db, db.get(User, uid), tz_offset=0, now_utc=datetime(2026, 9, 7, 12, 0, 0)) == []


def test_hint_requires_auth(client):
    resp = client.get(f"{URL}/hints?tz_offset=0", headers={"Authorization": ""})
    assert resp.status_code == 401


def test_hints_scoped_to_active_ledger(client, db):
    """A weekly pattern living in a NON-active ledger must not produce hints
    (shared _fetch_groups filters by last_ledger_id)."""
    uid = TEST_USER_ID
    cat = Category(user_id=uid, name="交通", type="expense")
    acct = Account(user_id=uid, name="八达通", type="debit_card", default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    active = Ledger(owner_id=uid, name="HintActive", currency="CNY")
    inactive = Ledger(owner_id=uid, name="HintOther", currency="CNY")
    db.add_all([active, inactive])
    db.flush()
    _set_active_ledger(db, uid, active.id)

    _seed_weekly_pattern(db, uid, inactive.id, acct.id, cat.id, weeks=(1, 2, 3))

    assert client.get(f"{URL}/hints?tz_offset=0").json() == []
