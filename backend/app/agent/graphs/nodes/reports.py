"""Report & budget handler nodes — period summaries and budget set/advice/status."""

import json
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func

from app.agent.graphs.extractors import (
    _months_back_start,
    _resolve_duration_window,
    _resolve_period_fields,
    period_is_vague,
)
from app.agent.graphs.resolvers import _resolve_ledger
from app.agent.graphs.nodes.transactions import _user_ledgers
from app.agent.i18n import LIST_SEP, lang_of, ledger_names, tr
from app.agent.graphs.utils import _CURRENCY_ALIASES
from app.agent.observability import observe_query
from app.agent.state import LedgerGraphState
from app.agent.tools.budget_tools import (
    get_budget_status_tool,
    recommend_category_split_tool,
    set_budget_tool,
)
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType
from app.services.exchange_rate import get_rate
from app.services.expense_stats import category_display_name
from app.services.refunds import refunds_by_original_window
from app.services.proxy import PROXY_INCOME_CATEGORY_NAME, proxy_settlement_window

# beyond ±10% vs the monthly average a category counts as "changed"
INSIGHT_PCT_THRESHOLD = 10.0

# Quick options for the vague-period (目前/最近) clarify. Typing any concrete
# range stays available; enum-unreachable answers (上个月/8月/起止日) are
# delegated by the summary node to report_period_node. Values are phrases
# the user would type (zh: deterministic parse; en: extractor handles).
def _period_clarify_options(lang: str) -> list[dict]:
    return [
        {"label": tr(lang, "report.opt_3m"), "value": "last 3 months" if lang == "en" else "近三个月"},
        {"label": tr(lang, "report.opt_month"), "value": "this month" if lang == "en" else "本月"},
        {"label": tr(lang, "report.opt_last_month"), "value": "last month" if lang == "en" else "上个月"},
        {"label": tr(lang, "report.opt_year"), "value": "this year" if lang == "en" else "今年"},
    ]


def _vague_period_result(intent: str, data: dict, lang: str) -> dict:
    return {
        "intent": intent,
        "preliminary_data": data,
        "pending_interrupt_reason": tr(lang, "report.vague_ask"),
        "interrupt_payload": {"options": _period_clarify_options(lang)},
    }


def _summary_expressible(r: dict, today: date) -> bool:
    """Can the summary period enum (today/week/month/year/3m) render this
    deterministic window exactly? False → delegate to report_period_node."""
    t = r.get("type")
    if not t:
        return True
    if t == "monthly":
        return str(r.get("period")) == today.strftime("%Y%m")
    if t == "annual":
        return str(r.get("period")) == str(today.year)
    if r.get("end_date") != today.isoformat():
        return False
    return r.get("start_date") in {
        today.isoformat(),                          # today
        today.replace(day=1).isoformat(),           # month
        _months_back_start(today, 3).isoformat(),   # 3m
        today.replace(month=1, day=1).isoformat(),  # year
    }


def _resolve_report_ledger(state: LedgerGraphState, data: dict) -> tuple[dict | None, str]:
    """Which ledger a report runs on: data["target_ledger"] when the user
    names one (「账本 日币」「台湾游的账单」), else the last report's ledger
    when this is an immediate follow-up to it (state["last_report_ledger"],
    injected only while fresh), else the active ledger.

    A targeted report is a READ, never a switch — users.last_ledger_id stays
    untouched. Returns (ledger {id,name,currency} | None, error reply);
    currency aliases (「日元」→ JPY ledger) resolve when exactly one user
    ledger matches."""
    ledgers = _user_ledgers(state.get("user_id"))
    lang = lang_of(state)
    current_id = state.get("current_ledger_id")
    current = next((l for l in ledgers if l["id"] == current_id), None)
    if current is None and current_id is not None:
        current = {"id": current_id,
                   "name": state.get("current_ledger_name") or tr(lang, "report.current_label"),
                   "currency": state.get("current_ledger_currency") or ""}
    target = (data.get("target_ledger") or "").strip()
    if not target or not ledgers:
        # immediate follow-up to a report (「那上周呢」「其它包括哪些」) keeps
        # that report's ledger scope — deterministic, not classifier-extracted;
        # only while the ledger still exists (it may be deleted inside the
        # freshness window) and there is something to resolve against
        inherited = state.get("last_report_ledger") or {}
        if any(l["id"] == inherited.get("id") for l in ledgers):
            observe_query("ledger-resolved",
                          {"target": target, "source": "inherit-last-report"},
                          {"ledger_id": inherited["id"],
                           "ledger_name": inherited.get("name") or "",
                           "currency": inherited.get("currency") or ""})
            return {"id": inherited["id"],
                    "name": inherited.get("name") or "",
                    "currency": inherited.get("currency") or ""}, ""
        if current is None:
            return None, tr(lang, "report.no_active_ledger")
        observe_query("ledger-resolved",
                      {"target": target, "source": "current-ledger"},
                      {"ledger_id": current["id"],
                       "ledger_name": current["name"],
                       "currency": current["currency"]})
        return current, ""
    led, reason = _resolve_ledger(ledgers, target, None)
    source = f"target:{reason}" if led is not None else None
    if led is None:
        # 「日元/日币」 as a currency alias: unique-currency match among the
        # user's ledgers (name-based fuzzy already missed, e.g. 日元 vs 日币)
        code = _CURRENCY_ALIASES.get(target.lower()) or (
            target.upper() if len(target) == 3 and target.isalpha() else None
        )
        if code:
            led, reason = _resolve_ledger(ledgers, None, code)
            if led is not None:
                source = "target:currency-alias"
            if led is None and reason == "ambiguous":
                same = LIST_SEP[lang].join(l["name"] for l in ledgers if (l["currency"] or "").upper() == code)
                return None, tr(lang, "report.two_same_currency", code=code, names=same)
    if led is None:
        return None, tr(lang, "report.ledger_not_found", target=target,
                        names=ledger_names(ledgers, lang))
    observe_query("ledger-resolved",
                  {"target": target, "source": source},
                  {"ledger_id": led["id"], "ledger_name": led["name"],
                   "currency": led["currency"]})
    return led, ""


def _category_monthly_avg(db, ledger_id: int, report_start: datetime) -> dict[str, float]:
    """Per-category monthly average over the 90 days BEFORE the report month.
    The report month itself is excluded — it must not inflate its own baseline."""
    done = observe_query("category-baseline-query", {
        "ledger_id": ledger_id,
        "txn_date_from": (report_start - timedelta(days=90)).isoformat(),
        "txn_date_to": report_start.isoformat(),
    })
    rows = (
        db.query(Category.name, func.sum(Transaction.base_amount))
        .join(Transaction, Transaction.category_id == Category.id)
        .filter(
            Transaction.ledger_id == ledger_id,
            Transaction.type == TransactionType.expense,
            Transaction.txn_date >= report_start - timedelta(days=90),
            Transaction.txn_date < report_start,
        )
        .group_by(Category.name)
        .all()
    )
    avgs = {name: float(total or 0) / 3.0 for name, total in rows}
    done({"monthly_averages": avgs})
    return avgs


def _delta_note(amt: float, avg: float, lang: str) -> str:
    """Per-line comparison suffix; empty when the category has no baseline."""
    if avg <= 0:
        return ""
    pct = (amt - avg) / avg * 100
    if pct > INSIGHT_PCT_THRESHOLD:
        return tr(lang, "report.delta_up", avg=f"{avg:,.0f}", pct=f"{pct:.0f}")
    if pct < -INSIGHT_PCT_THRESHOLD:
        return tr(lang, "report.delta_down", avg=f"{avg:,.0f}", pct=f"{-pct:.0f}")
    return tr(lang, "report.delta_flat")


async def report_summary_node(state: LedgerGraphState) -> dict:
    lang = lang_of(state)
    data = state.get("preliminary_data", {})
    text = state.get("text") or ""
    today = date.today()
    if period_is_vague(text):
        # answers_pending=False → gate judged this an unrelated new topic:
        # ask again rather than silently cashing it in as the 3m default
        resuming = state.get("pending_question") and state.get("answers_pending") is not False
        if resuming:
            data["period"] = "3m"  # asked once, answer still vague — documented default
        else:
            return _vague_period_result("report_summary", data, lang)
    else:
        r = _resolve_period_fields(text, today)
        if not _summary_expressible(r, today):
            data.update(r)
            return await report_period_node({**state, "preliminary_data": data})

    period = data.get("period", "month")
    now = datetime.utcnow()
    month1 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # 近三个月：上上月1号起（本月 + 前两个月起始，对齐月度口径）
    month3 = ((month1 - timedelta(days=1)).replace(day=1) - timedelta(days=1)).replace(day=1)
    starts = {"today": now.replace(hour=0,minute=0,second=0,microsecond=0),
              "week": (now-timedelta(days=now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0),
              "month": month1,
              "3m": month3,
              "year": now.replace(month=1,day=1,hour=0,minute=0,second=0,microsecond=0)}
    start = starts.get(period)

    led, err = _resolve_report_ledger(state, data)
    if err:
        return {"reply": err}
    led_id, ledger_cur = led["id"], led["currency"]
    scope_note = tr(lang, "report.scope_note", name=led["name"]) if led["id"] != state.get("current_ledger_id") else ""
    try:
        display_cur, fx = _display_fx(data, ledger_cur, lang)
    except ValueError as e:
        return {"reply": str(e)}

    db = _get_session()
    try:
        # refunds re-enter below via refunds_by_original_window (restatement:
        # they lower the ORIGINAL's window, not the refund-date window)
        q = db.query(Transaction).filter(
            Transaction.ledger_id == led_id,
            Transaction.type != TransactionType.refund,
        )
        if start:
            q = q.filter(Transaction.txn_date >= start)
        include_off_book = bool(data.get("include_off_book"))
        done = observe_query("report-summary-query", {
            "ledger_id": led_id,
            "period": period,
            "txn_date_from": start.isoformat() if start else None,
            "txn_date_to": None,
            "include_off_book": include_off_book,
            "display_currency": display_cur,
            "fx": fx,
        })
        if not include_off_book:
            # off-book payers (公司卡/代付…) are not the user's spending —
            # surface the excluded amount instead of silently dropping it
            q = (
                q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(False))
            )
        txs = q.all()
        inc = sum(float(t.base_amount) * fx for t in txs if t.type == TransactionType.income)
        exp = sum(float(t.base_amount) * fx for t in txs if t.type == TransactionType.expense)
        refunds = refunds_by_original_window(
            db, start, None, None if include_off_book else False, ledger_id=led_id
        )
        exp -= sum(float(t.base_amount) * fx for t in refunds)
        # proxy settlement (PROXY §5.3): the derived surplus joins income, the
        # closed advance's shortfall joins expense — same ledger scope, so
        # base_currency == ledger currency and fx converts like any leg
        surplus_rows, shortfall_rows = proxy_settlement_window(
            db, start, None, None if include_off_book else False, ledger_id=led_id
        )
        inc += sum(float(s) * fx for _leg, s in surplus_rows)
        exp += sum(float(gap) * fx for _adv, gap in shortfall_rows)
        cnt = len(txs) + len(refunds)
        lc = display_cur
        off_note = ""
        if not include_off_book:
            off_q = db.query(Transaction).filter(
                Transaction.ledger_id == led_id,
                Transaction.type == TransactionType.expense,
            )
            if start:
                off_q = off_q.filter(Transaction.txn_date >= start)
            off_q = (
                off_q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(True))
            )
            off_exp = sum(float(t.base_amount) * fx for t in off_q.all())
            off_exp -= sum(
                float(t.base_amount) * fx
                for t in refunds_by_original_window(db, start, None, True, ledger_id=led_id)
            )
            if off_exp:
                off_note = tr(lang, "report.off_book_note", amount=f"{off_exp:,.2f}", currency=lc)
        done({"income": inc, "expense": exp, "net": inc - exp, "count": cnt,
              "off_book_expense_excluded": off_exp if not include_off_book else None})
        fx_note = tr(lang, "report.fx_note", ledger_cur=ledger_cur, rate=f"{fx:.4f}", display_cur=display_cur) if fx != 1.0 else ""
        # report_ledger: runtime stores it in session memory so the next
        # message can inherit this report's ledger scope deterministically
        labels = {k: tr(lang, f"report.p_{k}") for k in ("today", "week", "month", "year", "3m", "all")}
        summary_lines = [
            tr(lang, "report.summary_title", period=labels.get(period, period), scope=scope_note, fx=fx_note),
            tr(lang, "report.income_line", amount=f"{inc:,.2f}", currency=lc),
            tr(lang, "report.expense_line", amount=f"{exp:,.2f}", currency=lc),
            tr(lang, "report.net_line", amount=f"{inc-exp:+,.2f}", currency=lc),
            tr(lang, "report.count_line", n=cnt) + off_note,
        ]
        return {"reply": "\n".join(summary_lines),
                "report_ledger": {"id": led_id, "name": led["name"], "currency": ledger_cur}}
    finally:
        db.close()


def _parse_ymd(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def _parse_year(period: object) -> int | None:
    if not isinstance(period, str) or len(period) < 4 or not period[:4].isdecimal():
        return None
    year = int(period[:4])
    return year if year >= 1 else None


def _parse_ym(period: object) -> tuple[int, int] | None:
    if not isinstance(period, str) or len(period) < 6 or not period[:6].isdecimal():
        return None
    year, month = int(period[:4]), int(period[4:6])
    if year >= 1 and 1 <= month <= 12:
        return year, month
    return None


def _display_fx(data: dict, ledger_currency: str | None, lang: str = "zh") -> tuple[str, float]:
    """Resolve a report's display currency → (display_currency, rate).
    No request → (ledger_currency, 1.0). Raises ValueError with a
    user-facing message for a malformed code, a missing ledger currency,
    or an unavailable rate — never a half-converted report."""
    ledger_currency = ledger_currency or ""
    requested = data.get("display_currency")
    if not requested:
        return ledger_currency, 1.0
    display = str(requested).strip().upper()
    # isascii: 「人民币」.isalpha() is True — 3 CJK chars must not reach get_rate
    if len(display) != 3 or not (display.isascii() and display.isalpha()):
        raise ValueError(tr(lang, "report.bad_currency_code", requested=requested))
    if not ledger_currency:
        raise ValueError(tr(lang, "report.no_ledger_for_fx"))
    if display == ledger_currency.upper():
        return ledger_currency, 1.0
    rate = get_rate(ledger_currency, display)
    if rate is None:
        raise ValueError(tr(lang, "report.fx_unavailable", from_cur=ledger_currency, to_cur=display, ledger_cur=ledger_currency))
    return display, rate


async def report_period_node(state: LedgerGraphState) -> dict:
    lang = lang_of(state)
    data = state.get("preliminary_data", {})
    text = state.get("text") or ""
    if period_is_vague(text):
        resuming = state.get("pending_question") and state.get("answers_pending") is not False
        if resuming:
            data.update(_resolve_duration_window("近三个月", date.today()))
        else:
            return _vague_period_result("report_period", data, lang)

    period = data.get("period") or datetime.utcnow().strftime("%Y%m")
    report_type = data.get("type") or "monthly"

    led, err = _resolve_report_ledger(state, data)
    if err:
        return {"reply": err}
    led_id, ledger_cur = led["id"], led["currency"]
    scope_note = tr(lang, "report.scope_note", name=led["name"]) if led["id"] != state.get("current_ledger_id") else ""
    try:
        display_cur, fx = _display_fx(data, ledger_cur, lang)
    except ValueError as e:
        return {"reply": str(e)}

    db = _get_session()
    try:
        # Window depends on type: custom end date is inclusive through EOD
        if report_type == "custom":
            start = _parse_ymd(data.get("start_date"))
            end = _parse_ymd(data.get("end_date"))
            if start is None or end is None:
                return {"reply": tr(lang, "report.custom_unparsed")}
            if start > end:
                return {"reply": tr(lang, "report.custom_order", start=f"{start:%Y-%m-%d}", end=f"{end:%Y-%m-%d}")}
            start_dt = start
            end_dt = end.replace(hour=23, minute=59, second=59)
            title = tr(lang, "report.title_custom", start=f"{start:%Y-%m-%d}", end=f"{end:%Y-%m-%d}")
        elif report_type == "annual":
            year = _parse_year(period)
            if year is None:
                return {"reply": tr(lang, "report.year_unparsed")}
            start_dt = datetime(year, 1, 1)
            end_dt = datetime(year, 12, 31, 23, 59, 59)
            title = tr(lang, "report.title_annual", year=year)
        elif report_type == "monthly":
            ym = _parse_ym(period)
            if ym is None:
                return {"reply": tr(lang, "report.month_unparsed")}
            year, month = ym
            end_day = monthrange(year, month)[1]
            start_dt = datetime(year, month, 1)
            end_dt = datetime(year, month, end_day, 23, 59, 59)
            title = tr(lang, "report.title_monthly", year=year, month=month)
        else:
            return {"reply": tr(lang, "report.type_unsupported", report_type=report_type)}

        include_off_book = bool(data.get("include_off_book"))
        done = observe_query("report-period-query", {
            "ledger_id": led_id,
            "period": period,
            "report_type": report_type,
            "txn_date_from": start_dt.isoformat(),
            "txn_date_to": end_dt.isoformat(),
            "include_off_book": include_off_book,
            "display_currency": display_cur,
            "fx": fx,
        })
        q = db.query(Transaction).filter(
            Transaction.ledger_id == led_id,
            Transaction.type != TransactionType.refund,
            Transaction.txn_date >= start_dt,
            Transaction.txn_date <= end_dt,
        )
        if not include_off_book:
            q = (
                q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(False))
            )
        txs = q.all()

        inc = sum(float(t.base_amount) * fx for t in txs if t.type == TransactionType.income)
        exp = sum(float(t.base_amount) * fx for t in txs if t.type == TransactionType.expense)
        # refunds by the ORIGINAL's window; end is inclusive here (<= end_dt),
        # so the exclusive helper gets one microsecond past it
        refunds = refunds_by_original_window(
            db, start_dt, end_dt + timedelta(microseconds=1),
            None if include_off_book else False, ledger_id=led_id,
        )
        exp -= sum(float(t.base_amount) * fx for t in refunds)
        # proxy settlement: surplus lands the crossing repayment leg's month,
        # shortfall lands the advance's month (restatement) — both derived,
        # no extra count (PROXY §5.3)
        surplus_rows, shortfall_rows = proxy_settlement_window(
            db, start_dt, end_dt + timedelta(microseconds=1),
            None if include_off_book else False, ledger_id=led_id,
        )
        proxy_surplus = sum(float(s) * fx for _leg, s in surplus_rows)
        proxy_shortfall = sum(float(gap) * fx for _adv, gap in shortfall_rows)
        inc += proxy_surplus
        exp += proxy_shortfall
        cnt = len(txs) + len(refunds)
        done({"income": inc, "expense": exp, "net": inc - exp, "count": cnt})

        # Category breakdown
        cat_spending = defaultdict(float)
        for t in txs:
            if t.type == TransactionType.expense:
                cat_spending[category_display_name(t.category)] += float(t.base_amount) * fx
        for t in refunds:
            # dimension comes from the ORIGINAL (restatement), never the snapshot
            cat_spending[category_display_name(t.refunded_txn.category)] -= float(t.base_amount) * fx

        lc = display_cur
        avg_by_cat = {name: avg * fx for name, avg in _category_monthly_avg(db, led_id, start_dt).items()}
        # baselines are MONTHLY averages — compare against a per-month rate, not the raw window sum
        window_months = max(1, round(((end_dt - start_dt).days + 1) / 30.44))
        fx_note = tr(lang, "report.fx_note", ledger_cur=ledger_cur, rate=f"{fx:.4f}", display_cur=display_cur) if fx != 1.0 else ""
        lines = [f"📊 {title}{scope_note}{fx_note}",
                 tr(lang, "report.income_line", amount=f"{inc:,.2f}", currency=lc),
                 tr(lang, "report.expense_line", amount=f"{exp:,.2f}", currency=lc),
                 tr(lang, "report.net_line", amount=f"{inc-exp:+,.2f}", currency=lc),
                 tr(lang, "report.count_line", n=cnt)]
        # disclosure rows (PROXY §5.5): the derived settlement is already
        # inside the totals above — name it instead of burying it
        if proxy_surplus:
            lines.append(
                tr(lang, "report.proxy_surplus_line", amount=f"{proxy_surplus:,.2f}", currency=lc,
                   category=PROXY_INCOME_CATEGORY_NAME)
            )
        if proxy_shortfall:
            lines.append(tr(lang, "report.proxy_shortfall_line", amount=f"{proxy_shortfall:,.2f}", currency=lc))
        lines += [f"",
                  tr(lang, "report.categories_header")]
        notable: list[tuple[str, float, float]] = []  # (cat, pct, diff) beyond threshold
        for cat, amt in sorted(cat_spending.items(), key=lambda x: -x[1]):
            pct = (amt / exp * 100) if exp > 0 else 0
            avg = avg_by_cat.get(cat, 0.0)
            monthly_rate = amt / window_months
            lines.append(f"  {cat}: {amt:,.2f} {lc} ({pct:.1f}%){_delta_note(monthly_rate, avg, lang)}")
            if avg > 0:
                change_pct = (monthly_rate - avg) / avg * 100
                if abs(change_pct) > INSIGHT_PCT_THRESHOLD:
                    notable.append((cat, change_pct, monthly_rate - avg))
        if exp > 0 and avg_by_cat:
            if notable:
                cat, change_pct, diff = max(notable, key=lambda n: abs(n[1]))
                direction = tr(lang, "report.dir_high") if change_pct > 0 else tr(lang, "report.dir_low")
                lines.append("")
                lines.append(tr(lang, "report.insight_notable", cat=cat, direction=direction,
                                pct=f"{abs(change_pct):.0f}", diff=f"{diff:+,.0f}", currency=lc))
            else:
                lines.append("")
                lines.append(tr(lang, "report.insight_flat"))
        profile = (state.get("profile_context") or "").strip()
        if profile:
            # profile prose quotes ledger-currency amounts — label it when converted
            label = tr(lang, "report.profile_fx_label", ledger_cur=ledger_cur) if fx != 1.0 else ""
            lines.append(tr(lang, "report.profile_line", profile=profile, fx_label=label))
        return {"reply": "\n".join(lines),
                "report_ledger": {"id": led_id, "name": led["name"], "currency": ledger_cur}}
    finally:
        db.close()


async def budget_node(state: LedgerGraphState) -> dict:
    lang = lang_of(state)
    data = state.get("preliminary_data") or {}
    intent = state.get("intent", "")
    user_id = state.get("user_id")
    ledger_id = state.get("current_ledger_id")

    if intent == "budget_set":
        period = data.get("period", datetime.utcnow().strftime("%Y%m"))
        total = data.get("total_limit")
        limits = data.get("per_category_limits")
        r = json.loads(set_budget_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id,
            "period": period, "total_limit": total, "per_category_limits": limits,
        }))
        if r.get("ok"):
            return {"reply": tr(lang, "budget.set_ok", period=period,
                               total=f"{r.get('total_limit',0):,.0f}",
                               currency=state.get('current_ledger_currency',''))}
        return {"reply": tr(lang, "budget.set_failed", error=r.get("error"))}

    elif intent == "budget_advice":
        total = data.get("total_limit") or 10000
        r = json.loads(recommend_category_split_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id, "total_limit": total,
        }))
        if r.get("error"):
            return {"reply": tr(lang, "budget.advice_failed", error=r["error"])}
        lc = state.get("current_ledger_currency", "")
        period = data.get("period") or datetime.utcnow().strftime("%Y%m")
        rec = r.get("recommended", {})
        profile = (state.get("profile_context") or "").strip()
        lines = [tr(lang, "budget.advice_title", total=f"{total:,.0f}", currency=lc), ""]
        if profile:
            lines.append(tr(lang, "budget.profile_line", profile=profile))
            lines.append("")
        for cat, amt in rec.items():
            pct = (amt / total * 100) if total > 0 else 0
            lines.append(f"  {cat}: {amt:,.0f} {lc} ({pct:.0f}%)")
        lines.append("")
        if rec:
            split = LIST_SEP[lang].join(f"{cat} {amt:,.0f}" for cat, amt in rec.items())
            lines.append(tr(lang, "budget.confirm_hint", period=period,
                            total=f"{total:,.0f}", currency=lc, split=split))
        else:
            lines.append(tr(lang, "budget.no_history", period=period,
                            total=f"{total:,.0f}", currency=lc))
        return {"reply": "\n".join(lines)}

    elif intent == "budget_status":
        period = data.get("period", datetime.utcnow().strftime("%Y%m"))
        r = json.loads(get_budget_status_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id, "period": period,
        }))
        if r.get("no_budget"):
            return {"reply": tr(lang, "budget.no_budget", period=period)}
        lc = state.get("current_ledger_currency", "")
        total_limit = r.get("total_limit", 0)
        total_spent = r.get("total_spent", 0)
        lines = [tr(lang, "budget.status_title", period=period),
                 tr(lang, "budget.total_line", spent=f"{total_spent:,.0f}", limit=f"{total_limit:,.0f}",
                    currency=lc, pct=f"{total_spent/total_limit*100:.0f}") if total_limit
                 else tr(lang, "budget.total_no_limit", spent=f"{total_spent:,.0f}", currency=lc),
                 tr(lang, "budget.remaining_line", remaining=f"{r.get('remaining',0):,.0f}", currency=lc), ""]
        for cat in r.get("categories", []):
            warn = tr(lang, "budget.warn_over") if cat.get("pct", 0) >= 100 else ""
            lines.append(tr(lang, "budget.cat_status", cat=cat["category"],
                            spent=f"{cat['spent']:,.0f}", limit=f"{cat['limit']:,.0f}",
                            pct=f"{cat['pct']:.0f}", warn=warn))
        if r.get("unbudgeted_spent", 0) > 0:
            lines.append(tr(lang, "budget.unbudgeted_line", amount=f"{r['unbudgeted_spent']:,.0f}", currency=lc))
        return {"reply": "\n".join(lines)}

    return {"reply": tr(lang, "budget.unknown")}
