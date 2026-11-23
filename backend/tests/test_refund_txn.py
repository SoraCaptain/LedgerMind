"""Refund transaction — DB invariants + REST surface + the agent record
flow (resolution → HITL confirm → linked record).
"""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.agent.tools.analysis_tools import monthly_summary_tool
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction

TEST_USER_ID = 1  # seeded by conftest; ledger 1 likewise


def _db_account(db, name: str) -> Account:
    acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="HKD")
    db.add(acc)
    db.flush()
    return acc


def _db_expense(db, account_id: int, amount=100, ledger_id=1, title="原支出") -> Transaction:
    tx = Transaction(
        type="expense", ledger_id=ledger_id, user_id=TEST_USER_ID,
        account_id=account_id, original_amount=amount, currency="HKD",
        base_amount=amount, base_currency="HKD", title=title,
    )
    db.add(tx)
    db.flush()
    return tx


class TestRefundLinkConstraint:
    def test_refund_without_link_rejected(self, db):
        acc = _db_account(db, "RefundNoLink")
        _db_expense(db, acc.id)
        refund = Transaction(
            type="refund", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=97, currency="HKD",
            base_amount=97, base_currency="HKD",
        )
        db.add(refund)
        with pytest.raises(IntegrityError, match="refund_link"):
            db.flush()
        db.rollback()

    def test_non_refund_with_link_rejected(self, db):
        acc = _db_account(db, "RefundBadLink")
        original = _db_expense(db, acc.id)
        echo = Transaction(
            type="expense", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=50, currency="HKD",
            base_amount=50, base_currency="HKD", refunded_txn_id=original.id,
        )
        db.add(echo)
        with pytest.raises(IntegrityError, match="refund_link"):
            db.flush()
        db.rollback()

    def test_refund_with_link_persists(self, db):
        acc = _db_account(db, "RefundOk")
        original = _db_expense(db, acc.id)
        refund = Transaction(
            type="refund", ledger_id=1, user_id=TEST_USER_ID,
            account_id=acc.id, original_amount=97, currency="HKD",
            base_amount=97, base_currency="HKD", refunded_txn_id=original.id,
        )
        db.add(refund)
        db.flush()
        assert refund.refunded_txn.id == original.id
        assert refund.refunded_txn.type == "expense"


# ── REST surface ────────────────────────────────────────────────────────────


def _account_via_api(client, name, currency="CNY"):
    r = client.post("/api/v1/accounts/", json={"name": name, "type": "cash", "default_currency": currency})
    assert r.status_code == 201, r.text
    return r.json()


def _category_via_api(client, name="购物"):
    r = client.post("/api/v1/categories/", json={"name": name, "type": "expense"})
    assert r.status_code == 201, r.text
    return r.json()


def _expense_via_api(client, account_id, amount=100, ledger_id=1, currency="CNY",
                     title="Amazon 订单", merchant="Amazon", category_id=None, **extra):
    payload = {
        "type": "expense", "ledger_id": ledger_id, "account_id": account_id,
        "original_amount": amount, "currency": currency,
        "title": title, "merchant": merchant, **extra,
    }
    if category_id is not None:
        payload["category_id"] = category_id
    r = client.post("/api/v1/transactions", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def _refund_via_api(client, account_id, refunded_txn_id, amount=97, ledger_id=1, **extra):
    r = client.post(
        "/api/v1/transactions",
        json={
            "type": "refund", "ledger_id": ledger_id, "account_id": account_id,
            "refunded_txn_id": refunded_txn_id,
            "original_amount": amount, "currency": "CNY", **extra,
        },
    )
    return r


class TestRefundRestCreate:
    def test_happy_path_copies_snapshot(self, db, client):
        acc = _account_via_api(client, "RefundRestAcc")
        cat = _category_via_api(client)
        original = _expense_via_api(client, acc["id"], category_id=cat["id"])
        r = _refund_via_api(client, acc["id"], original["id"], amount=97)
        assert r.status_code == 201, r.text
        refund = r.json()
        assert refund["refunded_txn_id"] == original["id"]
        # snapshot defaults: omitted fields inherit the original's display dims
        assert refund["category_id"] == cat["id"]
        assert refund["title"] == "Amazon 订单"
        assert refund["merchant"] == "Amazon"
        assert float(refund["base_amount"]) == 97.0

    def test_missing_link_422(self, db, client):
        acc = _account_via_api(client, "RefundNoLink2")
        _expense_via_api(client, acc["id"])
        r = client.post(
            "/api/v1/transactions",
            json={"type": "refund", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 97, "currency": "CNY"},
        )
        assert r.status_code == 422

    def test_non_refund_with_link_422(self, db, client):
        acc = _account_via_api(client, "RefundBadLink2")
        original = _expense_via_api(client, acc["id"])
        r = client.post(
            "/api/v1/transactions",
            json={"type": "expense", "ledger_id": 1, "account_id": acc["id"],
                  "refunded_txn_id": original["id"],
                  "original_amount": 50, "currency": "CNY"},
        )
        assert r.status_code == 422

    def test_income_original_422(self, db, client):
        acc = _account_via_api(client, "RefundIncomeOrig")
        income = client.post(
            "/api/v1/transactions",
            json={"type": "income", "ledger_id": 1, "account_id": acc["id"],
                  "original_amount": 200, "currency": "CNY", "title": "工资"},
        ).json()
        r = _refund_via_api(client, acc["id"], income["id"])
        assert r.status_code == 422
        assert "支出" in r.json()["detail"]

    def test_cross_ledger_422(self, db, client):
        acc = _account_via_api(client, "RefundXLedger")
        led2 = client.post("/api/v1/ledgers/", json={"name": "Refund二本", "currency": "CNY"}).json()
        original = _expense_via_api(client, acc["id"])
        r = _refund_via_api(client, acc["id"], original["id"], ledger_id=led2["id"])
        assert r.status_code == 422
        assert "同账本" in r.json()["detail"]

    def test_partial_refunds_and_cap(self, db, client):
        acc = _account_via_api(client, "RefundCap")
        original = _expense_via_api(client, acc["id"], amount=100)
        assert _refund_via_api(client, acc["id"], original["id"], amount=60).status_code == 201
        # 60 + 40.01 > 100 → over-refund rejected
        r = _refund_via_api(client, acc["id"], original["id"], amount=40.01)
        assert r.status_code == 422
        assert "超退" in r.json()["detail"]
        assert _refund_via_api(client, acc["id"], original["id"], amount=40).status_code == 201

    def test_cross_currency_cap_uses_base(self, db, client):
        acc = _account_via_api(client, "RefundFX")
        original = _expense_via_api(client, acc["id"], amount=100)
        # 12 USD × 7.75 = 93 base (CNY) ≤ 100 — manual rate, no network in tests
        r = _refund_via_api(client, acc["id"], original["id"], amount=12,
                            currency="USD", exchange_rate=7.75)
        assert r.status_code == 201, r.text
        assert float(r.json()["base_amount"]) == 93.0
        # cumulative base would pass 100 → rejected
        r2 = _refund_via_api(client, acc["id"], original["id"], amount=2,
                             currency="USD", exchange_rate=7.75)
        assert r2.status_code == 422

    def test_full_same_currency_refund_inherits_original_rate(self, db, client):
        """Same-currency refund legs carry no independent rate decision: they
        inherit the original's booking rate, so the booked net equals the fee
        (rate drift between legs can neither trip the cap nor distort the
        net — the production 351.99HKD/340.97HKD case)."""
        acc = _account_via_api(client, "RefundSameCur")
        original = _expense_via_api(client, acc["id"], amount=100,
                                    currency="USD", exchange_rate=7.0)  # base 700
        # full 100 USD refund — payload rate 7.2 must be IGNORED (inherited 7.0)
        r = _refund_via_api(client, acc["id"], original["id"], amount=100,
                            currency="USD", exchange_rate=7.2)
        assert r.status_code == 201, r.text
        assert float(r.json()["exchange_rate"]) == 7.0
        assert float(r.json()["base_amount"]) == 700.0  # net = 0, not drift
        # a same-currency over-refund still trips the cap in the original ccy
        r2 = _refund_via_api(client, acc["id"], original["id"], amount=1,
                             currency="USD", exchange_rate=7.2)
        assert r2.status_code == 422
        assert "原币" in r2.json()["detail"]


class TestRefundRestUpdate:
    def _pair(self, client, amount=100, refund=60):
        acc = _account_via_api(client, "RefundPut")
        original = _expense_via_api(client, acc["id"], amount=amount)
        r = _refund_via_api(client, acc["id"], original["id"], amount=refund)
        assert r.status_code == 201, r.text
        return acc, original, r.json()

    def test_link_change_422(self, db, client):
        acc, original, refund = self._pair(client)
        other = _expense_via_api(client, acc["id"], amount=50)
        for bad in (other["id"], None):
            r = client.put(f"/api/v1/transactions/{refund['id']}", json={"refunded_txn_id": bad})
            assert r.status_code == 422

    def test_retype_both_directions_422(self, db, client):
        acc, original, refund = self._pair(client)
        r = client.put(f"/api/v1/transactions/{refund['id']}", json={"type": "expense"})
        assert r.status_code == 422
        r2 = client.put(f"/api/v1/transactions/{original['id']}", json={"type": "refund"})
        assert r2.status_code == 422

    def test_ledger_move_422(self, db, client):
        acc, original, refund = self._pair(client)
        r = client.put(f"/api/v1/transactions/{refund['id']}", json={"ledger_id": 999})
        assert r.status_code == 422

    def test_amount_recheck_excluding_self(self, db, client):
        acc = _account_via_api(client, "RefundPutAmt")
        original = _expense_via_api(client, acc["id"], amount=100)
        first = _refund_via_api(client, acc["id"], original["id"], amount=30).json()
        second = _refund_via_api(client, acc["id"], original["id"], amount=60).json()
        # 30 (other) + 80 > 100 → rejected; 30 + 70 ≤ 100 → allowed
        r = client.put(f"/api/v1/transactions/{second['id']}", json={"original_amount": 80})
        assert r.status_code == 422
        assert "超退" in r.json()["detail"]
        r2 = client.put(f"/api/v1/transactions/{second['id']}", json={"original_amount": 70})
        assert r2.status_code == 200, r2.text

    def test_original_shrink_below_refunds_422(self, db, client):
        acc, original, refund = self._pair(client, amount=100, refund=97)
        r = client.put(f"/api/v1/transactions/{original['id']}", json={"original_amount": 96})
        assert r.status_code == 422
        assert "已退" in r.json()["detail"]
        r2 = client.put(f"/api/v1/transactions/{original['id']}", json={"original_amount": 97})
        assert r2.status_code == 200, r2.text


class TestRefundRestDelete:
    def test_original_with_refunds_409_then_cascade_path(self, db, client):
        acc = _account_via_api(client, "RefundDel")
        original = _expense_via_api(client, acc["id"], amount=100)
        refund = _refund_via_api(client, acc["id"], original["id"], amount=97).json()

        r = client.delete(f"/api/v1/transactions/{original['id']}")
        assert r.status_code == 409

        assert client.delete(f"/api/v1/transactions/{refund['id']}").status_code == 204
        assert client.delete(f"/api/v1/transactions/{original['id']}").status_code == 204


# ── stats netting (restatement: refunds lower the ORIGINAL's window) ─────────


def _refund_pair(client, amount=100, refund=97, expense_date="2026-03-05",
                 refund_date="2026-04-02", name="RefundStats"):
    acc = _account_via_api(client, name)
    original = _expense_via_api(client, acc["id"], amount=amount, txn_date=expense_date)
    r = _refund_via_api(client, acc["id"], original["id"], amount=refund, txn_date=refund_date)
    assert r.status_code == 201, r.text
    return acc, original, r.json()


class TestRefundStatsNetting:
    def test_summary_windows_restate_to_original(self, db, client):
        _refund_pair(client)
        # March window: original's month carries the net (= the fee here)
        r = client.get("/api/v1/reports/summary?from_date=2026-03-01&to_date=2026-03-31").json()
        g = r["groups"][0]
        assert g["base_currency"] == "CNY"
        assert float(g["total_expense"]) == 3.0
        assert float(g["total_income"]) == 0.0
        assert g["transaction_count"] == 2  # expense + refund both in-window
        # April window: the refund itself contributes nothing
        r4 = client.get("/api/v1/reports/summary?from_date=2026-04-01&to_date=2026-04-30").json()
        assert r4["groups"] == []

    def test_monthly_report_restatement(self, db, client):
        _refund_pair(client, name="RefundMonthly")
        r = client.get("/api/v1/reports/monthly?year=2026").json()
        months = r["series"][0]["months"]
        assert float(months[2]["expense"]) == 3.0  # March: 100 − 97
        assert float(months[3]["expense"]) == 0.0  # April: refund not its own month

    def test_balance_counts_refund_inflow(self, db, client):
        acc, _, _ = _refund_pair(client, name="RefundBal")
        rows = client.get("/api/v1/reports/balance").json()
        row = next(r for r in rows if r["account_id"] == acc["id"])
        assert row["balance"] == -3.0  # −100 expense +97 refund

    def test_partial_refunds_net(self, db, client):
        acc = _account_via_api(client, "RefundPartial")
        original = _expense_via_api(client, acc["id"], amount=100, txn_date="2026-03-05")
        assert _refund_via_api(client, acc["id"], original["id"], amount=60,
                               txn_date="2026-03-08").status_code == 201
        assert _refund_via_api(client, acc["id"], original["id"], amount=37,
                               txn_date="2026-04-02").status_code == 201
        r = client.get("/api/v1/reports/monthly?year=2026").json()
        months = r["series"][0]["months"]
        assert float(months[2]["expense"]) == 3.0
        assert float(months[3]["expense"]) == 0.0

    def test_breakdown_follows_original_category_not_snapshot(self, db, client):
        acc = _account_via_api(client, "RefundCat")
        shopping = _category_via_api(client, "购物")
        furniture = _category_via_api(client, "家具")
        original = _expense_via_api(client, acc["id"], amount=100,
                                   category_id=shopping["id"], txn_date="2026-03-05")
        r = _refund_via_api(client, acc["id"], original["id"], amount=97, txn_date="2026-04-02")
        assert r.status_code == 201
        assert r.json()["category_id"] == shopping["id"]  # snapshot copied
        # original re-filed AFTER the refund: netting must follow the original
        moved = client.put(
            f"/api/v1/transactions/{original['id']}", json={"category_id": furniture["id"]}
        )
        assert moved.status_code == 200, moved.text

        out = json.loads(monthly_summary_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "month": "202603"}))
        assert float(out["expense_total"]) == 3.0
        groups = {g["name"]: g for g in out["groups"]}
        assert groups["家具"]["amount"] == 3.0
        assert groups["家具"]["count"] == 1  # counts stay expense-only
        assert "购物" not in groups

    def test_off_book_original_attributes_to_off_book(self, db, client):
        off = client.post("/api/v1/accounts/", json={
            "name": "Refund公司卡", "type": "credit_card", "default_currency": "CNY",
            "off_book": True,
        }).json()
        back = _account_via_api(client, "Refund退回卡")
        original = _expense_via_api(client, off["id"], amount=100, txn_date="2026-03-05")
        r = _refund_via_api(client, back["id"], original["id"], amount=97, txn_date="2026-04-02")
        assert r.status_code == 201

        # include_off_book on REST summary: netted there as well (checked
        # BEFORE the tool call — its own session's close rolls back the
        # shared StaticPool connection and would hide these rows)
        r2 = client.get(
            "/api/v1/reports/summary?from_date=2026-03-01&to_date=2026-03-31&include_off_book=true"
        ).json()
        assert float(r2["groups"][0]["total_expense"]) == 3.0

        out = json.loads(monthly_summary_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "month": "202603"}))
        assert float(out["expense_total"]) == 0.0  # off-book payer excluded
        assert float(out["off_book_expense"]) == 3.0  # its refund nets the note too


# ── agent record flow (runtime.chat: resolution → HITL confirm → record) ────


class _FakeLLM:
    def __init__(self, content: str):
        self.content = content

    async def ainvoke(self, messages):
        class _Resp:
            content = self.content

        return _Resp()


class _HostileGateLLM:
    """Mimics the failure chain: the pending gate answers false on a
    bare #id (it can't see the option values it offered), and the router
    then classifies the bare #id as update_or_delete with high confidence.
    Router payloads are consumed one per router call; gate_payload lets a
    test flip the gate's verdict (the #974 shape: a true gate whose
    extractor still flips type back to expense)."""

    def __init__(self, router_payloads: list[str], gate_payload: str | None = None):
        self.router_payloads = router_payloads
        self.gate_payload = gate_payload or (
            '{"answers": false, "intent": "update_or_delete_transaction", "data": {}}'
        )

    async def ainvoke(self, messages):
        system = messages[0]["content"]

        class _Resp:
            content = (
                self.gate_payload
                if "追问应答判定模块" in system else self.router_payloads.pop(0)
            )

        return _Resp()


class TestAgentRefund:
    """Seeds via its own committed session — the runtime's sessions
    close-and-rollback the shared StaticPool connection, so db/client-fixture
    data would vanish between chat rounds."""

    def _seed_expense(self, name, amount=100.0, merchant="Amazon", title="Amazon 订单",
                     currency="CNY", exchange_rate=None, base=None):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
            s.add(acc)
            s.flush()
            cat = s.query(Category).filter_by(user_id=TEST_USER_ID, name="购物").first()
            if cat is None:
                cat = Category(user_id=TEST_USER_ID, name="购物", type="expense")
                s.add(cat)
                s.flush()
            base_amt = base if base is not None else amount
            tx = Transaction(
                type="expense", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, category_id=cat.id,
                original_amount=amount, currency=currency,
                exchange_rate=exchange_rate,
                base_amount=base_amt, base_currency="CNY",
                title=title, merchant=merchant, txn_date=datetime(2026, 3, 5),
            )
            s.add(tx)
            s.commit()
            return acc.id, tx.id
        finally:
            s.close()

    def _cleanup(self, acc_id):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            s.query(Transaction).filter(
                (Transaction.account_id == acc_id)
                | (Transaction.refunded_txn_id.in_(
                    s.query(Transaction.id).filter(Transaction.account_id == acc_id)
                ))
            ).delete(synchronize_session=False)
            s.query(Account).filter(Account.id == acc_id).delete(synchronize_session=False)
            s.commit()
        finally:
            s.close()

    def _patch(self, monkeypatch, data: dict):
        payload = json.dumps({
            "intent": "record_transaction", "confidence": 0.95,
            "data": data, "detected_currency": None, "currency_mismatch": False,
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

    async def test_unique_candidate_confirm_then_record(self, monkeypatch):
        acc_id, tx_id = self._seed_expense("AgentRefundU")
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 97, "currency": "CNY",
            "original_ref": "amazon", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="亚马逊退款了97", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？")
            assert f"#{tx_id}" in r1["reply"]
            assert "净支出 3" in r1["reply"]
            assert r1["options"][0]["value"] == "确认"

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录退款 97")
            assert f"冲减「Amazon 订单」(#{tx_id})" in r2["reply"]
            assert "净支出 3" in r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert refund.type == "refund"
                assert float(refund.base_amount) == 97.0
                # snapshot: category/title inherited from the original
                assert refund.category.name == "购物"
                assert refund.merchant == "Amazon"
                # unstated account defaulted to the original's payer
                assert refund.account_id == acc_id
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_multi_candidate_pick_round_records(self, monkeypatch):
        acc1, tx1 = self._seed_expense("AgentRefundM1", amount=100.0)
        acc2, tx2 = self._seed_expense("AgentRefundM2", amount=120.0)
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 97, "currency": "CNY",
            "original_ref": "amazon", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="亚马逊那笔退款97", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款对应哪笔支出？")
            values = [o["value"] for o in r1["options"]]
            assert f"#{tx1}" in values and f"#{tx2}" in values

            # picking from the options IS the confirmation — records directly
            r2 = await rt.chat(text=f"#{tx1}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录退款 97")
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc1)
            self._cleanup(acc2)

    async def test_pick_option_value_survives_hostile_gate(self, monkeypatch):
        """Clicking a refund candidate button sends "#279" as plain text;
        if the pending gate judged it unrelated (answers=false), the router
        would reroute it to update_or_delete, which no-op'd an empty update
        and reported ✅. With a hostile gate+router, the option-value #id
        must still resume and record."""
        acc1, tx1 = self._seed_expense("AgentRefundH1", amount=100.0)
        acc2, tx2 = self._seed_expense("AgentRefundH2", amount=120.0)
        rt = await self._runtime()
        record_data = {
            "type": "refund", "amount": 97, "currency": "CNY",
            "original_ref": "amazon", "account": "", "category": "",
        }
        hostile_update = json.dumps({
            "intent": "update_or_delete_transaction", "confidence": 0.9,
            "data": {"action": "update", "tx_id": tx1, "updates": {}},
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM([
                json.dumps({"intent": "record_transaction", "confidence": 0.95,
                            "data": record_data}),
                hostile_update,   # would only fire WITHOUT the fix
            ]),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(record_data)),
        )
        try:
            r1 = await rt.chat(text="亚马逊那笔退款97", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款对应哪笔支出？")
            values = [o["value"] for o in r1["options"]]
            assert f"#{tx1}" in values and f"#{tx2}" in values
            # the options ride along with the pending state (gate visibility)
            pending = rt._pending[str(TEST_USER_ID)]
            assert f"#{tx1}" in [o["value"] for o in pending["options"]]

            # the button click — hostile gate says false, hostile router
            # says update_or_delete; both must never be consulted
            r2 = await rt.chat(text=f"#{tx1}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录退款 97")
            assert f"冲减「Amazon 订单」(#{tx1})" in r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx1).one()
                assert refund.type == "refund"
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc1)
            self._cleanup(acc2)

    async def test_reask_round_bare_id_survives_hostile_gate(self, monkeypatch):
        """The zero-candidate re-ask（「回复序号（如 #12）」）carries NO
        options — only the refund_pick #id shape rule rescues its "#12"
        answer from the hostile gate."""
        acc_id, tx_id = self._seed_expense("AgentRefundR", amount=100.0)
        rt = await self._runtime()
        record_data = {
            "type": "refund", "amount": 33, "currency": "CNY",
            "original_ref": "不存在商店", "account": "", "category": "",
        }
        hostile_update = json.dumps({
            "intent": "update_or_delete_transaction", "confidence": 0.9,
            "data": {"action": "update", "tx_id": tx_id, "updates": {}},
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM([
                json.dumps({"intent": "record_transaction", "confidence": 0.95,
                            "data": record_data}),
                hostile_update,
            ]),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(record_data)),
        )
        try:
            r1 = await rt.chat(text="不存在商店退款33", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("没找到匹配的原支出")
            # re-ask round offers no buttons — the pending options are empty
            assert rt._pending[str(TEST_USER_ID)]["options"] == []

            r2 = await rt.chat(text=f"#{tx_id}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录退款 33")

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert float(refund.original_amount) == 33.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_prose_answer_keeps_refund_type(self, monkeypatch):
        """Regression (prod #974): answering the which-expense re-ask with a
        prose description (no 退款 word) re-ran the record extractor, which
        read it as a NEW expense — type flipped back, amount/account came
        from the parked hitl fields, and a duplicate expense #280 was
        recorded instead of resuming the refund. A live refund round pins
        type=refund."""
        acc_id, tx_id = self._seed_expense("AgentRefundP", amount=100.0,
                                           merchant="trip.com", title="台中到台北")
        rt = await self._runtime()
        # 33 is far from 100: round 1 finds no candidate and re-asks —
        # the parked refund fields (amount 33) are what the old bug
        # recycled into the duplicate expense
        record_data = {
            "type": "refund", "amount": 33, "currency": "CNY",
            "original_ref": "不存在商店", "account": "", "category": "",
        }
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM(
                [json.dumps({"intent": "record_transaction", "confidence": 0.95,
                             "data": record_data})],
                gate_payload='{"answers": true, "intent": "record_transaction", "data": {}}',
            ),
        )
        # round-2 extractor: the bare prose reads as a fresh expense — the
        # type flip that produced the duplicate #280
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(
                {"type": "expense", "original_ref": "trip.com 台中到台北"})),
        )
        try:
            r1 = await rt.chat(text="不存在商店退款33", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("没找到匹配的原支出")

            r2 = await rt.chat(text="trip.com 台中到台北 10.8", user_id=TEST_USER_ID)
            # the refund flow resumed: unique trip.com hit → confirm round,
            # NOT a recorded duplicate expense
            assert r2["reply"].startswith("退款冲减这笔支出？"), r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "expense").count() == 1
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_unrelated_message_during_refund_pending_records_normally(self, monkeypatch):
        """The type pin's escape hatch: an unrelated message during a live
        refund round (gate answers=false) drops hitl_data and records the
        NEW expense untouched — the pin must not leak into it."""
        acc_id, tx_id = self._seed_expense("AgentRefundG", amount=100.0)
        rt = await self._runtime()
        refund_data = {
            "type": "refund", "amount": 33, "currency": "CNY",
            "original_ref": "不存在商店", "account": "", "category": "",
        }
        expense_data = {
            "type": "expense", "amount": 30, "currency": "CNY",
            "title": "午餐", "account": "AgentRefundG", "category": "",
        }
        # ONE shared instance — the lambda would otherwise hand every call a
        # fresh payload list and round 2 would replay payload #1
        hostile = _HostileGateLLM(
            [json.dumps({"intent": "record_transaction", "confidence": 0.95,
                         "data": refund_data}),
             json.dumps({"intent": "record_transaction", "confidence": 0.95,
                         "data": expense_data})],
            # round 2: the gate correctly says the message is unrelated
            gate_payload='{"answers": false, "intent": "record_transaction", "data": {}}',
        )
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: hostile,
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(expense_data)),
        )
        try:
            r1 = await rt.chat(text="不存在商店退款33", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("没找到匹配的原支出")

            r2 = await rt.chat(text="记一笔午餐 30", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 expense"), r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                # the new expense landed; no refund was recorded
                lunch = s.query(Transaction).filter(
                    Transaction.account_id == acc_id, Transaction.title == "午餐",
                ).one()
                assert lunch.type == "expense" and float(lunch.original_amount) == 30.0
                assert s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).count() == 0
            finally:
                s.close()
            # cleanup covers the seeded + the new expense rows (same account)
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_zero_candidate_asks_for_reference(self, monkeypatch):
        acc_id, _ = self._seed_expense("AgentRefundZ", amount=100.0)
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 33, "currency": "CNY",
            "original_ref": "不存在商店", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="不存在商店退款33", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("没找到匹配的原支出")
            rt._pending.pop(str(TEST_USER_ID), None)
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_explicit_id_still_confirms_once(self, monkeypatch):
        acc_id, tx_id = self._seed_expense("AgentRefundE", amount=100.0)
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 97, "currency": "CNY",
            "original_ref": f"#{tx_id}", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{tx_id} 退款97", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？")
            r2 = await rt.chat(text="取消", user_id=TEST_USER_ID)
            assert r2["reply"] == "已取消，这笔退款没有记录。"

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_single_over_refund_surplus_ask_records_capped_plus_income(self, monkeypatch):
        """AA_REPAY §3.4: a single over-refunding confirm round becomes the
        surplus ask (① income / ② wrong amount / ③ covers several) — the
        pre-Slice-2 path warned and let the execute's 422 bounce the record.
        ① books the capped leg + ONE real income row for the excess."""
        acc_id, tx_id = self._seed_expense("AgentRefundO", amount=100.0)
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 150, "currency": "CNY",
            "original_ref": f"#{tx_id}", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{tx_id} 退款150", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？"), r1["reply"]
            assert "净支出 -50" in r1["reply"]
            assert "多出 50 CNY" in r1["reply"]
            assert [o["value"] for o in r1["options"]] == ["1", "2", "3"]

            r2 = await rt.chat(text="1", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 1 笔冲减"), r2["reply"]
            assert f"冲减 100 CNY" in r2["reply"]
            assert "已记为一笔收入" in r2["reply"] and "50 CNY" in r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert float(refund.original_amount) == 100.0  # capped
                income = s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").one()
                assert float(income.original_amount) == 50.0
                assert income.category_id is None
                assert income.title == "AA 多还款"
                assert income.txn_date == refund.txn_date
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_single_over_refund_wrong_amount_reasks(self, monkeypatch):
        """Surplus ②: fall back to the standard ask_amount round — the lump
        context stays parked, the corrected amount records the plain refund."""
        acc_id, tx_id = self._seed_expense("AgentRefundO2", amount=100.0)
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 150, "currency": "CNY",
            "original_ref": f"#{tx_id}", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{tx_id} 退款150", user_id=TEST_USER_ID)
            assert "多出 50 CNY" in r1["reply"]
            r2 = await rt.chat(text="2", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("这笔的金额是多少"), r2["reply"]

            # corrected amount → plain single confirm → record
            self._patch(monkeypatch, {
                "type": "refund", "amount": 80, "currency": "CNY",
                "original_ref": f"#{tx_id}", "account": "", "category": "",
            })
            r3 = await rt.chat(text="80", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("退款冲减这笔支出？"), r3["reply"]
            assert "净支出 20" in r3["reply"]
            r4 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r4["reply"].startswith("✅ 已记录退款 80")
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_same_currency_refund_skips_rate_menu(self, monkeypatch):
        """Regression (prod hit twice): (1) foreign-currency refund answers
        ping-ponged between the confirm and the currency-mismatch menu;
        (2) the booked net drifted with the rate (3.51 TWD instead of the
        fee). A refund in the ORIGINAL's currency now inherits that booking
        rate — no menu round, and the booked net equals the fee."""
        acc_id, tx_id = self._seed_expense(
            "AgentRefundFX", amount=100.0, merchant="美国运通",
            title="美国运通订单", currency="USD", exchange_rate=7.0, base=700.0,
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 97, "currency": "USD",
            "original_ref": "美国运通", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="美国运通退款97美元", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？")
            # refund USD vs original USD: nets in the original currency —
            # no live rate, no ≈ (ledger is CNY; rates are irrelevant here)
            assert "净支出 3 USD（原币差额" in r1["reply"]

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            # same-currency refund: no ①②③ rate menu — straight to record
            assert "① 保留 USD" not in r2["reply"]
            assert "退款冲减这笔支出？" not in r2["reply"]
            assert r2["reply"].startswith("✅ 已记录退款 97 USD")
            assert "原币净支出 3 USD" in r2["reply"]
            # booked at the ORIGINAL's rate: 97×7 = 679 → net 700−679 = 21 CNY
            assert "账本币净支出 21 CNY" in r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert float(refund.exchange_rate) == 7.0
                assert float(refund.base_amount) == 679.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_cross_currency_preview_converts_to_original_currency(self, monkeypatch):
        """Refund currency ≠ original currency → preview converts the refund
        into the ORIGINAL's currency (the comparison baseline), ≈ disclosed."""
        acc_id, _ = self._seed_expense(
            "AgentRefundXCur", amount=100.0, merchant="美国运通",
            title="美国运通订单", currency="USD", exchange_rate=7.0, base=700.0,
        )
        monkeypatch.setattr(
            "app.agent.graphs.nodes.txn_flows.get_rate",
            lambda cur, base, on_date=None: 0.14,  # 1 CNY ≈ 0.14 USD
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 30, "currency": "CNY",
            "original_ref": "美国运通", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="美国运通退款30块", user_id=TEST_USER_ID)
            assert "≈ 95.8 USD" in r1["reply"]  # 100 − 30×0.14
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_unstated_currency_defaults_to_original(self, monkeypatch):
        """「美国运通那笔退了97」 with no currency: the refund must preview AND
        book in the ORIGINAL's currency (inheriting its rate) — never
        silently in the ledger default (which would book 97 CNY against a
        100 USD expense)."""
        acc_id, tx_id = self._seed_expense(
            "AgentRefundNoCur", amount=100.0, merchant="美国运通",
            title="美国运通订单", currency="USD", exchange_rate=7.0, base=700.0,
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 97, "currency": None,
            "original_ref": "美国运通", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="美国运通那笔退了97", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？")
            assert "净支出 3 USD（原币差额" in r1["reply"]

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录退款 97 USD")
            assert "① 保留" not in r2["reply"]  # inherited rate, no menu

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert refund.currency == "USD"
                assert float(refund.exchange_rate) == 7.0
                assert float(refund.base_amount) == 679.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_cross_currency_refund_full_mismatch_rounds(self, monkeypatch):
        """Sticky confirmation across the currency-mismatch rounds: refund
        currency ≠ original currency ≠ ledger → confirm → ① manual rate →
        record, and the confirm round must never re-fire (the prod ping-pong
        lived exactly here)."""
        acc_id, tx_id = self._seed_expense(
            "AgentRefundX3", amount=100.0, merchant="美国运通",
            title="美国运通订单", currency="USD", exchange_rate=7.0, base=700.0,
        )
        monkeypatch.setattr(
            "app.agent.graphs.nodes.txn_flows.get_rate",
            lambda cur, base, on_date=None: 0.01,  # JPY→USD preview: 1000 JPY ≈ 10 USD
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 1000, "currency": "JPY",
            "original_ref": "美国运通", "account": "", "category": "",
        })
        try:
            r1 = await rt.chat(text="美国运通那笔退了1000日元", user_id=TEST_USER_ID)
            assert "≈ 90 USD" in r1["reply"]  # 100 − 1000×0.01, vs the original

            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert "退款冲减这笔支出？" not in r2["reply"]
            assert "① 保留 JPY" in r2["reply"]

            r3 = await rt.chat(text="1", user_id=TEST_USER_ID)
            assert "退款冲减这笔支出？" not in r3["reply"]
            assert "JPY→CNY 的汇率" in r3["reply"]

            r4 = await rt.chat(text="0.05", user_id=TEST_USER_ID)
            assert r4["reply"].startswith("✅ 已记录退款 1000 JPY")

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == tx_id).one()
                assert refund.currency == "JPY"
                assert float(refund.exchange_rate) == 0.05
                assert float(refund.base_amount) == 50.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    def test_candidate_scoring_cross_currency_via_base(self, db, client, monkeypatch):
        """Regression (prod 970/972): the original is TWD while the refund
        states another currency — same-currency compare misses (t.currency ≠
        refund's) and the ledger-default path scored 0 too. The refund must
        reach base_amount: directly when stated in the ledger currency,
        converted (≈, cached rate) when stated in a foreign one."""
        from app.services import refunds as refunds_svc
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefundCrossAcc")
        _expense_via_api(client, acc["id"], amount=1140.96, currency="TWD",
                         exchange_rate=0.2438, title="台中到台北")  # base ≈ 278.18

        # stated in the LEDGER currency vs a TWD original: direct base compare
        hits = search_refund_candidates(db, TEST_USER_ID, 1, "", Decimal("278.18"), "CNY")
        assert hits and hits[0].currency == "TWD"
        assert float(hits[0].original_amount) == 1140.96

        # stated foreign currency: converted to base at the live rate (≈) —
        # 35.66 HKD only lands near the 278.18 base AFTER the ×7.8 conversion
        monkeypatch.setattr(refunds_svc, "get_rate", lambda f, t, on_date=None: 7.8)
        hits2 = search_refund_candidates(db, TEST_USER_ID, 1, "", Decimal("35.66"), "HKD")
        assert hits2 and hits2[0].currency == "TWD"

        # rate unavailable → no amount signal → never a wrong match
        monkeypatch.setattr(refunds_svc, "get_rate", lambda f, t, on_date=None: None)
        hits3 = search_refund_candidates(db, TEST_USER_ID, 1, "", Decimal("35.66"), "HKD")
        assert hits3 == []

    def test_candidate_scoring_same_currency_original(self, db, client):
        """Regression (prod hit): a 340.97 HKD refund found nothing because
        scoring compared raw base (1400 TWD-style) against the refund amount.
        Same-currency candidates must compare original_amount."""
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefundScoreAcc")
        # the production shape: HKD original whose base is another currency
        _expense_via_api(client, acc["id"], amount=351.99, currency="HKD",
                         exchange_rate=3.977, title="台中到台北")
        _expense_via_api(client, acc["id"], amount=1400, title="千块噪音")

        hits = search_refund_candidates(
            db, TEST_USER_ID, 1, "汇丰red", Decimal("340.97"), "HKD"
        )
        assert hits and hits[0].currency == "HKD"
        assert float(hits[0].original_amount) == 351.99

        # unstated currency: ledger-denominated base comparison (as before)
        hits2 = search_refund_candidates(db, TEST_USER_ID, 1, "", Decimal("1400"))
        assert hits2 and float(hits2[0].base_amount) == 1400.0

    # ── original_ref date signal (AA_REPAY_DESIGN §3.5) ──

    def test_ref_date_window_picks_the_dated_original(self, db, client):
        """A day in the ref narrows the candidates BEFORE scoring: two
        same-amount expenses, the OLDER one is the one named — undated, the
        recency tiebreak would offer the newer one."""
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefDateAcc")
        _expense_via_api(client, acc["id"], amount=105, title="午饭", txn_date="2026-08-15")
        _expense_via_api(client, acc["id"], amount=105, title="晚饭", txn_date="2026-10-20")

        hits = search_refund_candidates(
            db, TEST_USER_ID, 1, "8月15号那笔", Decimal("100"), "CNY",
            ref_date=date(2026, 8, 15),
        )
        assert [t.title for t in hits] == ["午饭"]

        # no date signal → unchanged: equal scores, recency wins
        undated = search_refund_candidates(
            db, TEST_USER_ID, 1, "8月15号那笔", Decimal("100"), "CNY")
        assert undated[0].title == "晚饭"

    def test_ref_date_window_zero_score_falls_back_to_full_search(self, db, client):
        """A window with rows but no score (the dated row's amount is off,
        no text signal) is the same "no hit": the undated pass runs and the
        real original surfaces — never a silent dead end."""
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefDateAcc2")
        _expense_via_api(client, acc["id"], amount=30, title="地铁", txn_date="2026-08-15")
        _expense_via_api(client, acc["id"], amount=105, title="晚饭", txn_date="2026-08-02")

        hits = search_refund_candidates(
            db, TEST_USER_ID, 1, "8月15号那笔", Decimal("100"), "CNY",
            ref_date=date(2026, 8, 15),
        )
        assert [t.title for t in hits] == ["晚饭"]

    def test_ref_date_window_is_inclusive_pm2_days(self, db, client):
        """Both edge days (d−2, d+2) are inside the window; d+3 is not — and
        a non-empty dated pass never falls back to the undated one."""
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefDateAcc3")
        for title, day in (("d-2", "2026-08-13"), ("d+2", "2026-08-17"), ("d+3", "2026-08-18")):
            _expense_via_api(client, acc["id"], amount=105, title=title, txn_date=day)

        hits = search_refund_candidates(
            db, TEST_USER_ID, 1, "", Decimal("100"), "CNY", limit=5,
            ref_date=date(2026, 8, 15),
        )
        assert sorted(t.title for t in hits) == ["d+2", "d-2"]

    def test_ref_date_window_reaches_past_the_recency_cap(self, db, client):
        """The dated pass filters in SQL BEFORE the 500-row cap: an original
        with 501 newer expenses in front of it is invisible to the undated
        search (amount signal only, no text) yet found by its day."""
        from app.services.refunds import search_refund_candidates

        acc = _account_via_api(client, "RefDateAcc4")
        old = _expense_via_api(client, acc["id"], amount=105, title="老午饭", txn_date="2024-08-15")
        base = datetime(2024, 9, 1)
        db.add_all([
            Transaction(
                type="expense", ledger_id=1, user_id=TEST_USER_ID, account_id=acc["id"],
                original_amount=1, currency="CNY", base_amount=1, base_currency="CNY",
                title="噪音", txn_date=base + timedelta(days=i),
            )
            for i in range(501)
        ])
        db.flush()

        undated = search_refund_candidates(db, TEST_USER_ID, 1, "", Decimal("100"), "CNY")
        assert all(t.id != old["id"] for t in undated)
        dated = search_refund_candidates(
            db, TEST_USER_ID, 1, "2024年8月15那笔", Decimal("100"), "CNY",
            ref_date=date(2024, 8, 15),
        )
        assert [t.id for t in dated] == [old["id"]]


# ── agent record flow (runtime.chat: resolution → HITL confirm → record) ────

class TestAgentAAPayHint:
    """AA/拼单 wording on the payer's own expense: the record reply carries
    the netting hint, and the flag survives the account ask round (the AA
    words lived in the FIRST message, the record lands on a later round)."""

    def _seed_account(self, name):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
            s.add(acc)
            s.commit()
            return acc.id
        finally:
            s.close()

    def _cleanup(self, acc_id):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            s.query(Transaction).filter(Transaction.account_id == acc_id).delete(
                synchronize_session=False)
            s.query(Account).filter(Account.id == acc_id).delete(synchronize_session=False)
            s.commit()
        finally:
            s.close()

    async def _runtime(self):
        from app.agent.runtime import agent_runtime
        if agent_runtime.app is None:
            await agent_runtime.initialize()
        agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        return agent_runtime

    def _patch(self, monkeypatch, data: dict):
        payload = json.dumps({
            "intent": "record_transaction", "confidence": 0.95,
            "data": data, "detected_currency": None, "currency_mismatch": False,
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _FakeLLM(payload),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(data)),
        )

    async def test_aa_expense_reply_carries_hint(self, monkeypatch):
        acc_id = self._seed_account("AAHintAcc")
        rt = await self._runtime()
        try:
            self._patch(monkeypatch, {
                "type": "expense", "amount": 300, "currency": "CNY",
                "title": "AA聚餐", "account": "AAHintAcc", "category": "",
            })
            r1 = await rt.chat(text="AA吃饭我付了300", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("✅ 已记录 expense"), r1["reply"]
            assert "AA还我" in r1["reply"], r1["reply"]

            # negative control: no AA wording → same record path, no hint
            self._patch(monkeypatch, {
                "type": "expense", "amount": 30, "currency": "CNY",
                "title": "午餐", "account": "AAHintAcc", "category": "",
            })
            r2 = await rt.chat(text="午饭花了30", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 expense"), r2["reply"]
            assert "AA还我" not in r2["reply"], r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                rows = s.query(Transaction).filter(
                    Transaction.account_id == acc_id).order_by(Transaction.id).all()
                assert [t.type for t in rows] == ["expense", "expense"]
                assert [float(t.original_amount) for t in rows] == [300.0, 30.0]
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_hint_survives_account_ask_round(self, monkeypatch):
        acc_id = self._seed_account("AAHintAcc2")
        rt = await self._runtime()
        round1 = {
            "type": "expense", "amount": 300, "currency": "CNY",
            "title": "AA聚餐", "account": "", "category": "",
        }
        round2 = {
            "type": "expense", "amount": 300, "currency": "CNY",
            "title": "AA聚餐", "account": "AAHintAcc2", "category": "",
        }
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM(
                [json.dumps({"intent": "record_transaction", "confidence": 0.95,
                             "data": round1})],
                gate_payload='{"answers": true, "intent": "record_transaction", "data": {}}',
            ),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(round2)),
        )
        try:
            r1 = await rt.chat(text="AA吃饭我付了300", user_id=TEST_USER_ID)
            assert "用哪个账户" in r1["reply"], r1["reply"]

            r2 = await rt.chat(text="AAHintAcc2", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 expense"), r2["reply"]
            assert "AA还我" in r2["reply"], r2["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                row = s.query(Transaction).filter(
                    Transaction.account_id == acc_id).one()
                assert row.type == "expense" and float(row.original_amount) == 300.0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)


# ── AA lump split planner (deterministic, no LLM — AA_REPAY §3.3) ────────────


class TestRefundSplitPlanner:
    """plan_refund_split: exact-match first → FIFO, full legs in the original
    currency, partial leg on the collection rail, NO surplus carrier."""

    def _seed(self, db, name, rows):
        """rows: [(amount, currency, base, rate, title, date)] on one account."""
        acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
        db.add(acc)
        db.flush()
        out = []
        for amount, currency, base, rate, title, dt in rows:
            tx = Transaction(
                type="expense", ledger_id=1, user_id=TEST_USER_ID,
                account_id=acc.id, original_amount=amount, currency=currency,
                exchange_rate=rate, base_amount=base, base_currency="CNY",
                title=title, txn_date=dt,
            )
            db.add(tx)
            db.flush()
            out.append(tx)
        return acc, out

    def test_fifo_partial_tail(self, db):
        from app.services.refunds import plan_refund_split
        _acc, (a1, a2) = self._seed(db, "AASplitPlan1", [
            (40, "CNY", 40, None, "咖啡", datetime(2026, 3, 1)),
            (400, "CNY", 400, None, "晚饭", datetime(2026, 3, 2)),
        ])
        plan = plan_refund_split(db, [a2, a1], Decimal("220"), "CNY", "CNY")
        assert [(p.original.id, p.amount, p.currency) for p in plan] == [
            (a1.id, Decimal("40"), "CNY"),
            (a2.id, Decimal("180"), "CNY"),  # partial tail on the collection rail
        ]
        assert plan[1].remaining_base - plan[1].amount_base == Decimal("220")

    def test_exact_match_wins_over_fifo(self, db):
        from app.services.refunds import plan_refund_split
        _acc, (a1, a2) = self._seed(db, "AASplitPlan2", [
            (40, "CNY", 40, None, "咖啡", datetime(2026, 3, 1)),
            (400, "CNY", 400, None, "晚饭", datetime(2026, 3, 2)),
        ])
        plan = plan_refund_split(db, [a1, a2], Decimal("400"), "CNY", "CNY")
        assert len(plan) == 1
        assert plan[0].original.id == a2.id
        assert plan[0].amount == Decimal("400")

    def test_over_cap_never_carries_surplus(self, db):
        from app.services.refunds import plan_refund_split
        _acc, (a1, a2) = self._seed(db, "AASplitPlan3", [
            (40, "CNY", 40, None, "咖啡", datetime(2026, 3, 1)),
            (400, "CNY", 400, None, "晚饭", datetime(2026, 3, 2)),
        ])
        plan = plan_refund_split(db, [a1, a2], Decimal("500"), "CNY", "CNY")
        # both fully offset, Σ = 440 — the 60 leftover belongs to the CALLER's
        # §3.4 surplus ask, unlike the proxy planner's carrier leg
        assert [(p.original.id, p.amount) for p in plan] == [
            (a1.id, Decimal("40")), (a2.id, Decimal("400")),
        ]
        assert sum(p.amount_base for p in plan) == Decimal("440")

    def test_prior_refunds_plan_over_remaining(self, db):
        from app.services.refunds import plan_refund_split
        acc, (a1, a2) = self._seed(db, "AASplitPlan4", [
            (100, "CNY", 100, None, "咖啡", datetime(2026, 3, 1)),
            (80, "CNY", 80, None, "晚饭", datetime(2026, 3, 2)),
        ])
        db.add(Transaction(
            type="refund", ledger_id=1, user_id=TEST_USER_ID, account_id=acc.id,
            refunded_txn_id=a1.id, original_amount=40, currency="CNY",
            base_amount=40, base_currency="CNY", txn_date=datetime(2026, 3, 3),
        ))
        db.flush()
        plan = plan_refund_split(db, [a1, a2], Decimal("100"), "CNY", "CNY")
        assert [(p.original.id, p.amount) for p in plan] == [
            (a1.id, Decimal("60")),   # remaining 60, not the face 100
            (a2.id, Decimal("40")),
        ]

    def test_cross_currency_full_and_partial_legs(self, db):
        """Full legs ride the ORIGINAL's currency (rate-inherited); the final
        partial leg rides the collection rail in ledger base."""
        from app.services.refunds import plan_refund_split
        _acc, (cny_tx, usd_tx) = self._seed(db, "AASplitPlan5", [
            (100, "CNY", 100, None, "咖啡", datetime(2026, 3, 1)),
            (100, "USD", 700, 7.0, "球鞋", datetime(2026, 3, 2)),
        ])
        plan = plan_refund_split(db, [usd_tx, cny_tx], Decimal("800"), "CNY", "CNY")
        assert [(p.original.id, p.amount, p.currency, p.amount_base) for p in plan] == [
            (cny_tx.id, Decimal("100"), "CNY", Decimal("100")),
            (usd_tx.id, Decimal("100"), "USD", Decimal("700")),  # 700/7 in the USD rail
        ]
        # partial: 750 CNY → 100 CNY full + 650 CNY on the collection rail
        plan2 = plan_refund_split(db, [usd_tx, cny_tx], Decimal("750"), "CNY", "CNY")
        assert plan2[1].currency == "CNY"
        assert plan2[1].amount_base == Decimal("650")

    def test_foreign_total_priced_via_live_rate(self, db, monkeypatch):
        """A total stated in a foreign currency is priced into the ledger
        base at the live rate before FIFO; the partial leg converts back to
        the collection rail."""
        from app.services import refunds as refunds_svc
        from app.services.refunds import plan_refund_split
        r = Decimal("0.5")  # HKD→CNY
        monkeypatch.setattr(
            refunds_svc, "get_rate",
            lambda f, t: r if (f, t) == ("HKD", "CNY") else Decimal(1) / r,
        )
        _acc, (a1,) = self._seed(db, "AASplitPlanFX", [
            (80, "CNY", 80, None, "咖啡", datetime(2026, 3, 1)),
        ])
        # 100 HKD = 50 CNY < the 80 cap → partial: 25 HKD on the HKD rail
        plan = plan_refund_split(db, [a1], Decimal("100"), "HKD", "CNY")
        assert plan[0].currency == "HKD"
        assert plan[0].amount == Decimal("25")
        assert plan[0].amount_base == Decimal("50")
        # 200 HKD = 100 CNY > the 80 cap → full leg + leftover to the caller
        plan2 = plan_refund_split(db, [a1], Decimal("200"), "HKD", "CNY")
        assert sum(p.amount_base for p in plan2) == Decimal("80")
        # no rate → no plan (the single flow proceeds)
        monkeypatch.setattr(refunds_svc, "get_rate", lambda f, t: None)
        assert plan_refund_split(db, [a1], Decimal("100"), "HKD", "CNY") is None

    def test_fully_refunded_target_skipped(self, db):
        from app.services.refunds import plan_refund_split
        acc, (a1, a2) = self._seed(db, "AASplitPlan6", [
            (100, "CNY", 100, None, "咖啡", datetime(2026, 3, 1)),
            (80, "CNY", 80, None, "晚饭", datetime(2026, 3, 2)),
        ])
        db.add(Transaction(
            type="refund", ledger_id=1, user_id=TEST_USER_ID, account_id=acc.id,
            refunded_txn_id=a1.id, original_amount=100, currency="CNY",
            base_amount=100, base_currency="CNY", txn_date=datetime(2026, 3, 3),
        ))
        db.flush()
        plan = plan_refund_split(db, [a1, a2], Decimal("80"), "CNY", "CNY")
        assert [(p.original.id, p.amount) for p in plan] == [(a2.id, Decimal("80"))]


# ── AA lump split agent flow (runtime.chat: trigger → targets → plan → bulk) ─


class TestAgentAASplit:
    """The §3.3/§3.4 agent rounds: lump words / multi-#id triggers, the
    target-set ask, the plan round (surplus merged), and the one-transaction
    bulk execute with per-leg snapshots + the surplus income row."""

    def _seed(self, name, rows):
        """rows: [(amount, title, merchant, date)] on ONE committed account."""
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            acc = Account(user_id=TEST_USER_ID, name=name, type="cash", default_currency="CNY")
            s.add(acc)
            s.flush()
            cat = s.query(Category).filter_by(user_id=TEST_USER_ID, name="餐饮").first()
            if cat is None:
                cat = Category(user_id=TEST_USER_ID, name="餐饮", type="expense")
                s.add(cat)
                s.flush()
            ids = []
            for amount, title, merchant, dt in rows:
                tx = Transaction(
                    type="expense", ledger_id=1, user_id=TEST_USER_ID,
                    account_id=acc.id, category_id=cat.id,
                    original_amount=amount, currency="CNY",
                    base_amount=amount, base_currency="CNY",
                    title=title, merchant=merchant, txn_date=dt,
                )
                s.add(tx)
                s.flush()
                ids.append(tx.id)
            s.commit()
            return acc.id, ids
        finally:
            s.close()

    def _cleanup(self, acc_id):
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            s.query(Transaction).filter(
                (Transaction.account_id == acc_id)
                | (Transaction.refunded_txn_id.in_(
                    s.query(Transaction.id).filter(Transaction.account_id == acc_id)
                ))
            ).delete(synchronize_session=False)
            s.query(Account).filter(Account.id == acc_id).delete(synchronize_session=False)
            s.commit()
        finally:
            s.close()

    def _patch(self, monkeypatch, data: dict):
        payload = json.dumps({
            "intent": "record_transaction", "confidence": 0.95,
            "data": data, "detected_currency": None, "currency_mismatch": False,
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

    async def test_lump_words_target_list_plan_confirm_records_two_legs(
            self, monkeypatch, client):
        acc_id, (t1, t2) = self._seed("AgentAASplit", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 220, "currency": "CNY",
            "original_ref": "", "account": "AgentAASplit", "category": "",
            "title": "AA还款",
        })
        try:
            r1 = await rt.chat(text="那两笔AA的钱220一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"], r1["reply"]

            r2 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("一次性冲减 220 CNY"), r2["reply"]
            assert f"· #{t1} 2026-03-01 咖啡：冲减 40 CNY，净支出 0 CNY" in r2["reply"]
            assert f"· #{t2} 2026-03-02 晚饭：冲减 180 CNY，净支出 220 CNY" in r2["reply"]
            assert r2["options"][0]["value"] == "确认"

            r3 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("✅ 已记录 2 笔冲减"), r3["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                legs = s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).order_by(
                    Transaction.refunded_txn_id).all()
                assert [(l.refunded_txn_id, float(l.original_amount)) for l in legs] == [
                    (t1, 40.0), (t2, 180.0)]
                # per-leg snapshot from each leg's OWN original — the message
                # title「AA还款」never overrides it
                assert [l.title for l in legs] == ["咖啡", "晚饭"]
                assert all(l.category.name == "餐饮" for l in legs)
            finally:
                s.close()
            # restatement: March nets 440 − 220 = 220 (my own share)
            r = client.get(
                "/api/v1/reports/summary?from_date=2026-03-01&to_date=2026-03-31").json()
            assert float(r["groups"][0]["total_expense"]) == 220.0
            assert float(r["groups"][0]["total_income"]) == 0.0
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_explicit_multi_id_ref_plans_directly(self, monkeypatch):
        """≥2 #ids in the original_ref IS the target set — no targets ask."""
        acc_id, (t1, t2) = self._seed("AgentAASplitIds", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 440, "currency": "CNY",
            "original_ref": f"#{t1} #{t2}", "account": "AgentAASplitIds",
            "category": "",
        })
        try:
            r1 = await rt.chat(
                text=f"AA的钱440一起还我了 #{t1} #{t2}", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("一次性冲减 440 CNY"), r1["reply"]
            assert "净支出 220" not in r1["reply"]  # exact 40+400, both net 0
            r2 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 2 笔冲减")
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_surplus_merged_round_books_income_row(self, monkeypatch):
        """500 > 40+400: the plan round merges the §3.4 ask (options ①②) —
        ① books 2 capped legs + ONE real income row for the 60 excess."""
        acc_id, (t1, t2) = self._seed("AgentAASurplus", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 500, "currency": "CNY",
            "original_ref": "", "account": "AgentAASurplus", "category": "",
        })
        try:
            r1 = await rt.chat(text="那两笔AA的钱500一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"]
            r2 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("一次性冲减 500 CNY"), r2["reply"]
            assert "多出 60 CNY" in r2["reply"]
            assert [o["value"] for o in r2["options"]] == ["1", "2"]

            r3 = await rt.chat(text="1", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("✅ 已记录 2 笔冲减"), r3["reply"]
            assert "多还的 60 CNY 已记为一笔收入" in r3["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                legs = s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).all()
                assert sorted(float(l.original_amount) for l in legs) == [40.0, 400.0]
                income = s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").one()
                assert float(income.original_amount) == 60.0
                assert income.category_id is None
                assert income.title == "AA 多还款"
                assert income.txn_date == legs[0].txn_date
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_surplus_wrong_amount_replans_with_parked_ids(self, monkeypatch):
        """② clears the amount but KEEPS the parked target ids + named rail —
        the corrected amount re-plans directly, no re-ask of the targets."""
        acc_id, (t1, t2) = self._seed("AgentAASurplus2", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 500, "currency": "CNY",
            "original_ref": "", "account": "AgentAASurplus2", "category": "",
        })
        try:
            r1 = await rt.chat(text="那两笔AA的钱500一起还我了", user_id=TEST_USER_ID)
            r2 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert "多出 60 CNY" in r2["reply"]

            r3 = await rt.chat(text="2", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("这笔的金额是多少"), r3["reply"]

            self._patch(monkeypatch, {
                "type": "refund", "amount": 440, "currency": "CNY",
                "original_ref": "", "account": "AgentAASurplus2", "category": "",
            })
            r4 = await rt.chat(text="440", user_id=TEST_USER_ID)
            assert r4["reply"].startswith("一次性冲减 440 CNY"), r4["reply"]
            assert "多出" not in r4["reply"]

            r5 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r5["reply"].startswith("✅ 已记录 2 笔冲减"), r5["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                legs = s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).all()
                assert sorted(float(l.original_amount) for l in legs) == [40.0, 400.0]
                assert s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_cancel_aborts_zero_writes(self, monkeypatch):
        acc_id, (t1, t2) = self._seed("AgentAASplitX", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 220, "currency": "CNY",
            "original_ref": f"#{t1} #{t2}", "account": "AgentAASplitX",
            "category": "",
        })
        try:
            r1 = await rt.chat(text="那两笔AA的钱220一起还我了", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("一次性冲减 220 CNY")
            r2 = await rt.chat(text="取消", user_id=TEST_USER_ID)
            assert r2["reply"] == "已取消，这笔退款没有记录。"

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_multi_id_answer_survives_hostile_gate(self, monkeypatch):
        """「#12 #15」answers the targets ask: the deterministic multi-id
        bypass must beat a hostile gate (answers=false) + router
        (update_or_delete) — the gate is a coin flip on multi ids."""
        acc_id, (t1, t2) = self._seed("AgentAASplitH", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        record_data = {
            "type": "refund", "amount": 220, "currency": "CNY",
            "original_ref": "", "account": "AgentAASplitH", "category": "",
        }
        hostile_update = json.dumps({
            "intent": "update_or_delete_transaction", "confidence": 0.9,
            "data": {"action": "update", "tx_id": t1, "updates": {}},
        })
        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _HostileGateLLM([
                json.dumps({"intent": "record_transaction", "confidence": 0.95,
                            "data": record_data}),
                hostile_update,   # would only fire WITHOUT the bypass
            ]),
        )
        monkeypatch.setattr(
            "app.agent.graphs.extractors.get_text_llm",
            lambda temperature=0.0: _FakeLLM(json.dumps(record_data)),
        )
        try:
            r1 = await rt.chat(text="那两笔AA的钱220一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"]
            r2 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("一次性冲减 220 CNY"), r2["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_cross_currency_surplus_ask_and_income_arrival_rail(
            self, monkeypatch):
        """USD original (700 CNY base), 800 CNY arrival: the cross branch
        detects net<0 (the detection §3.2 added), asks in the ARRIVAL rail,
        and ① books the capped 700 CNY leg + a 100 CNY income row."""
        acc_id, (t1,) = self._seed("AgentAASplitFX", [
            (100, "球鞋", "StockX", datetime(2026, 3, 5)),
        ])
        # reprice the seed into USD@7 (base 700, ledger CNY)
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            tx = s.get(Transaction, t1)
            tx.original_amount = 100
            tx.currency = "USD"
            tx.exchange_rate = 7.0
            tx.base_amount = 700
            s.commit()
        finally:
            s.close()
        monkeypatch.setattr(
            "app.agent.graphs.nodes.txn_flows.get_rate",
            lambda cur, base, on_date=None: 0.14,  # preview: 800 CNY ≈ 112 USD
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 800, "currency": "CNY",
            "original_ref": f"#{t1}", "account": "AgentAASplitFX", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{t1} AA还了我800块", user_id=TEST_USER_ID)
            assert "净支出 ≈ -12 USD" in r1["reply"], r1["reply"]
            assert "多出 100 CNY" in r1["reply"], r1["reply"]

            r2 = await rt.chat(text="1", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 1 笔冲减"), r2["reply"]
            assert "多还的 100 CNY 已记为一笔收入" in r2["reply"]

            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == t1).one()
                assert refund.currency == "CNY"
                assert float(refund.original_amount) == 700.0
                assert float(refund.base_amount) == 700.0  # cap-derived base
                income = s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").one()
                assert float(income.original_amount) == 100.0
                assert income.currency == "CNY"
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_account_ask_round_then_plan(self, monkeypatch):
        """Unstated rail on a lump: the flow asks the receiving account
        (mirror proxy.settle_ask_account) and the answer round re-plans."""
        acc_id, (t1, t2) = self._seed("AgentAASplitAcc", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        try:
            self._patch(monkeypatch, {
                "type": "refund", "amount": 220, "currency": "CNY",
                "original_ref": "", "account": "", "category": "",
            })
            r1 = await rt.chat(text="那两笔AA的钱220一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"]
            r2 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("几笔一起冲减，还款到了哪个账户"), r2["reply"]

            self._patch(monkeypatch, {
                "type": "refund", "amount": 220, "currency": "CNY",
                "original_ref": "", "account": "AgentAASplitAcc", "category": "",
            })
            r3 = await rt.chat(text="AgentAASplitAcc", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("一次性冲减 220 CNY"), r3["reply"]
            r4 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r4["reply"].startswith("✅ 已记录 2 笔冲减"), r4["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                legs = s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).all()
                assert len(legs) == 2
                assert all(l.account_id == acc_id for l in legs)
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_single_surplus_multi_opt_turns_into_lump(self, monkeypatch):
        """Surplus ③: the arrival actually covers several expenses — the
        current candidate rides into the targets ask and the user's #id list
        re-plans as a lump (edge #3's sibling on the single flow)."""
        acc_id, (t1, t2) = self._seed("AgentAASplit3", [
            (100, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (50, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 150, "currency": "CNY",
            "original_ref": f"#{t1}", "account": "AgentAASplit3", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{t1} AA还了我150", user_id=TEST_USER_ID)
            assert "多出 50 CNY" in r1["reply"], r1["reply"]
            assert [o["value"] for o in r1["options"]] == ["1", "2", "3"]

            r2 = await rt.chat(text="3", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r2["reply"], r2["reply"]
            # the current candidate stays pickable in the options
            assert f"#{t1}" in [o["value"] for o in r2["options"]]

            r3 = await rt.chat(text=f"#{t1} #{t2}", user_id=TEST_USER_ID)
            assert r3["reply"].startswith("一次性冲减 150 CNY"), r3["reply"]
            assert "多出" not in r3["reply"]  # 100 + 50 exact fit

            r4 = await rt.chat(text="确认", user_id=TEST_USER_ID)
            assert r4["reply"].startswith("✅ 已记录 2 笔冲减"), r4["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                legs = s.query(Transaction).filter(
                    Transaction.type == "refund",
                    Transaction.account_id == acc_id).all()
                assert sorted(float(l.original_amount) for l in legs) == [50.0, 100.0]
                assert s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_duplicate_ids_collapse_to_single_target(self, monkeypatch):
        """A double-pasted "#12 #12" is ONE target, not two legs — without
        dedup the planner would FIFO-allocate the same remaining twice and
        the per-leg cap check (committed-rows-only) would let both through,
        breaking Σrefund ≤ original."""
        acc_id, (t1, t2) = self._seed("AgentAASplitDup", [
            (40, "咖啡", "Starbucks", datetime(2026, 3, 1)),
            (400, "晚饭", "海底捞", datetime(2026, 3, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 220, "currency": "CNY",
            "original_ref": "", "account": "AgentAASplitDup", "category": "",
        })
        try:
            r1 = await rt.chat(text="那两笔AA的钱220一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"]

            # duplicate id → unique count 1 → the SINGLE confirm round, no plan
            r2 = await rt.chat(text=f"#{t1} #{t1}", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("退款冲减这笔支出？"), r2["reply"]
            assert f"冲减后净支出 -180 CNY" in r2["reply"]  # 40 cap, 220 arrival
            r3 = await rt.chat(text="取消", user_id=TEST_USER_ID)
            assert "已取消" in r3["reply"]

            from app.database import SessionLocal
            s = SessionLocal()
            try:
                assert s.query(Transaction).filter(
                    Transaction.refunded_txn_id == t1).count() == 0
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_foreign_arrival_surplus_no_rate_menu_records_live(
            self, monkeypatch):
        """Arrival ≠ ledger ≠ original: ① records directly at the live rate —
        the rate menu must NOT fire for a cap-derived plan (its ① answer
        would hijack the surplus ①, and no manual rate can reprice a
        cap-derived leg without busting the cap it came from)."""
        acc_id, (t1,) = self._seed("AgentAASplitFX2", [
            (100, "球鞋", "StockX", datetime(2026, 3, 5)),
        ])
        from app.database import SessionLocal
        s = SessionLocal()
        try:
            tx = s.get(Transaction, t1)
            tx.original_amount = 100
            tx.currency = "USD"
            tx.exchange_rate = 7.0
            tx.base_amount = 700  # ledger CNY
            s.commit()
        finally:
            s.close()
        # HKD→USD 0.1 (preview), HKD→CNY 0.7 (cap math + execute rails)
        monkeypatch.setattr(
            "app.agent.graphs.nodes.txn_flows.get_rate",
            lambda cur, base, on_date=None: {("HKD", "USD"): 0.1}.get((cur, base), 0.7),
        )
        monkeypatch.setattr(
            "app.agent.tools.transactions_tools.get_rate",
            lambda cur, base, on_date=None: 0.7,
        )
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 1100, "currency": "HKD",
            "original_ref": f"#{t1}", "account": "AgentAASplitFX2", "category": "",
        })
        try:
            r1 = await rt.chat(text=f"#{t1} AA还了我1100港币", user_id=TEST_USER_ID)
            assert "净支出 ≈ -10 USD" in r1["reply"], r1["reply"]  # 1100 HKD ≈ 110 USD
            assert "多出 ≈ 100 HKD" in r1["reply"], r1["reply"]

            # ① books straight through — no ①保留HKD rate-menu round in between
            r2 = await rt.chat(text="1", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("✅ 已记录 1 笔冲减"), r2["reply"]
            assert "① 保留 HKD" not in r2["reply"]
            assert "汇率" not in r2["reply"]
            assert "多还的 100 HKD 已记为一笔收入" in r2["reply"]

            s = SessionLocal()
            try:
                refund = s.query(Transaction).filter(
                    Transaction.refunded_txn_id == t1).one()
                assert refund.currency == "HKD"
                assert float(refund.original_amount) == 1000.0  # 700 CNY cap / 0.7
                assert float(refund.base_amount) == 700.0
                income = s.query(Transaction).filter(
                    Transaction.account_id == acc_id,
                    Transaction.type == "income").one()
                assert float(income.original_amount) == 100.0
                assert float(income.base_amount) == 70.0  # 100 HKD × 0.7 live
            finally:
                s.close()
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)


class TestAgentRefDateSignal:
    """AA_REPAY §3.5 through the record flow: a dated original_ref reaches
    the confirm round directly (no pick menu) even when a newer same-amount
    expense would win the undated tiebreak, and a window with no scored row
    falls back to the undated search instead of dead-ending in the ask.
    Seeds/patches ride on the AA split class's helpers."""

    _seed = TestAgentAASplit._seed
    _cleanup = TestAgentAASplit._cleanup
    _patch = TestAgentAASplit._patch
    _runtime = TestAgentAASplit._runtime

    async def test_dated_ref_unique_hit_skips_the_pick_round(self, monkeypatch):
        """Bare「8月15」(no 号/日) names the day on the ref path."""
        acc_id, (old, new) = self._seed("AgentRefDate", [
            (105, "午饭", "", datetime(2026, 8, 15)),
            (105, "晚饭", "", datetime(2026, 10, 20)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 100, "currency": "CNY",
            "original_ref": "8月15那笔", "account": "AgentRefDate", "category": "",
        })
        try:
            r1 = await rt.chat(text="8月15那笔他AA还了我100", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？"), r1["reply"]
            assert f"#{old} 2026-08-15 午饭" in r1["reply"]
            assert f"#{new}" not in r1["reply"]
            assert "净支出 5" in r1["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_window_without_scored_row_falls_back(self, monkeypatch):
        """The named day holds only an unrelated 30 — zero score inside the
        window; the 105 on the 2nd is found by the undated pass, so the
        user still lands on a confirm round rather than the no-match ask."""
        acc_id, (noise, target) = self._seed("AgentRefDateBack", [
            (30, "地铁", "", datetime(2026, 8, 15)),
            (105, "晚饭", "", datetime(2026, 8, 2)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 100, "currency": "CNY",
            "original_ref": "8月15号那笔", "account": "AgentRefDateBack", "category": "",
        })
        try:
            r1 = await rt.chat(text="8月15号那笔他AA还了我100", user_id=TEST_USER_ID)
            assert r1["reply"].startswith("退款冲减这笔支出？"), r1["reply"]
            assert f"#{target}" in r1["reply"]
            assert f"#{noise}" not in r1["reply"]
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)

    async def test_lump_target_answer_naming_two_days_stays_undated(self, monkeypatch):
        """The lump target-set rounds take no date window:「8月15和8月20的晚饭」
        naming two days must still surface BOTH dinners for the plan — a
        first-date-only window would leave one hit and a single confirm."""
        acc_id, (d1, d2) = self._seed("AgentRefDateLump", [
            (150, "晚饭", "", datetime(2026, 8, 15)),
            (150, "晚饭", "", datetime(2026, 8, 20)),
        ])
        rt = await self._runtime()
        self._patch(monkeypatch, {
            "type": "refund", "amount": 300, "currency": "CNY",
            "original_ref": "", "account": "AgentRefDateLump", "category": "",
        })
        try:
            r1 = await rt.chat(text="那几笔晚饭的钱300一起还我了", user_id=TEST_USER_ID)
            assert "冲减哪几笔支出" in r1["reply"], r1["reply"]

            r2 = await rt.chat(text="8月15和8月20的晚饭", user_id=TEST_USER_ID)
            assert r2["reply"].startswith("一次性冲减 300 CNY"), r2["reply"]
            assert f"#{d1} 2026-08-15" in r2["reply"] and f"#{d2} 2026-08-20" in r2["reply"]
            assert r2["options"][0]["value"] == "确认"
        finally:
            rt._pending.pop(str(TEST_USER_ID), None)
            self._cleanup(acc_id)
