"""Account nodes — create/update account (HITL) plus misc single-tool intents
(adjust_balance, add_currency, manage_categories, exchange_rate_query, switch_ledger, help)."""

import json

from sqlalchemy import func

from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _resolve_account,
    _resolve_category,
    _resolve_ledger,
    _suggest_entities,
)
from app.agent.graphs.utils import _normalize_account_currency
from app.agent.i18n import LIST_SEP, lang_of, ledger_names, tr
from app.agent.state import LedgerGraphState
from app.agent.tools.accounts_tools import (
    ACCOUNT_TYPE_LABELS,
    adjust_account_balance_tool,
    create_account_tool,
    delete_account_tool,
    get_account_balance_tool,
    get_account_types_tool,
    list_accounts_tool,
)
from app.agent.tools.categories_tools import (
    create_category_tool,
    list_categories_tool,
    update_category_tool,
)
from app.agent.tools.currencies_tools import add_currency_tool
from app.agent.tools.ledgers_tools import list_ledgers_tool, switch_ledger_tool
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account, AccountType
from app.models.balance_adjustment import BalanceAdjustment
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.services.account_currency import cascade_account_currency
from app.services.exchange_rate import get_rate


async def create_account_node(state: LedgerGraphState) -> dict:
    """Create a new account. Uses HITL when name/currency are missing —
    the currency is never defaulted silently."""
    lang = lang_of(state)
    if state.get("pending_question") and state.get("answers_pending") is False:
        # unrelated follow-up — drop the interrupted create-account fields
        saved = {}
    else:
        saved = state.get("hitl_data") or {}
    fresh = state.get("preliminary_data") or {}
    data = {**saved, **{k: v for k, v in fresh.items() if v not in (None, "", [], {})}}
    asked = state.get("asked_count", 0)

    # Safety valve: too many retries
    if asked > 3:
        return {"reply": tr(lang, "accounts.create_retry")}

    name = (data.get("name") or "").strip()
    acc_type = (data.get("type") or "").strip()
    currency = _normalize_account_currency(data.get("currency"))

    # HITL round: missing name and currency
    if not name and not currency:
        return {
            "pending_interrupt_reason": tr(lang, "accounts.ask_name_currency"),
            "intent": "create_account",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: missing name
    if not name:
        return {
            "pending_interrupt_reason": tr(lang, "accounts.ask_name"),
            "intent": "create_account",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: missing/invalid currency (must be a 3-letter code or alias)
    if not currency:
        return {
            "pending_interrupt_reason": tr(lang, "accounts.ask_currency", name=name),
            "intent": "create_account",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # Execute

    r = json.loads(create_account_tool.invoke({
        "name": name,
        "acc_type": acc_type or "other",
        "currency": currency,
        "off_book": bool(data.get("off_book")),
        "number": (data.get("number") or "").strip() or None,
        "user_id": state.get("user_id"),
    }))
    if r.get("ok"):
        off_note = tr(lang, "accounts.created_off_note") if r.get("off_book") else ""
        return {"reply": tr(lang, "accounts.created", name=r["name"], currency=currency,
                           off_note=off_note, account_id=r["account_id"])}
    if "already exists" in str(r.get("error", "")):
        return {"reply": tr(lang, "accounts.exists", name=name)}
    return {"reply": tr(lang, "accounts.create_failed", error=r.get("error"))}


async def update_account_node(state: LedgerGraphState) -> dict:
    """Update an existing account's currency/name/type via conversational entity resolution.
    Direct execution — no confirmation step, no HITL."""
    lang = lang_of(state)
    data = state.get("preliminary_data", {})
    name = data.get("name")
    updates = data.get("updates") or {}

    if not name or not updates:
        return {"reply": tr(lang, "accounts.update_missing")}


    db = _get_session()
    try:
        state_user_id = state.get("user_id")
        account, reason = _resolve_account(db, name, state_user_id)
        if account is None:
            acc_q = db.query(Account)
            if state_user_id is not None:
                acc_q = acc_q.filter(Account.user_id == state_user_id)
            if reason == "ambiguous":
                candidates = [a.name for a in acc_q.filter(Account.name.contains(name.strip())).all()]
                return {"reply": tr(lang, "accounts.ambiguous", name=name,
                                   candidates=LIST_SEP[lang].join(candidates))}
            all_accs = acc_q.all()
            names = [a.name for a in all_accs[:10]]
            acc_list = (LIST_SEP[lang].join(names) + (
                tr(lang, "acct.more", n=len(all_accs) - 10) if len(all_accs) > 10 else "")) if names else tr(lang, "common.none")
            hints = _suggest_entities(db, name, state_user_id, lang)
            hint_line = tr(lang, "accounts.hint", hints=LIST_SEP[lang].join(hints)) if hints else ""
            return {"reply": tr(lang, "accounts.not_found", name=name, hint_line=hint_line, acc_list=acc_list)}

        change_lines: list[str] = []
        ignored_keys: list[str] = []
        new_name: str | None = None
        for key, value in updates.items():
            if key == "currency":
                cur = str(value).strip().upper()
                if len(cur) != 3 or not cur.isalpha():
                    return {"reply": tr(lang, "accounts.invalid_currency", value=value)}
                old = account.default_currency
                if cur != old:
                    try:
                        res = cascade_account_currency(db, account=account, new_currency=cur)
                    except ValueError as e:
                        # cascade validates rates before mutating anything —
                        # nothing to roll back, later fields stay unapplied
                        return {"reply": tr(lang, "accounts.currency_failed", error=e)}
                    note = tr(lang, "accounts.currency_sync_note", n=res["updated"], currency=cur) if res["updated"] else ""
                    change_lines.append(tr(lang, "accounts.currency_changed", old=old, new=cur, note=note))
            elif key == "name":
                candidate = str(value).strip()
                if not candidate:
                    return {"reply": tr(lang, "accounts.empty_name")}
                dup_q = db.query(Account).filter(func.lower(Account.name) == candidate.lower())
                if state_user_id is not None:
                    dup_q = dup_q.filter(Account.user_id == state_user_id)
                if candidate.lower() != account.name.lower() and dup_q.first():
                    return {"reply": tr(lang, "accounts.name_conflict", name=candidate)}
                old = account.name
                if candidate != old:
                    change_lines.append(tr(lang, "accounts.name_changed", old=old, new=candidate))
                    new_name = candidate
                    account.name = candidate
            elif key == "number":
                num = str(value or "").strip().replace(" ", "")
                if num != (account.number or ""):
                    account.number = num or None
                    change_lines.append(
                        tr(lang, "accounts.number_set", number=num) if num else tr(lang, "accounts.number_cleared")
                    )
            elif key == "aliases":
                # replaces the whole alias list; [] clears them
                raw_list = value if isinstance(value, (list, tuple)) else [value]
                cleaned: list[str] = []
                seen: set[str] = set()
                for item in raw_list:
                    a = str(item).strip()
                    if a and a.lower() not in seen:
                        seen.add(a.lower())
                        cleaned.append(a)
                if len(cleaned) > 8:
                    return {"reply": tr(lang, "accounts.too_many_aliases")}
                old_aliases = list(account.aliases or [])
                if cleaned != old_aliases:
                    account.aliases = cleaned or None
                    new_txt = LIST_SEP[lang].join(cleaned) if cleaned else tr(lang, "accounts.aliases_cleared")
                    old_txt = LIST_SEP[lang].join(old_aliases) if old_aliases else tr(lang, "accounts.aliases_none")
                    change_lines.append(tr(lang, "accounts.aliases_changed", new=new_txt, old=old_txt))
            elif key == "off_book":
                raw = value if isinstance(value, bool) else str(value).strip().lower()
                # truthy synonyms: anything the user (or classifier) phrases as
                # "not my money" means off-book; everything else means normal
                flag = raw in (
                    True, "true", "1", "yes", "表外", "是",
                    "非个人", "非个人账户", "非本人", "非本人账户", "非我",
                    "公司", "公司的", "公司的钱", "公司账户", "公账",
                    "代付", "报销", "不是我的", "不是我的钱",
                )
                if flag != bool(account.off_book):
                    tx_count = db.query(Transaction).filter(
                        (Transaction.account_id == account.id)
                        | (Transaction.to_account_id == account.id)
                    ).count()
                    account.off_book = flag
                    label = tr(lang, "accounts.off_book_on") if flag else tr(lang, "accounts.off_book_off")
                    direction = tr(lang, "accounts.off_book_move_out") if flag else tr(lang, "accounts.off_book_move_in")
                    note = tr(lang, "accounts.off_book_txns_note", n=tx_count, direction=direction) if tx_count else ""
                    change_lines.append(f"{label}{note}")
            elif key == "type":
                t = str(value).strip().lower()
                if t not in AccountType.__members__:
                    return {"reply": tr(lang, "accounts.invalid_type",
                                       value=value, types="|".join(AccountType.__members__))}
                old_t = account.type.value if hasattr(account.type, "value") else str(account.type)
                if t != old_t:
                    change_lines.append(tr(lang, "accounts.type_changed", old=old_t, new=t))
                    account.type = AccountType(t)
            else:
                ignored_keys.append(key)

        if not change_lines:
            return {"reply": tr(lang, "accounts.no_change", name=account.name)}

        db.commit()

        reply = tr(lang, "accounts.updated", name=new_name or account.name) + "\n" + "\n".join(change_lines)
        if reason == "similar":
            reply += tr(lang, "accounts.similar_note", name=name)
        if ignored_keys:
            reply += tr(lang, "accounts.ignored_note", fields=LIST_SEP[lang].join(ignored_keys))
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "accounts.error", error=e)}
    finally:
        db.close()


# Confirmation words for the delete-account flow (lowercased compare) —
# mirrors delete_ledger's confirm sets
_ACC_DEL_YES = {"yes", "y", "是", "好", "确认", "确定", "ok", "嗯", "删", "删除", "确认删除"}
_ACC_DEL_NO = {"no", "n", "不", "否", "取消", "算了", "别", "别删", "不删"}


def _delete_account_interrupt(reason: str, data: dict, asked: int) -> dict:
    return {
        "pending_interrupt_reason": reason,
        "intent": "delete_account",
        "preliminary_data": data,
        "asked_count": asked + 1,
    }


_MERGE_YES = {"yes", "y", "是", "好", "确认", "确定", "ok", "嗯", "合并", "确认合并", "删除", "删除源", "删", "删掉", "确认删除"}
_MERGE_KEEP = {"保留", "只迁移", "不删", "不删除", "留着", "保留账户", "只迁移不删除", "只迁移不删", "别删", "别删除", "keep"}
_MERGE_NO = {"no", "n", "不", "否", "取消", "算了", "别", "别合并", "不合并"}


def _merge_interrupt(reason: str, data: dict, asked: int) -> dict:
    return {
        "pending_interrupt_reason": reason,
        "intent": "merge_accounts",
        "preliminary_data": data,
        "asked_count": asked + 1,
    }


async def merge_accounts_node(state: LedgerGraphState) -> dict:
    """Merge accounts with HITL: dry-run summary first, explicit confirm
    before anything moves. Slots come from the manage-family dispatcher
    (source = merged away, target = kept)."""
    from app.agent.tools.accounts_tools import merge_accounts_tool

    lang = lang_of(state)
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked >= 1 and text in _MERGE_NO:
        return {"reply": tr(lang, "merge.cancelled")}
    if asked > 3:
        return {"reply": tr(lang, "merge.retry")}

    db = _get_session()
    try:
        src_name = (data.get("source") or "").strip()
        tgt_name = (data.get("target") or "").strip()
        available = _acc_names_line(db, user_id, lang)
        if not src_name or not tgt_name:
            return _merge_interrupt(
                tr(lang, "merge.ask", available=available), data, asked)

        src, reason_s = _resolve_account(db, src_name, user_id)
        tgt, reason_t = _resolve_account(db, tgt_name, user_id)
        for acc, reason, nm in ((src, reason_s, src_name), (tgt, reason_t, tgt_name)):
            if acc is not None:
                continue
            if reason == "ambiguous":
                return {"reply": tr(lang, "merge.ambiguous", name=nm, available=available)}
            hints = _suggest_entities(db, nm, user_id, lang)
            hint_line = tr(lang, "merge.hint", hints=LIST_SEP[lang].join(hints)) if hints else ""
            return {"reply": tr(lang, "merge.not_found", name=nm, hint_line=hint_line, available=available)}

        keep = asked >= 1 and text in _MERGE_KEEP
        confirmed = asked >= 1 and (text in _MERGE_YES or keep)
        summary = json.loads(merge_accounts_tool.invoke({
            "source_id": src.id, "target_id": tgt.id,
            "execute": confirmed, "keep_source": keep, "user_id": user_id}))
        if "error" in summary:
            return {"reply": tr(lang, "merge.failed", error=summary["error"])}

        if not summary["executed"]:
            m = summary["moves"]
            # the carry note re-renders from the structured fields (the
            # service's own note strings are REST-shared data, not localized)
            carry = summary["balance_carry"]
            if carry["amount"] == "0.00":
                carry_note = ""
            elif carry.get("rate"):
                carry_note = tr(lang, "merge.carry_note",
                                amount=carry["amount"], currency=tgt.default_currency,
                                note=tr(lang, "merge.carry_rate_note",
                                        from_cur=src.default_currency, rate=carry["rate"]))
            else:
                carry_note = tr(lang, "merge.carry_note",
                                amount=carry["amount"], currency=tgt.default_currency,
                                note=tr(lang, "merge.carry_same_note"))
            alias_line = (tr(lang, "merge.alias_note", aliases=LIST_SEP[lang].join(m["aliases_added"]))
                          if m["aliases_added"] else "")
            lines = [tr(lang, "merge.dry_title", source=src.name, target=tgt.name),
                     tr(lang, "merge.dry_moves",
                        payer=m["transactions_payer"], to_account=m["transactions_to_account"],
                        adjustments=m["adjustments"])]
            # service-rendered warnings stay verbatim (REST-shared strings)
            lines += [f"⚠️ {w}" for w in summary["warnings"]]
            lines += [
                tr(lang, "merge.delete_q", source=src.name),
                tr(lang, "merge.delete_opt", source=src.name,
                   carry=carry_note, alias=alias_line),
                tr(lang, "merge.keep_opt", source=src.name),
                tr(lang, "merge.cancel_opt"),
            ]
            return _merge_interrupt(
                "\n".join(lines), {**data, "source": src.name, "target": tgt.name}, asked)

        m = summary["moves"]
        if summary.get("keep_source"):
            return {"reply": tr(
                lang, "merge.keep_done", source=src.name, target=tgt.name,
                n=m["transactions_payer"] + m["transactions_to_account"], m=m["adjustments"])}
        return {"reply": tr(
            lang, "merge.done", source=src.name, target=tgt.name,
            n=m["transactions_payer"] + m["transactions_to_account"], m=m["adjustments"])}
    finally:
        db.close()


def _acc_names_line(db, user_id: int, lang: str = "zh") -> str:
    """Compact account list for prompts, capped at 10 with overflow note."""
    accs = db.query(Account).filter(Account.user_id == user_id).order_by(Account.id).all()
    names = [a.name for a in accs[:10]]
    if not names:
        return tr(lang, "common.none")
    return LIST_SEP[lang].join(names) + (
        tr(lang, "acct.more", n=len(accs) - 10) if len(accs) > 10 else "")


async def delete_account_node(state: LedgerGraphState) -> dict:
    """Delete an account with HITL: ask which account if unresolved, then require
    an explicit yes/no confirmation. Transactions referencing the account (as
    payer or transfer destination) block deletion; adjustments go with it."""
    lang = lang_of(state)
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked > 3:
        return {"reply": tr(lang, "del_acc.retry")}

    db = _get_session()
    try:
        if not db.query(Account).filter(Account.user_id == user_id).first():
            return {"reply": tr(lang, "del_acc.no_accounts")}

        available = _acc_names_line(db, user_id, lang)
        name = (data.get("name") or "").strip()
        if not name:
            # _resolve_account returns not_found for empty input — distinguish it here
            reason = "no_target"
            acc = None
        else:
            acc, reason = _resolve_account(db, name, user_id)
        confirmed = asked >= 1 and text in _ACC_DEL_YES

        # A prior interrupt is pending: interpret the user's answer
        if asked >= 1 and not confirmed:
            if text in _ACC_DEL_NO:
                return {"reply": tr(lang, "del_acc.cancelled")}
            # target resolved but no explicit yes — keep asking for confirmation
            # (an unresolved target falls through to the identical clarify below)

        if acc is None:
            if reason == "ambiguous":
                return {"reply": tr(lang, "del_acc.ambiguous", name=name,
                                   available=_acc_names_line(db, user_id, lang))}
            if reason == "not_found":
                hints = _suggest_entities(db, name, user_id, lang)
                hint_line = tr(lang, "accounts.hint", hints=LIST_SEP[lang].join(hints)) if hints else ""
                return {"reply": tr(lang, "del_acc.not_found", name=name,
                                   hint_line=hint_line, available=available)}
            # no_target — the answer was probably the account name but the
            # classifier failed to merge it; ask explicitly
            return _delete_account_interrupt(
                tr(lang, "del_acc.ask", available=available), data, asked)

        # Pre-flight: transactions referencing this account block deletion
        tx_count = db.query(Transaction).filter(
            (Transaction.account_id == acc.id) | (Transaction.to_account_id == acc.id)
        ).count()
        if tx_count > 0:
            return {"reply": tr(lang, "del_acc.has_txns", name=acc.name, n=tx_count)}

        sched_count = db.query(ScheduledTxn).filter(
            (ScheduledTxn.account_id == acc.id) | (ScheduledTxn.to_account_id == acc.id)
        ).count()
        if sched_count > 0:
            return {"reply": tr(lang, "del_acc.has_sched", name=acc.name, n=sched_count)}

        adj_count = db.query(BalanceAdjustment).filter(
            BalanceAdjustment.account_id == acc.id
        ).count()

        if not confirmed:
            note = tr(lang, "del_acc.adj_note", n=adj_count) if adj_count else ""
            return _delete_account_interrupt(
                tr(lang, "del_acc.confirm", name=acc.name, note=note),
                # store the resolved exact name so resume re-resolves unambiguously
                {**data, "name": acc.name},
                asked,
            )

        r = json.loads(delete_account_tool.invoke({"account_id": acc.id, "user_id": user_id}))
        if not r.get("ok"):
            return {"reply": tr(lang, "del_acc.failed", name=acc.name, error=r.get("error"))}

        reply = tr(lang, "del_acc.deleted", name=r["name"])
        if r.get("adjustments_deleted"):
            reply += tr(lang, "del_acc.adj_deleted", n=r["adjustments_deleted"])
        return {"reply": reply}
    finally:
        db.close()


_CATEGORY_TYPE_WORDS = {
    "income": "income", "expense": "expense", "transfer": "transfer",
    "adjustment": "adjustment", "收入": "income", "支出": "expense",
    "转账": "transfer", "调整": "adjustment",
}


def _category_listing(user_id: int | None, lang: str = "zh") -> str:
    cats = json.loads(list_categories_tool.invoke({"user_id": user_id}))
    return "\n".join([tr(lang, "tool.categories_header")] + [f"  [{c['type']}] {c['name']}" for c in cats])


async def tool_node(state: LedgerGraphState) -> dict:
    lang = lang_of(state)
    intent = state.get("intent", "")
    data = state.get("preliminary_data") or {}

    # If the classifier already produced a reply (low-confidence, etc), keep it.
    # NOTE: must write a real state key — langgraph 0.1.5 rejects empty updates
    # ("Must write to at least one of [...]").
    if intent == "help" and state.get("reply"):
        return {"reply": state.get("reply")}

    if intent == "adjust_balance":
        mode = str(data.get("mode") or "add").strip().lower()
        if mode not in ("add", "set"):
            mode = "add"
        raw_name = str(data.get("account") or "").strip()
        # Resolve the account conversationally first (exact → contains → typo
        # tolerant) so a one-char misspelling still finds the account; the tool
        # then receives the canonical name.
        db = _get_session()
        try:
            acc, _rsn = _resolve_account(db, raw_name, state.get("user_id"))
            canonical = acc.name if acc is not None else raw_name
            r = json.loads(adjust_account_balance_tool.invoke({
                "name": canonical,
                "amount": data.get("amount", 0),
                "mode": mode,
                "reason": data.get("reason"),
                "adjusted_by": f"agent:user{state.get('user_id') or '?'}",
                "user_id": state.get("user_id"),
            }))
            if acc is None and "not found" in str(r.get("error", "")):
                return {"reply": _account_clarify_text(db, raw_name, state.get("user_id"), "not_found", lang=lang)}
        finally:
            db.close()
        if r.get("ok"):
            bc = r.get("balance_currency") or ""
            cur = r.get("currency") or bc
            tx_note = tr(lang, "tool.adjust_tx_note", tx_id=r["transaction_id"]) if r.get("transaction_id") else ""
            if r.get("mode") == "set":
                return {"reply": tr(lang, "tool.adjust_set_ok", name=r["name"],
                                   new_balance=r["new_balance"], previous_balance=r["previous_balance"],
                                   currency=bc, tx_note=tx_note)}
            delta_note = tr(lang, "tool.adjust_delta_note", delta=f"{r['delta']:+g}", currency=cur) if r.get("delta") is not None else ""
            return {"reply": tr(lang, "tool.adjust_add_ok", name=r["name"],
                               previous_balance=r["previous_balance"], new_balance=r["new_balance"],
                               currency=bc, delta_note=delta_note, tx_note=tx_note)}
        if "not found" in str(r.get("error", "")):
            return {"reply": tr(lang, "tool.adjust_failed_not_found", error=r.get("error"))}
        return {"reply": tr(lang, "tool.adjust_failed", error=r.get("error"))}
    if intent == "add_currency":
        r = json.loads(add_currency_tool.invoke({"code": data.get("code",""), "name": data.get("name","")}))
        return {"reply": tr(lang, "tool.currency_added", code=r["code"], name=r["name"])
                if r.get("ok") else tr(lang, "tool.failed", error=r.get("error"))}
    if intent == "manage_categories":
        if data.get("action") == "create":
            r = json.loads(create_category_tool.invoke({"name": data.get("name",""), "cat_type": data.get("type","expense"), "user_id": state.get("user_id")}))
            return {"reply": tr(lang, "tool.category_created", name=data.get("name"))
                    if r.get("ok") else tr(lang, "tool.failed", error=r.get("error"))}
        if data.get("action") == "update":
            name = (data.get("name") or "").strip()
            new_name = (data.get("new_name") or "").strip()
            new_type = (data.get("type") or "").strip()
            # 「改成income」mis-dispatched as a rename: a bare type word in the
            # name slot means a type change, never a category named "income"
            if new_name and not new_type:
                normalized = _CATEGORY_TYPE_WORDS.get(new_name.lower()) or _CATEGORY_TYPE_WORDS.get(new_name)
                if normalized:
                    new_type, new_name = normalized, ""
            # normalize the type slot the same way (「改成收入」→ income)
            new_type = _CATEGORY_TYPE_WORDS.get(new_type) or _CATEGORY_TYPE_WORDS.get(new_type.lower()) or new_type
            if not name:
                return {"reply": tr(lang, "tool.category_ask_which",
                                   listing=_category_listing(state.get("user_id"), lang))}
            if not new_name and not new_type:
                return {"reply": tr(lang, "tool.category_ask_change", name=name)}
            # Resolve conversationally (exact → contains → typo tolerant) then
            # hand the canonical id to the tool; cat stays a detached pre-update
            # snapshot so the reply can render old→new.
            db = _get_session()
            try:
                cat = _resolve_category(db, name, state.get("user_id"))
            finally:
                db.close()
            if cat is None:
                return {"reply": tr(lang, "tool.category_not_found",
                                   name=name, listing=_category_listing(state.get("user_id"), lang))}
            if (not new_name or new_name == cat.name) and (not new_type or new_type == cat.type):
                return {"reply": tr(lang, "tool.category_no_change", name=cat.name, cat_type=cat.type)}
            r = json.loads(update_category_tool.invoke({
                "category_id": cat.id,
                "name": new_name or None,
                "cat_type": new_type or None,
                "user_id": state.get("user_id"),
            }))
            if r.get("ok"):
                changes = []
                if new_name:
                    changes.append(tr(lang, "tool.category_name_change", old=cat.name, new=new_name))
                if new_type:
                    changes.append(tr(lang, "tool.category_type_change", old=cat.type, new=new_type))
                return {"reply": tr(lang, "tool.category_updated",
                                   changes=("，" if lang == "zh" else ", ").join(changes))}
            return {"reply": tr(lang, "tool.category_update_failed", error=r.get("error"))}
        return {"reply": _category_listing(state.get("user_id"), lang)}
    if intent == "exchange_rate_query":
        rate = get_rate(data.get("from_currency",""), data.get("to_currency",""))
        return {"reply": tr(lang, "tool.rate_line", from_cur=data.get("from_currency"),
                           to_cur=data.get("to_currency"), rate=rate) if rate else tr(lang, "tool.rate_unavailable")}
    if intent == "switch_ledger":
        uid = state.get("user_id")
        leds = json.loads(list_ledgers_tool.invoke({"user_id": uid}))
        target_name = data.get("target_name")
        target_currency = data.get("target_currency")
        tgt, reason = _resolve_ledger(leds, target_name, target_currency)
        if not tgt:
            available = ledger_names(leds, lang) or tr(lang, "common.none")
            if reason == "no_target":
                return {"reply": tr(lang, "tool.switch_ask", available=available)}
            if reason == "ambiguous":
                return {"reply": tr(lang, "tool.switch_ambiguous",
                                   name=(target_name or target_currency or "").strip(), available=available)}
            return {"reply": tr(lang, "tool.switch_not_found",
                               name=(target_name or target_currency or "").strip(), available=available)}
        r = json.loads(switch_ledger_tool.invoke({"ledger_id": tgt["id"], "user_id": uid}))
        if r.get("ok"):
            return {"reply": tr(lang, "tool.switched", name=r["name"], currency=r["currency"]),
                    "current_ledger_id": r["ledger_id"], "current_ledger_name": r["name"], "current_ledger_currency": r["currency"]}
        return {"reply": tr(lang, "tool.switch_failed", error=r.get("error"))}
    if intent == "query_ledger_currency":
        uid = state.get("user_id")
        leds = json.loads(list_ledgers_tool.invoke({"user_id": uid}))
        if not leds:
            return {"reply": tr(lang, "tool.no_ledger_currency")}
        available = ledger_names(leds, lang)
        tgt, reason = _resolve_ledger(leds, data.get("target_name"), data.get("target_currency"))
        if tgt:
            others = [l for l in leds if l["id"] != tgt["id"]]
            reply = tr(lang, "tool.ledger_currency_of", name=tgt["name"], currency=tgt["currency"])
            if others:
                reply += tr(lang, "tool.ledger_currency_others", list=ledger_names(others[:10], lang))
            return {"reply": reply}
        if reason == "ambiguous":
            return {"reply": tr(lang, "tool.ledger_currency_ambiguous",
                               name=(data.get("target_name") or "").strip(), available=available)}
        if reason == "not_found":
            return {"reply": tr(lang, "tool.ledger_currency_not_found",
                               name=(data.get("target_name") or data.get("target_currency") or "").strip(),
                               available=available)}
        # no_target: current ledger → single ledger → list all
        if state.get("current_ledger_name") and state.get("current_ledger_currency"):
            others = [l for l in leds if l["id"] != state.get("current_ledger_id")]
            reply = tr(lang, "tool.ledger_currency_current",
                       name=state["current_ledger_name"], currency=state["current_ledger_currency"])
            if others:
                reply += tr(lang, "tool.ledger_currency_others", list=ledger_names(others[:10], lang))
            return {"reply": reply}
        if len(leds) == 1:
            return {"reply": tr(lang, "tool.ledger_currency_of", name=leds[0]["name"], currency=leds[0]["currency"])}
        return {"reply": tr(lang, "tool.ledger_currency_all", available=available)}
    if intent == "query_accounts":
        uid = state.get("user_id")
        if data.get("action") == "types":
            types = json.loads(get_account_types_tool.invoke({}))
            lines = [f"  - {t['value']}：{t['label']}" for t in types]
            return {"reply": tr(lang, "tool.account_types_header") + "\n" + "\n".join(lines)
                    + tr(lang, "tool.account_types_example")}
        # action=balance — query one account's balance (exact → contains →
        # typo-tolerant match via the shared resolver)
        if data.get("action") == "balance":
            name = (data.get("account") or "").strip()
            db = _get_session()
            try:
                acc, rsn = _resolve_account(db, name, uid)
                if acc is None:
                    return {"reply": _account_clarify_text(db, name, uid, rsn, lang=lang)}
                r = json.loads(get_account_balance_tool.invoke({
                    "name": acc.name,
                    "user_id": uid,
                }))
            finally:
                db.close()
            if r.get("ok"):
                return {"reply": tr(
                    lang, "tool.balance_line",
                    name=r["name"], type_label=r["type_label"],
                    balance=f"{r['balance']:.2f}", currency=r["balance_currency"],
                    opening=f"{r['opening_balance']:.2f}", flow=f"{r['transaction_flow']:+.2f}",
                )}
            return {"reply": tr(lang, "tool.query_failed", error=r.get("error"))}
        # action=list — conditional query over the user's accounts
        def _num(key: str) -> float | None:
            v = data.get(key)
            try:
                return float(v) if v is not None and v != "" else None
            except (TypeError, ValueError):
                return None
        accs = json.loads(list_accounts_tool.invoke({
            "user_id": uid,
            "acc_type": data.get("type") or None,
            "name_contains": data.get("name_contains") or None,
            "min_balance": _num("min_balance"),
            "max_balance": _num("max_balance"),
        }))
        conds: list[str] = []
        if data.get("type"):
            conds.append(ACCOUNT_TYPE_LABELS.get(data["type"], str(data["type"])))
        if data.get("name_contains"):
            conds.append(tr(lang, "tool.cond_name_contains", value=data["name_contains"]))
        if _num("min_balance") is not None:
            conds.append(tr(lang, "tool.cond_min_balance", value=_num("min_balance")))
        if _num("max_balance") is not None:
            conds.append(tr(lang, "tool.cond_max_balance", value=_num("max_balance")))
        head = tr(lang, "tool.accounts_cond_header", conds=LIST_SEP[lang].join(conds)) if conds else tr(lang, "tool.accounts_header")
        if not accs:
            empty_note = tr(lang, "tool.accounts_empty_filtered") if conds else tr(lang, "tool.accounts_empty_new")
            return {"reply": f"{head}\n{empty_note}"}
        lines = [f"  - {a['name']} [{a['type_label']}]{tr(lang, 'tool.off_book_tag') if a.get('off_book') else ''} {a['balance']:.2f} {a['balance_currency']}"
                 for a in accs]
        return {"reply": head + tr(lang, "tool.accounts_count", n=len(accs)) + "\n" + "\n".join(lines)}
    return {"reply": tr(lang, "tool.help")}
