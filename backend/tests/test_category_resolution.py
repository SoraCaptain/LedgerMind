"""Category ownership — per-user resolution must never cross users.

categories.user_id is NOT NULL (per-user; there are no global default
categories), so an unscoped `Category.name == x` lookup can silently attach
another user's same-named category.

NOTE: durable SessionLocal() commits (handler nodes open their own
engine-bound sessions) — same pattern as tests/test_update_account.py.
"""

from app.agent.graphs.ledger_graph import _resolve_category, record_transaction_node
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction
from app.models.user import User

UID2 = 88931


def _mk_user(uid: int) -> None:
    db = SessionLocal()
    try:
        if db.get(User, uid) is None:
            db.add(User(id=uid, phone=f"+{uid}", name=f"CatUser{uid}", base_currency="CNY"))
            db.commit()
    finally:
        db.close()


def _mk_category(uid: int, name: str, type_: CategoryType = CategoryType.expense) -> int:
    db = SessionLocal()
    try:
        cat = Category(user_id=uid, name=name, type=type_)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id
    finally:
        db.close()


def _mk_account(uid: int, name: str, currency: str = "CNY") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=uid, name=name, type=AccountType.cash, default_currency=currency)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _cleanup(cat_ids=(), acc_ids=(), tx_ids=(), user_ids=()) -> None:
    db = SessionLocal()
    try:
        if tx_ids:
            db.query(Transaction).filter(Transaction.id.in_(list(tx_ids))).delete(synchronize_session=False)
        if acc_ids:
            db.query(Account).filter(Account.id.in_(list(acc_ids))).delete(synchronize_session=False)
        if cat_ids:
            db.query(Category).filter(Category.id.in_(list(cat_ids))).delete(synchronize_session=False)
        if user_ids:
            db.query(User).filter(User.id.in_(list(user_ids))).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _state(prelim: dict, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": 1,
        "current_ledger_id": 1,
        "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger",
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "preliminary_data": prelim,
    }
    s.update(extra)
    return s


def _latest_tx_for_account(account_id: int) -> Transaction | None:
    db = SessionLocal()
    try:
        tx = (
            db.query(Transaction)
            .filter(Transaction.account_id == account_id)
            .order_by(Transaction.id.desc())
            .first()
        )
        if tx is not None:
            db.expunge(tx)
        return tx
    finally:
        db.close()


# ── _resolve_category (pure) ─────────────────────────────────────────────────


def test_resolve_category_scoped_by_user():
    _mk_user(UID2)
    cat1 = _mk_category(1, "CAT归属同号")
    cat2 = _mk_category(UID2, "CAT归属同号")
    db = SessionLocal()
    try:
        own = _resolve_category(db, "CAT归属同号", 1)
        assert own is not None and own.id == cat1
        other = _resolve_category(db, "CAT归属同号", UID2)
        assert other is not None and other.id == cat2
        # No user scope → never resolve across users
        assert _resolve_category(db, "CAT归属同号", None) is None
        # Unknown / blank names
        assert _resolve_category(db, "CAT不存在XYZ", 1) is None
        assert _resolve_category(db, "  ", 1) is None
    finally:
        db.close()
        _cleanup(cat_ids=[cat1, cat2], user_ids=[UID2])


# ── node-level: record_transaction_node ──────────────────────────────────────


async def test_record_transaction_uses_own_category():
    """Same category name exists for two users → the transaction must link to
    the recording user's own category."""
    _mk_user(UID2)
    cat1 = _mk_category(1, "CAT归属同号")
    cat2 = _mk_category(UID2, "CAT归属同号")
    acc1 = _mk_account(1, "CAT测试账户")
    tx_id = None
    try:
        result = await record_transaction_node(_state({
            "type": "expense", "amount": 50, "currency": "CNY",
            "category": "CAT归属同号", "account": "CAT测试账户",
        }))
        assert "已记录" in result["reply"], result

        tx = _latest_tx_for_account(acc1)
        assert tx is not None
        tx_id = tx.id
        assert tx.category_id == cat1
        assert tx.category_id != cat2
    finally:
        _cleanup(cat_ids=[cat1, cat2], acc_ids=[acc1], tx_ids=[tx_id], user_ids=[UID2])


async def test_record_transaction_does_not_borrow_other_users_category():
    """Category exists only for another user → the transaction must stay
    uncategorized instead of silently linking to the other user's row."""
    _mk_user(UID2)
    cat2 = _mk_category(UID2, "CAT仅他人有")
    acc1 = _mk_account(1, "CAT测试账户2")
    tx_id = None
    try:
        result = await record_transaction_node(_state({
            "type": "expense", "amount": 30, "currency": "CNY",
            "category": "CAT仅他人有", "account": "CAT测试账户2",
        }))
        assert "已记录" in result["reply"], result
        assert "未分类" in result["reply"]  # truthful: unresolved category reported as 未分类

        tx = _latest_tx_for_account(acc1)
        assert tx is not None
        tx_id = tx.id
        assert tx.category_id is None
    finally:
        _cleanup(cat_ids=[cat2], acc_ids=[acc1], tx_ids=[tx_id], user_ids=[UID2])
