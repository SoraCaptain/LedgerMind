"""Layer D — Signal webhook inbound simulation.

Inbound: POST /api/v1/webhook/signal with a fake signal-cli envelope.
Outbound: SIGNAL_PHONE_NUMBER is cleared in conftest, so _send_signal_reply
is a no-op log — no real Signal messages are ever sent.

Covers both routing paths:
  - agent graph (FakeLLM classifier)
  - legacy classify_message fallback (mocked)
"""

import pytest

from app.models.transaction import Transaction

pytestmark = pytest.mark.integration


def _envelope(phone: str, text: str) -> dict:
    return {"envelope": {"source": phone, "dataMessage": {"message": text}}}


class TestWebhookAgentPath:
    def test_record_via_agent_graph(self, fake_llm, client, db, seed_user):
        user, ledger = seed_user("+8523200001")
        fake_llm({
            "intent": "record_transaction", "confidence": 0.95,
            "data": {"type": "expense", "amount": 50, "currency": "HKD",
                     "category": "饮食", "account": "现金"},
            "detected_currency": None, "currency_mismatch": False,
        })

        r = client.post(
            "/api/v1/webhook/signal",
            json=_envelope(user.phone, "支出 午餐 50 HKD 现金"),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "ok"
        assert body["via"] == "agent_graph"
        assert body["intent"] == "record_transaction"

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert float(tx.original_amount) == 50.0
        assert tx.ledger_id == ledger.id

    def test_empty_message_ignored(self, client):
        r = client.post(
            "/api/v1/webhook/signal",
            json=_envelope("+8523200009", "   "),
        )
        assert r.status_code == 200
        assert r.json()["status"] == "ignored"


class TestWebhookLegacyFallback:
    def test_record_via_classify_message(self, client, db, seed_user, monkeypatch):
        from app.routers import signal_webhook as sw

        user, ledger = seed_user("+8523200011")

        def fake_classify(text, url, model=None, api_key=None):
            return {"intent": "record_transaction",
                    "data": {"type": "expense", "amount": 25, "currency": "HKD",
                             "category": "饮食", "account": "现金"}}

        monkeypatch.setattr(sw, "classify_message", fake_classify)

        # Force the fallback: agent runtime must appear uninitialized
        from app.agent.runtime import agent_runtime

        was_app = agent_runtime.app
        agent_runtime.app = None
        try:
            r = client.post(
                "/api/v1/webhook/signal",
                json=_envelope(user.phone, "支出 打车 25 HKD"),
            )
        finally:
            agent_runtime.app = was_app

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "ok"
        assert body["transaction_id"]

        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert float(tx.original_amount) == 25.0
