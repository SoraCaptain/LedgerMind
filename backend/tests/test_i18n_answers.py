"""Slice-2 (I18N_DESIGN.md pins 4+6): EN keywords in every deterministic
answer set + Traditional→Simplified fold at matching boundaries.

Delivered behavior locked here:
- 「確認」/「繼續」 fold to their simplified forms and hit the zero-LLM
  resume paths;
- 「現金」/「支付寶」/「餐飲」 resolve exact against simplified entities;
- English answer words (yes/no/confirm/cancel/continue/stop/ignore/skip/
  all/next page/previous page/page N/new) work in every deterministic
  round, zh flows unchanged;
- the user's original text is never rewritten (fold is compare-only).
"""

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.classifier import (
    _MENU_ANSWERS,
    _statement_answer_shaped,
    intent_classifier_node,
)
from app.agent.graphs.nodes.reconcile_common import _parse_actions
from app.agent.i18n import fold_script
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category

from tests.conftest import TEST_USER_ID


# ── routing: fold + EN words reach the zero-LLM resume paths ──────────────

def test_shaped_folds_traditional_answers():
    assert _statement_answer_shaped("確認")          # menu word, folded ≡ 确认
    assert _statement_answer_shaped("繼續")          # walk word, folded ≡ 继续
    assert _statement_answer_shaped("刪B")           # action verb, folded ≡ 删B
    assert _statement_answer_shaped("第3頁")         # page jump, folded ≡ 第3页
    assert _statement_answer_shaped("全部跳過")      # skip-all, folded


def test_shaped_english_words_and_phrases():
    assert _statement_answer_shaped("continue")      # single latin word
    assert _statement_answer_shaped("next page")     # known EN phrase
    assert _statement_answer_shaped("previous page")
    assert _statement_answer_shaped("page 3")
    assert not _statement_answer_shaped("please delete everything")
    assert not _statement_answer_shaped("帮我记个午餐")  # zh prose → gate


async def test_traditional_menu_answer_resumes_without_llm():
    """「確認」 to a pending menu routes back to the asking intent with zero
    LLM calls (the pre-slice behavior of 「确认」)."""
    from unittest.mock import patch

    with patch("app.agent.graphs.classifier.get_text_llm") as llm_factory:
        result = await intent_classifier_node({
            "text": "確認",
            "user_id": 1,
            "conversation_history": [],
            "intent": "record_transaction",
            "pending_question": "按 7.8 入账，确认？(yes/no)",
            "preliminary_data": {"type": "expense", "amount": 50},
        })
    assert result["intent"] == "record_transaction"
    assert result["preliminary_data"]["amount"] == 50
    llm_factory.assert_not_called()  # deterministic, no LLM burn


def test_menu_answers_contain_english_confirm_cancel():
    assert "confirm" in _MENU_ANSWERS and "cancel" in _MENU_ANSWERS
    assert fold_script("取消").lower() in _MENU_ANSWERS  # 「取消」 folded


# ── action grammar (shared kernel): EN twins + fold, original preserved ────

def _payload(n=4):
    return {"missing": [{"k": i} for i in range(n)],
            "fixes": [{"key": "A", "kind": "wrong"}], "fills": []}


def test_parse_actions_english_twins():
    assert _parse_actions("ignore", _payload())["ignore"] is True
    assert _parse_actions("skip", _payload())["ignore"] is True
    assert _parse_actions("all", _payload())["missing"] == {1, 2, 3, 4}
    # zh unchanged
    assert _parse_actions("忽略", _payload())["ignore"] is True
    assert _parse_actions("全部补记 1-2", _payload())["missing"] == {1, 2, 3, 4}


def test_parse_actions_folds_traditional_verbs():
    parsed = _parse_actions("刪A", _payload())
    assert parsed["fixes"] == {"A": "删"}


def test_parse_actions_bad_tokens_echo_original_spelling():
    parsed = _parse_actions("補z", _payload())   # lowercase letter: unparseable
    assert parsed["bad"] == ["補z"]              # never the folded form


# ── import pager: EN navigation words ─────────────────────────────────────

def test_page_nav_english_words():
    from app.agent.graphs.nodes.ledger_import import _page_nav_request

    payload = {"page": 2, "missing": [1] * 25}   # 3 pages of 10
    assert _page_nav_request("next", payload) == 3
    assert _page_nav_request("next page", payload) == 3
    assert _page_nav_request("previous page", payload) == 1
    assert _page_nav_request("first", payload) == 1
    assert _page_nav_request("last", payload) == 3
    assert _page_nav_request("page 1", payload) == 1
    assert _page_nav_request("Page 3", payload) == 3
    # zh + traditional unchanged
    assert _page_nav_request("下页", payload) == 3
    assert _page_nav_request("第1页", payload) == 1
    assert _page_nav_request("第3頁", payload) == 3
    assert _page_nav_request("record 1 and 2", payload) is None  # not nav


def test_chunk_stop_words_english():
    from app.agent.graphs.nodes.ledger_import import _CHUNK_STOP_WORDS

    assert "stop" in _CHUNK_STOP_WORDS and "end" in _CHUNK_STOP_WORDS
    assert fold_script("停").lower() in _CHUNK_STOP_WORDS


def test_all_skip_words_english_and_traditional():
    """The membership checks fold+lower, so mixed-case EN and traditional
    input hit the zero-LLM skip path."""
    from app.agent.graphs.nodes.ledger_import import _ALL_SKIP_WORDS

    assert "skip all" in _ALL_SKIP_WORDS and "ignore all" in _ALL_SKIP_WORDS
    assert fold_script("全部跳過").lower() in _ALL_SKIP_WORDS
    assert fold_script("Skip All").lower() in _ALL_SKIP_WORDS


def test_month_actions_folds_traditional_month_token():
    from app.agent.graphs.nodes.ledger_import import _parse_month_actions

    payload = {"missing": [
        {"date": "2026-03-05", "amount": 1, "currency": "CNY"},
        {"date": "2026-04-05", "amount": 1, "currency": "CNY"},
    ]}
    parsed = _parse_month_actions("補2026-03", payload)
    assert parsed["missing"] == {1} and not parsed["bad"]


def test_recover_yes_words_english():
    from app.agent.graphs.nodes.statements import _RECOVER_YES_WORDS

    for w in ("ok", "continue", "use it", "yes"):
        assert w in _RECOVER_YES_WORDS
    assert fold_script("繼續").lower() in _RECOVER_YES_WORDS


# ── resolvers: fold hits exact at every entity tier ───────────────────────

# seeded (simplified) names — cleanup must match what the DB stores, and it
# also sweeps rows leaked by earlier failed runs of these tests
_ACCOUNT_NAMES = ("现金fold", "fold测试户", "乙七户", "支付宝i18n")
_CATEGORY_NAMES = ("餐饮fold",)


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name.in_(_ACCOUNT_NAMES)
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name.in_(_CATEGORY_NAMES)
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_traditional_account_resolves_exact():
    """「現金」 must hit the account named 现金 as an EXACT tier-1 match —
    the similarity tier is not a fallback here (ratio 0.5 < 0.6)."""
    from app.agent.graphs.resolvers import _resolve_account

    _cleanup()
    db = SessionLocal()
    try:
        cash = Account(user_id=TEST_USER_ID, name="现金fold", type="cash",
                       default_currency="CNY", balance=0)
        db.add(cash)
        db.commit()
        acc, reason = _resolve_account(db, "現金fold", TEST_USER_ID)
        assert acc is not None and reason == "exact"
        assert acc.name == "现金fold"          # stored name never rewritten
        # simplified input keeps today's behavior
        acc2, reason2 = _resolve_account(db, "现金fold", TEST_USER_ID)
        assert acc2 is not None and reason2 == "exact"
    finally:
        db.close()
        _cleanup()


def test_traditional_account_alias_tier():
    from app.agent.graphs.resolvers import _resolve_account

    _cleanup()
    db = SessionLocal()
    try:
        acc = Account(user_id=TEST_USER_ID, name="乙七户", type="cash",
                      default_currency="CNY", balance=0, aliases=["現金fold"])
        db.add(acc)
        db.commit()
        got, reason = _resolve_account(db, "現金fold", TEST_USER_ID)
        assert got is not None and reason == "alias"
    finally:
        db.close()
        _cleanup()


def test_traditional_category_resolves_exact():
    from app.agent.graphs.resolvers import _resolve_category

    _cleanup()
    db = SessionLocal()
    try:
        cat = Category(user_id=TEST_USER_ID, name="餐饮fold", type="expense")
        db.add(cat)
        db.commit()
        got = _resolve_category(db, "餐飲fold", TEST_USER_ID)
        assert got is not None and got.name == "餐饮fold"
    finally:
        db.close()
        _cleanup()


async def test_fold_input_string_never_mutated():
    s = "現金支付寶繼續"
    before = s
    fold_script(s)
    assert s == before


# ── mismatch confirm round: EN words ──────────────────────────────────────

_RATE_ROUND_STATE = {
    "user_id": TEST_USER_ID,
    "current_ledger_id": 1, "current_ledger_currency": "CNY",
    "current_ledger_name": "TestLedger", "has_any_ledger": True,
    "conversation_history": [], "asked_count": 2,
}


def _rate_round_pending():
    return {"type": "expense", "amount": 100, "currency": "JPY",
            "account": "支付宝", "title": "i18n-confirm", "user_choice": "agent_rate",
            "exchange_rate": 0.05, "foreign_currency": "JPY",
            "foreign_currency_rate": 0.05}


async def test_agent_rate_confirm_english_records():
    """② round: bare "confirm" records at the quoted rate (EN twin of 确认)."""
    from app.agent.graphs.nodes.transactions import record_transaction_node
    from app.models.transaction import Transaction

    db = SessionLocal()
    try:
        db.add(Account(user_id=TEST_USER_ID, name="支付宝i18n", type="alipay",
                       default_currency="CNY", balance=0))
        db.commit()
    finally:
        db.close()
    pending = _rate_round_pending()
    pending["account"] = "支付宝i18n"
    try:
        r = await record_transaction_node({
            **_RATE_ROUND_STATE, "text": "confirm",
            "preliminary_data": pending, "hitl_data": pending,
        })
        assert "已记录" in r["reply"], r["reply"]
    finally:
        db = SessionLocal()
        try:
            db.query(Transaction).filter(
                Transaction.user_id == TEST_USER_ID,
                Transaction.title == "i18n-confirm").delete(synchronize_session=False)
            db.query(Account).filter(
                Account.user_id == TEST_USER_ID, Account.name == "支付宝i18n"
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def test_agent_rate_cancel_english_aborts():
    from app.agent.graphs.nodes.transactions import record_transaction_node

    pending = _rate_round_pending()
    r = await record_transaction_node({
        **_RATE_ROUND_STATE, "text": "cancel",
        "preliminary_data": pending, "hitl_data": pending,
    })
    assert "已取消" in r["reply"]
