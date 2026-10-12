"""Account merge (P3 of AGENT_FLEXIBILITY_PLAN) — service semantics via the
REST endpoint + the agent node's confirm-gated flow."""

import pytest

from app.agent.graphs.nodes.accounts import merge_accounts_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.transaction import Transaction


def _make_account(client, name, acc_type="bank", currency="CNY", **extra):
    resp = client.post(
        "/api/v1/accounts/",
        json={"name": name, "type": acc_type, "default_currency": currency, **extra},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _mk_txn(account_id, amount, type_="expense", to_account_id=None, title="合并测试"):
    from datetime import datetime
    db = SessionLocal()
    try:
        tx = Transaction(
            user_id=1, ledger_id=1, account_id=account_id, to_account_id=to_account_id,
            type=type_, original_amount=amount, currency="CNY",
            base_amount=amount, base_currency="CNY", title=title, merchant=title,
            txn_date=datetime.utcnow(),
        )
        db.add(tx)
        db.commit()
        return tx.id
    finally:
        db.close()


def _cleanup(names):
    db = SessionLocal()
    try:
        ids = [row.id for row in db.query(Account).filter(
            Account.user_id == 1, Account.name.in_(names)).all()]
        db.query(Transaction).filter(
            Transaction.user_id == 1, Transaction.title == "合并测试").delete(
            synchronize_session=False)
        db.query(Account).filter(Account.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


class TestRestMerge:
    def test_same_currency_merge_moves_everything(self, client):
        src = _make_account(client, "八达通w", currency="CNY", aliases=["octopus w"])
        tgt = _make_account(client, "八达通", currency="CNY")
        t1 = _mk_txn(src["id"], 17.1)
        t2 = _mk_txn(tgt["id"], 5.0, to_account_id=src["id"], type_="transfer")

        dry = client.post(f"/api/v1/accounts/{src['id']}/merge",
                          json={"target_account_id": tgt["id"]})
        assert dry.status_code == 200
        body = dry.json()
        assert body["executed"] is False
        assert body["moves"]["transactions_payer"] == 1
        assert body["moves"]["transactions_to_account"] == 1
        assert body["balance_carry"]["amount"] == "0.00"

        done = client.post(f"/api/v1/accounts/{src['id']}/merge",
                           json={"target_account_id": tgt["id"], "execute": True})
        assert done.status_code == 200
        assert done.json()["executed"] is True

        db = SessionLocal()
        try:
            assert db.query(Account).filter(Account.name == "八达通w").count() == 0
            kept = db.query(Account).filter(Account.name == "八达通").one()
            assert set(kept.aliases) >= {"八达通w", "octopus w"}   # name + alias moved
            moved = db.get(Transaction, t1)
            assert moved.account_id == kept.id
            transfer = db.get(Transaction, t2)
            assert transfer.to_account_id == kept.id
        finally:
            db.close()
            _cleanup(["八达通w", "八达通"])

    def test_opening_balance_carried_same_currency(self, client):
        src = _make_account(client, "余额源", currency="HKD")
        tgt = _make_account(client, "余额目标", currency="HKD")
        from decimal import Decimal
        db = SessionLocal()
        try:
            row = db.query(Account).filter(Account.name == "余额源").one()
            row.balance = Decimal("100.00")
            db.commit()
        finally:
            db.close()

        done = client.post(f"/api/v1/accounts/{src['id']}/merge",
                           json={"target_account_id": tgt["id"], "execute": True})
        assert done.status_code == 200
        assert done.json()["balance_carry"]["amount"] == "100.00"
        db = SessionLocal()
        try:
            kept = db.query(Account).filter(Account.name == "余额目标").one()
            assert kept.balance == Decimal("100.00")
        finally:
            db.close()
            _cleanup(["余额源", "余额目标"])

    def test_cross_currency_needs_rate_or_zero_balance(self, client, monkeypatch):
        import app.services.account_merge as am
        src = _make_account(client, "港币源", currency="HKD")
        tgt = _make_account(client, "人民币目标", currency="CNY")

        # zero balance → no rate needed
        done = client.post(f"/api/v1/accounts/{src['id']}/merge",
                           json={"target_account_id": tgt["id"], "execute": True})
        assert done.status_code == 200

        src2 = _make_account(client, "港币源2", currency="HKD")
        from decimal import Decimal
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.name == "港币源2").update(
                {Account.balance: Decimal("100.00")})
            db.commit()
        finally:
            db.close()

        monkeypatch.setattr(am, "get_rate", lambda f, t, on_date=None: None)
        blocked = client.post(f"/api/v1/accounts/{src2['id']}/merge",
                              json={"target_account_id": tgt["id"]})
        assert blocked.status_code == 400
        assert "汇率不可得" in blocked.json()["detail"]

        monkeypatch.setattr(am, "get_rate", lambda f, t, on_date=None: 0.92)
        ok = client.post(f"/api/v1/accounts/{src2['id']}/merge",
                         json={"target_account_id": tgt["id"], "execute": True})
        assert ok.status_code == 200
        assert ok.json()["balance_carry"]["amount"] == "92.00"
        _cleanup(["港币源2", "人民币目标"])

    def test_keep_source_rest_migrates_but_keeps(self, client):
        src = _make_account(client, "保留源", currency="CNY", aliases=["keepalias"])
        tgt = _make_account(client, "保留目标", currency="CNY")
        _mk_txn(src["id"], 8.8)
        done = client.post(f"/api/v1/accounts/{src['id']}/merge",
                           json={"target_account_id": tgt["id"], "execute": True,
                                 "keep_source": True})
        assert done.status_code == 200
        body = done.json()
        assert body["keep_source"] is True and body["executed"] is True
        db = SessionLocal()
        try:
            src_row = db.query(Account).filter(Account.name == "保留源").one()
            assert "keepalias" in (src_row.aliases or [])
            assert db.query(Transaction).filter(
                Transaction.account_id == src["id"]).count() == 0
        finally:
            db.close()
            _cleanup(["保留源", "保留目标"])

    def test_guards(self, client):
        a = _make_account(client, "守卫A")
        b = _make_account(client, "守卫B")
        same = client.post(f"/api/v1/accounts/{a['id']}/merge",
                           json={"target_account_id": a["id"]})
        assert same.status_code == 400
        missing = client.post(f"/api/v1/accounts/{a['id']}/merge",
                              json={"target_account_id": 999999})
        assert missing.status_code == 404
        _cleanup(["守卫A", "守卫B"])


class TestAgentNode:
    @pytest.mark.asyncio
    async def test_confirm_delete_keep_and_cancel(self, client):
        from tests.test_ledger_import_node import _mk_account
        src_id = _mk_account("八达w对话", currency="CNY", aliases=["octopus w"])
        tgt_id = _mk_account("八通达对话", currency="CNY")
        _mk_txn(src_id, 9.9)

        st = {"user_id": 1, "asked_count": 0,
              "preliminary_data": {"source": "八达w对话", "target": "八通达对话"}}
        r = await merge_accounts_node(st)
        ask = r["pending_interrupt_reason"]
        assert "迁移到「八通达对话」" in ask
        assert "迁移完成后是否删除源账户「八达w对话」？" in ask
        assert "回「删除」" in ask and "回「保留」" in ask and "取消" in ask

        parked = r["preliminary_data"]
        cancel = await merge_accounts_node(
            {**st, "asked_count": 1, "text": "取消", "preliminary_data": parked,
             "pending_question": ask})
        assert "已取消" in cancel["reply"]

        # 「保留」→ migrate only: source survives, aliases/balance untouched
        _mk_txn(src_id, 4.4)
        kept = await merge_accounts_node(
            {**st, "asked_count": 1, "text": "保留", "preliminary_data": parked,
             "pending_question": ask})
        assert "已迁移" in kept["reply"] and "已保留" in kept["reply"]
        db = SessionLocal()
        try:
            src_row = db.query(Account).filter(Account.name == "八达w对话").one()
            assert "octopus w" in (src_row.aliases or [])      # aliases stay
            moved = db.query(Transaction).filter(
                Transaction.account_id == src_id).count()
            assert moved == 0                                   # both txns migrated
            tgt_row = db.query(Account).filter(Account.name == "八通达对话").one()
            assert "八达w对话" not in (tgt_row.aliases or [])   # no name alias when kept
        finally:
            db.close()
            _cleanup(["八达w对话", "八通达对话"])

        # separate pair for the standard delete path
        src2 = _mk_account("删除源对话", currency="CNY")
        tgt2 = _mk_account("删除目标对话", currency="CNY")
        _mk_txn(src2, 3.3)
        r2 = await merge_accounts_node(
            {"user_id": 1, "asked_count": 0,
             "preliminary_data": {"source": "删除源对话", "target": "删除目标对话"}})
        yes = await merge_accounts_node(
            {"user_id": 1, "asked_count": 1, "text": "删除",
             "preliminary_data": r2["preliminary_data"],
             "pending_question": r2["pending_interrupt_reason"]})
        assert "已合并" in yes["reply"] and "已删除" in yes["reply"]
        db = SessionLocal()
        try:
            assert db.query(Account).filter(Account.name == "删除源对话").count() == 0
        finally:
            db.close()
            _cleanup(["删除目标对话"])

    @pytest.mark.asyncio
    async def test_missing_slot_asks(self):
        r = await merge_accounts_node(
            {"user_id": 1, "asked_count": 0, "preliminary_data": {"source": "只有源"}})
        assert "合并到" in r["pending_interrupt_reason"]
