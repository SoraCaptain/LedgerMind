"""Entity resolution for the ledger agent graph.

Maps user/LLM-supplied free-text references (account / category / ledger names)
to DB rows, scoped per-user. All lookups degrade gracefully — callers decide
whether to HITL-clarify or fail the request.
"""

from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger


def _build_entity_context(
    user_id: int | None,
    current_ledger_id: int | None,
    current_ledger_name: str | None,
) -> str:
    """Build the known-entities block (accounts + ledgers) for the classifier prompt.
    Failures degrade to empty string — must never break classification."""
    try:
        db = _get_session()
        try:
            acc_q = db.query(Account)
            if user_id is not None:
                acc_q = acc_q.filter(Account.user_id == user_id)
            accs = acc_q.all()

            def _acc_type(a) -> str:
                t = a.type
                return t.value if hasattr(t, "value") else str(t)

            acc_parts = [f"{a.name}({_acc_type(a)}/{a.default_currency})" for a in accs[:15]]
            if len(accs) > 15:
                acc_parts.append(f"…还有{len(accs) - 15}个")
            acc_line = "账户：" + ("、".join(acc_parts) if acc_parts else "无")

            led_q = db.query(Ledger)
            if user_id is not None:
                led_q = led_q.filter(Ledger.owner_id == user_id)
            leds = led_q.all()
            led_parts = []
            for l in leds[:10]:
                mark = ",当前" if l.id == current_ledger_id else ""
                led_parts.append(f"{l.name}({l.currency}{mark})")
            if len(leds) > 10:
                led_parts.append(f"…还有{len(leds) - 10}个")
            led_line = "账本：" + ("、".join(led_parts) if led_parts else "无")

            return "已知实体（实时查询）：\n" + acc_line + "\n" + led_line
        finally:
            db.close()
    except Exception:
        return ""


def _resolve_account(db, name: str, user_id: int | None = None) -> tuple:
    """Resolve an account by exact name, then unique contains-match, scoped to a user.
    Returns (account|None, reason) with reason in exact|fuzzy|not_found|ambiguous."""
    name = (name or "").strip()
    if not name:
        return None, "not_found"
    q = db.query(Account)
    if user_id is not None:
        q = q.filter(Account.user_id == user_id)
    acc = q.filter(Account.name == name).first()
    if acc:
        return acc, "exact"
    matches = q.filter(Account.name.contains(name)).all()
    if len(matches) == 1:
        return matches[0], "fuzzy"
    if len(matches) >= 2:
        return None, "ambiguous"
    return None, "not_found"


def _account_clarify_text(db, name: str | None, user_id: int | None, reason: str, role: str = "") -> str:
    """User-facing prompt when an account reference cannot be resolved.
    Shared by record/transfer/receipt paths so every caller asks the same way."""
    name = (name or "").strip()
    label = f"{role}账户" if role else "账户"
    acc_q = db.query(Account)
    if user_id is not None:
        acc_q = acc_q.filter(Account.user_id == user_id)

    if reason == "ambiguous":
        candidates = [a.name for a in acc_q.filter(Account.name.contains(name)).all()]
        return f"「{name}」匹配到多个{label}：{'、'.join(candidates)}。请用完整名称。"

    all_accs = acc_q.all()
    if not all_accs:
        return "你还没有账户。请先创建账户（如「新建账户 支付宝 支付宝 CNY」），然后再记账。"
    names = [a.name for a in all_accs[:10]]
    acc_list = "、".join(names) + (f" …还有{len(all_accs) - 10}个" if len(all_accs) > 10 else "")
    if not name:
        return f"请告诉我要用哪个{label}。可用账户：{acc_list}"
    return f"未找到{label}「{name}」。可用账户：{acc_list}（可发送「新建账户 {name}」创建）"


def _resolve_category(db, name: str | None, user_id: int | None):
    """Resolve a category by exact name, scoped to the user.
    categories.user_id is NOT NULL (per-user, no global defaults) — an unscoped
    lookup can silently attach another user's same-named category."""
    name = (name or "").strip()
    if not name or user_id is None:
        return None
    return db.query(Category).filter(Category.name == name, Category.user_id == user_id).first()


def _resolve_ledger(ledgers: list[dict], name: str | None, currency: str | None) -> tuple:
    """Resolve a ledger from list_ledgers_tool output.
    Order: exact name → exact currency → unique name contains-match.
    Returns (ledger|None, reason) with reason in exact|currency|fuzzy|ambiguous|not_found|no_target."""
    name = (name or "").strip()
    currency = (currency or "").strip().upper()
    if not name and not currency:
        return None, "no_target"
    if name:
        for l in ledgers:
            if l.get("name") == name:
                return l, "exact"
    if currency:
        matches = [l for l in ledgers if (l.get("currency") or "").upper() == currency]
        if len(matches) == 1:
            return matches[0], "currency"
        if len(matches) >= 2:
            return None, "ambiguous"
    if name:
        matches = [l for l in ledgers if name in (l.get("name") or "")]
        if len(matches) == 1:
            return matches[0], "fuzzy"
        if len(matches) >= 2:
            return None, "ambiguous"
    return None, "not_found"
