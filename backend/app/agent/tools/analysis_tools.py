"""Analysis tools — read-only aggregations over transaction history.

Unlike the CRUD tools these never mutate state. The analyst node binds
READONLY_ANALYSIS_TOOLS to the LLM; user_id/ledger_id are injected
SERVER-SIDE at dispatch (LLM-supplied ids are overridden) so a tool call can
never scope or cross another user's data."""

import json
import statistics
from datetime import datetime, timedelta

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.account import Account
from app.models.budget import Budget
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.services.expense_stats import expense_breakdown
from app.services.refunds import refunds_by_original_window
from app.services.proxy import proxy_settlement_window
from app.services.suggestions import strong_suggestion, suggest_category

# A double-send lands seconds after its twin; anything at least this many
# minutes apart is independent spending (morning/evening commute at the same
# fare) and must not be reported
_DUPLICATE_WINDOW_MIN = 5


def _sess() -> Session:
    return SessionLocal()


@tool
def find_duplicates_tool(
    tx_id: int, user_id: int | None = None, config: RunnableConfig | None = None
) -> str:
    """Check whether a transaction is a probable double-send duplicate.

    High confidence only: same user, ledger, type, amount and currency, and
    byte-identical title/merchant, created within a few minutes of the given
    transaction. Same-day look-alikes hours apart are NOT reported — repeated
    fixed-price spending (commute, coffee) is the norm, not an anomaly.

    Args:
        tx_id: The transaction to check (usually the one just recorded).
        user_id: Owner scope; a mismatched owner is reported as not found.

    Returns:
        JSON {"duplicates": [{"tx_id", "created_at", "title"}]}, most recent first.
    """
    db = _sess()
    try:
        tx = db.get(Transaction, tx_id)
        if tx is None or (user_id is not None and tx.user_id != user_id):
            return json.dumps({"error": f"Transaction #{tx_id} not found"})
        rows = (
            db.query(Transaction)
            .filter(
                Transaction.user_id == tx.user_id,
                Transaction.id != tx.id,
                Transaction.type == tx.type,
                Transaction.currency == tx.currency,
                Transaction.original_amount == tx.original_amount,
                Transaction.account_id == tx.account_id,
                Transaction.created_at >= tx.created_at - timedelta(minutes=_DUPLICATE_WINDOW_MIN),
                Transaction.created_at <= tx.created_at,
            )
            .order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .all()
        )
        duplicates = [
            {"tx_id": t.id, "created_at": t.created_at.isoformat(), "title": t.title}
            for t in rows
            if t.ledger_id == tx.ledger_id
            and (t.title or "").strip() == (tx.title or "").strip()
            and (t.merchant or "").strip() == (tx.merchant or "").strip()
        ]
        return json.dumps({"duplicates": duplicates}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def suggest_category_tool(
    user_id: int,
    ledger_id: int | None = None,
    title: str | None = None,
    merchant: str | None = None,
    top_n: int = 3,
    config: RunnableConfig | None = None,
) -> str:
    """Predict the category for a pending transaction from the user's own history.

    Ranks categories by occurrence count among the ledger's recent expense
    transactions whose title or merchant case-insensitively equals the given
    one. "strong": true marks a clear high-frequency winner safe to auto-fill.

    Args:
        user_id: The user whose history to use.
        ledger_id: Scope suggestions to this ledger; None uses all ledgers.
        title: Pending transaction's title.
        merchant: Pending transaction's merchant.
        top_n: Maximum number of suggestions.

    Returns:
        JSON {"suggestions": [{"category", "count"}], "strong": bool}.
    """
    db = _sess()
    try:
        ranked = suggest_category(db, user_id, ledger_id, title, merchant, top_n)
        return json.dumps(
            {
                "suggestions": [{"category": name, "count": count} for _id, name, count in ranked],
                "strong": strong_suggestion(ranked),
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


# ── period aggregation (shared by summary / compare / forecast) ──

def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """(start, end_exclusive) for a "YYYYMM" month, naive UTC."""
    try:
        start = datetime.strptime(month, "%Y%m")
    except ValueError as e:
        raise ValueError(f"month must be YYYYMM, got {month!r}") from e
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _ledger_currency(db: Session, ledger_id: int) -> str:
    ledger = db.get(Ledger, ledger_id)
    return (ledger.currency if ledger else "") or ""


@tool
def monthly_summary_tool(
    user_id: int,
    ledger_id: int,
    month: str,
    group_by: str = "category",
    config: RunnableConfig | None = None,
) -> str:
    """Expense breakdown of one calendar month, grouped by category or account.

    Amounts are in the ledger's base currency; off-book payers (company
    cards) are excluded and reported separately.

    Args:
        user_id: Injected server-side by the analyst node — LLM values are overridden.
        ledger_id: Injected server-side by the analyst node.
        month: "YYYYMM", e.g. "202610".
        group_by: "category" (default) or "account".

    Returns:
        JSON {"month", "group_by", "currency", "expense_total", "income_total",
        "count", "off_book_expense", "proxy_surplus", "proxy_shortfall",
        "groups": [{"name", "amount", "count"}]}. proxy_surplus /
        proxy_shortfall disclose how much of income_total / expense_total is
        the derived proxy settlement (already included, not additional).
    """
    db = _sess()
    try:
        start, end = _month_bounds(month)
        group_by = group_by if group_by in ("category", "account") else "category"
        groups = expense_breakdown(db, ledger_id, start, end, group_by)
        off_book_ids = {
            a.id for a in db.query(Account)
            .filter(Account.user_id == user_id, Account.off_book.is_(True)).all()
        }
        inc = exp = off_book = 0.0
        cnt = 0
        for t in db.query(Transaction).filter(
            Transaction.ledger_id == ledger_id,
            Transaction.type != TransactionType.refund,
            Transaction.txn_date >= start,
            Transaction.txn_date < end,
        ).all():
            if t.account_id in off_book_ids:
                if t.type == TransactionType.expense:
                    off_book += float(t.base_amount)
                continue
            cnt += 1
            if t.type == TransactionType.expense:
                exp += float(t.base_amount)
            elif t.type == TransactionType.income:
                inc += float(t.base_amount)
        # refunds net against the ORIGINAL's window/payer (restatement);
        # proxy surplus joins income / closed-advance shortfall joins expense
        # on the same windows (derived values — no extra count)
        refunds = refunds_by_original_window(db, start, end, False, ledger_id=ledger_id)
        exp -= sum(float(t.base_amount) for t in refunds)
        cnt += len(refunds)
        off_refunds = refunds_by_original_window(db, start, end, True, ledger_id=ledger_id)
        off_book -= sum(float(t.base_amount) for t in off_refunds)
        surplus_rows, shortfall_rows = proxy_settlement_window(db, start, end, False, ledger_id=ledger_id)
        proxy_surplus = sum(float(s) for _leg, s in surplus_rows)
        proxy_shortfall = sum(float(gap) for _adv, gap in shortfall_rows)
        inc += proxy_surplus
        exp += proxy_shortfall
        _off_surplus, off_shortfall = proxy_settlement_window(db, start, end, True, ledger_id=ledger_id)
        off_book += sum(float(gap) for _adv, gap in off_shortfall)
        return json.dumps({
            "month": month, "group_by": group_by, "currency": _ledger_currency(db, ledger_id),
            "expense_total": round(exp, 2), "income_total": round(inc, 2),
            "count": cnt, "off_book_expense": round(off_book, 2),
            "proxy_surplus": round(proxy_surplus, 2),
            "proxy_shortfall": round(proxy_shortfall, 2),
            "groups": [{"name": n, "amount": round(a, 2), "count": c} for n, a, c in groups],
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def compare_periods_tool(
    user_id: int,
    ledger_id: int,
    month_a: str,
    month_b: str,
    group_by: str = "category",
    config: RunnableConfig | None = None,
) -> str:
    """Month-over-month comparison, grouped by category or account: amount in
    each month and the delta. Positive delta = month_b spent MORE than month_a.

    Args:
        user_id: Injected server-side by the analyst node.
        ledger_id: Injected server-side by the analyst node.
        month_a: Baseline month "YYYYMM".
        month_b: Comparison month "YYYYMM".
        group_by: "category" (default) or "account".

    Returns:
        JSON {"month_a", "month_b", "currency", "rows": [{"name", "a", "b",
        "delta", "pct"}]} sorted by |delta| desc.
    """
    db = _sess()
    try:
        group_by = group_by if group_by in ("category", "account") else "category"
        a = {n: amt for n, amt, _c in expense_breakdown(db, ledger_id, *_month_bounds(month_a), group_by)}
        b = {n: amt for n, amt, _c in expense_breakdown(db, ledger_id, *_month_bounds(month_b), group_by)}
        rows = []
        for name in sorted(set(a) | set(b), key=lambda n: -abs(b.get(n, 0) - a.get(n, 0))):
            va, vb = a.get(name, 0.0), b.get(name, 0.0)
            delta = vb - va
            rows.append({"name": name, "a": round(va, 2), "b": round(vb, 2),
                         "delta": round(delta, 2),
                         "pct": round(delta / va * 100, 1) if va else None})
        return json.dumps({
            "month_a": month_a, "month_b": month_b,
            "currency": _ledger_currency(db, ledger_id), "rows": rows,
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def spend_forecast_tool(
    user_id: int, ledger_id: int, config: RunnableConfig | None = None
) -> str:
    """Run-rate projection for the CURRENT calendar month: per-category
    forecast = spent-so-far / day-of-month * days-in-month, checked against
    the month's budget. "overspend_risk" is true when the forecast exceeds the
    limit (null when no budget is set for that scope).

    Args:
        user_id: Injected server-side by the analyst node.
        ledger_id: Injected server-side by the analyst node.

    Returns:
        JSON {"month", "currency", "day_of_month", "days_in_month",
        "categories": [{"name", "spent", "forecast", "budget", "overspend_risk"}],
        "total": {"spent", "forecast", "budget", "overspend_risk"}}.
    """
    db = _sess()
    try:
        now = datetime.utcnow()
        month = now.strftime("%Y%m")
        start, end = _month_bounds(month)
        days_in_month = (end - start).days
        day_of_month = max(1, now.day)
        groups = expense_breakdown(db, ledger_id, start, end, "category")
        budget = (
            db.query(Budget)
            .filter(Budget.user_id == user_id, Budget.ledger_id == ledger_id, Budget.period == month)
            .first()
        )
        cat_limits = dict(budget.per_category_limits or {}) if budget else {}
        total_limit = float(budget.total_limit) if budget and budget.total_limit is not None else None

        def forecast(spent: float) -> float:
            return spent / day_of_month * days_in_month

        cats = []
        for name, spent, _c in groups:
            limit = cat_limits.get(name)
            fc = forecast(spent)
            cats.append({"name": name, "spent": round(spent, 2), "forecast": round(fc, 2),
                         "budget": float(limit) if limit is not None else None,
                         "overspend_risk": (fc > float(limit)) if limit is not None else None})
        total_spent = sum(g[1] for g in groups)
        total_fc = forecast(total_spent)
        return json.dumps({
            "month": month, "currency": _ledger_currency(db, ledger_id),
            "day_of_month": day_of_month, "days_in_month": days_in_month,
            "categories": cats,
            "total": {"spent": round(total_spent, 2), "forecast": round(total_fc, 2),
                      "budget": total_limit,
                      "overspend_risk": (total_fc > total_limit) if total_limit is not None else None},
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


# recurring-payment detection: consecutive gaps must stay inside this day
# window around a monthly cadence, amounts within this share of the median
_RECURRING_GAP_DAYS = (25, 35)
_RECURRING_AMOUNT_TOL = 0.10


@tool
def find_recurring_tool(
    user_id: int, ledger_id: int, months: int = 6, config: RunnableConfig | None = None
) -> str:
    """Find subscription-like recurring payments in the ledger's recent
    history: same merchant + same currency, amounts within 10% of the group
    median, consecutive purchases 25-35 days apart, at least twice.

    Args:
        user_id: Injected server-side by the analyst node.
        ledger_id: Injected server-side by the analyst node.
        months: Lookback window in months (default 6).

    Returns:
        JSON {"recurring": [{"merchant", "count", "median_amount", "currency",
        "last_date", "monthly_estimate"}]} sorted by monthly cost desc.
    """
    db = _sess()
    try:
        lookback = datetime.utcnow() - timedelta(days=30 * max(1, months))
        txs = (
            db.query(Transaction)
            .filter(
                Transaction.ledger_id == ledger_id,
                Transaction.type == TransactionType.expense,
                Transaction.txn_date >= lookback,
                Transaction.merchant.isnot(None),
            )
            .order_by(Transaction.txn_date.asc())
            .all()
        )
        groups: dict[tuple[str, str], list[Transaction]] = {}
        for t in txs:
            if not (t.merchant or "").strip():
                continue  # empty merchant is not a recurring identity
            groups.setdefault(((t.merchant or "").strip().lower(), t.currency), []).append(t)

        recurring = []
        for (_merchant, currency), rows in groups.items():
            if len(rows) < 2:
                continue
            amounts = [float(r.original_amount) for r in rows]
            med = statistics.median(amounts)
            if med and any(abs(a - med) / abs(med) > _RECURRING_AMOUNT_TOL for a in amounts):
                continue
            gaps = [(rows[i + 1].txn_date - rows[i].txn_date).days for i in range(len(rows) - 1)]
            if not gaps or any(not (_RECURRING_GAP_DAYS[0] <= g <= _RECURRING_GAP_DAYS[1]) for g in gaps):
                continue
            recurring.append({
                "merchant": rows[0].merchant,
                "count": len(rows),
                "median_amount": round(med, 2),
                "currency": currency,
                "last_date": rows[-1].txn_date.date().isoformat(),
                "monthly_estimate": round(med, 2),
            })
        recurring.sort(key=lambda r: -r["monthly_estimate"])
        return json.dumps({"recurring": recurring}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_transactions_tool(
    user_id: int,
    ledger_id: int,
    category: str = "",
    account: str = "",
    tx_type: str = "",
    from_date: str = "",
    to_date: str = "",
    limit: int = 20,
    config: RunnableConfig | None = None,
) -> str:
    """List individual transactions (明细) with optional filters. The ONLY
    legitimate source for itemized lists — every row shown to the user must
    come from here; never invent entries, dates, or amounts.

    Args:
        user_id: Injected server-side by the analyst node — LLM values are overridden.
        ledger_id: Injected server-side by the analyst node.
        category: Category NAME, case-insensitive exact. "未分类" matches
            uncategorized transactions (NULL category — the report's 未分类
            bucket); 其它 is an ordinary category name.
        account: Account NAME, case-insensitive exact. Naming an account is a
            drill-down into THAT account: its rows are returned even when it
            is off-book (rows carry off_book=true) so scope questions like
            「统计是否包括X账户」get real rows instead of a false empty list.
        tx_type: "expense" | "income" | "transfer" | "" (all types).
        from_date: "YYYY-MM-DD" inclusive lower bound; "" = unbounded.
        to_date: "YYYY-MM-DD" inclusive upper bound (through end of day); "" = unbounded.
        limit: Max rows, capped at 50.

    Returns:
        JSON {"count", "transactions": [{"id", "date", "type", "title",
        "merchant", "amount", "currency", "category", "off_book"}]} newest
        first. Without an account filter, off-book payer accounts are excluded
        (report parity). Unknown category/account name → {"error": ...,
        "available": [...]} instead of a silent empty list.
    """
    db = _sess()
    try:
        q = (
            db.query(Transaction)
            .outerjoin(Category, Transaction.category_id == Category.id)
            .join(Account, Transaction.account_id == Account.id)
            .filter(Transaction.ledger_id == ledger_id)
        )
        acc = None
        if account.strip():
            wanted_acc = account.strip()
            acc = (
                db.query(Account)
                .filter(Account.user_id == user_id, func.lower(Account.name) == wanted_acc.lower())
                .first()
            )
            if acc is None:
                names = [a.name for a in db.query(Account.name).filter(Account.user_id == user_id).all()]
                return json.dumps({"error": f"unknown account {wanted_acc!r}", "available": names}, ensure_ascii=False)
            # payer-side only (transactions_tools also matches to_account_id):
            # every returned row then has this account as payer, so the row-level
            # off_book flag stays unambiguous
            q = q.filter(Transaction.account_id == acc.id)
        else:
            q = q.filter(Account.off_book.is_(False))
        if category.strip():
            wanted = category.strip()
            if wanted == "未分类":
                # 报表的「未分类」行 = category_id 为 NULL 的交易，不是某个同名分类
                q = q.filter(Category.id.is_(None))
            else:
                cat = (
                    db.query(Category)
                    .filter(Category.user_id == user_id, func.lower(Category.name) == wanted.lower())
                    .first()
                )
                if cat is None:
                    names = [c.name for c in db.query(Category.name).filter(Category.user_id == user_id).all()]
                    return json.dumps({"error": f"unknown category {wanted!r}", "available": names}, ensure_ascii=False)
                q = q.filter(Category.id == cat.id)
        if tx_type:
            q = q.filter(Transaction.type == tx_type)
        if from_date:
            q = q.filter(Transaction.txn_date >= datetime.strptime(from_date, "%Y-%m-%d"))
        if to_date:
            end = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)
            q = q.filter(Transaction.txn_date < end)
        txs = (
            q.order_by(Transaction.txn_date.desc(), Transaction.id.desc())
            .limit(min(max(limit, 1), 50))
            .all()
        )
        return json.dumps({
            "count": len(txs),
            "transactions": [{
                "id": t.id, "date": t.txn_date.date().isoformat(), "type": t.type.value,
                "title": t.title or "", "merchant": t.merchant or "",
                "amount": float(t.original_amount), "currency": t.currency,
                "category": (t.category.name if t.category else None) or "未分类",
                "off_book": bool(acc.off_book) if acc is not None else False,
            } for t in txs],
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    finally:
        db.close()


# The analyst node binds exactly this set — additions must stay read-only;
# CRUD tools never belong here
READONLY_ANALYSIS_TOOLS = [
    find_duplicates_tool,
    suggest_category_tool,
    monthly_summary_tool,
    compare_periods_tool,
    spend_forecast_tool,
    find_recurring_tool,
    list_transactions_tool,
]
