#!/bin/sh
# Migrate before serving: deploys that ship code without running migrations
# drift the schema (2026-10-05 incident: transactions.to_amount missing in
# prod, all /transactions requests 500). Fail fast if migrations can't run;
# the restart policy retries until the DB is reachable.
set -e
uv run alembic upgrade head
exec "$@"
