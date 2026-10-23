# 云端部署改造：GHA 构建 + 阿里云 ACR 个人版镜像仓（设计稿，未实施）

> 状态：待用户确认。实施会话以本文档为锚。
> 前置已落地：`814174e`（chown 层消除 + healthcheck 10s）——本文的镜像是其后形态。

## 1. 目标 / 非目标

**目标**
- 部署时服务器（2 vCPU / 896MB / 盘 93%）**零编译**：只 `git pull`（compose 等配置）+ 拉镜像 + `up --wait`。
- 镜像成为不可变制品：tag 对应 git sha，回滚 = 换 tag 重拉，不在生产机上重建。
- 全链路 ¥0：ACR 个人版免费（推拉均免费）、同区域内网拉取免流量、GHA 私有仓 2000 min/月免费额度内。

**非目标**
- 不做多架构推送（只 build linux/amd64 给云端；Jetson 本地继续源码构建，`docker-compose.yml` 不动）。
- 不在本次重新启用 CI 检查（`deploy.yml` 里两个 `if: false` 的 job 维持现状，另行决策）。
- 不拆前端 tsc/vite 构建、不做 GHCR/Docker Hub/企业版 ACR、不动数据与 OSS 备份链路。
- 不自动化旧镜像 tag 的清理（ACR 控制台手动）。

## 2. 现状锚点（树上已核对）

| 事实 | 位置 |
|---|---|
| CI 检查禁用、deploy 仅 SSH | `.github/workflows/deploy.yml`（backend-tests/frontend-build `if: false`；deploy job → forced command） |
| 云端 compose：backend/frontend 为 build 型 | `docker-compose.cloud.yml` L55 `build: ./backend`、L80-82 frontend；postgres L31 / caddy L99 为 image 型 |
| forced command（服务器 `/usr/local/bin/ledgermind-deploy`，不在 git 内） | `git fetch/reset` → `docker compose -f docker-compose.cloud.yml up -d --build --wait` → `ps` → `image prune -f`；**无 `--profile tls`**（caddy 从不随部署重建，已 Up 6 days） |
| 服务器 `.env` | `COMPOSE_FILE=docker-compose.cloud.yml`、`DOMAIN=ledgermind.space`；无 IMAGE_TAG、无 COMPOSE_PROFILES |
| `.env.cloud.example` | 有 COMPOSE_FILE 说明，无镜像相关键 |
| 运行时实测（2026-10-14 部署） | 全程 4m35s：git ~15s / backend build ~60s（含 35s chown 层，已消除）/ frontend build ~170s / rollout ~45s |

## 3. 行为契约（pins）

- **B1 构建前置**：push 到 develop → GHA `build-and-push` job 在 runner 上构建两个镜像（linux/amd64）并推送到 ACR 新加坡 `registry.ap-southeast-1.aliyuncs.com/ledgermind/{backend,frontend}`，tag = 7 位短 sha（`type=sha,length=7`）+ `latest`。**推送成功前服务器不做任何变更**；构建失败 = 本次不部署，线上旧容器继续跑。
- **B2 服务器零编译**：部署 = `git pull` → `docker compose pull backend frontend`（走内网 endpoint `registry.ap-southeast-1-internal.aliyuncs.com`，同区免流量）→ `docker compose up -d --wait`。服务器不再出现 `--build`。
- **B3 双模保留**：`docker-compose.cloud.yml` 的 backend/frontend **保留 `build:` 并新增 `image:`**。pull 模式（默认）用 `image:`；`up -d --build`（应急，ACR 不可用时）仍可当场从源码重建并自动打上同一 `image:` 名。两种模式对同一份 compose 都合法。
- **B4 回滚即换 tag**：服务器 `.env` 设 `IMAGE_TAG=<短sha>` → 重跑部署脚本即回到该版本；不重建任何镜像。
- **B5 部署后验活**：deploy job 在 `--wait` 后 `curl -fsS --max-time 30 https://ledgermind.space/health`，非 200 = job 红（部署已发生，红是信号不是回滚）。
- **B6 本地不变**：Jetson `docker-compose.yml` 源码构建流程、`scripts/verify_docker_image.sh` 回归脚本原样。

**顺带修复**（同一批落地，各有现成证据）：服务器 `.env` 增 `COMPOSE_PROFILES=tls` —— 修 forced command 无 profile 导致 caddy 从不随部署重建的旧账（§2）。脚本因此可写干净的 `docker compose pull`，不再需要 `--profile tls` 参数。

## 4. 目标流水线

```
push develop
 └─ GHA build-and-push（ubuntu-latest, amd64, buildx + type=gha 缓存）
     ├─ backend  → registry.ap-southeast-1.aliyuncs.com/ledgermind/backend:{sha,latest}
     └─ frontend → …/ledgermind/frontend:{sha,latest}
 └─ GHA deploy（needs: build-and-push）
     ├─ SSH forced command（服务器新脚本）:
     │   git pull → compose pull backend frontend → compose up -d --wait
     │   → compose ps → image prune -f
     └─ （回到 runner）curl https://ledgermind.space/health   # B5 验活归属 deploy job
```

现状流水线里唯一的顺序依赖：`concurrency: ci-deploy-${{ github.ref }}` 已串行化（deploy.yml 已有），保持。

## 5. 改动明细

### 5.1 Slice 0 — 控制台与凭据（用户手动，~30 分钟）

> **2026-10-15 受阻**：用户账号无法创建个人版实例（待区分：已有实例 / 企业实名 / 入口变化）。若确认只能企业版：经济版在新加坡有开服，实例包年包月价格以购买页为准（≤~¥15/月且可按月付 → 采纳；否则转 GHCR / scp 直传，B1–B6 其余 pins 不变，仅镜像域名与凭据步骤随送）。企业版差异：实例专属域名（公网 + VPC 两个 endpoint）、制品存自有 OSS bucket（~¥0.12/月）、GHA 推送需开公网访问（OSS 入方向免费）、服务器拉取走 VPC 域名免流量。

1. ACR 个人版实例：地域选 **ap-southeast-1（新加坡，与 ECS 同区）**。注意 2024-09-09 起每账号限 1 个个人版实例，地域创建后不可换。
2. 命名空间 `ledgermind`（个人版限 3 个）；建**私有**仓库 `backend`、`frontend`（类型：本地仓库）。
3. RAM 子账号（如 `ledgermind-ci`）：开启 ACR 访问、控制台设**固定密码**；仓库/命名空间授权只给上述两仓库的推送+拉取（个人版授权粒度按控制台实际提供的最细粒度，实施时核对）。
4. GHA secrets（repo Settings → Secrets → Actions）：
   - `ACR_REGISTRY=registry.ap-southeast-1.aliyuncs.com`（公网 endpoint，GHA 推送用）
   - `ACR_USERNAME`、`ACR_PASSWORD`（上一步的固定密码）
   - 现有 `ECS_SSH_KEY` / `ECS_HOST` 不变。
5. 服务器一次性登录（root）：`docker login registry.ap-southeast-1-internal.aliyuncs.com -u ledgermind-ci` → 凭据落 `/root/.docker/config.json`（600）。拉取专用凭据建议另建一个只读 RAM 子账号（泄露面收窄）。

**Done-when**：服务器上 `docker login registry.ap-southeast-1-internal.aliyuncs.com` 退出码 0（认证本身即验证点；仓库此时为空无妨）。

### 5.2 Slice 1 — repo 内改动（一个 commit 系列）

**`docker-compose.cloud.yml`**（backend/frontend 各加一行 image，build 保留）：
```yaml
  backend:
    build: ./backend        # 应急路径保留：ACR 不可用时 up -d --build 现场重建
    image: registry.ap-southeast-1-internal.aliyuncs.com/ledgermind/backend:${IMAGE_TAG:-latest}
  frontend:
    build:
      context: .
      dockerfile: frontend/Dockerfile
    image: registry.ap-southeast-1-internal.aliyuncs.com/ledgermind/frontend:${IMAGE_TAG:-latest}
```

**`.github/workflows/deploy.yml`** 新增 `build-and-push` job（deploy 改 `needs`）：
```yaml
  build-and-push:
    if: github.event_name != 'pull_request'
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
      - uses: docker/setup-buildx-action@v3
      - uses: docker/login-action@v3
        with: { registry: "${{ secrets.ACR_REGISTRY }}", username: "${{ secrets.ACR_USERNAME }}", password: "${{ secrets.ACR_PASSWORD }}" }
      - name: backend
        uses: docker/build-push-action@v6
        with:
          context: ./backend
          platforms: linux/amd64
          push: true
          tags: |   # 短 sha 用 docker/metadata-action 的 type=sha,length=7（或预备步骤切片）
            ${{ secrets.ACR_REGISTRY }}/ledgermind/backend:<短sha>
            ${{ secrets.ACR_REGISTRY }}/ledgermind/backend:latest
          cache-from: type=gha,scope=backend
          cache-to: type=gha,mode=max,scope=backend
      - name: frontend   # 同构，context: . / file: frontend/Dockerfile / scope: frontend
```
deploy job 尾部加 B5 的 curl 验活步骤。

**`.env.cloud.example`**：文档性追加 `# IMAGE_TAG=<短sha>  # 回滚时钉住` 与 `# COMPOSE_PROFILES=tls  # 启用 Caddy`（带默认不写的说明）。

**DEPLOY_CLOUD.md**：§5.6 更新流程重写（pull 模式 + 应急 build 模式 + 回滚步骤），新增 §7「镜像仓（ACR）」记录 Slice 0 的产物与凭据轮换。

**Done-when**：push develop → GHA 绿；ACR 控制台两个仓库出现正确 sha 的 tag；**部署仍走旧服务器脚本（build 模式，B3 保证合法）**，线上正常。

### 5.3 Slice 2 — 服务器切换（root，~15 分钟 + 一次真实部署）

新 `/usr/local/bin/ledgermind-deploy`：
```bash
#!/bin/bash
set -euo pipefail
cd /home/admin/gitlocal/LedgerMind
sudo -u admin git fetch origin
sudo -u admin git reset --hard origin/develop
docker compose pull backend frontend
docker compose up -d --wait          # profile 由服务器 .env 的 COMPOSE_PROFILES=tls 激活
docker compose ps
docker image prune -f
```
服务器 `.env` 追加 `COMPOSE_PROFILES=tls`。

**Done-when**：下一次 push → GHA 日志走 pull 路径（forced command 的输出回流到 deploy job，可见 `Pulling …` 行且无构建步骤）；`docker images` 显示 `registry.ap-southeast-1-internal…/ledgermind/*`；`docker inspect` 后端 image 的 `.RepoDigests` 与 ACR 控制台该 sha 摘要一致；caddy 若有变更随批重建；`https://ledgermind.space/health` 200。验证方式：新脚本里无 `--build` + 部署日志出现 pull 行。

### 5.4 Slice 3 — 收尾

- `docker image prune -af`（服务器，清掉本地构建旧镜像 ~1.15GB；pgdata 卷不受影响）。
- 回滚演练一次（B4 路径，验完 `IMAGE_TAG` 恢复 latest 并 `docker rmi` 演练 tag，防止 93% 的盘被双镜像顶爆）。
- 旧 sha tag 清理规则写进 §7（ACR 控制台手动）。

## 6. 顺序安全性（为什么不会出现"静默部署旧代码"）

关键风险：**新脚本 + 旧 compose**（顺序颠倒时）——`docker compose pull backend frontend` 对纯 build 型服务会尝试从 Docker Hub 拉 compose 隐式命名的 `ledgermind-backend:latest` → `manifest unknown`（或 auth 拒绝）→ `set -e` 中止 → 旧容器原样运行，部署失败但**显性**。

因此钉死顺序：**Slice 1（repo）先于 Slice 2（服务器脚本）**。反向组合（旧脚本 + 新 compose）因 B3 双模而合法——旧脚本 `up -d --build` 走现场构建，慢但正确，这是迁移窗口内的预期行为。

## 7. 预期时间线与诚实声明

| 阶段 | 预计 |
|---|---|
| build-and-push（冷，首次） | 6-10 min（uv/npm 全量 + 全量推层） |
| build-and-push（热，gha 缓存命中） | ~2.5-4 min |
| deploy（内网 pull 增量 + up --wait） | ~1.5 min |
| **端到端墙钟（热）** | **~4-5.5 min ≈ 与现状持平** |

墙钟不是本次的赢点（前端 vite 构建只是从弱机挪到了 runner）；赢点是：服务器零编译（消除 896MB 盒上的 OOM/抖动根因与磁盘churn）、不可变制品 + 秒级回滚路径、部署对生产负载无感。真要压墙钟，后续拆 `tsc`（类型检查回 CI、服务器/runner 只跑 vite build）或把验活轮询调密——均不在本次范围。

## 8. 额度与费用核对（官方口径）

| 项 | 额度 | 本项目用量 |
|---|---|---|
| ACR 个人版 | 免费（推/拉均免费；3 命名空间；无 SLA，官方注明"请勿用于生产"） | 1 命名空间 / 2 仓库 |
| 同区域内网拉取 | 免流量 | 部署全走 internal endpoint |
| GHA 分钟（私有仓 Free） | 2,000 min/月 | ~5-6 min/次 → 日均 3 次仅 ~550 min |
| GHA cache（type=gha） | 10 GB/repo | 两 scope 合计 ~2-3 GB |

## 9. 风险与对策

| 风险 | 对策 |
|---|---|
| ACR 个人版无 SLA / 未来政策变化（阿里云长期主推企业版） | B3 应急 build 模式：迁移窗口（旧脚本 + 新 compose）已实际验证 build 路径合法；但「ACR 故障时切回 build 模式」这个场景本身未演练，首次真遇故障时是人工执行 `docker compose up -d --build` 的一条命令，不是自动化；GHCR 迁移为后手（镜像侧只改 tags 与 compose 两行） |
| 首次冷构建超 GHA timeout（20 min） | uv/npm 全量在 runner 上 ~5-8 min，余量充足；超时也只是本次不部署（B1 fail-safe） |
| 回滚窗口磁盘（双镜像 ~2GB 并存，盘 93%） | Slice 3 回滚演练钉住"验完即 rmi"；旧本地构建镜像 prune 释放 ~1.15GB |
| gha 缓存被逐出（10GB 池 LRU） | 偶发冷构建，慢而正确，无需处理 |
| `curl` 验活误红（DNS/Let's Encrypt 问题而非应用问题） | B5 定位是信号不是门；日志可分辨（compose ps 已绿 + curl 失败 → 查 caddy/DNS） |

## 10. 实施会话的 done-when 汇总

1. Slice 1 push 后 ACR 出现 sha tag 且旧脚本部署仍绿（build 模式过渡窗口）。
2. Slice 2 后一次真实 push：远端零编译、digest 对上、health 200、caddy 随批部署。
3. Slice 3：旧镜像清理、回滚演练通过、DEPLOY_CLOUD.md §5.6/§7 更新完毕。
