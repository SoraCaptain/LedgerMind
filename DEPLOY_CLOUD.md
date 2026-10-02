# Cloud deployment & data migration (Jetson → cloud server)

Initial setup (clone, `.env`, first boot) is documented in the header of
`docker-compose.cloud.yml`. This runbook covers **migrating existing local
data**: the PostgreSQL database, transaction image attachments, chat image
uploads, and the agent memory DB. Signal data is not migrated (signal-cli is
dropped in the cloud).

Target server (this runbook uses the concrete values):

    ssh -i ~/access_key.pem root@47.84.52.2
    repo: /home/admin/gitlocal/LedgerMind   (owner: admin, uid 1000)

**Source code goes to the server via git only (commit → push → server `git
pull`), never rsync.** The DB dump's schema must match the running code;
rsync-ing a working tree over a clone desyncs both and bypasses version
control. Data below is content, not code — rsync is fine for it.

## 0. Prepare the server (before any `docker compose up`)

On a fresh Alibaba Cloud Linux lightweight box (no docker, ~1GB RAM). If a
step is already done (e.g. swap exists — check `free -h`), skip it.

```bash
# docker engine + compose plugin
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker

# MANDATORY on <1GB boxes: 2G swap, else the backend OOMs
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

# rsync is NOT preinstalled; plain `dnf install rsync` gets OOM-killed on
# 1GB boxes (EPEL metadata parsing) — disable the heavy repos:
dnf -q --disablerepo="*epel*" --disablerepo="*powertools*" install -y rsync

# git clone (or pull) the repo to /home/admin/gitlocal/LedgerMind, then:
cd /home/admin/gitlocal/LedgerMind
cp .env.cloud.example .env   # fill LLM_API_KEY / POSTGRES_PASSWORD / SECRET_KEY
chmod 600 .env
```

Create the bind-mount dirs owned by the container user (backend Dockerfile
pins uid/gid 999; docker would otherwise create them as root and uploads
would fail with permission errors):

```bash
mkdir -p /home/admin/gitlocal/LedgerMind/data/{attachments,uploads,memory}
chown -R 999:999 /home/admin/gitlocal/LedgerMind/data
```

## 1. Dump the local database (Jetson)

```bash
cd ~/gitlocal/LedgerMind
docker compose exec -T postgres pg_dump -U ledger -d ledgerdb -O -x > ledgerdb.sql
```

## 2. Ship the data to the server

Run on the Jetson. `-e` carries the ssh key; `--chown=999:999` lands the
files pre-owned by the container user (rsync runs as root on the remote).

```bash
cd ~/gitlocal/LedgerMind

# txn image attachments
rsync -av -e "ssh -i ~/access_key.pem" --chown=999:999 \
  ~/gitlocal/ledgermind-data/attachments/ \
  root@47.84.52.2:/home/admin/gitlocal/LedgerMind/data/attachments/

# chat image uploads
rsync -av -e "ssh -i ~/access_key.pem" --chown=999:999 \
  backend/uploads/ \
  root@47.84.52.2:/home/admin/gitlocal/LedgerMind/data/uploads/

# agent memory
rsync -av -e "ssh -i ~/access_key.pem" --chown=999:999 \
  backend/data/memory/ \
  root@47.84.52.2:/home/admin/gitlocal/LedgerMind/data/memory/

# DB dump → /root (NOT into the repo dir)
rsync -av -e "ssh -i ~/access_key.pem" \
  ledgerdb.sql root@47.84.52.2:/root/
```

## 3. Restore BEFORE the backend ever boots

On the server, from the repo dir:

```bash
cd /home/admin/gitlocal/LedgerMind
docker compose -f docker-compose.cloud.yml up -d postgres
cat /root/ledgerdb.sql | docker compose -f docker-compose.cloud.yml exec -T postgres psql -U ledger -d ledgerdb
docker compose -f docker-compose.cloud.yml up -d --build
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
Delete the dump afterwards: `rm /root/ledgerdb.sql`.

## 5. Public-internet security checklist

The API is token-authenticated (all data endpoints reject anonymous calls;
identity comes only from the signed Bearer token), but the deployment itself
must be locked down:

- **TLS (ledgermind.space)**: create the DNS A record `ledgermind.space →
  server EIP`, set `DOMAIN=ledgermind.space` in `.env`, deploy with
  `docker compose -f docker-compose.cloud.yml --profile tls up -d` (Caddy
  fetches a Let's Encrypt cert automatically — ports 80/443 must be open for
  the HTTP-01 challenge). **Close 8501 in the security group** once TLS is
  up: it serves plaintext and would bypass TLS. Security group ends up as:
  80/tcp, 443/tcp (+udp for HTTP/3), 22 for SSH (key-only).
- `.env`: set `SECRET_KEY` (`openssl rand -hex 32`) and a strong
  `POSTGRES_PASSWORD`. Empty `SECRET_KEY` logs in everyone again after every
  redeploy.
- **Registration is invite-only**: set `REGISTER_INVITE_CODE` (e.g.
  `openssl rand -hex 6`) — strangers cannot create accounts or burn the LLM
  API key. Empty = registration fully closed (logins keep working).
- `ENABLE_SIGNAL_WEBHOOK` stays unset (default off) — the webhook trusts the
  sender field and must never face the internet.
- `ALLOWED_ORIGINS` stays empty (same-origin only) unless a separate origin
  really needs API access.
- `/auth/login` + `/auth/register` are rate-limited per IP
  (`AUTH_RATE_LIMIT_PER_MIN`, default 10/min).
