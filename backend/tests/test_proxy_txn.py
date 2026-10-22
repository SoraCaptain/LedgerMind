"""Proxy purchase (代购) transactions — DB invariants + REST surface + the
settlement stats口径 (surplus → income on the crossing leg, closed shortfall
→ expense on the advance month) + the Slice 2 agent flows (resolve/confirm
HITL, lump settlement planner, 认赔 close/reopen, report derivations).
Design: PROXY_DESIGN.md.
"""
import json
from datetime import datetime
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


# ── Slice 4: account summary totals carry the derived settlement ────────────


class TestProxyAccountSummary:
    """GET /accounts/{id}/summary — surplus joins total_income on the
    crossing leg's account, closed shortfall joins total_expense on the
    advance's account (PROXY_DESIGN §5.3 slice 4)."""

    def _summary(self, client, account_id) -> dict:
        r = client.get(f"/api/v1/accounts/{account_id}/summary")
        assert r.status_code == 200, r.text
        return r.json()

    def test_surplus_joins_income_not_gross(self, db, client):
        acc = _db_account(db, "ProxySumSurplus")
        advance = _db_proxy_out(db, acc.id, amount=100)
        _db_proxy_in(db, acc.id, advance.id, amount=105)
        assert self._summary(client, acc.id) == {
            "currency": "CNY", "total_income": "5.00", "total_expense": "0.00",
        }

    def test_closed_shortfall_joins_expense(self, db, client):
        acc = _db_account(db, "ProxySumGap")
        advance = _db_proxy_out(db, acc.id, amount=100, closed=True)
        _db_proxy_in(db, acc.id, advance.id, amount=60)
        assert self._summary(client, acc.id) == {
            "currency": "CNY", "total_income": "0.00", "total_expense": "40.00",
        }

    def test_unclosed_gap_waits_outside_totals(self, db, client):
        acc = _db_account(db, "ProxySumWait")
        advance = _db_proxy_out(db, acc.id, amount=100, closed=False)
        _db_proxy_in(db, acc.id, advance.id, amount=60)
        assert self._summary(client, acc.id) == {
            "currency": "CNY", "total_income": "0.00", "total_expense": "0.00",
        }

    def test_anchor_follows_each_legs_account(self, db, client):
        """Surplus anchors on the REPAYMENT's account, shortfall on the
        ADVANCE's — a pair spanning two accounts lights up each side with
        its own derived value only."""
        payer = _db_account(db, "ProxySumPayer")
        collector = _db_account(db, "ProxySumCollector")
        # surplus pair: 100 advanced from payer, 105 collected in collector
        adv1 = _db_proxy_out(db, payer.id, amount=100)
        _db_proxy_in(db, collector.id, adv1.id, amount=105)
        # closed shortfall pair: 100 advanced from payer, 60 into collector
        adv2 = _db_proxy_out(db, payer.id, amount=100, closed=True)
        _db_proxy_in(db, collector.id, adv2.id, amount=60)
        assert self._summary(client, payer.id) == {
            "currency": "CNY", "total_income": "0.00", "total_expense": "40.00",
        }
        assert self._summary(client, collector.id) == {
            "currency": "CNY", "total_income": "5.00", "total_expense": "0.00",
        }

    def test_off_book_account_includes_derived_values(self, db, client):
        """Account-centric view: off-book accounts see their derived
        settlement too (like the balance, no off_book filter)."""
        acc = _db_account(db, "ProxySumOff", off_book=True)
        advance = _db_proxy_out(db, acc.id, amount=100)
        _db_proxy_in(db, acc.id, advance.id, amount=105)
        assert self._summary(client, acc.id) == {
            "currency": "CNY", "total_income": "5.00", "total_expense": "0.00",
        }

    def test_foreign_base_pair_converts_via_live_rate(self, db, client, monkeypatch):
        from app.services import account_balance
        from app.models.ledger import Ledger
        led = Ledger(owner_id=TEST_USER_ID, name="ProxySumTWD", currency="TWD")
        db.add(led)
        db.flush()
        acc = _db_account(db, "ProxySumFX", currency="HKD")
        surplus_adv = Transaction(
            type="proxy_out", ledger_id=led.id, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=100, currency="TWD",
            base_amount=100, base_currency="TWD",
        )
        db.add(surplus_adv)
        gap_adv = Transaction(
            type="proxy_out", ledger_id=led.id, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=100, currency="TWD",
            base_amount=100, base_currency="TWD", proxy_closed=True,
        )
        db.add(gap_adv)
        db.flush()
        db.add_all([
            Transaction(
                type="proxy_in", ledger_id=led.id, user_id=TEST_USER_ID,
                account_id=acc.id, proxy_txn_id=surplus_adv.id,
                original_amount=105, currency="TWD",
                base_amount=105, base_currency="TWD",
            ),
            Transaction(
                type="proxy_in", ledger_id=led.id, user_id=TEST_USER_ID,
                account_id=acc.id, proxy_txn_id=gap_adv.id,
                original_amount=60, currency="TWD",
                base_amount=60, base_currency="TWD",
            ),
        ])
        db.flush()
        # derived amounts are base-denominated (TWD) — converted like any
        # cross-currency flow: 5×0.25 income, 40×0.25 expense
        monkeypatch.setattr(account_balance, "get_rate", lambda frm, to: "0.25")
        assert self._summary(client, acc.id) == {
            "currency": "HKD", "total_income": "1.25", "total_expense": "10.00",
        }


# ── Slice 2: lump settlement planner (deterministic, no LLM) ────────────────


class TestProxyPlanner:
    def _seed_three(self, db):
        """100 奶茶 / 250 球鞋 / 80 书 — the design §8 example shape."""
        acc = _db_account(db, "ProxyPlanAcc")
        a1 = _db_proxy_out(db, acc.id, amount=100, currency="CNY", base=100)
        a2 = _db_proxy_out(db, acc.id, amount=250, currency="CNY", base=250)
        a3 = _db_proxy_out(db, acc.id, amount=80, currency="CNY", base=80)
        return acc, a1, a2, a3

    def test_fifo_full_coverage_surplus_carrier(self, db):
        from app.services.proxy import plan_proxy_settlement
        _acc, a1, a2, a3 = self._seed_three(db)
        plan = plan_proxy_settlement(db, TEST_USER_ID, 1, Decimal("445"), "CNY")
        assert [(p.advance.id, p.amount, p.surplus) for p in plan] == [
            (a1.id, Decimal("100"), Decimal("0")),
            (a2.id, Decimal("250"), Decimal("0")),
            # 书 gets remaining 80 + surplus 15 on the LAST allocated advance
            (a3.id, Decimal("95"), Decimal("15")),
        ]
        assert sum(p.amount_base for p in plan) == Decimal("445")

    def test_partial_arrival_no_surplus(self, db):
        from app.services.proxy import plan_proxy_settlement
        _acc, a1, a2, a3 = self._seed_three(db)
        plan = plan_proxy_settlement(db, TEST_USER_ID, 1, Decimal("300"), "CNY")
        assert [(p.advance.id, p.amount, p.surplus) for p in plan] == [
            (a1.id, Decimal("100"), Decimal("0")),
            (a2.id, Decimal("200"), Decimal("0")),  # partial on the second
        ]

    def test_exact_match_wins_over_fifo(self, db):
        from app.services.proxy import plan_proxy_settlement
        _acc, a1, a2, a3 = self._seed_three(db)
        plan = plan_proxy_settlement(db, TEST_USER_ID, 1, Decimal("250"), "CNY")
        assert len(plan) == 1
        assert plan[0].advance.id == a2.id
        assert plan[0].amount == Decimal("250")
        assert plan[0].surplus == Decimal("0")

    def test_nothing_unsettled_returns_none(self, db):
        from app.services.proxy import plan_proxy_settlement
        acc = _db_account(db, "ProxyPlanDone")
        a1 = _db_proxy_out(db, acc.id, amount=100, currency="CNY", base=100)
        _db_proxy_in(db, acc.id, a1.id, amount=100)
        assert plan_proxy_settlement(db, TEST_USER_ID, 1, Decimal("50"), "CNY") is None

    def test_settled_advances_stay_settled(self, db):
        """A partially-repaid advance plans over its REMAINING, not its face."""
        from app.services.proxy import plan_proxy_settlement
        acc = _db_account(db, "ProxyPlanRem")
        a1 = _db_proxy_out(db, acc.id, amount=100, currency="CNY", base=100)
        _db_proxy_in(db, acc.id, a1.id, amount=40)
        a2 = _db_proxy_out(db, acc.id, amount=80, currency="CNY", base=80)
        plan = plan_proxy_settlement(db, TEST_USER_ID, 1, Decimal("100"), "CNY")
        # exact match on a1's remaining 60? no — total 100 ≠ 60; FIFO: 60 + 40
        assert [(p.advance.id, p.amount) for p in plan] == [
            (a1.id, Decimal("60")),
            (a2.id, Decimal("40")),
        ]


# ── Slice 2: agent record flow (runtime.chat — mirror of TestAgentRefund) ───


class _FakeLLM:
    def __init__(self, content: str):
        self.content = content

    async def ainvoke(self, messages):
        class _Resp:
            content = self.content

        return _Resp()


class _HostileGateLLM:
    """The pending gate can't see the option values it offered — on a bare
    #id it answers false and the router re-reads the #id as
    update_or_delete. The deterministic #id bypass must survive both."""

    def __init__(self, router_payloads: list[str]):
        self.router_payloads = router_payloads

    async def ainvoke(self, messages):
        system = messages[0]["content"]

        class _Resp:
            content = (
                '{"answers": false, "intent": "update_or_delete_transaction", "data": {}}'
                if "追问应答判定模块" in system else self.router_payloads.pop(0)
            )

        return _Resp()


class TestAgentProxy:
    """Seeds via its own committed session — runtime sessions close-and-
    rollback the shared StaticPool connection (MEMORY: db/client fixture
    data vanishes between chat rounds)."""

    def _seed(self, name, advances, repayments=None):
        """advances: [(amount, title, merchant, txn_date)] on ONE account."""
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
            s.add(acc)
            s.flush()
            out_ids = []
            for amount, title, merchant, dt in advances:
                tx = Transaction(
                    type="proxy_out", ledger_id=1, user_id=TEST_USER_ID,
                    account_id=acc.id, original_amount=amount, currency="CNY",
                    base_amount=amount, base_currency="CNY",
                    title=title, merchant=merchant, txn_date=dt,
                )
                s.add(tx)
                s.flush()
                out_ids.append(tx.id)
            for out_id, amount, dt in (repayments or []):
                s.add(Transaction(
                    type="proxy_in", ledger_id=1, user_id=TEST_USER_ID,
                    account_id=acc.id, proxy_txn_id=out_id,
                    original_amount=amount, currency="CNY",
                    base_amount=amount, base_currency="CNY", txn_date=dt,
                ))
            s.commit()
            return acc.id, out_ids
        finally:
            s.close()

    def _cleanup(self, acc_id):
        from app.database import SessionLocal
        from app.models.category import Category
        s = SessionLocal()
        try:
            s.query(Transaction).filter(
                (Transaction.account_id == acc_id)
                | (Transaction.proxy_txn_id.in_(
                    s.query(Transaction.id).filter(Transaction.account_id == acc_id)
                ))
            ).delete(synchronize_session=False)
            s.query(Account).filter(Account.id == acc_id).delete(synchronize_session=False)
            s.query(Category).filter(
                Category.user_id == TEST_USER_ID, Category.name == "代购收入"
            ).delete(synchronize_session=False)
            s.commit()
        finally:
            s.close()

    def _patch(self, monkeypatch, intent, data: dict):
        payload = json.dumps({
            "intent": intent, "confidence": 0.95,
            "data": data if intent not in (
                "record_transaction", "update_or_delete_transaction") else {},
            "detected_currency": None, "currency_mismatch": False,
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _FakeLLM(payload),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(data)),
        )

    async def _runtime(self):
        from app.agent.runtime import agent_runtime
        if agent_runtime.app is None:
            await agent_runtime.initialize()
        agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        return agent_runtime

    async def test_advance_records_proxy_out(self, monkeypatch):
        acc_id, _ = self._seed("AgentProxyOut", [])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_out", "amount": 100, "currency": "CNY",
            "account": "AgentProxyOut", "category": "", "title": "奶茶",
        })
        try:
            r = await rt.chat(text="帮朋友垫付了100块奶茶钱", user_id=TEST_USER_ID)
            assert "已记录代购垫付 100 CNY" in r["reply"]
            assert "代购收入" in r["reply"]
            from app.database import SessionLocal
            from app.models.category import Category
            s = SessionLocal()
            try:
                tx = s.query(Transaction).filter(
                    Transaction.account_id == acc_id, Transaction.type == "proxy_out").one()
                assert float(tx.original_amount) == 100.0
                assert tx.proxy_txn_id is None
                # first proxy txn lazily creates the fixed surplus category
                assert s.query(Category).filter(
                    Category.user_id == TEST_USER_ID, Category.name == "代购收入").count() == 1
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_repay_unique_candidate_confirm_then_record(self, monkeypatch):
        acc_id, ids = self._seed("AgentProxyR1", [(100, "奶茶", "喜茶", datetime(2026, 3, 5))])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 105, "currency": "CNY",
            "proxy_ref": "奶茶", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="他把代购的钱105转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款冲这笔垫付？")
            assert f"#{ids[0]}" in r1["reply"]
            assert "差价 +5" in r1["reply"]
            assert r1["options"][0]["value"] == "确认"

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "已记录代购回款 105 CNY" in r2["reply"]
            assert f"冲抵「奶茶」(#{ids[0]})" in r2["reply"]
            assert "差价 +5 CNY（计入「代购收入」，与汇率无关）" in r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                leg = s.query(Transaction).filter(
                    Transaction.proxy_txn_id == ids[0]).one()
                assert leg.type == "proxy_in"
                assert float(leg.original_amount) == 105.0
                # unstated account defaulted to the advance's rail
                assert leg.account_id == acc_id
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_repay_multi_candidate_pick_round_records(self, monkeypatch):
        acc_id, ids = self._seed("AgentProxyR2", [
            (100, "奶茶", "喜茶", datetime(2026, 3, 5)),
            (120, "奶茶二代", "喜茶", datetime(2026, 3, 6)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 105, "currency": "CNY",
            "proxy_ref": "奶茶", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="他把代购的钱105转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款对应哪笔垫付？")
            values = [o["value"] for o in r1["options"]]
            assert f"#{ids[0]}" in values and f"#{ids[1]}" in values

            # picking from the options IS the confirmation — records directly
            r2 = await rt.chat(text=f"#{ids[0]}", user_id=TEST_USER_ID)
            assert "已记录代购回款 105" in r2["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_repay_type_pinned_against_income_flip(self, monkeypatch):
        """A prose confirm answer re-runs the extractor, which may read it as
        income (#280's refund lesson, mirrored for proxy): the hitl pin must
        keep type=proxy_in while the confirm round is being answered. Prose
        beyond the exact yes-words re-shows the confirm (refund semantics);
        the exact word then records the LINKED proxy_in, never an income."""
        acc_id, ids = self._seed("AgentProxyPin", [(100, "奶茶", "喜茶", datetime(2026, 3, 5))])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 105, "currency": "CNY",
            "proxy_ref": "奶茶", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="他把代购的钱105转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款冲这笔垫付？")
            # hostile extractor: the prose answer reads as income
            self._patch(monkeypatch, "record_transaction", {
                "type": "income", "amount": 105, "currency": "CNY",
                "account": "", "category": "",
            })
            r2 = await rt.chat(text="对，105已经到账了", user_id=TEST_USER_ID)
            # the flow resumed at the confirm round — NOT a recorded income
            assert r2["reply"].startswith("代购回款冲这笔垫付？"), r2["reply"]
            r3 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "已记录代购回款 105" in r3["reply"]
            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.proxy_txn_id == ids[0]).count() == 1
                assert s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_pick_option_value_survives_hostile_gate(self, monkeypatch):
        acc_id, ids = self._seed("AgentProxyH", [
            (100, "奶茶", "喜茶", datetime(2026, 3, 5)),
            (120, "奶茶二代", "喜茶", datetime(2026, 3, 6)),
        ])
        rt = await self._runtime()
        record_data = {
            "type": "proxy_in", "amount": 105, "currency": "CNY",
            "proxy_ref": "奶茶", "account": "", "category": "",
        }
        hostile_update = json.dumps({
            "intent": "update_or_delete_transaction", "confidence": 0.9,
            "data": {"action": "update", "tx_id": ids[0], "updates": {"title": "误更新"}},
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM([
                # round 1's router call — the normal record routing
                json.dumps({"intent": "record_transaction", "confidence": 0.95,
                            "data": {}}),
                hostile_update,   # would only fire WITHOUT the #id bypass
            ]),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(record_data)),
        )
        try:
            r1 = await rt.chat(text="他把代购的钱105转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款对应哪笔垫付？")
            r2 = await rt.chat(text=f"#{ids[0]}", user_id=TEST_USER_ID)
            assert "已记录代购回款 105" in r2["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_same_currency_repayment_inherits_advance_rate(self, monkeypatch):
        """100 USD advance booked at 7.8 (base 780 CNY) + 100 USD repayment
        during a drift → no mismatch menu, rate inherited, surplus exactly 0."""
        from app.database import SessionLocal
        from app.models.category import Category
        s = SessionLocal()
        acc_id = None
        try:
            acc = Account(user_id=TEST_USER_ID, name="AgentProxyFX",
                          type="cash", default_currency="USD")
            s.add(acc)
            s.flush()
            acc_id = acc.id
            s.add(Transaction(
                type="proxy_out", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, original_amount=100, currency="USD",
                base_amount=780, base_currency="CNY", exchange_rate=7.8,
                title="球鞋", merchant="StockX", txn_date=datetime(2026, 3, 5),
            ))
            s.commit()
            adv_id = s.query(Transaction.id).filter(
                Transaction.account_id == acc_id, Transaction.type == "proxy_out").scalar()
        finally:
            s.close()
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 100, "currency": "USD",
            "proxy_ref": "球鞋", "account": "AgentProxyFX", "category": "",
        })
        try:
            r1 = await rt.chat(text="他把代购的100美元转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款冲这笔垫付？")
            assert "差价 +0" not in r1["reply"] or "恰好结清" in r1["reply"] or "还差" in r1["reply"]
            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "恰好结清" in r2["reply"]
            s = SessionLocal()
            try:
                leg = s.query(Transaction).filter(
                    Transaction.proxy_txn_id == adv_id).one()
                assert float(leg.exchange_rate) == 7.8
                assert float(leg.base_amount) == 780.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            if acc_id is not None:
                self._cleanup(acc_id)

    async def test_lump_settlement_plan_confirm_records_three_legs(self, monkeypatch):
        acc_id, ids = self._seed("AgentProxySettle", [
            (100, "奶茶", "喜茶", datetime(2026, 3, 1)),
            (250, "球鞋", "StockX", datetime(2026, 3, 2)),
            (80, "书", "当当", datetime(2026, 3, 3)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 445, "currency": "CNY",
            "proxy_ref": "", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="他把之前三笔的钱445一起转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("几笔一起结清，回款到了哪个账户？")

            self._patch(monkeypatch, "record_transaction", {
                "type": "proxy_in", "amount": 445, "currency": "CNY",
                "proxy_ref": "", "account": "AgentProxySettle", "category": "",
            })
            r2 = await rt.chat(text="AgentProxySettle", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("一次性结清 445 CNY")
            assert f"100 CNY → #{ids[0]} 奶茶" in r2["reply"]
            assert f"250 CNY → #{ids[1]} 球鞋" in r2["reply"]
            assert f"95 CNY → #{ids[2]} 书（含差价 15）" in r2["reply"]
            assert "差价合计 15 CNY（计入「代购收入」）" in r2["reply"]

            r3 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "已记录 3 笔代购回款" in r3["reply"]
            from app.database import SessionLocal
            from app.models.category import Category
            s = SessionLocal()
            try:
                # the bulk execute path also lazily creates the fixed category
                assert s.query(Category).filter(
                    Category.user_id == TEST_USER_ID,
                    Category.name == "代购收入").count() == 1
                legs = s.query(Transaction).filter(
                    Transaction.type == "proxy_in",
                    Transaction.account_id == acc_id).order_by(Transaction.proxy_txn_id).all()
                assert len(legs) == 3
                by_out = {leg.proxy_txn_id: leg for leg in legs}
                assert float(by_out[ids[0]].original_amount) == 100.0
                assert float(by_out[ids[1]].original_amount) == 250.0
                # the surplus carrier: remaining 80 + surplus 15
                assert float(by_out[ids[2]].original_amount) == 95.0
                assert float(by_out[ids[2]].base_amount) == 95.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_settlement_cancel_aborts(self, monkeypatch):
        acc_id, ids = self._seed("AgentProxySettleX", [
            (100, "奶茶", "喜茶", datetime(2026, 3, 1)),
            (250, "球鞋", "StockX", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 350, "currency": "CNY",
            "proxy_ref": "", "account": "AgentProxySettleX", "category": "",
        })
        try:
            r1 = await rt.chat(text="两笔的钱350一起转我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("一次性结清 350 CNY")
            r2 = await rt.chat(text="取消", user_id=TEST_USER_ID)
            assert "已取消" in r2["reply"]
            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.type == "proxy_in",
                    Transaction.account_id == acc_id).count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_close_prose_answer_survives_empty_updates_wipe(self, monkeypatch):
        """A prose yes（对/对的/嗯 — not menu words）rides the gate→extractor
        path; a hostile extractor emitting updates:{} must not wipe the
        parked {"proxy_closed": true} (the empty-dict merge skip)."""
        acc_id, ids = self._seed(
            "AgentProxyCloseW",
            [(100, "奶茶", "喜茶", datetime(2026, 3, 5))],
        )
        rt = await self._runtime()
        self._patch(monkeypatch, "update_or_delete_transaction", {
            "action": "update", "tx_id": ids[0], "updates": {"proxy_closed": True},
        })
        try:
            r1 = await rt.chat(text=f"#{ids[0]} 这笔代购剩下的他不会给了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("认赔关闭这笔代购垫付？")
            # hostile extractor: the resume output drops updates entirely
            self._patch(monkeypatch, "update_or_delete_transaction", {
                "action": "update", "tx_id": ids[0], "updates": {},
            })
            r2 = await rt.chat(text="对", user_id=TEST_USER_ID)
            assert "已认赔关闭" in r2["reply"], r2["reply"]
            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.get(Transaction, ids[0]).proxy_closed is True
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_amount_trigger_settlement_without_lump_words(self, monkeypatch):
        """445 against a unique 100 advance + another unsettled advance and
        NO lump words — the amount signal alone (445 > 2×100, ≥2 unsettled)
        must route to the plan flow (design §8: extractor 金额显著大于唯一候选)."""
        acc_id, ids = self._seed("AgentProxyT2", [
            (100, "奶茶", "喜茶", datetime(2026, 3, 1)),
            (80, "书", "当当", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 445, "currency": "CNY",
            "proxy_ref": "奶茶", "account": "AgentProxyT2", "category": "",
        })
        try:
            r1 = await rt.chat(text="他转了我445", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("一次性结清 445 CNY"), r1["reply"]
            assert f"100 CNY → #{ids[0]} 奶茶" in r1["reply"]
            assert "含差价 265" in r1["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_cross_currency_repayment_mismatch_menu_keeps_confirm_sticky(
            self, monkeypatch):
        """USD advance + HKD-stated repayment: the confirm round previews ≈ in
        base, then the HKD≠CNY mismatch menu fires — the proxy link must
        SURVIVE the intermediate rounds (sticky, no ping-pong) and record a
        linked proxy_in at the confirmed rate."""
        from app.database import SessionLocal
        s = SessionLocal()
        acc_id = None
        try:
            acc = Account(user_id=TEST_USER_ID, name="AgentProxyMM",
                          type="cash", default_currency="USD")
            s.add(acc)
            s.flush()
            acc_id = acc.id
            s.add(Transaction(
                type="proxy_out", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, original_amount=100, currency="USD",
                base_amount=780, base_currency="CNY", exchange_rate=7.8,
                title="球鞋", merchant="StockX", txn_date=datetime(2026, 3, 5),
            ))
            s.commit()
            adv_id = s.query(Transaction.id).filter(
                Transaction.account_id == acc_id, Transaction.type == "proxy_out").scalar()
        finally:
            s.close()
        rt = await self._runtime()
        self._patch(monkeypatch, "record_transaction", {
            "type": "proxy_in", "amount": 105, "currency": "HKD",
            "proxy_ref": "球鞋", "account": "AgentProxyMM", "category": "",
        })
        # deterministic rates for the preview + the mismatch ② round
        monkeypatch.setattr(
            "app.agent.graphs.nodes.txn_flows.get_rate",
            lambda a, b, on_date=None: 0.9,
        )
        try:
            r1 = await rt.chat(text="他还了105港币", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("代购回款冲这笔垫付？"), r1["reply"]
            assert "≈" in r1["reply"]  # cross-currency preview converted
            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            # the mismatch menu fires with the confirm parked (sticky)
            assert "① 保留 HKD" in r2["reply"], r2["reply"]
            r3 = await rt.chat(text="2", user_id=TEST_USER_ID)
            assert "HKD→CNY = 0.9" in r3["reply"], r3["reply"]
            r4 = await rt.chat(text="yes", user_id=TEST_USER_ID)
            assert "已记录代购回款 105 HKD" in r4["reply"], r4["reply"]
            assert f"冲抵「球鞋」(#{adv_id})" in r4["reply"]
            s = SessionLocal()
            try:
                leg = s.query(Transaction).filter(
                    Transaction.proxy_txn_id == adv_id).one()
                assert leg.type == "proxy_in"
                assert float(leg.exchange_rate) == 0.9
                assert float(leg.base_amount) == 94.5
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            if acc_id is not None:
                self._cleanup(acc_id)

    async def test_close_flow_previews_shortfall_then_applies(self, monkeypatch):
        acc_id, ids = self._seed(
            "AgentProxyClose",
            [(100, "奶茶", "喜茶", datetime(2026, 3, 5))],
        )
        # partial repayment 60 first (direct seed): shortfall 40
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            s.add(Transaction(
                type="proxy_in", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc_id, proxy_txn_id=ids[0],
                original_amount=60, currency="CNY",
                base_amount=60, base_currency="CNY", txn_date=datetime(2026, 3, 8),
            ))
            s.commit()
        finally:
            s.close()
        rt = await self._runtime()
        self._patch(monkeypatch, "update_or_delete_transaction", {
            "action": "update", "tx_id": ids[0], "updates": {"proxy_closed": True},
        })
        try:
            r1 = await rt.chat(text=f"#{ids[0]} 这笔代购剩下的他不会给了，认赔", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("认赔关闭这笔代购垫付？")
            assert "缺口 40 CNY 将计入 2026-03 支出" in r1["reply"]

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "已认赔关闭" in r2["reply"]
            s = SessionLocal()
            try:
                assert s.get(Transaction, ids[0]).proxy_closed is True
            finally:
                s.close()

            # reopen path
            self._patch(monkeypatch, "update_or_delete_transaction", {
                "action": "update", "tx_id": ids[0], "updates": {"proxy_closed": False},
            })
            r3 = await rt.chat(text=f"重开 #{ids[0]}，他又说要还了", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("重开这笔代购垫付？")
            r4 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "已重开" in r4["reply"]
            s = SessionLocal()
            try:
                assert s.get(Transaction, ids[0]).proxy_closed is False
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)


# ── Slice 2: agent reports include the derived surplus/shortfall ────────────


class TestAgentProxyReports:
    def _seed_pair(self, name, closed=False):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
            s.add(acc)
            s.flush()
            advance = Transaction(
                type="proxy_out", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, original_amount=100, currency="CNY",
                base_amount=100, base_currency="CNY", proxy_closed=closed,
                title="奶茶", txn_date=datetime(2026, 3, 5),
            )
            s.add(advance)
            s.flush()
            s.add(Transaction(
                type="proxy_in", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, proxy_txn_id=advance.id,
                original_amount=105, currency="CNY",
                base_amount=105, base_currency="CNY", txn_date=datetime(2026, 5, 10),
            ))
            s.commit()
            return acc.id, advance.id
        finally:
            s.close()

    def _cleanup(self, acc_id):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            s.query(Transaction).filter(
                (Transaction.account_id == acc_id)
                | (Transaction.proxy_txn_id.in_(
                    s.query(Transaction.id).filter(Transaction.account_id == acc_id)
                ))
            ).delete(synchronize_session=False)
            s.query(Account).filter(Account.id == acc_id).delete(synchronize_session=False)
            s.commit()
        finally:
            s.close()

    async def test_monthly_tool_adds_surplus_and_shortfall(self):
        acc_id, _adv = self._seed_pair("AgentProxyRep1")
        try:
            from app.agent.tools.analysis_tools import monthly_summary_tool
            may = json.loads(monthly_summary_tool.invoke({
                "user_id": TEST_USER_ID, "ledger_id": 1, "month": "202605"}))
            assert float(may["income_total"]) == 5.0   # crossing leg surplus
            assert float(may["expense_total"]) == 0.0
            mar = json.loads(monthly_summary_tool.invoke({
                "user_id": TEST_USER_ID, "ledger_id": 1, "month": "202603"}))
            assert float(mar["income_total"]) == 0.0
            assert float(mar["expense_total"]) == 0.0  # not closed → no shortfall
        finally:
            self._cleanup(acc_id)

    async def test_period_node_shortfall_restates_advance_month(self):
        acc_id, adv = self._seed_pair("AgentProxyRep2", closed=True)
        # closed with Σin 105 > 100 → no shortfall, surplus in May instead
        try:
            from app.agent.graphs.nodes.reports import report_period_node
            from app.agent.state import LedgerGraphState
            state = LedgerGraphState(
                text="报告", user_id=TEST_USER_ID, current_ledger_id=1,
                current_ledger_currency="CNY", current_ledger_name="TestLedger",
                preliminary_data={"type": "monthly", "period": "202605"},
            )
            reply = (await report_period_node(state))["reply"]
            assert "收入: 5.00 CNY" in reply
            state2 = LedgerGraphState(
                text="报告", user_id=TEST_USER_ID, current_ledger_id=1,
                current_ledger_currency="CNY", current_ledger_name="TestLedger",
                preliminary_data={"type": "monthly", "period": "202603"},
            )
            reply2 = (await report_period_node(state2))["reply"]
            assert "支出: 0.00 CNY" in reply2  # over-repaid → no shortfall
        finally:
            self._cleanup(acc_id)

    async def test_summary_node_counts_surplus(self):
        """report_summary_node's month window includes the derived surplus
        (same proxy_settlement_window integration as the period node)."""
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name="AgentProxySum",
                          type="cash", default_currency="CNY")
            s.add(acc)
            s.flush()
            now = datetime.utcnow()
            advance = Transaction(
                type="proxy_out", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, original_amount=100, currency="CNY",
                base_amount=100, base_currency="CNY",
                title="奶茶", txn_date=now,
            )
            s.add(advance)
            s.flush()
            s.add(Transaction(
                type="proxy_in", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, proxy_txn_id=advance.id,
                original_amount=105, currency="CNY",
                base_amount=105, base_currency="CNY", txn_date=now,
            ))
            s.commit()
            acc_id = acc.id
        finally:
            s.close()
        try:
            from app.agent.graphs.nodes.reports import report_summary_node
            from app.agent.state import LedgerGraphState
            state = LedgerGraphState(
                text="本月", user_id=TEST_USER_ID, current_ledger_id=1,
                current_ledger_currency="CNY", current_ledger_name="TestLedger",
                preliminary_data={"period": "month"},
            )
            reply = (await report_summary_node(state))["reply"]
            assert "收入: 5.00 CNY" in reply, reply
            assert "支出: 0.00 CNY" in reply
        finally:
            self._cleanup(acc_id)

    async def test_period_node_closed_shortfall_in_advance_month(self):
        acc_id, adv = self._seed_pair("AgentProxyRep3", closed=True)
        # shrink the repayment to 60 → shortfall 40 restates into March
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            leg = s.query(Transaction).filter(Transaction.proxy_txn_id == adv).one()
            leg.original_amount = 60
            leg.base_amount = 60
            leg.txn_date = datetime(2026, 3, 8)  # inside March too
            s.commit()
        finally:
            s.close()
        try:
            from app.agent.graphs.nodes.reports import report_period_node
            from app.agent.state import LedgerGraphState
            state = LedgerGraphState(
                text="报告", user_id=TEST_USER_ID, current_ledger_id=1,
                current_ledger_currency="CNY", current_ledger_name="TestLedger",
                preliminary_data={"type": "monthly", "period": "202603"},
            )
            reply = (await report_period_node(state))["reply"]
            assert "支出: 40.00 CNY" in reply
            assert "收入: 0.00 CNY" in reply
            # disclosure rows name the derived settlement (slice 4)
            assert "代购差价" not in reply  # surplus pair lives in May, not here
            assert "⚠️ 认赔缺口: 40.00 CNY（计入支出，归属垫付当月）" in reply
        finally:
            self._cleanup(acc_id)

    async def test_monthly_tool_disclosure_fields(self):
        """monthly_summary_tool carries proxy_surplus / proxy_shortfall so
        the analyst can attribute them inside income_total / expense_total
        (slice 4 disclosure)."""
        acc_id, _adv = self._seed_pair("AgentProxyRep4")
        try:
            from app.agent.tools.analysis_tools import monthly_summary_tool
            may = json.loads(monthly_summary_tool.invoke({
                "user_id": TEST_USER_ID, "ledger_id": 1, "month": "202605"}))
            assert float(may["proxy_surplus"]) == 5.0
            assert float(may["proxy_shortfall"]) == 0.0
            mar = json.loads(monthly_summary_tool.invoke({
                "user_id": TEST_USER_ID, "ledger_id": 1, "month": "202603"}))
            assert float(mar["proxy_surplus"]) == 0.0
            assert float(mar["proxy_shortfall"]) == 0.0  # not closed
        finally:
            self._cleanup(acc_id)

    async def test_period_node_disclosure_lines(self):
        """月报披露行：差价/缺口非零时点名，双零时完全不出现。"""
        acc_id, _adv = self._seed_pair("AgentProxyRep5")
        try:
            from app.agent.graphs.nodes.reports import report_period_node
            from app.agent.state import LedgerGraphState

            async def _reply(period: str) -> str:
                state = LedgerGraphState(
                    text="报告", user_id=TEST_USER_ID, current_ledger_id=1,
                    current_ledger_currency="CNY", current_ledger_name="TestLedger",
                    preliminary_data={"type": "monthly", "period": period},
                )
                return (await report_period_node(state))["reply"]

            may = await _reply("202605")
            assert "💬 代购差价: 5.00 CNY（计入收入，类别「代购收入」）" in may
            assert "认赔缺口" not in may
            mar = await _reply("202603")  # unclosed advance month: both zero
            assert "代购差价" not in mar
            assert "认赔缺口" not in mar
        finally:
            self._cleanup(acc_id)
