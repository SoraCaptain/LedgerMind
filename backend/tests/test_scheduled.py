"""Scheduled (recurring) txn rules — math, REST CRUD, scheduler, lifecycle."""

from datetime import date, datetime, timedelta

import pytest

from sqlalchemy.orm import sessionmaker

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

    def test_category_delete_blocked_by_rule(self, client):
        r = client.post("/api/v1/categories/", json={"name": "房租", "type": "expense"})
        cat = r.json()
        acc = _make_account(client)
        _make_rule(client, acc["id"], category_id=cat["id"])
        r = client.delete(f"/api/v1/categories/{cat['id']}")
        assert r.status_code == 409
        assert "scheduled" in r.json()["detail"]
