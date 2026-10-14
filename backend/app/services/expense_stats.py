"""Shared expense aggregation for reports, budgets, and analysis tools.

One implementation owns the reporting contract that used to be hand-copied
across agent tools and report nodes:

- NULL category renders as 未分类, never folded into 其它 — 其它 is a real
  user category, and lumping NULL into it made report lines unqueryable;
- off-book payers (公司卡/代付 — funds not the user's) are excluded from
  expense stats by default.
"""

from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType

UNCATEGORIZED = "未分类"


def category_display_name(cat) -> str:
    """Display name of a transaction's category — NULL is 未分类, never 其它."""
    return cat.name if cat is not None else UNCATEGORIZED


def expense_breakdown(
    db: Session,
    ledger_id: int,
    start: datetime,
    end: datetime | None,
    group_by: str = "category",
    *,
    exclude_off_book: bool = True,
) -> list[tuple[str, float, int]]:
    """Expense sums in the ledger's base currency grouped by category or
    account name, over txn_date in [start, end) (end=None: open window).
    Returns [(name, amount, count)] sorted by amount desc. exclude_off_book
    keeps company-card spend out of the user's stats (mirrors the report
    nodes). No FX here — display-currency reports convert per txn."""
    if group_by == "account":
        dimension = Account.name
        q = (
            db.query(dimension, func.sum(Transaction.base_amount), func.count(Transaction.id))
            .join(Account, Transaction.account_id == Account.id)
        )
    else:
        dimension = Category.name
        q = (
            db.query(dimension, func.sum(Transaction.base_amount), func.count(Transaction.id))
            .join(Account, Transaction.account_id == Account.id)
            .outerjoin(Category, Transaction.category_id == Category.id)
        )
    q = q.filter(
        Transaction.ledger_id == ledger_id,
        Transaction.type == TransactionType.expense,
        Transaction.txn_date >= start,
    )
    if end is not None:
        q = q.filter(Transaction.txn_date < end)
    if exclude_off_book:
        q = q.filter(Account.off_book.is_(False))
    rows = q.group_by(dimension).all()
    out = [(name or UNCATEGORIZED, float(amt or 0), cnt) for name, amt, cnt in rows]
    return sorted(out, key=lambda r: -r[1])
