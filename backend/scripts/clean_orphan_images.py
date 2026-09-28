"""Delete orphan image files not referenced by any DB row.

Covers both image stores:
  - backend/uploads/            referenced by chat_messages.image_url
                               (/api/v1/upload/<file>; the .thumb variant is
                               kept/deleted together with its base file)
  - ledgermind-data/attachments referenced by txn_attachments.storage_key
                               (<key>.jpg + <key>.thumb.jpg pairs)

The DATABASE is the source of truth: a file survives iff something points at
it. Empty attachment buckets are removed after their files are gone.

Usage:
    uv run python scripts/clean_orphan_images.py --dry-run
    uv run python scripts/clean_orphan_images.py
"""

import argparse
import os
from pathlib import Path

from app.database import SessionLocal
from app.models.chat_message import ChatMessage
from app.models.txn_attachment import TxnAttachment
from app.routers.upload import UPLOAD_DIR
from app.services.attachment_storage import file_path, root_dir


def referenced_uploads(db) -> set[str]:
    names = set()
    for (url,) in db.query(ChatMessage.image_url).filter(ChatMessage.image_url.isnot(None)).all():
        names.add(os.path.basename(url))
    return names


def referenced_attachment_keys(db) -> set[str]:
    return {k for (k,) in db.query(TxnAttachment.storage_key).all()}


def main(dry_run: bool) -> None:
    db = SessionLocal()
    try:
        up_names = referenced_uploads(db)
        att_keys = referenced_attachment_keys(db)
    finally:
        db.close()

    removed = freed = 0

    # ── chat uploads: keep <file> and its .thumb sibling when referenced ──
    for entry in os.listdir(UPLOAD_DIR):
        path = Path(UPLOAD_DIR) / entry
        if not path.is_file():
            continue
        # a thumb's base is <uuid>.jpeg — restore the extension so the
        # referenced-name comparison actually matches
        base = entry.replace(".thumb.", ".", 1) if ".thumb." in entry else entry
        keep = base in up_names
        if keep:
            continue
        freed += path.stat().st_size
        removed += 1
        print(f"uploads/{entry}  ({path.stat().st_size // 1024} KB)")
        if not dry_run:
            path.unlink()

    # ── txn attachments: keep both variants of referenced keys ──
    att_root = root_dir()
    for key in att_keys:  # make sure referenced pairs exist (report only)
        for p in (file_path(key), file_path(key, thumb=True)):
            if not p.is_file():
                print(f"WARN attachments: referenced file missing: {p.name}")
    if att_root.is_dir():
        for bucket in sorted(att_root.iterdir()):
            if not bucket.is_dir():
                continue
            for f in sorted(bucket.iterdir()):
                if not f.is_file():
                    continue
                name = f.name
                key = name.rsplit(".", 1)[0]          # strip .jpg
                if name.endswith(".thumb.jpg"):
                    key = key.rsplit(".", 1)[0]       # strip .thumb
                if key in att_keys:
                    continue
                freed += f.stat().st_size
                removed += 1
                print(f"attachments/{bucket.name}/{name}  ({f.stat().st_size // 1024} KB)")
                if not dry_run:
                    f.unlink()
            if not dry_run and bucket.is_dir() and not any(bucket.iterdir()):
                bucket.rmdir()

    print(f"\n{removed} orphan files removed, {freed // 1024} KB freed"
          f"{' (DRY RUN — nothing deleted)' if dry_run else ''}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    main(p.parse_args().dry_run)
