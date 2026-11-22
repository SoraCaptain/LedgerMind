"""Account tools."""

import json
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.balance_adjustment import BalanceAdjustment
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.services.account_balance import current_balance, record_balance_adjustment, transaction_flows


# LLM may output informal type names; map them to valid enum values
_TYPE_SYNONYMS: dict[str, str] = {
    "card": "credit_card",
    "credit": "credit_card",
    "debit": "debit_card",
    "savings": "savings_card",
    "invest": "investment",
    "saving": "savings_card",
    "储蓄卡": "savings_card",
    "信用卡": "credit_card",
    "借记卡": "debit_card",
    "投资": "investment",
    "支付寶": "alipay",
}

# Human-readable labels for each account type (used in agent replies)
ACCOUNT_TYPE_LABELS: dict[str, str] = {
    "credit_card": "信用卡",
    "debit_card": "借记卡",
    "alipay": "支付宝",
    "wechat": "微信支付",
    "cash": "现金",
    "bank": "银行账户",
    "savings_card": "储蓄卡",
    "investment": "投资账户",
    "other": "其他",
}


def _normalize_account_type(raw: str) -> str:
    """Normalize an LLM-generated account type to a valid enum value."""
    cleaned = raw.strip().lower()
    if cleaned in _TYPE_SYNONYMS:
        return _TYPE_SYNONYMS[cleaned]
    # Check if it's already a valid enum value
    if cleaned in AccountType.__members__:
        return cleaned
    return cleaned  # will be rejected by SQLAlchemy with a clear error


def _normalize_currency(raw: str | None) -> str | None:
    """Validate a 3-letter currency code; return None when missing or malformed."""
    cleaned = (raw or "").strip().upper()
    return cleaned if len(cleaned) == 3 and cleaned.isalpha() else None


def _sess() -> Session:
    return SessionLocal()


@tool
def create_account_tool(name: str, acc_type: str, currency: str | None = None, initial_balance: float = 0.0, notes: str | None = None, off_book: bool = False, number: str | None = None, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Create a new payment account (bank, alipay, wechat, cash, etc.) for a user.
    Optionally set an initial balance. off_book=True marks an off-book account
    (公司卡/代付 — funds not the user's): its txns are excluded from income/
    expense stats and asset totals unless explicitly requested."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        normalized_currency = _normalize_currency(currency)
        if normalized_currency is None:
            return json.dumps({"error": "currency is required: 3-letter ISO code (e.g. HKD, CNY, USD)"})
        if db.query(Account).filter(Account.user_id == user_id, Account.name == name).first():
            return json.dumps({"error": f"Account '{name}' already exists"})
        acc = Account(
            user_id=user_id,
            name=name, type=_normalize_account_type(acc_type), default_currency=normalized_currency,
            balance=Decimal(str(initial_balance)), notes=notes, off_book=bool(off_book),
            number=(number or "").replace(" ", "") or None,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return json.dumps({"ok": True, "account_id": acc.id, "name": acc.name, "balance": float(acc.balance), "off_book": acc.off_book})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_accounts_tool(user_id: int | None = None, acc_type: str | None = None, name_contains: str | None = None, min_balance: float | None = None, max_balance: float | None = None, config: RunnableConfig | None = None) -> str:
    """List a user's available payment accounts with their current balance
    (opening balance + recorded transactions) in each account's own currency.
    Optional filters: acc_type (e.g. credit_card, alipay — informal names like
    '信用卡' are accepted), name_contains (fuzzy name match),
    min_balance / max_balance (range on current balance)."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        q = db.query(Account).filter(Account.user_id == user_id)
        if acc_type and (normalized := _normalize_account_type(acc_type)) in AccountType.__members__:
            q = q.filter(Account.type == AccountType(normalized))
        if name_contains and (needle := name_contains.strip()):
            q = q.filter(Account.name.contains(needle))
        accs = q.all()
        rows = [
            {"id": a.id, "name": a.name, "type": a.type.value if hasattr(a.type, "value") else str(a.type),
             "type_label": ACCOUNT_TYPE_LABELS.get(a.type.value if hasattr(a.type, "value") else str(a.type), str(a.type)),
             "default_currency": a.default_currency, "off_book": bool(a.off_book),
             "balance": float(current_balance(db, a)), "balance_currency": a.default_currency}
            for a in accs
        ]
        if min_balance is not None:
            rows = [r for r in rows if r["balance"] >= min_balance]
        if max_balance is not None:
            rows = [r for r in rows if r["balance"] <= max_balance]
        return json.dumps(rows, ensure_ascii=False)
    finally:
        db.close()


@tool
def get_account_balance_tool(name: str = "", user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Query a single account's current balance (opening balance + recorded
    transaction flows) in the account's own currency. `name` must be the
    canonical account name — graph nodes resolve conversational references
    (fuzzy/typo/alias) via the shared resolver first; this tool only does an
    exact lookup and returns error=not_found otherwise."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        needle = (name or "").strip()
        q = db.query(Account).filter(Account.user_id == user_id)
        acc = q.filter(Account.name == needle).first() if needle else None
        if acc is None:
            available = [a.name for a in q.order_by(Account.id).limit(10).all()]
            return json.dumps({"error": "not_found", "available": available}, ensure_ascii=False)
        flows = transaction_flows(db, acc)
        t = acc.type.value if hasattr(acc.type, "value") else str(acc.type)
        return json.dumps({
            "ok": True, "account_id": acc.id, "name": acc.name,
            "type": t, "type_label": ACCOUNT_TYPE_LABELS.get(t, t),
            "default_currency": acc.default_currency, "off_book": bool(acc.off_book),
            "balance": float(current_balance(db, acc)), "balance_currency": acc.default_currency,
            "opening_balance": float(acc.balance or Decimal("0")), "transaction_flow": float(flows),
        }, ensure_ascii=False)
    finally:
        db.close()


@tool
def get_account_types_tool(config: RunnableConfig | None = None) -> str:
    """Return the account types a user can pick when creating an account,
    with a Chinese label for each (metadata query — not user data)."""
    return json.dumps(
        [
            {"value": t.value, "label": ACCOUNT_TYPE_LABELS.get(t.value, t.value)}
            for t in AccountType
        ],
        ensure_ascii=False,
    )


@tool
def delete_account_tool(account_id: int, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Delete an account. Transactions referencing it — as the payer
    (account_id) or the transfer destination (to_account_id) — block deletion;
    its balance-adjustment audit records are cascade-deleted in the same tx."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        acc = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
        if not acc:
            return json.dumps({"error": "Account not found"})
        tx_count = db.query(Transaction).filter(
            (Transaction.account_id == account_id) | (Transaction.to_account_id == account_id)
        ).count()
        if tx_count > 0:
            return json.dumps({
                "error": f"Account still has {tx_count} transaction(s); delete them first.",
                "tx_count": tx_count,
            })
        sched_count = db.query(ScheduledTxn).filter(
            (ScheduledTxn.account_id == account_id)
            | (ScheduledTxn.to_account_id == account_id)
        ).count()
        if sched_count > 0:
            return json.dumps({
                "error": (f"Account is referenced by {sched_count} scheduled-recording "
                          "rule(s); delete or re-target those first."),
                "sched_count": sched_count,
            })
        adjustments_deleted = db.query(BalanceAdjustment).filter(
            BalanceAdjustment.account_id == account_id
        ).delete(synchronize_session=False)
        name = acc.name
        db.delete(acc)
        db.commit()
        return json.dumps({
            "ok": True, "account_id": account_id, "name": name,
            "adjustments_deleted": adjustments_deleted,
        }, ensure_ascii=False)
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def adjust_account_balance_tool(name: str, amount: float, mode: str = "add", reason: str | None = None, adjusted_by: str = "agent", user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Adjust an existing account's balance. The amount is denominated in the
    account's own currency (a 日元 account adjusts in JPY) — no exchange rate
    is involved, and the adjustment belongs to no ledger. mode='add': amount
    is a delta (positive=increase, negative=decrease). mode='set': amount is
    the target for the account's CURRENT balance as the user sees it (opening
    balance + transaction flows), e.g. "把余额改成1000". Records an
    `adjustment` transaction (category 「调整」, currency = the account's
    currency, ledger_id = NULL) with the effective delta — it shows up in the
    transaction list and is included in the balance via transaction flows;
    deleting that transaction reverts the adjustment. Returns
    previous_balance/new_balance as the visible (current) balance so replies
    match balance queries."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        acc = db.query(Account).filter(Account.user_id == user_id, Account.name == name).first()
        if not acc:
            return json.dumps({"error": f"Account '{name}' not found"})
        m = (mode or "add").strip().lower()
        if m not in ("add", "set"):
            m = "add"
        acc_cur = (acc.default_currency or settings.BASE_CURRENCY).upper()
        given = Decimal(str(amount))
        visible_before = current_balance(db, acc)
        # set: make the VISIBLE balance equal the target; add: shift it by delta
        delta = given - visible_before if m == "set" else given
        try:
            res = record_balance_adjustment(
                db, account=acc, delta=delta, reason=reason, adjusted_by=adjusted_by,
            )
        except ValueError as e:
            # helper guarantees no rows were written before raising
            return json.dumps({"error": str(e)}, ensure_ascii=False)
        db.commit()
        return json.dumps({"ok": True, "account_id": acc.id, "name": acc.name, "mode": m,
                           "delta": float(delta), "currency": res["currency"],
                           "previous_balance": float(res["previous_balance"]),
                           "new_balance": float(res["new_balance"]),
                           "balance_currency": acc_cur,
                           "transaction_id": res["transaction"].id}, ensure_ascii=False)
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()

@tool
def merge_accounts_tool(source_id: int, target_id: int, execute: bool = False, keep_source: bool = False, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Merge two accounts: transactions (payer and transfer destination)
    and balance-adjustment records move from source to target. With
    keep_source=False (standard merge) the aliases and card number move,
    the source's name becomes a target alias, then the source is deleted;
    keep_source=True keeps the source account with its balance and aliases.
    Call WITHOUT execute first — the returned dry-run summary is what the
    user must confirm; execute=True performs the merge."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    from app.services.account_merge import merge_accounts

    db = _sess()
    try:
        result = merge_accounts(db, user_id=user_id, source_id=source_id,
                                target_id=target_id, execute=execute,
                                keep_source=keep_source)
        if execute:
            db.commit()
        return json.dumps(result, ensure_ascii=False)
    except LookupError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    finally:
        db.close()
