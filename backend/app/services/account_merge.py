"""Account merge — move everything from one account into another, then
remove the source. The chat-side landing for 「把八达通w的都记到八达通，
删除八达通w」: transactions (payer and transfer destination),
balance-adjustment audit rows, aliases and the card number follow, and the
source's NAME becomes an alias on the target so future statement imports
auto-match the merged label.

Dry-run mutates nothing; execute flushes in the caller's session — the
caller owns commit/rollback.
"""

from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.transaction import Transaction
from app.services.exchange_rate import get_rate


def _load_pair(db: Session, user_id: int, source_id: int, target_id: int):
    if source_id == target_id:
        raise ValueError("source and target are the same account")
    source = db.query(Account).filter(
        Account.id == source_id, Account.user_id == user_id).first()
    target = db.query(Account).filter(
        Account.id == target_id, Account.user_id == user_id).first()
    if source is None or target is None:
        raise LookupError("source or target account not found")
    return source, target


def _balance_carry(source: Account, target: Account) -> tuple[Decimal, Decimal | None, str]:
    """Amount (target currency) the source's opening balance folds into the
    target, with the rate used — cross-currency folds need a live rate and
    fail closed without one."""
    src_cur = (source.default_currency or "").upper()
    tgt_cur = (target.default_currency or "").upper()
    if source.balance == 0:
        return Decimal("0.00"), None, ""
    if src_cur == tgt_cur:
        return Decimal(source.balance), None, "（同币种直加）"
    rate = get_rate(src_cur, tgt_cur)
    if rate is None:
        raise ValueError(
            f"汇率不可得（{src_cur}→{tgt_cur}），期初余额 {source.balance} 无法折算；"
            f"先把「{source.name}」余额调整为 0 再合并")
    carry = (Decimal(source.balance) * Decimal(str(rate))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    return carry, Decimal(str(rate)), f"（{src_cur} 按现汇 {rate} 折算）"


def merge_accounts(db: Session, *, user_id: int, source_id: int,
                   target_id: int, execute: bool = False,
                   keep_source: bool = False) -> dict:
    """Summarize (default) or perform an account merge. keep_source=True
    migrates only transactions and adjustment records — the source account
    keeps its balance, aliases and number. Raises LookupError for missing
    accounts, ValueError for same-id / unconvertible balance."""
    source, target = _load_pair(db, user_id, source_id, target_id)

    moves = {
        "transactions_payer": db.query(Transaction).filter(
            Transaction.account_id == source.id).count(),
        "transactions_to_account": db.query(Transaction).filter(
            Transaction.to_account_id == source.id).count(),
        "adjustments": db.query(BalanceAdjustment).filter(
            BalanceAdjustment.account_id == source.id).count(),
    }
    if keep_source:
        carry, rate, note = Decimal("0.00"), None, "（源账户保留，期初余额不动）"
    else:
        carry, rate, note = _balance_carry(source, target)

    existing = [str(a) for a in (target.aliases or [])]
    existing_lower = {a.strip().lower() for a in existing}
    incoming = [str(a) for a in (source.aliases or [])] + [source.name]
    aliases_added = [a for a in incoming if a.strip().lower() not in existing_lower]

    warnings = []
    if source.off_book != target.off_book:
        off = "表外" if target.off_book else "个人"
        warnings.append(f"「{source.name}」的记录并入后将按「{target.name}」的"
                        f"{off}属性统计")
    if source.type != target.type:
        warnings.append(f"账户类型不同（{source.type.value} → {target.type.value}）")

    if not execute:
        return {
            "ok": True, "executed": False, "keep_source": keep_source,
            "source": {"id": source.id, "name": source.name,
                       "currency": source.default_currency,
                       "balance": str(source.balance)},
            "target": {"id": target.id, "name": target.name,
                       "currency": target.default_currency},
            "moves": {**moves, "aliases_added": [] if keep_source else aliases_added},
            "balance_carry": ({"amount": "0.00", "rate": None,
                               "note": "（源账户保留，期初余额不动）"}
                              if keep_source else
                              {"amount": str(carry), "rate": str(rate) if rate else None,
                               "note": note}),
            "warnings": warnings,
        }

    db.query(Transaction).filter(
        Transaction.account_id == source.id).update(
        {Transaction.account_id: target.id}, synchronize_session=False)
    db.query(Transaction).filter(
        Transaction.to_account_id == source.id).update(
        {Transaction.to_account_id: target.id}, synchronize_session=False)
    db.query(BalanceAdjustment).filter(
        BalanceAdjustment.account_id == source.id).update(
        {BalanceAdjustment.account_id: target.id}, synchronize_session=False)

    if keep_source:
        db.flush()
        return {
            "ok": True, "executed": True, "keep_source": True,
            "source": {"id": source.id, "name": source.name,
                       "kept": True},
            "target": {"id": target.id, "name": target.name,
                       "currency": target.default_currency},
            "moves": {**moves, "aliases_added": []},
            "balance_carry": {"amount": "0.00", "rate": None,
                              "note": "（源账户保留，期初余额不动）"},
            "warnings": warnings,
        }

    target.aliases = existing + aliases_added
    if not target.number and source.number:
        target.number = source.number
    target.balance = (Decimal(target.balance) + carry).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    db.delete(source)
    db.flush()

    return {
        "ok": True, "executed": True, "keep_source": False,
        "source": {"id": source.id, "name": source.name},
        "target": {"id": target.id, "name": target.name,
                   "currency": target.default_currency},
        "moves": {**moves, "aliases_added": aliases_added},
        "balance_carry": {"amount": str(carry), "rate": str(rate) if rate else None,
                          "note": note},
        "warnings": warnings,
    }
