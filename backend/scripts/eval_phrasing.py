#!/usr/bin/env python3
"""Eval the import HITL answer-parsing layers (regex + L2 op normalizer).

Corpus = the real chat phrasings that hit walls on 2026-10-12 plus grammar
variants, across the three mapping rounds (account / category / ledger).
Each case runs the REAL `_parse_answers` pipeline — regex first, ONE LLM
normalizer call on leftovers — and scores the produced {序号: 答案} after
canonicalization (skip synonyms fold to 跳过).

Prompt-change gate: any edit to _ANSWER_NORM_PROMPT / _ANSWER_KIND_HINTS /
_OPS_BY_KIND must rerun this against the committed baseline (--compare).

Usage (from backend/):
    uv run python scripts/eval_phrasing.py --models ds-flash
    uv run python scripts/eval_phrasing.py --compare phrasing-ds-flash-*.json ...
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # backend/
sys.path.insert(0, str(Path(__file__).resolve().parent))         # scripts/ (eval_classifier)

from eval_classifier import PRESETS, resolve_api_key  # noqa: E402

_SKIP_CANON = {"跳过", "忽略", "skip", "不映射", "不用", "不用了", "不要"}


def _canon(answers: dict[int, str]) -> dict[int, str]:
    return {i: ("跳过" if v.strip().lower() in _SKIP_CANON else v.strip())
            for i, v in (answers or {}).items()}


# kind, items, text, expected (canonical) — ids cite the chat line when real
CASES = [
    dict(id="acc-grammar", kind="account",
         items=["不计入账户", "FUTU 舅舅", "富融美元", "fusion", "建行亚洲银联", "中银人民币"],
         text="1=新建 2-6=跳过",
         expect={1: "新建", 2: "跳过", 3: "跳过", 4: "跳过", 5: "跳过", 6: "跳过"}),
    dict(id="acc-free-except", kind="account",
         items=["招商银行储蓄卡(7211)", "零钱", "零钱通", "FUTU 舅舅"],
         text="除了1都跳过",
         expect={2: "跳过", 3: "跳过", 4: "跳过"}),
    dict(id="acc-free-all", kind="account",
         items=["不计入账户", "FUTU 舅舅", "富融美元", "建行亚洲银联"],
         text="全跳过",
         expect={1: "跳过", 2: "跳过", 3: "跳过", 4: "跳过"}),
    dict(id="acc-free-rest", kind="account",
         items=["不计入账户", "FUTU 舅舅", "富融美元", "fusion"],
         text="3=fusion美元，其余跳过",
         expect={1: "跳过", 2: "跳过", 3: "fusion美元", 4: "跳过"}),
    dict(id="acc-free-ordinal-words", kind="account",
         items=["招商银行储蓄卡(7211)", "零钱", "零钱通"],
         text="第2个用微信钱包，1是恒生银行",
         expect={1: "恒生银行", 2: "微信钱包"}),
    dict(id="cat-grammar", kind="category",
         items=["蔬菜", "水果", "借出"], text="1-3=跳过",
         expect={1: "跳过", 2: "跳过", 3: "跳过"}),
    dict(id="cat-free-except", kind="category",
         items=["蔬菜", "水果", "借出"], text="除了1全跳过",
         expect={2: "跳过", 3: "跳过"}),
    dict(id="cat-free-named", kind="category",
         items=["蔬菜", "水果", "借出"], text="蔬菜用餐饮，其他不映射",
         expect={1: "餐饮", 2: "跳过", 3: "跳过"}),
    dict(id="led-grammar", kind="ledger",
         items=["甲本", "乙本", "丙本"], text="1=港币本 2-3=跳过",
         expect={1: "港币本", 2: "跳过", 3: "跳过"}),
    dict(id="led-free-none", kind="ledger",
         items=["甲本", "乙本"], text="这些账本都不用了",
         expect={1: "跳过", 2: "跳过"}),
    dict(id="led-free-ordinal", kind="ledger",
         items=["甲本", "乙本", "丙本"], text="前两个跳过，最后一个是港币本",
         expect={1: "跳过", 2: "跳过", 3: "港币本"}),
]


# ── action-round corpus: synthetic payload, L2 op normalizer directly ──
_ACTION_PAYLOAD = {
    "missing": [
        {"date": "2026-09-01", "merchant": "永辉超市", "amount": 68.1, "currency": "CNY"},
        {"date": "2026-09-03", "merchant": "美团", "amount": 25.0, "currency": "CNY"},
        {"date": "2026-09-05", "merchant": "顺丰", "amount": 12.5, "currency": "CNY"},
    ],
    "fixes": [{"key": "A", "kind": "amount", "detail": "金额记错"}],
    "fills": [{"key": "C", "merchant": "WECHAT PAY"}],
    "account_map": {"wechat": 1, "零钱": 2},
    "skipped_labels": [],
}

ACTION_CASES = [
    dict(id="act-free-record", text="把1到3笔都记上",
         expect={"missing": [1, 2, 3]}),
    dict(id="act-free-fix", text="A那笔记错了改一下",
         expect={"fixes": {"A": "改"}}),
    dict(id="act-free-mixed", text="前两笔记上，C补上商户",
         expect={"missing": [1, 2], "fills": ["C"]}),
    dict(id="act-free-remap", text="wechat 那个弄成 WechatHK",
         expect={"remaps": [("wechat", "WechatHK")]}),
    dict(id="act-free-ignore", text="这些都不用管了",
         expect={"ignore": True}),
    dict(id="act-free-garbage", text="今天天气不错", expect={}),
]


def _ops_key(o: dict):
    return (o.get("op", ""), o.get("index", o.get("key", o.get("label", ""))))


def _act_effect(ops: list[dict]) -> dict:
    """Compare by translated EFFECT, not raw op shape — two singleton
    records equal one range after _action_ops_to_parsed. Empty keys prune
    away so expects stay minimal."""
    remaps = sorted((o["label"], o["value"]) for o in ops if o["op"] == "remap")
    from app.agent.graphs.nodes.ledger_import import _action_ops_to_parsed
    p = _action_ops_to_parsed(ops)
    return {k: v for k, v in {
        "missing": sorted(p["missing"]),
        "fixes": dict(sorted(p["fixes"].items())),
        "fills": sorted(p["fills"]),
        "ignore": p["ignore"], "remaps": remaps,
    }.items() if v}


async def eval_model(name: str, cfg: dict, api_key: str | None) -> dict:
    from app.agent import config as agent_config
    from app.agent.graphs.nodes import ledger_import as li_mod

    for k in ("llm_api_url", "model_name", "llm_disable_thinking"):
        setattr(agent_config.settings, k, cfg[k])
    agent_config.settings.llm_api_key = (api_key or "") if cfg.get("needs_key") else ""

    rows = []
    for c in CASES:
        t0 = time.perf_counter()
        answers, _bad, _llm = await li_mod._parse_answers(c["text"], c["items"], c["kind"])
        ms = (time.perf_counter() - t0) * 1000
        got = _canon(answers)
        ok = got == c["expect"]
        rows.append(dict(id=c["id"], kind=c["kind"], ms=round(ms, 1), ok=ok,
                         got=got, expect=c["expect"]))
        print(f"  [{'PASS' if ok else 'MISS'}] {c['id']}: got={got}"
              + ("" if ok else f" expect={c['expect']}"))
        await asyncio.sleep(0.1)

    for c in ACTION_CASES:
        t0 = time.perf_counter()
        ops = await li_mod._normalize_action_ops(c["text"], _ACTION_PAYLOAD)
        ms = (time.perf_counter() - t0) * 1000
        got = _act_effect(ops)
        ok = got == c["expect"]
        rows.append(dict(id=c["id"], kind="action", ms=round(ms, 1), ok=ok,
                         got=got, expect=c["expect"]))
        print(f"  [{'PASS' if ok else 'MISS'}] {c['id']}: got={got}"
              + ("" if ok else f" expect={c['expect']}"))
        await asyncio.sleep(0.1)

    n_ok = sum(1 for r in rows if r["ok"])
    return dict(model=name, cases=rows, summary=dict(
        total=len(rows), passed=n_ok,
        by_kind={k: dict(total=sum(1 for r in rows if r["kind"] == k),
                         passed=sum(1 for r in rows if r["kind"] == k and r["ok"]))
                 for k in sorted({r["kind"] for r in rows})}))


def compare(a_path: str, b_path: str) -> int:
    a = json.loads(Path(a_path).read_text())
    b = json.loads(Path(b_path).read_text())
    print(f"{a['model']} {a['summary']['passed']}/{a['summary']['total']}  →  "
          f"{b['model']} {b['summary']['passed']}/{b['summary']['total']}")
    regressed = False
    for rb in b["cases"]:
        ra = next((x for x in a["cases"] if x["id"] == rb["id"]), None)
        if ra is None:
            print(f"  [NEW ] {rb['id']}: {'PASS' if rb['ok'] else 'MISS'}")
            continue
        if ra["ok"] and not rb["ok"]:
            regressed = True
            print(f"  [REG ] {rb['id']}: was PASS → MISS  got={rb['got']}")
        elif not ra["ok"] and rb["ok"]:
            print(f"  [FIX ] {rb['id']}")
    print("regressed" if regressed else "no regression")
    return 1 if regressed else 0


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", nargs="+", choices=sorted(PRESETS), default=["ds-flash"])
    ap.add_argument("--api-key")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "eval_results"))
    ap.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"))
    args = ap.parse_args()

    if args.compare:
        sys.exit(compare(args.compare[0], args.compare[1]))

    api_key = resolve_api_key(args.api_key)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in args.models:
        cfg = PRESETS[name]
        if cfg.get("needs_key") and not api_key:
            print(f"[skip] {name}: no API key")
            continue
        print(f"[run ] {name} ({cfg['model_name']}) …", flush=True)
        try:
            r = await eval_model(name, cfg, api_key)
        except Exception as e:
            print(f"[fail] {name}: {type(e).__name__}: {e}")
            continue
        path = out_dir / f"phrasing-{name}-{time.strftime('%Y%m%d-%H%M')}.json"
        path.write_text(json.dumps(r, ensure_ascii=False, indent=1))
        s = r["summary"]
        print(f"[save] {path}   {s['passed']}/{s['total']} passed")


if __name__ == "__main__":
    asyncio.run(main())
