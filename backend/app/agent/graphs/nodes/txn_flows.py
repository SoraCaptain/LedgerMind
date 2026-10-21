"""HITL sub-state-machines of the record intent — currency mismatch,
cross-currency transfer sides, refund resolve/confirm — plus the
ledger-switch and currency-evidence helpers they share. The handler nodes
(transactions.py) drive these flows; each flow returns a node-return dict
(an interrupt or abort) or None when the caller may proceed."""

import re
from datetime import datetime
from decimal import Decimal

from fastapi import HTTPException

from app.agent.graphs.utils import _parse_txn_date
from app.agent.state import LedgerGraphState
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.services.exchange_rate import get_rate
from app.services.refunds import (
    refund_legs,
    resolve_refund_original,
    search_refund_candidates,
)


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
    return [
        {"label": f"{l['name']}（{l['currency']}）", "value": l["name"]}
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
    ③ switch ledger.

    Returns (result, ledger_currency): result is a node-return dict when the
    flow asks, cancels, or cannot fetch a rate, else None — record proceeds
    with the (possibly switched) ledger currency. Mutates data in place
    (ledger_id, exchange_rate, foreign_currency, foreign_currency_rate).
    """
    # Objective comparison only — never trust a classifier flag here: a
    # resume round used to skip this block and record straight into the
    # current ledger.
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
                "pending_interrupt_reason": (
                    f"当前账本是 {ledger_currency}，你输入了 {currency}。是要：\n"
                    f"① 保留 {currency} 记账（给汇率）\n"
                    f"② 我去查实时汇率给你确认\n"
                    f"③ 切到其他账本\n"
                    f"回复 ①/②/③"
                ),
                "interrupt_payload": {"options": [
                    {"label": f"① 保留 {currency}（给汇率）", "value": "1"},
                    {"label": "② 查实时汇率确认", "value": "2"},
                    {"label": "③ 切到其他账本", "value": "3"},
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
                lines = "\n".join(f"· {l['name']}（{l['currency']}）" for l in ledgers)
                return {
                    "pending_interrupt_reason": f"没找到账本「{user_answer}」。切到哪本？\n{lines}\n回复账本名即可。",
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
                return {"pending_interrupt_reason": "请输入有效数字作为汇率：", "intent": "record_transaction", "preliminary_data": data, "asked_count": 2}, ledger_currency
        elif data.get("user_choice") == "agent_rate":
            if user_answer.lower() not in ("yes", "y", "是", "确认", "ok"):
                return {"reply": "已取消该笔记账。"}, ledger_currency
        else:
            # menu-answer round (no user_choice yet)
            if user_answer in ("1", "①"):
                return {
                    "pending_interrupt_reason": f"请输入 {currency}→{ledger_currency} 的汇率：",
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
                            "pending_interrupt_reason": (
                                f"{on_date} 当日汇率不可用，今日 {currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？或回复 ① 手动给汇率 (yes/no)"
                            ),
                            "interrupt_payload": {"options": [
                                {"label": "确认入账", "value": "yes"},
                                {"label": "取消", "value": "no"},
                            ]},
                            "intent": "record_transaction",
                            "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                            "asked_count": 2,
                        }, ledger_currency
                if rate is None:
                    return {"reply": f"无法获取 {currency}→{ledger_currency} 汇率", "intent": "record_transaction"}, ledger_currency
                return {
                    "pending_interrupt_reason": f"{currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？(yes/no)",
                    "interrupt_payload": {"options": [
                        {"label": "确认入账", "value": "yes"},
                        {"label": "取消", "value": "no"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                    "asked_count": 2,
                }, ledger_currency
            elif user_answer in ("3", "③"):
                ledgers = _user_ledgers(state.get("user_id"))
                lines = "\n".join(f"· {l['name']}（{l['currency']}）" for l in ledgers) or "·（无其他账本）"
                return {
                    "pending_interrupt_reason": f"切到哪本账本？切好后这笔会自动记入该账本：\n{lines}\n回复账本名即可。",
                    "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "switch_ledger"},
                    "asked_count": 2,
                }, ledger_currency
            elif data.get("exchange_rate") is None:
                # unrecognized answer with no new info — re-ask the menu
                # instead of silently recording
                return {
                    "pending_interrupt_reason": f"请回复 ①/②/③：① 保留 {currency} 记账（给汇率）② 查实时汇率确认 ③ 切到其他账本",
                    "interrupt_payload": {"options": [
                        {"label": f"① 保留 {currency}（给汇率）", "value": "1"},
                        {"label": "② 查实时汇率确认", "value": "2"},
                        {"label": "③ 切到其他账本", "value": "3"},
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
        return {"reply": (
            f"{account.name} 是 {from_cur} 账户，转出金额需用 {from_cur}（本次按 {cur} 记）。"
            f"请用 {from_cur} 金额重发，例如「{account.name}转{to_account.name} 5000 {from_cur}」。"
        )}, amt, cur
    if dest_cur != from_cur:
        if (
            data.get("to_amount") is None
            and data.get("amount") not in (None, "", 0)
            and not stated_currency
            and data.get("user_choice") in (None, "transfer_side")
        ):
            menu = (
                f"「{amt}」是支出还是收入？\n"
                f"① 支出：转出 {amt} {from_cur}（{account.name} 扣款）\n"
                f"② 收入：到账 {amt} {dest_cur}（{to_account.name} 入账）\n"
                f"回复后请再告诉我另一侧的金额"
            )
            asked = state.get("asked_count", 0)
            if asked == 0:
                return {
                    "pending_interrupt_reason": menu,
                    "interrupt_payload": {"options": [
                        {"label": f"① 支出/转出 {amt} {from_cur}", "value": "1"},
                        {"label": f"② 收入/到账 {amt} {dest_cur}", "value": "2"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "user_choice": "transfer_side",
                        "amount": None, "side_amount": str(amt),
                    },
                    "asked_count": 1,
                }, amt, cur
            if user_answer in ("1", "①") or "支出" in user_answer or "转出" in user_answer:
                return {
                    "pending_interrupt_reason": (
                        f"转出 {amt} {from_cur}（{account.name} 扣款）。"
                        f"到账金额是多少（{dest_cur}）？"
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "currency": from_cur, "amount": None,
                        "out_amount": str(amt), "user_choice": "transfer_fill_to",
                    },
                    "asked_count": 2,
                }, amt, cur
            if user_answer in ("2", "②") or "收入" in user_answer or "到账" in user_answer:
                return {
                    "pending_interrupt_reason": (
                        f"到账 {amt} {dest_cur}（{to_account.name} 入账）。"
                        f"转出金额是多少（{from_cur}）？"
                    ),
                    "intent": "record_transaction",
                    "preliminary_data": {
                        **data, "currency": from_cur, "amount": None,
                        "in_amount": str(amt), "user_choice": "transfer_fill_from",
                    },
                    "asked_count": 2,
                }, amt, cur
            return {
                "pending_interrupt_reason": f"请回复 ①/②：\n{menu}",
                "interrupt_payload": {"options": [
                    {"label": f"① 支出/转出 {amt} {from_cur}", "value": "1"},
                    {"label": f"② 收入/到账 {amt} {dest_cur}", "value": "2"},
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
                "pending_interrupt_reason": (
                    f"转出 {known_out} {from_cur}（{account.name} 扣款）。"
                    f"到账金额是多少（{dest_cur}）？"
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
                "pending_interrupt_reason": (
                    f"到账 {raw_in} {dest_cur}（{to_account.name} 入账）。"
                    f"转出金额是多少（{from_cur}）？"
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


def _refund_option(tx: Transaction) -> dict:
    label = [f"#{tx.id}", tx.txn_date.strftime("%m-%d")]
    if tx.title or tx.merchant:
        label.append(tx.title or tx.merchant)
    label.append(f"{tx.original_amount:g} {tx.currency}")
    return {"label": " · ".join(label), "value": f"#{tx.id}"}


def _refund_confirm_interrupt(db, data: dict, original: Transaction) -> dict:
    """One yes/no round showing the net effect before anything is written.
    Same-currency refunds net in the ORIGINAL's currency (rate-independent);
    a cross-currency refund previews against the original converted at the
    live rate (≈)."""
    # an unstated currency means the money returns on the same rail: default
    # to the original's currency BEFORE previewing — otherwise the preview
    # nets one denomination while the record books another (ledger default)
    if not (data.get("currency") or "").strip():
        data["currency"] = original.currency
    amt = float(data.get("amount") or 0)
    refund_cur = (data.get("currency") or "").upper()
    orig_cur = (original.currency or "").upper() or (refund_cur or "")
    sum_orig, _sum_base, all_same = refund_legs(db, original)
    label = original.title or original.merchant or "原支出"
    header = (
        f"#{original.id} {original.txn_date:%Y-%m-%d} {label} "
        f"{original.original_amount:g} {original.currency}"
    )
    if all_same and refund_cur == orig_cur:
        net = float(original.original_amount) - float(sum_orig) - amt
        detail = f"本次退款 {amt:g} {refund_cur}，冲减后净支出 {net:g} {orig_cur}（原币差额，与汇率无关）"
        if net < 0:
            detail += "；⚠️ 超出未退部分，确认时会被拒绝"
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
            detail = (
                f"本次退款 {amt:g} {refund_cur}，冲减后净支出 "
                f"{'≈ ' if approx else ''}{net:g} {orig_cur}（按实时汇率折算比）"
            )
        else:
            detail = f"本次退款 {amt:g} {refund_cur}（实时汇率不可用，净额到记账时按你确认的汇率折算）"
    return {
        "pending_interrupt_reason": f"退款冲减这笔支出？\n{header}\n{detail}",
        "interrupt_payload": {
            "options": [
                {"label": "✅ 确认冲减", "value": "确认"},
                {"label": "取消", "value": "取消"},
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


def _refund_prepare(state: LedgerGraphState, data: dict) -> dict | None:
    """Resolve + confirm the original expense for a refund (HITL rounds
    included). Returns an interrupt/abort dict, or None when ``data`` carries
    a confirmed ``refund_target_id`` — the execute block then records the
    linked txn. Deterministic throughout: explicit #id, else candidate
    scoring; unique hit confirms once, picks from options count as confirmed."""
    text = (state.get("text") or "").strip()
    user_choice = data.get("user_choice")

    # confirmed once → never re-ask: intermediate HITL (currency mismatch)
    # interrupts the flow, and every resume would otherwise hijack the
    # mismatch answer with a fresh confirm round (observed ping-pong loop)
    if data.get("refund_confirmed") and data.get("refund_target_id"):
        return None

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
            return {"reply": "已取消，这笔退款没有记录。"}

    ref = (data.get("original_ref") or "").strip()
    m = re.fullmatch(r"#(\d+)", ref)

    db = _get_session()
    try:
        user_id = state.get("user_id")
        ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": "你还没有账本。请先创建账本：告诉我名称和货币，例如「创建账本 日常 HKD」"}
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return {"reply": f"账本 #{ledger_id} 不存在或不属于你，请重试或先切换账本。"}

        if m:
            try:
                original = resolve_refund_original(db, user_id, int(m.group(1)), ledger_id)
            except HTTPException as exc:
                return {
                    "reply": f"❌ {exc.detail} 请确认序号，或描述原支出（商户/日期/金额）。",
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
            return _refund_confirm_interrupt(db, data, original)

        if user_choice == "refund_confirm" and data.get("refund_target_id"):
            # ambiguous confirm answer — re-show the round
            try:
                original = resolve_refund_original(
                    db, user_id, int(data["refund_target_id"]), ledger_id
                )
            except HTTPException as exc:
                return {"reply": f"❌ {exc.detail} 这笔退款没有记录。"}
            return _refund_confirm_interrupt(db, data, original)

        candidates = search_refund_candidates(
            db, user_id, ledger_id, ref, Decimal(str(data.get("amount") or 0)),
            (data.get("currency") or "").upper() or None,
        )
        if not candidates:
            if (state.get("asked_count") or 0) >= 2:
                return {
                    "reply": "还是没匹配到。请直接回交易序号（如 #12，可先问「最近的大额支出」），或换个说法描述那笔支出。"
                }
            return {
                "pending_interrupt_reason": "没找到匹配的原支出。是哪笔？回复序号（如 #12）或说说特征（商户/日期/金额）",
                "intent": "record_transaction",
                "preliminary_data": {**data, "user_choice": "refund_pick"},
            }
        if len(candidates) == 1:
            return _refund_confirm_interrupt(db, data, candidates[0])
        return {
            "pending_interrupt_reason": "退款对应哪笔支出？",
            "interrupt_payload": {"options": [_refund_option(t) for t in candidates]},
            "intent": "record_transaction",
            "preliminary_data": {**data, "user_choice": "refund_pick"},
        }
    finally:
        db.close()

