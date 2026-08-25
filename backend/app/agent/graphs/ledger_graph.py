"""LedgerMind Agent Graph — with manual HITL flags (compatible with langgraph 0.1.5)."""

import json
import os
import re
from calendar import monthrange
from collections import defaultdict
from datetime import datetime

from langgraph.graph import StateGraph, END

from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState


# ═══════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════

def _safe_json(text: str) -> dict:
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return {}


def _build_receipt_clarify(fields: dict, ledger_currency: str) -> str:
    """Build a clarification message for receipt extraction results."""
    parts = []
    amount = fields.get("amount")
    currency = fields.get("currency", ledger_currency)
    merchant = fields.get("merchant")
    items = fields.get("item_lines", [])
    account = fields.get("account")
    category = fields.get("category")

    parts.append("📸 小票识别结果：")
    if merchant:
        parts.append(f"🏪 商家: {merchant}")
    if amount and float(amount) > 0:
        parts.append(f"💰 总金额: {amount} {currency}")
    if items:
        parts.append("📋 明细:")
        for item in items[:8]:  # max 8 items
            name = item.get("name", "?")
            total = item.get("total", "")
            parts.append(f"   · {name}{' ' + str(total) + ' ' + currency if total else ''}")
    if account:
        parts.append(f"💳 付款方式: {account}")
    if category:
        parts.append(f"📂 分类: {category}")

    # Highlight missing fields
    missing = []
    if not amount or float(amount) <= 0:
        missing.append("金额")
    if not account:
        missing.append("付款方式")

    if missing:
        parts.append("")
        parts.append(f"⚠️ 请补充: {', '.join(missing)}")
        parts.append("直接回复信息即可，例如「145 HKD 支付宝」")

    return "\n".join(parts)


# ═══════════════════════════════════════════════════════════════════
# Node: intent_classifier
# ═══════════════════════════════════════════════════════════════════

INTENT_PROMPT = """你是 LedgerMind 记账助手的意图识别模块。
根据用户输入和上下文，输出 JSON 识别意图。

当前上下文：账本 {ledger_name} ({ledger_currency})，对话历史 {history}

支持的意图及 data 字段：
1. record_transaction → {{"type":"expense|income|transfer","amount":数字,"currency":"货币码","category":"分类","account":"账户","to_account":"转入账户","title":"摘要","merchant":"商家","notes":"备注"}}
   若用户货币(detected_currency)≠账本货币→设currency_mismatch=true，保持用户货币不变。

2. query_transactions → {{"limit":10,"type":"expense|income|null"}}
3. report_summary → {{"period":"today|week|month|year"}}
4. create_account → {{"name":"","type":"bank|alipay|wechat|cash|credit_card|debit_card|savings_card|investment|other","currency":""}}
5. manage_categories → {{"action":"create|list","name":"","type":"expense|income|transfer"}}
6. add_currency → {{"code":"","name":""}}
7. exchange_rate_query → {{"from_currency":"","to_currency":""}}
8. switch_ledger → {{"target_name":"","target_currency":""}}
9. help → {{}}
10. report_period → {{"period":"202607","type":"monthly|annual|custom"}}
11. budget_set → {{"period":"202607","total_limit":10000,"per_category_limits":{{"饮食":5000,"交通":1000}}}}
12. budget_advice → {{"total_limit":10000}}   (recommend split based on habit)
13. budget_status → {{"period":"202607"}}      (check budget vs actual)
14. update_or_delete_transaction → {{"action":"update|delete","tx_id":1,"updates":{{"title":"...","amount":50}}}}
15. parse_receipt → {{}}  (当用户发送了图片或提到图片时触发。data为空，实际字段从OCR/VLM提取)
16. create_ledger → {{"name":"账本名称","currency":"3位货币码"}}  (用户想创建/新建/添加账本时触发。从自然语言提取账本名字和3位货币码；自然语言映射：日元→JPY、港币→HKD、美元→USD、人民币→CNY、欧元→EUR、英镑→GBP)

若无法明确判断意图，confidence应 < 0.5，intent填help。

严格 JSON：{{"intent":"<意图>","confidence":0.0~1.0,"data":{{...}},"detected_currency":"CNY|null","currency_mismatch":false}}"""


async def intent_classifier_node(state: LedgerGraphState) -> dict:
    llm = get_text_llm(temperature=0.0)
    history = json.dumps(state.get("conversation_history", [])[-6:], ensure_ascii=False)
    prompt = INTENT_PROMPT.format(
        ledger_name=state.get("current_ledger_name", ""),
        ledger_currency=state.get("current_ledger_currency", "HKD"),
        history=history,
    )
    resp = await llm.ainvoke([
        {"role": "system", "content": prompt},
        {"role": "user", "content": state["text"]},
    ])
    p = _safe_json(resp.content)
    confidence = p.get("confidence", 0.0)
    if confidence < 0.4:
        return {
            "intent": "help",
            "intent_confidence": confidence,
            "reply": "抱歉我没太理解，能换个说法吗？你是要：\n💸 记账\n🔍 查账\n📊 报告\n💰 预算\n🔄 更新/删除",
        }
    return {
        "intent": p.get("intent", "help"),
        "intent_confidence": confidence,
        "detected_currency": p.get("detected_currency"),
        "currency_mismatch": p.get("currency_mismatch", False),
        "preliminary_data": p.get("data", {}),
    }


# ═══════════════════════════════════════════════════════════════════
# Handler nodes
# ═══════════════════════════════════════════════════════════════════

async def record_transaction_node(state: LedgerGraphState) -> dict:
    """Record a transaction. If missing fields or currency mismatch, trigger HITL."""
    data = state.get("preliminary_data", {})
    ledger_currency = state.get("current_ledger_currency", "")
    from decimal import Decimal

    # ── Missing field check ──
    amount = data.get("amount")
    if amount is None or float(amount) <= 0:
        return {
            "pending_interrupt_reason": "这笔的金额是多少？",
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    currency = data.get("currency") or ledger_currency
    data["currency"] = currency.upper()

    account = data.get("account")
    if not account:
        return {
            "pending_interrupt_reason": "用哪个账户付款？",
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # ── Currency mismatch check ──
    if state.get("currency_mismatch") and currency.upper() != ledger_currency:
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
                "intent": "record_transaction",
                "preliminary_data": data,
                "asked_count": 1,
            }
        elif asked == 1:
            # Second ask: rate input or switch
            user_answer = state.get("text", "").strip()
            if user_answer in ("1", "①"):
                return {
                    "pending_interrupt_reason": f"请输入 {currency}→{ledger_currency} 的汇率：",
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "user_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("2", "②"):
                from app.services.exchange_rate import get_rate
                rate = get_rate(currency, ledger_currency)
                if rate is None:
                    return {"reply": f"无法获取 {currency}→{ledger_currency} 汇率", "intent": "record_transaction"}
                return {
                    "pending_interrupt_reason": f"{currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？(yes/no)",
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("3", "③"):
                return {"reply": "好的，请发送「切换账本 <名称>」切换到其他账本。", "intent": "record_transaction"}
        elif asked >= 2:
            # Confirm rate
            user_answer = state.get("text", "").strip()
            if data.get("user_choice") == "user_rate":
                try:
                    rate = float(user_answer)
                    data["exchange_rate"] = rate
                    data["foreign_currency"] = currency
                    data["foreign_currency_rate"] = rate
                except ValueError:
                    return {"pending_interrupt_reason": "请输入有效数字作为汇率：", "intent": "record_transaction", "preliminary_data": data, "asked_count": 2}
            elif data.get("user_choice") == "agent_rate":
                if user_answer.lower() not in ("yes", "y", "是", "确认", "ok"):
                    return {"reply": "已取消该笔记账。"}
            data["asked_count"] = 0

    # ── Execute record ──
    from app.agent.tools.transactions_tools import _compute_base, _get_session
    from app.models.account import Account
    from app.models.category import Category
    from app.models.transaction import Transaction

    db = _get_session()
    try:
        amt = Decimal(str(data.get("amount", 0)))
        cur = (data.get("currency") or ledger_currency).upper()
        tx_type = data.get("type", "expense")
        ledger_id = state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": "你还没有账本。请先创建账本：告诉我名称和货币，例如「创建账本 日常 HKD」"}

        acc_name = data.get("account", "")
        account = db.query(Account).filter(Account.name == acc_name).first()
        if not account:
            return {"reply": f"账号 '{acc_name}' 未找到。请先发送「新建账户 {acc_name}」创建。"}

        cat_name = data.get("category", "")
        cat = db.query(Category).filter(Category.name == cat_name).first() if cat_name else None

        manual_rate = Decimal(str(data["exchange_rate"])) if data.get("exchange_rate") else None
        computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, manual_rate)

        foreign_cur = cur if cur != ledger_currency else None
        foreign_rate = Decimal(str(data.get("foreign_currency_rate"))) if data.get("foreign_currency_rate") else (computed_rate if cur != ledger_currency else None)

        tx = Transaction(
            type=tx_type, ledger_id=ledger_id, category_id=cat.id if cat else None,
            account_id=account.id, original_amount=amt, currency=cur,
            exchange_rate=computed_rate, base_amount=base_amount, base_currency=ledger_currency,
            title=data.get("title"), merchant=data.get("merchant"), notes=data.get("notes"),
            foreign_currency=foreign_cur, foreign_currency_rate=foreign_rate,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)

        reply = f"✅ 已记录 {tx_type} · {cat_name or '其它'} · {amt} {cur}"
        if cur != ledger_currency:
            reply += f" (≈ {base_amount} {ledger_currency})"
        reply += f"\n#ID{tx.id}"
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": f"记账失败: {e}"}
    finally:
        db.close()


async def query_transactions_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    from app.agent.tools.transactions_tools import query_transactions as qt
    r = json.loads(qt.invoke({"ledger_id": state.get("current_ledger_id"), "tx_type": data.get("type"), "limit": data.get("limit", 10)}))
    if isinstance(r, dict) and "error" in r:
        return {"reply": f"查询失败: {r['error']}"}
    if not r:
        return {"reply": "没有匹配的交易记录。"}
    lines = [f"📋 最近 {len(r)} 笔交易："]
    for tx in r:
        emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(tx.get("type",""), "📝")
        lines.append(f"{emoji} {tx.get('amount')}{tx.get('currency','')} {tx.get('title','') or tx.get('merchant','')} #{tx.get('id')}")
    return {"reply": "\n".join(lines)}


async def report_summary_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    from datetime import datetime, timedelta
    from app.agent.tools.transactions_tools import _get_session
    from app.models.transaction import Transaction, TransactionType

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
            q = q.filter(Transaction.created_at >= start)
        txs = q.all()
        inc = sum(float(t.base_amount) for t in txs if t.type == TransactionType.income)
        exp = sum(float(t.base_amount) for t in txs if t.type == TransactionType.expense)
        labels = {"today":"今日","week":"本周","month":"本月","year":"今年","all":"全部"}
        lc = state.get("current_ledger_currency","")
        return {"reply": f"📊 {labels.get(period,period)}账单摘要\n💰 收入: {inc:,.2f} {lc}\n💸 支出: {exp:,.2f} {lc}\n📈 净额: {inc-exp:+,.2f} {lc}\n📝 共 {len(txs)} 笔"}
    finally:
        db.close()


async def report_period_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    from app.agent.tools.transactions_tools import _get_session
    from app.models.transaction import Transaction, TransactionType
    from app.models.category import Category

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
            Transaction.created_at >= start_dt,
            Transaction.created_at <= end_dt,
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
    data = state.get("preliminary_data", {})
    intent = state.get("intent", "")
    user_id = state.get("user_id")
    ledger_id = state.get("current_ledger_id")

    if intent == "budget_set":
        from app.agent.tools.budget_tools import set_budget_tool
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
        from app.agent.tools.budget_tools import recommend_category_split_tool
        total = data.get("total_limit", 10000)
        r = json.loads(recommend_category_split_tool.invoke({
            "user_id": user_id, "ledger_id": ledger_id, "total_limit": total,
        }))
        lc = state.get("current_ledger_currency", "")
        lines = [f"💡 基于过去90天消费习惯的预算建议 (总额 {total:,.0f} {lc})：", ""]
        rec = r.get("recommended", {})
        for cat, amt in rec.items():
            pct = (amt / total * 100) if total > 0 else 0
            lines.append(f"  {cat}: {amt:,.0f} {lc} ({pct:.0f}%)")
        lines.append("")
        lines.append("确认后回复「设置预算 总额 {:.0f} {} ...」即可".format(total, lc))
        return {"reply": "\n".join(lines)}

    elif intent == "budget_status":
        from app.agent.tools.budget_tools import get_budget_status_tool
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


async def update_or_delete_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    action = data.get("action", "")
    tx_id = data.get("tx_id")

    if not tx_id:
        return {"reply": "请提供要更新/删除的交易编号 #ID。"}

    if action == "delete":
        from app.agent.tools.transactions_tools import delete_transaction
        r = json.loads(delete_transaction.invoke({"tx_id": tx_id}))
        if r.get("ok"):
            return {"reply": f"✅ 已删除交易 #{tx_id}"}
        return {"reply": f"删除失败: {r.get('error')}"}

    elif action == "update":
        from app.agent.tools.transactions_tools import update_transaction
        updates = data.get("updates", {})
        invoke_args = {"tx_id": tx_id, **updates}
        r = json.loads(update_transaction.invoke(invoke_args))
        if r.get("ok"):
            return {"reply": f"✅ 已更新交易 #{tx_id}"}
        return {"reply": f"更新失败: {r.get('error')}"}

    return {"reply": "请指定操作：更新 #ID 金额 100 或 删除 #ID"}


async def parse_receipt_node(state: LedgerGraphState) -> dict:
    """Parse a receipt image: OCR → extract fields → clarify/record."""
    import json
    import os
    from app.agent.tools.vision_tools import ocr_image_tool, vlm_understand_image_tool
    from app.agent.local_models import get_text_llm
    from app.models.transaction import TransactionType
    from app.models.account import Account
    from app.models.category import Category
    from app.agent.tools.transactions_tools import _compute_base, _get_session
    from decimal import Decimal

    image_path = state.get("image_path")
    ledger_currency = state.get("current_ledger_currency", "HKD")
    ledger_id = state.get("current_ledger_id")

    if not image_path or not os.path.isfile(image_path):
        return {"reply": "请发送一张小票或账单图片，我帮你识别并记账。"}

    asked = state.get("asked_count", 0)

    # Step 1: OCR
    if asked == 0:
        ocr_resp = json.loads(ocr_image_tool.invoke({"image_path": image_path}))
        ocr_text = ocr_resp.get("text", "")

        if not ocr_text or len(ocr_text.strip()) < 3:
            # OCR failed or too little text — try VLM
            vlm_resp = json.loads(vlm_understand_image_tool.invoke({
                "image_path": image_path,
                "question": "请详细描述这张小票或账单图片中的所有文字和数字，包括商家名称、日期、每项商品名称和价格、总金额、付款方式。"
            }))
            ocr_text = vlm_resp.get("text", "")

        if not ocr_text or len(ocr_text.strip()) < 3:
            return {"reply": "抱歉，无法从这张图片中识别出文字。请拍照重试或手动输入记账信息。"}

        # Step 2: LLM extracts structured fields
        EXTRACTION_PROMPT = """你是一个小票解析器。从OCR文本中提取结构化记账字段，输出JSON。

账本货币: {ledger_currency}

字段说明：
- type: "expense" (支出，默认)
- amount: 总金额（数字，不含货币符号）
- currency: 货币码(CNY/HKD/USD等)，若未提及默认{ledger_currency}
- category: 消费分类(饮食/交通/购物/娱乐/住房/医疗/教育/旅行/日用/其它)
- account: 付款账户或方式(支付宝/微信/现金/银行卡等)
- merchant: 商家名称
- title: 一行摘要（如"超市购物"）
- notes: 备注
- date: 日期 YYYY-MM-DD，若未提及填null
- item_lines: 明细列表 [{{"name":"商品名","qty":数量,"unit_price":单价,"total":总价}}]，若OCR有明细则填

OCR文本：
{ocr_text}

严格JSON：{{"type":"","amount":0,"currency":"","category":"","account":"","merchant":"","title":"","notes":"","date":null,"item_lines":[]}}
若无法提取的字段设null或默认值。"""

        llm = get_text_llm(temperature=0.0)
        resp = await llm.ainvoke([
            {"role": "system", "content": EXTRACTION_PROMPT.format(
                ledger_currency=ledger_currency,
                ocr_text=ocr_text[:4000],  # truncate if very long
            )}
        ])
        fields = _safe_json(resp.content)
        fields["ocr_text"] = ocr_text  # keep for reference

        # Check if OCR was too vague
        if not fields.get("amount") or float(fields.get("amount", 0)) <= 0:
            # Try VLM to see if it can find the amount
            vlm_resp = json.loads(vlm_understand_image_tool.invoke({
                "image_path": image_path,
                "question": "这张图片中的总金额是多少？（只回答数字和货币，如 145.00 HKD）"
            }))
            vlm_text = vlm_resp.get("text", "")
            if vlm_text:
                # Try to extract amount + currency from VLM answer
                fields["vlm_amount_hint"] = vlm_text

        return {
            "intent": "parse_receipt",
            "preliminary_data": fields,
            "asked_count": 1,
            "pending_interrupt_reason": _build_receipt_clarify(fields, ledger_currency),
        }

    # Step 3: User responded to clarify questions — parse their answer
    data = state.get("preliminary_data", {})
    user_answer = state.get("text", "").strip()

    # Try to update fields based on user answer
    # The user might provide missing info like "金额是 145 HKD" or "支付宝"
    update_prompt = f"""用户对系统关于小票识别的追问给出了回答。请把用户回答中提供的信息更新到原有字段中。

原字段: {json.dumps(data, ensure_ascii=False, default=str)}
用户回答: {user_answer}

输出更新后的完整JSON（保留原先已有的字段，只补充/修正用户新给的信息）："""
    llm = get_text_llm(temperature=0.0)
    resp = await llm.ainvoke([{"role": "user", "content": update_prompt}])
    fields = _safe_json(resp.content)
    if not fields:
        fields = data  # keep original if parsing fails

    # Step 4: Check completeness
    amount = fields.get("amount")
    if not amount or float(amount) <= 0:
        return {
            "intent": "parse_receipt",
            "preliminary_data": fields,
            "asked_count": asked + 1,
            "pending_interrupt_reason": "我仍然无法确定消费金额。请直接告诉我这笔消费的金额（如 145 HKD）：",
        }

    # Step 5: Record the transaction
    db = _get_session()
    try:
        cur = (fields.get("currency") or ledger_currency).upper()
        amt = Decimal(str(amount))
        tx_type = fields.get("type", "expense")

        # Find or default account
        acc_name = fields.get("account", "")
        account = db.query(Account).filter(Account.name == acc_name).first() if acc_name else None
        if not account:
            account = db.query(Account).first()  # fallback to first account
        if not account:
            db.close()
            return {
                "pending_interrupt_reason": "请先创建一个账户（如「新建账户 支付宝 支付宝 CNY」），我再帮你记账。",
                "intent": "parse_receipt",
                "preliminary_data": fields,
            }

        # Find category
        cat_name = fields.get("category", "其它")
        cat = db.query(Category).filter(Category.name == cat_name).first()

        computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, None)

        from app.models.transaction import Transaction
        tx = Transaction(
            type=tx_type, ledger_id=ledger_id, category_id=cat.id if cat else None,
            account_id=account.id, original_amount=amt, currency=cur,
            exchange_rate=computed_rate, base_amount=base_amount, base_currency=ledger_currency,
            title=fields.get("title"), merchant=fields.get("merchant"), notes=fields.get("notes"),
            item_lines=fields.get("item_lines"),
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)

        item_count = len(fields.get("item_lines", [])) or 0
        reply = f"📸 已从小票识别并记录 · {cat_name or '其它'} · {amt} {cur}"
        if item_count:
            reply += f"（{item_count}项明细）"
        reply += f"\n🏪 {fields.get('merchant', '未知商家')}"
        reply += f"\n#ID{tx.id}"
        return {"reply": reply, "intent": "parse_receipt"}
    except Exception as e:
        db.rollback()
        return {"reply": f"小票记账失败: {e}"}
    finally:
        db.close()


async def create_ledger_node(state: LedgerGraphState) -> dict:
    """Create a new ledger for the user. Uses HITL when name/currency are missing."""
    data = state.get("preliminary_data", {}) or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    name = (data.get("name") or "").strip()
    currency = (data.get("currency") or "").strip().upper()

    # Safety valve: too many retries
    if asked > 3:
        return {"reply": "创建账本需要名称和货币码。请重新说一次，例如「创建账本 日常 HKD」"}

    # HITL round: missing name
    if not name:
        return {
            "pending_interrupt_reason": "好的，告诉我账本名称和货币码，例如「日常 HKD」或「旅行 JPY」",
            "intent": "create_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: invalid currency (must be exactly 3 uppercase letters)
    if len(currency) != 3:
        return {
            "pending_interrupt_reason": f"账本「{name}」用哪种货币？给我3位货币码，例如 HKD / CNY / USD / JPY",
            "intent": "create_ledger",
            "preliminary_data": {**data, "name": name},
            "asked_count": asked + 1,
        }

    # Execute: create ledger + seed default categories + auto-activate first ledger
    from app.database import SessionLocal
    from app.models.ledger import Ledger
    from app.models.user import User
    from app.models.category import Category, CategoryType

    db = SessionLocal()
    try:
        existing = db.query(Ledger).filter(
            Ledger.owner_id == user_id, Ledger.name == name
        ).first()
        if existing:
            return {"reply": f"账本「{name}」已存在，无需重建。可以用「切换账本 {name}」激活。"}

        ledger = Ledger(owner_id=user_id, name=name, currency=currency)
        db.add(ledger)
        db.flush()

        # Seed default categories, skipping any that already exist for this user
        default_pairs = [
            ("饮食", CategoryType.expense), ("交通", CategoryType.expense),
            ("购物", CategoryType.expense), ("娱乐", CategoryType.expense),
            ("住房", CategoryType.expense), ("医疗", CategoryType.expense),
            ("教育", CategoryType.expense), ("旅行", CategoryType.expense),
            ("工资", CategoryType.income), ("奖金", CategoryType.income),
            ("投资收益", CategoryType.income), ("转账", CategoryType.transfer),
        ]
        existing_names = {
            r[0] for r in db.query(Category.name).filter(
                Category.user_id == user_id,
                Category.name.in_([p[0] for p in default_pairs]),
            ).all()
        }
        for name, ctype in default_pairs:
            if name not in existing_names:
                db.add(Category(user_id=user_id, name=name, type=ctype))

        # Auto-activate if first ledger
        u = db.get(User, user_id)
        if u and u.last_ledger_id is None:
            u.last_ledger_id = ledger.id
            db.add(u)

        db.commit()
        db.refresh(ledger)

        return {
            "reply": f"✅ 账本 [{name}] ({currency}) 已创建，默认分类也已就绪。\n现在可以记账了！比如「支出 饮食 50 {currency} 支付宝」",
            "current_ledger_id": ledger.id,
            "current_ledger_name": name,
            "current_ledger_currency": currency,
        }
    except Exception as e:
        db.rollback()
        return {"reply": f"创建账本失败: {e}"}
    finally:
        db.close()


async def tool_node(state: LedgerGraphState) -> dict:
    intent = state.get("intent", "")
    data = state.get("preliminary_data", {})

    # If the classifier already produced a reply (low-confidence, etc), keep it.
    # NOTE: must write a real state key — langgraph 0.1.5 rejects empty updates
    # ("Must write to at least one of [...]").
    if intent == "help" and state.get("reply"):
        return {"reply": state.get("reply")}

    if intent == "create_account":
        from app.agent.tools.accounts_tools import create_account_tool
        r = json.loads(create_account_tool.invoke({"name": data.get("name",""), "acc_type": data.get("type","other"),
                        "currency": data.get("currency", state.get("current_ledger_currency","HKD"))}))
        return {"reply": f"✅ 账号 '{r['name']}' 已创建 (ID:{r['account_id']})" if r.get("ok") else f"失败: {r.get('error')}"}
    if intent == "add_currency":
        from app.agent.tools.currencies_tools import add_currency_tool
        r = json.loads(add_currency_tool.invoke({"code": data.get("code",""), "name": data.get("name","")}))
        return {"reply": f"✅ 货币 {r['code']} ({r['name']}) 已添加" if r.get("ok") else f"失败: {r.get('error')}"}
    if intent == "manage_categories":
        if data.get("action") == "create":
            from app.agent.tools.categories_tools import create_category_tool
            r = json.loads(create_category_tool.invoke({"name": data.get("name",""), "cat_type": data.get("type","expense"), "user_id": state.get("user_id")}))
            return {"reply": f"✅ 分类 '{data.get('name')}' 已创建" if r.get("ok") else f"失败: {r.get('error')}"}
        from app.agent.tools.categories_tools import list_categories_tool
        cats = json.loads(list_categories_tool.invoke({"user_id": state.get("user_id")}))
        return {"reply": "\n".join(["📂 分类列表："] + [f"  [{c['type']}] {c['name']}" for c in cats])}
    if intent == "exchange_rate_query":
        from app.services.exchange_rate import get_rate
        rate = get_rate(data.get("from_currency",""), data.get("to_currency",""))
        return {"reply": f"💱 {data.get('from_currency')}→{data.get('to_currency')}: {rate}" if rate else "无法获取汇率"}
    if intent == "switch_ledger":
        from app.agent.tools.ledgers_tools import list_ledgers_tool, switch_ledger_tool
        uid = state.get("user_id")
        leds = json.loads(list_ledgers_tool.invoke({"user_id": uid}))
        tgt = next((l for l in leds if l["name"]==data.get("target_name","") or l["currency"]==data.get("target_currency","").upper()), None)
        if not tgt:
            return {"reply": f"未找到账本 '{data.get('target_name','')}'。可用的账本：" + ", ".join(f"{l['name']}({l['currency']})" for l in leds)}
        r = json.loads(switch_ledger_tool.invoke({"ledger_id": tgt["id"], "user_id": uid}))
        if r.get("ok"):
            return {"reply": f"✅ 已切换到 [{r['name']}] ({r['currency']})",
                    "current_ledger_id": r["ledger_id"], "current_ledger_name": r["name"], "current_ledger_currency": r["currency"]}
        return {"reply": f"切换失败: {r.get('error')}"}
    return {"reply": "🤖 记账: 「支出 饮食 50 HKD 支付宝」\n查询: 「最近10笔/本月汇总」\n汇率: 「USD CNY 最新汇率」\n账本: 「切换账本」"}


# ═══════════════════════════════════════════════════════════════════
# Router
# ═══════════════════════════════════════════════════════════════════

def route_by_intent(state: LedgerGraphState) -> str:
    intent = state.get("intent", "help")
    routing = {
        "record_transaction": "record_transaction",
        "query_transactions": "query_transactions",
        "report_summary": "report_summary",
        "report_period": "report_period",
        "budget_set": "budget_node",
        "budget_advice": "budget_node",
        "budget_status": "budget_node",
        "update_or_delete_transaction": "update_or_delete",
        "parse_receipt": "parse_receipt",
        "create_ledger": "create_ledger",
        "create_account": "tool_node",
        "manage_categories": "tool_node",
        "add_currency": "tool_node",
        "exchange_rate_query": "tool_node",
        "switch_ledger": "tool_node",
        "help": "tool_node",
    }
    return routing.get(intent, "tool_node")


# ═══════════════════════════════════════════════════════════════════
# Graph builder
# ═══════════════════════════════════════════════════════════════════

async def build_ledger_graph():
    graph = StateGraph(LedgerGraphState)

    graph.add_node("intent_classifier", intent_classifier_node)
    graph.add_node("record_transaction", record_transaction_node)
    graph.add_node("query_transactions", query_transactions_node)
    graph.add_node("report_summary", report_summary_node)
    graph.add_node("report_period", report_period_node)
    graph.add_node("budget_node", budget_node)
    graph.add_node("update_or_delete", update_or_delete_node)
    graph.add_node("parse_receipt", parse_receipt_node)
    graph.add_node("create_ledger", create_ledger_node)
    graph.add_node("tool_node", tool_node)

    graph.set_entry_point("intent_classifier")
    graph.add_conditional_edges("intent_classifier", route_by_intent, {
        "record_transaction": "record_transaction",
        "query_transactions": "query_transactions",
        "report_summary": "report_summary",
        "report_period": "report_period",
        "budget_node": "budget_node",
        "update_or_delete": "update_or_delete",
        "parse_receipt": "parse_receipt",
        "create_ledger": "create_ledger",
        "tool_node": "tool_node",
    })
    for n in ["record_transaction", "query_transactions", "report_summary", "report_period", "budget_node", "update_or_delete", "parse_receipt", "create_ledger", "tool_node"]:
        graph.add_edge(n, END)

    return graph.compile()
