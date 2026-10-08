"""Fuzzy category resolution + non-silent unmatched-category warnings.

Regression: 「旅游 699.53 汇丰 red 东京酒店」 — the classifier passed 旅游
through verbatim and _resolve_category's exact-only match never hit the
seeded 旅行, silently recording the txn as 其它. Resolution now mirrors the
account tiers (CI exact → contains → similarity → synonym table) and the
record path warns when a given category fails to resolve.
"""

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import _build_entity_context, _resolve_category, record_transaction_node
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction

_UID = 790


def _mk_category(user_id: int, name: str, type_: CategoryType = CategoryType.expense) -> int:
    db = SessionLocal()
    try:
        cat = Category(user_id=user_id, name=name, type=type_)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id
    finally:
        db.close()


def _ensure_category(user_id: int, name: str) -> tuple[int, bool]:
    """Create the category if missing; returns (id, created_by_me). Other test
    files may have seeded user 1's defaults (e.g. via ledger creation), so
    blind INSERTs can hit the (user_id, name) unique constraint."""
    db = SessionLocal()
    try:
        existing = db.query(Category).filter(
            Category.user_id == user_id, Category.name == name
        ).first()
        if existing:
            return existing.id, False
        cat = Category(user_id=user_id, name=name, type=CategoryType.expense)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id, True
    finally:
        db.close()


def _rm_category(cat_id: int) -> None:
    db = SessionLocal()
    try:
        cat = db.get(Category, cat_id)
        if cat:
            db.query(Transaction).filter(Transaction.category_id == cat_id).delete(synchronize_session=False)
            db.delete(cat)
            db.commit()
    finally:
        db.close()


def _mk_account(name: str) -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type=AccountType.cash, default_currency="CNY")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_account(acc_id: int) -> None:
    db = SessionLocal()
    try:
        acc = db.get(Account, acc_id)
        if acc:
            db.query(Transaction).filter(
                (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id)
            ).delete(synchronize_session=False)
            db.delete(acc)
            db.commit()
    finally:
        db.close()


def _state(prelim: dict) -> dict:
    return {
        "text": "测试", "user_id": 1,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": prelim,
    }


def test_synonym_resolves_to_seeded_name(db):
    """The incident: 旅游 must reach the user's 旅行 category."""
    trip, created = _ensure_category(1, "旅行")
    try:
        db2 = SessionLocal()
        try:
            cat = _resolve_category(db2, "旅游", 1)
            assert cat is not None and cat.name == "旅行"
        finally:
            db2.close()
    finally:
        if created:
            _rm_category(trip)


def test_tiered_resolution(db):
    exact = _mk_category(1, "CF饮食")
    ci = _mk_category(1, "CFTRIP")
    partial = _mk_category(1, "CF购物准备")
    try:
        db2 = SessionLocal()
        try:
            # CI exact
            assert _resolve_category(db2, "cftrip", 1).id == ci
            # unique contains
            assert _resolve_category(db2, "CF购物准", 1).id == partial
            # typo similarity (clear winner)
            sim = _resolve_category(db2, "CF饮良", 1)
            assert sim is not None and sim.id == exact
            # nothing matches → None
            assert _resolve_category(db2, "完全不相关XYZQ", 1) is None
            # ambiguous contains (CF… prefix matches several) → None
            assert _resolve_category(db2, "CF", 1) is None
        finally:
            db2.close()
    finally:
        for cid in (exact, ci, partial):
            _rm_category(cid)


def test_real_category_beats_synonym_map(db):
    """A literal category named 旅游 wins over the 旅游→旅行 redirect."""
    real, created_r = _ensure_category(1, "旅游")
    trip, created_t = _ensure_category(1, "旅行")
    try:
        db2 = SessionLocal()
        try:
            cat = _resolve_category(db2, "旅游", 1)
            assert cat is not None and cat.id == real
        finally:
            db2.close()
    finally:
        if created_r:
            _rm_category(real)
        if created_t:
            _rm_category(trip)


def test_entity_context_lists_categories():
    cat = _mk_category(_UID, "CF上下文分类")
    try:
        ctx = _build_entity_context(_UID, None, None)
        assert "分类：" in ctx
        assert "CF上下文分类(支出)" in ctx
    finally:
        _rm_category(cat)


async def test_record_uses_synonym_and_warns_when_unmatched():
    acc_id = _mk_account("CF模糊账户")
    trip, created = _ensure_category(1, "旅行")
    try:
        # 旅游 → resolves via synonym: recorded under 旅行, no warning
        r1 = await record_transaction_node(_state({
            "type": "expense", "amount": 10, "currency": "CNY",
            "category": "旅游", "account": "CF模糊账户", "title": "测试1",
        }))
        assert "已记录" in r1["reply"]
        assert "· 旅行 ·" in r1["reply"]
        assert "⚠️" not in r1["reply"]

        # unresolvable category → recorded as 未分类 (NULL) + visible warning
        r2 = await record_transaction_node(_state({
            "type": "expense", "amount": 10, "currency": "CNY",
            "category": "不存在的分类XYZ", "account": "CF模糊账户", "title": "测试2",
        }))
        assert "· 未分类 ·" in r2["reply"]
        assert "⚠️ 分类「不存在的分类XYZ」未匹配到" in r2["reply"]
        assert "可用分类：" in r2["reply"]
    finally:
        _rm_account(acc_id)
        if created:
            _rm_category(trip)
