"""manage_categories action=update — 修改分类（改名/改类型，tool + tool_node handler）。"""

import json

from app.agent.graphs.ledger_graph import tool_node
from app.agent.tools.categories_tools import update_category_tool
from app.database import SessionLocal
from app.models.category import Category
from app.models.user import User

_UID = 793  # dedicated user for these tests; cleaned up in _cleanup


def _state(prelim: dict | None = None, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": _UID,
        "current_ledger_id": None,
        "current_ledger_currency": None,
        "current_ledger_name": None,
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "intent": "manage_categories",
        "preliminary_data": prelim or {},
    }
    s.update(extra)
    return s


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Category).filter(Category.user_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_category(name: str, cat_type: str = "expense") -> Category:
    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+79300000000"))
        cat = Category(name=name, type=cat_type, user_id=_UID)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat
    finally:
        db.close()


def _db_category(cat_id: int) -> Category | None:
    db = SessionLocal()
    try:
        return db.get(Category, cat_id)
    finally:
        db.close()


# ── tool level ────────────────────────────────────────────────────────────────


async def test_tool_update_type_returns_final_state():
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = json.loads(update_category_tool.invoke({
            "category_id": cat.id, "cat_type": "income", "user_id": _UID}))
        assert r.get("ok"), r
        assert r["name"] == "MCU报销"
        assert r["type"] == "income"
        assert _db_category(cat.id).type == "income"
    finally:
        _cleanup()


async def test_tool_invalid_type_is_clean_error():
    _cleanup()
    cat = _mk_category("MCU类型守卫")
    try:
        r = json.loads(update_category_tool.invoke({
            "category_id": cat.id, "cat_type": "收入", "user_id": _UID}))
        assert r.get("error") and "Invalid type" in r["error"], r
        assert _db_category(cat.id).type == "expense"
    finally:
        _cleanup()


async def test_tool_rename_conflict_is_clean_error():
    _cleanup()
    cat = _mk_category("MCU改名A")
    _mk_category("MCU改名B")
    try:
        r = json.loads(update_category_tool.invoke({
            "category_id": cat.id, "name": "MCU改名B", "user_id": _UID}))
        assert r.get("error") and "already exists" in r["error"], r
        assert _db_category(cat.id).name == "MCU改名A"
    finally:
        _cleanup()


async def test_tool_no_op_rename_to_same_name_ok():
    _cleanup()
    cat = _mk_category("MCU同名")
    try:
        r = json.loads(update_category_tool.invoke({
            "category_id": cat.id, "name": "MCU同名", "user_id": _UID}))
        assert r.get("ok"), r
    finally:
        _cleanup()


# ── tool_node handler level ──────────────────────────────────────────────────


async def test_node_update_type():
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销", "type": "income"}))
        assert "✅" in r["reply"] and "expense→income" in r["reply"], r
        assert _db_category(cat.id).type == "income"
    finally:
        _cleanup()


async def test_node_update_rename():
    _cleanup()
    cat = _mk_category("MCU餐饮")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU餐饮", "new_name": "MCU吃饭"}))
        assert "✅" in r["reply"] and "MCU餐饮→MCU吃饭" in r["reply"], r
        assert _db_category(cat.id).name == "MCU吃饭"
    finally:
        _cleanup()


async def test_node_update_rename_and_type():
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销",
                                    "new_name": "MCU退款", "type": "income"}))
        assert "✅" in r["reply"], r
        assert "MCU报销→MCU退款" in r["reply"] and "expense→income" in r["reply"], r
        db_cat = _db_category(cat.id)
        assert db_cat.name == "MCU退款" and db_cat.type == "income"
    finally:
        _cleanup()


async def test_node_update_not_found_lists_available():
    _cleanup()
    _mk_category("MCU存在")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU没有的", "type": "income"}))
        assert "未找到分类「MCU没有的」" in r["reply"], r
        assert "MCU存在" in r["reply"]
    finally:
        _cleanup()


async def test_node_update_missing_target_name():
    _cleanup()
    _mk_category("MCU存在")
    try:
        r = await tool_node(_state({"action": "update", "type": "income"}))
        assert "要修改哪个分类" in r["reply"], r
        assert "MCU存在" in r["reply"]
    finally:
        _cleanup()


async def test_node_update_no_change_field():
    _cleanup()
    _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销"}))
        assert "改成什么" in r["reply"], r
    finally:
        _cleanup()


async def test_node_bare_type_word_in_new_name_is_type_change():
    """「改成income」mis-dispatched into new_name must land as a type change,
    never as a rename to a category literally named "income"."""
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销", "new_name": "income"}))
        assert "✅" in r["reply"] and "expense→income" in r["reply"], r
        db_cat = _db_category(cat.id)
        assert db_cat.type == "income" and db_cat.name == "MCU报销"
    finally:
        _cleanup()


async def test_node_chinese_type_word_in_new_name_is_type_change():
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销", "new_name": "收入"}))
        assert "✅" in r["reply"] and "expense→income" in r["reply"], r
        db_cat = _db_category(cat.id)
        assert db_cat.type == "income" and db_cat.name == "MCU报销"
    finally:
        _cleanup()


async def test_node_update_rename_conflict_reply():
    _cleanup()
    _mk_category("MCU改名A")
    _mk_category("MCU改名B")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU改名A", "new_name": "MCU改名B"}))
        assert "更新失败" in r["reply"] and "already exists" in r["reply"], r
    finally:
        _cleanup()


async def test_node_chinese_type_word_in_type_slot():
    """type 槽位直接填中文类型词（如「改成收入」）也归一化，不报 Invalid type。"""
    _cleanup()
    cat = _mk_category("MCU报销")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销", "type": "收入"}))
        assert "✅" in r["reply"] and "expense→income" in r["reply"], r
        assert _db_category(cat.id).type == "income"
    finally:
        _cleanup()


async def test_node_noop_update_reply():
    _cleanup()
    _mk_category("MCU报销", "income")
    try:
        r = await tool_node(_state({"action": "update", "name": "MCU报销", "type": "income"}))
        assert "已是目标状态" in r["reply"] and "✅" not in r["reply"], r
    finally:
        _cleanup()


async def test_node_list_still_works():
    _cleanup()
    _mk_category("MCU列表项")
    try:
        r = await tool_node(_state({"action": "list"}))
        assert "📂 分类列表：" in r["reply"] and "MCU列表项" in r["reply"], r
    finally:
        _cleanup()
