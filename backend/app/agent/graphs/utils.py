"""Pure helpers for the ledger agent graph — no DB, no graph dependencies."""

import json
import re
from datetime import datetime, timezone


def _compact_answer_separators(text: str) -> str:
    """Collapse whitespace around N=答案 assignment separators before any
    whitespace tokenization — "22 = 奖金" must stay one token or the shape
    check and the answer parser both see bare "22"/"="/"奖金" instead."""
    return re.sub(r"\s*([=＝:：])\s*", r"\1", text or "")


def merge_resume_fields(state: dict) -> dict:
    """hitl_data (fields saved at HITL interrupt time) is the base; the fresh
    classifier extraction only fills/overrides with NON-EMPTY values — the
    classifier template emits explicit nulls ("date":null) which must not
    erase fields extracted earlier (e.g. the receipt's date/time).

    When the classifier judged the message UNRELATED to the pending question
    (answers_pending=False), hitl_data is dropped entirely — stale partial
    fields must not contaminate the fresh message.

    The skip set includes the empty dict/list: extractor resume output never
    MEANS to clear a parked field (its template just didn't fill it) — an
    emitted {} would otherwise wipe parked sub-objects such as the close
    round's updates:{"proxy_closed": true} on a prose "对" answer.
    """
    if state.get("pending_question") and state.get("answers_pending") is False:
        return dict(state.get("preliminary_data") or {})
    base = dict(state.get("hitl_data") or {})
    for k, v in (state.get("preliminary_data") or {}).items():
        if v not in (None, "", [], {}):
            base[k] = v
    return base


def _safe_json(text: str) -> dict:
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    # fenced block — GREEDY braces: non-greedy stops at the first INNER "}"
    # when the payload nests objects (receipt item_lines), silently returning
    # a wrong-but-valid inner dict instead of the full payload
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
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


def _parse_txn_date(raw) -> datetime | None:
    """Parse the LLM-extracted actual occurrence date of a transaction.

    Accepts ISO "YYYY-MM-DD" or full datetime (naive or tz-aware; aware values
    are converted to naive UTC to match the rest of the app). Returns None for
    missing/invalid input so callers fall back to "now" (the column default).
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("null", "none"):
        return None
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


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
