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

### 1.1 Local dump / restore round-trip (same machine)

The same pg_dump/psql pair without the migration flags, for snapshotting or
rebuilding the local dev DB. Local postgres runs as container
`ledgermind-postgres-1` (from the repo dir, `docker compose exec -T postgres
…` is equivalent):

```bash
# export — run from the repo root; ledgerdb.sql there is gitignored,
# never leaves the machine
docker exec ledgermind-postgres-1 pg_dump -U ledger -d ledgerdb > ledgerdb.sql

# restore — the target must be EMPTY: restoring over live data spews
duplicate-object errors. --force (pg13+) also kills the backend's pool
connections before the drop; restart the local backend afterwards.
docker exec ledgermind-postgres-1 dropdb --force -U ledger ledgerdb
docker exec ledgermind-postgres-1 createdb -U ledger ledgerdb
docker exec -i ledgermind-postgres-1 psql -U ledger -d ledgerdb < ledgerdb.sql
```

`-O -x` (§1) omits owner/grant statements so a dump can be restored by a
different user on the server; for a same-user local round-trip both forms
restore identically.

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

## 5. Go live with TLS (ledgermind.space)

Assumes §0–4 are done (the stack already runs on `http://<server-ip>:8501`;
on a fresh box do §0 — and §1–4 when migrating data — first). The API is
token-authenticated; this section turns the running plaintext deployment
into the TLS-only public one.

### 5.1 DNS (at your domain registrar, ~5 min)

Add one A record pointing the apex at the server EIP:

```
Type: A    Host: @    Value: 47.84.52.2    TTL: default
```

Verify propagation from your laptop before continuing — Let's Encrypt will
not issue a certificate for a name that does not resolve to this server:

```bash
dig +short ledgermind.space        # must print 47.84.52.2
```

### 5.2 Open 80/443 in the cloud firewall (BEFORE first boot)

Aliyun console → 轻量应用服务器 → your server → 防火墙 → 添加规则:

| 应用类型 | 协议 | 端口 | 备注 |
|---|---|---|---|
| HTTP | TCP | 80 | Let's Encrypt HTTP-01 challenge + HTTPS redirect |
| HTTPS | TCP | 443 | the app |
| 自定义 | UDP | 443 | HTTP/3 |

(On an ECS box the same rules live in 安全组 → 配置规则.)

8501 gets closed in §5.5; leave it open for now.

### 5.3 Fill `.env` on the server

```bash
ssh -i ~/access_key.pem root@47.84.52.2
cd /home/admin/gitlocal/LedgerMind
sudo -u admin git pull                     # bring in the hardening commits
nano .env
```

Set three keys (generate the two random ones on the server, paste into
`.env`; `DOMAIN` already exists from the example — REPLACE it, don't append):

```bash
openssl rand -hex 32    # → SECRET_KEY          (token signing key, 256-bit)
openssl rand -hex 6     # → REGISTER_INVITE_CODE (typed on phones — keep short)
```

```
SECRET_KEY=<64 hex chars>
REGISTER_INVITE_CODE=<12 hex chars>
DOMAIN=ledgermind.space
```

Save (`Ctrl-O`, `Enter`, `Ctrl-X` in nano), then `chmod 600 .env` if not
already. `SECRET_KEY` is set-and-forget: rotating it later logs out every
device (tokens live 30 days).

### 5.4 Deploy

Still on the server, from the repo dir:

```bash
docker compose -f docker-compose.cloud.yml --profile tls up -d --build
```

What this does: rebuilds the backend + frontend images (new code), starts
the Caddy TLS proxy (profile `tls`), and Caddy obtains a Let's Encrypt cert
for `ledgermind.space` on startup (a minute or two).

Verify:

```bash
docker compose -f docker-compose.cloud.yml ps        # everything Up
docker compose -f docker-compose.cloud.yml logs caddy | grep -iE 'certificate|error'
```

Then open `https://ledgermind.space` in a browser — the login page should
load with a padlock; log in, and try 注册 with the invite code once.

If the cert fails: 95% of the time DNS hasn't propagated (§5.1) or 80/443
aren't open (§5.2) — fix, then `docker compose -f docker-compose.cloud.yml
restart caddy`.

### 5.5 Close the plaintext port

Aliyun console → 防火墙: **delete the 8501 rule** (it serves plaintext and
would bypass TLS). Keep 80/TCP, 443/TCP+UDP, 22 (SSH, key-only). Done — the
app is now at `https://ledgermind.space` only.

### 5.6 Updating later

From the Jetson: commit + push. On the server:

```bash
cd /home/admin/gitlocal/LedgerMind && sudo -u admin git pull
docker compose -f docker-compose.cloud.yml --profile tls up -d --build
```

Always pass `--profile tls` once TLS is on, so Caddy is redeployed with the
rest.

### 5.7 Remaining knobs (defaults are safe)

- `REGISTER_INVITE_CODE` empty = registration fully closed; logins keep
  working.
- `ENABLE_SIGNAL_WEBHOOK` stays unset — the webhook trusts the sender field
  and must never face the internet.
- `ALLOWED_ORIGINS` stays empty (same-origin only) unless a separate origin
  really needs API access.
- `/auth/login` + `/auth/register` are rate-limited per IP
  (`AUTH_RATE_LIMIT_PER_MIN`, default 10/min).

## 6. Offsite backups (OSS)

`scripts/backup_to_oss.sh` backs up **the database + the whole `data/` tree**
(txn attachments, chat uploads, agent memory) to Aliyun OSS. Date-stamped
copies; a lifecycle rule expires old ones — never keep only the latest file,
a bad night's dump would overwrite the last good copy.

Measured on this deployment: a day's pair is ~10–15 MB (db dump gz ~30 KB,
data tar ~7 MB+). 30-day retention ≈ 0.5 GB ≈ under ¥0.05/month — retention
is not a cost question.

### 6.1 One-time setup (Aliyun console)

1. **Bucket**: region `ap-southeast-1` (same as the server — the internal
   endpoint below only works same-region), private ACL, name e.g.
   `ledgermind-backup` (globally unique — adjust below if taken).
2. **RAM user** `ledgermind-backup` with programmatic access and exactly this
   policy (write + read-back for drills; no delete, no list — expiry is the
   lifecycle rule's job):

   ```json
   {
     "Version": "1",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["oss:PutObject", "oss:GetObject"],
       "Resource": [
         "acs:oss:*:*:ledgermind-backup",
         "acs:oss:*:*:ledgermind-backup/*"
       ]
     }]
   }
   ```

3. **Lifecycle rules** on the bucket (one per prefix): `db/` and `data/` →
   **delete objects 30 days after creation**.

### 6.2 One-time setup (server)

```bash
curl -fsSL https://gosspublic.alicdn.com/ossutil/install.sh | bash
ossutil config -e oss-ap-southeast-1-internal.aliyuncs.com   # internal endpoint: free traffic
#   → paste the RAM user's AccessKeyId / Secret when prompted
```

### 6.3 Cron

Root's crontab (`sudo crontab -e`; root because the script needs docker and
writes `/var/backups`):

```
0 4 * * * /home/admin/gitlocal/LedgerMind/scripts/backup_to_oss.sh >> /var/log/ledgermind-backup.log 2>&1
```

All knobs (paths, bucket, local retention) are env-overridable defaults at
the top of the script — running it as-is fits the deployment above. Check the
log (or `ls /var/backups/ledgermind`) the morning after first install.

### 6.4 Restore drill (run occasionally — an untested backup is no backup)

```bash
cd /home/admin/gitlocal/LedgerMind
ossutil cp oss://ledgermind-backup/db/ledgerdb-$(date +%F).sql.gz /tmp/
docker compose -f docker-compose.cloud.yml exec postgres createdb -U ledger restore_drill
gunzip -c /tmp/ledgerdb-$(date +%F).sql.gz \
  | docker compose -f docker-compose.cloud.yml exec -T postgres psql -U ledger -d restore_drill -q
docker compose -f docker-compose.cloud.yml exec postgres \
  psql -U ledger -d restore_drill -c 'select count(*) from transactions;'
docker compose -f docker-compose.cloud.yml exec postgres dropdb -U ledger restore_drill
rm /tmp/ledgerdb-$(date +%F).sql.gz
```

Disaster restore = the §3 procedure with the gunzipped dump, plus
`tar -xzf data-YYYY-MM-DD.tar.gz -C .` over `data/` (stop the backend
first), then `docker compose -f docker-compose.cloud.yml --profile tls up -d`.
