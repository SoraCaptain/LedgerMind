# LedgerMind Agent 设计（as-built）

> **最后更新**：2026-09-16 · 对照 `backend/` 当前代码（含工作区未提交改动）逐节核对。
>
> 本文档已从「重塑设计稿」转为 **as-built 文档**：记录 Agent 的**实际实现**、关键约束与已知缺口。初版设计（2026-07-26）中尚未落地的部分保留在 §16 backlog。
>
> 图例：✅ 已实现 ｜ 🟡 部分实现 / 与设计不同 ｜ ❌ 未实现
>
> 配套文档：`AGENTS.md`（开发约定）、`DATABASE_SCHEMA.md`（schema 参考，**已滞后**，以本文 §3 为准）。

---

## 0. 现状速览

**一句话架构**：

```
Signal webhook / REST POST /api/v1/agent/chat
        │
        ▼
LedgerGraphRuntime.chat()                      ← 单例 agent_runtime（agent/runtime.py）
        │  upsert User（按 phone）→ 读 users.last_ledger_id → 取/建 MemoryManager
        ▼
LangGraph StateGraph（11 节点，compile() 无 checkpointer）  ← agent/graphs/ledger_graph.py
        │  intent_classifier → route_by_intent → 各 handler → END
        ▼
handler 内直接调用 native @tool / DB（无 tool-calling loop、无 bind_tools）
        │
        ▼
返回 {reply, intent, confidence, pending, ledger_id}
        │
        ├─ Signal：webhook 负责 _send_signal_reply()
        └─ REST：直接 JSON 响应
```

HITL 不是 LangGraph `interrupt()`（langgraph 0.1.5 不支持），而是**手写状态机**：节点在 state 写 `pending_interrupt_reason` 字符串，runtime 用进程内 `_pending[user_id]` 暂存，下一条消息整图重跑（详见 §5.3）。

### 0.1 原设计决策对照

| # | 决策点 | 初版设计 | 现状 |
|---|--------|----------|------|
| 1 | Agent 框架 | LangGraph StateGraph + LangChain | 🟡 langgraph 0.1.5；单文件图 11 节点；无 checkpointer（版本过旧 → 手写 HITL） |
| 2 | 多用户 | `users` 表 + Signal sender → user_id | ✅ `users`/`ledgers` 落地，按 phone upsert |
| 3 | 视觉能力 | AIDI CV + VLM，agent 自决 OCR/VLM | ✅ 经 native tools 直调（`vision_tools.py`）；MCP 通道未接线 |
| 4 | 反问机制 | LangGraph `interrupt` + checkpointer | 🟡 手写 `_pending` dict（进程内、无 TTL、重启即丢） |
| 5 | 记忆后端 | PostgreSQL + pgvector 语义检索 | ❌ 无 pgvector / embedding；会话落 `chat_messages`，短期记忆在内存 |
| 6 | 双入口 | Signal + REST `/agent/chat` | 🟡 均有；REST 无 `/chat/resume`、`/interrupts`（resume 隐式走同一 chat） |
| 7 | Embedder | vLLM embeddings → 本地降级 | ❌ `embed_api_url` 配置存在但无人使用 |
| 8 | 意图 | 14 主 + 3 子流 | 🟡 18 个意图；跨币转账子流 ❌；货币不匹配子流 ✅（内联在 record 节点） |
| 9 | 工具分层 | Native + MCP + Skill hybrid | ❌ 已简化：analyst 直绑只读分析集，业务写路径走 handler 节点；ToolRegistry 冻结为 MCP 扩展点（未接线），skills/mcp 桩已拆除。skill 系统将来可能引入、形态未定（候选：prompt 模板库 / 节点族插件 / md 指令文件），定形前不预写代码 |
| 10 | 预算 | 总额 + 每类额度，超额附警 | 🟡 `budgets`/`budget_alerts` 表 + `budget_node` + 4 个工具；`budget_alert` 意图改为 `budget_status` |
| 11 | 可观测性 | structlog + Langfuse + Prometheus | ❌ 仅 structlog；Langfuse 仅配置位；Prometheus 无 |
| 12 | 习惯画像 | 90 天惰性聚合 + TTLCache 5 分钟 | 🟡 90 天聚合 ✅；TTL ❌（`habit_cache_ttl_sec` 未使用） |
| 13 | v1 记忆扩展 10 表 | 全做 | ❌ 全部未建（见 §3.6） |
| 14 | 账本与账户 | 独立，账户跨账本可用 | 🟡 独立 ✅；但 `accounts` 已加 `user_id NOT NULL` + UNIQUE(user_id,name)，账户归属用户 |
| 15 | 货币处理 | 原币 + 汇率，`base_amount` 派生 | ✅ |
| 16 | 前端 | Vite + React + TS | ✅（详见 §10） |
| 17 | 老数据 | 全清重建 | ✅ Alembic 迁移链重建（`0001` 起） |
| 18 | 新用户首见 | `interrupt` 反问建账本 | 🟡 runtime 软提示 + `create_ledger` 意图，非 graph 节点 interrupt |
| 19 | 详描字段 | title / description / merchant / item_lines | ✅；`item_lines` 为通用 JSON（兼容 SQLite），非 JSONB |
| 20 | categories per-user | ✅ | ✅ |
| 21 | ledger 改名允许 / currency 不可改 | ✅ | ✅ |
| 22 | 前端托管 | nginx :8501 + Proxypass `/api` | 🟡 `nginx.conf` 存在（listen 80）；compose 中 nginx service 被注释 |
| 23 | Vite dev 代理 | `/api` → :8000 | 🟡 实际代理到 `http://localhost:8008` |

---

## 1. 设计动机与关键取舍（保留 + 修订）

### 1.1 为什么用 LangGraph + LangChain

初版动机仍然成立：多轮反问、有状态图、工具调用需要状态机而不是单次 `classify_message` 直调。原 `services/llm_agent.py::classify_message`（121 行）**仍保留**，但已退居 Signal 的 fallback 路径（agent 异常时使用）。

**修订**：实际锁定的 `langgraph` 是 **0.1.5**，没有 `interrupt()` / `Command(resume=...)` / 可用的 checkpointer 集成，因此：

- HITL 用手写状态机（§5.3），不是 graph 原生 interrupt
- `compile()` 不挂 checkpointer，pending 状态在 runtime 进程内
- 升级 langgraph 是 §16 backlog 的前置项（升级后可换回原生 HITL + `AsyncPostgresSaver`）

### 1.2 为什么（暂时没有）PostgreSQL + pgvector

语义检索（"那次买电子产品的"）目前**未实现**：`transactions` 无 `embedding` 列，无 pgvector 依赖，`agent/config.py` 的 `embed_api_url` 无人调用。现状只能靠 SQL 过滤 + 关键词。

初版理由仍有效（与 PG 同库、零额外服务），列为 backlog 第一梯队（§16）。

### 1.3 账本与账户独立（已实现，但账户加了 user_id）

- `ledgers`：`owner_id` + `currency`（immutable）+ `UNIQUE(owner_id, name)`
- `accounts`：独立资产实体，但**已加 `user_id NOT NULL` + `UNIQUE(user_id, name)`** —— 账户归属用户、跨账本可用
- 用户活跃账本锚点：`users.last_ledger_id`（普通 Integer，**无 FK 约束**，软引用）
- `base_amount` 语义：账本货币等值（agent 路径），统计口径

### 1.4 为什么详描字段拆列（已实现）

`transactions` 实际新增：`title(120)` / `description(Text)` / `merchant(120)` / `item_lines(JSON)`；`notes` 原意保留。四层语义不重叠，供 agent 反问、习惯聚合、月报分解用。`item_lines` 用 SQLAlchemy 通用 `JSON`（SQLite 测试兼容），不是 PG JSONB。

### 1.5 前端（已实现，见 §10）

Vite + React 18 + TS + Tailwind 3 + React Router + TanStack Query 已落地，Streamlit 退役。

---

## 2. 后端目录结构（实际）

```
backend/app/agent/
├── config.py                       # AgentSettings（pydantic-settings，读 .env）
├── local_models.py                 # get_text_llm(temperature=0.0) → ChatOpenAI(vLLM)
├── runtime.py                      # LedgerGraphRuntime + 单例 agent_runtime
├── state.py                        # LedgerGraphState TypedDict
├── graphs/
│   └── ledger_graph.py             # 单文件 1038 行：11 个节点 + route_by_intent + compile()
├── tools/
│   ├── __init__.py                 # 32 个 native tool 的再导出
│   ├── tool_registry.py            # 冻结的 MCP 扩展点（未接线；ToolRegistry 空壳，真接外部 MCP 时在 initialize() 写真 loader）
│   ├── transactions_tools.py       # record / query / update / delete（+_compute_base）
│   ├── ledgers_tools.py            # list / switch / update / delete
│   ├── accounts_tools.py           # create / list / adjust_balance
│   ├── categories_tools.py         # per-user CRUD
│   ├── currencies_tools.py         # add / list / get_exchange_rate
│   ├── budget_tools.py             # set / get / get_status / recommend_split
│   ├── habit_tools.py              # get_habit_profile（90 天惰性聚合）
│   └── vision_tools.py             # ocr_image / vlm_understand_image（HTTP → AIDI）
├── memory/
│   ├── memory_manager.py           # MemoryManager（session + sqlite 组合）
│   ├── session_memory.py           # SessionMemory(max_turns=20)，进程内
│   └── persistent_memory.py        # PersistentMemory：SQLite 文件，当前为死代码
└── observability/（见上；skills/、mcp_clients/ 已于 2026-10-13 拆除——前者从未真正实现，后者的 load_vision_mcp_tools() 恒返回空）
```

**与初版设计的差异（均不存在）**：`__init__.py`（agent 包级）、`nodes/`（22 个节点文件）、`graphs/intent_planner.py`、`graphs/plan_schema.py`、`skills/base.py`、`skills/registry.py`、`skills/builtin/*`、`skills/md_skills/`、`mcp_servers/`、`memory/vector_memory.py`、`memory/summarizer.py`、`observability/`、`tools/exchange_rate_tool.py`（汇率工具并入 `currencies_tools.py`）、`tools/memory_tools.py`。

> 注：`graphs/`、`memory/` 没有 `__init__.py`（namespace package），import 靠路径可用，但不规范。

入口/改造文件：`routers/agent.py`（新 REST）、`routers/signal_webhook.py`（agent 优先 + legacy fallback）、`main.py` lifespan、`alembic/env.py`、`tests/conftest.py`。

---

## 3. 数据库 Schema（实际）

### 3.1 表清单（10 张，全部已实现）

| 表 | 文件 | 关键字段 / 约束 |
|---|---|---|
| `users` | `models/user.py` | id；phone String(50) UNIQUE NOT NULL；name；base_currency String(3) NOT NULL default HKD；`last_ledger_id` Integer **软引用（无 FK）**；created_at |
| `ledgers` | `models/ledger.py` | id；owner_id FK users.id NOT NULL；name String(100)；currency String(3)（immutable）；`UNIQUE(owner_id, name)` |
| `accounts` | `models/account.py` | id；**user_id FK NOT NULL**；name；type Enum(AccountType, native_enum=False)；default_currency String(3) default CNY；balance Numeric(12,2)；notes；`UNIQUE(user_id, name)` |
| `categories` | `models/category.py` | id；**user_id FK NOT NULL**；name；type Enum(CategoryType)；`UNIQUE(user_id, name)` |
| `currencies` | `models/currency.py` | id；code String(3) UNIQUE；name |
| `transactions` | `models/transaction.py` | id；type Enum；user_id FK NOT NULL；ledger_id FK NOT NULL；category_id FK null；account_id FK NOT NULL；to_account_id FK null；original_amount Numeric(18,4)；currency String(3)；exchange_rate Numeric(18,6) null；base_amount Numeric(18,4)；base_currency String(3)；foreign_currency String(3) null；foreign_currency_rate Numeric(18,6) null；title String(120) null；description Text null；merchant String(120) null；item_lines JSON null；notes Text null；created_at |
| `budgets` | `models/budget.py` | id；user_id FK；ledger_id FK；period String(6)（yyyymm）；total_limit Numeric(18,4) null；per_category_limits postgresql.JSON null；`UNIQUE(user_id, ledger_id, period)` |
| `budget_alerts` | `models/budget.py` | id；user_id FK；ledger_id FK；period；category null；used_amount / limit_amount Numeric(18,4)；alerted_at |
| `balance_adjustments` | `models/balance_adjustment.py` | id；user_id FK；account_id FK；amount / previous_balance / new_balance Numeric(12,2)；reason；adjusted_by；created_at |
| `chat_messages` | `models/chat_message.py` | id；user_id FK NOT NULL；session_id String(64) null idx；role String(16)；content Text；intent String(50) null；created_at idx |

**无任何 pgvector / embedding 列**，因此测试里的 SQLite fallback 目前是"空转"（无向量列可跳过）。

### 3.2 transactions 字段语义（跨货币）

| 字段 | 类型 | 语义 |
|---|---|---|
| `currency` | char(3) NOT NULL | **用户实际付的货币**（原值） |
| `original_amount` | Numeric NOT NULL | **用户输入的金额**，单位 = `currency` |
| `foreign_currency` | char(3) nullable | 跨货币时 = `currency`（显式标记跨货币事件）；同币种 NULL |
| `foreign_currency_rate` | Numeric(18,6) nullable | `foreign_currency → ledger.currency` 汇率（用户给或 agent 查后确认）；同币种 NULL |
| `exchange_rate` | Numeric(18,6) nullable | 与 `foreign_currency_rate` 同值约定；同币种 NULL（不再用 1.000000 占位） |
| `base_amount` | Numeric NOT NULL | 账本货币等值 = `original_amount × rate`（同币种 = original_amount） |
| `base_currency` | char(3) NOT NULL | agent 路径 = `ledger.currency`；**REST 路径仍用 `settings.BASE_CURRENCY`**（§17-6） |

**关键语义**：不把用户输入换算成账本货币存储；`original_amount + currency` 永远是用户原始事实，`base_amount` 只是统计派生值。

### 3.3 item_lines 规则

- pydantic 子模型 `ItemLine{name, qty?, unit_price?, total?, category?}`，`category` 为行级分类（缺省回退 tx 级）
- 落库为通用 JSON（SQLite 兼容）
- 行级不做账本货币折算；月报分类占比按行级 `category` 优先、缺省回退 tx 级
- 初版设计的"sum(item_lines) 与 original_amount 差 > 0.01 反问"**未实现**

### 3.4 categories / ledgers / accounts 归属

- categories：per-user，`UNIQUE(user_id, name)`；新用户首建 ledger 时种子一份默认分类（`ledger_graph.py:783-807`）
- ledgers：`name` 可改，`currency` 不可改（`routers/ledgers.py:18-24` 强制校验）
- accounts：per-user（非"全局跨账本"），跨账本可用性由"所有账户都属于该用户"保证

### 3.5 Alembic 现状

迁移链 7 个：`0001_initial` → accounts.balance → balance_adjustments → accounts type CHECK → transactions +user_id/ledger_id/foreign_*/title/description/merchant/item_lines → chat_messages → 回填 user_id NOT NULL + accounts UNIQUE(user_id,name)。

**缺口**：`users` / `ledgers` / `currencies` / `budgets` / `budget_alerts` **没有任何 migration 创建**，仅靠启动时 `Base.metadata.create_all()`；对全新库 autogenerate 会重复生成这些表。`CREATE EXTENSION vector` 不存在（无 pgvector）。

### 3.6 设计中有、实际未建的表（全部 ❌）

`recurring_transactions`、`merchant_category`、`clarification_history`、`conversation_summaries`、`budget_variance_history`、`user_corrections`、`reminders`、`savings_goals`、`anomalies`、`receipt_templates`、`agent_checkpoints`（LangGraph checkpointer 表）。统一列入 §16 backlog。

---

## 4. 依赖与配置

### 4.1 backend/pyproject.toml（实际）

已加：`langchain>=0.2.5`、`langchain-core>=0.2.8`、`langchain-openai>=0.1.14`、`langgraph>=0.1.5`（uv.lock 锁定 **0.1.5**）。（`mcp>=0.9.1` 曾为 vision 桩引入，2026-10-13 随桩拆除；真接外部 MCP 时按当时版本重加）

**未加**（初版设计列了但没装）：`langgraph-checkpoint-postgres`、`pgvector`、`prometheus-client`、`langfuse`、`python-frontmatter`。`sentence-transformers` 保持不装（设计即"按需 lazy"）。

### 4.2 AgentSettings（`agent/config.py`，实际字段与默认值）

| 字段 | 默认值 | 备注 |
|---|---|---|
| `llm_api_url` | `https://api.deepseek.com/v1` | DeepSeek；本地 Qwen vLLM（10.6.88.13:8003）已退役 |
| `model_name` | `deepseek-flash` | |
| `llm_request_timeout` | 120 | |
| `embed_api_url` | `http://10.6.88.13:8001/v1/embeddings` | **未使用** |
| `cv_server` | `http://127.0.0.1:8200` | 休眠旋钮：仅 `OCR_BACKEND=cv` 时使用（默认 vllm 不经过；2026-10-13 由 10.6.88.52 改为本机占位，旧 AIDI 盒均已不可达） |
| `cv_timeout` | 60 | |
| `vlm_server` / `vlm_model` / `vlm_timeout` | `https://api.deepseek.com/v1` / `deepseek-flash` / 120 | VLM 同走 DeepSeek，带 Bearer（复用 llm_api_key）；vlm_server 语义 = 含 /v1 的 base URL |
| `memory_db_path` | `data/memory/ledger_memory.sqlite3` | PersistentMemory 用，当前死代码 |
| `habit_lookback_days` | 90 | 生效 |
| `habit_cache_ttl_sec` | 300 | **未使用** |
| `pending_interrupt_ttl_min` | 10 | **未使用** |
| `enable_langfuse` + langfuse keys/host | False / 空 | 仅配置位 |

`.env` 解析：`env_file=".env"`、`extra="ignore"`、无前缀。`.env.example` **未同步** agent 变量（仍只有 DATABASE_URL / BASE_CURRENCY / SIGNAL_API_URL / SIGNAL_PHONE_NUMBER / LOG_LEVEL）。

---

## 5. Graph 拓扑（实际）

### 5.1 主拓扑（`graphs/ledger_graph.py:1007-1038`）

```
entry → intent_classifier
            │ route_by_intent
            ├─ record_transaction      → record_transaction_node → END
            ├─ query_transactions      → query_transactions_node → END
            ├─ report_summary          → report_summary_node → END
            ├─ report_period           → report_period_node → END
            ├─ budget_set/advice/status→ budget_node → END
            ├─ update_or_delete_transaction → update_or_delete_node → END
            ├─ parse_receipt           → parse_receipt_node → END
            ├─ create_ledger           → create_ledger_node → END
            ├─ update_account          → update_account_node → END
            └─ 其余（create_account / adjust_balance / manage_categories /
               add_currency / exchange_rate_query / switch_ledger / help / 兜底）
                                       → tool_node → END
```

- 所有 handler 直达 `END`；**没有** `load_memory` / `detect_pending_interrupt` / `ledger_bootstrap` / `critic` / `save_memory` / `budget_check` 等节点
- `graph.compile()` **不挂 checkpointer**（`ledger_graph.py:1038`）
- 没有 tool-calling loop：handler 直接 `@tool.invoke({...})`（如 381、484、542 行）

### 5.2 节点清单（11 个）

| 节点 | 职责 |
|---|---|
| `intent_classifier` | 入口；LLM 意图识别（§6） |
| `record_transaction_node` | 缺字段 HITL + 落库；币种不匹配 / 跨币转账双侧两状态机抽在 `_currency_mismatch_flow` / `_transfer_sides_flow` |
| `query_transactions_node` | 调 `query_transactions` tool，格式化列表 |
| `report_summary_node` | today/week/month/year 汇总 |
| `report_period_node` | 月度/年度/自定义时段报告 |
| `budget_node` | budget_set / budget_advice / budget_status |
| `update_or_delete_node` | 更新/删除交易 |
| `parse_receipt_node` | OCR →（可选）VLM → LLM 字段提取 → 缺字段反问/落库（`559-730`） |
| `create_ledger_node` | 建账本 + 种子默认分类 + 激活（`733-828`） |
| `update_account_node` | 改账户属性（货币/名称/类型） |
| `tool_node` | 兜底：把意图映射为对应工具调用 |

### 5.3 HITL：手写状态机（核心机制）

1. 节点需要更多信息时，在返回 dict 里写 `pending_interrupt_reason`（**人类可读字符串**，不是结构化 payload）
2. runtime 发现该 key → 把 pending 存入 `self._pending[str(user_id)]`（`runtime.py:26`），并把该字符串作为 `reply`
3. 同一用户下一条消息进来 → `pending = self._pending.pop(uid, None)`（`runtime.py:97`，**无条件消费**）→ 把保存的 state 改 `text` 后**整图重跑**（`runtime.py:100-108`）
4. 因为整图重跑，`intent_classifier` 会对用户回答**重新分类**；SessionMemory 最近 20 条历史在 state 里，依赖上下文的回答通常仍能路由回原意图

**已知限制**：

- ❌ 无 TTL（`pending_interrupt_ttl_min` 未使用）
- ❌ 无持久化（进程重启 pending 丢失）
- ❌ 无"回答 vs 新意图"判别（任何下一条消息都被当作 resume）
- ❌ `state.interrupt_payload` 字段从未写入；payload 不是结构化 dict

**支持的子流**：

| 场景 | 触发 | 行为 |
|---|---|---|
| 缺金额 | `record_transaction` 无 amount | 问"这笔的金额是多少？" |
| 缺账户 | 有金额无 account | 问"用哪个账户付款？" |
| 货币不匹配 | `currency_mismatch=true` 且币种 ≠ 账本币 | 三选项（见 §5.4） |
| 小票缺字段 | `parse_receipt` 提取后缺金额/账户 | 一次性反问 |
| 建账本缺参数 | `create_ledger` 缺名称/货币非法 | 再问；`asked_count > 3` 安全阀 |
| 无账本 | 用户无任何 ledger | runtime 软提示 + `create_ledger` 意图（非 graph 节点） |

### 5.4 货币不匹配子流（实现于 `_currency_mismatch_flow`）

触发：`currency != ledger_currency`（客观比较，不信任 classifier 标志）。resume 轮按 `user_choice` 分支（**不是** asked 奇偶——runtime 存 pending 时会把 asked_count +1），`asked_count` 只区分首问菜单：

- `asked_count == 0`：发四选项
  ```
  当前账本是 {ledger_currency}，你输入了 {currency}。是要：
  ① 保留 {currency} 记账（给汇率）
  ② 我去查实时汇率给你确认
  ③ 切到其他账本
  ④ 直接告诉我折合多少 {ledger_currency}
  ```
- resume 轮（菜单答案轮无 `user_choice`，其余按 `user_choice` 分支）：
  - 答案 ① → 问“请输入 X→Y 的汇率”，置 `user_choice=user_rate`
  - 答案 ② → `get_rate`（回溯记录按交易日取）→ 显示“按 {rate} 入账，确认？(yes/no)”，置 `user_choice=agent_rate`
  - 答案 ③ → 列出账本问切到哪本，置 `user_choice=switch_ledger`
  - 答案 ④ → 问“这笔 {amount} {currency} 折合多少 {ledger_currency}？”，置 `user_choice=user_base`；原金额/币种 stash 到 `orig_amount`/`orig_currency`（裸数字答案会被 extractor 的 resume 合并改写 amount/currency，节点顶恢复——同 transfer 侧的 `side_amount` 模式）
  - `user_rate`：解析用户数字（无效重问）；写 `exchange_rate` + `foreign_currency` + `foreign_currency_rate`
  - `user_base`：解析用户数字（容错千分位/币种后缀，无效重问并重新 stash）；写 `user_base_amount`
  - `agent_rate`：确认 yes 落库 / no 取消；`switch_ledger`：找到账本则切活跃账本并落库到新账本，找不到重问
  - 未识别答案且无 `exchange_rate` → 重发菜单（绝不静默落库）

落库时 `base_amount = original_amount × rate`，`base_currency = ledger_currency`，`original_amount/currency` 保持用户原值。`user_base_amount` 存在时例外：`base_amount = 用户输入值`（原样入库，不经过乘法），`exchange_rate = user_base / original_amount` 派生（列 6dp），不查汇率。

### 5.5 未实现的节点 / 子流

- ✅ 账户跨币转账双侧子流（`_transfer_sides_flow`：单金额先问是支出还是到账、再追问另一侧，不自动折算；转出币必须等于转出账户币）
- ❌ `detect_pending_interrupt` LLM 判别、`clarify_interrupt` 节点、`critic`、`save_memory`、`budget_check`（超额附警）、`recurring_detector`、`anomaly_check`

---

## 6. 意图识别（`intent_classifier_node:189-226`）

### 6.1 输入与上下文

- system prompt（`INTENT_PROMPT:154-186`）注入：账本名/货币、最近 6 条对话历史、**实时查询的已知实体块**（`_build_entity_context:81-125`：用户名下账户 + 账本列表）
- user message = `state["text"]`
- `get_text_llm(temperature=0.0)` 单次调用，自由文本 JSON 经 `_safe_json`（`20-37`）容错解析（支持 ```json 代码块 / 裸 JSON 抽取）

### 6.2 输出 JSON

```json
{"intent": "<意图>", "confidence": 0.0, "data": {...}, "detected_currency": "CNY|null", "currency_mismatch": false}
```

- 代码阈值：`confidence < 0.4` → 强制 `help` + 兜底话术（prompt 里写的是 0.5，**文案与代码不一致**）；附件改写在门之前——`file_path` 在场先定性改写为 `parse_statement` 再过门（文件本身即决定性证据，附言只是账户提示，模型自评 0.3 或输出不可解析都拦不住）；`image_path` 在场时记账类意图先改写为 `parse_receipt` 再过门，明确的其他意图（查询/分析等）低置信仍落 `help`（防 OCR 意外入账）。门豁免按意图键生效：无附件但模型低置信直选 `parse_statement`/`parse_receipt` 的也放行，由对应节点自行索要文件/图片
- `data` 预填充给下游 handler；`detected_currency` / `currency_mismatch` 驱动货币子流

### 6.3 意图清单（18 个）

| 意图 | 处理节点 |
|---|---|
| `record_transaction` | record_transaction_node |
| `query_transactions` | query_transactions_node |
| `report_summary` | report_summary_node |
| `report_period` | report_period_node |
| `budget_set` / `budget_advice` / `budget_status` | budget_node |
| `update_or_delete_transaction` | update_or_delete_node |
| `parse_receipt` | parse_receipt_node |
| `create_ledger` | create_ledger_node |
| `update_account` | update_account_node |
| `create_account` / `adjust_balance` / `manage_categories` / `add_currency` / `exchange_rate_query` / `switch_ledger` / `help` | tool_node |

**相对初版设计的差异**：`budget_alert` → `budget_status`；新增 `create_ledger` / `adjust_balance` / `update_account`；`manage_categories` 支持 `create|list|update`（改类型/改名；无 delete 意图）；无 `needs_image` / `transfer_currency_concern` 字段；"needs_image → parse_receipt 强制重判"规则不存在（图片只在 `parse_receipt_node` 内处理）。

---

## 7. 工具清单（实际 32 个 native @tool）

### 7.1 Native tools

全部 `@tool` 装饰、返回 JSON 字符串、直接拿 `SessionLocal()` 操作 DB（不经 routers；仅汇率走 `services/exchange_rate`）。调用方式：handler 里 `tool.invoke({...})`，**不暴露 schema 给 LLM**。

| 文件 | 工具（精确名） | 关键参数 / 备注 |
|---|---|---|
| `transactions_tools.py` | `record_transaction` | `tx_type, ledger_id, account_id, original_amount, currency, category_id?, to_account_id?, exchange_rate?, title?, description?, merchant?, notes?, foreign_currency?, foreign_currency_rate?`；账户归属经 `ledger.owner_id` 校验；base 用本地 `_compute_base` |
| | `query_transactions` | `ledger_id?, account_id?, category_id?, currency?, tx_type?, from_date?, to_date?, limit=20`（≤50）；**无 user 过滤** |
| | `update_transaction` | `tx_id + 字段补丁`；**无 user/ledger 校验** |
| | `delete_transaction` | `tx_id`；**无 user/ledger 校验** |
| `ledgers_tools.py` | `list_ledgers_tool` / `switch_ledger_tool` / `update_ledger_tool` / `delete_ledger_tool` | 均显式收 `user_id`；switch 校验归属（create_ledger_tool / get_active_ledger_tool 已删：建账走 nodes/ledgers 内联，active 查询零引用） |
| `accounts_tools.py` | `create_account_tool` / `list_accounts_tool` / `adjust_account_balance_tool` | 账户类型同义词归一（card→credit_card 等）；adjust 写 `balance_adjustments` 审计行 |
| `categories_tools.py` | `create_category_tool` / `list_categories_tool` / `update_category_tool` | per-user；user_id 缺失时报错拒绝（fail-closed，delete_category_tool 零引用已删） |
| `currencies_tools.py` | `add_currency_tool` / `historical_exchange_rate_tool` | 汇率工具包 `services.exchange_rate.get_rate`（frankfurter + TTLCache 3600s；list_currencies / get_exchange_rate 零引用已删） |
| `budget_tools.py` | `set_budget_tool` / `get_budget_status_tool` / `recommend_category_split_tool` | 均显式 `user_id, ledger_id`；recommend 按 90 天消费占比拆分（get_budget_tool 委托壳零引用已删） |
| `habit_tools.py` | `get_habit_profile_tool` | `user_id, ledger_id, category_id?`；惰性 SQL 聚合 90 天；**无 TTL 缓存** |
| `vision_tools.py` | `ocr_image_tool` / `vlm_understand_image_tool` | HTTP → `cv_server/ocr`（fallback `/v1/ocr`）/ `vlm_server/v1/chat/completions`（data-URL） |

### 7.2 ToolRegistry（`tool_registry.py`，2026-10-13 重写）

- 冻结的 MCP 扩展点（28→24 行空壳）：`initialize()` no-op、`get_tools()` 返回空拷贝；runtime 启动时实例化保温
- NATIVE_TOOLS 清单、skills/mcp 加载分支、mode 簿记均已拆除（从未工作过：skill 加载指向不存在的模块，桩恒返回空，get_tools 零调用方）
- 实际生效工具集 = analyst 直绑的只读分析集（`nodes/analyst.py`）+ handler 节点直调的 native 工具

### 7.3 未实现的工具 / 通道

- ❌ `tools/exchange_rate_tool.py`（功能在 `currencies_tools.py`）
- ❌ `tools/memory_tools.py`（corrections / merchant mapping / clarification / reminders / savings / anomalies 全部不存在）
- ❌ MCP：`mcp_servers/` 与 `mcp_clients/` 均已拆除（2026-10-13；后者是恒空桩）；真接外部 MCP 时在 `ToolRegistry.initialize()` 写真 loader
- ❌ skills：`skills/` 目录已拆除（2026-10-13）；将来可能引入、形态未定，定形前不预写代码

---

## 8. Memory（实际）

| 组件 | 实现 | 状态 |
|---|---|---|
| `SessionMemory(max_turns=20)` | 进程内 list：`add_message` / `get_messages` / `set_image` / `set_last_result` | ✅ runtime 使用 |
| `MemoryManager` | 组合 Session + Persistent；`add_user_message` / `add_assistant_message` / `get_conversation_history` / `set_current_image` | ✅ 部分使用 |
| `PersistentMemory` | **SQLite 文件** `data/memory/ledger_memory.sqlite3`，表 `tasks(task_id, session_id, user_id, intent, question, reply, serialized_state, created_at)` | ❌ 死代码：`save_graph_result()` / `build_memory_context()` 从未被调用（且 `build_memory_context` 的"关键词检索"是伪实现，直接忽略关键词） |
| `chat_messages`（PG） | runtime `_persist_chat()` 写 user/assistant 消息，`session_id="user:{user_id}"`，assistant 行带 intent | ✅ 生效（REST `/agent/history` 读它） |
| pending interrupt | runtime `_pending: dict[str, dict]` 进程内 | ✅（限制见 §5.3） |

- `MemoryManager` 按 `"user:{user_id}"` 缓存在 runtime 的 dict 里
- ❌ 无 pgvector / `vector_memory.py` / `summarizer.py` / `conversation_summaries`；`embed_api_url` 无调用方
- ❌ 无 LangGraph checkpointer / `thread_id`（`session_id` 只用于记忆与 chat 行）

---

## 9. 入口流水

### 9.1 Signal（`routers/signal_webhook.py`）

```
POST /api/v1/webhook/signal
  → 解析 envelope.source / envelope.dataMessage.message（空文本直接 ignored）
  → 若 agent_runtime.app 已初始化：agent_runtime.chat(text, sender) → _send_signal_reply()
     返回 {"via": "agent_graph"}
  → agent 异常 / 未初始化：fallback 到 legacy classify_message + switch
     返回 legacy 结果
```

- `_send_signal_reply`（`46-62`）：POST `{SIGNAL_API_URL}/v2/send`，需 `SIGNAL_PHONE_NUMBER`，未配置则跳过
- ❌ **附件完全未处理**（无 `attachments` 解析 / 下载），因此 `parse_receipt` 经 Signal 不可达
- ⚠️ legacy fallback 的 `_handle_record_transaction` 建 `Transaction` 时**不写 `ledger_id`**（PG 上违反 NOT NULL）→ fallback 记账路径实际不可用

### 9.2 REST（`routers/agent.py`，前缀 `/api/v1`）

| 端点 | 请求 | 响应 |
|---|---|---|
| `POST /agent/chat` | `{text, user_id?, sender?, image_path?}` | `{reply, intent?, confidence?, ledger_id?, needs_ledger?}` |
| `GET /agent/history?user_id&limit` | `limit` 1..200 | `[{id, role, content, intent?, created_at}]`（oldest-first） |
| `GET /agent/health` | — | `{status: not_initialized|ok, sessions}` |

- ❌ 无 `POST /agent/chat/resume`、`GET /agent/interrupts/{user_id}`：resume 隐式（同一 chat 端点 + pending 机制）
- `ChatResponse.needs_ledger` 恒为 `False`（runtime 不产出）；runtime 返回的 `pending` 字段被响应模型丢弃
- 图片先走 `POST /api/v1/upload/` 拿到路径，再作为 `image_path` 传入

### 9.3 Runtime（`agent/runtime.py`）

- 类 `LedgerGraphRuntime`，单例 `agent_runtime`
- `initialize()`：`ToolRegistry().initialize()` + `build_ledger_graph()`（lifespan 调用，失败仅告警）
- `chat(text, sender=None, user_id=None, image_path=None) -> dict`：
  1. 按 `sender` phone upsert `User`（无 sender 时 fallback `user_id=1`）
  2. 读 `users.last_ledger_id`；无任何 ledger → 软提示 + pending（`149-195`）
  3. 有 ledger 但无 `last_ledger_id` → 自动选第一个并激活（`198-211`）
  4. 取/建 `MemoryManager`，写 `chat_messages`（user 行）
  5. pending 命中 → resume；否则构造 `initial_state`
  6. `await app.ainvoke(state)`；有 `pending_interrupt_reason` → 存 pending + 用该文本回复；否则回复 + 记 assistant 消息
  7. 返回 `{reply, intent, confidence, pending, ledger_id}`
- **runtime 不负责发 Signal**（由 webhook 发）

---

## 10. 前端（现状速览，非本轮 backend 核对重点）

- Vite + React 18 + TS + Tailwind 3 + React Router + TanStack Query 已落地；路由含 `/chat`（`frontend/src/routes/chat.tsx` 近期有改动）
- ⚠️ `frontend/vite.config.ts` 的 `/api` 代理指向 `http://localhost:8008`（初版设计写 :8000）
- ⚠️ `docker-compose.yml` 中 nginx 服务段被注释；`nginx.conf` 存在（listen 80，`/api/` → backend:8000）
- ⚠️ `frontend/Dockerfile` / `requirements.txt` 仍是 Streamlit 遗留（python:3.11-slim + streamlit CMD）

---

## 11. 部署（现状速览）

- backend：Dockerfile `uv sync --frozen` 不变
- 前端生产托管方案（nginx 容器）**未在 compose 启用**（注释状态）
- dev：Vite :5173 + proxy（当前指向 :8008）

---

## 12. 可观测性（实际）

- ✅ structlog：`core/logging.py` + runtime / routers 结构化日志
- ❌ Langfuse：只有 `enable_langfuse` 等配置位，无 client / handler
- ❌ Prometheus：无依赖、无 metrics 模块、无 `/metrics` 路由

---

## 13. 测试（实际）

`backend/tests/` 扁平结构（无 `tests/agent/`），8 个文件、约 89 个测试函数：

| 文件 | 数量 | 覆盖 |
|---|---|---|
| `test_accounts.py` | 14 | 账户 CRUD / 重复 409 / 脏货币容错 / `_normalize_currency` / adjust tool / `route_by_intent(adjust_balance)` |
| `test_agent.py` | 9 | 图构建、低置信度 help、缺金额 pending；**6 个 `@require_llm`（默认 skip，需 `RUN_LLM_TESTS`）** |
| `test_budgets.py` | 9 | 列表/upsert/period 校验/归属 404/删除 |
| `test_categories.py` | 10 | per-user CRUD |
| `test_chat_history.py` | 3 | `/agent/history` 排序/limit/空；runtime 持久化（fake LLM） |
| `test_currency.py` | 20 | `get_rate`（mock httpx）/ 手动与自动汇率 / 503 / signal_parser |
| `test_transactions.py` | 10 | CRUD / transfer 校验 / 同币种 exchange_rate=NULL / 过滤 / summary |
| `test_update_account.py` | 14 | 实体解析、update_account_node、create_ledger→create_account→update_account E2E（顺序 fake LLM）、用户隔离、ledger 种子 |

- LLM 一律 mock：monkeypatch `app.agent.graphs.ledger_graph.get_text_llm`
- **未覆盖**：货币不匹配三选项、HITL resume 全链路、parse_receipt、跨币转账、item_lines 校验、memory summarizer
- conftest：SQLite in-memory + `get_db` override；seed 测试用户/ledger；pgvector 跳过策略目前无对象可跳

---

## 14. 跨模块约束与注意事项（更新）

### 14.1 `_compute_base_amount` 仍在 `routers/transactions.py`

- 位置未动（`20-47`），`signal_webhook.py:32` 仍直接 import；**禁止搬迁/重命名**
- 签名仍为 `(original_amount, currency, manual_rate, base_currency)`（第 4 参未改名 `ledger_currency`）
- ⚠️ agent 的 record 节点**没有复用它**，而是自带 `_compute_base(amount, currency, ledger_currency, manual_rate)`（`transactions_tools.py:25-35`，汇率查不到时静默按 1.0 折算）。两套逻辑并存，改动时需同时检查

### 14.2 新表三处登记（已落实）

`main.py:39-47`、`alembic/env.py:15-22`、`tests/conftest.py:39-46` 均登记 9 个模型（10 张表）。注意 `models/__init__.py` 只导了 7 个（缺 `balance_adjustment`、`chat_message`），新增模型时三处登记优先。

### 14.3 user_id 注入现状（与初版约定不同）

- 工具签名**不统一**带 `user_id`：交易类工具（record/query/update/delete）与 vision/currency 工具没有；`update_transaction` / `delete_transaction` 甚至**无 user/ledger 校验**
- 工具 schema 从未暴露给 LLM（无 `bind_tools`），不存在"LLM 编造 user_id"的路径；`user_id` 由 handler 从 state 显式传入
- 新增工具时：从 state 取 `user_id`/`ledger_id`，不要从 LLM `data` 里取

### 14.4 per-user categories（已落实）

`categories` 为 `(user_id, name)` 唯一；新用户首建 ledger 时种子默认分类（`ledger_graph.py:783-807`）。旧全局 seed 已废弃。

### 14.5 SQLite 测试策略

- `conftest.py` 在任何 app import 前把 `DATABASE_URL` 置 `sqlite:///:memory:`，替换 engine/SessionLocal；seed 函数在 sqlite 下跳过
- 当前无 pgvector 列，无向量路径可跳；未来加 embedding 时需恢复 `.vector` fallback 约定

### 14.6 前端代理与托管（已偏离设计）

Vite proxy 当前指向 :8008；nginx compose 段被注释。改端口时同步 `vite.config.ts`、`nginx.conf`、`docker-compose.yml`。

### 14.7 langgraph 0.1.5 约束

- 不可用 `interrupt()` / `Command(resume=...)`；HITL 必须沿用 `pending_interrupt_reason` 手写模式
- 图 `compile()` 无 checkpointer；如需持久化 HITL，要么升级 langgraph，要么继续在 runtime 层自管

---

## 15. 实施状态（原 S0–S7）

| 阶段 | 内容 | 状态 |
|---|---|---|
| S0 · DB/模型 | users/ledgers/transactions 扩展/per-user categories/迁移 | ✅ 基本完成；embedding ❌；budgets/budget_alerts 有模型但无 migration |
| S1 · REST 后端 | ledgers/users/agent routers、transactions/reports ledger 过滤 | ✅ 基本完成；部分接口无 user/ledger 校验（§17-5/6） |
| S2 · Agent 子包 | 图 + 意图 + record/query/report/budget/receipt/ledger + 货币子流 | ✅ 核心可用；❌ 跨币转账、critic、save_memory、budget_check、pgvector、MCP、skills |
| S3 · 前端骨架 | Vite + React + TS + Tailwind + router + query | ✅ |
| S4 · 前端页面 | Dashboard/Transactions/Reports/Accounts/Ledgers/Budgets/Chat | ✅（chat 有近期改动） |
| S5 · Docker/部署 | nginx 容器 + multi-stage build | 🟡 compose 注释；Dockerfile 遗留 Streamlit |
| S6 · 测试 | agent 子流测试 + 前端 smoke | 🟡 89 个后端测试；6 个 LLM 测试默认 skip；前端未见 vitest |
| S7 · AGENTS.md | 沉淀约定 | ✅ AGENTS.md 已更新（与本文可互相引用） |

---

## 16. backlog（未实现的设计 + 新增）

**Agent / HITL**

1. 升级 langgraph（≥0.2/0.3）→ 原生 `interrupt()` + `AsyncPostgresSaver`，替代手写 pending dict；`pending_interrupt_ttl_min` 生效
2. `detect_pending_interrupt`：LLM 判别"回答 vs 新意图"，避免无条件消费 pending
3. ~~账户跨货币转账子流~~ ✅ 已实现（`_transfer_sides_flow`：单金额先问哪侧再追问另一侧、不自动折算；`to_amount/to_currency` 快照）
4. `critic` / `save_memory` / `budget_check`（超额附警、anomaly、recurring、savings goals）
5. 结构化 interrupt payload（`interrupt_payload` 字段现为空置）

**记忆 / 检索**

6. pgvector：`transactions.embedding` + `vector_memory.py` + `get_embedder()`（vLLM `/v1/embeddings`，不可用降级本地）
7. `conversation_summaries` + `summarizer.py` 滚动压缩
8. 记忆扩展 10 表（§3.6）
9. 习惯画像 TTL 缓存（`habit_cache_ttl_sec` 生效）

**工具 / 集成**

10. ~~修复 `tool_registry` skill 加载~~（2026-10-13 已随桩拆除解决：registry 冻结为 MCP 扩展点）
11. MCP：真接外部 server 时在 `ToolRegistry.initialize()` 写真 loader（绑定面与 per-user 身份设计在那时定）
12. skills：4 个 builtin（receipt / transfer / budget_recommendation / monthly_report）
13. 附件管道：Signal 图片下载 → `image_path` → `parse_receipt`

**可观测性 / 工程**

14. Langfuse handler + Prometheus `/metrics`（依赖补装）
15. Alembic 补齐 users/ledgers/currencies/budgets/budget_alerts 迁移；消除 create_all 与 migration 的漂移
16. 前端 nginx 容器启用 + Dockerfile 更新；vite proxy 端口对齐
17. 补测试：货币子流、HITL resume、parse_receipt、item_lines、用户隔离回归

---

## 17. 已知问题与风险（核对时发现，建议按序处理）

1. **legacy Signal fallback 记账必坏**：`signal_webhook.py` fallback 建 `Transaction` 不写 `ledger_id`，PG 上违反 NOT NULL（`119-130`）
2. **HITL pending 无 TTL / 无持久化 / 无条件消费**：重启丢失；用户随口一句话会被当成 resume；`pending_interrupt_ttl_min` 形同虚设
3. ~~tool_registry skill 加载 import 不存在的模块，异常被裸 except 吞；get_tools() 无调用方~~（2026-10-13 已随桩拆除解决）
4. **`update_transaction` / `delete_transaction` 无 user/ledger 校验**（越权风险）；`query_transactions` 也无 user 过滤
5. **REST transactions/reports 用 `settings.BASE_CURRENCY`** 而非 `ledger.currency`（`transactions.py:58,79`）；reports 无 user 过滤；budgets DELETE 无归属校验
6. **AgentSettings 默认值与 AGENTS.md 不一致**：LLM 8003 vs 8002；CV 地址已于 2026-10-13 统一为本机占位（cv_server 休眠，仅 OCR_BACKEND=cv 使用）；`.env.example` 未同步 agent 变量
7. **死配置 / 死代码**：`embed_api_url`、`habit_cache_ttl_sec`、`pending_interrupt_ttl_min`、`PersistentMemory`（save_graph_result/build_memory_context）、`state.interrupt_payload`（`tool_execution_mode`/`enable_md_skills` 等已于 2026-10-13 随僵尸链拆除）
8. **调试残留**：`ledger_graph.py:191` 的 `print('state conversation_history:', ...)`
9. **置信度阈值文案不一致**：prompt 写 `< 0.5`，代码判 `< 0.4`
10. **`DATABASE_SCHEMA.md` 已滞后**：称 6 张表（实际 10），缺 budgets/budget_alerts/balance_adjustments/chat_messages/accounts.user_id，且仍写 categories 全局默认
11. **Alembic 与模型漂移**：users/ledgers/currencies/budgets/budget_alerts 无迁移；对全新库 autogenerate 会重复建表
12. **`ChatResponse.needs_ledger` 恒 False、runtime `pending` 被丢弃**：前端无法感知 HITL 状态

---

## 18. v2 backlog（初版保留）

- ReceiptTemplate 自动学习小票布局
- 多语言 OCR 后处理
- LangGraph Studio / 时间旅行调试可视化
- AIDI 风格 DynamicRouter 并行调度
- 跨账本汇总报告（多账本总资产视图）
- Signal 群组记账
- 移动端 PWA
