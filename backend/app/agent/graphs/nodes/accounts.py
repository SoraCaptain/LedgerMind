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
from app.models.transaction import Transaction
from app.services.account_currency import cascade_account_currency
from app.services.exchange_rate import get_rate


async def create_account_node(state: LedgerGraphState) -> dict:
    """Create a new account. Uses HITL when name/currency are missing —
    the currency is never defaulted silently."""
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
        return {"reply": "创建账户需要名称和3位货币码。请重新说一次，例如「新建账户 招商银行 HKD」"}

    name = (data.get("name") or "").strip()
    acc_type = (data.get("type") or "").strip()
    currency = _normalize_account_currency(data.get("currency"))

    # HITL round: missing name and currency
    if not name and not currency:
        return {
            "pending_interrupt_reason": "新账户叫什么名字、用什么货币？例如「招商银行 HKD」",
            "intent": "create_account",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: missing name
    if not name:
        return {
            "pending_interrupt_reason": "好的，告诉我账户名称，例如「招商银行」",
            "intent": "create_account",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: missing/invalid currency (must be a 3-letter code or alias)
    if not currency:
        return {
            "pending_interrupt_reason": f"账户「{name}」使用哪种货币？回复3位货币码，例如 HKD / CNY / USD / JPY",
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
        "user_id": state.get("user_id") or 1,
    }))
    if r.get("ok"):
        off_note = "，表外账户：其交易不计入你的收支统计和资产" if r.get("off_book") else ""
        return {"reply": f"✅ 账户 '{r['name']}' 已创建 (货币: {currency}{off_note}, ID:{r['account_id']})"}
    if "already exists" in str(r.get("error", "")):
        return {"reply": f"账户「{name}」已存在，无需重复创建。"}
    return {"reply": f"创建账户失败: {r.get('error')}"}


async def update_account_node(state: LedgerGraphState) -> dict:
    """Update an existing account's currency/name/type via conversational entity resolution.
    Direct execution — no confirmation step, no HITL."""
    data = state.get("preliminary_data", {})
    name = data.get("name")
    updates = data.get("updates") or {}

    if not name or not updates:
        return {"reply": "请告诉我要更新哪个账户的哪个属性，例如「把招商银行的默认货币改成CNY」或「把支付宝改名为支付宝主账户」。"}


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
                return {"reply": f"账户名「{name}」匹配到多个账户：{'、'.join(candidates)}。请告诉我要操作哪一个。"}
            all_accs = acc_q.all()
            names = [a.name for a in all_accs[:10]]
            acc_list = ("、".join(names) + (f" …还有{len(all_accs) - 10}个" if len(all_accs) > 10 else "")) if names else "（无）"
            hints = _suggest_entities(db, name, state_user_id)
            hint_line = f"你是不是指：{'、'.join(hints)}？请用完整名称重试。" if hints else ""
            return {"reply": f"未找到账户「{name}」。{hint_line}现有账户：{acc_list}"}

        change_lines: list[str] = []
        ignored_keys: list[str] = []
        new_name: str | None = None
        for key, value in updates.items():
            if key == "currency":
                cur = str(value).strip().upper()
                if len(cur) != 3 or not cur.isalpha():
                    return {"reply": f"货币代码 '{value}' 无效，请用3位货币码（如 HKD、CNY、USD）。"}
                old = account.default_currency
                if cur != old:
                    try:
                        res = cascade_account_currency(db, account=account, new_currency=cur)
                    except ValueError as e:
                        # cascade validates rates before mutating anything —
                        # nothing to roll back, later fields stay unapplied
                        return {"reply": f"货币修改失败：{e}"}
                    note = f"（{res['updated']} 笔交易已同步改为 {cur}）" if res["updated"] else ""
                    change_lines.append(f"货币 {old}→{cur}{note}")
            elif key == "name":
                candidate = str(value).strip()
                if not candidate:
                    return {"reply": "新账户名不能为空。"}
                dup_q = db.query(Account).filter(func.lower(Account.name) == candidate.lower())
                if state_user_id is not None:
                    dup_q = dup_q.filter(Account.user_id == state_user_id)
                if candidate.lower() != account.name.lower() and dup_q.first():
                    return {"reply": f"账户「{candidate}」已存在，改名会冲突，请换一个名字。"}
                old = account.name
                if candidate != old:
                    change_lines.append(f"名称 {old}→{candidate}")
                    new_name = candidate
                    account.name = candidate
            elif key == "number":
                num = str(value or "").strip().replace(" ", "")
                if num != (account.number or ""):
                    account.number = num or None
                    change_lines.append(f"卡号 {'→ ' + num if num else '已清除'}")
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
                    return {"reply": "别名最多 8 个。"}
                old_aliases = list(account.aliases or [])
                if cleaned != old_aliases:
                    account.aliases = cleaned or None
                    change_lines.append(
                        f"别名 {'、'.join(cleaned) if cleaned else '（已清空）'}"
                        f"（原 {'、'.join(old_aliases) if old_aliases else '无'}）"
                    )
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
                    label = "转为表外账户（其交易不计入你的收支统计和资产）" if flag else "转回普通账户（其交易将计入统计）"
                    note = f"，名下 {tx_count} 笔交易随之{'移出' if flag else '纳入'}统计" if tx_count else ""
                    change_lines.append(f"{label}{note}")
            elif key == "type":
                t = str(value).strip().lower()
                if t not in AccountType.__members__:
                    return {"reply": f"账户类型 '{value}' 无效。可选类型：{'|'.join(AccountType.__members__)}"}
                old_t = account.type.value if hasattr(account.type, "value") else str(account.type)
                if t != old_t:
                    change_lines.append(f"类型 {old_t}→{t}")
                    account.type = AccountType(t)
            else:
                ignored_keys.append(key)

        if not change_lines:
            return {"reply": f"账户「{account.name}」没有需要修改的字段。"}

        db.commit()

        reply = f"✅ 已更新 {new_name or account.name}：\n" + "\n".join(change_lines)
        if reason == "similar":
            reply += f"\n（你输入的是「{name}」，已按最接近的账户名匹配）"
        if ignored_keys:
            reply += f"\n（已忽略不支持的字段：{'、'.join(ignored_keys)}）"
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": f"处理错误: {e}"}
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

    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked >= 1 and text in _MERGE_NO:
        return {"reply": "已取消合并账户。"}
    if asked > 3:
        return {"reply": "合并账户需要两个账户名和确认。请重新发起，例如「把八达通w合并到八达通」"}

    db = _get_session()
    try:
        src_name = (data.get("source") or "").strip()
        tgt_name = (data.get("target") or "").strip()
        available = _acc_names_line(db, user_id)
        if not src_name or not tgt_name:
            return _merge_interrupt(
                "合并账户：请说明「把【源账户】合并到【保留账户】」，"
                f"例如「把八达通w合并到八达通」。你的账户：{available}", data, asked)

        src, reason_s = _resolve_account(db, src_name, user_id)
        tgt, reason_t = _resolve_account(db, tgt_name, user_id)
        for acc, reason, nm in ((src, reason_s, src_name), (tgt, reason_t, tgt_name)):
            if acc is not None:
                continue
            if reason == "ambiguous":
                return {"reply": f"「{nm}」匹配到多个账户：{available}。请用完整名称。"}
            hints = _suggest_entities(db, nm, user_id)
            hint_line = f"你是不是指：{'、'.join(hints)}？" if hints else ""
            return {"reply": f"未找到账户「{nm}」。{hint_line}你的账户：{available}"}

        keep = asked >= 1 and text in _MERGE_KEEP
        confirmed = asked >= 1 and (text in _MERGE_YES or keep)
        summary = json.loads(merge_accounts_tool.invoke({
            "source_id": src.id, "target_id": tgt.id,
            "execute": confirmed, "keep_source": keep, "user_id": user_id}))
        if "error" in summary:
            return {"reply": f"❌ 合并失败：{summary['error']}"}

        if not summary["executed"]:
            m = summary["moves"]
            carry_line = (f"、期初余额 {summary['balance_carry']['amount']} "
                          f"{tgt.default_currency}{summary['balance_carry']['note']}"
                          if summary["balance_carry"]["amount"] != "0.00" else "")
            alias_line = (f"、别名（{'、'.join(m['aliases_added'])}）"
                          if m["aliases_added"] else "")
            lines = [f"把「{src.name}」的交易迁移到「{tgt.name}」：",
                     f"- 迁移交易 {m['transactions_payer']} 笔（付款方）"
                     f"+ {m['transactions_to_account']} 笔（转入方），调整记录 {m['adjustments']} 条"]
            lines += [f"⚠️ {w}" for w in summary["warnings"]]
            lines += [
                f"迁移完成后是否删除源账户「{src.name}」？",
                f"- 回「删除」：完成合并——别名与期初余额一并转移{carry_line}"
                f"{alias_line}，删除「{src.name}」（不可恢复）",
                f"- 回「保留」：只迁移交易，「{src.name}」连同余额、别名原样保留",
                "- 回「取消」放弃",
            ]
            return _merge_interrupt(
                "\n".join(lines), {**data, "source": src.name, "target": tgt.name}, asked)

        m = summary["moves"]
        if summary.get("keep_source"):
            return {"reply":
                    f"✅ 已迁移「{src.name}」的 "
                    f"{m['transactions_payer'] + m['transactions_to_account']} 笔交易、"
                    f"{m['adjustments']} 条调整记录到「{tgt.name}」，"
                    f"「{src.name}」账户已保留（余额与别名不动）。"}
        return {"reply":
                f"✅ 已合并「{src.name}」→「{tgt.name}」：迁移 "
                f"{m['transactions_payer'] + m['transactions_to_account']} 笔交易、"
                f"{m['adjustments']} 条调整记录，源账户已删除。"}
    finally:
        db.close()


def _acc_names_line(db, user_id: int) -> str:
    """Compact account list for prompts, capped at 10 with overflow note."""
    accs = db.query(Account).filter(Account.user_id == user_id).order_by(Account.id).all()
    names = [a.name for a in accs[:10]]
    if not names:
        return "（无）"
    return "、".join(names) + (f" …还有{len(accs) - 10}个" if len(accs) > 10 else "")


async def delete_account_node(state: LedgerGraphState) -> dict:
    """Delete an account with HITL: ask which account if unresolved, then require
    an explicit yes/no confirmation. Transactions referencing the account (as
    payer or transfer destination) block deletion; adjustments go with it."""
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked > 3:
        return {"reply": "删除账户需要账户名称和确认。请重新发起，例如「删除账户 支付宝」"}

    db = _get_session()
    try:
        if not db.query(Account).filter(Account.user_id == user_id).first():
            return {"reply": "你还没有任何账户，无需删除。"}

        available = _acc_names_line(db, user_id)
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
                return {"reply": "已取消删除账户。"}
            if acc is None:
                if reason == "ambiguous":
                    return {"reply": f"「{name}」匹配到多个账户：{_acc_names_line(db, user_id)}。请用完整名称。"}
                if reason == "not_found":
                    hints = _suggest_entities(db, name, user_id)
                    hint_line = f"你是不是指：{'、'.join(hints)}？请用完整名称重试。" if hints else ""
                    return {"reply": f"未找到账户「{name}」。{hint_line}\n你的账户：{available}"}
                # no_target — the answer was probably the account name but the
                # classifier failed to merge it; ask explicitly
                return _delete_account_interrupt(f"要删除哪个账户？可用账户：{available}", data, asked)
            # target resolved but no explicit yes — keep asking for confirmation

        if acc is None:
            if reason == "ambiguous":
                return {"reply": f"「{name}」匹配到多个账户：{_acc_names_line(db, user_id)}。请用完整名称。"}
            if reason == "not_found":
                hints = _suggest_entities(db, name, user_id)
                hint_line = f"你是不是指：{'、'.join(hints)}？请用完整名称重试。" if hints else ""
                return {"reply": f"未找到账户「{name}」。{hint_line}\n你的账户：{available}"}
            return _delete_account_interrupt(f"要删除哪个账户？可用账户：{available}", data, asked)

        # Pre-flight: transactions referencing this account block deletion
        tx_count = db.query(Transaction).filter(
            (Transaction.account_id == acc.id) | (Transaction.to_account_id == acc.id)
        ).count()
        if tx_count > 0:
            return {"reply": f"❌ 账户「{acc.name}」还有 {tx_count} 笔交易引用，暂不能删除。"
                    + "请先删除这些交易（例如「删除 #123」）。未来将支持账户归档。"}

        adj_count = db.query(BalanceAdjustment).filter(
            BalanceAdjustment.account_id == acc.id
        ).count()

        if not confirmed:
            note = f"（其 {adj_count} 条余额调整记录将一并删除）" if adj_count else ""
            return _delete_account_interrupt(
                f"确认删除账户「{acc.name}」{note}吗？此操作不可恢复。回复 yes 确认 / no 取消",
                # store the resolved exact name so resume re-resolves unambiguously
                {**data, "name": acc.name},
                asked,
            )

        r = json.loads(delete_account_tool.invoke({"account_id": acc.id, "user_id": user_id}))
        if not r.get("ok"):
            return {"reply": f"❌ 无法删除「{acc.name}」：{r.get('error')}"}

        reply = f"🗑️ 已删除账户「{r['name']}」"
        if r.get("adjustments_deleted"):
            reply += f"（顺带删除 {r['adjustments_deleted']} 条余额调整记录）"
        return {"reply": reply}
    finally:
        db.close()


_CATEGORY_TYPE_WORDS = {
    "income": "income", "expense": "expense", "transfer": "transfer",
    "adjustment": "adjustment", "收入": "income", "支出": "expense",
    "转账": "transfer", "调整": "adjustment",
}


def _category_listing(user_id: int | None) -> str:
    cats = json.loads(list_categories_tool.invoke({"user_id": user_id}))
    return "\n".join(["📂 分类列表："] + [f"  [{c['type']}] {c['name']}" for c in cats])


async def tool_node(state: LedgerGraphState) -> dict:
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
                "user_id": state.get("user_id") or 1,
            }))
            if acc is None and "not found" in str(r.get("error", "")):
                return {"reply": _account_clarify_text(db, raw_name, state.get("user_id"), "not_found")}
        finally:
            db.close()
        if r.get("ok"):
            bc = r.get("balance_currency") or ""
            cur = r.get("currency") or bc
            tx_note = f"（已记录为调整交易 #{r['transaction_id']}）" if r.get("transaction_id") else ""
            if r.get("mode") == "set":
                return {"reply": f"✅ 账户 '{r['name']}' 余额已设置为 {r['new_balance']} {bc}（原 {r['previous_balance']} {bc}）{tx_note}"}
            delta_note = f"（{r['delta']:+g} {cur}）" if r.get("delta") is not None else ""
            return {"reply": f"✅ 账户 '{r['name']}' 余额已调整：{r['previous_balance']} → {r['new_balance']} {bc}{delta_note}{tx_note}"}
        if "not found" in str(r.get("error", "")):
            return {"reply": f"调整失败: {r.get('error')}（账户未找到）"}
        return {"reply": f"调整失败: {r.get('error')}"}
    if intent == "add_currency":
        r = json.loads(add_currency_tool.invoke({"code": data.get("code",""), "name": data.get("name","")}))
        return {"reply": f"✅ 货币 {r['code']} ({r['name']}) 已添加" if r.get("ok") else f"失败: {r.get('error')}"}
    if intent == "manage_categories":
        if data.get("action") == "create":
            r = json.loads(create_category_tool.invoke({"name": data.get("name",""), "cat_type": data.get("type","expense"), "user_id": state.get("user_id")}))
            return {"reply": f"✅ 分类 '{data.get('name')}' 已创建" if r.get("ok") else f"失败: {r.get('error')}"}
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
                return {"reply": "要修改哪个分类？例如「分类 报销 改成 income」或「分类 餐饮 改名为 吃饭」。\n" + _category_listing(state.get("user_id"))}
            if not new_name and not new_type:
                return {"reply": f"要把分类「{name}」改成什么？改名（如「分类 {name} 改名为 吃饭」）或改类型（如「分类 {name} 改成 income」）。"}
            # Resolve conversationally (exact → contains → typo tolerant) then
            # hand the canonical id to the tool; cat stays a detached pre-update
            # snapshot so the reply can render old→new.
            db = _get_session()
            try:
                cat = _resolve_category(db, name, state.get("user_id"))
            finally:
                db.close()
            if cat is None:
                return {"reply": f"未找到分类「{name}」。\n" + _category_listing(state.get("user_id"))}
            if (not new_name or new_name == cat.name) and (not new_type or new_type == cat.type):
                return {"reply": f"分类「{cat.name}」[{cat.type}] 已是目标状态，无需更改。"}
            r = json.loads(update_category_tool.invoke({
                "category_id": cat.id,
                "name": new_name or None,
                "cat_type": new_type or None,
                "user_id": state.get("user_id"),
            }))
            if r.get("ok"):
                changes = []
                if new_name:
                    changes.append(f"名称 {cat.name}→{new_name}")
                if new_type:
                    changes.append(f"类型 {cat.type}→{new_type}")
                return {"reply": f"✅ 分类已更新：{'，'.join(changes)}"}
            return {"reply": f"更新失败: {r.get('error')}"}
        return {"reply": _category_listing(state.get("user_id"))}
    if intent == "exchange_rate_query":
        rate = get_rate(data.get("from_currency",""), data.get("to_currency",""))
        return {"reply": f"💱 {data.get('from_currency')}→{data.get('to_currency')}: {rate}" if rate else "无法获取汇率"}
    if intent == "switch_ledger":
        uid = state.get("user_id")
        leds = json.loads(list_ledgers_tool.invoke({"user_id": uid}))
        target_name = data.get("target_name")
        target_currency = data.get("target_currency")
        tgt, reason = _resolve_ledger(leds, target_name, target_currency)
        if not tgt:
            available = "、".join(f"{l['name']}({l['currency']})" for l in leds) or "（无）"
            if reason == "no_target":
                return {"reply": f"请告诉我要切换到哪个账本，例如「切换账本 日常」或「切换到 HKD 账本」。\n可用账本：{available}"}
            if reason == "ambiguous":
                return {"reply": f"「{(target_name or target_currency or '').strip()}」匹配到多个账本，请说完整名称。\n可用账本：{available}"}
            return {"reply": f"未找到账本 '{(target_name or target_currency or '').strip()}'。\n可用账本：{available}"}
        r = json.loads(switch_ledger_tool.invoke({"ledger_id": tgt["id"], "user_id": uid}))
        if r.get("ok"):
            return {"reply": f"✅ 已切换到 [{r['name']}] ({r['currency']})",
                    "current_ledger_id": r["ledger_id"], "current_ledger_name": r["name"], "current_ledger_currency": r["currency"]}
        return {"reply": f"切换失败: {r.get('error')}"}
    if intent == "query_ledger_currency":
        uid = state.get("user_id")
        leds = json.loads(list_ledgers_tool.invoke({"user_id": uid}))
        if not leds:
            return {"reply": "你还没有账本，所以还没有货币设置。"}
        available = "、".join(f"{l['name']}({l['currency']})" for l in leds)
        tgt, reason = _resolve_ledger(leds, data.get("target_name"), data.get("target_currency"))
        if tgt:
            others = [l for l in leds if l["id"] != tgt["id"]]
            reply = f"💱 账本 [{tgt['name']}] 的货币是 {tgt['currency']}"
            if others:
                reply += "\n其他账本：" + "、".join(f"{l['name']}({l['currency']})" for l in others[:10])
            return {"reply": reply}
        if reason == "ambiguous":
            return {"reply": f"「{(data.get('target_name') or '').strip()}」匹配到多个账本，请说完整名称。\n你的账本：{available}"}
        if reason == "not_found":
            return {"reply": f"未找到账本「{(data.get('target_name') or data.get('target_currency') or '').strip()}」。\n你的账本：{available}"}
        # no_target: current ledger → single ledger → list all
        if state.get("current_ledger_name") and state.get("current_ledger_currency"):
            others = [l for l in leds if l["id"] != state.get("current_ledger_id")]
            reply = f"💱 当前账本 [{state['current_ledger_name']}] 的货币是 {state['current_ledger_currency']}"
            if others:
                reply += "\n其他账本：" + "、".join(f"{l['name']}({l['currency']})" for l in others[:10])
            return {"reply": reply}
        if len(leds) == 1:
            return {"reply": f"💱 账本 [{leds[0]['name']}] 的货币是 {leds[0]['currency']}"}
        return {"reply": "💱 你的账本：" + available}
    if intent == "query_accounts":
        uid = state.get("user_id")
        if data.get("action") == "types":
            types = json.loads(get_account_types_tool.invoke({}))
            lines = [f"  - {t['value']}：{t['label']}" for t in types]
            return {"reply": "🏦 创建账户时可以选择以下类型：\n" + "\n".join(lines)
                    + "\n例如：「新建账户 招商银行 credit_card HKD」"}
        # action=balance — query one account's balance (exact → contains →
        # typo-tolerant match via the shared resolver)
        if data.get("action") == "balance":
            name = (data.get("account") or "").strip()
            db = _get_session()
            try:
                acc, rsn = _resolve_account(db, name, uid)
                if acc is None:
                    return {"reply": _account_clarify_text(db, name, uid, rsn)}
                r = json.loads(get_account_balance_tool.invoke({
                    "name": acc.name,
                    "user_id": uid or 1,
                }))
            finally:
                db.close()
            if r.get("ok"):
                reply = (f"💰 账户「{r['name']}」[{r['type_label']}] 余额：{r['balance']:.2f} {r['balance_currency']}"
                         f"（期初 {r['opening_balance']:.2f} + 交易流水 {r['transaction_flow']:+.2f}）")
                return {"reply": reply}
            if r.get("error") == "ambiguous":
                return {"reply": f"「{name}」匹配到多个账户：{'、'.join(r.get('candidates', []))}。请用完整名称。"}
            return {"reply": f"查询失败: {r.get('error')}"}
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
            conds.append(f"名称含「{data['name_contains']}」")
        if _num("min_balance") is not None:
            conds.append(f"余额≥{_num('min_balance')}")
        if _num("max_balance") is not None:
            conds.append(f"余额≤{_num('max_balance')}")
        head = f"🏦 你的账户（条件：{'、'.join(conds)}）" if conds else "🏦 你的账户"
        if not accs:
            return {"reply": f"{head}\n没有匹配的账户。"
                    + ("可先运行「我的账户」查看全部。" if conds else "还没有账户，可以说「新建账户 招商银行 HKD」创建。")}
        lines = [f"  - {a['name']} [{a['type_label']}]{'·表外' if a.get('off_book') else ''} {a['balance']:.2f} {a['balance_currency']}"
                 for a in accs]
        return {"reply": head + f"（{len(accs)}个）：\n" + "\n".join(lines)}
    return {"reply": "🤖 记账: 「支出 饮食 50 HKD 支付宝」\n查询: 「最近10笔/本月汇总」\n账户: 「我的账户」「有哪些账户类型」\n汇率: 「USD CNY 最新汇率」\n账本: 「切换账本」「删除账本 <名称>」"}
