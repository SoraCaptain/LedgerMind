"""PUT /transactions/{id}: ledger moves + merchant/notes editing.

Moving a txn to another ledger re-denominates its base conversion against
the new ledger's currency (create-path conventions): same-currency moves
just relink; cross-currency moves recompute exchange_rate/base_amount and
sync the foreign-currency markers. Adjustments are account-scoped and reject
ledger changes.
"""

from decimal import Decimal

import pytest

import app.routers.transactions as tx_router
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType


@pytest.fixture()
def hkd_ledger(db):
    led = Ledger(owner_id=1, name="港币账本LT", currency="HKD")
    db.add(led)
    db.commit()
    return led


@pytest.fixture()
def cny_ledger2(db):
    led = Ledger(owner_id=1, name="人民币账本2LT", currency="CNY")
    db.add(led)
    db.commit()
    return led


def _mk_account(db, name="LT钱包", currency="CNY") -> int:
    acc = Account(user_id=1, name=name, type="cash", default_currency=currency)
    db.add(acc)
    db.commit()
    return acc.id


def _mk_txn(db, **kw) -> int:
    defaults = dict(
        type=TransactionType.expense, ledger_id=1, user_id=1,
        original_amount=Decimal("100"), currency="CNY",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )
    tx = Transaction(**{**defaults, **kw})
    db.add(tx)
    db.commit()
    return tx.id


def test_move_same_currency_ledger_only_relinks(client, db, cny_ledger2):
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": cny_ledger2.id})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ledger_id"] == cny_ledger2.id
    assert body["base_amount"] == "100" or Decimal(body["base_amount"]) == Decimal("100")
    assert body["exchange_rate"] is None


def test_move_cross_currency_switches_amount_currency(client, db, hkd_ledger, monkeypatch):
    """账本跨币种切换 → 金额货币跟着切换（数值不变，折算清空）——不折算数值。"""
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": hkd_ledger.id})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ledger_id"] == hkd_ledger.id
    assert body["currency"] == "HKD"          # amount currency followed the ledger
    assert Decimal(body["original_amount"]) == Decimal("100")  # numeral kept
    assert body["base_currency"] == "HKD"
    assert body["exchange_rate"] is None      # no conversion needed anymore
    assert Decimal(body["base_amount"]) == Decimal("100")
    assert body["foreign_currency"] is None
    assert body["foreign_currency_rate"] is None


def test_move_to_txn_currency_ledger_clears_conversion(client, db, monkeypatch):
    # no rate should ever be needed
    monkeypatch.setattr(tx_router, "get_rate", lambda f, t: None)
    acc = _mk_account(db)
    jpy_ledger = Ledger(owner_id=1, name="日元账本LT", currency="JPY")
    db.add(jpy_ledger)
    db.commit()
    tx_id = _mk_txn(
        db, account_id=acc, currency="JPY",
        exchange_rate=Decimal("0.048"), base_amount=Decimal("4.8"),
    )
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": jpy_ledger.id})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["base_currency"] == "JPY"
    assert body["exchange_rate"] is None
    assert Decimal(body["base_amount"]) == Decimal("100")
    assert body["foreign_currency"] is None
    assert body["foreign_currency_rate"] is None


def test_move_adjustment_rejected(client, db):
    acc = _mk_account(db, currency="JPY")
    tx_id = _mk_txn(
        db, type=TransactionType.adjustment, ledger_id=None, account_id=acc,
        currency="JPY", base_currency="JPY",
    )
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": 1})
    assert resp.status_code == 422
    assert "adjustment" in resp.json()["detail"]


def test_move_needs_no_rate_even_when_unavailable(client, db, hkd_ledger, monkeypatch):
    """Ledger moves never fetch a rate anymore — the amount currency follows
    the new ledger, so no conversion is involved."""
    monkeypatch.setattr(tx_router, "get_rate", lambda f, t: None)
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": hkd_ledger.id})
    assert resp.status_code == 200, resp.text
    assert resp.json()["currency"] == "HKD"


def test_explicit_currency_change_still_needs_rate(client, db, monkeypatch):
    """Explicitly changing the currency to a foreign one still fetches a rate;
    an unfetchable one returns 503 with nothing written."""
    monkeypatch.setattr(tx_router, "get_rate", lambda f, t: None)
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"currency": "USD"})
    assert resp.status_code == 503
    db.refresh_expunge = None
    got = db.get(Transaction, tx_id)
    db.refresh(got)
    assert got.currency == "CNY"


def test_move_to_missing_ledger_404(client, db):
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": 99999})
    assert resp.status_code == 404


def test_null_ledger_rejected_for_non_adjustment(client, db):
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"ledger_id": None})
    assert resp.status_code == 422


def test_merchant_and_notes_editable_and_clearable(client, db):
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc, merchant="旧商户", notes="旧备注")
    resp = client.put(
        f"/api/v1/transactions/{tx_id}", json={"merchant": "新商户", "notes": "新备注"}
    )
    assert resp.status_code == 200
    assert resp.json()["merchant"] == "新商户"
    assert resp.json()["notes"] == "新备注"

    resp = client.put(f"/api/v1/transactions/{tx_id}", json={"merchant": "", "notes": ""})
    assert resp.status_code == 200
    assert resp.json()["merchant"] == ""
    assert resp.json()["notes"] == ""


def test_amount_and_ledger_change_combined(client, db, hkd_ledger):
    """Amount edit + cross-currency ledger move: currency follows the ledger,
    so the new numeral lands as-is in the new currency."""
    acc = _mk_account(db)
    tx_id = _mk_txn(db, account_id=acc)
    resp = client.put(
        f"/api/v1/transactions/{tx_id}",
        json={"ledger_id": hkd_ledger.id, "original_amount": "200"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["original_amount"]) == Decimal("200")
    assert body["currency"] == "HKD"
    assert Decimal(body["base_amount"]) == Decimal("200")
    assert body["base_currency"] == "HKD"
