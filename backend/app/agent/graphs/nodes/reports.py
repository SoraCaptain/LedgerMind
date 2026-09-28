"""Report & budget handler nodes — period summaries and budget set/advice/status."""

import json
from calendar import monthrange
from collections import defaultdict
from datetime import datetime, timedelta

from app.agent.state import LedgerGraphState
from app.agent.tools.budget_tools import (
    get_budget_status_tool,
    recommend_category_split_tool,
    set_budget_tool,
)
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType


async def report_summary_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})

    period = data.get("period", "month")
    now = datetime.utcnow()
    starts = {"today": now.replace(hour=0,minute=0,second=0,microsecond=0),
              "week": (now-timedelta(days=now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0),
              "month": now.replace(day=1,hour=0,minute=0,second=0,microsecond=0),
              "year": now.replace(month=1,day=1,hour=0,minute=0,second=0,microsecond=0)}
    start = starts.get(period)

    db = _get_session()
    try:
        q = db.query(Transaction).filter(Transaction.ledger_id == state.get("current_ledger_id"))
        if start:
            q = q.filter(Transaction.txn_date >= start)
        include_off_book = bool(data.get("include_off_book"))
        if not include_off_book:
            # off-book payers (公司卡/代付…) are not the user's spending —
            # surface the excluded amount instead of silently dropping it
            q = (
                q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(False))
            )
        txs = q.all()
        inc = sum(float(t.base_amount) for t in txs if t.type == TransactionType.income)
        exp = sum(float(t.base_amount) for t in txs if t.type == TransactionType.expense)
        labels = {"today":"今日","week":"本周","month":"本月","year":"今年","all":"全部"}
        lc = state.get("current_ledger_currency","")
        off_note = ""
        if not include_off_book:
            off_q = db.query(Transaction).filter(
                Transaction.ledger_id == state.get("current_ledger_id"),
                Transaction.type == TransactionType.expense,
            )
            if start:
                off_q = off_q.filter(Transaction.txn_date >= start)
            off_q = (
                off_q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(True))
            )
            off_exp = sum(float(t.base_amount) for t in off_q.all())
            if off_exp:
                off_note = f"\n🏢 另有表外账户支出 {off_exp:,.2f} {lc}（不含在上方，问「表外支出」可看）"
        return {"reply": f"📊 {labels.get(period,period)}账单摘要\n💰 收入: {inc:,.2f} {lc}\n💸 支出: {exp:,.2f} {lc}\n📈 净额: {inc-exp:+,.2f} {lc}\n📝 共 {len(txs)} 笔{off_note}"}
    finally:
        db.close()


async def report_period_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})

    period = data.get("period", datetime.utcnow().strftime("%Y%m"))
    report_type = data.get("type", "monthly")

    db = _get_session()
    try:
        # Parse period to date range
        year = int(period[:4])
        month = int(period[4:6])
        end_day = monthrange(year, month)[1]
        start_dt = datetime(year, month, 1)
        end_dt = datetime(year, month, end_day, 23, 59, 59)

        q = db.query(Transaction).filter(
            Transaction.ledger_id == state.get("current_ledger_id"),
            Transaction.txn_date >= start_dt,
            Transaction.txn_date <= end_dt,
        )
        if not bool(data.get("include_off_book")):
            q = (
                q.join(Account, Transaction.account_id == Account.id)
                .filter(Account.off_book.is_(False))
            )
        txs = q.all()

        inc = sum(float(t.base_amount) for t in txs if t.type == TransactionType.income)
        exp = sum(float(t.base_amount) for t in txs if t.type == TransactionType.expense)

        # Category breakdown
        cat_spending = defaultdict(float)
        for t in txs:
            if t.type == TransactionType.expense:
                cat_name = t.category.name if t.category else "其它"
                cat_spending[cat_name] += float(t.base_amount)

        lc = state.get("current_ledger_currency", "")
        lines = [f"📊 {year}年{month}月 账单报告",
                 f"💰 收入: {inc:,.2f} {lc}",
                 f"💸 支出: {exp:,.2f} {lc}",
                 f"📈 净额: {inc-exp:+,.2f} {lc}",
                 f"📝 共 {len(txs)} 笔",
                 f"",
                 f"📂 分类支出："]
        for cat, amt in sorted(cat_spending.items(), key=lambda x: -x[1]):
            pct = (amt / exp * 100) if exp > 0 else 0
            lines.append(f"  {cat}: {amt:,.2f} {lc} ({pct:.1f}%)")
        return {"reply": "\n".join(lines)}
    finally:
        db.close()


async def budget_node(state: LedgerGraphState) -> dict:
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
            return {"reply": f"✅ 已设置 {period} 预算：总额 {r.get('total_limit',0):,.0f} {state.get('current_ledger_currency','')}"}
        return {"reply": f"设置预算失败: {r.get('error')}"}

    elif intent == "budget_advice":
        total = data.get("total_limit") or 10000
        r = json.loads(recommend_category_split_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id, "total_limit": total,
        }))
        if r.get("error"):
            return {"reply": f"预算建议生成失败: {r['error']}"}
        lc = state.get("current_ledger_currency", "")
        period = data.get("period") or datetime.utcnow().strftime("%Y%m")
        rec = r.get("recommended", {})
        lines = [f"💡 基于过去90天消费习惯的预算建议 (总额 {total:,.0f} {lc})：", ""]
        for cat, amt in rec.items():
            pct = (amt / total * 100) if total > 0 else 0
            lines.append(f"  {cat}: {amt:,.0f} {lc} ({pct:.0f}%)")
        lines.append("")
        if rec:
            split = "、".join(f"{cat} {amt:,.0f}" for cat, amt in rec.items())
            lines.append(f"确认后回复：设置预算 {period} 总额 {total:,.0f} {lc} {split}")
        else:
            lines.append(f"过去90天没有支出记录，无法拆分分类。可直接回复「设置预算 {period} 总额 {total:,.0f} {lc}」只设总额。")
        return {"reply": "\n".join(lines)}

    elif intent == "budget_status":
        period = data.get("period", datetime.utcnow().strftime("%Y%m"))
        r = json.loads(get_budget_status_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id, "period": period,
        }))
        if r.get("no_budget"):
            return {"reply": f"{period} 还没有设置预算。发送「设置预算 总额 XXX」来创建。"}
        lc = state.get("current_ledger_currency", "")
        total_limit = r.get("total_limit", 0)
        total_spent = r.get("total_spent", 0)
        lines = [f"📊 {period} 预算执行情况",
                 f"总额: {total_spent:,.0f} / {total_limit:,.0f} {lc} ({total_spent/total_limit*100:.0f}%)" if total_limit else f"总额: {total_spent:,.0f} {lc}",
                 f"剩余: {r.get('remaining',0):,.0f} {lc}", ""]
        for cat in r.get("categories", []):
            warn = " ⚠️ 已超" if cat.get("pct", 0) >= 100 else ""
            lines.append(f"  {cat['category']}: {cat['spent']:,.0f} / {cat['limit']:,.0f} ({cat['pct']:.0f}%){warn}")
        if r.get("unbudgeted_spent", 0) > 0:
            lines.append(f"  未分类: {r['unbudgeted_spent']:,.0f} {lc}")
        return {"reply": "\n".join(lines)}

    return {"reply": "未知预算操作。请使用：设置预算 / 预算建议 / 预算状态。"}
