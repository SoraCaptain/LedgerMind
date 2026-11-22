"""Scheduled (recurring) txn rules — math, REST CRUD, scheduler, lifecycle."""

from datetime import date, datetime, timedelta

import pytest

from sqlalchemy.orm import sessionmaker

from app.models.account import Account
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.services import scheduled_txn as svc


def _join_fixture_session(db):
    """Session factory bound to the test fixture's connection — the
    service's commits become savepoints, keeping per-test rollback working
    (a pool-checkout session would commit the fixture's outer transaction)."""
    factory = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())
    return factory


# ── occurrence math (anchored derivation — no month-end drift) ────────────

class TestOccurrenceMath:
    def test_monthly_clamp_no_drift(self):
        assert svc.occurrence(date(2026, 1, 31), "monthly", 1) == date(2026, 2, 28)
        assert svc.occurrence(date(2026, 1, 31), "monthly", 2) == date(2026, 3, 31)
        assert svc.occurrence(date(2026, 1, 31), "monthly", 13) == date(2027, 2, 28)

    def test_yearly_feb29_clamps(self):
        assert svc.occurrence(date(2028, 2, 29), "yearly", 1) == date(2029, 2, 28)
        assert svc.occurrence(date(2028, 2, 29), "yearly", 4) == date(2032, 2, 29)

    def test_quarterly_weekly_daily(self):
        assert svc.occurrence(date(2026, 1, 31), "quarterly", 1) == date(2026, 4, 30)
        assert svc.occurrence(date(2026, 11, 22), "weekly", 2) == date(2026, 12, 6)
        assert svc.occurrence(date(2026, 11, 22), "daily", 5) == date(2026, 11, 27)

    def test_unknown_frequency_raises(self):
        with pytest.raises(ValueError):
            svc.occurrence(date(2026, 1, 1), "hourly", 1)

    def test_next_due_strictly_after_today(self):
        # anchor in the past → next calendar occurrence
        assert svc.compute_next_due(date(2026, 7, 10), "monthly", date(2026, 7, 15)) == date(2026, 8, 10)
        # anchor of today → one full period out (creation never back-fills)
        assert svc.compute_next_due(date(2026, 7, 15), "monthly", date(2026, 7, 15)) == date(2026, 8, 15)
        # anchor in the future → fires on the anchor day itself
        assert svc.compute_next_due(date(2026, 7, 20), "monthly", date(2026, 7, 15)) == date(2026, 7, 20)

    def test_occurrences_between(self):
        rule = ScheduledTxn(
            user_id=1, ledger_id=1, account_id=1, type="expense", frequency="monthly",
            amount=100, currency="CNY", start_date=date(2026, 1, 31),
            next_due=date(2026, 1, 31),
        )
        got = svc.occurrences_between(rule, date(2026, 1, 31), date(2026, 4, 30))
        assert got == [date(2026, 1, 31), date(2026, 2, 28),
                       date(2026, 3, 31), date(2026, 4, 30)]


# ── REST CRUD ─────────────────────────────────────────────────────────────

def _make_account(client, name="招商银行", currency="CNY"):
    resp = client.post("/api/v1/accounts/", json={"name": name, "type": "bank",
                                                  "default_currency": currency})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _make_rule(client, account_id, ledger_id=1, **over):
    payload = {
        "amount": 3500, "currency": "CNY", "frequency": "monthly",
        "account_id": account_id, "ledger_id": ledger_id, "title": "房租",
        "start_date": "2026-07-15",
    }
    payload.update(over)
    resp = client.post("/api/v1/scheduled/", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestScheduledCRUD:
    def test_create_defaults_and_next_due(self, client):
        acc = _make_account(client)
        # omitted frequency/title/start_date → monthly/empty-anchor/today
        rule = client.post("/api/v1/scheduled/", json={
            "amount": 3500, "currency": "CNY",
            "account_id": acc["id"], "ledger_id": 1}).json()
        assert rule["frequency"] == "monthly"
        assert rule["type"] == "expense"
        assert rule["title"] is None
        assert rule["start_date"] == date.today().isoformat()
        # anchor of today → first fire one period out
        assert rule["next_due"] > rule["start_date"]

    def test_create_future_anchor_fires_on_anchor_day(self, client):
        acc = _make_account(client)
        future = (date.today() + timedelta(days=10)).isoformat()
        rule = _make_rule(client, acc["id"], start_date=future)
        assert rule["next_due"] == future

    def test_create_validates(self, client):
        acc = _make_account(client)
        r = client.post("/api/v1/scheduled/", json={
            "amount": -5, "currency": "CNY", "account_id": acc["id"], "ledger_id": 1})
        assert r.status_code == 422
        r = client.post("/api/v1/scheduled/", json={
            "amount": 5, "currency": "CNY", "frequency": "hourly",
            "account_id": acc["id"], "ledger_id": 1})
        assert r.status_code == 422

    def test_foreign_ids_404(self, client, db):
        from app.models.user import User
        other = User(phone="+99990000000", name="Other", base_currency="CNY")
        db.add(other)
        db.flush()
        from app.models.ledger import Ledger
        led = Ledger(owner_id=other.id, name="OtherLedger", currency="CNY")
        db.add(led)
        db.flush()
        acc = _make_account(client)
        r = client.post("/api/v1/scheduled/", json={
            "amount": 5, "currency": "CNY", "account_id": acc["id"], "ledger_id": led.id})
        assert r.status_code == 404
        rule = _make_rule(client, acc["id"])
        r = client.put(f"/api/v1/scheduled/{rule['id']}", json={"ledger_id": led.id})
        assert r.status_code == 404

    def test_list_and_update_recompute(self, client):
        acc = _make_account(client)
        rule = _make_rule(client, acc["id"], start_date="2026-07-15")
        got = client.get("/api/v1/scheduled/").json()
        assert [g["id"] for g in got] == [rule["id"]]
        assert got[0]["account_name"] == "招商银行"
        assert got[0]["ledger_name"] == "TestLedger"

        # plain field edit: next_due untouched
        r = client.put(f"/api/v1/scheduled/{rule['id']}", json={"amount": 4000})
        assert r.json()["amount"] == 4000
        assert r.json()["next_due"] == rule["next_due"]

        # anchor edit: re-derived strictly after today
        r = client.put(f"/api/v1/scheduled/{rule['id']}",
                       json={"start_date": (date.today() + timedelta(days=5)).isoformat()})
        assert r.json()["next_due"] == (date.today() + timedelta(days=5)).isoformat()

    def test_put_explicit_null_422(self, client):
        acc = _make_account(client)
        rule = _make_rule(client, acc["id"])
        for field in ("frequency", "start_date", "amount", "account_id"):
            r = client.put(f"/api/v1/scheduled/{rule['id']}", json={field: None})
            assert r.status_code == 422, (field, r.text)

    def test_ancient_daily_anchor_422(self, client):
        acc = _make_account(client)
        r = client.post("/api/v1/scheduled/", json={
            "amount": 5, "currency": "CNY", "frequency": "daily",
            "account_id": acc["id"], "ledger_id": 1, "start_date": "2018-01-01"})
        assert r.status_code == 422
        assert "start_date" in r.json()["detail"]

    def test_delete(self, client):
        acc = _make_account(client)
        rule = _make_rule(client, acc["id"])
        r = client.delete(f"/api/v1/scheduled/{rule['id']}")
        assert r.status_code == 204
        assert client.get("/api/v1/scheduled/").json() == []


# ── scheduler ─────────────────────────────────────────────────────────────

class TestScheduler:
    def test_records_due_and_advances(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        acc = _make_account(client)
        rule = ScheduledTxn(
            user_id=1, ledger_id=1, account_id=acc["id"], category_id=None,
            type="expense", title="房租", frequency="monthly", amount=3500,
            currency="CNY", start_date=date(2026, 1, 31), next_due=date(2026, 1, 31),
        )
        db.add(rule)
        db.flush()

        n = svc.run_due_schedules(now=datetime(2026, 3, 10))
        # a stale next_due (Jan 31, never fired) catches up: Jan 31 + Feb 28
        assert n == 2
        txns = db.query(Transaction).filter(Transaction.notes.like("定时自动记账%")).all()
        assert [t.txn_date.date().isoformat() for t in txns] == ["2026-01-31", "2026-02-28"]
        assert float(txns[0].original_amount) == 3500.0
        assert txns[0].exchange_rate is None  # same currency → no rate
        db.refresh(rule)
        assert rule.next_due == date(2026, 3, 31)

    def test_catchup_cap_drops_oldest(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        acc = _make_account(client)
        rule = ScheduledTxn(
            user_id=1, ledger_id=1, account_id=acc["id"], category_id=None,
            type="expense", frequency="monthly", amount=100,
            currency="CNY", start_date=date(2025, 1, 15), next_due=date(2025, 1, 15),
        )
        db.add(rule)
        db.flush()
        # 2025-01..2026-03 = 14 occurrences; cap 6 → keeps newest 6 (2025-10..2026-03)
        n = svc.run_due_schedules(now=datetime(2026, 3, 20))
        assert n == 6
        txns = db.query(Transaction).order_by(Transaction.txn_date).all()
        assert txns[0].txn_date.date() == date(2025, 10, 15)
        db.refresh(rule)
        assert rule.next_due == date(2026, 4, 15)

    def test_cross_currency_uses_due_date_rate(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        from app.models.ledger import Ledger
        led = Ledger(owner_id=1, name="HKLedger", currency="HKD")
        db.add(led)
        db.flush()
        acc = _make_account(client, name="HSBC", currency="HKD")
        rule = ScheduledTxn(
            user_id=1, ledger_id=led.id, account_id=acc["id"], category_id=None,
            type="expense", frequency="monthly", amount=100,
            currency="USD", start_date=date(2026, 2, 10), next_due=date(2026, 2, 10),
        )
        db.add(rule)
        db.flush()
        import app.agent.tools.transactions_tools as ttools
        monkeypatch.setattr(
            ttools, "get_rate",
            lambda frm, to, on_date=None: {"2026-02-10": 7.8}.get(on_date, 7.9),
        )
        n = svc.run_due_schedules(now=datetime(2026, 2, 15))
        assert n == 1
        tx = db.query(Transaction).one()
        assert float(tx.exchange_rate) == 7.8
        assert tx.base_currency == "HKD"
        assert tx.currency == "USD"
        assert float(tx.base_amount) == 780.0
        assert tx.foreign_currency == "USD"

    def test_rate_failure_retries_next_tick(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        acc = _make_account(client)
        from app.models.ledger import Ledger
        led = Ledger(owner_id=1, name="HKLedger2", currency="HKD")
        db.add(led)
        db.flush()
        rule = ScheduledTxn(
            user_id=1, ledger_id=led.id, account_id=acc["id"], category_id=None,
            type="expense", frequency="monthly", amount=100,
            currency="USD", start_date=date(2026, 1, 10), next_due=date(2026, 1, 10),
        )
        db.add(rule)
        db.flush()
        import app.agent.tools.transactions_tools as ttools
        calls = {"n": 0}

        def dead_rate(frm, to, on_date=None):
            calls["n"] += 1
            return None

        monkeypatch.setattr(ttools, "get_rate", dead_rate)
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 0
        db.refresh(rule)
        assert rule.next_due == date(2026, 1, 10)  # unchanged — retry next tick


# ── transfers ──────────────────────────────────────────────────────────────

def _make_transfer(client, from_id, to_id, **over):
    payload = {
        "amount": 5000, "currency": "CNY", "frequency": "monthly",
        "account_id": from_id, "ledger_id": 1, "type": "transfer",
        "to_account_id": to_id, "title": "房贷自动转账",
        "start_date": "2026-07-15",
    }
    payload.update(over)
    resp = client.post("/api/v1/scheduled/", json=payload)
    return resp


class TestScheduledTransferREST:
    def test_same_currency_transfer(self, client):
        a1 = _make_account(client, "转出CNY")
        a2 = _make_account(client, "转入CNY")
        r = _make_transfer(client, a1["id"], a2["id"])
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["to_currency"] is None and body["to_amount"] is None
        assert body["to_account_name"] == "转入CNY"

    def test_same_currency_rejects_to_amount(self, client):
        a1 = _make_account(client, "转出CNY2")
        a2 = _make_account(client, "转入CNY2")
        r = _make_transfer(client, a1["id"], a2["id"], to_amount=100)
        assert r.status_code == 422
        assert "meaningless" in r.json()["detail"]

    def test_cross_currency_requires_and_stores_to_amount(self, client):
        a1 = _make_account(client, "转出CNY3")
        a2 = _make_account(client, "转入HKD3", currency="HKD")
        r = _make_transfer(client, a1["id"], a2["id"])
        assert r.status_code == 422  # missing to_amount
        assert "to_amount" in r.json()["detail"]
        r = _make_transfer(client, a1["id"], a2["id"], to_amount=5500)
        assert r.status_code == 201, r.text
        assert r.json()["to_currency"] == "HKD"
        assert float(r.json()["to_amount"]) == 5500.0

    def test_transfer_currency_must_equal_from_account(self, client):
        a1 = _make_account(client, "转出CNY4")
        a2 = _make_account(client, "转入CNY4")
        r = _make_transfer(client, a1["id"], a2["id"], currency="HKD")
        assert r.status_code == 422
        assert "转出账户货币" in r.json()["detail"]

    def test_same_account_rejected(self, client):
        a1 = _make_account(client, "自转账户")
        r = _make_transfer(client, a1["id"], a1["id"])
        assert r.status_code == 422

    def test_non_transfer_rejects_transfer_fields(self, client):
        a1 = _make_account(client, "普转A")
        a2 = _make_account(client, "普转B")
        r = client.post("/api/v1/scheduled/", json={
            "amount": 5, "currency": "CNY", "account_id": a1["id"],
            "ledger_id": 1, "to_account_id": a2["id"]})
        assert r.status_code == 422

    def test_put_transfer_currency_rejected(self, client):
        a1 = _make_account(client, "转出CNY5")
        a2 = _make_account(client, "转入CNY5")
        rule = _make_transfer(client, a1["id"], a2["id"]).json()
        r = client.put(f"/api/v1/scheduled/{rule['id']}", json={"currency": "HKD"})
        assert r.status_code == 422
        assert "account_id" in r.json()["detail"]

    def test_put_flip_transfer_to_expense_clears_fields(self, client):
        a1 = _make_account(client, "转出CNY6")
        a2 = _make_account(client, "转入CNY6")
        rule = _make_transfer(client, a1["id"], a2["id"]).json()
        r = client.put(f"/api/v1/scheduled/{rule['id']}", json={"type": "expense"})
        assert r.status_code == 200, r.text
        assert r.json()["to_account_id"] is None and r.json()["to_amount"] is None

    def test_put_flip_expense_to_transfer_requires_to_account(self, client):
        a1 = _make_account(client, "转出CNY7")
        rule = _make_rule(client, a1["id"])
        r = client.put(f"/api/v1/scheduled/{rule['id']}", json={"type": "transfer"})
        assert r.status_code == 422


class TestScheduledTransferFire:
    def _transfer_rule(self, db, from_acc, to_acc, **over):
        fields = dict(
            user_id=1, ledger_id=1, account_id=from_acc["id"],
            to_account_id=to_acc["id"], category_id=None, type="transfer",
            title="自动转账", frequency="monthly", amount=5000,
            currency=from_acc["default_currency"], start_date=date(2026, 2, 10),
            next_due=date(2026, 2, 10),
        )
        fields.update(over)
        rule = ScheduledTxn(**fields)
        db.add(rule)
        db.flush()
        return rule

    def test_same_currency_fire(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY")
        a2 = _make_account(client, "tCNY")
        rule = self._transfer_rule(db, a1, a2)
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 1
        tx = db.query(Transaction).one()
        assert tx.type == "transfer"
        assert tx.to_account_id == a2["id"]
        assert tx.to_amount is None and tx.to_currency is None
        assert tx.title == "自动转账"

    def test_cross_currency_fire_fixed_amount(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY2")
        a2 = _make_account(client, "tHKD2", currency="HKD")
        rule = self._transfer_rule(db, a1, a2, to_amount=5500, to_currency="HKD")
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 1
        tx = db.query(Transaction).one()
        assert float(tx.to_amount) == 5500.0
        assert tx.to_currency == "HKD"
        db.refresh(rule)
        assert rule.next_due == date(2026, 3, 10)

    def test_drift_structural_skip_sets_last_error(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY3")
        a2 = _make_account(client, "tCNY3")
        rule = self._transfer_rule(db, a1, a2)
        # to-account becomes an HKD account after the rule was created
        db.query(Account).filter(Account.id == a2["id"]).update(
            {"default_currency": "HKD"})
        db.flush()
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 0
        assert db.query(Transaction).count() == 0
        db.refresh(rule)
        assert rule.next_due == date(2026, 3, 10)  # advanced past the skip
        assert rule.last_error and "drifted" in rule.last_error

    def test_from_side_drift_structural_skip(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY5")
        a2 = _make_account(client, "tCNY5")
        rule = self._transfer_rule(db, a1, a2)
        db.query(Account).filter(Account.id == a1["id"]).update(
            {"default_currency": "HKD"})
        db.flush()
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 0
        assert db.query(Transaction).count() == 0
        db.refresh(rule)
        assert rule.last_error and "from-account currency" in rule.last_error

    def test_fixed_amount_snapshot_drift_structural_skip(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY6")
        a2 = _make_account(client, "tHKD6", currency="HKD")
        rule = self._transfer_rule(db, a1, a2, to_amount=5500, to_currency="HKD")
        db.query(Account).filter(Account.id == a2["id"]).update(
            {"default_currency": "USD"})
        db.flush()
        assert svc.run_due_schedules(now=datetime(2026, 2, 15)) == 0
        assert db.query(Transaction).count() == 0
        db.refresh(rule)
        assert rule.last_error and "quoted in HKD" in rule.last_error

    def test_recovery_clears_last_error(self, client, db, monkeypatch):
        monkeypatch.setattr(svc, "SessionLocal", _join_fixture_session(db))
        a1 = _make_account(client, "fCNY4")
        a2 = _make_account(client, "tCNY4")
        rule = self._transfer_rule(db, a1, a2)
        db.query(Account).filter(Account.id == a2["id"]).update(
            {"default_currency": "HKD"})
        db.flush()
        svc.run_due_schedules(now=datetime(2026, 2, 15))
        db.refresh(rule)
        assert rule.last_error
        # user fixes the account back — next fire records and clears
        db.query(Account).filter(Account.id == a2["id"]).update(
            {"default_currency": "CNY"})
        db.flush()
        assert svc.run_due_schedules(now=datetime(2026, 4, 1)) == 1
        db.refresh(rule)
        assert rule.last_error is None
        assert db.query(Transaction).count() == 1


# ── reference lifecycle (dangling-FK guards) ──────────────────────────────

class TestLifecycle:
    def test_ledger_delete_cascades_rules(self, client, db):
        from app.models.ledger import Ledger
        led = Ledger(owner_id=1, name="GoneLedger", currency="CNY")
        db.add(led)
        db.flush()
        acc = _make_account(client)
        rule = _make_rule(client, acc["id"], ledger_id=led.id)
        r = client.delete(f"/api/v1/ledgers/{led.id}")
        assert r.status_code == 204
        assert db.get(ScheduledTxn, rule["id"]) is None

    def test_account_delete_blocked_by_rule(self, client):
        acc = _make_account(client)
        _make_rule(client, acc["id"])
        r = client.delete(f"/api/v1/accounts/{acc['id']}")
        assert r.status_code == 409
        assert "scheduled" in r.json()["detail"]

    def test_account_delete_blocked_by_to_account(self, client):
        a1 = _make_account(client, "转出被引")
        a2 = _make_account(client, "转入被引")
        r = _make_transfer(client, a1["id"], a2["id"])
        assert r.status_code == 201
        resp = client.delete(f"/api/v1/accounts/{a2['id']}")
        assert resp.status_code == 409

    def test_category_delete_blocked_by_rule(self, client):
        r = client.post("/api/v1/categories/", json={"name": "房租", "type": "expense"})
        cat = r.json()
        acc = _make_account(client)
        _make_rule(client, acc["id"], category_id=cat["id"])
        r = client.delete(f"/api/v1/categories/{cat['id']}")
        assert r.status_code == 409
        assert "scheduled" in r.json()["detail"]
