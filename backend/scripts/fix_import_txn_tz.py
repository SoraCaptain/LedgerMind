"""One-off: re-base imported backfill txn_date from source wall clock to naive UTC.

Rows recorded by the ledger-import pipeline before the to_storage_utc fix
stored the bill's local wall clock (e.g. HK 20:30) verbatim; the naive-UTC
convention (frontend renders with a Z + local tz) made evening entries show
on the next day. This shifts every 导入对账补记 row by the configured
USER_TIMEZONE offset at its own timestamp. HK has no DST, so the shift is a
constant 8h, but offsets are computed per row for other timezones.

Usage (from backend/):
    uv run python scripts/fix_import_txn_tz.py            # dry-run
    uv run python scripts/fix_import_txn_tz.py --apply    # write
"""

import argparse
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.agent.config import settings
from app.database import SessionLocal

NOTES_MARKER = "导入对账补记%"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write shifts (default: dry-run)")
    args = parser.parse_args()

    tz = ZoneInfo(settings.user_timezone)
    db = SessionLocal()
    try:
        rows = db.execute(text(
            "SELECT id, txn_date FROM transactions WHERE notes LIKE :m ORDER BY txn_date"
        ), {"m": NOTES_MARKER}).fetchall()
        if not rows:
            print("no 导入对账补记 rows found — nothing to do")
            return
        shifts = [(r.id, r.txn_date, r.txn_date.replace(tzinfo=tz).utcoffset()) for r in rows]
        print(f"{len(shifts)} rows, tz={tz.key}, sample:")
        for tid, old, off in shifts[:3] + shifts[-3:]:
            print(f"  #{tid} {old}  -{off}")
        if not args.apply:
            print("dry-run — pass --apply to write")
            return
        for tid, old, off in shifts:
            db.execute(text("UPDATE transactions SET txn_date = txn_date - :o WHERE id = :i"),
                       {"o": off, "i": tid})
        db.commit()
        print(f"shifted {len(shifts)} rows (one-off — do not run twice)")
    finally:
        db.close()


if __name__ == "__main__":
    main()
