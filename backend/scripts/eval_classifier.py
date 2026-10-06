#!/usr/bin/env python3
"""Eval the intent-classifier quality/latency of candidate LLM endpoints.

Runs 23 realistic LedgerMind cases (simple bookkeeping / tricky parsing /
HITL resume-merge / mixed language / nonsense) through the REAL
intent_classifier_node and scores intent + field extraction leniently.

Usage (from backend/):
    uv run python scripts/eval_classifier.py                 # all presets
    uv run python scripts/eval_classifier.py --models local-nothink ds-flash
    uv run python scripts/eval_classifier.py --models ds-v4-pro --api-key sk-...

Presets:
    local-nothink  local vLLM Qwen3.6, thinking disabled (fast)
    local-think    local vLLM Qwen3.6, default thinking (~16s/call)
    ds-flash       DeepSeek deepseek-chat (alias of flash tier)
    ds-v4-pro      DeepSeek top tier

DeepSeek key resolution: --api-key > $LLM_API_KEY > active .env line
(a commented `# LLM_API_KEY=sk-...` in .env is also accepted, with a notice).
"""

import argparse
import asyncio
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # backend/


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


# ── cases ───────────────────────────────────────────────────────────

D = dict
CASES = [
    D(id="simple-lunch", text="支出 午饭 45 CNY 支付宝", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 45)), ("currency", lambda v: cur_eq(v, "CNY")),
               ("account", lambda v: has(v, "支付宝")), ("type", lambda v: v == "expense")]),
    D(id="income-salary", text="工资到账 25000，汇丰银行", intent="record_transaction",
       fields=[("amount", lambda v: num_close(v, 25000)), ("type", lambda v: v == "income"),
               ("account", lambda v: has(v, "汇丰"))]),
    D(id="month-summary", text="本月汇总", intent="report_summary",
       fields=[("period", lambda v: v == "month")]),
    D(id="recent-5", text="最近5笔", intent="query_transactions",
       fields=[("limit", lambda v: num_close(v, 5, 0.5))]),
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
       state=dict(pending_question="这笔的金额是多少？",
                  hitl_data={"type": "expense", "category": "饮食", "account": "支付宝", "currency": "HKD"}),
       fields=[("amount", lambda v: num_close(v, 45)), ("account", lambda v: has(v, "支付宝")),
               ("category", lambda v: in_set(v, ["饮食"]))]),
    D(id="resume-currency", text="港币", intent="create_account",
       state=dict(pending_question="账户「招商银行」使用哪种货币？回复3位货币码，例如 HKD / CNY / USD / JPY",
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
]


def get_field(data, path):
    cur = data or {}
    for p in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


# ── model presets ───────────────────────────────────────────────────

LOCAL_VLLM = "http://10.6.88.13:8003/v1"
LOCAL_MODEL = "Qwen/Qwen3.6-35B-A3B"

PRESETS = {
    "local-nothink": dict(llm_api_url=LOCAL_VLLM, model_name=LOCAL_MODEL,
                          llm_api_key="", llm_disable_thinking=True),
    "local-think": dict(llm_api_url=LOCAL_VLLM, model_name=LOCAL_MODEL,
                        llm_api_key="", llm_disable_thinking=False),
    "ds-flash": dict(llm_api_url="https://api.deepseek.com/v1", model_name="deepseek-chat",
                     llm_disable_thinking=False, needs_key=True),
    "ds-v4-pro": dict(llm_api_url="https://api.deepseek.com/v1", model_name="deepseek-v4-pro",
                      llm_disable_thinking=False, needs_key=True),
}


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
    m = re.search(r"^#\s*LLM_API_KEY=(sk-\S+)", text, re.M)  # tolerate commented key
    if m:
        print(f"[notice] using commented-out LLM_API_KEY from {env_file.name}")
        return m.group(1)
    return None


async def eval_model(name: str, cfg: dict, api_key: str | None) -> dict | None:
    from app.agent import config as agent_config
    from app.agent.graphs.classifier import intent_classifier_node

    for k in ("llm_api_url", "model_name", "llm_disable_thinking"):
        setattr(agent_config.settings, k, cfg[k])
    agent_config.settings.llm_api_key = (api_key or "") if cfg.get("needs_key") else ""

    intent_ok = field_pts = field_total = 0
    total_ms = 0.0
    fails = []
    for c in CASES:
        state = {"text": c["text"], "user_id": 1, "current_ledger_id": 1,
                 "current_ledger_currency": "HKD", "current_ledger_name": "日常",
                 "conversation_history": [], **c.get("state", {})}
        t0 = time.perf_counter()
        out = await intent_classifier_node(state)
        total_ms += (time.perf_counter() - t0) * 1000

        ok = out.get("intent") == c["intent"]
        intent_ok += ok
        if not ok:
            fails.append(f'{c["id"]}: intent={out.get("intent")!r}')
        data = out.get("preliminary_data") or {}
        for fpath, check in c["fields"]:
            field_total += 1
            got = get_field(data, fpath)
            if check(got):
                field_pts += 1
            else:
                fails.append(f'{c["id"]}: {fpath}={got!r}')
        await asyncio.sleep(0.1)  # be polite to shared endpoints

    return {"name": name, "model": cfg["model_name"], "intent": intent_ok, "n": len(CASES),
            "fields": field_pts, "field_total": field_total,
            "avg_s": total_ms / len(CASES) / 1000, "fails": fails}


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", nargs="+", choices=sorted(PRESETS), default=sorted(PRESETS))
    ap.add_argument("--api-key", help="override DeepSeek API key")
    args = ap.parse_args()

    api_key = resolve_api_key(args.api_key)
    results = []
    for name in args.models:
        cfg = PRESETS[name]
        if cfg.get("needs_key") and not api_key:
            print(f"[skip] {name}: no API key (--api-key / $LLM_API_KEY / .env)")
            continue
        print(f"[run ] {name} ({cfg['model_name']}) …", flush=True)
        r = await eval_model(name, cfg, api_key)
        results.append(r)

    print(f"\n{'model':<14}{'intent':>10}{'fields':>10}{'avg':>8}   misses")
    for r in results:
        print(f"{r['name']:<14}{r['intent']:>4}/{r['n']:<4}{r['fields']:>4}/{r['field_total']:<4}"
              f"{r['avg_s']:>6.2f}s   {', '.join(r['fails']) if r['fails'] else '—'}")


if __name__ == "__main__":
    asyncio.run(main())
