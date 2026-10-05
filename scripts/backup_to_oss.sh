#!/usr/bin/env bash
# LedgerMind offsite backup → Aliyun OSS: pg_dump + the data/ tree
# (txn attachments + chat uploads + agent memory).
# Runs on the cloud server via cron; setup in DEPLOY_CLOUD.md §6.
#
# All knobs are env-overridable; defaults match the cloud deployment.
set -euo pipefail

REPO_DIR=${REPO_DIR:-/home/admin/gitlocal/LedgerMind}
COMPOSE_FILE=${COMPOSE_FILE:-$REPO_DIR/docker-compose.cloud.yml}
DATA_DIR=${DATA_DIR:-$REPO_DIR/data}          # the three bind mounts from compose
POSTGRES_USER=${POSTGRES_USER:-ledger}
POSTGRES_DB=${POSTGRES_DB:-ledgerdb}
OSS_BUCKET=${OSS_BUCKET:?set OSS_BUCKET=oss://<bucket-name> (setup: DEPLOY_CLOUD.md §6)}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/ledgermind}
KEEP_LOCAL_DAYS=${KEEP_LOCAL_DAYS:-7}

command -v ossutil >/dev/null 2>&1 || {
    echo "ossutil not found — install + ossutil config first (DEPLOY_CLOUD.md §6)" >&2
    exit 1
}

STAMP=$(date +%F)
mkdir -p "$BACKUP_DIR"

# -O -x = no owner/privilege clauses → dump restores anywhere, same form as
# the migration runbook (DEPLOY_CLOUD.md §1). pipefail aborts the script on a
# failed dump instead of uploading a truncated file.
docker compose -f "$COMPOSE_FILE" exec -T postgres \
    pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -O -x \
    | gzip > "$BACKUP_DIR/ledgerdb-$STAMP.sql.gz"

tar -czf "$BACKUP_DIR/data-$STAMP.tar.gz" \
    -C "$(dirname "$DATA_DIR")" "$(basename "$DATA_DIR")"

# date-stamped names; OSS lifecycle rules expire old copies (§6), -f makes a
# same-day rerun overwrite instead of failing
ossutil cp -f "$BACKUP_DIR/ledgerdb-$STAMP.sql.gz" "$OSS_BUCKET/db/"
ossutil cp -f "$BACKUP_DIR/data-$STAMP.tar.gz" "$OSS_BUCKET/data/"

find "$BACKUP_DIR" -name '*.gz' -mtime +"$KEEP_LOCAL_DAYS" -delete
echo "backup ok: ledgerdb-$STAMP.sql.gz + data-$STAMP.tar.gz → $OSS_BUCKET"
