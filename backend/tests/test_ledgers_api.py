"""Ledger API — ownership enforcement (PUT/DELETE) + safe-delete guard.

Uses the shared `client` + `db` fixtures (SQLite in-memory); rows seeded via
`db` are visible to the endpoint because both share the same session and the
fixture rolls everything back.
"""

from decimal import Decimal

from app.models.account import Account
from app.models.budget import Budget, BudgetAlert
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User


def _mk_foreign_ledger(db, name: str, currency: str = "CNY") -> Ledger:
    """Seed a ledger owned by ANOTHER user (direct DB) for isolation tests."""
    stranger = User(phone=f"+999000{name[-4:]}")
    db.add(stranger)
    db.flush()
    ledger = Ledger(owner_id=stranger.id, name=name, currency=currency)
    db.add(ledger)
    db.commit()
    db.refresh(ledger)
    return ledger


def _create_ledger(client, name: str, currency: str = "CNY") -> dict:
    resp = client.post(
        f"/api/v1/ledgers/?user_id=1",
        json={"name": name, "currency": currency},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ── PUT /ledgers/{id} ────────────────────────────────────────────────────────

def test_rename_ledger(client):
    ledger = _create_ledger(client, "APILedgerRename")
    resp = client.put(
        f"/api/v1/ledgers/{ledger['id']}?user_id=1",
        json={"name": "新名字"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "新名字"


def test_rename_currency_change_rejected(client):
    ledger = _create_ledger(client, "APILedgerCurrency", currency="CNY")
    resp = client.put(
        f"/api/v1/ledgers/{ledger['id']}?user_id=1",
        json={"name": "APILedgerCurrencyNew", "currency": "USD"},
    )
    assert resp.status_code == 422, resp.text


def test_rename_requires_ownership(client, db):
    """Renaming another user's ledger with my token → 404 (identity is
    token-based; a user_id query param is ignored)."""
    ledger = _mk_foreign_ledger(db, "APILedgerOwner")
    resp = client.put(
        f"/api/v1/ledgers/{ledger.id}?user_id=2",
        json={"name": "APILedgerStolen"},
    )
    assert resp.status_code == 404, resp.text
    db.refresh(ledger)
    assert ledger.name == "APILedgerOwner"


def test_rename_duplicate_name_conflict(client):
    a = _create_ledger(client, "APILedgerDupA")
    b = _create_ledger(client, "APILedgerDupB")
    resp = client.put(
        f"/api/v1/ledgers/{b['id']}?user_id=1",
        json={"name": "APILedgerDupA"},
    )
    assert resp.status_code == 409, resp.text
    assert b["name"] == "APILedgerDupB"


def test_rename_empty_name_rejected(client):
    ledger = _create_ledger(client, "APILedgerEmpty")
    resp = client.put(
        f"/api/v1/ledgers/{ledger['id']}?user_id=1",
        json={"name": "   "},
    )
    assert resp.status_code == 422, resp.text


# ── DELETE /ledgers/{id} ─────────────────────────────────────────────────────

def test_delete_requires_ownership(client, db):
    ledger = _mk_foreign_ledger(db, "APILedgerDelOwner")
    resp = client.delete(f"/api/v1/ledgers/{ledger.id}?user_id=2")
    assert resp.status_code == 404, resp.text
    listed = client.get("/api/v1/ledgers/?user_id=1").json()
    assert not any(l["id"] == ledger.id for l in listed)


def test_delete_empty_ledger(client):
    ledger = _create_ledger(client, "APILedgerDelEmpty")
    resp = client.delete(f"/api/v1/ledgers/{ledger['id']}?user_id=1")
    assert resp.status_code == 204, resp.text
    listed = client.get("/api/v1/ledgers/?user_id=1").json()
    assert all(l["id"] != ledger["id"] for l in listed)


def test_delete_ledger_with_transactions_rejected(client, db):
    ledger = _create_ledger(client, "APILedgerWithTx")
    account = Account(
        user_id=1,
        name="APIAcctWithTx",
        type="cash",
        default_currency="CNY",
        balance=Decimal("0.00"),
    )
    db.add(account)
    db.flush()
    txn = Transaction(
        user_id=1,
        ledger_id=ledger["id"],
        account_id=account.id,
        type="expense",
        original_amount=Decimal("10"),
        currency="CNY",
        base_amount=Decimal("10"),
        base_currency="CNY",
    )
    db.add(txn)
    db.flush()

    resp = client.delete(f"/api/v1/ledgers/{ledger['id']}?user_id=1")
    assert resp.status_code == 409, resp.text
    assert db.get(Ledger, ledger["id"]) is not None
    assert db.get(Transaction, txn.id) is not None


def test_delete_ledger_with_budget_rejected(client, db):
    ledger = _create_ledger(client, "APILedgerWithBudget")
    budget = Budget(
        user_id=1,
        ledger_id=ledger["id"],
        period="202601",
        total_limit=Decimal("1000"),
        per_category_limits={},
    )
    alert = BudgetAlert(
        user_id=1,
        ledger_id=ledger["id"],
        period="202601",
        category="饮食",
        used_amount=Decimal("100"),
        limit_amount=Decimal("80"),
    )
    db.add(budget)
    db.add(alert)
    db.flush()
    budget_id, alert_id = budget.id, alert.id

    resp = client.delete(f"/api/v1/ledgers/{ledger['id']}?user_id=1")
    assert resp.status_code == 204, resp.text
    assert db.get(Ledger, ledger["id"]) is None
    assert db.get(Budget, budget_id) is None      # cascaded
    assert db.get(BudgetAlert, alert_id) is None  # cascaded
