"""Shared kernel of the two reconcile action rounds (PDF statement & tabular import).

Both nodes park the same "actions" payload shape (missing/fixes/fills keyed by
spreadsheet letters) and parse replies with the same token grammar; this module
owns that grammar, the confirm-gated fix/fill executors, and per-currency ledger
resolution. Leaf module — imports neither node, so both import it at top level
(the old statements↔ledger_import lazy-import cycle is gone). Domain
differences (fx-transfer verbs, chunk walk, pagination, month grammar) stay in
their nodes.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime

from sqlalchemy import func

from app.agent.i18n import LIST_SEP, fold_script, tr
from app.agent.tools.transactions_tools import (
    _get_session,
    delete_transaction,
    update_transaction,
)
from app.models.ledger import Ledger
from app.models.transaction import Transaction

# ── action-round grammar ───────────────────────────────────────────────

_ACTION_NUM = re.compile(r"^(\d+)(?:-(\d+))?$")
_ACTION_FIX = re.compile(r"^([改删转]?)([A-Z]+)$")
_ACTION_FILL = re.compile(r"^填([A-Z]+)$")
# EN twins (pin 4): ignore/skip the round, all = 全部补记
_IGNORE_WORDS = frozenset({"忽略", "忽略本次", "不用了", "ignore", "skip"})
_ALL_RECORD_WORDS = frozenset({"全部补记", "全部", "all"})


def _parse_actions(text: str, payload: dict) -> dict:
    """Parse the user's action reply against the parked payload.

    Returns {missing: set[int], fixes: dict[key→verb], fills: set[str],
    ignore: bool, bad: list[str]} — indices are 1-based over payload["missing"].
    """
    missing: set[int] = set()
    fixes: dict[str, str] = {}
    fills: set[str] = set()
    bad: list[str] = []
    ignore = False
    total = len(payload.get("missing") or [])
    fill_keys = {f.get("key") for f in (payload.get("fills") or [])}

    tokens = re.split(r"[\s,，]+", (text or "").strip())
    for tok in tokens:
        if not tok:
            continue
        # fold for matching only (刪B→删B, 補→补): bad-token errors echo the
        # user's ORIGINAL spelling. Word sets compare case-insensitively; the
        # letter-keyed regexes keep case (改A/删B/填C keys are uppercase).
        cmp = fold_script(tok)
        if cmp.lower() in _IGNORE_WORDS:
            ignore = True
        elif cmp.lower() in _ALL_RECORD_WORDS:
            missing.update(range(1, total + 1))
        elif m := _ACTION_NUM.match(cmp):
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            if 1 <= a <= b <= total:
                missing.update(range(a, b + 1))
            else:
                bad.append(tok)
        elif m := _ACTION_FIX.match(cmp):
            # a bare letter (no verb) executes the item's suggested verb;
            # naming a FILL item fills it — the pools are disjoint
            key, verb = m.group(2), m.group(1)
            if not verb and key in fill_keys:
                fills.add(key)
            else:
                fixes[key] = verb
        elif m := _ACTION_FILL.match(cmp):
            fills.add(m.group(1))
        else:
            bad.append(tok)
    return {"missing": missing, "fixes": fixes, "fills": fills, "ignore": ignore, "bad": bad}


# ── action-round building blocks (shared by both executors) ────────────

def _action_round_interrupt(reason: str, asked: int, preliminary: dict,
                            options: list[dict] | None = None) -> dict:
    """Re-park an action round: asked+1, payload back into pending, fresh
    quick-reply options. options=None keeps the round button-less (the
    ignore-mixed guard re-parks without options)."""
    interrupt: dict = {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": preliminary,
        "pending_interrupt_reason": reason,
    }
    if options is not None:
        interrupt["interrupt_payload"] = {"options": options}
    return interrupt


def _mixed_ignore_interrupt(parsed: dict, asked: int, payload: dict,
                            lang: str = "zh") -> dict | None:
    """「忽略」mixed with real ops → nothing executed, round re-parked.
    None when ignore stands alone (the caller handles the clean exit)."""
    if parsed["ignore"] and (parsed["missing"] or parsed["fixes"] or parsed["fills"]):
        return _action_round_interrupt(tr(lang, "rc.mixed_ignore"), asked, payload)
    return None


def _validate_fill_keys(parsed: dict, fills: dict, errors: list[str],
                        lang: str = "zh") -> None:
    for key in parsed["fills"]:
        if key not in fills:
            errors.append(tr(lang, "rc.no_such_item", key=key))


def _run_fix_actions(parsed: dict, fixes: dict, uid: int,
                     lines: list[str], errors: list[str], done_fixes: set,
                     fx_recorder=None, fx_ledger_for=None, lang: str = "zh") -> None:
    """改/删 fixes through the standard update/delete channel; with
    fx_recorder (statement domain only), 转 fx-transfer suggestions book as
    cross-currency transfers. Verb/kind mismatches were already reported by
    the caller's validation pass — skipped here, never re-asked."""
    for key, verb in parsed["fixes"].items():
        item = fixes.get(key)
        if item is None:
            continue
        kind = item["kind"]
        if fx_recorder is not None:
            valid = (
                (verb == "改" and kind not in ("duplicate", "fx_transfer"))
                or (verb == "删" and kind == "duplicate")
                or (verb == "转" and kind == "fx_transfer")
            )
        else:
            valid = ((verb == "改" and kind != "duplicate")
                     or (verb == "删" and kind == "duplicate"))
        if not valid:
            continue  # already reported above
        if verb == "转":
            ok, tx_id = fx_recorder(item["fix"], uid, fx_ledger_for)
            if ok:
                done_fixes.add(key)
                lines.append(tr(lang, "rc.fx_transferred", key=key, tx_id=tx_id, detail=item["detail"]))
            else:
                errors.append(tr(lang, "rc.fx_transfer_failed", key=key))
            continue
        fix = dict(item["fix"])
        fix["txn_id"] = item["txn_id"]
        ok, detail = _apply_fix(fix, uid)
        if ok:
            done_fixes.add(key)
            verb_cn = tr(lang, "rc.fix_deleted") if kind == "duplicate" else tr(lang, "rc.fix_corrected")
            lines.append(f"{verb_cn} {key}：#{item['txn_id']} {item['detail']}")
        else:
            errors.append(tr(lang, "rc.fix_failed", key=key, detail=detail))


def _run_fill_actions(parsed: dict, fills: dict, uid: int,
                      lines: list[str], errors: list[str], done_fills: set,
                      lang: str = "zh") -> None:
    """Confirm-gated merchant fills: fill mode writes the merchant field,
    note mode appends 账单商户 to notes."""
    for key in parsed["fills"]:
        item = fills.get(key)
        if item is None:
            continue
        ok, tx_id = _apply_fill(item, uid)
        if ok:
            done_fills.add(key)
            action = tr(lang, "rc.fill_done") if item["mode"] == "fill" else tr(lang, "rc.fill_note_done")
            lines.append(tr(lang, "rc.fill_line", key=key, action=action, tx_id=tx_id))
        else:
            errors.append(tr(lang, "rc.fill_failed", key=key))


def _remaining_items(payload: dict, done_missing: set, done_fixes: set,
                     done_fills: set) -> tuple[list, list, list]:
    """Payload items minus this round's confirmed successes — the next
    round's actionable surface."""
    missing = [m for i, m in enumerate(payload.get("missing") or [], 1) if i not in done_missing]
    fixes = [f for f in payload.get("fixes") or [] if f["key"] not in done_fixes]
    fills = [f for f in payload.get("fills") or [] if f["key"] not in done_fills]
    return missing, fixes, fills


def _remaining_parts(remaining_missing: list, remaining_fixes: list,
                     remaining_fills: list, *, numbered: bool = False,
                     lang: str = "zh") -> list[str]:
    """剩余可操作 summary segments; numbered adds the 1-N index range the
    statement round advertises (import rounds paginate instead)."""
    parts = []
    if remaining_missing:
        rng = tr(lang, "rc.remain_range", n=len(remaining_missing)) if numbered else ""
        parts.append(tr(lang, "rc.remain_missing", n=len(remaining_missing), range=rng))
    if remaining_fixes:
        parts.append(tr(lang, "rc.remain_fixes",
                        keys=LIST_SEP[lang].join(f["key"] for f in remaining_fixes)))
    if remaining_fills:
        parts.append(tr(lang, "rc.remain_fills",
                        keys=LIST_SEP[lang].join(f["key"] for f in remaining_fills)))
    return parts


# ── confirm-gated executors ────────────────────────────────────────────

def _apply_fix(fix: dict, uid: int) -> tuple[bool, str]:
    """One confirm-gated fix. Amount/currency/date go through the standard
    update tool (base recompute + ownership); account moves are a direct
    column update; duplicates delete."""
    def _tool_ok(raw: str) -> bool:
        try:
            return bool(json.loads(raw).get("ok"))
        except (json.JSONDecodeError, AttributeError):
            return False

    if "delete" in fix:
        r = delete_transaction.invoke({"tx_id": fix["delete"], "user_id": uid})
        return _tool_ok(r), r
    if "account_id" in fix:
        db = _get_session()
        try:
            tx = db.get(Transaction, fix.get("txn_id"))
            if not tx or tx.user_id != uid:
                return False, f"Transaction not found"
            tx.account_id = fix["account_id"]
            db.commit()
            return True, f"#{tx.id}"
        except Exception as e:
            db.rollback()
            return False, str(e)
        finally:
            db.close()
    args = {"tx_id": fix.get("txn_id"), "user_id": uid}
    if "type" in fix:
        args["tx_type"] = fix["type"]
    if "currency" in fix:
        args["currency"] = fix["currency"]
    if "original_amount" in fix:
        args["original_amount"] = float(fix["original_amount"])
    if "txn_date" in fix:
        args["txn_date"] = (fix["txn_date"].isoformat()
                            if isinstance(fix["txn_date"], datetime) else fix["txn_date"])
    r = update_transaction.invoke(args)
    return _tool_ok(r), r


def _apply_fill(fill: dict, uid: int) -> tuple[bool, int]:
    db = _get_session()
    try:
        tx = db.get(Transaction, fill["txn_id"])
        if not tx or tx.user_id != uid:
            return False, 0
        if fill["mode"] == "fill":
            tx.merchant = fill["merchant"][:120]
        else:  # keep both spellings — the record's own label stays untouched
            extra = f"账单商户: {fill['merchant']}"
            tx.notes = f"{tx.notes} | {extra}" if tx.notes else extra
        db.commit()
        return True, tx.id
    except Exception:
        db.rollback()
        return False, 0
    finally:
        db.close()


# ── per-currency ledger resolution ─────────────────────────────────────

def func_lower_name(text: str):
    return func.lower(Ledger.name) == (text or "").strip().lower()


def _ledger_answer_or_rescan(db, uid: int, note: str, pending: str | None):
    """Ledger named by the reply; on a name miss, a unique same-currency
    ledger created AFTER the ask (「已新建」 via the UI) — name matching
    alone can never discover it. Ambiguous (several same-currency) stays
    None and keeps asking."""
    answered = db.query(Ledger).filter(Ledger.owner_id == uid,
                                       func_lower_name(note)).first()
    if answered is None and pending:
        same = [lg for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all()
                if (lg.currency or "").upper() == (pending or "").upper()]
        if len(same) == 1:
            answered = same[0]
    return answered


def _ledger_ask_for(db, uid: int, currencies: list[str], lang: str = "zh"):
    """Re-ask for the first still-unresolved currency in a ledger round."""
    if not currencies:
        return None
    by_cur: dict[str, list[Ledger]] = defaultdict(list)
    for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all():
        by_cur[(lg.currency or "").upper()].append(lg)
    cur = currencies[0]
    lgs = by_cur.get(cur, [])
    all_ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
    if lgs:
        names = LIST_SEP[lang].join(l.name for l in lgs)
        msg = tr(lang, "rc.ask_ledger_have", cur=cur, names=names)
        options = [{"label": l.name, "value": l.name} for l in lgs[:6]]
    else:
        names = LIST_SEP[lang].join(l.name for l in all_ledgers[:10]) or tr(lang, "rc.no_ledgers")
        msg = tr(lang, "rc.ask_ledger_missing", cur=cur, names=names)
        options = [{"label": l.name, "value": l.name} for l in all_ledgers[:6]]
    return {
        "intent": "parse_statement",
        "pending_interrupt_reason": msg,
        "interrupt_payload": {"options": options},
    }


def _resolve_statement_ledgers(
    db, uid: int, currencies: list[str], lang: str = "zh",
) -> tuple[dict[str, int], dict | None]:
    """Ledger per statement currency, decoupled from the ACTIVE ledger.

    Unique same-currency ledger wins silently; zero or several → an ask
    interrupt for the FIRST problem currency (asked_count loop covers the
    rest). Returns (ledgers, interrupt_or_None)."""
    by_cur: dict[str, list[Ledger]] = defaultdict(list)
    for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all():
        by_cur[(lg.currency or "").upper()].append(lg)

    ledgers: dict[str, int] = {}
    for cur in currencies:
        lgs = by_cur.get(cur, [])
        if len(lgs) == 1:
            ledgers[cur] = lgs[0].id
        elif len(lgs) > 1:
            names = LIST_SEP[lang].join(l.name for l in lgs)
            return ledgers, {
                "intent": "parse_statement",
                "pending_interrupt_reason": tr(lang, "rc.ask_ledger_have", cur=cur, names=names),
                "interrupt_payload": {"options": [
                    {"label": l.name, "value": l.name} for l in lgs[:6]
                ]},
            }
    missing = [c for c in currencies if c not in ledgers]
    if missing:
        cur = missing[0]
        all_ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
        names = LIST_SEP[lang].join(l.name for l in all_ledgers[:10]) or tr(lang, "rc.no_ledgers")
        return ledgers, {
            "intent": "parse_statement",
            "pending_interrupt_reason": tr(lang, "rc.ask_ledger_missing", cur=cur, names=names),
            "interrupt_payload": {"options": [
                {"label": l.name, "value": l.name} for l in all_ledgers[:6]
            ]},
        }
    return ledgers, None


# ── key helpers ────────────────────────────────────────────────────────

def _num_key(s: str | None) -> str:
    """Comparison key for card/account numbers: spaces AND dashes out —
    "123-456789-001" == "123456789001" == "4557 2810…" variants."""
    return re.sub(r"[\s-]", "", (s or "").strip().upper())


def _letter_keys(count: int) -> list[str]:
    """A..Z, AA..AZ, BA.. — spreadsheet columns; a busy month's fill
    candidates alone can exceed 26, and an exhausted pool used to crash the
    report (StopIteration)."""
    keys = []
    n = 0
    while len(keys) < count:
        n += 1
        s, k = "", n
        while k:
            k, r = divmod(k - 1, 26)
            s = chr(65 + r) + s
        keys.append(s)
    return keys
