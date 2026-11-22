"""Scheduled (recurring) txn rule node — create / list / update / delete.

Currency/ledger rule on create, same defaults as a manual record: an
unstated currency is the TARGET ledger's own (named or active), and only a
user-STATED currency that differs from it opens the cross-ledger menu
(① record across ledgers at each due date's rate / ② pick another ledger).
The pick round reuses the ``switch_ledger`` user_choice marker so a
ledger-name answer deterministically resumes here (it must NOT switch the
user's active ledger — marker reuse, behavior divergence).

Entity-name slots (ledger/account/category) and currency are honored only
when EVIDENCED in the user's raw message: the extractor sees the active
ledger + known entities as context and leaks them into slots uninvited
(observed: 「定时记账 icloud 64 花呗」 created an HKD rule because the
account's currency leaked the slot and the active ledger's name bypassed
the menu). _name_stated/_FREQ_EVIDENCE_RE/_DATE_HINT_RE gate the same class
on the update path, where a leaked slot would silently re-target a rule.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from app.agent.graphs.nodes.txn_flows import (
    _currency_stated,
    _find_ledger,
    _ledger_options,
    _user_ledgers,
)
from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _resolve_account,
    _resolve_category,
    _resolve_ledger,
)
from app.agent.graphs.utils import merge_resume_fields
from app.agent.i18n import LIST_SEP, fold_script, lang_of, tr
from app.agent.state import LedgerGraphState
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.scheduled_txn import ScheduledTxn
from app.services.scheduled_txn import (
    FREQUENCIES,
    compute_next_due,
    local_today,
)
from app.services.suggestions import top_account_options

# fields an update round may change (root-level leaks of the extractor fold
# into updates — see _update). title is excluded from the fold: at the root
# it means WHICH rule ("把房租那条…"), only updates.title means rename.
_UPDATABLE = ("type", "amount", "currency", "frequency", "account",
              "ledger", "category", "start_date", "to_account", "to_amount")

# evidence checkers — a slot the user's own words don't back is a context
# leak, not intent (values are copied verbatim from the message per the
# extractor prompt, so a contains-match on the raw slot text is sound)
_FREQ_EVIDENCE_RE = re.compile(
    r"每天|每日|每周|每月|每季度|每季|每年|每隔|daily|weekly|monthly|quarterly|yearly", re.I)
_DATE_HINT_RE = re.compile(
    r"\d{1,2}\s*[号日]|星期|周[一二三四五六日天]|\d{4}-\d{2}-\d{2}|\d{1,2}月")
_TYPE_HINT_RE = re.compile(
    r"收入|进账|工资|薪水|支出|开销|花费"
    r"|转账|转入|转到|转给|转出|转.?账|自动转|汇到|汇款"
    r"|转[0-9一二三四五六七八九十百千万.]"
    r"|income|salary|expense|transfer")
# slots whose values the extractor can leak from its prompt context (entity
# names, the active ledger, enum members) — everything else (amount, title,
# user_choice markers) has no leak vector
_GATED_FIELDS = ("type", "currency", "frequency", "account",
                 "ledger", "category", "start_date", "to_account")


def _name_stated(raw: str, text: str) -> bool:
    """The entity name the extractor emitted actually appears in the user's
    message (folded contains) — else it was leaked from prompt context."""
    raw = (raw or "").strip()
    return bool(raw) and fold_script(raw) in fold_script(text or "")


def _slot_evidenced(field: str, value, text: str) -> bool:
    """Evidence gate per field kind (entity names / currency / frequency /
    date / type). Literal numerics (amount) and free title need no gate —
    the prompt context carries no values to leak."""
    if field in ("account", "to_account", "ledger", "category"):
        return _name_stated(str(value), text)
    if field == "currency":
        return _currency_stated(str(value).upper(), text)
    if field == "frequency":
        return bool(_FREQ_EVIDENCE_RE.search(text or ""))
    if field == "start_date":
        return bool(_DATE_HINT_RE.search(text or ""))
    if field == "type":
        return bool(_TYPE_HINT_RE.search(text or ""))
    return True


def _evidenced_only(value, field: str, text: str) -> bool:
    return value not in (None, "", {}, []) and _slot_evidenced(field, value, text)


def _strip_unevidenced(data: dict, text: str, parked_in: dict | None = None) -> dict:
    """Parked copy for interrupt returns. A gated slot survives when the
    user evidenced it in THIS message OR it equals a value already parked by
    this flow (those passed evidence in an earlier turn of the conversation
    — consecutive interrupts must not lose them). Anything else is extractor
    prompt-context leak: the runtime parks preliminary_data verbatim, and a
    parked leak would re-enter as "user-stated" on the resume equality path."""
    parked_in = parked_in or {}

    def keep(field: str, value) -> bool:
        if field not in _GATED_FIELDS:
            return True
        if value in (None, "", {}, []):
            return False
        if _slot_evidenced(field, value, text):
            return True
        pv = parked_in.get(field)
        return pv not in (None, "", {}) and str(pv) == str(value)

    out = {k: v for k, v in data.items() if keep(k, v)}
    ups = out.get("updates")
    if isinstance(ups, dict) and ups:
        pin = parked_in.get("updates") if isinstance(parked_in.get("updates"), dict) else {}

        def keep_up(field: str, value) -> bool:
            if field not in _GATED_FIELDS:
                return True
            if _evidenced_only(value, field, text):
                return True
            pv = pin.get(field)
            return pv not in (None, "", {}) and str(pv) == str(value)

        out["updates"] = {k: v for k, v in ups.items() if keep_up(k, v)}
    return out


def _trusted(data: dict, parked: dict, field: str, text: str):
    """The slot's value when evidenced in the user's own words or parked
    from an earlier turn of this flow (interrupt returns park through
    _strip_unevidenced, so parked gated values were user-stated); None when
    a fresh unevidenced slot — that is extractor context leak, not intent."""
    raw = data.get(field)
    if raw in (None, ""):
        return None
    if _slot_evidenced(field, raw, text):
        return raw
    parked_val = parked.get(field)
    if parked_val not in (None, "", {}) and str(parked_val) == str(raw):
        return raw
    return None


def _freq_label(lang: str, freq: str) -> str:
    return tr(lang, f"sched.freq_{freq}")


def _rule_line(lang: str, r: ScheduledTxn, account_name: str, ledger_name: str,
               to_account_name: str | None = None) -> str:
    day_note = ""
    if r.frequency in ("monthly", "quarterly"):
        day_note = tr(lang, "sched.day_of_month", n=r.start_date.day)
    elif r.frequency == "weekly":
        day_note = tr(lang, "sched.day_of_week",
                      wd="一二三四五六日"[r.start_date.weekday()])
    title = f" {r.title}" if r.title else ""
    if r.type == "transfer" and to_account_name:
        account_name = f"{account_name} → {to_account_name}"
    line = tr(lang, "sched.list_line", rid=r.id, freq=_freq_label(lang, r.frequency),
              day_note=day_note, amount=f"{float(r.amount):g}", currency=r.currency,
              title=title, account=account_name, ledger=ledger_name,
              next_due=str(r.next_due), rtype=tr(lang, f"sched.type_{r.type}"))
    if r.last_error:
        line += tr(lang, "sched.skip_note", error=r.last_error)
    return line


def _rules_with_names(db, user_id: int) -> list[tuple[ScheduledTxn, str, str, str | None]]:
    rules = (
        db.query(ScheduledTxn)
        .filter(ScheduledTxn.user_id == user_id)
        .order_by(ScheduledTxn.next_due.asc(), ScheduledTxn.id.asc())
        .all()
    )
    out = []
    for r in rules:
        acc = getattr(r, "account", None)
        led = getattr(r, "ledger", None)
        to_acc = getattr(r, "to_account", None)
        out.append((r, acc.name if acc else "?", led.name if led else "?",
                    to_acc.name if to_acc else None))
    return out


def _parse_amount(raw) -> Decimal | None:
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return val if val.is_finite() and val > 0 else None


def _parse_date(raw) -> date | None:
    try:
        return date.fromisoformat(str(raw)[:10])
    except (ValueError, TypeError):
        return None


def _resolve_target(state: LedgerGraphState, data: dict, lang: str) -> tuple[int | None, dict | None]:
    """#id / parked pick answer / unique title / single-rule fallback.
    Returns (rule_id, None) when resolved, else (None, reply/interrupt)."""
    user_id = state.get("user_id")
    text = fold_script((state.get("text") or "").strip())
    db = _get_session()
    try:
        if data.get("schedule_id"):
            rule = db.query(ScheduledTxn).filter(
                ScheduledTxn.id == int(data["schedule_id"]),
                ScheduledTxn.user_id == user_id,
            ).first()
            if rule is None:
                return None, {"reply": tr(lang, "sched.not_found", ref=data["schedule_id"])}
            return rule.id, None

        # bare #id answer to our pick round (deterministic resume) or a
        # direct reference in a fresh message
        m = re.fullmatch(r"#(\d+)", text)
        if m:
            rule = db.query(ScheduledTxn).filter(
                ScheduledTxn.id == int(m.group(1)), ScheduledTxn.user_id == user_id
            ).first()
            if rule:
                return rule.id, None
            return None, {"reply": tr(lang, "sched.not_found", ref=m.group(1))}

        # bare digit = Nth quick option of the pending pick round
        if data.get("user_choice") == "scheduled_pick" and text.isdigit():
            opts = state.get("pending_options") or []
            idx = int(text) - 1
            if 0 <= idx < len(opts):
                val = str(opts[idx].get("value", "")).lstrip("#")
                rule = db.query(ScheduledTxn).filter(
                    ScheduledTxn.id == int(val), ScheduledTxn.user_id == user_id
                ).first() if val.isdigit() else None
                if rule:
                    return rule.id, None

        title = (data.get("title") or "").strip()
        rules = _rules_with_names(db, user_id)
        if title:
            hits = [r for r, _a, _l, _t in rules if r.title == title]
            if len(hits) == 1:
                return hits[0].id, None
        if len(rules) == 1:
            return rules[0][0].id, None
        if not rules:
            return None, {"reply": tr(lang, "sched.list_empty")}
        lines = "\n".join(
            _rule_line(lang, r, a, l, t) for r, a, l, t in rules[:8]
        )
        return None, {
            "pending_interrupt_reason": tr(lang, "sched.ask_which", lines=lines),
            "interrupt_payload": {"options": [
                {"label": f"#{r.id} {r.title or ''} {float(r.amount):g} {r.currency}",
                 "value": f"#{r.id}"} for r, _a, _l, _t in rules[:8]
            ]},
            "intent": "scheduled_txn",
            "preliminary_data": _strip_unevidenced(
                {**data, "user_choice": "scheduled_pick"},
                state.get("text") or "", state.get("hitl_data")),
        }
    finally:
        db.close()


async def scheduled_txn_node(state: LedgerGraphState) -> dict:
    lang = lang_of(state)
    data = merge_resume_fields(state)
    action = (data.get("action") or "create").strip().lower()

    if action == "list":
        return _list_rules(state, lang)
    if action == "update":
        return _update_rule(state, data, lang)
    if action == "delete":
        return _delete_rule(state, data, lang)
    return _create_rule(state, data, lang)


def _list_rules(state: LedgerGraphState, lang: str) -> dict:
    db = _get_session()
    try:
        rules = _rules_with_names(db, state.get("user_id"))
        if not rules:
            return {"reply": tr(lang, "sched.list_empty")}
        lines = [_rule_line(lang, r, a, l, t) for r, a, l, t in rules]
        return {"reply": tr(lang, "sched.list_header", n=len(lines)) + "\n" + "\n".join(lines)}
    finally:
        db.close()


def _create_rule(state: LedgerGraphState, data: dict, lang: str) -> dict:
    user_id = state.get("user_id")
    user_text = state.get("text") or ""

    amount = _parse_amount(data.get("amount"))
    if amount is None:
        return {
            "pending_interrupt_reason": tr(lang, "sched.ask_amount"),
            "intent": "scheduled_txn",
            "preliminary_data": _strip_unevidenced(data, user_text, state.get("hitl_data")),
        }

    db = _get_session()
    try:
        parked = state.get("hitl_data") or {}

        account = None
        acc_name = (data.get("account") or "").strip()
        # entity-name evidence: an account slot leaked from the extractor's
        # entity context is not intent — fall to the ask-account round
        if acc_name and _name_stated(acc_name, user_text):
            account, acc_reason = _resolve_account(db, acc_name, user_id)
            if account is None:
                return {"reply": _account_clarify_text(db, acc_name, user_id, acc_reason, lang=lang)}
        elif acc_name and parked.get("account"):
            account, acc_reason = _resolve_account(db, parked["account"], user_id)
            if account is None:
                acc_name = parked["account"]
                return {"reply": _account_clarify_text(db, acc_name, user_id, acc_reason, lang=lang)}
        if account is None:
            options = []
            try:
                options = top_account_options(db, user_id, data.get("category"))
            except Exception:
                pass
            return {
                "pending_interrupt_reason": tr(lang, "sched.ask_account"),
                "interrupt_payload": {"options": options},
                "intent": "scheduled_txn",
                "preliminary_data": _strip_unevidenced(data, user_text, state.get("hitl_data")),
            }

        # type first — transfer changes every default below (currency pins
        # to the from-account, no cross-ledger menu, to-account required)
        tx_type = _trusted(data, parked, "type", user_text)
        if tx_type not in ("expense", "income", "transfer"):
            tx_type = "expense"

        if tx_type == "transfer":
            return _create_transfer_tail(state, data, lang, user_text, parked,
                                         amount, account)

        # ── ledger pick — named only when evidenced (the extractor copies
        # the active ledger's name from its prompt context uninvited); else
        # the active ledger, same default as a manual record ──
        ledger = None
        named = (data.get("ledger") or "").strip()
        if named and _name_stated(named, user_text):
            ledger, _reason = _resolve_ledger(_user_ledgers(user_id), named, "")
            if ledger is None:
                return {"reply": tr(lang, "sched.ledger_not_found", name=named)}
        elif named and parked.get("ledger"):
            ledger, _reason = _resolve_ledger(_user_ledgers(user_id), parked["ledger"], "")
        if ledger is None:
            current = state.get("current_ledger_id")
            if not current:
                return {"reply": tr(lang, "txn.no_ledger")}
            ledger = _current_ledger_dict(state)

        # currency: the slot counts when evidenced in the user's words or
        # parked from an earlier turn of this flow; a fresh unevidenced slot
        # is context leak — the ledger's own currency is the default (a
        # manual record's semantics)
        raw_currency = (data.get("currency") or "").strip()
        parked_cur = str(parked.get("currency") or "").strip()
        if raw_currency and (
            _currency_stated(raw_currency.upper(), user_text) or raw_currency == parked_cur
        ):
            currency = raw_currency.upper()
        else:
            currency = (ledger.get("currency") or "").upper()
        if not currency or len(currency) != 3:
            return {"reply": tr(lang, "sched.bad_currency", currency=raw_currency or "？")}
        data["currency"] = currency  # the menu round echoes the effective one

        # a STATED currency that differs from the target ledger opens the
        # cross-ledger menu; an unstated one never can (it IS the ledger's)
        if currency != (ledger.get("currency") or "").upper():
            ledger, interrupt = _ledger_menu_round(state, data, lang, base_ledger=ledger)
            if interrupt is not None:
                return interrupt
            if ledger is None:
                return {"reply": tr(lang, "txn.no_ledger")}
        ledger_currency = (ledger.get("currency") or "").upper()

        # frequency / anchor get the same leak treatment: evidenced in the
        # user's words or parked from an earlier turn, else default
        category_id = None
        cat_note = ""
        cat_name = (data.get("category") or "").strip()
        if cat_name:
            cat = _resolve_category(db, cat_name, user_id)
            if cat is None:
                cat_note = tr(lang, "sched.cat_miss", name=cat_name)
            else:
                category_id = cat.id

        frequency = _trusted(data, parked, "frequency", user_text)
        if frequency not in FREQUENCIES:
            frequency = "monthly"
        start = _parse_date(_trusted(data, parked, "start_date", user_text)) or local_today()

        try:
            next_due = compute_next_due(start, frequency, local_today())
        except ValueError:
            return {"reply": tr(lang, "sched.anchor_too_old")}

        rule = ScheduledTxn(
            user_id=user_id,
            ledger_id=ledger["id"],
            account_id=account.id,
            category_id=category_id,
            type=tx_type,
            title=(data.get("title") or "").strip() or None,
            frequency=frequency,
            amount=amount,
            currency=currency,
            start_date=start,
            next_due=next_due,
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)

        cross = "" if currency == ledger_currency else tr(
            lang, "sched.cross_note", currency=currency, ledger=ledger["name"],
            ledger_currency=ledger_currency)
        reply = tr(
            lang, "sched.created", rid=rule.id, rtype=tr(lang, f"sched.type_{tx_type}"),
            amount=f"{float(amount):g}", currency=currency, account=account.name,
            ledger=ledger["name"], freq=_freq_label(lang, frequency),
            start=str(start), next_due=str(rule.next_due),
        )
        reply += cross + cat_note
        return {"reply": reply}
    finally:
        db.close()


def _create_transfer_tail(state: LedgerGraphState, data: dict, lang: str,
                          user_text: str, parked: dict, amount: Decimal, account) -> dict:
    """Transfer rule creation: currency pins to the FROM-account, the
    cross-currency received amount is a required fixed value (a recurring
    transfer never auto-converts), and the cross-ledger menu never fires —
    a manual transfer has none either."""
    user_id = state.get("user_id")
    db = _get_session()
    try:
        # destination account — same evidence/parked gate as the from-account
        to_name = (data.get("to_account") or "").strip()
        to_account = None
        if to_name and _name_stated(to_name, user_text):
            to_account, reason = _resolve_account(db, to_name, user_id)
            if to_account is None:
                return {"reply": _account_clarify_text(db, to_name, user_id, reason, role="转入", lang=lang)}
        elif to_name and parked.get("to_account"):
            to_account, _r = _resolve_account(db, parked["to_account"], user_id)
        if to_account is None:
            options = []
            try:
                options = top_account_options(db, user_id, data.get("category"))
            except Exception:
                pass
            return {
                "pending_interrupt_reason": tr(lang, "txn.ask_to_account"),
                "interrupt_payload": {"options": options},
                "intent": "scheduled_txn",
                "preliminary_data": _strip_unevidenced(data, user_text, parked),
            }
        if to_account.id == account.id:
            return {"reply": tr(lang, "txn.same_account")}

        # currency: pinned to the from-account; a stated different one is a
        # refusal (same message as the manual transfer flow)
        from_cur = (account.default_currency or "").upper()
        raw_currency = (data.get("currency") or "").strip()
        parked_cur = str(parked.get("currency") or "").strip()
        if raw_currency and (
            _currency_stated(raw_currency.upper(), user_text)
            or raw_currency == parked_cur
        ) and raw_currency.upper() != from_cur:
            return {"reply": tr(lang, "sched.transfer_currency_reject",
                                account=account.name, from_cur=from_cur,
                                cur=raw_currency.upper(), to_account=to_account.name)}
        currency = from_cur

        # ledger: named-or-active only — transfers never open the menu
        ledger = None
        named = (data.get("ledger") or "").strip()
        if named and _name_stated(named, user_text):
            ledger, _reason = _resolve_ledger(_user_ledgers(user_id), named, "")
            if ledger is None:
                return {"reply": tr(lang, "sched.ledger_not_found", name=named)}
        if ledger is None:
            if not state.get("current_ledger_id"):
                return {"reply": tr(lang, "txn.no_ledger")}
            ledger = _current_ledger_dict(state)
        ledger_currency = (ledger.get("currency") or "").upper()

        # to_amount: required iff the destination's currency differs
        dest_cur = (to_account.default_currency or "").upper()
        to_amount = _parse_amount(data.get("to_amount"))
        if dest_cur == currency:
            if to_amount is not None:
                return {"reply": tr(lang, "sched.to_amount_meaningless",
                                    currency=dest_cur)}
            to_currency = None
        else:
            if to_amount is None:
                return {
                    "pending_interrupt_reason": tr(
                        lang, "sched.ask_to_amount",
                        currency=currency, to_currency=dest_cur),
                    "intent": "scheduled_txn",
                    "preliminary_data": _strip_unevidenced(data, user_text, parked),
                }
            to_currency = dest_cur

        frequency = _trusted(data, parked, "frequency", user_text)
        if frequency not in FREQUENCIES:
            frequency = "monthly"
        start = _parse_date(_trusted(data, parked, "start_date", user_text)) or local_today()
        try:
            next_due = compute_next_due(start, frequency, local_today())
        except ValueError:
            return {"reply": tr(lang, "sched.anchor_too_old")}

        rule = ScheduledTxn(
            user_id=user_id,
            ledger_id=ledger["id"],
            account_id=account.id,
            category_id=None,
            type="transfer",
            title=(data.get("title") or "").strip() or None,
            frequency=frequency,
            amount=amount,
            currency=currency,
            start_date=start,
            next_due=next_due,
            to_account_id=to_account.id,
            to_amount=to_amount,
            to_currency=to_currency,
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)

        cross = "" if currency == ledger_currency else tr(
            lang, "sched.cross_note", currency=currency, ledger=ledger["name"],
            ledger_currency=ledger_currency)
        sides = tr(lang, "sched.transfer_sides", amount=f"{float(amount):g}",
                   currency=currency,
                   to_amount=(f"{float(to_amount):g} {to_currency}" if to_amount is not None else ""))
        reply = tr(
            lang, "sched.created", rid=rule.id, rtype=tr(lang, "sched.type_transfer"),
            amount=f"{float(amount):g}", currency=currency,
            account=f"{account.name} → {to_account.name}",
            ledger=ledger["name"], freq=_freq_label(lang, frequency),
            start=str(start), next_due=str(rule.next_due),
        )
        reply += sides + cross
        return {"reply": reply}
    finally:
        db.close()


def _current_ledger_dict(state) -> dict | None:
    lid = state.get("current_ledger_id")
    if not lid:
        return None
    return {"id": lid, "name": state.get("current_ledger_name") or "?",
            "currency": (state.get("current_ledger_currency") or "").upper()}


def _ledger_menu_round(state: LedgerGraphState, data: dict, lang: str,
                       base_ledger: dict | None = None) -> tuple[dict | None, dict | None]:
    """Cross-ledger menu (a STATED currency differs from the target ledger's).
    ``base_ledger`` is the ledger the flow had resolved (named or active);
    option ① records into it. Returns (ledger, None) to proceed, or
    (None, interrupt/reply) to return."""
    asked = state.get("asked_count", 0)
    user_answer = fold_script((state.get("text") or "").strip())
    currency = (data.get("currency") or "").upper()
    base = base_ledger or _current_ledger_dict(state)
    if base is None:
        return None, {"reply": tr(lang, "txn.no_ledger")}
    base_name = base.get("name") or "?"
    base_cur = (base.get("currency") or "").upper()

    if data.get("user_choice") == "switch_ledger":
        # ledger-NAME answer (deterministic resume via the shared marker);
        # records the rule into the target WITHOUT switching the active one
        target = _find_ledger(user_answer, state.get("user_id"))
        if target is None:
            ledgers = _user_ledgers(state.get("user_id"))
            lines = "\n".join(
                tr(lang, "txn.ledger_line", name=l["name"], currency=l["currency"])
                for l in ledgers
            ) or tr(lang, "txn.no_other_ledgers")
            return None, {
                "pending_interrupt_reason": tr(lang, "sched.ask_ledger", lines=lines),
                "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                "intent": "scheduled_txn",
                "preliminary_data": _strip_unevidenced(
                    {**data, "user_choice": "switch_ledger"}, state.get("text") or ""),
                "asked_count": asked + 1,
            }
        return target, None

    if user_answer in ("1", "①"):
        return base, None
    if user_answer in ("2", "②"):
        ledgers = _user_ledgers(state.get("user_id"))
        lines = "\n".join(
            tr(lang, "txn.ledger_line", name=l["name"], currency=l["currency"])
            for l in ledgers
        ) or tr(lang, "txn.no_other_ledgers")
        return None, {
            "pending_interrupt_reason": tr(lang, "sched.ask_ledger", lines=lines),
            "interrupt_payload": {"options": _ledger_options(state, ledgers)},
            "intent": "scheduled_txn",
            "preliminary_data": _strip_unevidenced(
                {**data, "user_choice": "switch_ledger"},
                state.get("text") or "", state.get("hitl_data")),
            "asked_count": asked + 1,
        }
    if asked >= 1 and user_answer:
        # prose on the menu round: a resolvable ledger name counts as the
        # answer (「用日元那本」), anything else re-shows the menu
        target = _find_ledger(user_answer, state.get("user_id"))
        if target is not None:
            return target, None
    return None, {
        "pending_interrupt_reason": tr(
            lang, "sched.mismatch_menu",
            currency=currency, ledger=base_name, ledger_currency=base_cur,
        ),
        "interrupt_payload": {"options": [
            {"label": tr(lang, "sched.opt_cross"), "value": "1"},
            {"label": tr(lang, "sched.opt_switch"), "value": "2"},
        ]},
        "intent": "scheduled_txn",
        "preliminary_data": _strip_unevidenced(data, state.get("text") or "", state.get("hitl_data")),
        "asked_count": asked + 1,
    }


def _apply_updates(state: LedgerGraphState, db, rule: ScheduledTxn, updates: dict, lang: str) -> tuple[str, dict | None]:
    """Mutate rule fields from user-named updates; returns (summary, error).
    Context-derived slots (entity names / currency / frequency / anchor /
    type) are applied only when evidenced in the user's words or parked
    from the original update message — a leaked slot must not silently
    re-target an existing rule."""
    user_id = state.get("user_id")
    user_text = state.get("text") or ""
    parked_updates = (state.get("hitl_data") or {}).get("updates") or {}
    applied: list[str] = []
    for field, value in updates.items():
        if field in _GATED_FIELDS:
            pv = parked_updates.get(field)
            if not _slot_evidenced(field, value, user_text) and not (
                pv not in (None, "", {}) and str(pv) == str(value)
            ):
                continue
        applied.append(field)
        if field == "amount":
            amt = _parse_amount(value)
            if amt is None:
                return "", {"reply": tr(lang, "sched.bad_amount", value=value)}
            rule.amount = amt
        elif field == "currency":
            cur = str(value).strip().upper()
            if len(cur) != 3 or not cur.isalpha():
                return "", {"reply": tr(lang, "sched.bad_currency", currency=value)}
            rule.currency = cur
        elif field == "frequency":
            if value not in FREQUENCIES:
                return "", {"reply": tr(lang, "sched.bad_frequency", value=value,
                                        options=LIST_SEP[lang].join(FREQUENCIES))}
            rule.frequency = value
        elif field == "type":
            if value not in ("expense", "income", "transfer"):
                return "", {"reply": tr(lang, "sched.bad_type", value=value)}
            rule.type = value
        elif field == "title":
            rule.title = (str(value).strip() or None) if value is not None else None
        elif field == "start_date":
            d = _parse_date(value)
            if d is None:
                return "", {"reply": tr(lang, "sched.bad_date", value=value)}
            rule.start_date = d
        elif field == "account":
            account, reason = _resolve_account(db, str(value), user_id)
            if account is None:
                return "", {"reply": _account_clarify_text(db, str(value), user_id, reason, lang=lang)}
            rule.account_id = account.id
        elif field == "to_account":
            if value in (None, ""):
                rule.to_account_id = None
            else:
                to_account, reason = _resolve_account(db, str(value), user_id)
                if to_account is None:
                    return "", {"reply": _account_clarify_text(db, str(value), user_id, reason, role="转入", lang=lang)}
                rule.to_account_id = to_account.id
        elif field == "to_amount":
            if value in (None, ""):
                rule.to_amount = None
            else:
                to_amt = _parse_amount(value)
                if to_amt is None:
                    return "", {"reply": tr(lang, "sched.bad_amount", value=value)}
                rule.to_amount = to_amt
        elif field == "ledger":
            ledger, _r = _resolve_ledger(_user_ledgers(user_id), str(value), "")
            if ledger is None:
                return "", {"reply": tr(lang, "sched.ledger_not_found", name=value)}
            rule.ledger_id = ledger["id"]
        elif field == "category":
            if value in (None, ""):
                rule.category_id = None
            else:
                cat = _resolve_category(db, str(value), user_id)
                if cat is None:
                    return "", {"reply": tr(lang, "sched.cat_miss", name=value)}
                rule.category_id = cat.id
        # unknown fields are ignored — extractor noise, not user intent
    # transfer shape revalidation on the effective state (mirror of REST)
    if rule.type == "transfer":
        if "currency" in applied:
            return "", {"reply": tr(lang, "sched.transfer_currency_follows_account")}
        if rule.to_account_id is None:
            return "", {"reply": tr(lang, "sched.to_account_required")}
        if rule.to_account_id == rule.account_id:
            return "", {"reply": tr(lang, "txn.same_account")}
        acc = db.query(Account).filter(Account.id == rule.account_id).first()
        to_acc = db.query(Account).filter(Account.id == rule.to_account_id).first()
        from_cur = (acc.default_currency if acc else "") or ""
        dest_cur = (to_acc.default_currency if to_acc else "") or ""
        if from_cur.upper() != rule.currency.upper():
            return "", {"reply": tr(lang, "sched.transfer_currency_reject",
                                    account=acc.name if acc else "?", from_cur=from_cur.upper(),
                                    cur=rule.currency, to_account=to_acc.name if to_acc else "?")}
        if dest_cur.upper() != from_cur.upper():
            if rule.to_amount is None:
                return "", {"reply": tr(lang, "sched.to_amount_required")}
            # re-snapshot ONLY on a destination change — an unrelated edit on
            # a drifted rule must not silently relabel the fixed amount's
            # currency (the drift surfaces as a structural skip at fire time)
            if "to_account" in applied:
                rule.to_currency = dest_cur.upper()
        else:
            if rule.to_amount is not None:
                return "", {"reply": tr(lang, "sched.to_amount_meaningless", currency=dest_cur.upper())}
            rule.to_currency = None
    else:
        rule.to_account_id = None
        rule.to_amount = None
        rule.to_currency = None
    recompute = {"frequency", "start_date"} & set(applied)
    if recompute:
        try:
            rule.next_due = compute_next_due(rule.start_date, rule.frequency, local_today())
        except ValueError:
            return "", {"reply": tr(lang, "sched.anchor_too_old")}
    rule.last_error = None  # any successful edit clears the skip notice
    return tr(lang, "sched.update_summary",
              amount=f"{float(rule.amount):g}", currency=rule.currency,
              freq=_freq_label(lang, rule.frequency), start=str(rule.start_date),
              next_due=str(rule.next_due)), None


def _update_rule(state: LedgerGraphState, data: dict, lang: str) -> dict:
    updates = data.get("updates") or {}
    if not isinstance(updates, dict):
        updates = {}
    # extractor shape tolerance: an update round that leaked its target
    # fields to the root still applies them (updates empty → fold root in)
    if not any(v not in (None, "", {}, []) for v in updates.values()):
        updates = {f: data[f] for f in _UPDATABLE if data.get(f) not in (None, "", {}, [])}
    if not updates:
        return {
            "pending_interrupt_reason": tr(lang, "sched.ask_field"),
            "intent": "scheduled_txn",
            "preliminary_data": _strip_unevidenced(data, state.get("text") or "", state.get("hitl_data")),
        }

    rule_id, early = _resolve_target(state, data, lang)
    if early is not None:
        return early

    db = _get_session()
    try:
        rule = db.get(ScheduledTxn, rule_id)
        summary, err = _apply_updates(state, db, rule, updates, lang)
        if err is not None:
            db.rollback()
            return err
        db.commit()
        db.refresh(rule)
        return {"reply": tr(lang, "sched.updated", rid=rule.id) + summary}
    finally:
        db.close()


def _delete_rule(state: LedgerGraphState, data: dict, lang: str) -> dict:
    rule_id, early = _resolve_target(state, data, lang)
    if early is not None:
        return early
    db = _get_session()
    try:
        rid = rule_id
        db.delete(db.get(ScheduledTxn, rid))
        db.commit()
        return {"reply": tr(lang, "sched.deleted", rid=rid)}
    finally:
        db.close()
