"""Backfill item_lines for receipt transactions that lost their extraction.

The HITL-resume record path dropped item_lines (and merchant) until it was
fixed; the receipts' IMAGES are bound as attachments, so the data is still
recoverable by re-running OCR + extraction over each attached image.

Only fills EMPTY fields — an existing item_lines or merchant is never
overwritten. Skips attachments whose files are missing (e.g. historical
cleanup losses) with a warning.

Usage:
    uv run python scripts/backfill_item_lines.py --dry-run   # preview
    uv run python scripts/backfill_item_lines.py             # apply
    uv run python scripts/backfill_item_lines.py --user-id 1 --limit 5
"""

import argparse
import asyncio
import json
import sys

from sqlalchemy.orm import Query

from app.agent.graphs.prompts import RECEIPT_EXTRACTION_PROMPT
from app.agent.graphs.utils import _safe_json
from app.agent.local_models import get_text_llm
from app.agent.tools.vision_tools import ocr_image_tool
from app.database import SessionLocal
from app.models.transaction import Transaction
from app.models.txn_attachment import TxnAttachment
from app.services.attachment_storage import file_path


def _needs_fill(items) -> bool:
    return items is None or items == [] or items == "null"


async def run(dry_run: bool, user_id: int | None, limit: int | None) -> None:
    db = SessionLocal()
    q: Query = (
        db.query(Transaction, TxnAttachment)
        .join(TxnAttachment, TxnAttachment.txn_id == Transaction.id)
        .filter(Transaction.type != "adjustment")
        .order_by(Transaction.id)
    )
    if user_id is not None:
        q = q.filter(Transaction.user_id == user_id)
    rows = [
        (tx, att) for tx, att in q.all()
        if _needs_fill(tx.item_lines)
    ]
    if limit:
        rows = rows[:limit]

    llm = get_text_llm(temperature=0.0)
    filled = skipped = 0
    for tx, att in rows:
        path = file_path(att.storage_key)
        if not path.is_file():
            print(f"#{tx.id}: SKIP (attachment file missing: {att.storage_key})")
            skipped += 1
            continue
        ocr = json.loads(ocr_image_tool.invoke({"image_path": str(path)}))
        text = (ocr.get("text") or "").strip()
        if len(text) < 3:
            print(f"#{tx.id}: SKIP (OCR returned no usable text)")
            skipped += 1
            continue
        resp = await llm.ainvoke([{"role": "user", "content": RECEIPT_EXTRACTION_PROMPT.format(
            ledger_currency=tx.base_currency, ocr_text=text[:4000],
        )}])
        fields = _safe_json(resp.content)
        items = fields.get("item_lines") or []
        merchant = fields.get("merchant")
        changes = []
        if items:
            if not dry_run:
                tx.item_lines = items
            changes.append(f"{len(items)} line items")
        if merchant and not tx.merchant:
            if not dry_run:
                tx.merchant = merchant
            changes.append(f"merchant={merchant}")
        if changes:
            print(f"#{tx.id}: {'WOULD FILL' if dry_run else 'FILLED'} ({', '.join(changes)})")
            filled += 1
        else:
            print(f"#{tx.id}: no items extracted")
            skipped += 1
    if not dry_run:
        db.commit()
    db.close()
    print(f"\nSummary: {filled} filled, {skipped} skipped, total {len(rows)} candidates"
          f"{' (DRY RUN — nothing written)' if dry_run else ''}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--user-id", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)
    args = p.parse_args()
    try:
        asyncio.run(run(args.dry_run, args.user_id, args.limit))
    except KeyboardInterrupt:
        sys.exit(1)
