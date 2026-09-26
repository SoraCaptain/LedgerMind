"""Account-name resolution: case-insensitive literal match + user aliases.

Regression: "Alipay 余额改为 11.04" used to resolve to the 支付宝 account —
the exact match was case-sensitive (missing lowercase 'alipay'), and a
hardcoded bilingual alias map (alipay→支付宝) then hijacked the lookup before
contains/similarity could run. Literal names (CI) must now always win, with
user-managed aliases as the last tier only.
"""

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import update_account_node
from app.agent.graphs.resolvers import _account_clarify_text, _resolve_account
from app.database import SessionLocal
from app.models.account import Account


def _mk_acc(name: str, currency: str = "CNY", aliases: list | None = None,
            user_id: int = 1, type_: str = "cash") -> int:
    """Create an account durably; return its id."""
    db = SessionLocal()
    try:
        acc = Account(user_id=user_id, name=name, type=type_,
                      default_currency=currency, aliases=aliases)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_acc(acc_id: int) -> None:
    db = SessionLocal()
    try:
        acc = db.get(Account, acc_id)
        if acc:
            db.delete(acc)
            db.commit()
    finally:
        db.close()


def test_ci_exact_beats_alias_redirect(db):
    """The incident: 'Alipay' with both 支付宝 and literal 'alipay' existing
    must hit the literal account, not be redirected to 支付宝."""
    zh = _mk_acc("R支付宝")
    en = _mk_acc("Ralipay")
    try:
        acc, reason = _resolve_account(db, "Ralipay", 1)
        assert (acc.id, reason) == (en, "exact")
        acc, reason = _resolve_account(db, "RALIPAY", 1)
        assert (acc.id, reason) == (en, "exact")
    finally:
        _rm_acc(zh)
        _rm_acc(en)


def test_literal_name_wins_over_backfilled_alias(db):
    """支付宝 carries alias 'zqalipay', but a literal account named 'ZQAlipay'
    exists: the literal account wins (CI exact), the alias never hijacks it."""
    zh = _mk_acc("A支付宝", aliases=["zqalipay"])
    en = _mk_acc("ZQAlipay")
    try:
        acc, reason = _resolve_account(db, "zqalipay", 1)
        assert (acc.id, reason) == (en, "exact")
    finally:
        _rm_acc(zh)
        _rm_acc(en)


def test_user_alias_resolves_when_no_literal(db):
    """Only 支付宝(aliases=['alipay']) exists: 'alipay' bridges via the alias."""
    zh = _mk_acc("B支付宝", aliases=["alipay"])
    try:
        acc, reason = _resolve_account(db, "alipay", 1)
        assert (acc.id, reason) == (zh, "alias")
        acc, reason = _resolve_account(db, "Alipay", 1)  # alias match is CI too
        assert (acc.id, reason) == (zh, "alias")
    finally:
        _rm_acc(zh)


def test_alias_collision_is_ambiguous(db):
    a = _mk_acc("C甲", aliases=["mb"])
    b = _mk_acc("C乙", aliases=["MB"])
    try:
        acc, reason = _resolve_account(db, "mb", 1)
        assert (acc, reason) == (None, "ambiguous")
        text = _account_clarify_text(db, "mb", 1, "ambiguous")
        assert "C甲" in text and "C乙" in text
    finally:
        _rm_acc(a)
        _rm_acc(b)


def test_hardcoded_bilingual_map_is_gone(db):
    """现金 WITHOUT aliases: 'cash' no longer resolves (the old built-in
    alipay→支付宝 … map was removed in favor of account aliases)."""
    acc_id = _mk_acc("D现金")
    try:
        acc, reason = _resolve_account(db, "cash", 1)
        assert (acc, reason) == (None, "not_found")
    finally:
        _rm_acc(acc_id)


def test_contains_match_is_case_insensitive(db):
    acc_id = _mk_acc("Ehsbc")
    try:
        acc, reason = _resolve_account(db, "SB", 1)  # 'sb' ⊂ 'ehsbc' (CI)
        assert (acc.id, reason) == (acc_id, "fuzzy")
    finally:
        _rm_acc(acc_id)


async def test_agent_update_aliases_dedupes_and_persists():
    acc_id = _mk_acc("F钱包")
    try:
        state = {
            "text": "给F钱包设置别名",
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_currency": "CNY",
            "current_ledger_name": "TestLedger",
            "has_any_ledger": True,
            "conversation_history": [],
            "retry_count": 0,
            "preliminary_data": {"name": "F钱包", "updates": {"aliases": ["Wallet ", "wallet", ""]}},
        }
        result = await update_account_node(state)
        assert "别名 Wallet" in result["reply"]

        db = SessionLocal()
        try:
            acc = db.get(Account, acc_id)
            assert acc.aliases == ["Wallet"]
        finally:
            db.close()
    finally:
        _rm_acc(acc_id)


async def test_agent_rename_case_variant_conflicts():
    """Renaming to a case variant of an existing name must conflict (CI check)
    — this is how 'Alipay'/'alipay' twin accounts get created in the first place."""
    keep = _mk_acc("Galipay")
    target = _mk_acc("G支付宝")
    try:
        state = {
            "text": "改名测试",
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_currency": "CNY",
            "current_ledger_name": "TestLedger",
            "has_any_ledger": True,
            "conversation_history": [],
            "retry_count": 0,
            "preliminary_data": {"name": "G支付宝", "updates": {"name": "GALIPAY"}},
        }
        result = await update_account_node(state)
        assert "改名会冲突" in result["reply"]
    finally:
        _rm_acc(keep)
        _rm_acc(target)


def test_rest_aliases_roundtrip(client, db):
    resp = client.post(
        "/api/v1/accounts/",
        json={"name": "H_REST钱包", "type": "cash", "default_currency": "CNY",
              "aliases": ["wallet", " wallet ", ""]},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    acc_id = body["id"]
    assert body["aliases"] == ["wallet"]  # stripped + deduped

    resp = client.put(f"/api/v1/accounts/{acc_id}?user_id=1", json={"aliases": []})
    assert resp.status_code == 200
    assert resp.json()["aliases"] == []

    resp = client.put(f"/api/v1/accounts/{acc_id}?user_id=1", json={"aliases": ["钱袋"]})
    assert resp.status_code == 200
    assert resp.json()["aliases"] == ["钱袋"]
