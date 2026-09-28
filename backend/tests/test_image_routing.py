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
    """Regression: 「日元旅游」+图 was classified as plain record_transaction,
    which asked the user for the amount while holding their photo — OCR never
    ran. With an image attached, record_transaction is deterministically
    rerouted to the receipt flow."""
    response = type("R", (), {"content": json.dumps(
        {"intent": "record_transaction", "confidence": 0.9,
         "data": {"type": "expense", "account": "日本旅游"}}
    )})()
    fake = AsyncMock()
    fake.ainvoke.return_value = response
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "日元旅游",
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
