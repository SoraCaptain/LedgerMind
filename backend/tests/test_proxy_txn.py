"""Proxy purchase (代购) transactions — DB invariants + REST surface + the
settlement stats口径 (surplus → income on the crossing leg, closed shortfall
→ expense on the advance month). Agent flows live in Slice 2.
Design: PROXY_DESIGN.md.
"""
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.account import Account
from app.models.transaction import Transaction
from app.services.proxy import proxy_settlement_window

TEST_USER_ID = 1  # seeded by conftest; ledger 1 likewise


def _db_account(db, name: str, currency="CNY", off_book=False) -> Account:
    acc = Account(
        user_id=TEST_USER_ID, name=name, type="cash",
        default_currency=currency, off_book=off_book,
    )
    db.add(acc)
    db.flush()
    return acc


def _db_proxy_out(db, account_id, amount=100, ledger_id=1, currency="CNY",
                  base=None, rate=None, closed=False) -> Transaction:
    tx = Transaction(
        type="proxy_out", ledger_id=ledger_id, user_id=TEST_USER_ID,
        account_id=account_id, original_amount=amount, currency=currency,
        base_amount=base if base is not None else amount,
        base_currency="CNY", exchange_rate=rate, proxy_closed=closed,
    )
    db.add(tx)
    db.flush()
    return tx


def _db_proxy_in(db, account_id, proxy_txn_id, amount=105, ledger_id=1,
                 currency="CNY", base=None, rate=None) -> Transaction:
    tx = Transaction(
        type="proxy_in", ledger_id=ledger_id, user_id=TEST_USER_ID,
        account_id=account_id, proxy_txn_id=proxy_txn_id,
        original_amount=amount, currency=currency,
        base_amount=base if base is not None else amount,
        base_currency="CNY", exchange_rate=rate,
    )
    db.add(tx)
    db.flush()
    return tx


# ── DB invariants ───────────────────────────────────────────────────────────


class TestProxyConstraints:
    def test_proxy_in_without_link_rejected(self, db):
        acc = _db_account(db, "ProxyNoLink")
        _db_proxy_out(db, acc.id)
        bad = Transaction(
            type="proxy_in", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=105, currency="CNY",
            base_amount=105, base_currency="CNY",
        )
        db.add(bad)
        with pytest.raises(IntegrityError, match="proxy_link"):
            db.flush()
        db.rollback()

    def test_non_proxy_in_with_link_rejected(self, db):
        acc = _db_account(db, "ProxyBadLink")
        advance = _db_proxy_out(db, acc.id)
        bad = Transaction(
            type="income", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=105, currency="CNY",
            base_amount=105, base_currency="CNY", proxy_txn_id=advance.id,
        )
        db.add(bad)
        with pytest.raises(IntegrityError, match="proxy_link"):
            db.flush()
        db.rollback()

    def test_closed_only_on_proxy_out(self, db):
        acc = _db_account(db, "ProxyClosedBad")
        bad = Transaction(
            type="expense", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=10, currency="CNY",
            base_amount=10, base_currency="CNY", proxy_closed=True,
        )
        db.add(bad)
        with pytest.raises(IntegrityError, match="proxy_closed"):
            db.flush()
        db.rollback()

    def test_closed_proxy_out_persists(self, db):
        acc = _db_account(db, "ProxyClosedOk")
        advance = _db_proxy_out(db, acc.id, closed=True)
        assert advance.proxy_closed is True
        _db_proxy_in(db, acc.id, advance.id, amount=60)
        # closed + further repayment coexist: shortfall is a live derivation
        assert proxy_settlement_window(db, None, None, None, user_id=TEST_USER_ID)[1] == [
            (advance, Decimal("40"))
        ]

    def test_proxy_legs_need_ledger(self, db):
        acc = _db_account(db, "ProxyNoLedger")
        bad = Transaction(
            type="proxy_out", ledger_id=None, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=100, currency="CNY",
            base_amount=100, base_currency="CNY",
        )
        db.add(bad)
        with pytest.raises(IntegrityError, match="ledger_scope"):
            db.flush()
        db.rollback()

# ── REST surface ────────────────────────────────────────────────────────────


def _account_via_api(client, name, currency="CNY", off_book=False):
    r = client.post(
        "/api/v1/accounts/",
        json={"name": name, "type": "cash", "default_currency": currency, "off_book": off_book},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _advance_via_api(client, account_id, amount=100, ledger_id=1, currency="CNY",
                     title="代购球鞋", merchant="Nike", txn_date="2026-03-05", **extra):
    payload = {
        "type": "proxy_out", "ledger_id": ledger_id, "account_id": account_id,
        "original_amount": amount, "currency": currency,
        "title": title, "merchant": merchant, "txn_date": txn_date, **extra,
    }
    r = client.post("/api/v1/transactions", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def _repay_via_api(client, account_id, proxy_txn_id, amount=105, ledger_id=1,
                   currency="CNY", txn_date="2026-05-10", **extra):
    r = client.post(
        "/api/v1/transactions",
        json={
            "type": "proxy_in", "ledger_id": ledger_id, "account_id": account_id,
            "proxy_txn_id": proxy_txn_id,
            "original_amount": amount, "currency": currency,
            "txn_date": txn_date, **extra,
        },
    )
    return r


class TestProxyRestCreate:
    def test_advance_happy_path(self, db, client):
        acc = _account_via_api(client, "ProxyAdvOk")
        advance = _advance_via_api(client, acc["id"])
        assert advance["proxy_txn_id"] is None
        assert advance["proxy_closed"] is False
        assert float(advance["base_amount"]) == 100.0

    def test_repay_missing_link_422(self, db, client):
        acc = _account_via_api(client, "ProxyNoLink2")
        r = client.post(
            "/api/v1/transactions",
            json={"type": "proxy_in", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 105, "currency": "CNY"},
        )
        assert r.status_code == 422

    def test_repay_with_to_account_422(self, db, client):
        acc = _account_via_api(client, "ProxyToAcc")
        advance = _advance_via_api(client, acc["id"])
        r = client.post(
            "/api/v1/transactions",
            json={"type": "proxy_in", "ledger_id": 1, "account_id": acc["id"],
                  "proxy_txn_id": advance["id"], "to_account_id": acc["id"],
                  "original_amount": 105, "currency": "CNY"},
        )
        assert r.status_code == 422

    def test_non_proxy_with_link_422(self, db, client):
        acc = _account_via_api(client, "ProxyBadLink2")
        advance = _advance_via_api(client, acc["id"])
        r = client.post(
            "/api/v1/transactions",
            json={"type": "income", "ledger_id": 1, "account_id": acc["id"],
                  "proxy_txn_id": advance["id"],
                  "original_amount": 105, "currency": "CNY"},
        )
        assert r.status_code == 422

    def test_expense_original_422(self, db, client):
        acc = _account_via_api(client, "ProxyExpOrig")
        expense = client.post(
            "/api/v1/transactions",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 100, "currency": "CNY"},
        ).json()
        r = _repay_via_api(client, acc["id"], expense["id"])
        assert r.status_code == 422
        assert "垫付" in r.json()["detail"]

    def test_cross_ledger_422(self, db, client):
        acc = _account_via_api(client, "ProxyXLedger")
        led2 = client.post("/api/v1/ledgers/", json={"name": "代购二本", "currency": "CNY"}).json()
        advance = _advance_via_api(client, acc["id"])
        r = _repay_via_api(client, acc["id"], advance["id"], ledger_id=led2["id"])
        assert r.status_code == 422
        assert "同账本" in r.json()["detail"]

    def test_same_currency_repayment_inherits_advance_rate(self, db, client):
        acc = _account_via_api(client, "ProxyRateInherit", currency="HKD")
        # ledger 1 is CNY: a USD advance booked at 7.8, repaid later when the
        # rate drifted to 7.85 — the inherited rate keeps the surplus exact
        advance = _advance_via_api(
            client, acc["id"], amount=100, currency="USD", exchange_rate="7.8"
        )
        r = _repay_via_api(
            client, acc["id"], advance["id"], amount=100, currency="USD",
            exchange_rate="9.99",  # self-reported rate must be IGNORED
        )
        assert r.status_code == 201, r.text
        repay = r.json()
        assert float(repay["exchange_rate"]) == 7.8
        assert float(repay["base_amount"]) == 780.0  # not 999 — surplus 0, not 19

    def test_cross_currency_repayment_uses_own_rate(self, db, client):
        acc = _account_via_api(client, "ProxyFXRepay", currency="HKD")
        advance = _advance_via_api(
            client, acc["id"], amount=100, currency="USD", exchange_rate="7.8"
        )
        # repayment in the LEDGER's currency: no conversion at all — the FX
        # spread is real and lands in the surplus (800 − 780 = 20)
        r = _repay_via_api(
            client, acc["id"], advance["id"], amount=800, currency="CNY",
        )
        assert r.status_code == 201, r.text
        assert float(r.json()["base_amount"]) == 800.0
        assert r.json()["exchange_rate"] is None

    def test_surplus_category_lazily_created_once(self, db, client):
        acc = _account_via_api(client, "ProxyCat")
        _advance_via_api(client, acc["id"])
        cats = client.get("/api/v1/categories/").json()
        rows = [c for c in cats if c["name"] == "代购收入"]
        assert len(rows) == 1
        assert rows[0]["type"] == "income"
        # a second proxy txn must not duplicate it
        _advance_via_api(client, acc["id"], amount=40, title="代购奶茶")
        cats2 = client.get("/api/v1/categories/").json()
        assert len([c for c in cats2 if c["name"] == "代购收入"]) == 1

    def test_advance_created_closed(self, db, client):
        acc = _account_via_api(client, "ProxyBornClosed")
        advance = _advance_via_api(client, acc["id"], proxy_closed=True)
        assert advance["proxy_closed"] is True
        # closed flag on proxy_in is a schema-level rejection
        r = _repay_via_api(client, acc["id"], advance["id"], proxy_closed=True)
        assert r.status_code == 422


class TestProxyRestUpdate:
    def _pair(self, client, name):
        acc = _account_via_api(client, name)
        advance = _advance_via_api(client, acc["id"])
        repay = _repay_via_api(client, acc["id"], advance["id"]).json()
        return acc, advance, repay

    def test_link_change_422(self, db, client):
        acc, advance, repay = self._pair(client, "ProxyPutLink")
        r = client.put(f"/api/v1/transactions/{repay['id']}", json={"proxy_txn_id": advance["id"]})
        assert r.status_code == 422

    def test_retype_all_directions_422(self, db, client):
        acc, advance, repay = self._pair(client, "ProxyPutType")
        assert client.put(f"/api/v1/transactions/{advance['id']}", json={"type": "expense"}).status_code == 422
        assert client.put(f"/api/v1/transactions/{repay['id']}", json={"type": "income"}).status_code == 422
        assert client.put(f"/api/v1/transactions/{repay['id']}", json={"type": "proxy_out"}).status_code == 422
        expense = client.post(
            "/api/v1/transactions",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 9, "currency": "CNY"},
        ).json()
        assert client.put(f"/api/v1/transactions/{expense['id']}", json={"type": "proxy_out"}).status_code == 422

    def test_proxy_closed_on_non_proxy_422(self, db, client):
        acc = _account_via_api(client, "ProxyPutClosedBad")
        expense = client.post(
            "/api/v1/transactions",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 9, "currency": "CNY"},
        ).json()
        r = client.put(f"/api/v1/transactions/{expense['id']}", json={"proxy_closed": True})
        assert r.status_code == 422

    def test_close_and_reopen_advance(self, db, client):
        acc = _account_via_api(client, "ProxyPutClose")
        advance = _advance_via_api(client, acc["id"])
        r = client.put(f"/api/v1/transactions/{advance['id']}", json={"proxy_closed": True})
        assert r.status_code == 200
        assert r.json()["proxy_closed"] is True
        r2 = client.put(f"/api/v1/transactions/{advance['id']}", json={"proxy_closed": False})
        assert r2.status_code == 200
        assert r2.json()["proxy_closed"] is False

    def test_ledger_move_proxy_in_422(self, db, client):
        led2 = client.post("/api/v1/ledgers/", json={"name": "代购三本", "currency": "CNY"}).json()
        acc, advance, repay = self._pair(client, "ProxyPutLedger")
        r = client.put(f"/api/v1/transactions/{repay['id']}", json={"ledger_id": led2["id"]})
        assert r.status_code == 422
        assert "同账本" in r.json()["detail"]

    def test_ledger_move_advance_with_legs_422(self, db, client):
        led2 = client.post("/api/v1/ledgers/", json={"name": "代购四本", "currency": "CNY"}).json()
        acc, advance, repay = self._pair(client, "ProxyPutLedger2")
        r = client.put(f"/api/v1/transactions/{advance['id']}", json={"ledger_id": led2["id"]})
        assert r.status_code == 422
        assert "回款" in r.json()["detail"]

    def test_ledger_move_bare_advance_ok(self, db, client):
        led2 = client.post("/api/v1/ledgers/", json={"name": "代购五本", "currency": "CNY"}).json()
        acc = _account_via_api(client, "ProxyPutLedger3")
        advance = _advance_via_api(client, acc["id"])
        r = client.put(f"/api/v1/transactions/{advance['id']}", json={"ledger_id": led2["id"]})
        assert r.status_code == 200

    def test_amount_edit_repay_ok(self, db, client):
        acc, advance, repay = self._pair(client, "ProxyPutAmt")
        r = client.put(f"/api/v1/transactions/{repay['id']}", json={"original_amount": 110})
        assert r.status_code == 200
        assert float(r.json()["original_amount"]) == 110.0


class TestProxyRestDelete:
    def test_advance_with_legs_409_then_unwind(self, db, client):
        acc = _account_via_api(client, "ProxyDel")
        advance = _advance_via_api(client, acc["id"])
        repay = _repay_via_api(client, acc["id"], advance["id"]).json()
        r = client.delete(f"/api/v1/transactions/{advance['id']}")
        assert r.status_code == 409
        assert "回款" in r.json()["detail"]
        assert client.delete(f"/api/v1/transactions/{repay['id']}").status_code == 204
        assert client.delete(f"/api/v1/transactions/{advance['id']}").status_code == 204


# ── settlement stats口径 ────────────────────────────────────────────────────


def _group(client, query):
    r = client.get(f"/api/v1/reports/summary?{query}").json()
    return {g["base_currency"]: g for g in r["groups"]}.get("CNY")


def _months(client, year=2026):
    r = client.get(f"/api/v1/reports/monthly?year={year}").json()
    return r["series"][0]["months"]


class TestProxyStatsSettlement:
    def test_surplus_only_never_gross(self, db, client):
        acc = _account_via_api(client, "ProxyStatSurplus")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        assert _repay_via_api(client, acc["id"], advance["id"], amount=105,
                              txn_date="2026-05-10").status_code == 201
        # advance month: nothing (not even the advance gross)
        mar = _group(client, "from_date=2026-03-01&to_date=2026-03-31")
        assert float(mar["total_income"]) == 0.0
        assert float(mar["total_expense"]) == 0.0
        assert mar["transaction_count"] == 1
        # repayment month: only the surplus 5, count = the repayment leg
        may = _group(client, "from_date=2026-05-01&to_date=2026-05-31")
        assert float(may["total_income"]) == 5.0
        assert float(may["total_expense"]) == 0.0
        assert may["transaction_count"] == 1
        # full window: both legs counted, net income 5
        full = _group(client, "from_date=2026-03-01&to_date=2026-05-31")
        assert float(full["total_income"]) == 5.0
        assert float(full["total_expense"]) == 0.0
        assert full["transaction_count"] == 2

    def test_advance_alone_zero_zero_negative_balance(self, db, client):
        acc = _account_via_api(client, "ProxyStatAlone")
        _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        mar = _group(client, "from_date=2026-03-01&to_date=2026-03-31")
        assert float(mar["total_income"]) == 0.0
        assert float(mar["total_expense"]) == 0.0
        rows = client.get("/api/v1/reports/balance").json()
        row = next(r for r in rows if r["account_id"] == acc["id"])
        assert row["balance"] == -100.0

    def test_closed_shortfall_restates_advance_month(self, db, client):
        acc = _account_via_api(client, "ProxyStatShort")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        assert _repay_via_api(client, acc["id"], advance["id"], amount=60,
                              txn_date="2026-03-08").status_code == 201
        # not closed yet → still 0/0
        assert float(_group(client, "from_date=2026-03-01&to_date=2026-03-31")["total_expense"]) == 0.0
        assert client.put(f"/api/v1/transactions/{advance['id']}", json={"proxy_closed": True}).status_code == 200
        mar = _group(client, "from_date=2026-03-01&to_date=2026-03-31")
        assert float(mar["total_income"]) == 0.0
        assert float(mar["total_expense"]) == 40.0
        assert mar["transaction_count"] == 2  # both real rows, derived gap adds none
        # closing is a stats event, not a money event: balance unchanged
        rows = client.get("/api/v1/reports/balance").json()
        row = next(r for r in rows if r["account_id"] == acc["id"])
        assert row["balance"] == -40.0

    def test_late_repayment_after_close_self_corrects(self, db, client):
        acc = _account_via_api(client, "ProxyStatLate")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        _repay_via_api(client, acc["id"], advance["id"], amount=60, txn_date="2026-03-08")
        client.put(f"/api/v1/transactions/{advance['id']}", json={"proxy_closed": True})
        # friend pays 50 more in May: Σin 110 → shortfall gone, surplus +10 in May
        assert _repay_via_api(client, acc["id"], advance["id"], amount=50,
                              txn_date="2026-05-20").status_code == 201
        assert float(_group(client, "from_date=2026-03-01&to_date=2026-03-31")["total_expense"]) == 0.0
        may = _group(client, "from_date=2026-05-01&to_date=2026-05-31")
        assert float(may["total_income"]) == 10.0

    def test_split_repayments_incremental_surplus(self, db, client):
        acc = _account_via_api(client, "ProxyStatSplit")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        assert _repay_via_api(client, acc["id"], advance["id"], amount=60,
                              txn_date="2026-03-10").status_code == 201
        assert _repay_via_api(client, acc["id"], advance["id"], amount=50,
                              txn_date="2026-04-12").status_code == 201
        months = _months(client)
        assert float(months[2]["income"]) == 0.0   # March: cum 60 < 100
        assert float(months[3]["income"]) == 10.0  # April: crossing leg +10
        assert float(months[2]["expense"]) == 0.0
        assert float(months[3]["expense"]) == 0.0

    def test_monthly_shortfall_lands_advance_month_not_close_month(self, db, client):
        acc = _account_via_api(client, "ProxyStatMonthly")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        _repay_via_api(client, acc["id"], advance["id"], amount=60, txn_date="2026-04-02")
        client.put(f"/api/v1/transactions/{advance['id']}", json={"proxy_closed": True})
        months = _months(client)
        assert float(months[2]["expense"]) == 40.0  # March advance restated
        assert float(months[3]["expense"]) == 0.0
        assert float(months[5]["expense"]) == 0.0

    def test_same_currency_rate_drift_zero_surplus_and_exact_shortfall(self, db, client):
        acc = _account_via_api(client, "ProxyStatFX", currency="HKD")
        advance = _advance_via_api(
            client, acc["id"], amount=100, currency="USD", exchange_rate="7.8",
            txn_date="2026-03-05",
        )
        # full USD repayment during a rate drift → surplus exactly 0 in CNY
        assert _repay_via_api(client, acc["id"], advance["id"], amount=100, currency="USD",
                              txn_date="2026-05-10").status_code == 201
        may = _group(client, "from_date=2026-05-01&to_date=2026-05-31")
        assert float(may["total_income"]) == 0.0
        # partial 60 repayment + 认赔 → shortfall exactly 40 USD worth at the
        # ADVANCE's booking rate (312 CNY), not the repayment-day rate
        acc2 = _account_via_api(client, "ProxyStatFX2", currency="HKD")
        advance2 = _advance_via_api(
            client, acc2["id"], amount=100, currency="USD", exchange_rate="7.8",
            txn_date="2026-03-05",
        )
        _repay_via_api(client, acc2["id"], advance2["id"], amount=60, currency="USD",
                       txn_date="2026-03-08")
        client.put(f"/api/v1/transactions/{advance2['id']}", json={"proxy_closed": True})
        mar = _group(client, "from_date=2026-03-01&to_date=2026-03-31")
        assert float(mar["total_expense"]) == 312.0

    def test_off_book_filters_follow_their_own_legs(self, db, client):
        # repayment landing on an off-book account → surplus excluded by default
        acc = _account_via_api(client, "ProxyOnBook")
        off = _account_via_api(client, "ProxyOffRepay", off_book=True)
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        assert _repay_via_api(client, off["id"], advance["id"], amount=120,
                              txn_date="2026-05-10").status_code == 201
        assert _group(client, "from_date=2026-05-01&to_date=2026-05-31") is None
        r = client.get("/api/v1/reports/summary?from_date=2026-05-01&to_date=2026-05-31&include_off_book=true").json()
        assert float(next(g for g in r["groups"] if g["base_currency"] == "CNY")["total_income"]) == 20.0
        # advance paid FROM an off-book account → shortfall excluded by default
        off2 = _account_via_api(client, "ProxyOffAdv", off_book=True)
        on2 = _account_via_api(client, "ProxyOnRepay")
        advance2 = _advance_via_api(client, off2["id"], amount=100, txn_date="2026-03-05", proxy_closed=True)
        _repay_via_api(client, on2["id"], advance2["id"], amount=30, txn_date="2026-03-08")
        assert float(_group(client, "from_date=2026-03-01&to_date=2026-03-31")["total_expense"]) == 0.0
        r2 = client.get("/api/v1/reports/summary?from_date=2026-03-01&to_date=2026-03-31&include_off_book=true").json()
        assert float(next(g for g in r2["groups"] if g["base_currency"] == "CNY")["total_expense"]) == 70.0

    def test_balance_counts_both_legs_real_flows(self, db, client):
        acc = _account_via_api(client, "ProxyStatBal")
        advance = _advance_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        _repay_via_api(client, acc["id"], advance["id"], amount=105, txn_date="2026-05-10")
        rows = client.get("/api/v1/reports/balance").json()
        row = next(r for r in rows if r["account_id"] == acc["id"])
        assert row["balance"] == 5.0  # −100 advance +105 repayment
