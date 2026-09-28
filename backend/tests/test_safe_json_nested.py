"""_safe_json must parse fenced LLM JSON with NESTED objects.

Regression: local Qwen fences its receipt-extraction JSON (```json ... ```);
the fence regex was non-greedy, so {"amount":1,"item_lines":[{...}]} matched
only up to the first inner "}" — returning one item line as the whole
payload. Amount went missing and the agent asked the user for it although
OCR + extraction had both succeeded.
"""

from app.agent.graphs.utils import _safe_json


def test_plain_json():
    assert _safe_json('{"a": 1}') == {"a": 1}


def test_fenced_flat_json():
    assert _safe_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_fenced_nested_json_returns_full_payload():
    raw = (
        "```json\n"
        "{\n"
        '  "type": "expense",\n'
        '  "amount": 190,\n'
        '  "item_lines": [\n'
        '    {"name": "コーヒー", "qty": 1, "total": 190}\n'
        "  ]\n"
        "}\n"
        "```"
    )
    out = _safe_json(raw)
    # the FULL object, not the truncated first inner item line
    assert out.get("amount") == 190
    assert out.get("type") == "expense"
    assert len(out.get("item_lines", [])) == 1


def test_unfenced_nested_json():
    out = _safe_json('前置说明 {"amount": 5, "items": [{"x": 1}]} 后置')
    assert out.get("amount") == 5


def test_garbage_returns_empty_dict():
    assert _safe_json("not json at all") == {}
    assert _safe_json("```json\n{broken\n```") == {}
