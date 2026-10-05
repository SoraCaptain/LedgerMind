import json
from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.tools.accounts_tools import create_account_tool
from app.agent.tools.transactions_tools import update_transaction
from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.services.account_balance import current_balance


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_user_ledger(client):
    """Create a test user + ledger; return (user_id, ledger_id)."""
    # Since there's no /api/v1/users/ yet, create via direct DB
    # For now, just create ledger — the test can work without user (user_id is nullable)
    # We'll add proper user endpoints in S1.
    # Create an account as the "user" workaround.
    pass


def _make_account(client, name, acc_type="cash", currency="CNY"):
    r = client.post(
        "/api/v1/accounts/",
        json={"name": name, "type": acc_type, "default_currency": currency},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _make_category(client, name, cat_type="expense"):
    r = client.post(
        "/api/v1/categories/",
        json={"name": name, "type": cat_type},
    )
    assert r.status_code == 201, r.text
    return r.json()


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestTransactionCRUD:
    def test_create_cny_expense(self, client):
        acc = _make_account(client, "TxCash_CNY")
        cat = _make_category(client, "TxFood")

        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,       # ledger required
                "account_id": acc["id"],
                "category_id": cat["id"],
                "original_amount": "50.00",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["original_amount"] == "50.0000"
        assert data["currency"] == "CNY"
        assert data["base_currency"] == "CNY"
        # Same currency → exchange_rate is NULL (no conversion needed)
        assert data["exchange_rate"] is None
        assert Decimal(data["base_amount"]) == Decimal("50.0000")

    def test_create_income_transaction(self, client):
        acc = _make_account(client, "TxIncome_acc")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "income",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "10000",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["type"] == "income"

    def test_create_transfer_transaction(self, client):
        acc1 = _make_account(client, "TxFrom")
        acc2 = _make_account(client, "TxTo")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": acc1["id"],
                "to_account_id": acc2["id"],
                "original_amount": "500",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["to_account_id"] == acc2["id"]

    def test_transfer_requires_to_account(self, client):
        acc = _make_account(client, "TxTransferNoTo")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "100",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 422

    def test_create_transfer_with_to_amount(self, client):
        """Cross-currency transfer records the exact received amount;
        to_currency is derived from the destination account, not the client."""
        src = _make_account(client, "TxToAmtSrc")
        dst = _make_account(client, "TxToAmtDst", currency="USD")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": src["id"],
                "to_account_id": dst["id"],
                "original_amount": "100",
                "currency": "CNY",
                "to_amount": "12.8",
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert Decimal(data["to_amount"]) == Decimal("12.8")
        assert data["to_currency"] == "USD"

    def test_create_transfer_to_amount_same_currency_rejected(self, client):
        """to_amount is meaningless when the destination currency matches
        the transfer currency — reject instead of silently ignoring."""
        src = _make_account(client, "TxToAmtSameSrc")
        dst = _make_account(client, "TxToAmtSameDst")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": src["id"],
                "to_account_id": dst["id"],
                "original_amount": "100",
                "currency": "CNY",
                "to_amount": "100",
            },
        )
        assert resp.status_code == 422

    def test_create_to_amount_on_income_rejected(self, client):
        acc = _make_account(client, "TxToAmtIncome")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "income",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "100",
                "currency": "CNY",
                "to_amount": "12.8",
            },
        )
        assert resp.status_code == 422

    def test_create_transfer_to_amount_must_be_positive(self, client):
        src = _make_account(client, "TxToAmtZeroSrc")
        dst = _make_account(client, "TxToAmtZeroDst", currency="USD")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": src["id"],
                "to_account_id": dst["id"],
                "original_amount": "100",
                "currency": "CNY",
                "to_amount": "0",
            },
        )
        assert resp.status_code == 422

    def _make_cross_transfer(self, client):
        src = _make_account(client, "TxToAmtUpdSrc")
        dst = _make_account(client, "TxToAmtUpdDst", currency="USD")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": src["id"],
                "to_account_id": dst["id"],
                "original_amount": "100",
                "currency": "CNY",
                "to_amount": "12.8",
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json(), src, dst

    def test_update_transfer_noop_keeps_to_amount(self, client):
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"title": "renamed"})
        assert resp.status_code == 200
        assert Decimal(resp.json()["to_amount"]) == Decimal("12.8")
        assert resp.json()["to_currency"] == "USD"

    def test_update_transfer_amount_change_clears_stale_to_amount(self, client):
        """The recorded destination amount is only valid for the amount it
        was recorded against — a changed basis without a new to_amount falls
        back to conversion (NULL)."""
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"original_amount": "200"})
        assert resp.status_code == 200
        assert resp.json()["to_amount"] is None
        assert resp.json()["to_currency"] is None

    def test_update_transfer_to_account_change_clears_stale_to_amount(self, client):
        tx, _, _ = self._make_cross_transfer(client)
        new_dst = _make_account(client, "TxToAmtUpdDst2", currency="USD")
        resp = client.put(
            f"/api/v1/transactions/{tx['id']}", json={"to_account_id": new_dst["id"]}
        )
        assert resp.status_code == 200
        assert resp.json()["to_amount"] is None

    def test_update_transfer_sets_to_amount_with_derived_currency(self, client):
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"to_amount": "13.1"})
        assert resp.status_code == 200
        assert Decimal(resp.json()["to_amount"]) == Decimal("13.1")
        assert resp.json()["to_currency"] == "USD"

    def test_update_transfer_to_amount_same_currency_rejected(self, client):
        tx, _, _ = self._make_cross_transfer(client)
        cny_dst = _make_account(client, "TxToAmtUpdCny")
        resp = client.put(
            f"/api/v1/transactions/{tx['id']}",
            json={"to_account_id": cny_dst["id"], "to_amount": "5"},
        )
        assert resp.status_code == 422

    def test_update_transfer_to_amount_must_be_positive(self, client):
        """Create rejects to_amount ≤ 0 (schema); the update path must too —
        a negative value would corrupt the destination balance."""
        tx, _, _ = self._make_cross_transfer(client)
        for bad in ("0", "-5"):
            resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"to_amount": bad})
            assert resp.status_code == 422, bad

    def test_update_type_change_clears_to_amount(self, client):
        """to_amount is transfer-only; retyping the txn drops the residue."""
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"type": "expense"})
        assert resp.status_code == 200
        assert resp.json()["to_amount"] is None
        assert resp.json()["to_currency"] is None

    def test_update_currency_case_noop_keeps_to_amount(self, client):
        """The basis compare is case-safe: the schema validator upper-cases
        currency before the compare, so re-sending 'cny' for a CNY row is a
        no-op that must not clear the recorded destination amount."""
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(f"/api/v1/transactions/{tx['id']}", json={"currency": "cny"})
        assert resp.status_code == 200
        assert Decimal(resp.json()["to_amount"]) == Decimal("12.8")
        assert resp.json()["currency"] == "CNY"

    def test_update_unknown_to_account_rejected(self, client):
        tx, _, _ = self._make_cross_transfer(client)
        resp = client.put(
            f"/api/v1/transactions/{tx['id']}", json={"to_account_id": 999999}
        )
        assert resp.status_code == 404

    def test_foreign_currency_with_manual_rate(self, client):
        acc = _make_account(client, "TxUSD_acc")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "100",
                "currency": "USD",
                "exchange_rate": "7.25",  # manual rate: 1 USD = 7.25 CNY
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert Decimal(data["base_amount"]) == Decimal("725.0000")
        assert Decimal(data["exchange_rate"]) == Decimal("7.25")

    def test_nonexistent_account_returns_404(self, client):
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": 999999,
                "original_amount": "50",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 404

    def test_negative_amount_rejected(self, client):
        acc = _make_account(client, "TxNeg_acc")
        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "-50",
                "currency": "CNY",
            },
        )
        assert resp.status_code == 422

    def test_list_transactions_filter_by_account(self, client):
        acc1 = _make_account(client, "FilterAcc1")
        acc2 = _make_account(client, "FilterAcc2")
        # Create tx for acc1
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": acc1["id"],
                  "original_amount": "10", "currency": "CNY"},
        )
        # Create tx for acc2
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": acc2["id"],
                  "original_amount": "20", "currency": "CNY"},
        )
        resp = client.get(f"/api/v1/transactions/?account_id={acc1['id']}")
        assert resp.status_code == 200
        ids = [t["account_id"] for t in resp.json()]
        assert all(i == acc1["id"] for i in ids)

    def test_delete_transaction(self, client):
        acc = _make_account(client, "DelTx_acc")
        create_resp = client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": "25", "currency": "CNY"},
        )
        tx_id = create_resp.json()["id"]
        del_resp = client.delete(f"/api/v1/transactions/{tx_id}")
        assert del_resp.status_code == 204
        get_resp = client.get(f"/api/v1/transactions/{tx_id}")
        assert get_resp.status_code == 404

    def test_reports_summary(self, client):
        acc = _make_account(client, "SummaryAcc")
        client.post(
            "/api/v1/transactions/",
            json={"type": "income", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": "1000", "currency": "CNY"},
        )
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": "300", "currency": "CNY"},
        )
        resp = client.get("/api/v1/reports/summary")
        assert resp.status_code == 200
        data = resp.json()
        cny = next(g for g in data["groups"] if g["base_currency"] == "CNY")
        assert Decimal(cny["total_income"]) >= Decimal("1000")
        assert Decimal(cny["total_expense"]) >= Decimal("300")
        assert "net" in cny

    def test_reports_summary_groups_by_currency(self, client):
        """base_amount is denominated in the ledger's currency — cross-currency
        sums are meaningless, so txns land in one group per currency."""
        led = client.post(
            "/api/v1/ledgers/?user_id=1", json={"name": "TxJPY账本", "currency": "JPY"}
        ).json()
        jpy_acc = _make_account(client, "TxJPY钱包", currency="JPY")
        cny_acc = _make_account(client, "TxSummaryCNY")
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": led["id"], "account_id": jpy_acc["id"],
                  "original_amount": "63100", "currency": "JPY"},
        )
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": cny_acc["id"],
                  "original_amount": "100", "currency": "CNY"},
        )

        resp = client.get("/api/v1/reports/summary")
        groups = {g["base_currency"]: g for g in resp.json()["groups"]}
        assert Decimal(str(groups["JPY"]["total_expense"])) == Decimal("63100")
        # CNY group carries only the CNY txn — no JPY digits leak in
        assert Decimal(str(groups["CNY"]["total_expense"])) == Decimal("100")

        # ledger filter → exactly one group, in that ledger's currency
        one = client.get(f"/api/v1/reports/summary?ledger_id={led['id']}").json()
        assert [g["base_currency"] for g in one["groups"]] == ["JPY"]

    def _mk_two_currency_txns(self, client):
        """One JPY-ledger txn + one CNY-ledger txn; returns their (amount, currency)."""
        led = client.post(
            "/api/v1/ledgers/?user_id=1", json={"name": "TxJPY账本折算", "currency": "JPY"}
        ).json()
        jpy_acc = _make_account(client, "TxJPY折算钱包", currency="JPY")
        cny_acc = _make_account(client, "TxCNY折算钱包")
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": led["id"], "account_id": jpy_acc["id"],
                  "original_amount": "63100", "currency": "JPY"},
        )
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": cny_acc["id"],
                  "original_amount": "100", "currency": "CNY"},
        )
        return led

    def test_reports_summary_display_currency_converts(self, client, monkeypatch):
        self._mk_two_currency_txns(client)
        monkeypatch.setattr(
            "app.routers.reports.get_rate",
            lambda frm, to: {"JPY_HKD": 0.05, "CNY_HKD": 1.1}.get(f"{frm}_{to}", 1.0),
        )

        resp = client.get("/api/v1/reports/summary?display_currency=hkd")
        assert resp.status_code == 200
        groups = resp.json()["groups"]
        assert len(groups) == 1
        g = groups[0]
        assert g["base_currency"] == "HKD"
        assert Decimal(str(g["total_expense"])) == Decimal("63100") * Decimal("0.05") + Decimal("100") * Decimal("1.1")
        assert g["transaction_count"] == 2

    def test_reports_summary_display_currency_rate_failure_503(self, client, monkeypatch):
        self._mk_two_currency_txns(client)
        monkeypatch.setattr("app.routers.reports.get_rate", lambda frm, to: None)

        resp = client.get("/api/v1/reports/summary?display_currency=HKD")
        assert resp.status_code == 503
        assert "JPY→HKD" in resp.json()["detail"]

    def test_reports_summary_display_currency_bad_length_422(self, client):
        resp = client.get("/api/v1/reports/summary?display_currency=HK")
        assert resp.status_code == 422


class TestTxnDate:
    """txn_date = actual occurrence time (may differ from created_at when
    backfilling a past expense)."""

    def _create(self, client, account_id, **extra):
        payload = {
            "type": "expense",
            "ledger_id": 1,
            "account_id": account_id,
            "original_amount": "42",
            # ledger currency → no FX fetch (hermetic, no network)
            "currency": "CNY",
        }
        payload.update(extra)
        r = client.post("/api/v1/transactions/", json=payload)
        assert r.status_code == 201, r.text
        return r.json()

    def test_txn_date_defaults_to_now(self, client):
        acc = _make_account(client, "TxnDateDefault_acc")
        data = self._create(client, acc["id"])
        assert data["txn_date"] is not None
        # recorded now → occurrence date equals the record-entry date
        assert data["txn_date"][:10] == data["created_at"][:10]

    def test_date_only_txn_date_filled_with_recording_time(self, client):
        """A date-only txn_date keeps the given date but gets the recording
        moment's time-of-day (not midnight) — seconds precision."""
        acc = _make_account(client, "TxnDateTime_acc")
        data = self._create(client, acc["id"], txn_date="2025-12-15", original_amount="7")
        assert data["txn_date"].startswith("2025-12-15T")
        txn_t = datetime.fromisoformat(data["txn_date"])
        created_t = datetime.fromisoformat(data["created_at"])
        # time-of-day comes from the recording moment (dates differ by design)
        txn_tod = datetime.combine(txn_t.date(), txn_t.time())
        created_tod = datetime.combine(txn_t.date(), created_t.time())
        assert abs((txn_tod - created_tod).total_seconds()) <= 2

    def test_backdated_txn_filters_and_sorts_by_txn_date(self, client):
        acc = _make_account(client, "TxnDateFilter_acc")
        old = self._create(client, acc["id"], txn_date="2025-12-31")
        new = self._create(client, acc["id"])  # today

        # recorded today, occurred 2025-12-31 → Dec range must match it, not today's
        r = client.get(
            f"/api/v1/transactions/?account_id={acc['id']}"
            "&from_date=2025-12-01&to_date=2025-12-31"
        )
        assert r.status_code == 200
        ids = [t["id"] for t in r.json()]
        assert old["id"] in ids
        assert new["id"] not in ids

        # ordering follows txn_date (most recent occurrence first)
        r = client.get(f"/api/v1/transactions/?account_id={acc['id']}")
        ids = [t["id"] for t in r.json()]
        assert ids.index(new["id"]) < ids.index(old["id"])

    def test_monthly_report_groups_by_txn_date(self, client):
        acc = _make_account(client, "TxnDateMonthly_acc")
        self._create(client, acc["id"], txn_date="2025-12-15", original_amount="100")
        r = client.get("/api/v1/reports/monthly?year=2025&ledger_id=1")
        assert r.status_code == 200
        series = r.json()["series"]
        assert [s["currency"] for s in series] == ["CNY"]  # ledger 1 is CNY
        months = {m["month"]: m for m in series[0]["months"]}
        assert months[12]["expense"] == 100.0  # booked into Dec, not this month

    def test_monthly_report_groups_by_currency(self, client):
        led = client.post(
            "/api/v1/ledgers/?user_id=1", json={"name": "TxJPY月报账本", "currency": "JPY"}
        ).json()
        jpy_acc = _make_account(client, "TxJPY月报钱包", currency="JPY")
        cny_acc = _make_account(client, "TxCNY月报钱包")
        year = datetime.now().year
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": led["id"], "account_id": jpy_acc["id"],
                  "original_amount": "63100", "currency": "JPY"},
        )
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": 1, "account_id": cny_acc["id"],
                  "original_amount": "100", "currency": "CNY"},
        )

        resp = client.get(f"/api/v1/reports/monthly?year={year}")
        series = {s["currency"]: s for s in resp.json()["series"]}
        assert set(series) == {"CNY", "JPY"}
        m = datetime.now().month
        assert next(x for x in series["JPY"]["months"] if x["month"] == m)["expense"] == 63100.0
        assert next(x for x in series["CNY"]["months"] if x["month"] == m)["expense"] == 100.0

    def test_monthly_report_display_currency_converts(self, client, monkeypatch):
        led = client.post(
            "/api/v1/ledgers/?user_id=1", json={"name": "TxJPY月报折算账本", "currency": "JPY"}
        ).json()
        jpy_acc = _make_account(client, "TxJPY月报折算钱包", currency="JPY")
        year = datetime.now().year
        client.post(
            "/api/v1/transactions/",
            json={"type": "expense", "ledger_id": led["id"], "account_id": jpy_acc["id"],
                  "original_amount": "63100", "currency": "JPY"},
        )
        monkeypatch.setattr(
            "app.routers.reports.get_rate",
            lambda frm, to: 0.05 if (frm, to) == ("JPY", "HKD") else None,
        )

        resp = client.get(f"/api/v1/reports/monthly?year={year}&display_currency=HKD")
        assert resp.status_code == 200
        series = resp.json()["series"]
        assert [s["currency"] for s in series] == ["HKD"]
        m = datetime.now().month
        sep = next(x for x in series[0]["months"] if x["month"] == m)["expense"]
        assert sep == 63100.0 * 0.05

        monkeypatch.setattr("app.routers.reports.get_rate", lambda frm, to: None)
        resp = client.get(f"/api/v1/reports/monthly?year={year}&display_currency=HKD")
        assert resp.status_code == 503


class TestUpdateTransactionTool:
    """Tool-level tests for update_transaction. Uses the conftest-patched
    SessionLocal like the other tool tests; commits directly and cleans up
    its rows in a finally so other tests are unaffected."""

    def test_amount_edit_recalculates_base_amount_and_balance(self):
        account_name = "UpdateTxToolBank"
        r = json.loads(create_account_tool.invoke(
            {"name": account_name, "acc_type": "bank", "currency": settings.BASE_CURRENCY}
        ))
        assert r.get("ok"), r
        account_id = r["account_id"]

        db = SessionLocal()
        tx = None
        try:
            ledger = db.query(Ledger).first()
            assert ledger is not None
            tx = Transaction(
                type=TransactionType.expense,
                user_id=1,
                ledger_id=ledger.id,
                account_id=account_id,
                original_amount=Decimal("100"),
                currency=settings.BASE_CURRENCY,  # base currency → no FX network call
                base_amount=Decimal("100"),
                base_currency=settings.BASE_CURRENCY,
            )
            db.add(tx)
            db.commit()
            tx_id = tx.id

            result = json.loads(update_transaction.invoke({"tx_id": tx_id, "original_amount": 250}))
            assert result.get("ok"), result

            db.expire_all()
            persisted = db.get(Transaction, tx_id)
            assert persisted.base_amount == Decimal("250")

            account = db.get(Account, account_id)
            assert account is not None
            assert current_balance(db, account) == Decimal("-250")  # 0 opening - 250 expense
        finally:
            # This test commits durably; remove its rows so other tests
            # (e.g. /reports/summary) don't see this flow.
            if tx is not None and tx.id is not None:
                db.delete(db.get(Transaction, tx.id))
            account = db.get(Account, account_id)
            if account is not None:
                db.delete(account)
            db.commit()
            db.close()
