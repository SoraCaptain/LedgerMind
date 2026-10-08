"""Image-bearing chat must route to the receipt flow.

Regression: image_path lived in state but intent_classifier_node only saw the
(empty) text — classified it as help and OCR never ran. An image with no text
now short-circuits to parse_receipt deterministically (no LLM call); an image
WITH text tells the classifier the image exists.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.classifier import intent_classifier_node


async def test_image_without_text_shortcircuits_to_parse_receipt():
    with patch("app.agent.graphs.classifier.get_text_llm") as llm_factory:
        result = await intent_classifier_node({
            "text": "",
            "image_path": "/tmp/whatever.png",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_receipt"
    assert result["intent_confidence"] == 1.0
    llm_factory.assert_not_called()  # deterministic route, no LLM burn


async def test_image_with_text_still_classifies_but_prompt_mentions_image():
    response = type("R", (), {"content": json.dumps(
        {"intent": "parse_receipt", "confidence": 0.9, "data": {}}
    )})()
    captured = {}

    async def capture(messages):
        captured["prompt"] = messages[0]["content"]
        return response

    fake = AsyncMock()
    fake.ainvoke = capture
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "帮我记一下这个",
            "image_path": "/tmp/x.jpg",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_receipt"
    assert "附带了一张图片" in captured["prompt"]


async def test_image_with_record_text_overrides_to_parse_receipt():
    """Regression: 「日元旅游」+photo classified as plain record_transaction,
    which asked the user for the amount while holding their photo — OCR never
    ran. With an image attached, record_transaction is deterministically
    rerouted to the receipt flow. A bare ACCOUNT NAME gets classified as an
    account query — and 「日元」 as switch_ledger (ledger 日币) — rerouted
    the same way."""
    for misclassified in ("record_transaction", "query_accounts", "switch_ledger"):
        response = type("R", (), {"content": json.dumps(
            {"intent": misclassified, "confidence": 0.9, "data": {}}
        )})()
        fake = AsyncMock()
        fake.ainvoke.return_value = response
        with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
            result = await intent_classifier_node({
                "text": "日元",
                "image_path": "/tmp/y.jpg",
                "user_id": 1,
                "conversation_history": [],
            })
        assert result["intent"] == "parse_receipt", misclassified


async def test_image_with_manage_family_dispatch_still_forces_receipt():
    """The photo override must survive family dispatch: a photo-accompanied
    text that routes to `manage` and resolves to a receipt-hostile member
    (switch_ledger) still lands in parse_receipt. The pre-dispatch override
    alone can't see members resolved after it."""
    from unittest.mock import AsyncMock as _AM

    router_resp = type("R", (), {"content": json.dumps(
        {"intent": "manage", "confidence": 0.95, "data": {}})})()
    dispatch_resp = type("R", (), {"content": json.dumps(
        {"intent": "switch_ledger", "data": {"target_currency": "JPY"}})})()

    router_llm, dispatch_llm = _AM(), _AM()
    router_llm.ainvoke.return_value = router_resp
    dispatch_llm.ainvoke.return_value = dispatch_resp
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=router_llm), \
         patch("app.agent.graphs.extractors.get_text_llm", return_value=dispatch_llm):
        result = await intent_classifier_node({
            "text": "日元",
            "image_path": "/tmp/y.jpg",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_receipt"


async def test_plain_text_unaffected():
    response = type("R", (), {"content": json.dumps(
        {"intent": "help", "confidence": 0.9, "data": {}}
    )})()
    captured = {}

    async def capture(messages):
        captured["prompt"] = messages[0]["content"]
        return response

    fake = AsyncMock()
    fake.ainvoke = capture
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "你好",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "help"
    assert "附带了一张图片" not in captured["prompt"]


async def test_receipt_extraction_receives_user_note(tmp_path, monkeypatch):
    """The text sent alongside the image reaches the extraction prompt as a
    hint (「日元旅游」= account), instead of being ignored."""
    import json as _json
    from unittest.mock import patch as _patch

    import app.agent.graphs.nodes.receipts as receipts_mod

    img = tmp_path / "r.jpg"
    img.write_bytes(b"fake")

    fields = {"type": "expense", "amount": 190, "currency": "JPY",
              "account": "日本旅游", "category": "饮食"}
    fake_llm = AsyncMock()
    captured = {}

    async def ainvoke(messages):
        captured["prompt"] = messages[0]["content"]
        return type("R", (), {"content": _json.dumps(fields, ensure_ascii=False)})()

    fake_llm.ainvoke = ainvoke

    class FakeOCR:
        @staticmethod
        def invoke(payload):
            return _json.dumps({"text": "GOZZO TOTAL 190 JPY"})

    with _patch.object(receipts_mod, "get_text_llm", return_value=fake_llm), \
         _patch.object(receipts_mod, "ocr_image_tool", FakeOCR):
        r = await receipts_mod.parse_receipt_node({
            "text": "日元旅游", "user_id": 1,
            "current_ledger_id": 1, "current_ledger_currency": "JPY",
            "current_ledger_name": "TestLedger", "has_any_ledger": True,
            "conversation_history": [], "retry_count": 0, "max_retries": 2,
            "asked_count": 0, "image_path": str(img),
            "preliminary_data": {},
        })
    assert "用户随图附言：日元旅游" in captured["prompt"]
    # the note-derived account survives into the flow's fields
    assert r.get("preliminary_data", {}).get("account") == "日本旅游" or "日本旅游" in r.get("reply", "")
