"""Attachment overrides beat the router's self-rated confidence.

Online APIs hedge correct answers at 0.3; the low-confidence gate (< 0.4 →
help) used to fire BEFORE the attachment overrides, so every attachment+note
message landed in help. A statement file is decisive on its own (the note is
just an account hint) and must survive even unparseable router output; a
photo rescues only receipt-flavored intents — a clearly-other intent keeps
its low-confidence help (no surprise recording off OCR).
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.classifier import intent_classifier_node


def _router(payload: dict | str):
    content = payload if isinstance(payload, str) else json.dumps(payload)
    fake = AsyncMock()
    fake.ainvoke.return_value = type("R", (), {"content": content})()
    return fake


async def test_file_with_note_survives_low_confidence():
    """The cloud regression: correct parse_statement JSON rated 0.3."""
    fake = _router({"intent": "parse_statement", "confidence": 0.3, "data": {}})
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "这是汇丰的月结单",
            "file_path": "/tmp/stmt.pdf",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_statement"
    assert result["intent_confidence"] == 0.3


async def test_file_with_note_survives_unparseable_router():
    fake = _router("我觉得可能是想对账吧，不太确定")
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "这是汇丰的月结单",
            "file_path": "/tmp/stmt.pdf",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_statement"


async def test_image_receipt_intent_low_confidence_passes_gate():
    fake = _router({"intent": "parse_receipt", "confidence": 0.3, "data": {}})
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "记账",
            "image_path": "/tmp/r.jpg",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_receipt"
    assert result["intent_confidence"] == 0.3


async def test_image_record_intent_low_confidence_rescued():
    fake = _router({"intent": "record_transaction", "confidence": 0.35, "data": {}})
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "午餐",
            "image_path": "/tmp/r.jpg",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "parse_receipt"


async def test_image_other_intent_low_confidence_still_help():
    """No surprise recording: an unconvinced non-receipt reading keeps help."""
    fake = _router({"intent": "analysis", "confidence": 0.3, "data": {}})
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "这个月吃得是不是太多了",
            "image_path": "/tmp/r.jpg",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "help"
    assert "没太理解" in (result.get("reply") or "")


async def test_no_attachment_low_confidence_still_help():
    fake = _router({"intent": "record_transaction", "confidence": 0.3, "data": {}})
    with patch("app.agent.graphs.classifier.get_text_llm", return_value=fake):
        result = await intent_classifier_node({
            "text": "嗯",
            "user_id": 1,
            "conversation_history": [],
        })
    assert result["intent"] == "help"
