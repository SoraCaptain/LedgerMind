"""Identity must never silently fall back to user 1.

The single-user era left three or-1 layers (runtime chat None→1, node
`state.get("user_id") or 1`, tool `user_id: int = 1` defaults). All are
gone: chat() without identity raises, tools refuse with an error JSON,
nodes pass the state's user_id through verbatim. A forgotten identity
now fails loudly instead of writing rows under user 1.
"""

import json

import pytest

from app.agent.graphs.nodes.accounts import create_account_node
from app.agent.runtime import agent_runtime
from app.agent.tools.accounts_tools import (
    adjust_account_balance_tool,
    create_account_tool,
    delete_account_tool,
    get_account_balance_tool,
    list_accounts_tool,
    merge_accounts_tool,
)
from app.agent.tools.categories_tools import (
    create_category_tool,
    delete_category_tool,
    list_categories_tool,
    update_category_tool,
)
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category

ERR = "user_id is required"


def _err(payload: str) -> dict:
    return json.loads(payload)


def test_account_tools_refuse_missing_user_id():
    # write tools — refuse AND write nothing
    for tool, args in [
        (create_account_tool, {"name": "UIDFC账户", "acc_type": "bank", "currency": "CNY"}),
        (adjust_account_balance_tool, {"name": "UIDFC账户", "amount": 5}),
        (delete_account_tool, {"account_id": 999999}),
        (merge_accounts_tool, {"source_id": 1, "target_id": 2}),
        (get_account_balance_tool, {"name": "UIDFC账户"}),
        (list_accounts_tool, {}),
    ]:
        r = _err(tool.invoke(args))
        assert r.get("error") == ERR, (tool.name, r)
    # read-only shape check: no stray account under ANY user (esp. user 1)
    db = SessionLocal()
    try:
        assert db.query(Account).filter(Account.name == "UIDFC账户").count() == 0
    finally:
        db.close()


def test_category_tools_refuse_missing_user_id():
    for tool, args in [
        (create_category_tool, {"name": "UIDFC分类", "cat_type": "expense"}),
        (list_categories_tool, {}),
        (update_category_tool, {"category_id": 999999}),
        (delete_category_tool, {"category_id": 999999}),
    ]:
        r = _err(tool.invoke(args))
        assert r.get("error") == ERR, (tool.name, r)
    db = SessionLocal()
    try:
        assert db.query(Category).filter(Category.name == "UIDFC分类").count() == 0
    finally:
        db.close()


async def test_create_account_node_missing_uid_fails_loudly():
    """Node driven without user_id (direct invocation shape) → the tool's
    refusal surfaces as a failure reply; no account row lands anywhere."""
    r = await create_account_node({
        "text": "新建账户 UIDFC账户 bank CNY",
        "preliminary_data": {"name": "UIDFC账户", "acc_type": "bank", "currency": "CNY"},
    })
    assert "创建账户失败" in r["reply"]
    assert ERR in r["reply"]
    db = SessionLocal()
    try:
        assert db.query(Account).filter(Account.name == "UIDFC账户").count() == 0
    finally:
        db.close()


async def test_chat_without_identity_raises():
    """runtime.chat() used to coerce a missing identity to user 1 — now it
    refuses before the graph runs (REST passes the token user, Signal a
    sender; anything else is a caller bug)."""
    with pytest.raises(ValueError, match="user_id or sender"):
        await agent_runtime.chat(text="测试")
