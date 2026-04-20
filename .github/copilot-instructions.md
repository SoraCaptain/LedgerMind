# LedgerMind — Copilot Project Instructions

> **Vibe-Led Multi-Currency Finance System (Jetson Edition)**
> AI 辅助记账系统，运行于 NVIDIA Jetson Orin (ARM64)。
> 通过 Signal 消息发送自然语言指令，由本地 LLM 解析意图，自动记录多货币交易，并在 Streamlit 看板查看报表。

---

## 项目背景

LedgerMind 是一套为个人/小团队设计的自动化记账系统：
- **输入**：在手机 Signal App 发送自然语言指令（如 `支出 饮食 50 HKD 支付宝`、`本月花了多少钱`）
- **处理**：本地 LLM（OpenAI 兼容 API）识别意图；FastAPI 执行操作；Frankfurter API 获取汇率，换算为基准货币（**HKD**）
- **展示**：Streamlit 4 页看板（总览、交易、账户、报表）
- **硬件**：部署在 NVIDIA Jetson Orin，所有 Docker 镜像使用 `linux/arm64/v8`

---

## 技术栈

| 层 | 技术 | 版本 |
|---|---|---|
| 包管理 | **uv** | 0.11.6 |
| Python | CPython | 3.11.15（`.python-version` 固定） |
| 后端框架 | **FastAPI** | 0.111.0 |
| ASGI 服务器 | uvicorn[standard] | 0.29.0 |
| ORM | SQLAlchemy (sync) | 2.0.29 |
| 数据库驱动 | psycopg2-binary | 2.9.9 |
| 数据验证 | Pydantic v2 + pydantic-settings | 2.7.1 / 2.2.1 |
| 数据库迁移 | Alembic | 1.13.1 |
| 结构化日志 | structlog | 24.1.0（JSON 格式） |
| HTTP 客户端 | httpx | 0.27.0 |
| 汇率缓存 | cachetools TTLCache | 1 小时 TTL |
| 前端框架 | **Streamlit** | 1.33.0 |
| 图表 | Plotly | 5.22.0 |
| 数据处理 | Pandas | 2.2.2 |
| 数据库 | **PostgreSQL** | 15-alpine（Docker） |
| Signal 集成 | bbernhard/signal-cli-rest-api | latest（ARM64，v0.98，**normal** 模式） |
| LLM agent | 本地 OpenAI 兼容 API | `http://10.6.88.13:8002/v1`（httpx 直连，无 openai 包） |
| 测试 | pytest + pytest-cov | 8.2.0 / 5.0.0 |
| 硬件监控 | python-jetson-stats (jtop) | 可选，优雅降级 |

---

## 项目结构

```
LedgerMind/
├── .env                         # 本地开发环境变量（不提交 git）
├── .env.example                 # 环境变量模板
├── .github/
│   └── copilot-instructions.md  # 本文件
├── docker-compose.yml           # 完整服务编排（4 个服务）
│
├── backend/                     # FastAPI 后端
│   ├── .env                     # 本地开发用（DATABASE_URL=localhost）
│   ├── .python-version          # 3.11
│   ├── pyproject.toml           # uv 项目定义
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py
│   │   └── versions/0001_initial.py
│   └── app/
│       ├── main.py              # FastAPI 工厂、lifespan、seed、路由注册
│       ├── database.py          # engine、SessionLocal、Base、get_db
│       ├── core/
│       │   ├── config.py        # pydantic-settings 配置
│       │   └── logging.py       # structlog JSON 配置
│       ├── models/              # SQLAlchemy ORM
│       │   ├── account.py       # Account(id, name, type, default_currency, notes)
│       │   ├── category.py      # Category(id, name, type)
│       │   ├── currency.py      # Currency(id, code, name, created_at)
│       │   └── transaction.py   # Transaction(id, type, amounts, currency, FKs)
│       ├── schemas/             # Pydantic v2 请求/响应体
│       │   ├── account.py
│       │   ├── category.py
│       │   ├── currency.py      # CurrencyCreate / CurrencyRead
│       │   └── transaction.py
│       ├── routers/
│       │   ├── accounts.py      # CRUD /api/v1/accounts
│       │   ├── categories.py    # CRUD /api/v1/categories
│       │   ├── currencies.py    # CRUD /api/v1/currencies
│       │   ├── transactions.py  # CRUD /api/v1/transactions（含汇率计算）
│       │   ├── reports.py       # 报表汇总 /api/v1/reports
│       │   └── signal_webhook.py# Signal webhook；LLM agent 意图路由
│       └── services/
│           ├── exchange_rate.py # Frankfurter API + TTLCache（1h）
│           ├── llm_agent.py     # classify_message() → {intent, data}；httpx 直连 LLM
│           ├── signal_parser.py # 保留备用（规则式解析器）
│           └── jetson_monitor.py# jtop 包装（无硬件时优雅降级）
│
├── frontend/                    # Streamlit 前端
│   ├── .python-version          # 3.11
│   ├── pyproject.toml           # [tool.uv] package = false
│   ├── app.py                   # 入口
│   ├── utils.py                 # api_get/post/put/delete 共享 helper
│   ├── .streamlit/config.toml   # 深色主题
│   └── pages/
│       ├── 1_Dashboard.py       # 总览（KPI + 趋势图）
│       ├── 2_Transactions.py    # 交易列表 + 新增表单
│       ├── 3_Accounts.py        # 账户管理
│       └── 4_Reports.py         # 多维报表 + CSV 导出
```

---

## 关键设计决策

### 数据库
- **ORM**：SQLAlchemy 同步 session，`get_db` 作为 FastAPI dependency
- **枚举**：所有 Enum 列使用 `native_enum=False`，兼容 SQLite（测试用）和 PostgreSQL
- **迁移**：Alembic，但本地开发用 `create_all`（lifespan 中调用）；生产应改用 `alembic upgrade head`
- **Seed 顺序**：`_seed_currencies()` → `_seed_defaults()`；两者在 SQLite 环境下均跳过，避免与测试 fixture 冲突
- **货币表**：`currencies` 表按插入顺序排列（不按字母序），第一条 = 默认货币（HKD）

### 汇率计算
所有交易记录**原始金额 + 原始货币 + 汇率 + 基准金额**：
- `original_amount`：用户输入的金额
- `currency`：用户输入的货币（ISO 4217）
- `exchange_rate`：记账时的汇率（可手动覆盖）
- `base_amount`：换算后的基准货币金额（默认 **HKD**）
- 汇率自动从 Frankfurter API 获取，失败时返回 HTTP 503

### LLM Agent 意图系统（`services/llm_agent.py`）
`classify_message(text, llm_api_url)` 调用本地 LLM（`http://10.6.88.13:8002/v1`），返回：
```json
{"intent": "<意图>", "data": {<结构化字段>}}
```

支持意图：

| intent | 触发示例 | data 关键字段 |
|--------|---------|---------------|
| `record_transaction` | 支出 饮食 50 HKD 支付宝 | type, category, amount, currency, account |
| `create_account` | 新建账户 汇丰银行 HKD 银行卡 | name, type, currency |
| `query_summary` | 本月花了多少钱 | period (today/week/month/year/all) |
| `query_transactions` | 最近10笔交易 | limit, type, account |
| `add_currency` | 添加货币 EUR 欧元 | code, name |
| `unknown` | — | message (说明原因) |

- 使用 `httpx.Client`（同步），**不依赖 `openai` 包**
- LLM 失败时降级为 `unknown`，不抛异常

### Signal Webhook 链路
```
手机 Signal
  → signal-cli-rest-api:8080 (MODE=normal, AUTO_RECEIVE_SCHEDULE=*/1 * * * *)
  → POST /api/v1/webhook/signal
  → classify_message() [本地 LLM]
  → 意图路由 handler
  → /v2/send 回复
```
- signal-cli 版本 **v0.98**，必须用 `MODE=normal`（`json-rpc` 模式下 WEBHOOK_URL 无效、AUTO_RECEIVE_SCHEDULE 不兼容）
- `AUTO_RECEIVE_SCHEDULE: "*/1 * * * *"` 每分钟轮询，配合 WEBHOOK_URL 推送

### 测试
- 测试 DB：SQLite in-memory + `StaticPool`
- **关键顺序**：`conftest.py` 必须先设置 `os.environ["DATABASE_URL"]`，再 patch `app.database.engine`，最后才能 `from app.main import app`（lifespan 在 TestClient 构造时立即触发）

---

## Docker 服务

| 服务 | 镜像 | 端口 | 说明 |
|------|------|------|------|
| postgres | postgres:15-alpine | 5432 | 数据库，有 healthcheck |
| backend | ledgermind-backend (自建) | 8000 | 依赖 postgres healthy |
| frontend | ledgermind-frontend (自建) | 8501 | 依赖 backend healthy |
| signal-cli | bbernhard/signal-cli-rest-api:latest | 8080 | **normal** 模式 + WEBHOOK_URL |

所有服务：`restart: unless-stopped`，`platform: linux/arm64/v8`。

---

## 本地开发命令

```bash
# 启动数据库（需先登出/登入使 docker group 生效，或用 sudo）
sudo docker compose up -d postgres

# 后端（热重载）
cd backend
uv run uvicorn app.main:app --reload
# → http://localhost:8000
# → http://localhost:8000/docs

# 前端
cd frontend
uv run streamlit run app.py
# → http://localhost:8501

# 测试（不需要数据库）
cd backend
uv run pytest -v

# 启动完整 Docker 服务栈
sudo docker compose up -d --build

# Signal QR 码链接（手机扫码关联设备）
# 在浏览器打开，立即用手机扫（90秒有效）：
# http://<JETSON_IP>:8080/v1/qrcodelink?device_name=LedgerMind
```

---

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `DATABASE_URL` | `postgresql://ledger:ledger@postgres:5432/ledgerdb` | Docker 内用 `postgres`，本地用 `localhost` |
| `BASE_CURRENCY` | `HKD` | 报表基准货币（默认港元） |
| `SIGNAL_API_URL` | `http://signal-cli:8080` | Docker 内用服务名，本地用 `localhost` |
| `SIGNAL_PHONE_NUMBER` | — | E.164 格式，如 `+85269934836` |
| `LLM_API_URL` | `http://10.6.88.13:8002/v1` | 本地 LLM OpenAI 兼容 API |
| `LOG_LEVEL` | `INFO` | DEBUG / INFO / WARNING / ERROR |
| `UV_CACHE_DIR` | `/tmp/.uv-cache` | Docker 容器内（docker-compose 环境变量覆盖，避免权限问题） |

---

## API 端点概览

```
GET  /health
GET  /api/v1/accounts          POST /api/v1/accounts
GET  /api/v1/accounts/{id}     PUT  /api/v1/accounts/{id}   DELETE /api/v1/accounts/{id}
GET  /api/v1/categories        POST /api/v1/categories
GET  /api/v1/currencies/       POST /api/v1/currencies/     DELETE /api/v1/currencies/{code}
GET  /api/v1/transactions      POST /api/v1/transactions
GET  /api/v1/transactions/{id} PUT  /api/v1/transactions/{id} DELETE /api/v1/transactions/{id}
GET  /api/v1/reports/summary
GET  /api/v1/reports/by-category
GET  /api/v1/reports/by-account
POST /api/v1/webhook/signal
GET  /api/v1/jetson/stats
```

完整交互文档：`http://localhost:8000/docs`

---

## 已知问题 / 注意事项

1. **uv cache 权限**：`ledger` 用户（Docker 容器内系统用户）无家目录。
   - **backend Dockerfile**：`ENV UV_CACHE_DIR=/app/.uv-cache`（写在 COPY 之前）
   - **frontend**：`UV_CACHE_DIR: /tmp/.uv-cache` 写在 docker-compose.yml 的 frontend `environment:` 下（Dockerfile 中的 `ENV` 在 build 阶段不生效于运行时；用 compose env 覆盖更可靠）
2. **端口冲突**：同时运行本地 `uv run uvicorn` 和 Docker backend 会冲突（都占 8000 端口），二选一；同理 8501 端口
3. **signal-cli 模式选择**：必须用 `MODE=normal` + `WEBHOOK_URL`；`json-rpc` 模式下 WEBHOOK_URL 无效、`AUTO_RECEIVE_SCHEDULE` 不兼容
4. **Signal QR 码有效期**：~90 秒，必须在浏览器打开后立即扫，不要先下载再传输
5. **公司网络**：手机须关闭公司 WiFi、改用移动数据扫描 Signal QR（公司网络 MITM 导致 TLS 错误）
6. **Docker group**：`sudo usermod -aG docker ziyi` 后需**重新登录**才永久生效；临时用 `newgrp docker`
7. **LLM 降级**：`llm_agent.py` 连接失败时返回 `{"intent": "unknown", ...}`，不抛异常；webhook 始终返回 HTTP 200
8. **货币顺序**：`GET /api/v1/currencies/` 按 `id`（插入顺序）排列，前端 selectbox 第一项即为默认货币（HKD）
