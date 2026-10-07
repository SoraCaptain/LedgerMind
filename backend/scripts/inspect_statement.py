"""Statement reconcile eyeballer — one PDF, full extraction pipeline, no DB.

Feeds a real monthly-statement PDF through extract_pdf_text → LLM extraction
(STATEMENT_EXTRACTION_PROMPT) → normalize_statement_entries, then prints the
entries for human quality checks. Uses the OCR_* endpoint settings (they may
point at a hosted vision model while the agent LLM stays local), and never
touches the database — matching has its own tests.

Usage (from backend/):
    uv run python scripts/inspect_statement.py <file.pdf> [--password P] [--max-pages N]

--password omitted on an encrypted PDF prompts via getpass (never in shell
history). INSPECT_RAW=<path> additionally dumps the raw extraction JSON —
it contains REAL statement transactions: local scratch only, never commit.
"""

import argparse
import base64
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from app.agent.config import settings as agent_settings
from app.agent.graphs.nodes.statements import _MAX_LLM_CHARS
from app.agent.graphs.prompts import STATEMENT_EXTRACTION_PROMPT
from app.agent.graphs.utils import _safe_json
from app.services.pdf_extract import extract_pdf_text
from app.services.reconciliation import normalize_statement_entries


def _chat_url() -> str:
    return (agent_settings.ocr_api_url or agent_settings.llm_api_url).rstrip("/") + "/chat/completions"


def _headers() -> dict:
    key = agent_settings.ocr_api_key or agent_settings.llm_api_key or "dummy"
    return {"Authorization": f"Bearer {key}"}


def _chat(payload: dict) -> dict:
    """POST /chat/completions; retries once without the thinking toggle when
    the endpoint rejects the extra param (local vLLM)."""
    with httpx.Client(timeout=agent_settings.ocr_timeout) as client:
        resp = client.post(_chat_url(), json=payload, headers=_headers())
    if resp.status_code == 400 and "thinking" in payload:
        payload = {k: v for k, v in payload.items() if k != "thinking"}
        with httpx.Client(timeout=agent_settings.ocr_timeout) as client:
            resp = client.post(_chat_url(), json=payload, headers=_headers())
    resp.raise_for_status()
    return resp.json()


def ocr_page(png: bytes, page_no: int) -> str:
    """Scanned-page transcription through the configured vision endpoint."""
    data_url = f"data:image/png;base64,{base64.b64encode(png).decode()}"
    data = _chat({
        "model": agent_settings.ocr_model or agent_settings.model_name,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": "逐字转录图片中的所有文字，保持行序，不要解释。"},
        ]}],
        "max_tokens": 4096,
        "temperature": 0,
        "thinking": {"type": "disabled"},
    })
    return data["choices"][0]["message"]["content"].strip()


def extract_entries(text: str) -> dict:
    data = _chat({
        "model": agent_settings.ocr_model or agent_settings.model_name,
        "messages": [{"role": "user", "content": STATEMENT_EXTRACTION_PROMPT + "\n\nPDF文本：\n" + text}],
        "max_tokens": 8192,
        "temperature": 0,
        # hosted reasoning models burn the token budget on thinking before
        # emitting JSON (observed: finish=length with 0 content chars)
        "thinking": {"type": "disabled"},
    })
    return _safe_json(data["choices"][0]["message"]["content"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--password", default=None)
    ap.add_argument("--max-pages", type=int, default=agent_settings.reconcile_max_pages)
    args = ap.parse_args()

    password = args.password
    res = extract_pdf_text(
        args.pdf, password, ocr_page_fn=ocr_page, max_pages=args.max_pages
    )
    if res.needs_pass and password is None:
        password = getpass.getpass("PDF 密码: ")
        res = extract_pdf_text(
            args.pdf, password, ocr_page_fn=ocr_page, max_pages=args.max_pages
        )
    if res.needs_pass:
        sys.exit("密码不正确（已重试一次）——用 --password 传入或检查密码")
    if not res.text.strip():
        sys.exit("未能从 PDF 提取文字（扫描件 OCR 失败或文件损坏）")
    print(f"extract: pages={res.pages}/{res.total_pages} scanned={res.is_scanned} "
          f"truncated={res.truncated} chars={len(res.text)}")

    extraction = extract_entries(res.text[:_MAX_LLM_CHARS])
    normalized = normalize_statement_entries(extraction)

    print(f"doc_type={normalized.doc_type} bank={normalized.bank!r} last4={normalized.card_last4!r} "
          f"period={normalized.period_start}~{normalized.period_end}"
          f"{' (derived)' if normalized.period_derived else ''}")
    print(f"entries={len(normalized.entries)} excluded={len(normalized.excluded)} "
          f"truncated_entries={normalized.truncated_entries}")
    counts: dict[str, int] = {}
    for e in normalized.entries:
        counts[f"{e.type}/{e.currency}"] = counts.get(f"{e.type}/{e.currency}", 0) + 1
    print("type/currency:", counts)

    for e in normalized.entries:
        flags = "".join(
            s for s, on in (
                ("!", e.dir_conflict), ("B", e.balance_mismatch), ("C", e.currency_missing),
                ("D", e.date_unparsed), ("O", e.out_of_period),
            ) if on
        )
        date = e.date.isoformat() if e.date else "????-??-??"
        post = f"→{e.post_date.isoformat()}" if e.post_date and e.post_date != e.trade_date else ""
        print(f"  {date}{post} {e.type:7s} {e.amount:>10} {e.currency or '???':3s} "
              f"[{e.kind:8s}] {flags:5s} {e.merchant[:38]}")
    for e in normalized.excluded:
        date = e.date.isoformat() if e.date else "????-??-??"
        print(f"  {date} excluded [{e.kind}] {e.amount} {e.currency} {e.merchant[:30]}")

    raw = os.environ.get("INSPECT_RAW")
    if raw:
        Path(raw).write_text(json.dumps(extraction, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"raw extraction JSON → {raw}")


if __name__ == "__main__":
    main()
