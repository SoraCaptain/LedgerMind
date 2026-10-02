"""Tests for the reports endpoints — user scoping and unified balance."""

from app.core.config import settings
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.user import User


def _make_account(client, name: str, balance: str | None = None, currency: str = "CNY"):
    """Create an account for the token (seeded test) user via the accounts API.
    A user_id param is ignored — identity comes from the Bearer token."""
    payload = {"name": name, "type": "bank", "default_currency": currency}
    if balance is not None:
        payload["balance"] = balance
    resp = client.post(
        "/api/v1/accounts/",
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
        theirs = Account(
            user_id=other_user.id, name="BalanceTheirs", type="bank", default_currency="CNY"
        )
        db.add(theirs)
        db.commit()

        mine = _make_account(client, "BalanceMine")

        # The token user's balance must not include another user's accounts
        resp = client.get("/api/v1/reports/balance")
        assert resp.status_code == 200
        rows = resp.json()
        account_ids = {row["account_id"] for row in rows}
        assert mine["id"] in account_ids
        assert theirs.id not in account_ids

    def test_balance_is_opening_plus_transaction_flows(self, client, db):
        # Resolve the session-seeded user/ledger rather than hardcoding ids
        seeded_user = db.query(User).first()
        seeded_ledger = db.query(Ledger).first()
        assert seeded_user is not None and seeded_ledger is not None

        # Opening/manual balance of 100 on the stored column
        account = _make_account(client, "UnifiedBalanceAcc", balance="100")

        # Use the ledger's currency so _compute_base_amount does not hit the network
        base_currency = seeded_ledger.currency
        for tx_type, amount in (("income", "50"), ("expense", "20")):
            resp = client.post(
                "/api/v1/transactions/",
                json={
                    "type": tx_type,
                    "ledger_id": seeded_ledger.id,
                    "account_id": account["id"],
                    "original_amount": amount,
                    "currency": base_currency,
                },
            )
            assert resp.status_code == 201, resp.text

        resp = client.get("/api/v1/reports/balance")
        assert resp.status_code == 200
        row = next(r for r in resp.json() if r["account_id"] == account["id"])
        assert row["balance"] == 130.0  # 100 opening + 50 income - 20 expense
        # Labeled with the account's own currency, not the global base
        assert row["balance_currency"] == account["default_currency"] == "CNY"

    def test_balance_currency_filter(self, client, db):
        seeded_user = db.query(User).first()
        assert seeded_user is not None

        _make_account(client, "BalFilterCNY")
        hkd = _make_account(client, "BalFilterHKD", currency="HKD")

        resp = client.get(
            "/api/v1/reports/balance",
            params={"currency": "hkd"},
        )
        assert resp.status_code == 200
        assert {r["account_id"] for r in resp.json()} == {hkd["id"]}

        resp = client.get(
            "/api/v1/reports/balance",
            params={"currency": "XX"},
        )
        assert resp.status_code == 422

    def test_balance_display_currency_converts(self, client, db, monkeypatch):
        seeded_user = db.query(User).first()
        assert seeded_user is not None

        _make_account(client, "BalConvCNY", balance="100")
        _make_account(client, "BalConvHKD", balance="50", currency="HKD")
        monkeypatch.setattr(
            "app.routers.reports.get_rate",
            lambda frm, to: {("CNY", "JPY"): 1.1, ("HKD", "JPY"): 20.0}.get((frm, to)),
        )

        resp = client.get(
            "/api/v1/reports/balance",
            params={"display_currency": "JPY"},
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
            params={"display_currency": "JPY"},
        )
        assert resp.status_code == 503
