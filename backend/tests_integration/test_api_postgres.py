"""Layer B — REST API full loop on real PostgreSQL (no LLM involved).

Covers: ledger/account/transaction CRUD via the real routers, JSONB item_lines
round-trip, backdated txn_date feeding /reports/monthly grouping, foreign
currency with manual rate, and multi-user ledger isolation.
"""

from datetime import date, datetime, timedelta

import pytest

pytestmark = pytest.mark.integration


def _make_account(client, user_id, name="CashIT", currency="HKD"):
    r = client.post(
        "/api/v1/accounts/",
        params={"user_id": user_id},
        json={"name": name, "type": "cash", "default_currency": currency},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _make_txn(client, user_id, ledger_id, account_id, amount="50.00",
              currency="HKD", txn_date=None, extra=None):
    payload = {
        "type": "expense",
        "ledger_id": ledger_id,
        "account_id": account_id,
        "original_amount": amount,
        "currency": currency,
    }
    if txn_date is not None:
        payload["txn_date"] = txn_date
    if extra:
        payload.update(extra)
    r = client.post("/api/v1/transactions/", params={"user_id": user_id}, json=payload)
    assert r.status_code == 201, r.text
    return r.json()


class TestLedgerTxnFlow:
    def test_jsonb_item_lines_roundtrip(self, client, seed_user):
        user, ledger = seed_user("+8523000001")
        acc = _make_account(client, user.id)
        tx = _make_txn(
            client, user.id, ledger.id, acc["id"],
            extra={"item_lines": [
                {"name": "咖啡", "qty": "2", "unit_price": "25", "total": "50"},
                {"name": "蛋糕"},
            ]},
        )
        assert tx["item_lines"][0]["name"] == "咖啡"
        assert tx["item_lines"][0]["total"] in ("50", "50.0", "50.00")

        listing = client.get("/api/v1/transactions/", params={"ledger_id": ledger.id}).json()
        assert len(listing) == 1
        assert listing[0]["item_lines"][0]["name"] == "咖啡"  # JSONB survives PG round-trip

    def test_same_currency_exchange_rate_null(self, client, seed_user):
        user, ledger = seed_user("+8523000002")
        acc = _make_account(client, user.id)
        tx = _make_txn(client, user.id, ledger.id, acc["id"])
        assert tx["exchange_rate"] is None  # S0 semantics: NULL when currency == ledger's
        assert tx["base_currency"] == "HKD"

    def test_foreign_currency_manual_rate(self, client, seed_user):
        user, ledger = seed_user("+8523000003")  # HKD ledger
        acc = _make_account(client, user.id)
        tx = _make_txn(
            client, user.id, ledger.id, acc["id"],
            amount="100.00", currency="USD",
            extra={"exchange_rate": "7.80", "foreign_currency": "USD",
                   "foreign_currency_rate": "7.80"},
        )
        assert float(tx["exchange_rate"]) == 7.8
        assert float(tx["base_amount"]) == 780.0
        assert tx["base_currency"] == "HKD"
        assert tx["foreign_currency"] == "USD"


class TestMonthlyReportTxnDate:
    def test_backdated_txn_groups_by_txn_date(self, client, seed_user):
        user, ledger = seed_user("+8523000011")
        acc = _make_account(client, user.id)

        today = datetime.utcnow().date()
        first_of_month = today.replace(day=1)
        prev_month_day = first_of_month - timedelta(days=1)  # any day in previous month

        # A backdated txn (recorded today, occurred last month)
        _make_txn(client, user.id, ledger.id, acc["id"], amount="100.00",
                  currency="HKD", txn_date=prev_month_day.isoformat())
        # A current-month txn
        _make_txn(client, user.id, ledger.id, acc["id"], amount="50.00",
                  currency="HKD", txn_date=today.isoformat())

        rep = client.get(
            "/api/v1/reports/monthly", params={"year": today.year, "ledger_id": ledger.id}
        ).json()
        months = {m["month"]: m for m in rep["series"][0]["months"]}

        if prev_month_day.year == today.year:
            # both txns fall inside the queried year
            assert months[prev_month_day.month]["expense"] == 100.0
            assert months[today.month]["expense"] == 50.0
        else:
            # January edge: backdated txn belongs to the previous year
            assert months[today.month]["expense"] == 50.0
            rep_prev = client.get(
                "/api/v1/reports/monthly",
                params={"year": prev_month_day.year, "ledger_id": ledger.id},
            ).json()
            months_prev = {m["month"]: m for m in rep_prev["series"][0]["months"]}
            assert months_prev[prev_month_day.month]["expense"] == 100.0


class TestMultiUserIsolation:
    def test_ledgers_and_txns_are_per_user(self, client, seed_user):
        u1, l1 = seed_user("+8523000021", currency="CNY")
        u2, l2 = seed_user("+8523000022", currency="HKD")

        # act as each user in turn (token identity; ?user_id is ignored)
        client.impersonate(u1.id)
        acc1 = _make_account(client, u1.id, name="Alipay1", currency="CNY")
        client.impersonate(u2.id)
        acc2 = _make_account(client, u2.id, name="Cash2", currency="HKD")

        client.impersonate(u1.id)
        _make_txn(client, u1.id, l1.id, acc1["id"], amount="30.00", currency="CNY")
        client.impersonate(u2.id)
        _make_txn(client, u2.id, l2.id, acc2["id"], amount="40.00", currency="HKD")

        client.impersonate(u1.id)
        txs1 = client.get("/api/v1/transactions/", params={"ledger_id": l1.id}).json()
        client.impersonate(u2.id)
        txs2 = client.get("/api/v1/transactions/", params={"ledger_id": l2.id}).json()
        assert len(txs1) == 1 and float(txs1[0]["original_amount"]) == 30.0
        assert len(txs2) == 1 and float(txs2[0]["original_amount"]) == 40.0

        # active ledger auto-set on first ledger, per user
        client.impersonate(u1.id)
        active1 = client.get("/api/v1/ledgers/active", params={"user_id": u1.id}).json()
        client.impersonate(u2.id)
        active2 = client.get("/api/v1/ledgers/active", params={"user_id": u2.id}).json()
        assert active1["id"] == l1.id
        assert active2["id"] == l2.id

    def test_duplicate_ledger_name_409(self, client, seed_user):
        user, ledger = seed_user("+8523000023")
        r = client.post(
            "/api/v1/ledgers/",
            params={"user_id": user.id},
            json={"name": ledger.name, "currency": ledger.currency},
        )
        assert r.status_code == 409
