"""Token enforcement — every business endpoint must reject unauthenticated
requests and ignore client-supplied identity (user_id params/body fields).

Regression guard for the public-internet exposure fix: previously ALL
business routers trusted `?user_id=` from the client.
"""

from decimal import Decimal

from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.models.user import User

from tests.conftest import TEST_USER_ID, token_for

# Representative endpoints across all routers — one write + one read each
_PROTECTED_GETS = [
    "/api/v1/transactions/",
    "/api/v1/accounts/",
    "/api/v1/ledgers/",
    "/api/v1/categories/",
    "/api/v1/budgets/",
    "/api/v1/reports/summary",
    "/api/v1/reports/balance",
    "/api/v1/reports/monthly?year=2026",
    "/api/v1/agent/history",
    "/api/v1/agent/history/dates",
    "/api/v1/users/me",
    "/api/v1/auth/me",
]
_PROTECTED_WRITES = [
    ("post", "/api/v1/transactions/", {"type": "expense", "ledger_id": 1, "account_id": 1, "original_amount": 1, "currency": "CNY"}),
    ("post", "/api/v1/accounts/", {"name": "X", "type": "bank", "default_currency": "CNY"}),
    ("post", "/api/v1/ledgers/", {"name": "X", "currency": "CNY"}),
    ("post", "/api/v1/categories/", {"name": "X", "type": "expense"}),
    ("post", "/api/v1/agent/chat", {"text": "hi"}),
    ("post", "/api/v1/upload/", None),  # multipart — handled specially below
    ("post", "/api/v1/users/me/avatar", None),  # multipart — handled specially below
    ("post", "/api/v1/currencies/", {"code": "XYZ", "name": "X"}),
    ("put", "/api/v1/users/me", {"name": "n"}),
]


def test_missing_token_rejected_everywhere(client):
    for url in _PROTECTED_GETS:
        resp = client.get(url, headers={"Authorization": ""})
        assert resp.status_code == 401, f"{url} did not require auth: {resp.status_code}"
    for method, url, body in _PROTECTED_WRITES:
        kwargs = {"headers": {"Authorization": ""}}
        if url.endswith("/upload/") or url.endswith("/avatar"):
            kwargs["files"] = {"file": ("a.jpg", b"\xff\xd8\xff", "image/jpeg")}
        elif body is not None:
            kwargs["json"] = body
        resp = getattr(client, method)(url, **kwargs)
        assert resp.status_code == 401, f"{method} {url} did not require auth: {resp.status_code}"


def test_garbage_token_rejected(client):
    resp = client.get("/api/v1/transactions/", headers={"Authorization": "Bearer bogus"})
    assert resp.status_code == 401


def test_webhook_disabled_by_default(client):
    """signal-cli is decommissioned — the forgeable webhook must be absent."""
    resp = client.post("/api/v1/webhook/signal", json={"envelope": {"source": "+0000", "dataMessage": {"message": "hi"}}})
    assert resp.status_code == 404


def test_cross_user_transaction_isolation(client, db):
    """user 2's txns are invisible to user 1's token — even via ?user_id=2."""
    stranger = User(phone="+88800000001", name="Stranger")
    db.add(stranger)
    db.flush()
    acc = Account(user_id=stranger.id, name="StrAcc", type="cash", default_currency="CNY")
    db.add(acc)
    db.flush()
    tx = Transaction(
        type=TransactionType.expense, ledger_id=1, user_id=stranger.id, account_id=acc.id,
        original_amount=10, currency="CNY", base_amount=10, base_currency="CNY",
    )
    db.add(tx)
    db.commit()

    # list is scoped to the token user
    assert client.get("/api/v1/transactions/").json() == []
    assert client.get("/api/v1/transactions/?user_id=2").json() == []
    # object access → 404 (not 403, to avoid leaking existence)
    assert client.get(f"/api/v1/transactions/{tx.id}").status_code == 404
    assert client.delete(f"/api/v1/transactions/{tx.id}").status_code == 404
    assert client.put(
        f"/api/v1/transactions/{tx.id}", json={"original_amount": 99}
    ).status_code == 404


def test_body_user_id_is_ignored(client, db):
    """A user_id in the body must not override token identity."""
    before = client.get("/api/v1/accounts/").json()
    resp = client.post(
        "/api/v1/accounts/",
        params={"user_id": 999},  # ignored no-op too
        json={"name": "BodyIdAcc", "type": "bank", "default_currency": "CNY", "user_id": 999},
    )
    assert resp.status_code == 201, resp.text
    mine = client.get("/api/v1/accounts/").json()
    assert len(mine) == len(before) + 1  # created for ME (token user), not 999
    # and user 999's list (different token) doesn't contain it
    stranger = User(phone="+88800000002")
    db.add(stranger)
    db.flush()
    resp = client.get(
        "/api/v1/accounts/",
        headers={"Authorization": f"Bearer {token_for(stranger.id)}"},
    )
    assert all(a["name"] != "BodyIdAcc" for a in resp.json())


def test_attachments_of_other_user_404(client, db):
    """Attachment endpoints scope to the txn's owner."""
    stranger = User(phone="+88800000003")
    db.add(stranger)
    db.flush()
    acc = Account(user_id=stranger.id, name="StrAttAcc", type="cash", default_currency="CNY")
    db.add(acc)
    db.flush()
    tx = Transaction(
        type=TransactionType.expense, ledger_id=1, user_id=stranger.id, account_id=acc.id,
        original_amount=1, currency="CNY", base_amount=1, base_currency="CNY",
    )
    db.add(tx)
    db.commit()
    assert client.get(f"/api/v1/transactions/{tx.id}/attachments").status_code == 404
    assert client.post(
        f"/api/v1/transactions/{tx.id}/attachments",
        files=[("files", ("a.jpg", b"\xff\xd8\xff\xe0", "image/jpeg"))],
    ).status_code == 404
