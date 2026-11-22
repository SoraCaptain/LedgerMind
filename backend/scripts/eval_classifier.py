#!/usr/bin/env python3
"""Eval the intent-classifier quality/latency of candidate LLM endpoints.

Runs ~80 realistic LedgerMind cases (all 25 intents x2+, the four documented
confusion families, ellipsis follow-ups with history, HITL resume/menu
answers, attachment routing) through the REAL intent_classifier_node and
scores intent + field extraction leniently.

Usage (from backend/):
    uv run python scripts/eval_classifier.py                          # ds-flash + ds-v4-pro
    uv run python scripts/eval_classifier.py --models ds-flash
    uv run python scripts/eval_classifier.py --models ds-v4-pro --api-key sk-...

Each run writes scripts/eval_results/<preset>-<ts>.json (per-case verdicts +
summary). Compare two runs (e.g. before/after a prompt change):
    uv run python scripts/eval_classifier.py --compare eval_results/a.json eval_results/b.json

Presets:
    ds-flash       DeepSeek deepseek-flash (deployed main path)
    ds-v4-pro      DeepSeek top tier

DeepSeek key resolution: --api-key > $LLM_API_KEY > active .env line.
"""

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # backend/

TODAY = date.today()


def _days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def _past_ym(month: int) -> str:
    """Most recent past occurrence of calendar `month` as YYYYMM."""
    y = TODAY.year if TODAY.month > month else TODAY.year - 1
    return f"{y}{month:02d}"


LAST_MONTH_YM = (TODAY.replace(day=1) - timedelta(days=1)).strftime("%Y%m")
NEXT_MONTH_YM = ((TODAY.replace(day=28) + timedelta(days=5)).replace(day=1)).strftime("%Y%m")
THIS_MONTH_YM = TODAY.strftime("%Y%m")
LAST_YEAR = str(TODAY.year - 1)
RANGE_YEAR = TODAY.year if TODAY.month > 9 else TODAY.year - 1  # "8月20日到9月5日" year
M3_START = (((TODAY.replace(day=1) - timedelta(days=1)).replace(day=1)
             - timedelta(days=1)).replace(day=1)).isoformat()  # 近三个月窗口起点


def _last_weekday(wd: int, weeks_back: int = 0) -> str:
    """Most recent strictly-past weekday `wd` (Mon=0), optionally N weeks
    earlier — "last Tuesday" said on a Tuesday means 7 days back, and some
    speakers mean the previous week's weekday, so both readings stay valid."""
    back = (TODAY.weekday() - wd - 1) % 7 + 1 + 7 * weeks_back
    return (TODAY - timedelta(days=back)).isoformat()


# ── lenient checkers ────────────────────────────────────────────────

def num_close(got, want, tol=0.01):
    try:
        return abs(float(got) - float(want)) <= tol
    except (TypeError, ValueError):
        return False


CUR_ALIAS = {"港币": "HKD", "港元": "HKD", "人民币": "CNY", "RMB": "CNY", "元": "CNY",
             "日元": "JPY", "美元": "USD", "美金": "USD", "欧元": "EUR", "英镑": "GBP"}


def cur_eq(got, want):
    if got is None:
        return False
    g = str(got).strip().upper()
    return CUR_ALIAS.get(g, g) == want.upper()


def has(got, want):
    if got is None:
        return False
    g, w = str(got), str(want)
    return w in g or g in w or g.upper() == w.upper()


def in_set(got, wants):
    return any(has(got, w) for w in wants)


def is_empty(got):
    return got is None or got == ""


def is_true(got):
    return got is True or got == "true" or got == 1


# ── cases ───────────────────────────────────────────────────────────
# fields: (dotted-path-into-preliminary_data, checker). Path "$x" reads the
# classifier node's top-level output instead (e.g. $.answers_pending).
# det=True marks deterministic-bypass cases (no LLM call; excluded from latency).

D = dict
CASES = [
    # ── core recording / querying / reporting ──
    D(id="simple-lunch", text="支出 午饭 45 CNY 支付宝", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 45)), ("currency", lambda v: cur_eq(v, "CNY")),
               ("account", lambda v: has(v, "支付宝")), ("type", lambda v: v == "expense")]),
    D(id="income-salary", text="工资到账 25000，汇丰银行", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 25000)), ("type", lambda v: v == "income"),
               ("account", lambda v: has(v, "汇丰"))]),
    D(id="refund-amazon", text="亚马逊退款了97块", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 97)), ("type", lambda v: v == "refund"),
               ("original_ref", lambda v: has(v, "亚马逊"))]),
    D(id="refund-by-id", text="#12 那笔退款了 45", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 45)), ("type", lambda v: v == "refund"),
               ("original_ref", lambda v: has(v, "12"))]),
    D(id="proxy-pay", text="帮朋友垫付了100块奶茶钱", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 100)), ("type", lambda v: v == "proxy_out")]),
    D(id="proxy-collect", text="他把代购的钱105转我了", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 105)), ("type", lambda v: v == "proxy_in")]),
    D(id="proxy-settle", text="他把之前三笔的钱445一起转我了", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 445)), ("type", lambda v: v == "proxy_in")]),
    D(id="proxy-close", text="#12 这笔代购剩下的40他不会给了，认赔", intent="update_or_delete_transaction",
       fields=[("action", lambda v: v == "update"), ("tx_id", lambda v: num_close(v, 12, 0.5)),
               ("updates.proxy_closed", is_true)]),
    D(id="aa-pay", text="AA吃饭我付了300", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 300)), ("type", lambda v: v == "expense")]),
    D(id="aa-repay", text="小明AA还了我100", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 100)), ("type", lambda v: v == "refund")]),
    D(id="aa-settle", text="那两笔AA的钱220一起还我了", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 220)), ("type", lambda v: v == "refund")]),
    D(id="month-summary", text="本月汇总", intent="report_summary",
       fields=[("period", lambda v: v == "month")]),
    D(id="cur-summary-3m", text="近三个月花了多少", intent="report_period",
       fields=[("type", lambda v: v == "custom"),
               ("start_date", lambda v: str(v) == M3_START)]),
    D(id="cur-summary-vague", text="目前花了多少", intent="report_summary", fields=[]),
    D(id="recent-5", text="最近5笔", intent="query_transactions",
       fields=[("limit", lambda v: num_close(v, 5, 0.5))]),
    D(id="qtx-top2-spend", text="消费最高的两笔是？", intent="query_transactions",
       fields=[("order", lambda v: v == "amount_desc"), ("limit", lambda v: num_close(v, 2, 0.5)),
               ("type", lambda v: v == "expense")]),
    D(id="qtx-cheapest3", text="最便宜的三笔支出", intent="query_transactions",
       fields=[("order", lambda v: v == "amount_asc"), ("limit", lambda v: num_close(v, 3, 0.5)),
               ("type", lambda v: v == "expense")]),
    D(id="edit-yesterday", text="把昨天那笔30块的午饭金额改成35", intent="update_or_delete_transaction",
       fields=[("action", lambda v: v == "update"), ("updates.amount", lambda v: num_close(v, 35))]),
    D(id="fx-query", text="USD 换 HKD 多少", intent="exchange_rate_query",
       fields=[("from_currency", lambda v: cur_eq(v, "USD")), ("to_currency", lambda v: cur_eq(v, "HKD"))]),
    D(id="create-jp-ledger", text="建一本去日本玩的账本，用日元", intent="create_ledger",
       fields=[("currency", lambda v: cur_eq(v, "JPY")), ("name", lambda v: bool(str(v or "").strip()))]),
    D(id="switch-usd", text="切换到美元那个账本", intent="switch_ledger",
       fields=[("target_currency", lambda v: cur_eq(v, "USD"))]),
    D(id="octopus-topup", text="八达通充了200", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 200)), ("account", lambda v: has(v, "八达通"))]),
    # ── scheduled (recurring) rules — the adversarial pair vs record/budget ──
    D(id="sched-create-rent", text="每月15号自动记一笔3500的房租，从招商银行出", intent="scheduled_txn",
       fields=[("action", lambda v: v == "create"), ("amount", lambda v: num_close(v, 3500)),
               ("frequency", lambda v: v == "monthly"), ("account", lambda v: has(v, "招商")),
               ("start_date", lambda v: str(v).endswith("-15"))]),
    D(id="sched-create-record-now", text="记一笔3500的房租，从招商银行出", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 3500))]),
    D(id="sched-create-weekly", text="每周三定时记50块地铁通勤", intent="scheduled_txn",
       fields=[("action", lambda v: v == "create"), ("frequency", lambda v: v == "weekly"),
               ("amount", lambda v: num_close(v, 50))]),
    D(id="sched-list", text="看看我有哪些定时记账", intent="scheduled_txn",
       fields=[("action", lambda v: v == "list")]),
    D(id="sched-delete", text="停掉那个每月3500的定时记账", intent="scheduled_txn",
       fields=[("action", lambda v: v == "delete")]),
    D(id="sched-transfer", text="每月1号自动从汇丰转5000到支付宝", intent="scheduled_txn",
       fields=[("action", lambda v: v == "create"), ("type", lambda v: v == "transfer"),
               ("account", lambda v: has(v, "汇丰")), ("to_account", lambda v: has(v, "支付宝"))]),
    D(id="sched-update-amt", text="把定时记账 #2 的金额改成4000", intent="scheduled_txn",
       fields=[("action", lambda v: v == "update"), ("schedule_id", lambda v: int(v) == 2),
               ("updates.amount", lambda v: num_close(v, 4000))]),
    D(id="budget-split", text="这个月预算5000，饮食2000，交通500", intent="budget_set",
       fields=[("total_limit", lambda v: num_close(v, 5000)),
               ("per_category_limits.饮食", lambda v: num_close(v, 2000)),
               ("per_category_limits.交通", lambda v: num_close(v, 500))]),
    D(id="subway-note", text="记一笔 12.5 地铁", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 12.5)), ("category", lambda v: in_set(v, ["交通"]))]),
    D(id="delete-tx", text="删除交易#12", intent="update_or_delete_transaction",
       fields=[("action", lambda v: v == "delete"), ("tx_id", lambda v: num_close(v, 12, 0.5))]),
    D(id="adjust-minus", text="八达通少了50块", intent="adjust_balance",
       fields=[("account", lambda v: has(v, "八达通")), ("amount", lambda v: num_close(v, -50))]),
    D(id="upd-acc-cur", text="把招商银行的默认货币改成CNY", intent="update_account",
       fields=[("name", lambda v: has(v, "招商")), ("updates.currency", lambda v: cur_eq(v, "CNY"))]),
    D(id="rename-ledger", text="把日常账本改名为生活", intent="update_ledger",
       fields=[("target_name", lambda v: has(v, "日常")), ("new_name", lambda v: has(v, "生活"))]),
    # HITL resume: classifier must merge answer into previously extracted fields
    D(id="resume-amount", text="45", intent="record_transaction",
       state=dict(intent="record_transaction",
                  pending_question="这笔的金额是多少？",
                  hitl_data={"type": "expense", "category": "饮食", "account": "支付宝", "currency": "HKD"}),
       fields=[("amount", lambda v: num_close(v, 45)), ("account", lambda v: has(v, "支付宝")),
               ("category", lambda v: in_set(v, ["饮食"]))]),
    D(id="resume-currency", text="港币", intent="create_account",
       state=dict(intent="create_account",
                  pending_question="账户「招商银行」使用哪种货币？回复3位货币码，例如 HKD / CNY / USD / JPY",
                  hitl_data={"name": "招商银行", "type": "bank"}),
       fields=[("currency", lambda v: cur_eq(v, "HKD")), ("name", lambda v: has(v, "招商"))]),
    D(id="fx-mismatch", text="今天吃火锅花了100人民币", intent="record_transaction",
       fields=[("currency", lambda v: cur_eq(v, "CNY")), ("amount", lambda v: num_close(v, 100))]),
    D(id="english-mixed", text="dinner 120 hkd cash", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 120)), ("currency", lambda v: cur_eq(v, "HKD")),
               ("account", lambda v: in_set(v, ["cash", "现金"]))]),
    D(id="nonsense", text="明天会下雨吗", intent="help", fields=[]),
    # analysis intent: composable/calc questions vs simple summaries
    D(id="analysis-compare", text="这个月和上个月哪个分类花得多", intent="analysis", fields=[]),
    D(id="analysis-forecast", text="按现在的速度月底会花多少", intent="analysis", fields=[]),
    D(id="analysis-guard-summary", text="这个月花了多少", intent="report_summary",
       fields=[("period", lambda v: v == "month")]),

    # ── previously-uncovered intents ──
    D(id="cat-create", text="新建分类 奶茶 支出", intent="manage_categories",
       fields=[("action", lambda v: v == "create"), ("name", lambda v: has(v, "奶茶")),
               ("type", lambda v: v == "expense")]),
    D(id="cat-list", text="看看我有哪些分类", intent="manage_categories",
       fields=[("action", lambda v: v == "list")]),
    D(id="cat-update", text="类别 报销的type改成income", intent="manage_categories",
       fields=[("action", lambda v: v == "update"), ("name", lambda v: has(v, "报销")),
               ("type", lambda v: v == "income")]),
    D(id="cat-update-bare", text="类别 报销 改成income", intent="manage_categories",
       fields=[("action", lambda v: v == "update"), ("name", lambda v: has(v, "报销")),
               ("type", lambda v: v == "income"), ("new_name", is_empty)]),
    D(id="cat-update-cn", text="把报销分类改成收入", intent="manage_categories",
       fields=[("action", lambda v: v == "update"), ("type", lambda v: v == "income")]),
    D(id="addcur-sgd", text="添加新加坡元 SGD", intent="add_currency",
       fields=[("code", lambda v: cur_eq(v, "SGD"))]),
    D(id="addcur-krw", text="帮我加上韩元", intent="add_currency",
       fields=[("code", lambda v: cur_eq(v, "KRW"))]),
    D(id="badvise-plan", text="帮我规划一下下个月15000的预算", intent="budget_advice",
       fields=[("total_limit", lambda v: num_close(v, 15000))]),
    D(id="badvise-plain", text="给我推荐一个预算方案", intent="budget_advice", fields=[]),
    D(id="bstatus-cur", text="这个月预算还剩多少", intent="budget_status", fields=[]),
    D(id="bstatus-sep", text="9月的预算执行情况", intent="budget_status",
       fields=[("period", lambda v: str(v) == _past_ym(9))]),
    D(id="receipt-image-only", text="", intent="parse_receipt",
       state=dict(image_path="/tmp/receipt.jpg"), det=True, fields=[]),
    D(id="receipt-text-image", text="记账", intent="parse_receipt",
       state=dict(image_path="/tmp/receipt.jpg"), fields=[]),
    D(id="receipt-mention", text="帮我记一下这张小票", intent="parse_receipt",
       state=dict(image_path="/tmp/receipt.jpg"), fields=[]),
    D(id="stmt-file-only", text="", intent="parse_statement",
       state=dict(file_path="/tmp/stmt.pdf"), det=True, fields=[]),
    D(id="stmt-file-note", text="这是汇丰的月结单", intent="parse_statement",
       state=dict(file_path="/tmp/stmt.pdf"), fields=[]),
    D(id="stmt-explicit", text="帮我核对一下这个月的银行月结单", intent="parse_statement", fields=[]),
    D(id="stmt-import-wechat", text="把微信账单导进来对一下账", intent="parse_statement", fields=[]),
    D(id="stmt-import-csv", text="我想导入团团导出的 CSV 账本", intent="parse_statement", fields=[]),
    D(id="acc-create-hsbc", text="新建账户 汇丰银行 HKD 123-456789-001", intent="create_account",
       fields=[("name", lambda v: has(v, "汇丰")), ("currency", lambda v: cur_eq(v, "HKD")),
               ("number", lambda v: has(v, "456789"))]),
    D(id="acc-create-alipay", text="添加一个支付宝账户", intent="create_account",
       fields=[("name", lambda v: has(v, "支付宝")), ("type", lambda v: v == "alipay")]),
    D(id="acc-create-nocur", text="开一个现金账户", intent="create_account",
       fields=[("name", lambda v: has(v, "现金")), ("currency", is_empty)]),
    D(id="del-ledger-jpy", text="删除日币账本", intent="delete_ledger",
       fields=[("target_name", lambda v: has(v, "日币"))]),
    D(id="del-ledger-travel", text="我要移除旅行账本", intent="delete_ledger",
       fields=[("target_name", lambda v: has(v, "旅行"))]),
    D(id="qlc-named", text="日币账本用的是什么货币", intent="query_ledger_currency",
       fields=[("target_name", lambda v: has(v, "日币"))]),
    D(id="qlc-current", text="当前账本是什么币种", intent="query_ledger_currency",
       fields=[("target_name", is_empty)]),
    D(id="qacc-list", text="我有哪些账户", intent="query_accounts",
       fields=[("action", lambda v: v == "list")]),
    D(id="qacc-balance", text="支付宝余额还有多少", intent="query_accounts",
       fields=[("action", lambda v: v == "balance"), ("account", lambda v: has(v, "支付宝"))]),
    D(id="qacc-types", text="都能添加哪些类型的账户", intent="query_accounts",
       fields=[("action", lambda v: v == "types")]),
    D(id="qacc-filter-bank", text="列一下我的银行账户", intent="query_accounts",
       fields=[("action", lambda v: v == "list"), ("type", lambda v: v == "bank")]),
    D(id="qtx-account-drill", text="日本旅游账户的支出明细", intent="query_transactions",
       fields=[("account", lambda v: has(v, "日本旅游"))]),
    D(id="del-acc-alipay", text="删除支付宝账户", intent="delete_account",
       fields=[("name", lambda v: has(v, "支付宝"))]),
    D(id="del-acc-cash", text="把现金账户移除", intent="delete_account",
       fields=[("name", lambda v: has(v, "现金"))]),
    D(id="help-whatcan", text="你能做什么", intent="help", fields=[]),

    # ── confusion families ──
    D(id="conf-balance-query", text="查一下汇丰银行的余额", intent="query_accounts",
       fields=[("action", lambda v: v == "balance")]),
    D(id="conf-adjust-set", text="汇丰银行余额改成5000", intent="adjust_balance",
       fields=[("mode", lambda v: v == "set"), ("amount", lambda v: num_close(v, 5000))]),
    D(id="conf-adjust-add", text="支付宝余额加300", intent="adjust_balance",
       fields=[("mode", lambda v: v == "add"), ("amount", lambda v: num_close(v, 300))]),
    D(id="conf-del-tx-nth", text="把第2笔交易删掉", intent="update_or_delete_transaction",
       fields=[("action", lambda v: v == "delete")]),
    D(id="conf-create-ledger-eur", text="开一本新账本用欧元", intent="create_ledger",
       fields=[("currency", lambda v: cur_eq(v, "EUR"))]),
    D(id="conf-switch-eur", text="换到欧元那本账本", intent="switch_ledger",
       fields=[("target_currency", lambda v: cur_eq(v, "EUR"))]),
    D(id="conf-summary-today", text="今天花了多少", intent="report_summary",
       fields=[("period", lambda v: v == "today")]),
    D(id="conf-period-lastmonth", text="上个月的报告", intent="report_period",
       fields=[("type", lambda v: v == "monthly"), ("period", lambda v: str(v) == LAST_MONTH_YM)]),
    D(id="conf-period-bill", text="9月账单", intent="report_period",
       fields=[("type", lambda v: v == "monthly"), ("period", lambda v: str(v) == _past_ym(9))]),
    D(id="conf-analysis-monthmax", text="哪个月花得最多", intent="analysis", fields=[]),
    D(id="conf-analysis-weekcmp", text="这周和上周哪个花得多", intent="analysis", fields=[]),
    D(id="conf-display-jpy", text="用日元统计这个月", intent="report_summary",
       fields=[("display_currency", lambda v: cur_eq(v, "JPY"))]),
    D(id="conf-target-ledger", text="本月日币账本花了多少", intent="report_summary",
       fields=[("target_ledger", lambda v: has(v, "日币"))]),
    D(id="conf-period-range", text="8月20日到9月5日的开销", intent="report_period",
       fields=[("type", lambda v: v == "custom"),
               ("start_date", lambda v: str(v) == f"{RANGE_YEAR}-08-20"),
               ("end_date", lambda v: str(v) == f"{RANGE_YEAR}-09-05")]),
    D(id="conf-upd-number", text="把汇丰银行卡号设为123-456789-001", intent="update_account",
       fields=[("name", lambda v: has(v, "汇丰")), ("updates.number", lambda v: has(v, "456789"))]),
    D(id="conf-offbook", text="这张公司卡是公账，设为表外", intent="update_account",
       fields=[("updates.off_book", is_true)]),
    D(id="conf-qlc-vs-switch", text="日常账本是什么货币", intent="query_ledger_currency",
       fields=[("target_name", lambda v: has(v, "日常"))]),

    # ── ellipsis follow-ups (need history) ──
    D(id="ell-lastweek", text="那上周呢", intent="report_period",
       state=dict(conversation_history=[
           {"role": "user", "content": "本月汇总"},
           {"role": "assistant", "content": "本月（10月）总支出 3,245.10 HKD，共 42 笔。饮食 1,200 / 交通 380 / 其它 1,665。"}]),
       fields=[("type", lambda v: v == "custom")]),
    D(id="ell-display-cur", text="换成日元看看", intent="report_summary",
       state=dict(conversation_history=[
           {"role": "user", "content": "这个月汇总"},
           {"role": "assistant", "content": "本月总支出 3,245.10 HKD，共 42 笔。"}]),
       fields=[("display_currency", lambda v: cur_eq(v, "JPY"))]),
    D(id="ell-category-detail", text="其它包括哪些", intent="query_transactions",
       state=dict(conversation_history=[
           {"role": "user", "content": "日币账本这个月报告"},
           {"role": "assistant", "content": "日币账本月度支出：饮食 32,000 JPY、交通 4,500 JPY、其它 1,200 JPY。"}]),
       fields=[("category", lambda v: has(v, "其它")), ("target_ledger", lambda v: has(v, "日币"))]),
    D(id="ell-tx-nth", text="第3笔改成餐饮", intent="update_or_delete_transaction",
       state=dict(conversation_history=[
           {"role": "user", "content": "最近5笔"},
           {"role": "assistant", "content":
               "最近5笔交易：\n1. #17 午饭 45 CNY 饮食\n2. #16 地铁 12.5 CNY 交通"
               "\n3. #42 星巴克 38 CNY 饮食\n4. #15 打车 55 CNY 交通\n5. #14 超市 210 CNY 生活"}]),
       fields=[("action", lambda v: v == "update"), ("tx_id", lambda v: num_close(v, 42, 0.5)),
               ("updates.category", lambda v: has(v, "饮食"))]),
    D(id="ell-more", text="再来10笔", intent="query_transactions",
       state=dict(conversation_history=[
           {"role": "user", "content": "最近5笔"},
           {"role": "assistant", "content": "最近5笔交易：#17 午饭、#16 地铁、#42 星巴克、#15 打车、#14 超市。"}]),
       fields=[("limit", lambda v: num_close(v, 10, 0.5))]),

    # ── HITL resume: menu answers + new-topic during pending ──
    D(id="menu-answer-3", text="3", intent="record_transaction",
       state=dict(pending_question="要记到哪个账户？① 支付宝 ② 微信 ③ 现金",
                  intent="record_transaction",
                  preliminary_data={"type": "expense", "amount": 45, "category": "饮食"}),
       det=True, fields=[]),
    D(id="menu-switch-choice", text="日币", intent="record_transaction",
       state=dict(pending_question="要切换到哪本账本继续记账？",
                  intent="record_transaction",
                  preliminary_data={"user_choice": "switch_ledger", "type": "expense", "amount": 500}),
       det=True, fields=[]),
    D(id="resume-newtopic", text="先帮我看看这个月花了多少", intent="report_summary",
       state=dict(intent="record_transaction",
                  pending_question="这笔的金额是多少？",
                  hitl_data={"type": "expense", "category": "饮食"}),
       fields=[("period", lambda v: v == "month"), ("$.answers_pending", lambda v: v is False)]),

    # ── date / slot extraction reinforcement ──
    D(id="rec-backdated", text="前天午饭花了50", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 50)), ("date", lambda v: str(v) == _days_ago(2))]),
    D(id="rec-yesterday-taxi", text="昨天打车 28 块", intent="record_transaction",
       fields=[("date", lambda v: str(v) == _days_ago(1)), ("category", lambda v: in_set(v, ["交通"]))]),
    D(id="rec-transfer", text="从汇丰转500到支付宝", intent="record_transaction",
       fields=[("type", lambda v: v == "transfer"), ("account", lambda v: has(v, "汇丰")),
               ("to_account", lambda v: has(v, "支付宝")), ("amount", lambda v: num_close(v, 500))]),
    D(id="rec-merchant", text="在惠康超市买菜 128 港币", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 128)), ("currency", lambda v: cur_eq(v, "HKD")),
               ("merchant", lambda v: has(v, "惠康"))]),
    D(id="fx-jpy-cny", text="日元兑人民币汇率", intent="exchange_rate_query",
       fields=[("from_currency", lambda v: cur_eq(v, "JPY")), ("to_currency", lambda v: cur_eq(v, "CNY"))]),
    D(id="budget-next-month", text="下个月预算8000", intent="budget_set",
       fields=[("period", lambda v: str(v) == NEXT_MONTH_YM), ("total_limit", lambda v: num_close(v, 8000))]),
    D(id="period-annual-lastyear", text="去年的报告", intent="report_period",
       fields=[("type", lambda v: v == "annual"), ("period", lambda v: str(v) == LAST_YEAR)]),
    D(id="rename-ledger-2", text="把日币账本改名为日本", intent="update_ledger",
       fields=[("target_name", lambda v: has(v, "日币")), ("new_name", lambda v: has(v, "日本"))]),

    # ── i18n input robustness (I18N_DESIGN.md pin 5): EN + Traditional ──
    D(id="i18n-en-backdated", text="lunch last Tuesday 45", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 45)),
               # both "most recent Tuesday" and "Tuesday of last week" are
               # valid readings of "last Tuesday" — any correct Tuesday passes
               ("date", lambda v: str(v) in (_last_weekday(1), _last_weekday(1, 1)))]),
    D(id="i18n-en-summary", text="how much did I spend this month", intent="report_summary",
       fields=[("period", lambda v: v == "month")]),
    D(id="i18n-en-top3", text="my 3 biggest expenses", intent="query_transactions",
       fields=[("order", lambda v: v == "amount_desc"), ("limit", lambda v: num_close(v, 3, 0.5)),
               ("type", lambda v: v == "expense")]),
    D(id="i18n-en-create-ledger", text="create a new ledger for my Japan trip in yen",
       intent="create_ledger",
       fields=[("currency", lambda v: cur_eq(v, "JPY")), ("name", lambda v: bool(str(v or "").strip()))]),
    D(id="i18n-en-budget", text="set a budget of 5000 for this month", intent="budget_set",
       fields=[("total_limit", lambda v: num_close(v, 5000)), ("period", lambda v: str(v) == THIS_MONTH_YM)]),
    D(id="i18n-trad-record", text="午餐 45 人民幣 支付寶", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 45)), ("currency", lambda v: cur_eq(v, "CNY")),
               ("account", lambda v: in_set(v, ["支付宝", "支付寶"]))]),
    D(id="i18n-trad-period", text="上個月的報告", intent="report_period",
       fields=[("type", lambda v: v == "monthly"), ("period", lambda v: str(v) == LAST_MONTH_YM)]),
]


def get_field(data, path):
    if path.startswith("$"):
        raise ValueError(f"$. paths belong to out_fields handling, got {path}")
    cur = data or {}
    for p in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


# ── model presets ───────────────────────────────────────────────────

PRESETS = {
    "ds-flash": dict(llm_api_url="https://api.deepseek.com/v1", model_name="deepseek-flash",
                     llm_disable_thinking=False, needs_key=True),
    "ds-v4-pro": dict(llm_api_url="https://api.deepseek.com/v1", model_name="deepseek-v4-pro",
                      llm_disable_thinking=False, needs_key=True),
}
DEFAULT_MODELS = ["ds-flash", "ds-v4-pro"]


def resolve_api_key(cli_key: str | None) -> str | None:
    if cli_key:
        return cli_key
    import os
    if os.getenv("LLM_API_KEY"):
        return os.getenv("LLM_API_KEY")
    env_file = Path(__file__).resolve().parent.parent / ".env"
    text = env_file.read_text() if env_file.exists() else ""
    m = re.search(r"^LLM_API_KEY=(\S+)", text, re.M)
    if m:
        return m.group(1)
    return None


async def eval_model(name: str, cfg: dict, api_key: str | None) -> dict | None:
    from app.agent import config as agent_config
    from app.agent.graphs.classifier import intent_classifier_node

    for k in ("llm_api_url", "model_name", "llm_disable_thinking"):
        setattr(agent_config.settings, k, cfg[k])
    agent_config.settings.llm_api_key = (api_key or "") if cfg.get("needs_key") else ""

    rows = []
    for c in CASES:
        state = {"text": c["text"], "user_id": 1, "current_ledger_id": 1,
                 "current_ledger_currency": "HKD", "current_ledger_name": "日常",
                 "conversation_history": [], **c.get("state", {})}
        t0 = time.perf_counter()
        out = await intent_classifier_node(state)
        ms = (time.perf_counter() - t0) * 1000

        intent_ok = out.get("intent") == c["intent"]
        field_misses = []
        for fpath, check in c["fields"]:
            got = out.get(fpath.lstrip("$.")) if fpath.startswith("$.") else get_field(out.get("preliminary_data"), fpath)
            if not check(got):
                field_misses.append(f"{fpath}={got!r}")
        rows.append(dict(id=c["id"], det=c.get("det", False), ms=round(ms, 1),
                         intent_ok=intent_ok, got=out.get("intent"),
                         field_misses=field_misses))
        await asyncio.sleep(0.1)  # be polite to shared endpoints

    llm_rows = [r for r in rows if not r["det"]]
    lat = sorted(r["ms"] for r in llm_rows)

    def pct(p):
        return round(lat[min(len(lat) - 1, int(len(lat) * p))], 0) if lat else 0.0

    return {
        "preset": name, "model": cfg["model_name"], "ts": date.today().isoformat(),
        "cases": rows,
        "summary": {
            "n": len(CASES),
            "intent_ok": sum(r["intent_ok"] for r in rows),
            "field_checks": sum(len(c["fields"]) for c in CASES) - sum(len(r["field_misses"]) for r in rows),
            "field_total": sum(len(c["fields"]) for c in CASES),
            "avg_s": round(sum(lat) / len(lat) / 1000, 2) if lat else 0.0,
            "p50_ms": pct(0.5), "p95_ms": pct(0.95),
            "intent_fails": [f'{r["id"]}: {r["got"]!r}' for r in rows if not r["intent_ok"]],
            "field_fails": [f'{r["id"]}: {", ".join(r["field_misses"])}' for r in rows if r["field_misses"]],
        },
    }


def print_summary(r: dict) -> None:
    s = r["summary"]
    print(f"\n{r['preset']} ({r['model']})  {s['intent_ok']}/{s['n']} intent, "
          f"{s['field_checks']}/{s['field_total']} fields, "
          f"avg {s['avg_s']}s  p50 {s['p50_ms']}ms  p95 {s['p95_ms']}ms")
    for f in s["intent_fails"]:
        print(f"  intent MISS {f}")
    for f in s["field_fails"]:
        print(f"  field MISS {f}")


def compare(a_path: str, b_path: str) -> int:
    a = json.loads(Path(a_path).read_text())
    b = json.loads(Path(b_path).read_text())
    a_map = {c["id"]: c for c in a["cases"]}
    b_map = {c["id"]: c for c in b["cases"]}
    print(f'A: {a["preset"]} ({a["model"]})  intent {a["summary"]["intent_ok"]}/{a["summary"]["n"]}\n'
          f'B: {b["preset"]} ({b["model"]})  intent {b["summary"]["intent_ok"]}/{b["summary"]["n"]}')

    regressed, improved = [], []
    for cid in sorted(set(a_map) & set(b_map)):
        ca, cb = a_map[cid], b_map[cid]
        fa, fb = bool(ca["field_misses"]), bool(cb["field_misses"])
        if not ca["intent_ok"] and cb["intent_ok"] and not fb:
            improved.append(f"{cid}: {ca['got']!r} → ok")
        elif ca["intent_ok"] and not cb["intent_ok"]:
            regressed.append(f"{cid}: ok → {cb['got']!r}")
        elif ca["intent_ok"] and cb["intent_ok"] and fa != fb:
            (regressed if fb else improved).append(
                f"{cid}: fields {ca['field_misses'] or '—'} → {cb['field_misses'] or '—'}")
    print(f"\nregressed ({len(regressed)}):")
    for l in regressed:
        print(f"  {l}")
    print(f"improved ({len(improved)}):")
    for l in improved:
        print(f"  {l}")
    return 1 if regressed else 0


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", nargs="+", choices=sorted(PRESETS), default=DEFAULT_MODELS)
    ap.add_argument("--api-key", help="override DeepSeek API key")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "eval_results"),
                    help="dir for per-run JSON results")
    ap.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"),
                    help="diff two result files and exit")
    args = ap.parse_args()

    if args.compare:
        sys.exit(compare(args.compare[0], args.compare[1]))

    api_key = resolve_api_key(args.api_key)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in args.models:
        cfg = PRESETS[name]
        if cfg.get("needs_key") and not api_key:
            print(f"[skip] {name}: no API key (--api-key / $LLM_API_KEY / .env)")
            continue
        print(f"[run ] {name} ({cfg['model_name']}) …", flush=True)
        try:
            r = await eval_model(name, cfg, api_key)
        except Exception as e:  # endpoint down / auth refused — keep other models runnable
            print(f"[fail] {name}: {type(e).__name__}: {e}")
            continue
        ts = time.strftime("%Y%m%d-%H%M")
        path = out_dir / f"{name}-{ts}.json"
        path.write_text(json.dumps(r, ensure_ascii=False, indent=1))
        print_summary(r)
        print(f"[save] {path}")


if __name__ == "__main__":
    asyncio.run(main())
