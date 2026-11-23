"""HITL sub-state-machines of the record intent — currency mismatch,
cross-currency transfer sides, refund resolve/confirm + AA lump split +
over-repayment surplus, proxy repayment resolve/confirm/lump-settlement —
plus the ledger-switch and currency-evidence helpers they share. The
handler nodes (transactions.py) drive these flows; each flow returns a
node-return dict (an interrupt or abort) or None when the caller may
proceed."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException

from app.agent.graphs.extractors import resolve_ref_date
from app.agent.graphs.utils import _parse_txn_date
from app.agent.i18n import fold_script, lang_of, tr
from app.agent.state import LedgerGraphState
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.services.exchange_rate import get_rate
from app.services.proxy import (
    plan_proxy_settlement,
    proxy_repayment_totals,
    resolve_proxy_original,
    search_proxy_candidates,
    unsettled_advances,
)
from app.services.refunds import (
    AA_SURPLUS_TITLE,
    check_refund_cap,
    plan_refund_split,
    refund_legs,
    resolve_refund_original,
    search_refund_candidates,
)

# EN side attribution words for the cross-currency transfer menu (pin 4) —
# word-boundary anchored: a bare substring "in" would match "continue" etc.
_EN_EXPENSE_RE = re.compile(r"\b(?:expense|spent|debit|outgoing|paid\s+from)\b", re.IGNORECASE)
_EN_INCOME_RE = re.compile(r"\b(?:income|received|incoming|credit|deposit)\b", re.IGNORECASE)


def _user_ledgers(uid) -> list[dict]:
    if uid is None:
        return []
    db = _get_session()
    try:
        return [
            {"id": l.id, "name": l.name, "currency": l.currency}
            for l in db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
        ]
    finally:
        db.close()


def _find_ledger(name: str, uid) -> dict | None:
    name = (name or "").strip()
    if not name:
        return None
    for l in _user_ledgers(uid):
        if name == l["name"] or name in l["name"] or l["name"] in name:
            return l
    return None


def _switch_active_ledger(uid, target: dict) -> None:
    if uid is None:
        return
    db = _get_session()
    try:
        u = db.get(User, uid)
        if u is not None:
            u.last_ledger_id = target["id"]
            db.commit()
    finally:
        db.close()


def _ledger_options(state: LedgerGraphState, ledgers: list[dict]) -> list[dict]:
    """Ledger quick options (the current one excluded — switching to it is
    what triggered the question)."""
    lang = lang_of(state)
    return [
        {"label": tr(lang, "txn.ledger_opt_label", name=l["name"], currency=l["currency"]),
         "value": l["name"]}
        for l in ledgers
        if l["id"] != state.get("current_ledger_id")
    ]


# User-facing currency names — mirrors the extractor's alias rule. A bare 元
# only counts as CNY when not part of another currency's name (美元/港元/…).
_CURRENCY_EVIDENCE = {
    "CNY": ("cny", "rmb", "人民币", "块钱", "块", "¥", "￥"),
    "HKD": ("hkd", "港币", "港纸", "港元", "hk$"),
    "TWD": ("twd", "台币", "新台币", "nt$"),
    "JPY": ("jpy", "日元", "円"),
    "USD": ("usd", "美元", "美金", "us$"),
    "EUR": ("eur", "欧元", "€"),
    "GBP": ("gbp", "英镑", "£"),
    "KRW": ("krw", "韩元", "韩币"),
    "SGD": ("sgd", "新币", "新加坡元"),
    "MOP": ("mop", "葡币", "澳门元"),
    "AUD": ("aud", "澳元", "澳币"),
    "CAD": ("cad", "加元", "加币"),
    "CHF": ("chf", "瑞郎", "瑞士法郎"),
}
_CNY_YUAN_RE = re.compile(r"(?<![美港日欧英加澳韩新澳台葡])元")

# transfer-side HITL rounds — shared by the node's side-round guard and the
# mismatch flow's defer rule
_SIDE_FLOW_MARKERS = ("transfer_side", "transfer_fill_to", "transfer_fill_from")

_BASE_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
# thousands separators between digits (1,234 / 1 234 — a 3-digit tail) fold
# away; a leftover comma before 1-2 trailing digits is a decimal comma
_THOUSANDS_RE = re.compile(r"(?<=\d)[,\s\u00a0](?=\d{3}(?:\.\d+)?(?!\d))")
_DECIMAL_COMMA_RE = re.compile(r"(?<=\d),(?=\d{1,2}(?!\d))")


def _parse_base_amount(text: str) -> Decimal | None:
    """The ledger-currency amount typed as an answer to the mismatch ④
    round: the whole text or its first number (tolerates thousands
    separators, a decimal comma, and a currency suffix like 92人民币),
    finite and positive; None when nothing parses."""
    t = (text or "").strip()
    t = _THOUSANDS_RE.sub("", t).replace("，", "")
    t = _DECIMAL_COMMA_RE.sub(".", t)
    candidates = [t]
    m = _BASE_NUM_RE.search(t)
    if m is not None:
        candidates.append(m.group())
    for cand in candidates:
        if not cand:
            continue
        try:
            val = Decimal(cand)
        except InvalidOperation:
            continue
        if val.is_finite() and val > 0:
            return val
    return None


def _base_amount_round(data: dict, currency: str) -> dict:
    """Preliminary data for a mismatch ④ round: park the original
    amount/currency under stash keys — the bare-number answer would
    otherwise overwrite them via the record extractor's resume merge."""
    return {
        **data, "amount": None, "orig_amount": str(data.get("amount")),
        "orig_currency": currency, "user_choice": "user_base",
    }


def _currency_stated(code: str, text: str) -> bool:
    """The record extractor inherits currency from conversation history and
    ledger context despite its own rule — a currency only counts as
    user-stated when its code or a name for it appears in the user's own
    message."""
    t = text.lower()
    if code.lower() in t:
        return True
    if any(tok in t for tok in _CURRENCY_EVIDENCE.get(code.upper(), ())):
        return True
    return code.upper() == "CNY" and _CNY_YUAN_RE.search(text) is not None


def _currency_mismatch_flow(
    state: LedgerGraphState, data: dict, currency: str, ledger_currency: str,
) -> tuple[dict | None, str]:
    """HITL menu when the record's currency differs from the active
    ledger's: ① keep the currency + manual rate / ② live-rate confirm /
    ③ switch ledger / ④ user-typed base (ledger-currency) amount.

    Returns (result, ledger_currency): result is a node-return dict when the
    flow asks, cancels, or cannot fetch a rate, else None — record proceeds
    with the (possibly switched) ledger currency. Mutates data in place
    (ledger_id, exchange_rate, foreign_currency, foreign_currency_rate).
    """
    # Objective comparison only — never trust a classifier flag here: a
    # resume round used to skip this block and record straight into the
    # current ledger.
    lang = lang_of(state)
    # Transfers defer on their first round: the side/amount questions settle
    # what the currency even is; ledger conversion runs at live rate (≈).
    defer_to_side_ask = (data.get("type") or "expense") == "transfer" and (
        data.get("user_choice") in _SIDE_FLOW_MARKERS
        or state.get("asked_count", 0) == 0
    )
    if currency.upper() != ledger_currency and not defer_to_side_ask:
        asked = state.get("asked_count", 0)
        if asked == 0:
            # First ask: want to switch or keep?
            return {
                "pending_interrupt_reason": tr(
                    lang, "mismatch.menu",
                    ledger_currency=ledger_currency, currency=currency,
                ),
                "interrupt_payload": {"options": [
                    {"label": tr(lang, "mismatch.opt_keep", currency=currency), "value": "1"},
                    {"label": tr(lang, "mismatch.opt_rate"), "value": "2"},
                    {"label": tr(lang, "mismatch.opt_switch"), "value": "3"},
                    {"label": tr(lang, "mismatch.opt_base", ledger_currency=ledger_currency), "value": "4"},
                ]},
                "intent": "record_transaction",
                "preliminary_data": data,
                "asked_count": 1,
            }, ledger_currency
        # Resume rounds. Branch on user_choice — NOT on asked parity: the
        # runtime bumps asked_count +1 when saving each pending question, so
        # an "asked == 1" menu round comes back as 2 and used to fall through
        # the rate-confirm block straight into recording.
        user_answer = state.get("text", "").strip()
        if data.get("user_choice") == "switch_ledger":
            target = _find_ledger(user_answer, state.get("user_id"))
            if target is None:
                ledgers = _user_ledgers(state.get("user_id"))
                lines = "\n".join(
                    tr(lang, "txn.ledger_line", name=l["name"], currency=l["currency"])
                    for l in ledgers
                )
                return {
                    "pending_interrupt_reason": tr(
                        lang, "mismatch.ledger_not_found",
                        user_answer=user_answer, lines=lines,
                    ),
                    "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                    "intent": "record_transaction",
                    "preliminary_data": data,
                    "asked_count": 2,
                }, ledger_currency
            _switch_active_ledger(state.get("user_id"), target)
            # record into the target ledger from here on
            ledger_currency = target["currency"]
            data["ledger_id"] = target["id"]
        elif data.get("user_choice") == "user_rate":
            try:
                rate = float(user_answer)
                data["exchange_rate"] = rate
                data["foreign_currency"] = currency
                data["foreign_currency_rate"] = rate
            except ValueError:
                return {"pending_interrupt_reason": tr(lang, "mismatch.rate_invalid"), "intent": "record_transaction", "preliminary_data": data, "asked_count": 2}, ledger_currency
        elif data.get("user_choice") == "user_base":
            base = _parse_base_amount(user_answer)
            if base is None:
                return {
                    "pending_interrupt_reason": tr(lang, "mismatch.base_invalid"),
                    "intent": "record_transaction",
                    "preliminary_data": _base_amount_round(data, currency),
                    "asked_count": 2,
                }, ledger_currency
            # the exact base lands on the record; the rate is derived from it
            data["user_base_amount"] = str(base)
        elif data.get("user_choice") == "agent_rate":
            if fold_script(user_answer).lower() not in ("yes", "y", "是", "确认", "ok", "confirm"):
                return {"reply": tr(lang, "mismatch.cancelled")}, ledger_currency
        else:
            # menu-answer round (no user_choice yet)
            if user_answer in ("1", "①"):
                return {
                    "pending_interrupt_reason": tr(
                        lang, "mismatch.ask_rate",
                        currency=currency, ledger_currency=ledger_currency,
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "user_rate"},
                    "asked_count": 2,
                }, ledger_currency
            elif user_answer in ("2", "②"):
                # a backdated record converts at the rate of the day it
                # happened, not today's. Pre-tz date part: near-midnight
                # receipt times may quote the adjacent day's reference.
                raw_dt = _parse_txn_date(data.get("date"))
                on_date = (
                    raw_dt.date().isoformat()
                    if raw_dt is not None and raw_dt.date() < datetime.utcnow().date()
                    else None
                )
                rate = get_rate(currency, ledger_currency, on_date)
                if rate is None and on_date:
                    # historical miss (non-ECB pair) — quote today's, disclosed,
                    # instead of dead-ending the flow with no way forward
                    rate = get_rate(currency, ledger_currency)
                    if rate is not None:
                        return {
                            "pending_interrupt_reason": tr(
                                lang, "mismatch.rate_confirm_today",
                                on_date=on_date, currency=currency,
                                ledger_currency=ledger_currency, rate=rate,
                            ),
                            "interrupt_payload": {"options": [
                                {"label": tr(lang, "mismatch.opt_confirm"), "value": "yes"},
                                {"label": tr(lang, "mismatch.opt_cancel"), "value": "no"},
                            ]},
                            "intent": "record_transaction",
                            "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                            "asked_count": 2,
                        }, ledger_currency
                if rate is None:
                    return {"reply": tr(lang, "mismatch.rate_unavailable", currency=currency, ledger_currency=ledger_currency), "intent": "record_transaction"}, ledger_currency
                return {
                    "pending_interrupt_reason": tr(
                        lang, "mismatch.rate_confirm",
                        currency=currency, ledger_currency=ledger_currency, rate=rate,
                    ),
                    "interrupt_payload": {"options": [
                        {"label": tr(lang, "mismatch.opt_confirm"), "value": "yes"},
                        {"label": tr(lang, "mismatch.opt_cancel"), "value": "no"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                    "asked_count": 2,
                }, ledger_currency
            elif user_answer in ("3", "③"):
                ledgers = _user_ledgers(state.get("user_id"))
                lines = "\n".join(
                    tr(lang, "txn.ledger_line", name=l["name"], currency=l["currency"])
                    for l in ledgers
                ) or tr(lang, "txn.no_other_ledgers")
                return {
                    "pending_interrupt_reason": tr(lang, "mismatch.ask_ledger", lines=lines),
                    "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "switch_ledger"},
                    "asked_count": 2,
                }, ledger_currency
            elif user_answer in ("4", "④"):
                return {
                    "pending_interrupt_reason": tr(
                        lang, "mismatch.ask_base",
                        amount=data.get("amount"), currency=currency,
                        ledger_currency=ledger_currency,
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": _base_amount_round(data, currency),
                    "asked_count": 2,
                }, ledger_currency
            elif data.get("exchange_rate") is None:
                # unrecognized answer with no new info — re-ask the menu
                # instead of silently recording
                return {
                    "pending_interrupt_reason": tr(lang, "mismatch.menu_reask", currency=currency),
                    "interrupt_payload": {"options": [
                        {"label": tr(lang, "mismatch.opt_keep", currency=currency), "value": "1"},
                        {"label": tr(lang, "mismatch.opt_rate"), "value": "2"},
                        {"label": tr(lang, "mismatch.opt_switch"), "value": "3"},
                        {"label": tr(lang, "mismatch.opt_base", ledger_currency=ledger_currency), "value": "4"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": data,
                    "asked_count": 2,
                }, ledger_currency
    return None, ledger_currency


def _transfer_sides_flow(
    state: LedgerGraphState,
    data: dict,
    account: Account,
    to_account: Account,
    amt: Decimal,
    cur: str,
    from_cur: str,
    dest_cur: str,
    stated_currency: bool,
) -> tuple[dict | None, Decimal, str]:
    """Cross-currency transfer: both sides are mandatory — with a single
    amount, ask which side it is, then the other (never auto-convert). Owns
    the transfer_side / transfer_fill_to / transfer_fill_from rounds, the
    single-amount side attribution, and the from-currency rejection (which
    must run after the fill rounds — they relabel a destination-currency
    answer to the from-account's own, so an earlier check would mis-reject).

    Returns (result, amt, cur): result is a node-return dict (an HITL ask or
    the from-currency rejection) when the flow cannot proceed, else None —
    the sides are settled and the caller records with the returned amt/cur.
    Mutates data in place (amount / to_amount / side-stash keys / currency).
    """
    lang = lang_of(state)
    user_answer = (state.get("text") or "").strip()
    if dest_cur != from_cur:
        # Both sides of a cross-currency transfer are mandatory: with
        # one amount, ask which side it is, then the other amount.
        if data.get("user_choice") == "transfer_fill_to":
            # the answer is the received amount; out_amount protects
            # the known outgoing side from extraction overwrite
            answer = data.get("to_amount") if data.get("to_amount") is not None else data.get("amount")
            try:
                parsed = Decimal(str(answer))
                filled = parsed.is_finite() and parsed > 0
            except Exception:
                filled = False
            data["amount"] = data.pop("out_amount")
            if filled:
                data["to_amount"] = str(parsed)
            amt = Decimal(str(data["amount"]))  # the restored outgoing side
        elif data.get("user_choice") == "transfer_fill_from":
            try:
                parsed = Decimal(str(data.get("amount")))
                filled = parsed.is_finite() and parsed > 0
            except Exception:
                filled = False
            data["to_amount"] = data.pop("in_amount")
            if not filled:
                data["amount"] = None  # garbage answer — re-ask below
        elif (
            data.get("to_amount") is None
            and stated_currency
            and cur == dest_cur
        ):
            # single amount named in the destination currency = the
            # received side; the outgoing one becomes the unknown
            data["to_amount"] = str(amt)
            data["amount"] = None
        if data.get("user_choice") in ("transfer_fill_to", "transfer_fill_from"):
            # the sides are settled by the accounts — an evidenced
            # currency riding on the answer is noise
            data["currency"] = cur = from_cur
        elif stated_currency and cur == dest_cur and data.get("amount") in (None, "", 0):
            data["currency"] = cur = from_cur
    # A transfer leaves the from-account in its own currency — any
    # other stated currency corrupts the from-side balance.
    if cur != from_cur:
        return {"reply": tr(
            lang, "side.from_currency_reject",
            account=account.name, from_cur=from_cur, cur=cur,
            to_account=to_account.name,
        )}, amt, cur
    if dest_cur != from_cur:
        folded_answer = fold_script(user_answer)
        if (
            data.get("to_amount") is None
            and data.get("amount") not in (None, "", 0)
            and not stated_currency
            and data.get("user_choice") in (None, "transfer_side")
        ):
            menu = tr(
                lang, "side.menu",
                amount=amt, from_cur=from_cur, dest_cur=dest_cur,
                account=account.name, to_account=to_account.name,
            )
            asked = state.get("asked_count", 0)
            if asked == 0:
                return {
                    "pending_interrupt_reason": menu,
                    "interrupt_payload": {"options": [
                        {"label": tr(lang, "side.opt_expense", amount=amt, from_cur=from_cur), "value": "1"},
                        {"label": tr(lang, "side.opt_income", amount=amt, dest_cur=dest_cur), "value": "2"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "user_choice": "transfer_side",
                        "amount": None, "side_amount": str(amt),
                    },
                    "asked_count": 1,
                }, amt, cur
            if (user_answer in ("1", "①") or "支出" in folded_answer
                    or "转出" in folded_answer or _EN_EXPENSE_RE.search(user_answer)):
                return {
                    "pending_interrupt_reason": tr(
                        lang, "side.ask_to_amount",
                        amount=amt, from_cur=from_cur, account=account.name, dest_cur=dest_cur,
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "currency": from_cur, "amount": None,
                        "out_amount": str(amt), "user_choice": "transfer_fill_to",
                    },
                    "asked_count": 2,
                }, amt, cur
            if (user_answer in ("2", "②") or "收入" in folded_answer
                    or "到账" in folded_answer or _EN_INCOME_RE.search(user_answer)):
                return {
                    "pending_interrupt_reason": tr(
                        lang, "side.ask_from_amount",
                        amount=amt, dest_cur=dest_cur, to_account=to_account.name, from_cur=from_cur,
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "currency": from_cur, "amount": None,
                        "in_amount": str(amt), "user_choice": "transfer_fill_from",
                    },
                    "asked_count": 2,
                }, amt, cur
            return {
                "pending_interrupt_reason": tr(lang, "side.reask", menu=menu),
                "interrupt_payload": {"options": [
                    {"label": tr(lang, "side.opt_expense", amount=amt, from_cur=from_cur), "value": "1"},
                    {"label": tr(lang, "side.opt_income", amount=amt, dest_cur=dest_cur), "value": "2"},
                ]},
                "intent": "record_transaction",
                "preliminary_data": {
                    **data, "user_choice": "transfer_side",
                    "amount": None, "side_amount": str(amt),
                },
                "asked_count": 2,
            }, amt, cur
        if data.get("to_amount") is None and data.get("amount") not in (None, "", 0):
            known_out = data.get("amount")
            return {
                "pending_interrupt_reason": tr(
                    lang, "side.ask_to_amount",
                    amount=known_out, from_cur=from_cur, account=account.name, dest_cur=dest_cur,
                ),
                "intent": "record_transaction",
                "preliminary_data": {
                    **data, "currency": from_cur, "amount": None,
                    "out_amount": str(known_out), "user_choice": "transfer_fill_to",
                },
                "asked_count": 1,
            }, amt, cur
        if data.get("amount") in (None, "", 0) and data.get("to_amount") is not None:
            raw_in = data.get("to_amount")
            return {
                "pending_interrupt_reason": tr(
                    lang, "side.ask_from_amount",
                    amount=raw_in, dest_cur=dest_cur, to_account=to_account.name, from_cur=from_cur,
                ),
                "intent": "record_transaction",
                "preliminary_data": {
                    **data, "currency": from_cur, "amount": None,
                    "in_amount": str(raw_in), "to_amount": None,
                    "user_choice": "transfer_fill_from",
                },
                "asked_count": 1,
            }, amt, cur
    return None, amt, cur


# refund confirm/pick answers — exact matches only, Chinese-first usage
_REFUND_YES = {"y", "yes", "是", "对", "对的", "确认", "好", "ok", "嗯", "冲减"}
_REFUND_NO = {"n", "no", "不", "不是", "取消", "算了", "错的"}

# whole-message shape words meaning "one transfer covering several" — shared
# by the AA refund lump split and the proxy lump settlement; only consulted
# inside a live refund/proxy_in flow, never on a fresh expense
_SETTLE_WORDS_RE = re.compile(
    r"几笔|那几笔|(?:[一两二三四五六七八九\d]+\s*笔)|一起|一次性|全都|都转|全部")


def _refund_option(tx: Transaction) -> dict:
    label = [f"#{tx.id}", tx.txn_date.strftime("%m-%d")]
    if tx.title or tx.merchant:
        label.append(tx.title or tx.merchant)
    label.append(f"{tx.original_amount:g} {tx.currency}")
    return {"label": " · ".join(label), "value": f"#{tx.id}"}


def _search_refund_hits(
    db, state: LedgerGraphState, data: dict, text: str, *, dated: bool = True,
) -> list[Transaction]:
    """Candidate search behind every refund round: the single-pair resolve
    (dated) and the lump target-set ask + its description answer
    (``dated=False`` — one day cannot describe 哪几笔, and a first-date-only
    window would hide the other targets). A day named in the ref
    (「8月15号100块那笔」) narrows the first pass to ±2 days — AA_REPAY §3.5;
    an undated or misdated ref stays on the undated path via the search's
    zero-hit fallback."""
    return search_refund_candidates(
        db, state.get("user_id"),
        data.get("ledger_id") or state.get("current_ledger_id"),
        (text or "").strip(),
        Decimal(str(data.get("amount") or 0)),
        (data.get("currency") or "").upper() or None,
        ref_date=resolve_ref_date(text or "", date.today(), data.get("amount")) if dated else None,
    )


def _refund_over_math(db, original: Transaction, amt: float, refund_cur: str):
    """(leg, over, remaining_base, approx) in the ARRIVAL rail when the
    arrival outruns the un-refunded cap, else None. Dimension rule =
    check_refund_cap: every leg (history + this one) in the original's
    currency → compare in that currency; anything cross-currency → the
    ledger base at the live rate (rate unavailable → no detection; the
    execute's cap check still stands)."""
    sum_orig, sum_base, all_same = refund_legs(db, original)
    orig_cur = (original.currency or "").upper()
    if all_same and refund_cur == orig_cur:
        remaining = float(original.original_amount) - float(sum_orig)
        if amt <= remaining:
            return None
        return (remaining, amt - remaining,
                float(original.base_amount) - float(sum_base), False)
    base_cur = (original.base_currency or "").upper()
    rate = None
    amt_base = amt
    if refund_cur and base_cur and refund_cur != base_cur:
        fetched = get_rate(refund_cur, base_cur)
        if fetched is None:
            return None
        rate = float(fetched)
        amt_base = amt * rate
    remaining_base = float(original.base_amount) - float(sum_base)
    if amt_base <= remaining_base:
        return None
    leg = remaining_base if rate is None else remaining_base / rate
    return (leg, amt - leg, remaining_base, rate is not None)


def _refund_confirm_interrupt(db, data: dict, original: Transaction, lang: str) -> dict:
    """One yes/no round showing the net effect before anything is written.
    Same-currency refunds net in the ORIGINAL's currency (rate-independent);
    a cross-currency refund previews against the original converted at the
    live rate (≈). An over-refunding arrival turns the round into the §3.4
    surplus ask (① income / ② wrong amount / ③ covers several) — the old
    path warned "will be rejected" and let the execute's 422 bounce it."""
    # an unstated currency means the money returns on the same rail: default
    # to the original's currency BEFORE previewing — otherwise the preview
    # nets one denomination while the record books another (ledger default)
    if not (data.get("currency") or "").strip():
        data["currency"] = original.currency
    amt = float(data.get("amount") or 0)
    refund_cur = (data.get("currency") or "").upper()
    orig_cur = (original.currency or "").upper() or (refund_cur or "")
    sum_orig, _sum_base, all_same = refund_legs(db, original)
    label = original.title or original.merchant or tr(lang, "txn.orig_expense_label")
    header = (
        f"#{original.id} {original.txn_date:%Y-%m-%d} {label} "
        f"{original.original_amount:g} {original.currency}"
    )
    over = None
    if all_same and refund_cur == orig_cur:
        net = float(original.original_amount) - float(sum_orig) - amt
        detail = tr(
            lang, "refund.detail_same",
            amount=f"{amt:g}", currency=refund_cur, net=f"{net:g}", orig_currency=orig_cur,
        )
        if net < 0:
            detail += tr(lang, "refund.detail_over")
            over = _refund_over_math(db, original, amt, refund_cur)
    else:
        # cross-currency: compare in the ORIGINAL's currency at the live rate
        amt_cmp, approx = amt, False
        if refund_cur and refund_cur != orig_cur:
            fetched = get_rate(refund_cur, orig_cur)
            if fetched is not None:
                amt_cmp, approx = amt * float(fetched), True
            else:
                amt_cmp = None
        if amt_cmp is not None:
            net = float(original.original_amount) - float(sum_orig) - amt_cmp
            detail = tr(
                lang, "refund.detail_cross",
                amount=f"{amt:g}", currency=refund_cur,
                approx="≈ " if approx else "", net=f"{net:g}", orig_currency=orig_cur,
            )
            if net < 0:
                # net<0 detection the cross branch used to lack (AA_REPAY §3.2)
                detail += tr(lang, "refund.detail_over")
                over = _refund_over_math(db, original, amt, refund_cur)
        else:
            detail = tr(lang, "refund.detail_no_rate", amount=f"{amt:g}", currency=refund_cur)
    if over is not None:
        # §3.4 single-flow surplus ask: the capped leg + over amount park as
        # a 1-row plan (① → MAIN execute, ② re-ask amount, ③ lump target ask)
        leg, over_amt, remaining_base, over_approx = over
        row = {
            "tx_id": original.id, "label": label,
            "date": original.txn_date.strftime("%Y-%m-%d"),
            "amount": f"{leg:g}", "currency": refund_cur or orig_cur,
            "amount_base": f"{remaining_base:g}",
            "net_base": "0", "net_cur": (original.base_currency or "").upper(),
        }
        return {
            "pending_interrupt_reason": tr(
                lang, "refund.confirm_ask", header=header, detail=detail,
            ) + tr(
                lang, "refund.surplus_ask",
                approx="≈ " if over_approx else "",
                amount=f"{over_amt:g}", currency=refund_cur or orig_cur,
            ),
            "interrupt_payload": {"options": [
                {"label": tr(lang, "refund.surplus_income_opt"), "value": "1"},
                {"label": tr(lang, "refund.surplus_wrong_amt_opt"), "value": "2"},
                {"label": tr(lang, "refund.surplus_multi_opt"), "value": "3"},
            ]},
            "intent": "record_transaction",
            "preliminary_data": {
                **data,
                "user_choice": "refund_surplus",
                "refund_target_id": original.id,
                # same-currency legs inherit the original's booking rate —
                # the mismatch flow is skipped for them (see record node)
                "refund_target_currency": original.currency,
                "refund_target_rate": (
                    float(original.exchange_rate) if original.exchange_rate is not None else None
                ),
                "refund_settle_plan": [row],
                "refund_surplus_amount": f"{over_amt:g}",
            },
        }
    return {
        "pending_interrupt_reason": tr(lang, "refund.confirm_ask", header=header, detail=detail),
        "interrupt_payload": {
            "options": [
                {"label": tr(lang, "refund.opt_confirm"), "value": "确认"},
                {"label": tr(lang, "refund.opt_cancel"), "value": "取消"},
            ]
        },
        "intent": "record_transaction",
        "preliminary_data": {
            **data,
            "user_choice": "refund_confirm",
            "refund_target_id": original.id,
            # same-currency refunds inherit the original's booking rate —
            # the mismatch flow is skipped for them (see record node)
            "refund_target_currency": original.currency,
            "refund_target_rate": (
                float(original.exchange_rate) if original.exchange_rate is not None else None
            ),
        },
    }


# markers stripped when a surplus ②/③ restarts the flow from scratch
_SETTLE_RESET_KEYS = (
    "refund_settle_plan", "refund_surplus_amount", "refund_target_id",
    "refund_target_currency", "refund_target_rate", "refund_confirmed",
)


def _refund_settle_plan_text(rows: list[dict], total, cur: str, lang: str) -> str:
    lines = [tr(lang, "refund.settle_plan_total", total=f"{float(total):g}", currency=cur)]
    lines += [
        tr(
            lang, "refund.settle_plan_line",
            tx_id=r["tx_id"], date=r["date"], label=r["label"],
            amount=r["amount"], currency=r["currency"],
            net=r["net_base"], net_cur=r["net_cur"],
        )
        for r in rows
    ]
    return "\n".join(lines)


def _refund_settle_plan_interrupt(
    state: LedgerGraphState, data: dict, lang: str, total, cur: str, surplus=None,
) -> dict:
    """The lump plan round, rendered from the parked rows (built by the
    settlement flow; re-shown verbatim on an unrecognized answer). A surplus
    merges into the SAME round (plan lines + 多出 X + options ①②) per
    AA_REPAY §3.3 — picking ① IS the confirmation."""
    rows = data.get("refund_settle_plan") or []
    question = _refund_settle_plan_text(rows, total, cur, lang)
    if surplus is not None:
        over, approx = surplus
        question += tr(
            lang, "refund.surplus_ask",
            approx="≈ " if approx else "", amount=over, currency=cur,
        )
        options = [
            {"label": tr(lang, "refund.surplus_income_opt"), "value": "1"},
            {"label": tr(lang, "refund.surplus_wrong_amt_opt"), "value": "2"},
        ]
    else:
        options = [
            {"label": tr(lang, "refund.settle_confirm_opt", n=len(rows)), "value": "确认"},
            {"label": tr(lang, "refund.settle_cancel_opt"), "value": "取消"},
        ]
    return {
        "pending_interrupt_reason": question,
        "interrupt_payload": {"options": options},
        "intent": "record_transaction",
        "preliminary_data": data,
    }


def _refund_settle_targets_ask(
    db, state: LedgerGraphState, data: dict, extra: Transaction | None = None,
) -> dict:
    """Ask which expenses the lump arrival offsets — options are the
    candidate search's top-3 (plus `extra`, the single-flow surplus round's
    current candidate on the ③ path); a typed "#12 #15" list beats them."""
    lang = lang_of(state)
    hits = _search_refund_hits(
        db, state, data, (data.get("original_ref") or "").strip(), dated=False,
    )
    seen: set[int] = set()
    options = []
    for t in ([extra] if extra is not None else []) + hits:
        if t.id not in seen:
            seen.add(t.id)
            options.append(_refund_option(t))
    payload = {"options": options[:3]} if options else {}
    return {
        "pending_interrupt_reason": tr(
            lang, "refund.settle_ask_targets",
            amount=f"{float(data.get('amount') or 0):g}",
            currency=((data.get("currency") or "").strip()
                      or state.get("current_ledger_currency") or "").upper(),
        ),
        "interrupt_payload": payload,
        "intent": "record_transaction",
        "preliminary_data": {**data, "user_choice": "refund_settle_targets"},
    }


def _refund_surplus_reask_amount(state: LedgerGraphState, data: dict, lang: str) -> dict:
    """Surplus ②: the amount was wrong — clear it and fall back to the
    standard ask_amount round. The lump context (parked target ids + named
    account) survives so the corrected amount re-plans directly; the
    single-pair markers are stripped so resolution starts over."""
    stripped = {k: v for k, v in data.items()
                if k not in _SETTLE_RESET_KEYS + ("amount", "user_choice")}
    return {
        "pending_interrupt_reason": tr(lang, "txn.ask_amount"),
        "intent": "record_transaction",
        "preliminary_data": stripped,
    }


def _refund_surplus_to_targets(db, state: LedgerGraphState, data: dict, lang: str) -> dict:
    """Surplus ③: the arrival actually covers several expenses — re-ask the
    target set with the current candidate kept visible (one of the legs the
    user probably means)."""
    stripped = {k: v for k, v in data.items() if k not in _SETTLE_RESET_KEYS}
    extra = None
    try:
        extra = resolve_refund_original(
            db, state.get("user_id"), int(data.get("refund_target_id") or 0),
            data.get("ledger_id") or state.get("current_ledger_id"),
        )
    except (HTTPException, TypeError, ValueError):
        extra = None
    return _refund_settle_targets_ask(db, state, stripped, extra=extra)


def _refund_settle_round(
    state: LedgerGraphState, data: dict, db, lang: str, ledger,
) -> dict | None:
    """Answers to the lump plan round (refund_settle — ①/② when a surplus
    merged in, else 确认/取消) and the single over-repayment ask
    (refund_surplus — ①/②/③). Returns None = proceed to the MAIN execute:
    the parked plan (+ optional surplus) records there — deliberately NOT a
    self-built writer like the proxy settle, which would bypass the record
    node's currency-mismatch menu and rate inheritance (AA_REPAY §3.4①)."""
    text = (state.get("text") or "").strip()
    low = text.lower()
    single_ask = data.get("user_choice") == "refund_surplus"
    has_surplus = bool((data.get("refund_surplus_amount") or "").strip())
    if low in _REFUND_NO or text in _REFUND_NO:
        return {"reply": tr(lang, "refund.cancelled")}
    if has_surplus and text in ("1", "①"):
        return None  # ① income — the capped plan + surplus parked at ask time
    if has_surplus and text in ("2", "②"):
        return _refund_surplus_reask_amount(state, data, lang)
    if single_ask and text in ("3", "③"):
        return _refund_surplus_to_targets(db, state, data, lang)
    if not has_surplus and (low in _REFUND_YES or text in _REFUND_YES):
        return None  # plain plan confirm
    # unrecognized answer — re-show the round (deterministic regeneration;
    # same numbers unless the live rate moved under us)
    if single_ask:
        try:
            original = resolve_refund_original(
                db, state.get("user_id"), int(data.get("refund_target_id") or 0), ledger.id,
            )
        except (HTTPException, TypeError, ValueError):
            # parked original died — restart from the target ask, markers
            # stripped (a stale 1-row plan must not reach the bulk execute)
            stripped = {k: v for k, v in data.items() if k not in _SETTLE_RESET_KEYS}
            return _refund_settle_targets_ask(db, state, stripped)
        stripped = {k: v for k, v in data.items()
                    if k not in ("refund_settle_plan", "refund_surplus_amount")}
        return _refund_confirm_interrupt(db, stripped, original, lang)
    return _refund_settle_plan_interrupt(
        state, data, lang, data.get("amount") or 0, (data.get("currency") or "").upper(),
        surplus=(data.get("refund_surplus_amount") or "", False) if has_surplus else None,
    )


def _refund_settlement_flow(
    state: LedgerGraphState, data: dict, db, lang: str, ledger,
) -> dict | None:
    """Lump AA split (one arrival covering many expenses): resolve the
    target set → ask the receiving rail → deterministic plan → ONE plan
    round (surplus merged in when the total outruns Σ remainings). Returns
    an interrupt/abort dict, or None when no plan is possible (no rate /
    nothing allocatable) — the single-pair flow proceeds instead
    (AA_REPAY §3.3). Only called inside a refund record."""
    user_id = state.get("user_id")
    ledger_id = ledger.id
    amt = data.get("amount")
    if amt in (None, "", 0):
        return None
    try:
        total = Decimal(str(amt))
    except Exception:
        return None
    ledger_cur = ((ledger.currency if ledger else None) or "").upper()
    cur = ((data.get("currency") or "").strip() or ledger_cur or "").upper()

    # ① target set: parked ids, else ≥2 UNIQUE #ids in original_ref (a
    # double-pasted #12 #12 is one target, not two cap allocations), else the ask
    ids = data.get("refund_settle_ids")
    if not ids:
        ref_ids = list(dict.fromkeys(re.findall(r"#(\d+)", data.get("original_ref") or "")))
        if len(ref_ids) >= 2:
            ids = data["refund_settle_ids"] = [int(i) for i in ref_ids]
        else:
            return _refund_settle_targets_ask(db, state, data)
    targets = []
    for i in ids:
        try:
            targets.append(resolve_refund_original(db, user_id, int(i), ledger_id))
        except HTTPException as exc:
            return {"reply": tr(lang, "refund.settle_leg_error", tx_id=i, error=exc.detail)}

    # ② the receiving rail must be known before the plan: one account gets
    # the whole arrival and every leg (+ the surplus income row) books to it
    if not (data.get("account") or "").strip():
        from app.services.suggestions import top_account_options
        try:
            options = top_account_options(db, user_id, None)
        except Exception:
            options = []
        return {
            "pending_interrupt_reason": tr(lang, "refund.settle_ask_account"),
            "interrupt_payload": {"options": options},
            "intent": "record_transaction",
            "preliminary_data": {**data, "user_choice": "refund_settle_account"},
        }

    # ③ deterministic allocation (exact-match first → FIFO; a total above
    # Σ remainings is NEVER allocated — it becomes the merged surplus ask)
    allocations = plan_refund_split(db, targets, total, cur, ledger_cur)
    if not allocations:
        return None
    rate = None
    total_base = total
    if cur != ledger_cur and ledger_cur:
        rate = get_rate(cur, ledger_cur)  # cached — the planner just fetched it
        if rate is None:
            return None  # priced a moment ago; a miss now means no plan
        total_base = total * Decimal(str(rate))
    leftover = total_base - sum((a.amount_base for a in allocations), Decimal("0"))
    has_surplus = leftover > Decimal("0.005")
    rows = [{
        "tx_id": a.original.id,
        "label": a.original.title or a.original.merchant or tr(lang, "txn.orig_expense_label"),
        "date": a.original.txn_date.strftime("%Y-%m-%d"),
        "amount": f"{float(a.amount):g}",
        "currency": a.currency,
        "amount_base": f"{float(a.amount_base):g}",
        "net_base": f"{float(max(a.remaining_base - a.amount_base, Decimal('0'))):g}",
        "net_cur": ledger_cur,
    } for a in allocations]
    parked = {**data, "user_choice": "refund_settle", "refund_settle_plan": rows}
    surplus = None
    if has_surplus:
        over = leftover if rate is None else leftover / Decimal(str(rate))
        parked["refund_surplus_amount"] = f"{float(over):g}"
        surplus = (f"{float(over):g}", rate is not None)
    return _refund_settle_plan_interrupt(state, parked, lang, total, cur, surplus=surplus)


def _refund_settle_targets_answer(
    state: LedgerGraphState, data: dict, db, lang: str, ledger,
) -> dict | None:
    """Parse an answer to the which-expenses ask: a multi-#id list resolves
    the target set (plan follows), a single #id hands back to the single
    confirm round, a description re-runs the search (≥2 hits → plan over
    the candidates, 1 hit → single confirm, 0 hits → re-ask, asked_count
    bounded). Returns None ONLY for the single-id handoff."""
    text = (state.get("text") or "").strip()
    ids = list(dict.fromkeys(re.findall(r"#(\d+)", text)))
    if len(ids) >= 2:
        data["refund_settle_ids"] = [int(i) for i in ids]
        return _refund_settlement_flow(state, data, db, lang, ledger)
    if len(ids) == 1:
        data["original_ref"] = f"#{ids[0]}"
        return None  # caller falls through to the single-#id confirm path
    hits = _search_refund_hits(db, state, data, text, dated=False)
    if len(hits) >= 2:
        data["refund_settle_ids"] = [h.id for h in hits]
        return _refund_settlement_flow(state, data, db, lang, ledger)
    if len(hits) == 1:
        return _refund_confirm_interrupt(db, data, hits[0], lang)
    if (state.get("asked_count") or 0) >= 2:
        return {"reply": tr(lang, "refund.no_match_final")}
    return _refund_settle_targets_ask(db, state, data)


def _refund_settle_execute(
    db, state: LedgerGraphState, data: dict, lang: str,
    txn_dt, on_date, ledger_id: int, ledger_cur: str,
) -> dict:
    """The main-execute branch for a confirmed split plan (AA_REPAY §3.3/
    §3.4①): N refund legs — per-leg resolve + cap check + snapshot from its
    OWN original (the message's title/merchant never override it) + rate
    (same rail inherits the original's booking rate) — plus one REAL income
    row for the surplus (arrival currency, live rate, category NULL, same
    day), all in ONE db transaction. Runs on the record node's session."""
    from app.agent.graphs.resolvers import _resolve_account
    from app.agent.tools.transactions_tools import RateFetchError, _compute_base

    user_id = state.get("user_id")
    plan = data.get("refund_settle_plan") or []
    # no stated date → ONE shared timestamp for every row (the column default
    # fires per-row and would scatter microseconds across the batch)
    if txn_dt is None:
        txn_dt = datetime.utcnow()
    try:
        acc_name = (data.get("account") or "").strip()
        if acc_name:
            account, _acc_reason = _resolve_account(db, acc_name, user_id)
            if account is None:
                return {"reply": tr(lang, "refund.settle_account_missing", name=acc_name)}
        else:
            # single-surplus path, unstated rail → the original's payer
            first = db.get(Transaction, int(plan[0]["tx_id"]))
            if first is None or first.user_id != user_id:
                return {"reply": tr(lang, "refund.settle_leg_error",
                                    tx_id=plan[0]["tx_id"], error="原支出不存在")}
            account = first.account
        legs = []
        for row in plan:
            amt = Decimal(str(row["amount"]))
            if amt <= 0:
                continue
            try:
                original = resolve_refund_original(db, user_id, int(row["tx_id"]), ledger_id)
            except HTTPException as exc:
                db.rollback()
                return {"reply": tr(lang, "refund.settle_leg_error",
                                    tx_id=row["tx_id"], error=exc.detail)}
            leg_cur = (row["currency"] or "").upper()
            if leg_cur == (original.currency or "").upper():
                rate = original.exchange_rate
                base = amt * rate if rate is not None else amt
            else:
                try:
                    rate, base = _compute_base(amt, leg_cur, ledger_cur, None, on_date)
                except RateFetchError as exc:
                    db.rollback()
                    return {"reply": tr(lang, "refund.settle_failed", error=exc)}
            try:
                check_refund_cap(db, original, amt, leg_cur, base)
            except HTTPException as exc:
                db.rollback()
                return {"reply": tr(lang, "refund.settle_leg_error",
                                    tx_id=row["tx_id"], error=exc.detail)}
            legs.append((row, Transaction(
                type="refund", ledger_id=ledger_id, user_id=user_id,
                account_id=account.id, refunded_txn_id=original.id,
                category_id=original.category_id,
                title=original.title, merchant=original.merchant,
                original_amount=amt, currency=leg_cur,
                exchange_rate=rate, base_amount=base, base_currency=ledger_cur,
                foreign_currency=leg_cur if leg_cur != ledger_cur else None,
                foreign_currency_rate=rate if leg_cur != ledger_cur else None,
                txn_date=txn_dt,
            )))
        db.add_all([tx for _row, tx in legs])
        income_tx = None
        surplus_raw = (data.get("refund_surplus_amount") or "").strip()
        if surplus_raw and Decimal(surplus_raw) > 0:
            s_amt = Decimal(surplus_raw)
            arrival_cur = ((data.get("currency") or "").strip() or ledger_cur).upper()
            try:
                s_rate, s_base = _compute_base(s_amt, arrival_cur, ledger_cur, None, on_date)
            except RateFetchError as exc:
                db.rollback()
                return {"reply": tr(lang, "refund.settle_failed", error=exc)}
            income_tx = Transaction(
                type="income", ledger_id=ledger_id, user_id=user_id,
                account_id=account.id, category_id=None,
                original_amount=s_amt, currency=arrival_cur,
                exchange_rate=s_rate, base_amount=s_base, base_currency=ledger_cur,
                foreign_currency=arrival_cur if arrival_cur != ledger_cur else None,
                foreign_currency_rate=s_rate if arrival_cur != ledger_cur else None,
                title=AA_SURPLUS_TITLE, txn_date=txn_dt,
            )
            db.add(income_tx)
        db.commit()
        reply = tr(lang, "refund.settle_recorded",
                   n=len(legs), account=account.name) + "\n" + "\n".join(
            tr(
                lang, "refund.settle_plan_line",
                tx_id=row["tx_id"], date=row["date"], label=row["label"],
                amount=row["amount"], currency=row["currency"],
                net=row["net_base"], net_cur=row["net_cur"],
            )
            for row, _tx in legs
        )
        if income_tx is not None:
            reply += tr(
                lang, "refund.surplus_recorded",
                amount=f"{float(income_tx.original_amount):g}",
                currency=income_tx.currency, tx_id=income_tx.id,
            )
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "refund.settle_failed", error=e)}


def _refund_prepare(state: LedgerGraphState, data: dict) -> dict | None:
    """Resolve + confirm the original expense for a refund — or run the AA
    lump split / over-repayment surplus rounds (AA_REPAY §3.3/§3.4).
    Returns an interrupt/abort dict, or None when the caller may record:
    either ``data`` carries a confirmed ``refund_target_id`` (the single
    execute block records the linked txn) or a confirmed
    ``refund_settle_plan`` (the bulk execute block records N legs + an
    optional surplus income row). Deterministic throughout: explicit #id,
    else candidate scoring; unique hit confirms once, picks from options
    count as confirmed."""
    lang = lang_of(state)
    text = (state.get("text") or "").strip()
    user_choice = data.get("user_choice")

    if user_choice == "refund_pick" and text:
        # answer to the which-expense question: an option value (#id) or a
        # fresh description — both route through original_ref
        data["original_ref"] = text
    elif user_choice == "refund_confirm":
        low = text.lower()
        if low in _REFUND_YES or text in _REFUND_YES:
            if data.get("refund_target_id"):
                data["refund_confirmed"] = True
                return None
            # stash lost — fall through to resolution below
        if low in _REFUND_NO or text in _REFUND_NO:
            return {"reply": tr(lang, "refund.cancelled")}

    ref = (data.get("original_ref") or "").strip()
    m = re.fullmatch(r"#(\d+)", ref)

    db = _get_session()
    try:
        user_id = state.get("user_id")
        ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": tr(lang, "txn.no_ledger")}
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return {"reply": tr(lang, "txn.ledger_not_found", ledger_id=ledger_id)}

        # ── AA lump / over-repayment rounds own the flow before any
        # single-pair logic (AA_REPAY §3.3/§3.4) ──
        if user_choice in ("refund_settle", "refund_surplus"):
            early = _refund_settle_round(state, data, db, lang, ledger)
            if early is not None:
                return early
            return None  # ①/确认 — the parked plan owns the main execute
        if data.get("refund_settle_plan"):
            # plan parked at ask time; an intermediate currency-mismatch
            # round resumes here and must not re-plan (ping-pong lesson)
            return None
        # confirmed once → never re-ask: intermediate HITL (currency mismatch)
        # interrupts the flow, and every resume would otherwise hijack the
        # mismatch answer with a fresh confirm round (observed ping-pong loop)
        if data.get("refund_confirmed") and data.get("refund_target_id"):
            return None
        if user_choice == "refund_settle_targets" and text:
            early = _refund_settle_targets_answer(state, data, db, lang, ledger)
            if early is not None:
                return early
            # single-#id handoff — recompute the ref match it just parked
            ref = (data.get("original_ref") or "").strip()
            m = re.fullmatch(r"#(\d+)", ref)

        # lump trigger: the account-answer round, parked target ids (a
        # surplus ② re-ask re-plans), a multi-#id ref, or the lump words
        if user_choice in (None, "refund_pick", "refund_settle_account") and (
            user_choice == "refund_settle_account"
            or data.get("refund_settle_ids")
            or len(re.findall(r"#(\d+)", ref)) >= 2
            or _SETTLE_WORDS_RE.search(text)
        ):
            early = _refund_settlement_flow(state, data, db, lang, ledger)
            if early is not None:
                return early

        if m:
            try:
                original = resolve_refund_original(db, user_id, int(m.group(1)), ledger_id)
            except HTTPException as exc:
                return {
                    "reply": tr(lang, "refund.resolve_error", error=exc.detail),
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "refund_pick"},
                }
            # a pick-round #id was chosen from our options — that IS the
            # confirmation; a fresh #id still gets one confirm round
            if user_choice == "refund_pick":
                data["refund_target_id"] = original.id
                data["refund_confirmed"] = True
                data["refund_target_currency"] = original.currency
                data["refund_target_rate"] = (
                    float(original.exchange_rate) if original.exchange_rate is not None else None
                )
                # same rail as the confirm round: unstated → original's ccy
                if not (data.get("currency") or "").strip():
                    data["currency"] = original.currency
                return None
            return _refund_confirm_interrupt(db, data, original, lang)

        if user_choice == "refund_confirm" and data.get("refund_target_id"):
            # ambiguous confirm answer — re-show the round
            try:
                original = resolve_refund_original(
                    db, user_id, int(data["refund_target_id"]), ledger_id
                )
            except HTTPException as exc:
                return {"reply": tr(lang, "refund.not_recorded", error=exc.detail)}
            return _refund_confirm_interrupt(db, data, original, lang)

        candidates = _search_refund_hits(db, state, data, ref)
        if not candidates:
            if (state.get("asked_count") or 0) >= 2:
                return {
                    "reply": tr(lang, "refund.no_match_final")
                }
            return {
                "pending_interrupt_reason": tr(lang, "refund.no_match_ask"),
                "intent": "record_transaction",
                "preliminary_data": {**data, "user_choice": "refund_pick"},
            }
        if len(candidates) == 1:
            return _refund_confirm_interrupt(db, data, candidates[0], lang)
        return {
            "pending_interrupt_reason": tr(lang, "refund.pick_ask"),
            "interrupt_payload": {"options": [_refund_option(t) for t in candidates]},
            "intent": "record_transaction",
            "preliminary_data": {**data, "user_choice": "refund_pick"},
        }
    finally:
        db.close()


# ── proxy (代购) repayment: resolve + confirm + lump settlement ──────

_PROXY_SETTLE_WORDS_RE = _SETTLE_WORDS_RE   # historic name (shared word list)


def _proxy_option(tx: Transaction) -> dict:
    label = [f"#{tx.id}", tx.txn_date.strftime("%m-%d")]
    if tx.title or tx.merchant:
        label.append(tx.title or tx.merchant)
    label.append(f"{tx.original_amount:g} {tx.currency}")
    return {"label": " · ".join(label), "value": f"#{tx.id}"}


def _proxy_pair_net(db, advance: Transaction, amt: float, collect_cur: str, lang: str) -> str:
    """One-line settlement preview AFTER adding a `collect_cur amt` leg:
    差价（this repayment overshoots）/ 还差（shortfall pending）/ 恰好结清.
    Same-currency pairs quote the ORIGINAL-currency difference
    (rate-independent); any cross-currency leg (this one or history) nets in
    the ledger base with this leg converted at the live rate (≈) — sum_orig
    alone would silently ignore cross-currency history legs."""
    sum_orig, sum_base, all_same = proxy_repayment_totals(db, advance)
    adv_cur = (advance.currency or "").upper()
    if all_same and collect_cur == adv_cur:
        net = float(advance.original_amount) - float(sum_orig) - amt
        dim, approx = adv_cur, ""
    else:
        base_cur = (advance.base_currency or "").upper()
        amt_base, approx = None, ""
        if collect_cur and base_cur and collect_cur != base_cur:
            fetched = get_rate(collect_cur, base_cur)
            if fetched is not None:
                amt_base, approx = amt * float(fetched), "≈ "
            else:
                return tr(lang, "proxy.net_no_rate", amount=f"{amt:g}", currency=collect_cur)
        else:
            amt_base = amt
        net = float(advance.base_amount) - float(sum_base) - amt_base
        dim = base_cur or collect_cur
    if net < 0:
        fx_note = "" if not approx else tr(lang, "proxy.fx_converted_note")
        return tr(lang, "proxy.net_surplus", amount=f"{amt:g}", currency=collect_cur,
                  net=f"{abs(net):g}", dim=dim, fx_note=fx_note)
    if net > 0:
        return tr(lang, "proxy.net_short", amount=f"{amt:g}", currency=collect_cur,
                  approx=approx, net=f"{net:g}", dim=dim,
                  month=advance.txn_date.strftime("%Y-%m"))
    return tr(lang, "proxy.net_settled", amount=f"{amt:g}", currency=collect_cur)


def _proxy_confirm_interrupt(db, data: dict, advance: Transaction, lang: str) -> dict:
    """One yes/no round previewing the pair's settlement before anything is
    written (mirror of _refund_confirm_interrupt; over-repayment is LEGAL
    here — the surplus is the fee — so no cap warning line)."""
    if not (data.get("currency") or "").strip():
        # unstated currency = the money returns on the advance's rail
        data["currency"] = advance.currency
    amt = float(data.get("amount") or 0)
    collect_cur = (data.get("currency") or "").upper()
    label = advance.title or advance.merchant or tr(lang, "txn.advance_label")
    header = (
        f"#{advance.id} {advance.txn_date:%Y-%m-%d} {label} "
        f"{advance.original_amount:g} {advance.currency}"
    )
    return {
        "pending_interrupt_reason": tr(
            lang, "proxy.confirm_ask", header=header,
            detail=_proxy_pair_net(db, advance, amt, collect_cur, lang),
        ),
        "interrupt_payload": {
            "options": [
                {"label": tr(lang, "proxy.opt_confirm"), "value": "确认"},
                {"label": tr(lang, "proxy.opt_cancel"), "value": "取消"},
            ]
        },
        "intent": "record_transaction",
        "preliminary_data": {
            **data,
            "user_choice": "proxy_confirm",
            "proxy_target_id": advance.id,
            # same-currency legs inherit the advance's booking rate — the
            # mismatch flow is skipped for them (see record node)
            "proxy_target_currency": advance.currency,
            "proxy_target_rate": (
                float(advance.exchange_rate) if advance.exchange_rate is not None else None
            ),
        },
    }


def _settle_plan_lines(plan: list[dict], total: str, cur: str, ledger_cur: str = "", lang: str = "zh") -> str:
    lines = []
    for row in plan:
        tag = tr(lang, "proxy.settle_line_surplus", surplus=f"{float(row['surplus']):g}") \
            if float(row.get("surplus") or 0) > 0 else ""
        lines.append(tr(
            lang, "proxy.settle_line",
            amount=f"{float(row['amount']):g}", currency=row["currency"],
            tx_id=row["advance_id"], label=row["label"], surplus_tag=tag,
        ))
    surplus_total = sum(float(r.get("surplus") or 0) for r in plan)
    dim = f" {ledger_cur}" if ledger_cur else ""
    tail = (tr(lang, "proxy.settle_surplus_total", total=f"{surplus_total:g}", dim=dim)
            if surplus_total > 0 else tr(lang, "proxy.settle_no_surplus"))
    return tr(lang, "proxy.settle_title", total=total, currency=cur) + "\n" + "\n".join(lines) + tail


def _settle_plan_payload(db, allocations, lang: str) -> list[dict]:
    rows = []
    for a in allocations:
        label = a.advance.title or a.advance.merchant or tr(lang, "txn.advance_label")
        rows.append({
            "advance_id": a.advance.id, "amount": str(a.amount),
            "currency": a.currency, "surplus": str(a.surplus), "label": label,
        })
    return rows


def _proxy_settlement_flow(state: LedgerGraphState, data: dict, db) -> dict | None:
    """Lump settlement (one transfer covering several advances): compute the
    deterministic plan, one interrupt, one confirm → N proxy_in rows in ONE
    db transaction (PROXY_DESIGN §8). Returns an interrupt/abort/success
    dict, or None when the plan can't cover ≥2 advances (single-pair flow
    proceeds instead). Only called inside a proxy_in record."""
    lang = lang_of(state)
    user_id = state.get("user_id")
    ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
    amt = data.get("amount")
    if amt in (None, "", 0) or not ledger_id:
        return None
    try:
        total = Decimal(str(amt))
    except Exception:
        return None
    cur = ((data.get("currency") or "").strip() or state.get("current_ledger_currency") or "").upper()

    # the receiving rail must be known before the plan: one account gets the
    # whole transfer and every leg books against it
    if not (data.get("account") or "").strip():
        from app.services.suggestions import top_account_options
        try:
            options = top_account_options(db, user_id, None)
        except Exception:
            options = []
        return {
            "pending_interrupt_reason": tr(lang, "proxy.settle_ask_account"),
            "interrupt_payload": {"options": options},
            "intent": "record_transaction",
            "preliminary_data": {**data, "user_choice": "proxy_settle_account"},
        }

    allocations = plan_proxy_settlement(db, user_id, ledger_id, total, cur)
    if not allocations or len(allocations) < 2:
        return None  # nothing multi to settle — the single-pair flow takes over
    plan = _settle_plan_payload(db, allocations, lang)
    return {
        "pending_interrupt_reason": _settle_plan_lines(
            plan, f"{total:g}", cur, (state.get("current_ledger_currency") or "").upper(), lang
        ),
        "interrupt_payload": {
            "options": [
                {"label": tr(lang, "proxy.settle_confirm_opt", n=len(plan)), "value": "确认"},
                {"label": tr(lang, "proxy.settle_cancel_opt"), "value": "取消"},
            ]
        },
        "intent": "record_transaction",
        "preliminary_data": {**data, "user_choice": "proxy_settle", "proxy_settle_plan": plan},
    }


def _proxy_settle_execute(state: LedgerGraphState, data: dict) -> dict:
    """Confirm landed: insert the parked plan's N proxy_in legs in ONE db
    transaction (all-or-nothing)."""
    from app.agent.graphs.resolvers import _resolve_account
    from app.agent.tools.transactions_tools import _compute_base, RateFetchError
    from app.schemas.transaction import normalize_txn_date
    from app.services.proxy import ensure_proxy_income_category

    lang = lang_of(state)
    plan = data.get("proxy_settle_plan") or []
    user_id = state.get("user_id")
    ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
    ledger_cur = (state.get("current_ledger_currency") or "").upper()
    db = _get_session()
    try:
        account, acc_reason = _resolve_account(db, (data.get("account") or "").strip(), user_id)
        if account is None:
            return {"reply": tr(lang, "proxy.settle_account_missing", name=data.get("account"))}
        raw_dt = _parse_txn_date(data.get("date"))
        txn_dt = normalize_txn_date(raw_dt)
        on_date = (
            txn_dt.date().isoformat()
            if txn_dt is not None and txn_dt.date() < datetime.utcnow().date()
            else None
        )
        ensure_proxy_income_category(db, user_id)
        legs = []
        for row in plan:
            try:
                advance = resolve_proxy_original(db, user_id, int(row["advance_id"]), ledger_id)
            except HTTPException as exc:
                db.rollback()
                return {"reply": tr(lang, "proxy.settle_leg_error", tx_id=row["advance_id"], error=exc.detail)}
            amt = Decimal(row["amount"])
            leg_cur = (row["currency"] or "").upper()
            if leg_cur == (advance.currency or "").upper():
                rate = advance.exchange_rate
                base = amt * rate if rate is not None else amt
            else:
                try:
                    rate, base = _compute_base(amt, leg_cur, ledger_cur, None, on_date)
                except RateFetchError as exc:
                    db.rollback()
                    return {"reply": tr(lang, "proxy.settle_rate_error", error=exc)}
            legs.append(Transaction(
                type="proxy_in", ledger_id=ledger_id, user_id=user_id,
                account_id=account.id, proxy_txn_id=advance.id,
                original_amount=amt, currency=leg_cur,
                exchange_rate=rate, base_amount=base, base_currency=ledger_cur,
                title=data.get("title") or None, merchant=data.get("merchant") or None,
                foreign_currency=leg_cur if leg_cur != ledger_cur else None,
                foreign_currency_rate=rate if leg_cur != ledger_cur else None,
                txn_date=txn_dt,
            ))
        db.add_all(legs)
        db.commit()
        reply = tr(lang, "proxy.settle_recorded", n=len(legs), account=account.name) + "\n" + "\n".join(
            tr(
                lang, "proxy.settle_leg_line",
                tx_id=tx.id, amount=f"{tx.original_amount:g}", currency=tx.currency,
                advance_id=row["advance_id"], label=row["label"],
            )
            for tx, row in zip(legs, plan)
        )
        surplus_total = sum(float(r.get("surplus") or 0) for r in plan)
        if surplus_total > 0:
            reply += tr(lang, "proxy.settle_surplus_note", total=f"{surplus_total:g}", currency=ledger_cur)
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "proxy.settle_failed", error=e)}
    finally:
        db.close()


def _proxy_prepare(state: LedgerGraphState, data: dict) -> dict | None:
    """Resolve + confirm the advance for a proxy repayment, or run the lump
    settlement plan (HITL rounds included). Returns an interrupt/abort/
    SUCCESS dict (settlement records its own rows), or None when ``data``
    carries a confirmed ``proxy_target_id`` — the execute block then records
    the single linked leg. Deterministic throughout: explicit #id, else
    candidate scoring; a pick from the options counts as confirmed."""
    lang = lang_of(state)
    text = (state.get("text") or "").strip()
    user_choice = data.get("user_choice")

    # settlement rounds own the flow before any single-pair logic
    if user_choice == "proxy_settle" and data.get("proxy_settle_plan"):
        low = text.lower()
        if low in _REFUND_YES or text in _REFUND_YES:
            return _proxy_settle_execute(state, data)
        if low in _REFUND_NO or text in _REFUND_NO:
            return {"reply": tr(lang, "proxy.cancelled")}
        return {
            "pending_interrupt_reason": _settle_plan_lines(
                data["proxy_settle_plan"], f"{float(data.get('amount') or 0):g}",
                (data.get("currency") or "").upper() or "",
                (state.get("current_ledger_currency") or "").upper(), lang,
            ),
            "interrupt_payload": {
                "options": [
                    {"label": tr(lang, "proxy.settle_reconfirm_opt"), "value": "确认"},
                    {"label": tr(lang, "proxy.settle_cancel_opt"), "value": "取消"},
                ]
            },
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # confirmed once → never re-ask (intermediate HITL rounds must not
    # re-trigger the confirm — the refund ping-pong lesson)
    if data.get("proxy_confirmed") and data.get("proxy_target_id"):
        return None

    if user_choice == "proxy_pick" and text:
        data["proxy_ref"] = text
    elif user_choice == "proxy_confirm":
        low = text.lower()
        if low in _REFUND_YES or text in _REFUND_YES:
            if data.get("proxy_target_id"):
                data["proxy_confirmed"] = True
                return None
        if low in _REFUND_NO or text in _REFUND_NO:
            return {"reply": tr(lang, "proxy.cancelled")}

    ref = (data.get("proxy_ref") or "").strip()
    m = re.fullmatch(r"#(\d+)", ref)

    db = _get_session()
    try:
        user_id = state.get("user_id")
        ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": tr(lang, "txn.no_ledger")}
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return {"reply": tr(lang, "txn.ledger_not_found", ledger_id=ledger_id)}

        # lump trigger №1: the message says "several together", or this is
        # the account-answer round of exactly that flow (the words lived in
        # the ORIGINAL message, not in the account answer). Confirm rounds are
        # excluded — "确认一起记" must settle the pair, not relaunch a plan
        if user_choice in (None, "proxy_pick", "proxy_settle_account") and (
            user_choice == "proxy_settle_account" or _PROXY_SETTLE_WORDS_RE.search(text)
        ):
            early = _proxy_settlement_flow(state, data, db)
            if early is not None:
                return early

        if m:
            try:
                advance = resolve_proxy_original(db, user_id, int(m.group(1)), ledger_id)
            except HTTPException as exc:
                return {
                    "reply": tr(lang, "proxy.resolve_error", error=exc.detail),
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "proxy_pick"},
                }
            if user_choice == "proxy_pick":
                data["proxy_target_id"] = advance.id
                data["proxy_confirmed"] = True
                data["proxy_target_currency"] = advance.currency
                data["proxy_target_rate"] = (
                    float(advance.exchange_rate) if advance.exchange_rate is not None else None
                )
                if not (data.get("currency") or "").strip():
                    data["currency"] = advance.currency
                return None
            return _proxy_confirm_interrupt(db, data, advance, lang)

        if user_choice == "proxy_confirm" and data.get("proxy_target_id"):
            try:
                advance = resolve_proxy_original(
                    db, user_id, int(data["proxy_target_id"]), ledger_id
                )
            except HTTPException as exc:
                return {"reply": tr(lang, "proxy.not_recorded", error=exc.detail)}
            return _proxy_confirm_interrupt(db, data, advance, lang)

        candidates = search_proxy_candidates(
            db, user_id, ledger_id, ref, Decimal(str(data.get("amount") or 0)),
            (data.get("currency") or "").upper() or None,
        )
        if not candidates:
            if (state.get("asked_count") or 0) >= 2:
                return {
                    "reply": tr(lang, "proxy.no_match_final")
                }
            return {
                "pending_interrupt_reason": tr(lang, "proxy.no_match_ask"),
                "intent": "record_transaction",
                "preliminary_data": {**data, "user_choice": "proxy_pick"},
            }
        if len(candidates) == 1:
            advance = candidates[0]
            # lump trigger №2: the amount dramatically outruns the unique
            # candidate's remaining balance — the transfer likely covers
            # several advances (design: extractor 金额显著大于唯一候选).
            # Compare in ONE denomination (the ledger base): a foreign-stated
            # amount would silently dodge the trigger otherwise
            try:
                this_amt = float(data.get("amount") or 0)
            except Exception:
                this_amt = 0.0
            ledger_cur = ((ledger.currency if ledger else None) or "").upper()
            this_base = this_amt
            _stated_cur = (data.get("currency") or "").strip().upper()
            if _stated_cur and ledger_cur and _stated_cur != ledger_cur:
                _r = get_rate(_stated_cur, ledger_cur)
                this_base = this_amt * float(_r) if _r is not None else None
            _o, repaid_base, _s = proxy_repayment_totals(db, advance)
            rem_base = float(advance.base_amount or 0) - float(repaid_base)
            if (
                this_base is not None
                and this_base > 2 * max(rem_base, 0.0)
                and len(unsettled_advances(db, user_id, ledger_id)) >= 2
            ):
                early = _proxy_settlement_flow(state, data, db)
                if early is not None:
                    return early
            return _proxy_confirm_interrupt(db, data, advance, lang)
        return {
            "pending_interrupt_reason": tr(lang, "proxy.pick_ask"),
            "interrupt_payload": {"options": [_proxy_option(t) for t in candidates]},
            "intent": "record_transaction",
            "preliminary_data": {**data, "user_choice": "proxy_pick"},
        }
    finally:
        db.close()


def _proxy_close_flow(state: LedgerGraphState, data: dict, tx_id, updates: dict) -> dict | None:
    """认赔 close/reopen gets ONE confirm round previewing the shortfall and
    the advance month it restates into (PROXY §8: 「缺口 40 将计入 3 月支出」).
    Returns the interrupt/abort dict, or None when confirmed — the update
    node then applies `updates` through the update_transaction tool (the
    REST PUT path enforces the same proxy_out-only rule)."""
    lang = lang_of(state)
    text = (state.get("text") or "").strip()
    low = text.lower()
    if data.get("user_choice") == "proxy_close_confirm":
        if low in _REFUND_YES or text in _REFUND_YES:
            return None  # confirmed — apply
        if low in _REFUND_NO or text in _REFUND_NO:
            return {"reply": tr(lang, "proxy.close_cancelled")}
        # ambiguous answer — re-show below

    db = _get_session()
    try:
        tx = db.get(Transaction, int(tx_id))
        if not tx or tx.user_id != state.get("user_id") or tx.type != "proxy_out":
            return {"reply": tr(lang, "proxy.close_wrong_type", tx_id=tx_id)}
        label = tx.title or tx.merchant or tr(lang, "txn.advance_label")
        header = f"#{tx.id} {tx.txn_date:%Y-%m-%d} {label} {float(tx.original_amount):g} {tx.currency}"
        if bool(updates.get("proxy_closed")):
            sum_orig, sum_base, all_same = proxy_repayment_totals(db, tx)
            if all_same:
                gap = float(tx.original_amount) - float(sum_orig)
                dim = tx.currency or ""
            else:
                gap = float(tx.base_amount) - float(sum_base)
                dim = tx.base_currency or ""
            if gap <= 0:
                return {
                    "reply": tr(
                        lang, "proxy.close_full",
                        tx_id=tx.id, net=f"{abs(gap):g}", dim=dim,
                    )
                }
            question = tr(
                lang, "proxy.close_ask",
                header=header, gap=f"{gap:g}", dim=dim,
                month=tx.txn_date.strftime("%Y-%m"),
            )
        else:
            question = tr(lang, "proxy.reopen_ask", header=header)
        return {
            "pending_interrupt_reason": question,
            "interrupt_payload": {
                "options": [
                    {"label": tr(lang, "proxy.close_confirm_opt"), "value": "确认"},
                    {"label": tr(lang, "proxy.settle_cancel_opt"), "value": "取消"},
                ]
            },
            "intent": "update_or_delete_transaction",
            "preliminary_data": {**data, "user_choice": "proxy_close_confirm"},
        }
    finally:
        db.close()

