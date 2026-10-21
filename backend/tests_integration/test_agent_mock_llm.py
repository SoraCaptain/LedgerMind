"""Layer B — agent graph/runtime HITL flows on real PostgreSQL, FakeLLM classifier.

The handler nodes themselves are deterministic (no LLM); only the classifier is
patched with canned JSON payloads, so these tests drive the FULL runtime path:
runtime.chat → graph → DB writes on PostgreSQL.

NOTE on the currency-mismatch flow: runtime.chat currently double-bumps
asked_count when saving the pending state (node sets 1, runtime adds +1 → 2),
so the ①/②/③ dispatch branch is unreachable through runtime.chat — the second
message falls straight into the confirm-rate branch. The designed sequence is
therefore covered at GRAPH level below; the runtime-level test documents the
current behavior.
"""

from decimal import Decimal

import pytest

from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

pytestmark = pytest.mark.integration

_RECORD = {
    "intent": "record_transaction",
    "confidence": 0.95,
    "data": {"type": "expense", "category": "饮食", "account": "现金"},
    "detected_currency": None,
    "currency_mismatch": False,
}


class TestRecordHITL:
    async def test_missing_amount_resume_creates_txn(self, fake_llm, agent_rt, db, seed_user):
        user, ledger = seed_user("+8523100001")
        rt = agent_rt

        fake_llm(_RECORD)  # classifier extracted category+account but no amount
        r1 = await rt.chat(text="记录午餐", user_id=user.id)
        assert "金额" in r1["reply"]
        assert str(user.id) in rt._pending

        fake_llm({**_RECORD, "data": {**_RECORD["data"], "amount": 50}})
        r2 = await rt.chat(text="50", user_id=user.id)
        assert "#ID" in r2["reply"]
        # the unmatched-category record parks the one-shot correction window
        # (runtime._maybe_set_correction_pending) in the same slot — the amount
        # question itself must be gone
        pend = rt._pending.get(str(user.id))
        assert pend is None or pend["step"] == "category_correction"

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.original_amount == Decimal("50")
        assert tx.ledger_id == ledger.id
        assert tx.currency == "HKD"        # falls back to ledger currency
        assert tx.exchange_rate is None    # same currency → NULL rate
        assert tx.txn_date is not None     # column default (now)

    async def test_backdated_txn_date(self, fake_llm, agent_rt, db, seed_user):
        from datetime import date

        user, ledger = seed_user("+8523100002")
        rt = agent_rt
        fake_llm({**_RECORD, "data": {**_RECORD["data"], "amount": 50, "date": "2025-06-01"}})
        r = await rt.chat(text="去年6月1号午饭花了50", user_id=user.id)
        assert "#ID" in r["reply"]

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.txn_date.date() == date(2025, 6, 1)   # actual occurrence date kept
        assert tx.created_at.date() != date(2025, 6, 1)  # entry time is separate


class TestCurrencyMismatchGraph:
    """The designed ①→汇率→确认 sequence, driven at graph level."""

    async def test_user_provided_rate_flow(self, fake_llm, db, seed_user, monkeypatch):
        import app.agent.graphs.nodes.txn_flows as node_tx
        import app.agent.tools.transactions_tools as tools_tx

        # Deterministic "live" rate regardless of frankfurter availability
        monkeypatch.setattr(node_tx, "get_rate", lambda f, t, on_date=None: 7.8)
        monkeypatch.setattr(tools_tx, "get_rate", lambda f, t, on_date=None: 7.8)

        user, ledger = seed_user("+8523100011")  # HKD ledger

        from app.agent.graphs.ledger_graph import build_ledger_graph

        graph = await build_ledger_graph()
        base = {
            "user_id": user.id,
            "current_ledger_id": ledger.id,
            "current_ledger_currency": "HKD",
            "current_ledger_name": ledger.name,
            "has_any_ledger": True,
            "conversation_history": [],
            "retry_count": 0,
            "max_retries": 2,
        }
        mismatch_data = {"type": "expense", "amount": 100, "currency": "USD",
                         "account": "现金", "category": "饮食"}
        payload = {"intent": "record_transaction", "confidence": 0.95,
                   "data": mismatch_data, "detected_currency": "USD",
                   "currency_mismatch": True}

        # Turn 1: mismatch detected → 3-choice question
        fake_llm(payload)
        r1 = await graph.ainvoke({**base, "text": "花了100美元", "asked_count": 0})
        assert r1.get("pending_interrupt_reason") and "①" in r1["pending_interrupt_reason"]

        # Turn 2: user picks ① (will provide the rate) → rate prompt
        r2 = await graph.ainvoke({**base, "text": "1", "asked_count": 1,
                                  "currency_mismatch": True})
        assert r2.get("pending_interrupt_reason") and "汇率" in r2["pending_interrupt_reason"]

        # Turn 3: user types the rate → recorded with the manual rate
        fake_llm({**payload, "data": {**mismatch_data, "user_choice": "user_rate"}})
        r3 = await graph.ainvoke({**base, "text": "7.8", "asked_count": 2,
                                  "currency_mismatch": True})
        assert r3.get("reply") and "#ID" in r3["reply"]

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.currency == "USD"
        assert tx.exchange_rate == Decimal("7.8")
        assert tx.foreign_currency == "USD"
        assert tx.base_amount == Decimal("780")
        assert tx.base_currency == "HKD"

    async def test_runtime_resume_records_with_agent_rate(
        self, fake_llm, agent_rt, db, seed_user, monkeypatch
    ):
        """The designed ①②③ sequence, reachable at runtime since the
        user_choice-branching fix (the asked_count double-bump used to skip
        the menu and record on turn 2). ② fetches the rate and asks for
        confirmation; yes records."""
        import app.agent.graphs.nodes.txn_flows as node_tx
        import app.agent.tools.transactions_tools as tools_tx

        monkeypatch.setattr(node_tx, "get_rate", lambda f, t, on_date=None: 7.8)
        monkeypatch.setattr(tools_tx, "get_rate", lambda f, t, on_date=None: 7.8)

        user, ledger = seed_user("+8523100012")
        rt = agent_rt

        fake_llm({"intent": "record_transaction", "confidence": 0.95,
                  "data": {"type": "expense", "amount": 100, "currency": "USD",
                           "account": "现金", "category": "饮食"},
                  "detected_currency": "USD", "currency_mismatch": True})
        r1 = await rt.chat(text="花了100美元", user_id=user.id)
        assert "①" in r1["reply"]
        assert str(user.id) in rt._pending

        r2 = await rt.chat(text="2", user_id=user.id)  # agent rate → confirm ask
        assert "7.8" in r2["reply"] and "确认" in r2["reply"]
        assert str(user.id) in rt._pending  # still pending confirmation

        r3 = await rt.chat(text="yes", user_id=user.id)
        assert "#ID" in r3["reply"]

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.currency == "USD"
        assert tx.exchange_rate == Decimal("7.8")
        assert tx.base_amount == Decimal("780")


class TestNewUserBootstrap:
    async def test_soft_prompt_then_create_ledger_then_first_txn(
        self, fake_llm, agent_rt, db
    ):
        rt = agent_rt
        sender = "+8523100021"

        # Turn 1: unknown sender, no ledger → soft prompt + pending
        fake_llm({"intent": "help", "confidence": 0.3, "data": {},
                  "detected_currency": None, "currency_mismatch": False})
        r1 = await rt.chat(text="你好", sender=sender)
        assert "账本" in r1["reply"]
        assert r1.get("pending")

        user = db.query(User).filter(User.phone == sender).one()  # auto-upserted

        # Turn 2: create ledger (resume from pending)
        fake_llm({"intent": "create_ledger", "confidence": 0.95,
                  "data": {"name": "日常", "currency": "HKD"},
                  "detected_currency": None, "currency_mismatch": False})
        r2 = await rt.chat(text="创建账本 日常 HKD", sender=sender)
        assert "日常" in r2["reply"]

        ledger = db.query(Ledger).filter(Ledger.owner_id == user.id).one()
        assert ledger.currency == "HKD"
        db.refresh(user)
        assert user.last_ledger_id == ledger.id  # auto-activated

        from app.models.account import Account
        from app.models.category import Category

        cats = db.query(Category).filter(Category.user_id == user.id).all()
        assert len(cats) >= 11  # default categories seeded per user
        acc_names = {a.name for a in db.query(Account).filter(Account.user_id == user.id)}
        assert {"支付宝", "微信", "现金"} <= acc_names  # default accounts seeded

        # Turn 3: first transaction in the new ledger
        fake_llm({**_RECORD, "data": {**_RECORD["data"], "amount": 50}})
        r3 = await rt.chat(text="午餐50", sender=sender)
        assert "#ID" in r3["reply"]

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.ledger_id == ledger.id
        assert tx.original_amount == Decimal("50")

        # Chat history persisted to PostgreSQL
        from app.models.chat_message import ChatMessage

        assert db.query(ChatMessage).filter(ChatMessage.user_id == user.id).count() >= 6
