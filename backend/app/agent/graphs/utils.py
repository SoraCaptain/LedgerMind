"""Pure helpers for the ledger agent graph — no DB, no graph dependencies."""

import json
import re


def _safe_json(text: str) -> dict:
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return {}


# Natural-language currency aliases users may type instead of a 3-letter code
_CURRENCY_ALIASES: dict[str, str] = {
    "港币": "HKD", "港元": "HKD",
    "人民币": "CNY", "rmb": "CNY", "元": "CNY",
    "日元": "JPY", "日圆": "JPY",
    "美元": "USD", "美金": "USD",
    "欧元": "EUR",
    "英镑": "GBP",
}


def _normalize_account_currency(raw) -> str | None:
    """Normalize a user/LLM-supplied currency code or alias to a 3-letter code.
    Returns None when missing or malformed (caller must ask the user)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    alias = _CURRENCY_ALIASES.get(cleaned.lower())
    if alias:
        return alias
    code = cleaned.upper()
    if len(code) == 3 and code.isalpha():
        return code
    return None
