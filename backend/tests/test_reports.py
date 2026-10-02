"""Tests for the reports endpoints — user scoping and unified balance."""

from app.core.config import settings
from app.models.ledger import Ledger
from app.models.user import User


def _make_account(client, name: str, user_id: int, balance: str | None = None, currency: str = "CNY"):
    """Create an account owned by ``user_id`` via the accounts API."""
    payload = {"name": name, "type": "bank", "default_currency": currency}
    if balance is not None:
        payload["balance"] = balance
    resp = client.post(
        "/api/v1/accounts/",
        params={"user_id": user_id},
        json=payload,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestReportsBalance:
    def test_balance_scoped_to_user(self, client, db):
        # Resolve the session-seeded user rather than hardcoding id 1
        seeded_user = db.query(User).first()
        assert seeded_user is not None

        other_user = User(phone="+11111111111", name="OtherUser", base_currency="CNY")
        db.add(other_user)
        db.flush()

        mine = _make_account(client, "BalanceMine", seeded_user.id)
        theirs = _make_account(client, "BalanceTheirs", other_user.id)

        # Default request must only return the seeded user's accounts
        resp = client.get("/api/v1/reports/balance")
        assert resp.status_code == 200
        rows = resp.json()
        account_ids = {row["account_id"] for row in rows}
        assert mine["id"] in account_ids
        assert theirs["id"] not in account_ids

        # Explicit user_id must return only the other user's accounts
        resp = client.get(f"/api/v1/reports/balance?user_id={other_user.id}")
        assert resp.status_code == 200
        rows = resp.json()
        assert {row["account_id"] for row in rows} == {theirs["id"]}

    def test_balance_is_opening_plus_transaction_flows(self, client, db):
        # Resolve the session-seeded user/ledger rather than hardcoding ids
        seeded_user = db.query(User).first()
        seeded_ledger = db.query(Ledger).first()
        assert seeded_user is not None and seeded_ledger is not None

        # Opening/manual balance of 100 on the stored column
        account = _make_account(client, "UnifiedBalanceAcc", seeded_user.id, balance="100")

        # Use the ledger's currency so _compute_base_amount does not hit the network
        base_currency = seeded_ledger.currency
        for tx_type, amount in (("income", "50"), ("expense", "20")):
            resp = client.post(
                "/api/v1/transactions/",
                params={"user_id": seeded_user.id},
                json={
                    "type": tx_type,
                    "ledger_id": seeded_ledger.id,
                    "account_id": account["id"],
                    "original_amount": amount,
                    "currency": base_currency,
                },
            )
            assert resp.status_code == 201, resp.text

        resp = client.get("/api/v1/reports/balance", params={"user_id": seeded_user.id})
        assert resp.status_code == 200
        row = next(r for r in resp.json() if r["account_id"] == account["id"])
        assert row["balance"] == 130.0  # 100 opening + 50 income - 20 expense
        # Labeled with the account's own currency, not the global base
        assert row["balance_currency"] == account["default_currency"] == "CNY"

    def test_balance_currency_filter(self, client, db):
        seeded_user = db.query(User).first()
        assert seeded_user is not None

        _make_account(client, "BalFilterCNY", seeded_user.id)
        hkd = _make_account(client, "BalFilterHKD", seeded_user.id, currency="HKD")

        resp = client.get(
            "/api/v1/reports/balance",
            params={"user_id": seeded_user.id, "currency": "hkd"},
        )
        assert resp.status_code == 200
        assert {r["account_id"] for r in resp.json()} == {hkd["id"]}

        resp = client.get(
            "/api/v1/reports/balance",
            params={"user_id": seeded_user.id, "currency": "XX"},
        )
        assert resp.status_code == 422

    def test_balance_display_currency_converts(self, client, db, monkeypatch):
        seeded_user = db.query(User).first()
        assert seeded_user is not None

        _make_account(client, "BalConvCNY", seeded_user.id, balance="100")
        _make_account(client, "BalConvHKD", seeded_user.id, balance="50", currency="HKD")
        monkeypatch.setattr(
            "app.routers.reports.get_rate",
            lambda frm, to: {("CNY", "JPY"): 1.1, ("HKD", "JPY"): 20.0}.get((frm, to)),
        )

        resp = client.get(
            "/api/v1/reports/balance",
            params={"user_id": seeded_user.id, "display_currency": "JPY"},
        )
        assert resp.status_code == 200
        rows = {r["account_name"]: r for r in resp.json()}
        # converted at the live rate; native currency preserved
        assert rows["BalConvCNY"]["balance"] == 110.0
        assert rows["BalConvCNY"]["balance_currency"] == "JPY"
        assert rows["BalConvCNY"]["default_currency"] == "CNY"
        assert rows["BalConvHKD"]["balance"] == 1000.0
        assert rows["BalConvHKD"]["balance_currency"] == "JPY"

        monkeypatch.setattr("app.routers.reports.get_rate", lambda frm, to: None)
        resp = client.get(
            "/api/v1/reports/balance",
            params={"user_id": seeded_user.id, "display_currency": "JPY"},
        )
        assert resp.status_code == 503
