# LedgerMind — Agent Instructions

## Architecture

Two-package monorepo, Python 3.11, x86_64 (Aliyun ECS, ap-southeast-1 新加坡, EIP 47.84.52.2, Alibaba Cloud Linux 3), managed by **uv**:

| Package | Path | Framework | Runs on |
|---------|------|-----------|---------|
| backend | `backend/` | FastAPI + SQLAlchemy + Alembic + LangGraph | `:8000` |
| frontend | `frontend/` | **Vite + React 18 + TS + Tailwind 3** (replaced Streamlit) | `:5173` (dev) / `:8501` (nginx) |

PostgreSQL + signal-cli-rest-api run in Docker Compose. Signal webhook at `/api/v1/webhook/signal` routes through **LangGraph agent** (`app/agent/`) which handles intent classification, record/query/report, HITL (missing-field clarify, currency mismatch), and tool calling. Exchange rates from frankfurter.app (1h cache).

### Agent subpackage (`backend/app/agent/`)

```
app/agent/
├── config.py              # AgentSettings (reads .env)
├── state.py               # LedgerGraphState TypedDict
├── local_models.py         # get_text_llm() — ChatOpenAI → vLLM
├── runtime.py              # LedgerGraphRuntime (graph + memory + HITL)
├── graphs/
│   ├── ledger_graph.py     # StateGraph: intent_classifier → router → handlers
│   └── extractors.py       # 槽位抽取（6 肥意图）+ manage/budget 家族二级分发；date 规则确定性优先；classifier 前门 12 个意图
├── tools/                  # Native @tool（analyst 只绑只读分析集；业务写路径走 handler 节点）
│   ├── transactions_tools.py
│   ├── ledgers_tools.py
│   ├── accounts_tools.py
│   ├── categories_tools.py
│   ├── currencies_tools.py
│   └── tool_registry.py    # 冻结的 MCP 扩展点（未接线；真接外部 MCP 时在 initialize() 写真 loader）
├── memory/                 # SessionMemory (进程内 20 轮窗口；冷启动自 chat_messages 回灌；消费方 = classifier 追问继承 + analyst 指代解析)
└── observability/          # tracing.py — Langfuse v4（OTel）trace_config 工厂：全局单例 client + per-call handler，`langfuse_*` metadata 键传播；shutdown 后进程内不可复活
```

Agent entry: `POST /api/v1/agent/chat` (also used by Signal webhook as primary path, with fallback to legacy `classify_message`). Chat accepts `file_path` (statement PDF) alongside `image_path` (receipt) — a PDF deterministically routes to the reconcile intent (`nodes/statements.py`, design in `design/STATEMENT_RECONCILE_DESIGN.md`): `services/pdf_extract.py` (text layer via pymupdf `sort=True`, scanned fallback to per-page OCR, password HITL) → LLM extraction → `services/reconciliation.py` (normalize + tier-1 greedy match + six confirm-gated mismatch kinds) → report → action round (序号补记 / 改A / 删B / 填C / 忽略) — every data change requires user confirmation. Eyeball tool: `cd backend && uv run python scripts/inspect_statement.py <file.pdf>`.

CSV/XLSX exports (WeChat bills, other apps' ledgers — tuantuan etc.) route to the import pipeline instead (`nodes/ledger_import.py`, design in `design/LEDGER_IMPORT_DESIGN.md`, implemented): `services/tabular_import.py` parses deterministically (wechat_pay profile; unknown schemas get ONE validated LLM column-role mapping, then direction tokens resolve dictionary-first via DIRECTION_WORDS — one LLM gap-fill call only for dictionary-unknown tokens, refused values keep parking in 未核对) into the same `NormalizedStatement`, then the node walks: per-label account mapping (card last-4 / aliases; merged ask `N=账户名|新建|跳过`, answers persist as `accounts.aliases`) → category mapping (same-name passthrough + one LLM proposal + confirm; persists `categories.aliases`) → source-ledger mapping (the source app's ledger column outranks currency; persists `ledgers.aliases`) → WeChat bills ALWAYS ask which ledger (user rule) → files over `IMPORT_CHUNK_TRIGGER_ROWS` (500) walk in calendar blocks (newest-first, month expressions like 只对5-7月 anywhere, actionless blocks auto-skip, 继续/停 navigation) → confirm-gated actions; cross-currency recording batches FX via frankfurter timeseries per (pair, month), failures park as 未核对 instead of converting wrong. Neutral rows (充值/提现/还款/零钱通) list but never auto-record; 红包提现 is real income into 零钱.

**定时记账** (`design/SCHEDULED_TXN_DESIGN.md`): `scheduled_txns` 规则表（金额/周期 daily~yearly 默认 monthly/账户/账本/货币/锚点日），出现日恒从锚点重推导（月末锥制不漂移），`main.py` lifespan 每 60s 调 `services/scheduled_txn.run_due_schedules` 到期自动建交易（与 next_due 推进同 commit，单实例）；REST `/api/v1/scheduled` CRUD + 前端 `/scheduled` 页；agent 前门意图 `scheduled_txn`（`nodes/scheduled.py`：create 未点名账本时货币=账本货币直用，否则跨账本/切账本菜单，切账本轮复用 `switch_ledger` 标记但不改活动账本；list/update/delete 支持 #id；转账类型货币钉转出账户、不走菜单、跨币种必填固定到账金额；extractor 上下文泄漏的实体槽位须被用户文字证据支撑才生效，追问挂起时对 parked 副本做同款剥离；账户货币漂移导致结构性失效时跳过该次并写 `last_error` 披露）。

### HITL mechanism

**Manual state-machine HITL** (langgraph 0.1.5 compatible — too old for builtin `interrupt()`/`Command(resume=...)`):
- Graph nodes return `__interrupt__` dict when they need more info
- `Runtime._pending[user_id]` stores partial state + step marker（`_set_pending` 打时间戳；超过 `PENDING_INTERRUPT_TTL_MIN`（默认 10 分钟）的存货在 `_pop_pending` 静默丢弃——陈年追问不劫持新消息）
- Next message from same sender: runtime detects pending → merges answer → re-invokes graph
- Supported flows: missing `amount`, missing `account`, currency mismatch (3-choice with rate confirm), `create_ledger`/`create_account` missing name/currency
- Clarify questions can carry quick options (`interrupt_payload.options` → `ChatResponse.options` → 前端按钮)：账户选项按分类内使用频次 Top-3，按钮点击 = 把 value 当普通文本发送，打字路径不变
- 旁路请求（P2a）：对账/导入 pending 存活期间来的无关请求不再丢进度——一问一答的当场重挂 walk（⏳ 尾注）；自带 HITL 的（如合并账户）挂起 walk（`_suspended` 单槽，2h TTL，⏸️ 前注），办完自动恢复（✅ 尾注）。classifier 的 parse_statement 零 LLM 直通旁路仅限语法形状回复（`_statement_answer_shaped`），散文走 gate
- Resume 关联性：pending gate（classifier 内的独立小 LLM 调用）判定本条是否回答追问——是则按挂起意图续走（瘦意图在 gate 内合并字段，肥意图由 extractor 合并），无关消息落回全新分类且 `answers_pending=false` 使各合并点丢弃 hitl_data；TTL 内外均不劫持。零 LLM 确定性恢复：菜单答案（_MENU_ANSWERS）、switch_ledger 选择轮、refund_pick 轮的 `^#\d+$`；追问的 options 值随 pending 持久化（state.pending_options）注入 gate prompt，等于某选项值即算回答

### 新增 agent 能力的落点判定（classifier 已瘦身，别再喂胖它）

前门 `INTENT_PROMPT` 12 个意图，趋于冻结。新需求按性质落层，**默认不改前门**：

| 需求性质 | 落点 |
|---|---|
| 从 state 可确定（附件/菜单/pending） | classifier 确定性旁路，代码写死 |
| 已有意图的槽位规则 | 对应 extractor/dispatcher prompt（extractors.py） |
| 新的管理/预算类操作 | dispatch_family 的成员清单（家族内竞争，前门不动） |
| 真正新的对话类别（改变走哪个 handler） | 才动 INTENT_PROMPT（罕有） |

每次改 prompt 后跑 `uv run python scripts/eval_classifier.py --models ds-flash` + `--compare` 对基线（scripts/eval_results/），intent 不回退才合入；测试守门 tests/test_eval_cases.py。

### Multi-user + ledger model

- `users` table: phone (Signal sender), name, base_currency, last_ledger_id
- `ledgers` table: owner_id, name, currency (immutable after creation), UNIQUE(owner_id, name)
- Categories are **per-user**: `(user_id, name)` unique, `user_id` NOT NULL (no global NULL rows; migration `a3f7c21d94e8` backfilled and tightened)
- Transactions are **per-ledger**: `ledger_id` NOT NULL FK, `user_id` NOT NULL FK
- Each user's active ledger tracked via `users.last_ledger_id`
- New user bootstrap: ask to create ledger → seed default categories per user

### Transactions model — key fields

| Field | Notes |
|-------|-------|
| `type` | expense / income / transfer / **adjustment** — 余额调整差额交易（分类「调整」，带符号金额，可为负）；计入 transaction flows → 可见余额，不进收支统计；删除该交易即回滚调整。由 `services/account_balance.record_balance_adjustment()` 创建（REST adjust-balance + agent 工具都走它），不改 `accounts.balance`。**账户级、不折算、不关联账本**：`ledger_id` 为 NULL，`currency = base_currency = 账户货币`，`original_amount = base_amount`，无汇率。账本过滤的交易/月报表不含 adjustment，但账本过滤的余额计算仍计入（见 `transaction_flows`） / **refund** — 退款，挂 `refunded_txn_id` 冲减原支出（同 user/同账本/expense，Σ退款 base ≤ 原支出 base，`services/refunds.py` 共用校验）。统计口径：**永不计入收入**；总支出 = Σexpense − Σrefund（净额 = 手续费 + 未退部分），冲减归属**原支出的月份/维度**（restatement：`refunds_by_original_window`，off_book 按原交易付款账户）。余额 flows 中为 + 入账。创建时快照复制原支出 category/title/merchant；链接/type 不可 PUT；原支出有退款时删除 409。agent 走 record 意图（extractor type=refund + original_ref 槽位，#id 直达 / 打分 top-3 → HITL 确认） |
| `to_amount` / `to_currency` | 跨币种 transfer 的实际到账金额（转入账户货币）+ 币种快照（服务端派生；**跨币种时即使金额未知也快照 to_currency**，转入侧展示不再 fallback 到交易货币，读侧按 original/base 换算）。仅 transfer 可设且需转入币种 ≠ 交易币种；NULL 时转入侧由 original/base 换算（必要时 live rate）。REST 更新时 basis（amount/currency/account/to_account）值变化且未显式给 to_amount → 自动清空（to_currency 保留快照，兼回填遗留 NULL 行）。账户改币时 cascade 同步 re-label。**transfer 的转出 currency 必须等于转出账户货币**（REST 422 / agent 记账拒绝并要求重发；PUT 对 effective 状态校验，遗留脏行须同次 PUT 修正）；agent 记账从 extractor 的 to_amount 槽位采集到账金额，**跨币种转账两侧金额必填：仅一个金额时先问是支出还是收入（①转出/②到账），再追问另一侧金额，不自动按汇率折算**（陈述了目的账户货币的单金额直接当到账侧；两账户都没有的货币才拒绝重发；「是否说了货币」由 `_currency_stated` 确定性判定——extractor 会从历史/账本上下文幻觉 currency，只有用户本条消息里文字出现货币才算 stated；未说货币的 transfer 一律按转出账户货币记，不进账本汇率菜单，账本折算走 live rate 并以 ≈ 披露） |
| `title` (varchar 120) | One-line summary (e.g. "午餐") |
| `description` (Text) | Long description |
| `merchant` (varchar 120) | Merchant name |
| `item_lines` (JSONB) | Line items: `[{name, qty?, unit_price?, total?, category?}]` |
| `foreign_currency` (char 3 nullable) | Set when txn currency ≠ ledger currency; NULL otherwise |
| `foreign_currency_rate` (Numeric nullable) | Rate between foreign currency and ledger currency; NULL otherwise |
| `exchange_rate` (Numeric nullable) | NULL when currency == ledger.currency (was 1.000000 before) |
| `txn_date` (DateTime NOT NULL, default now, indexed) | Actual occurrence time of the txn (backdated entries keep the past date); `created_at` is only the record-entry time. All date filtering/sorting/monthly grouping uses `txn_date` (migration `b8e5dc879208`) |

### Account name resolution (`_resolve_account`)

Tier order — a literal name ALWAYS wins, aliases never hijack real accounts
(regression: "Alipay" used to be redirected to 支付宝 by a hardcoded
bilingual map even when a literal 'alipay' account existed):

1. case-insensitive exact name match
2. unique case-insensitive contains-match (multiple → ambiguous)
3. typo-tolerant similarity (auto-pick only a clear winner)
4. user-managed aliases (`accounts.aliases`, JSON list, matched CI; several
   accounts claiming the same alias → ambiguous)

Seeded default accounts carry bilingual aliases (支付宝→alipay, 微信→wechat,
现金→cash) — this replaces the old hardcoded map. Account-name uniqueness and
rename conflict checks are case-insensitive. Migration: `a7c4e9f1b2d3`.

## Development commands

```bash
# Backend dev server (auto-creates tables + seed data on startup)
cd backend && uv run uvicorn app.main:app --reload

# Run tests — SQLite in-memory, NO PostgreSQL required
cd backend && uv run pytest -v

# Eval candidate LLMs for the intent classifier (20-case quality/latency benchmark)
cd backend && uv run python scripts/eval_classifier.py --models ds-flash

# Single test file
cd backend && uv run pytest -v tests/test_transactions.py

# Integration tests — real PostgreSQL (dedicated ledgermind_test DB, Alembic-applied
# schema, auto DROPPED after run). Gated: without RUN_INTEGRATION=1 all skip.
# Requires: docker compose up -d postgres
RUN_INTEGRATION=1 uv run pytest tests_integration -v           # REST + agent(mock LLM) + webhook
cd backend && RUN_INTEGRATION=1 uv run pytest tests_integration -m llm -v    # + real vLLM endpoint
# Never mix with unit tests in one pytest invocation (conftest env patching conflicts).
# Knobs: INTEGRATION_DATABASE_URL / INTEGRATION_ADMIN_DB / INTEGRATION_KEEP_DB=1

# Frontend dev server (requires node)
cd frontend && npm install && npm run dev   # :5173, proxies /api → :8000

# Alembic (needs running PostgreSQL)
cd backend && uv run alembic upgrade head
cd backend && uv run alembic revision --autogenerate -m "description"
# 容器部署免手动：backend 镜像 entrypoint 在 uvicorn 前自动跑 alembic upgrade head（见
docker-entrypoint.sh）；因此回滚/downgrade 需手动进容器执行

# Docker Compose (start PostgreSQL + signal-cli)
docker compose up -d postgres signal-cli
```

## Package manager: uv

Both packages use `uv` (not pip/poetry). Dependencies in `pyproject.toml`, lockfiles in `uv.lock`.

- Install deps: `cd backend && uv sync`
- Add a dep: `cd backend && uv add <package>`
- Docker builds use `uv sync --frozen` — lockfile **must** be committed and up-to-date.
- Frontend uses `npm` (not uv); run `npm install` in `frontend/`.

## Tests: SQLite in-memory, no DB needed

`conftest.py` patches `os.environ["DATABASE_URL"] = "sqlite:///:memory:"` **before** any app imports, then replaces `app.database.engine` and `SessionLocal` with SQLite equivalents. Tests use transactional rollback per test via the `db` fixture. The `client` fixture overrides `get_db` dependency.

A **test user + ledger** is seeded at session scope (in `create_tables` fixture) so all `ledger_id=1` references in tests work.
pgvector columns are skipped on SQLite.

pytest config in `backend/pyproject.toml` sets `pythonpath = ["."]` — run tests from `backend/`.

## Database: tables auto-created, seeds skip SQLite

`main.py` lifespan calls `Base.metadata.create_all()` and seeds currencies/accounts. Alembic is for **migration history**, not initial creation. Seed functions bail out when `DATABASE_URL` starts with `"sqlite"` to avoid fixture conflicts during tests.

**Categories are now per-user** — seeded on first ledger creation, not globally.

New models must be imported in **three places** for autodiscovery:
- `backend/app/main.py` (`_create_tables`)
- `backend/alembic/env.py`
- `backend/tests/conftest.py` (`create_tables`)

Current models: `user`, `ledger`, `account`, `category`, `currency`, `transaction`, `budget`, `budget_alert`, `balance_adjustment`, `chat_message`, `user_profile`, `txn_attachments`, `scheduled_txn` (13 tables — see DATABASE_SCHEMA.md).

## Key env vars

| Variable | Default | Notes |
|----------|---------|-------|
| `DATABASE_URL` | `postgresql://...` | Override to `sqlite:///:memory:` for tests |
| `BASE_CURRENCY` | HKD | Global fallback; per-user via `users.base_currency` |
| `SIGNAL_API_URL` | `http://signal-cli:8080` | Docker service name |
| `SIGNAL_PHONE_NUMBER` | (empty) | Required for Signal replies (E.164) |
| `LLM_API_URL` | `https://api.deepseek.com/v1` | LLM endpoint（agent 主路径 + Signal fallback，DeepSeek 或其他 OpenAI-compatible API；本地 Qwen vLLM 已退役） |
| `LLM_API_KEY` | (empty) | 网上 token API 的密钥；空 = 不带认证（本地 vLLM） |
| `MODEL_NAME` | deepseek-flash | Agent 主路径模型名 |
| `LLM_MODEL` | deepseek-flash | Signal webhook fallback 路径的模型名（与主路径同端点时同值） |
| `LLM_DISABLE_THINKING` | false | 本地 Qwen3 thinking 模型建议设 1：跳过 reasoning tokens（分类任务 16s → 1s）；网上 API 保持关闭 |
| `CV_SERVER` | `http://127.0.0.1:8200` | PaddleOCR AIDI 服务地址；**仅 `OCR_BACKEND=cv` 时使用**（默认 vllm 路径不经过它），默认指本机 |
| `VLM_SERVER` | `https://api.deepseek.com/v1` | VLM 图片问答端点（OpenAI-compatible base URL 含 /v1；原本地 Qwen3-VL 已退役，鉴权复用 LLM_API_KEY） |
| `ENABLE_LANGFUSE` | false | Toggle Langfuse tracing（agent graph 全链路，`observability/tracing.py`） |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | (empty) | Langfuse 项目密钥；两者齐全且开关打开才生效 |
| `LANGFUSE_HOST` | (empty) | Langfuse server 地址；空 = https://cloud.langfuse.com |
| `PENDING_INTERRUPT_TTL_MIN` | 10 | HITL pending state timeout |
| `SCHEDULED_CATCHUP_MAX` | 6 | 定时记账每规则补记上限（调度宕机期错过的出现日，超出丢弃最旧；见 `services/scheduled_txn.py`） |
| `USER_TIMEZONE` | Asia/Hong_Kong | 导入账单/结单源设备的墙钟时区；入库时转 naive UTC（非法值启动即报错） |
| `FILE_RECOVER_WINDOW_H` | 24 | 裸 parse_statement（无附件）可重提最近上传账单文件的窗口期；确认后才继续 |
| `RECONCILE_DATE_BUFFER_DAYS` | 2 | 对账匹配日期窗口（有交易日的条目） |
| `RECONCILE_POST_DATE_BUFFER_DAYS` | 5 | 仅过账日条目的宽窗口（过账滞后容差） |
| `RECONCILE_MAX_ENTRIES` | 100 | 单份月结单条目上限 |
| `IMPORT_MAX_ROWS` | 5000 | 表格导入解析行数上限（超出截断） |
| `IMPORT_CHUNK_TRIGGER_ROWS` | 500 | 行数超此值 → 分块对账（按月/季逐块走） |
| `IMPORT_PAGE_SIZE` | 10 | 导入报告漏记明细每页条数（分页翻看，导航词 下页/上页/第N页/本页全补） |
| `RECONCILE_MAX_PAGES` | 12 | 扫描版逐页 OCR 页数上限 |
| `MERCHANT_FUZZY_THRESHOLD` | 0.6 | 记错配对的商户模糊阈值 |
| `ANALYST_MAX_TOOL_ROUNDS` | 8 | 分析节点工具调用轮数上限（只在 LLM 持续调工具时生效，简单问题首轮即出；同参数重复调用会提前断路。首轮零工具调用却报数字 → 注入一轮纠偏追问，仍不取数则拒答防幻觉） |
| `SECRET_KEY` | (empty) | Auth token HMAC key；空 = 随机生成，重启后 token 全失效（生产必设） |
| `ENABLE_SIGNAL_WEBHOOK` | false | 挂载 `/api/v1/webhook/signal`；默认关（公网部署）。Jetson compose 里显式设 1 |
| `ALLOWED_ORIGINS` | (empty) | CORS 白名单（逗号分隔）；空 = 同源（vite proxy / nginx / caddy 均同源，无需开） |
| `AUTH_RATE_LIMIT_PER_MIN` | 10 | `/auth/login` + `/auth/register` 每 IP 每分钟上限（进程内滑动窗口，429） |
| `REGISTER_INVITE_CODE` | (empty) | 注册邀请码；空 = 注册完全关闭（登录不受影响） |

## Cross-module dependency note

`signal_webhook.py` imports `_compute_base_amount` directly from `routers/transactions.py` (module-level function, not a router method). **Don't move or rename** without checking this reference.

**Signature changed** in S0: now returns `tuple[Optional[Decimal], Decimal]` — `exchange_rate` is `None` when `currency == base_currency` (was `Decimal("1.000000")`).

## Signal setup (one-time)

1. `docker compose up -d signal-cli`
2. Open `http://<IP>:8080/v1/qrcodelink?device_name=LedgerMind`
3. Link device in Signal app on phone (scan QR)
4. Set `SIGNAL_PHONE_NUMBER` in `.env`

## CodeGraph

This repo has a `.codegraph/` index. Prefer `codegraph_explore` for code questions over grep/read loops.

## Design docs — design/

已实现功能的设计稿正本在 `design/`（代码完成且测试通过后归档，根目录不留副本）。任何 fix / enhance / new feature 动手前先读其中相关 md；完成后同步更新对应设计稿。未完成功能的设计稿留在根目录，完成后再归档。
