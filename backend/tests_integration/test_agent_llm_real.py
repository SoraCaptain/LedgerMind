"""Layer C — real vLLM end-to-end (requires live LLM endpoint).

Assertion policy for non-deterministic model output: check DB state, runtime
structure (_pending, intents) and non-empty replies — never exact reply text.

Run:  RUN_INTEGRATION=1 uv run pytest tests_integration -m llm -v
"""

import os
from decimal import Decimal

import pytest

from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

pytestmark = [pytest.mark.integration, pytest.mark.llm]

# Unique per run so reruns never collide with leftover users
_RUN_TAG = f"{os.getpid() % 100000:05d}"


class TestRealLLMFlows:
    async def test_bootstrap_ledger_and_first_txn(self, agent_rt, db, llm_base_url):
        rt = agent_rt
        sender = f"+85233{_RUN_TAG}01"

        # Turn 1: first contact, no ledger → soft prompt
        r1 = await rt.chat(text="你好", sender=sender)
        assert r1["reply"]

        user = db.query(User).filter(User.phone == sender).one()

        # Turn 2: create ledger
        r2 = await rt.chat(text="创建账本 日常 HKD", sender=sender)
        ledger = db.query(Ledger).filter(Ledger.owner_id == user.id).one()
        assert ledger.currency == "HKD"

        # Turn 3: first transaction
        r3 = await rt.chat(text="支出 午餐 50 HKD 现金", sender=sender)
        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert float(tx.original_amount) == 50.0
        assert tx.ledger_id == ledger.id

        # Turn 4: query — any structured reply
        r4 = await rt.chat(text="我这个月花了多少钱", sender=sender)
        assert r4["reply"].strip()

    async def test_hitl_missing_amount_real(self, agent_rt, db, llm_base_url):
        rt = agent_rt
        sender = f"+85233{_RUN_TAG}02"

        await rt.chat(text="创建账本 测试 HKD", sender=sender)
        user = db.query(User).filter(User.phone == sender).one()

        # No amount → the graph must interrupt and stash pending state
        r2 = await rt.chat(text="帮我记一笔午饭，用现金付的", sender=sender)
        assert str(user.id) in rt._pending or "多少" in r2["reply"]

        # Answer the question → transaction lands
        r3 = await rt.chat(text="35", sender=sender)
        tx = (
            db.query(Transaction)
            .filter(Transaction.user_id == user.id)
            .order_by(Transaction.id.desc())
            .first()
        )
        assert tx is not None
        assert float(tx.original_amount) == 35.0
        assert str(user.id) not in rt._pending
