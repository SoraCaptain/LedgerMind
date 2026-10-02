# Cloud deployment & data migration (Jetson → cloud server)

Initial setup (clone, `.env`, first boot) is documented in the header of
`docker-compose.cloud.yml`. This runbook covers **migrating existing local
data**: the PostgreSQL database, transaction image attachments, chat image
uploads, and the agent memory DB. Signal data is not migrated (signal-cli is
dropped in the cloud).

## 0. Prepare the server (before any `docker compose up`)

On a fresh Alibaba Cloud Linux lightweight box (no docker, ~1GB RAM):

```bash
# docker engine + compose plugin (x86_64, reachable from HK)
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker

# MANDATORY on <1GB boxes: 2G swap, else the backend OOMs
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

Clone the repo (or rsync it — exclude the local `.env`, secrets belong to the
Jetson), `cp .env.cloud.example .env`, fill in the values. Then create the
bind-mount dirs owned by the container user (backend Dockerfile pins
uid/gid 999; docker would otherwise create them as root and uploads would
fail with permission errors):

```bash
mkdir -p data/attachments data/uploads data/memory
sudo chown -R 999:999 data
```

## 1. Dump the local database (Jetson)

```bash
cd ~/gitlocal/LedgerMind
docker compose exec -T postgres pg_dump -U ledger -d ledgerdb -O -x > ledgerdb.sql
```

## 2. Ship everything to the server

```bash
rsync -av ~/gitlocal/ledgermind-data/attachments/ <user>@<server>:~/LedgerMind/data/attachments/
rsync -av backend/uploads/                   <user>@<server>:~/LedgerMind/data/uploads/
rsync -av backend/data/memory/               <user>@<server>:~/LedgerMind/data/memory/
rsync -av ledgerdb.sql                        <user>@<server>:~/
```

## 3. Restore BEFORE the backend ever boots

```bash
docker compose -f docker-compose.cloud.yml up -d postgres
cat ledgerdb.sql | docker compose -f docker-compose.cloud.yml exec -T postgres psql -U ledger -d ledgerdb
docker compose -f docker-compose.cloud.yml up -d
```

Order matters: on first boot the backend runs `create_all` + seeds. Restoring
into already-created tables fails with duplicate-object errors, so postgres
must come up alone first. `-U ledger` must match `POSTGRES_USER` in the
server's `.env`.

## 4. Verify

```bash
# row counts match the Jetson (run same query locally)
docker compose -f docker-compose.cloud.yml exec postgres psql -U ledger -d ledgerdb \
  -c "select count(*) from transactions; select count(*) from users;"

# attachment files all arrived (same count on both sides; txn originals are
# .jpg, chat originals .jpeg — thumbs share the extensions)
find data/attachments -name "*.jpg" | wc -l
find data/uploads    -name "*.jpeg" | wc -l
```

Then open the app, log in with the existing account, and open one transaction
that has an image — the thumbnail proves the attachment tree landed intact.
