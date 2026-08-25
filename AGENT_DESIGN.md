# LedgerMind Agent 重塑设计

> 本文档沉淀 LedgerMind 从「单文件 LLM 意图分类」到「基于 LangGraph 的多模态记账助手 Agent」的完整设计，以及配套的账本（Ledger）模型与 React + TypeScript 前端重构方案。
>
> 参考实现：`~/gitlocal/AIDI`（vision 多 Agent 平台）。沿用其 LangGraph + DynamicRouter + 四层 MemoryManager + ToolRegistry 的 hybrid 模式，按记账领域裁剪与扩展。

---

## 0. 决策总览

| # | 决策点 | 选择 |
|---|------|------|
| 1 | Agent 框架 | LangGraph StateGraph + LangChain（沿用 AIDI） |
| 2 | 多用户 | 新增 `users` 表，Signal sender → user_id 外键，多租户隔离 |
| 3 | 视觉能力 | 复用 AIDI CV server (:8200 PaddleOCR) + VLM server (:8002 Qwen3-VL)；agent 自行决定只 OCR 或加 VLM |
| 4 | 反问机制 | LangGraph `interrupt` + per-user pending thread，checkpointer 持久化 |
| 5 | 记忆后端 | PostgreSQL 结构化 + pgvector 语义检索 |
| 6 | Agent 入口 | Signal webhook + 新 REST `/api/v1/agent/chat` 双入口；退役 `classify_message` + switch |
| 7 | Embedder | 优先 `LLM_API_URL/v1/embeddings`，不可用时降级本地 sentence-transformers |
| 8 | 意图（14 主 + 3 子流） | record_transaction / parse_receipt / create_account / manage_categories / query_transactions / report_summary / report_period / exchange_rate_query / budget_set / budget_advice / budget_alert / add_currency / update_or_delete_transaction / help；子流：货币不匹配反问（§3.4）、账户跨货币转账汇率确认（§3.5）、`switch_ledger` |
| 9 | 工具分层 | Native @tool（domain）+ MCP（vision）+ Skill（composite），hybrid 模式 |
| 10 | 预算 | 总额 + 每类额度；超额在记账回复里主动附警（节点内查 budget + habit） |
| 11 | 可观测性 | structlog 内嵌；Langfuse + Prometheus 走 `ENABLE_LANGFUSE` env 开关 |
| 12 | 习惯画像 | 惰性 SQL 聚合过去 90 天 + TTLCache 5 分钟 |
| 13 | v1 记忆扩展（全做） | RecurringTransaction / MerchantCategory / ClarificationHistory / ConversationSummary / BudgetVarianceHistory / UserCorrections / ReminderMemory / GoalTracking / AnomalyMemory / ReceiptTemplate |
| 14 | 账本与账户 | **独立**。账户跨账本可用，账本仅有 owner + 默认货币 |
| 15 | 货币处理 | 记录真实货币（原值）+ 汇率（用户给或 agent 查），统计时按汇率折算到账本货币 |
| 16 | 前端起点 | **Vite + React + TS + React Router + TanStack Query + shadcn/ui + Tailwind** |
| 17 | 老数据 | **全清**（迁移脚本 DROP 旧表重建） |
| 18 | 新用户首见 | 检测无 ledger → `interrupt` 反问「账本名称 + 货币」 |
| 19a | transactions 详描字段 | **新增 `title` / `description` / `merchant` / `item_lines(JSONB)`**，`notes` 原意保留 |
| 19b | text 记账反问策略 | 不主动问 `title`；OCR 自动填，OCR 不清晰时一次性反问确认 |
| 19c | item_lines 行级分类 | **`ItemLine` 加 `category?`**（如一张超市小票里混杂饮食+日用，行级各自分类，行级金额按 `category` 在月报里归并） |
| 19d | 跨货币记账（currency mismatch） | **不换算存储**。用户付的货币跟账本货币不同时：直接用用户输入的货币记录，**新增两个 nullable 字段 `foreign_currency` + `foreign_currency_rate`** 记录跨货币事实（货币与账本一致时为 NULL）。rate 由 agent 反问用户选「自己输入」还是「agent 去查实时汇率后给用户确认」 |
| 19e | 账户跨货币转账（非"跨账本"） | transfer 是**两个账户之间**的跨货币行为，与账本货币无关。账本货币仅作为该笔 transfer 在该账本里的统计折算口径 |
| 20 | categories 归属 | **per-user**（每个用户自己管分类，新用户首建 ledger 时种子一份默认） |
| 21 | ledger.name 改名 | **允许**；currency 绝不可改 |
| 22 | 前端托管 | **nginx 独立 :8501 + Proxypass `/api`→backend :8000** |
| 23 | 前端 dev 跨域 | **Vite `server.proxy` `/api`→:8000**，零 CORS 配置 |

---

## 1. 为什么这么做

### 1.1 为什么用 LangGraph + LangChain

`backend/app/services/llm_agent.py` 当前只有 121 行的 `classify_message(text, llm_api_url)` —— 一次 httpx 直调本地 LLM，让 LLM 把消息压成 `{intent, data}` JSON。signal_webhook.py 拿这个 dict 走 switch 路由到几个 handler。这套管道对「记账、查询、添加货币」这类没有上下文、没有多轮反问、没有工具调用的简单意图够用。

但用户的实际需求远远超出：

- **图片记账** —— 收到小票图片，要调 OCR tool、读字段、提总价/明细/付款方式/日期/账单类型
- **反问机制** —— 缺关键字段时反问用户，下条消息续答。Signal 异步，没有同步请求/响应
- **意图识别** —— 比单纯 switch 复杂得多：跨币种转账要走实时汇率确认的子流；currency 与账本不一致时要明确询问
- **习惯学习** —— 总结用户记账习惯，给推荐（八达通例）
- **预算规划** —— 设总额、按习惯建议每类额度、超额提醒
- **工具/技能/MCP 调用** —— 查汇率、查 OCR、查 VLM、查数据库都是 tool

这些都是**有状态的图**。手写状态机要自己实现 checkpointer / interrupt 恢复 / tool-calling 循环 / 并行节点，工作量大且容易踩坑。LangGraph 提供了 `StateGraph + interrupt + Command(resume=...) + AsyncPostgresSaver` 这些免费的持久化与 HITL 能力，生态成熟，AIDI 已经趟过一遍。复用其形态成本最低。

### 1.2 为什么是 PostgreSQL + pgvector

LedgerMind 已用 PostgreSQL。用户明确要「查找某个消费的价格或日期之类的信息，要能从数据库中搜到」，纯关键词 LIKE 不够（"那次买电子产品的"、"咖啡 30 多块的"），需要语义检索。pgvector 与现有 PG 同库、零额外服务、事务一致性最高。

embedding 优先走 vLLM 的 `/v1/embeddings` 是为了不在 backend docker 镜像里塞 torch + sentence-transformers（Jetson ARM64 上 torch wheel 麻烦、镜像重）；接不通时降级本地 sentence-transformers 兜底。

### 1.3 为什么账本与账户独立

用户原话：「账户和账本是独立的，账本里可以使用所有账户，一个账本会有一个默认的货币」。

这意味着：
- 账户是跨账本的资产实体，天然在每个账本里都能用
- 账本只承载「作用域 + 统一货币」两件事
- "账户间转账不涉及账本" 自然成立 —— transfer 不需要 ledger 范围概念

`base_amount` 含义从「全局 BASE_CURRENCY 等值」迁移为「账本默认货币等值」，原 schema 的 `base_currency` 字段保留，仅取值源从 settings 变成 `ledger.currency`。

### 1.4 为什么详描字段拆四列

当前 `transactions` 表只有一个 `notes Text`，用户想表达「饮食｜午餐｜公司食堂｜大家乐餐厅」这种层级只能塞一列。这导致：

- agent 反问时缺抓手（不知道缺哪个粒度）
- 习惯画像无法按子项聚合（"你午餐均费 45，晚餐均费 80" 这类洞察出不来）
- 商家→分类学习没数据源
- 月报的商品分解无法做

拆成 `title`（120 字以内摘要）/ `description`（长描述）/ `merchant`（商家名）/ `item_lines`（JSONB 明细行），四层语义不重叠，agent 拿到结构化抓手。`item_lines` 是 OCR 拆出来后直接落 JSONB，前端展开成可读行。

### 1.5 为什么前端换 Vite + React

现有前端是 4 个 Streamlit 文件，本质是脚本，组件无复用、状态模型不健全、没法做聊天流式、没法做账本切换这类跨页状态。记账场景对 chat UI、表单校验、实时图表都有明确需求，Streamlit 顶不上去。

Vite + React + TS 是生态最广、Jetson 最低负担的 SPA 栈：dev :5173 一行 `server.proxy` 接后端，prod build 出静态文件由 nginx :8501 托管 + `/api` Proxypass 到 backend :8000。即便不上 Next SSR 也能覆盖全部记账场景，部署最省。

---

## 2. 后端目录结构

在 `backend/app/` 下新增 `agent/` 子包（与 AIDI 的 `app/agents` / `app/graphs` / `app/memory` / `app/tools` / `app/skills` / `app/mcp_servers` / `app/mcp_clients` / `app/observability` 同构，按记账领域裁剪）：

```
backend/app/agent/
├── __init__.py                     # 导出 build_ledger_graph, LedgerRuntime
├── runtime.py                      # LedgerGraphRuntime (≈AIDI PersistentGraphRuntime)
├── config.py                       # AgentSettings (Pydantic), 读 .env
├── local_models.py                 # get_text_llm(), get_embedder() (HTTP 优先)
├── state.py                        # LedgerGraphState TypedDict
├── graphs/
│   ├── ledger_graph.py             # build_ledger_graph(): StateGraph 主拓扑
│   ├── intent_planner.py           # 意图识别节点 (LLM + JSON 结构化输出)
│   └── plan_schema.py              # IntentPlan Pydantic
├── nodes/                          # graph 节点 ≈ AIDI 的 agents/
│   ├── __init__.py
│   ├── load_memory.py              # 短期+长期记忆注入上下文
│   ├── intent_classifier.py        # 意图 + 置信度
│   ├── detect_pending_interrupt.py # 入口判 "续答 vs 新意图"
│   ├── ledger_bootstrap.py         # 无 ledger 时 interrupt 反问创建
│   ├── image_analysis.py           # OCR/VLM 调用 + 字段提取
│   ├── field_extraction.py         # 把 OCR/文本 LLM 输出收敛为结构化 tx
│   ├── missing_field_check.py      # 哪些必填没给？要不要反问？
│   ├── clarify_interrupt.py        # interrupt 节点，发出 Signal 提问
│   ├── record.py                   # 落库 + 同事务更新记忆
│   ├── cross_currency_account_transfer.py  # 账户跨货币 + 实时汇率确认子流
│   ├── currency_mismatch_clarify.py # tx 货币 ≠ 账本货币时三选项 interrupt
│   ├── ledger_switch.py            # switch_ledger 节点
│   ├── budget_check.py             # 记账后预算/异常/回看，附在回复尾
│   ├── query_handler.py            # query_transactions (SQL+pgvector)
│   ├── report_summary.py           # today/week/month/year
│   ├── report_period.py            # 月年度 + 分类占比 + 预算对齐
│   ├── exchange_rate.py            # 调 frankfurter tool
│   ├── budget_ops.py               # budget_set / budget_advice / budget_status
│   ├── recurring_detector.py       # 周期识别（惰性或记账时触发）
│   ├── critic.py                   # 终态审稿 (≈ AIDI)
│   └── save_memory.py              # conversation_summary 压缩、corrections 入库
├── tools/                          # Native @tool，进程内直接调 routers/services
│   ├── __init__.py
│   ├── tool_registry.py            # hybrid 模式聚合 (native + mcp + skills)
│   ├── ledgers_tools.py            # create/list/get_current/switch/update_last_ledger
│   ├── transactions_tools.py       # record / update / delete / query / semantic_search
│   ├── accounts_tools.py           # create_account / list_accounts
│   ├── categories_tools.py         # CRUD (per-user)
│   ├── currencies_tools.py         # add / list
│   ├── budget_tools.py             # set / get / status / recommend_split
│   ├── exchange_rate_tool.py       # 包 exchange_rate.py
│   ├── habit_tools.py              # get_habit_profile (惰性聚合 + TTL)
│   └── memory_tools.py             # habit/recurring/clarification/corrections 的 CRUD
├── skills/                         # BaseSkill 复合工作流
│   ├── __init__.py
│   ├── base.py                     # ≈ AIDI BaseSkill
│   ├── registry.py
│   ├── builtin/
│   │   ├── record_from_receipt.py        # ocr→可选 vlm→字段提取→反问→落库
│   │   ├── cross_currency_account_transfer.py    # 自定义/实时汇率确认→双 leg 记账
│   │   ├── budget_recommendation.py      # 总额+习惯→每类建议
│   │   └── monthly_report.py             # 月报+分类占比+预算偏差+异常
│   └── md_skills/                  # 可扩展 SKILL.md (留空)
├── mcp_servers/
│   └── vision_bridge_mcp_server.py # FastMCP: ocr_image / vlm_understand_image，HTTP 代理 AIDI
├── mcp_clients/
│   └── vision_mcp_client.py        # load_vision_mcp_tools()
├── memory/
│   ├── __init__.py
│   ├── memory_manager.py           # 统一 Manager
│   ├── session_memory.py           # 进程内 N 轮
│   ├── persistent_memory.py        # PG 表读写
│   ├── vector_memory.py            # pgvector 上下文检索
│   └── summarizer.py               # ConversationSummary 滚动压缩
└── observability/
    ├── langfuse_client.py          # get_langfuse_handler() gated by ENABLE_LANGFUSE
    └── metrics.py                  # Prometheus + record_intent/record_tool_call
```

新接口入口：`backend/app/routers/agent.py`；改造：`signal_webhook.py`、`main.py` lifespan、`alembic/env.py`、`tests/conftest.py`（新模型三处登记）。

---

## 3. 数据库 Schema

### 3.1 新表与改动清单

| 表 | 关键字段 | 用途 |
|---|---|---|
| `users` (新) | id, phone (uniq), name, base_currency, last_ledger_id (fk→ledgers.id), created_at | Signal sender 首见 upsert；last_ledger_id 是每用户的活跃账本锚点 |
| `ledgers` (新) | id, owner_id (fk→users.id), name, currency (immutable!), created_at；UNIQUE(owner_id, name) | 账本主体，currency 创建后不可改 |
| `transactions` (扩增) | **+ ledger_id (NOT NULL fk)**, **+ user_id (fk)**, **+ title (varchar 120)**, **+ description (Text)**, **+ merchant (varchar 120)**, **+ item_lines (JSONB)**, **+ foreign_currency (char(3) nullable)**, **+ foreign_currency_rate (Numeric(18,6) nullable)**, **+ embedding (vector(N))** | 主账目 + 语义检索 + 详描分层 + 跨货币事实 |
| `categories` (改 per-user) | **+ user_id (fk)**，UNIQUE(user_id, name) 替代原来的 UNIQUE(name) | 每个用户自己的分类集合 |
| `accounts` | 不变（保留 default_currency 仅作 agent 推断参考） | 跨账本全局 |
| `currencies` | 不变 | 全局 |
| `budgets` (新) | user_id, ledger_id, period(yyyymm), total_limit, per_category_limits JSONB, created_at | 总额+每类 |
| `budget_alerts` (新) | user_id, ledger_id, period, category, used_amount, limit_amount, alerted_at | 去重 24h 不重复提醒 |
| `recurring_transactions` (新) | user_id, ledger_id, pattern_key, category_id, expected_amount, cadence, last_seen_date, confidence | 周期检测 |
| `merchant_category` (新) | user_id, merchant (uniq), category_id, count, last_used | 商家→分类学习 |
| `clarification_history` (新) | user_id, intent, missing_fields JSONB, asked_count, last_asked_at | 反问驱动 |
| `conversation_summaries` (新) | user_id, period_start, period_end, summary_text, turn_count | 滚动压缩 |
| `budget_variance_history` (新) | user_id, ledger_id, period, category, planned, actual | 月度偏差趋势 |
| `user_corrections` (新) | user_id, intent, wrong_value JSONB, correct_value JSONB, embedding vector(N) | 错误学习检索 |
| `reminders` (新) | user_id, fire_at, message, status(pending/fired/snoozed) | 待办提醒 |
| `savings_goals` (新) | user_id, name, target_amount, deadline, current_amount | 储蓄目标 |
| `anomalies` (新) | user_id, ledger_id, transaction_id, reason, score, created_at | 异常检测留痕 |
| `receipt_templates` (新) | user_id, merchant, total_field_anchor, date_field_anchor, layout_hash | 小票模板 |
| `agent_checkpoints` (自动建) | 由 AsyncPostgresSaver 自动管理 | LangGraph interrupt 状态 |

### 3.2 详描字段语义

| 字段 | 类型 | 用途 | 例 |
|---|---|---|---|
| `notes` | Text nullable | 原意保留，用户自由备注 | "和同事一起" |
| `title` | varchar(120) nullable | **新增**：一行子项名 / 摘要 | "午餐" |
| `description` | Text nullable | **新增**：长描述（用户明确展开） | "公司食堂二楼，王师傅那家，点了红烧肉和豆腐" |
| `merchant` | varchar(120) nullable | **新增**：商家名 | "大家乐" |
| `item_lines` | JSONB nullable | **新增**：明细行（小票多商品场景） | `[{name:"红烧肉",qty:1,unit_price:38,total:38}, ...]` |

### 3.3 item_lines 规则

- pydantic 子模型：`ItemLine{name: str, qty?: Decimal, unit_price?: Decimal, total?: Decimal, category?: str}` —— **`category` 是行级分类**（如一张超市小票里混杂饮食+日用，每行单独标分类）。若 `category` 缺省则继承 tx 级 `category_id`
- SQLAlchemy 用 `JSON` 类型，SQLite 测试时透明降级为 TEXT
- 行级不存账本货币换算（避免冗余），账本货币折算只在 `transactions.base_amount` 一处做
- 月报"分类占比"按行级 `category` 优先、缺省回退 tx 级 `category_id` 做归并
- 落库前校验：单笔 `sum(item_lines.total)` 与 `original_amount` 差 > 0.01 时，agent 反问用户一次

### 3.4 跨货币字段语义（新增 19d）

`transactions` 新增两个 nullable 字段，明确跨货币记账事实：

| 字段 | 类型 | 取值规则 |
|---|---|---|
| `currency` (existing, NOT NULL) | char(3) | **始终是用户实际付的货币**（如用户付 100 人民币、账本是 HKD → `currency="CNY"`） |
| `original_amount` (existing, NOT NULL) | Numeric | **始终是用户输入的金额，单位是 `currency`** |
| `foreign_currency` (NEW, nullable) | char(3) | 当 `currency != ledger.currency` 时，等于 `currency` 值（如 `"CNY"`）；当 `currency == ledger.currency` 时 NULL。主要作用是**显式标记一条跨货币交易**，便于查询、反问、聚合 |
| `foreign_currency_rate` (NEW, nullable) | Numeric(18,6) | 当跨货币时，是 `foreign_currency → ledger.currency` 的汇率（用户输入或 agent 查实时汇率后由用户确认）；同币种时 NULL |
| `base_amount` (existing, NOT NULL) | Numeric | 账本货币等值。跨货币时 `= original_amount × foreign_currency_rate`；同币种时 `= original_amount` |
| `base_currency` (existing, NOT NULL) | char(3) | = `ledger.currency`（统计口径） |
| `exchange_rate` (existing, nullable) | Numeric(18,6) | 与 `foreign_currency_rate` 同值约定：跨货币时存 rate，同币种时 NULL（不再用 `1.000000` 占位） |

**关键语义**：**不在落库时把用户输入换算成账本货币**——`original_amount + currency` 永远保留用户的原始事实，账本货币等值仅作为 `base_amount` 字段供统计聚合用，是个派生值。这与原来"记账时即换算"的语义相反。

**反问路径**：用户消息里 LLM 提取出 `detected_currency`；router 判 `detected_currency != current_ledger.currency` 且非 transfer 类意图 → 触发 `currency_mismatch_clarify_interrupt`：

```
payload = {
  type: "currency_mismatch_clarify",
  detected_currency: "CNY",
  ledger_currency: "HKD",
  amount: 100,
  suggested_actions: [
    {"id": "stay_with_user_currency__user_rate",   "desc": "保留人民币记账，汇率你来给"},
    {"id": "stay_with_user_currency__agent_rate",  "desc": "保留人民币记账，agent 去查实时汇率后再让你确认"},
    {"id": "switch_ledger",                         "desc": "切换到其它账本"}
  ]
}
```

- 选 `stay_with_user_currency__user_rate` → 收用户给的 rate → 写入 `foreign_currency_rate` → 落库
- 选 `stay_with_user_currency__agent_rate` → `get_exchange_rate("CNY", "HKD")` → 同 slot 显示「按 7.85 入账，确认？」二轮 interrupt → 确认就写入 `foreign_currency_rate=7.85` → 落库
- 选 `switch_ledger` → 列该用户其它 ledger，问 → 切 `users.last_ledger_id` 后重新跑意图识别

**两条都"保留用户输入货币"，不把账抹成账本货币**——账本货币等值只发生在 `base_amount` 字段（统计派生）。

### 3.5 账户跨货币转账（不是"跨账本转账"，19e）

`transfer` 类型是**两账户之间**的转账，发生在两个账户各自 currency 不同时（HSBC 港币账户 → 招行人民币账户），与 `ledger.currency` **无关**。

参数空间：`from_account, to_account, amount?, currency?, target_currency?`。逻辑：

1. 两账户 `default_currency` 不同 → 触发本子流
2. 缺一边金额或需明确汇率 → interrupt：「你是给自定义汇率，还是我用实时汇率给你先看？」
3. 选实时 → 调 `get_exchange_rate` → 显示中间结果「按 7.85 入账，确认？」interrupt
4. 确认 → 落库：
   - transfer 仍写 `ledger_id`（记账口径要可统计），但 `currency / original_amount` 是源账户货币，`foreign_currency` 也写源账户货币
   - `foreign_currency_rate` 是源→目标账户货币的汇率（如港币→人民币 = 0.925，取决于约定）
   - 不强制账户 currency 与账本 currency 一致
   - 同事务写 `budget_variance_history`（如适用）

"账户间转账不涉及账本" 的语义体现在：transfer 的成交由两账户各自货币决定，账本货币无关；但 transfer 这笔交易**仍然挂在一个账本下**做统计，`base_amount` 用 `foreign_currency_rate` 折算到 `ledger.currency`。这两个语义不冲突。

### 3.4 默认分类 seed 改造

`_seed_defaults` 不再全局 seed；改为新用户首次创建 ledger 时，对该 user 批量 insert 一份默认分类（饮食/交通/购物/娱乐/住房/医疗/教育/旅行/工资/奖金/投资收益/转账）。

### 3.5 老数据处理

迁移脚本仅做：
```sql
DROP TABLE transactions, accounts, categories, currencies CASCADE;
-- 然后由 Base.metadata.create_all() + Alembic 一套建立新表
```
所有 seed 函数照旧（main.py lifespan 已有），但 `_seed_defaults` 改为先创建默认 ledger 再问账本。

### 3.6 Alembic

autogenerate 后手补 `CREATE EXTENSION IF NOT EXISTS vector;`；测试用 SQLite 跳过 pgvector 与向量索引（与 seed 同样策略）。

---

## 4. 依赖与配置

### 4.1 backend/pyproject.toml 增补（uv add 后务必重锁 uv.lock 并提交，Docker 用 --frozen）

```
langchain, langchain-core, langchain-openai, langgraph
langgraph-checkpoint-postgres   # AsyncPostgresSaver（与现有 PG 复用）
pgvector                        # SQLAlchemy/psycopg2 管理 pgvector 扩展
mcp                             # FastMCP vision_bridge_mcp_server
prometheus-client               # 可选指标
langfuse                        # 可选追踪
python-frontmatter              # 万一放 md_skills
```

sentence-transformers 仅在 vLLM embeddings 接不通时**按需 lazy import**，不进主依赖锁，保持镜像小。

### 4.2 .env.example 增补

```
LLM_API_URL=http://10.6.88.13:8002/v1
EMBED_API_URL=http://10.6.88.13:8002/v1/embeddings
MODEL_NAME=Qwen3-...
CV_SERVER=http://10.6.88.17:8200      # AIDI CV
VLM_SERVER=http://10.6.88.13:8002      # AIDI VLM
VLM_MODEL=Qwen/Qwen3-VL-8B-Instruct
VISION_SOURCE=mcp                       # mcp|native (hybrid 默认 mcp 加载 vision)
ENABLE_LANGFUSE=false
LANGFUSE_PUBLIC_KEY= LANGFUSE_SECRET_KEY= LANGFUSE_HOST=
PENDING_INTERRUPT_TTL_MIN=10
HABIT_LOOKBACK_DAYS=90
HABIT_CACHE_TTL_SEC=300
CHECKPOINT_DB=postgres                  # postgres|sqlite
```

`app/agent/config.py`：Pydantic Settings，env > .env > 默认；`from app.agent.config import settings as agent_settings`。

---

## 5. Graph 拓扑

### 5.1 主拓扑

```
            ┌─────────────────────────────────────────────────────────┐
            │                                                          │
entry → detect_pending_interrupt ──(有挂起interrupt)──► resume_node → critic → save_memory → END
            │                                                          │
            └──(无挂起)──► ledger_bootstrap ──(无ledger则interrupt)──┘
                                │(已有ledger)
                                ▼
                          load_memory ─► intent_classifier ─► router(intent)
                                                            │
   ┌────────────────────────────────────────────────────────┼─────────────────────────────────┐
   │                                                        │                                 │
   ▼                                                        ▼                                 ▼
[parse_receipt]                                      [record_txn / cross_currency]      [query_transactions]
   │                                                        │                                 │
   ▼                                                        ▼                                 ▼
image_analysis_skill                                  currency_mismatch_check            query_handler(SQL+pgvector)
   │                                                        │                                 │
   ▼                                                        ▼                                 │
field_extraction ─► missing_field_check                  ┌──(不缺)──► record ─► budget_check ─► critic ─► save_memory ─► END
   │                                                        │
   └──► clarify_interrupt ─► END(等下次)                  └──(缺)──► clarify_interrupt ─► END(等下次)

[report_summary]   → report_summary_node  ─► critic ─► save_memory ─► END
[report_period]    → monthly_report_skill ─► critic ─► save_memory ─► END
[exchange_rate_query] → exchange_rate_node ─► critic ─► save_memory ─► END
[budget_set/advice/status] → budget_ops ─► critic ─► save_memory ─► END
[switch_ledger] → ledger_switch_node ─► critic ─► save_memory ─► END
[create_account / add_currency / manage_categories / update_or_delete_transaction] → direct_tool_node ─► critic ─► save_memory ─► END
[help / unknown] → help_node ─► END
```

### 5.2 关键节点说明

**`detect_pending_interrupt`**：进 graph 第一件事。去 checkpointer 查 `thread_id=user_id` 当前是否处于 `__interrupt__`：
- 有 → 调 LLM 判断「这条新消息是对那个问题的回答，还是新意图？」
  - 是回答 → `Command(resume=message)`
  - 是新意图 → 取消旧 interrupt（超时/被覆盖标志），走正常入口
- 无 → 直接进入正常 flow

**`thread_id = f"user:{user_id}"`**：保证一人一线。

**`ledger_bootstrap`**：
1. upsert `User`（首见建 user）
2. 查 `users.last_ledger_id` → 加载 `current_ledger`
3. 若无任何 ledger（`has_any_ledger=False`）→ `interrupt`："欢迎。我先帮你建一个账本，请回复 `名称 货币`，比如 `日常 HKD`。"
4. resume 后走 `create_ledger` 节点建账本，同时按 user 种子一份默认 categories，写 `users.last_ledger_id`，再进正常意图识别
5. **允许用户在反问里直接连带说** `日常 HKD` → 一次性创建并切到该 ledger，不需要二轮

**`clarify_interrupt`**：用 LangGraph `interrupt(payload)`。payload = {问什么、缺哪些字段、已有什么字段、候选默认（来自 habit）}。同时通过 `_send_signal_reply` 把人话问题发出去。`END` 等待下次 resume。

伪代码：
```python
def clarify_interrupt(state):
    payload = {
        "type": "missing_fields",
        "missing": state["missing_fields"],
        "existing": state["existing_fields"],
        "suggested_defaults_from_habit": state["habit_defaults"],
        "intended_intent": state["intent"],
        "asked_count": state["asked_count"] + 1,
        "prompt_text": compose_human_question(state),
    }
    _send_signal_reply(state["sender"], payload["prompt_text"])
    record_clarification_event(user_id, intent, missing, asked_count)
    interrupt(payload)  # 阻塞等 Command(resume=...)
```

下次同一 sender 消息进来 → `detect_pending_interrupt` → 见挂起 → LLM 判 `is_answer vs new_intent`：
- `is_answer` → `Command(resume=user_msg)`；graph 恢复到 `clarify_interrupt` 之后的出口，把 answer 并入 fields，重跑 `missing_field_check`。还缺则再次 interrupt；齐了则 record
- `new_intent` → 老 interrupt 打 `superseded` 标志，进正常 flow
- TTL：超 10 分钟自动 superseded（checkpointer 清理由 `agent_runtime` 定期扫）

**`currency_mismatch_clarify_interrupt`** 子流：
触发条件：用户明确说 `支出 饮食 100 人民币` 而当前 ledger 是 HKD（非 transfer 类型）。

详见 §3.4 跨货币字段语义。要点：
- **不换算存储**。用户付的货币跟账本货币不同时，直接用用户输入的货币记账
- interrupt 三选项：「保留原币 · 用户给汇率」、「保留原币 · agent 查实时汇率再确认」、「切到其它账本」
- 落库时 `foreign_currency` + `foreign_currency_rate`（rate 来自用户输入或 agent 查出后确认），原始金额与币种不变；`base_amount = original_amount × foreign_currency_rate` 仅作统计派生

**`cross_currency_account_transfer`** 子流（账户跨货币转账，不是"跨账本"）：
触发条件：`transfer` 类型，from_account 与 to_account 的 `default_currency` 不同。详见 §3.5。要点：
- transfer 是两账户之间的跨货币行为，**与账本货币无关**
- 缺一边金额或缺汇率 → interrupt：「自定义汇率」还是「先看实时」
- 选实时 → `get_exchange_rate` 显示「按 X.Y 入账，确认？」二轮 interrupt
- 确认 → 转账挂在某 ledger 下（记账口径可统计），`foreign_currency_rate` 是源→目标账户货币的汇率，`base_amount` 折算到 `ledger.currency`

注意同名误用：旧设计的 `cross_currency_transfer.py` 改名为 `cross_currency_account_transfer.py`，避免与"跨账本"读法混淆。

**`budget_check`** 节点（记账之后立即跑）：
- 查 `budgets[period]` + 已用总额/各类额度
- 超额则查 `budget_alerts` 24h 去重，写入一条并附在 reply 尾
- 跑 `anomaly_check`：单笔金额 > 该类过去 90 天 P95 → 记 `anomalies`，附 "看这笔是不是异常？"
- 跑 `savings_goals` 进度预判
- 跑 `recurring_detector`：若此笔匹配已知 pattern，确认状态

---

## 6. 意图识别节点

### 6.1 输入

```python
{
  question,                       # 用户原始消息
  image_present,                  # 是否带图片附件
  conversation_history,
  last_result,
  current_ledger_currency,         # 注入，让 LLM 知道账本货币
  user_habit_summary              # 简版 habit
}
```

### 6.2 LLM 输出严格 JSON（温度 0）

```json
{
  "intent": "parse_receipt|record_transaction|create_account|manage_categories|query_transactions|report_summary|report_period|exchange_rate_query|budget_set|budget_advice|budget_alert|add_currency|update_or_delete_transaction|switch_ledger|help",
  "confidence": 0.0~1.0,
  "reasoning": "...",
  "needs_image": true|false,
  "detected_currency": "CNY|null|HKD",      // 用户消息里 LLM 提取的货币，"" 表示未提及
  "preliminary_data": { /* 预填充字段，留给下游 */ },
  "category_op": "create|update|delete|list|null",
  "transfer_currency_concern": true|false  // 跨币种子流触发标志
}
```

### 6.3 路由规则（暴露给 LLM）

- 有 image → `parse_receipt`
- `transfer …/转到…/转给…` 且账户属不同 currency → `transfer_currency_concern=true` 走 cross-currency skill
- `detected_currency` 提到且非 transfer：`detected_currency != current_ledger.currency` → 触发货币不匹配子流（§3.4），不换算存储，反问用户「保留原币 + 用户给汇率 / 保留原币 + agent 查实时汇率后确认 / 切账本」三选一
- `最近/查/找 …` 含日期或金额或商家语义 → `query_transactions`
- `汇总/总支出/今天花了` → `report_summary`；`月报/本月总结/某月报告` → `report_period`
- `最新/现在 汇率` → `exchange_rate_query` → node 调 exchange_rate_tool 后回写
- `预算 10000/交通预算 2000` → budget_set；`怎么分/帮我规划` → budget_advice；`超了没/还剩多少` → budget_alert
- `新建账户/添加货币/调高饮食预算` 等 → 对应直接意图
- `切到 XX 账本/换账本/我换到 CNY 账本` → `switch_ledger`

`needs_image=true` 但意图不是 `parse_receipt` → 强制重判为 `parse_receipt`。

---

## 7. 工具清单

### 7.1 Native @tool (位于 agent/tools/)

全部 `@tool` 装饰，type-hint + docstring（zh-CN），返回 JSON 字符串。`tool_registry.get_tools()` 合并 native + skills + mcp。

| 文件 | 工具 |
|---|---|
| `ledgers_tools.py` | `create_ledger`, `list_ledgers`, `get_current_ledger`, `switch_ledger`, `update_last_ledger` |
| `transactions_tools.py` | `record_transaction`, `update_transaction`, `delete_transaction`, `query_transactions_by_filter`, `semantic_search_transactions`, `get_recent_transactions` |
| `accounts_tools.py` | `create_account`, `list_accounts` |
| `categories_tools.py` | `create_category`, `update_category`, `delete_category`, `list_categories` (per-user) |
| `currencies_tools.py` | `add_currency`, `list_currencies` |
| `budget_tools.py` | `set_budget`, `get_budget`, `get_budget_status`, `recommend_category_split` |
| `exchange_rate_tool.py` | `get_exchange_rate` (包 `services/exchange_rate.py`) |
| `habit_tools.py` | `get_habit_profile(user_id, ledger_id, category?)` 惰性聚合 + TTL |
| `memory_tools.py` | `record_user_correction`, `record_merchant_mapping`, `record_clarification_event`, `get_recent_corrections(top_k)` (向量), `add_reminder`, `fire_due_reminders`, `get_savings_goal_progress`, `note_anomaly` |

**所有工具签名都带 `user_id`（由 state 注入，不由 LLM 编造）。**

### 7.2 MCP server (vision_bridge)

`mcp_servers/vision_bridge_mcp_server.py`（FastMCP，stdio 或 SSE）：

```python
mcp = FastMCP("ledger-vision")

@mcp.tool()
def ocr_image(image_path: str) -> dict: ...      # HTTP→AIDI 8200/ocr

@mcp.tool()
def vlm_understand_image(image_path: str, question: str) -> str: ...  # HTTP→AIDI 8002/v1/chat/completions
```

`mcp_clients/vision_mcp_client.py`：`load_vision_mcp_tools()`，被 ToolRegistry 在 hybrid 模式下加载。
外部 agent（AIDI、Claude Desktop）也可以连这个 MCP server 复用 LedgerMind 视觉通道。

### 7.3 Skills (BaseSkill 子类)

| Skill | input | 编排 | output |
|---|---|---|---|
| `record_from_receipt` | image_path, user_question | (a) 调 `ocr_image` (MCP)→拿到 OCR 文本；(b) 若 OCR 模糊或用户问 "这是什么店/场景" → 再调 `vlm_understand_image`；(c) `field_extractor` LLM 节点收敛 → {total, lines[{name, qty?, unit_price?, total?, category?}], payment, date, merchant, category, title, description}（每行 `category` 缺省时回退 tx 级 category）；(d) `merchant_category` 查回已知映射补默认 category；(e) 对必填字段缺失 → 返回 `clarify` 而非落库；(f) OCR 不清晰 → 一次性反问确认；(g) 字段齐 → 调 `record_transaction`，`item_lines` 写入；若用户输入货币 ≠ ledger.currency → 走货币子流 §3.4 | {ok, tx_id, need_clarify, missing[]} |
| `cross_currency_account_transfer` | from_account, to_account, amount?, currency?, target_currency? | (a) 两账户 `default_currency` 不同 → 触发；(b) 缺一边金额或缺汇率 → interrupt 问 "用你自定义汇率 还是用实时汇率？"；(c) 选实时 → 调 `get_exchange_rate` 显示中间结果 → interrupt "确认按 X.Y 汇率入账吗？"；(d) 确认 → `record_transaction` 双 leg（transfer + 必要时 income/expense 抵消），`foreign_currency` + `foreign_currency_rate` 写入，同事务写 `budget_variance_history` | 同上 |
| `budget_recommendation` | user_id, ledger_id, total_limit, period | (a) `get_habit_profile` 取过去 90 天各类占比；(b) 把 total 按 70/20/10 安全网比例 + 历史占比 做混合；(c) 列出推荐每类额度 + 理由；(d) 等用户说 "就这么设" → `set_budget` 一次入库 | markdown 推荐 + draft budget |
| `monthly_report` | user_id, ledger_id, yyyymm | (a) `query_transactions_by_filter(period)`；(b) 分类聚合占比；(c) `get_budget_status` 算每类 budget vs actual；(d) `anomaly_check`；(e) `recurring_detector`；(f) 跟 `conversation_summaries` 引述；(g) LLM 节点合成 Markdown 月报 | markdown |

Skills 通过 `BaseSkill.to_langchain_tool()` 暴露给 agent，与 Native 工具并列。

---

## 8. Memory 架构

### 8.1 短期（进程内 + checkpointer）

| 类型 | 实现 |
|---|---|
| 当前会话最近 N 轮 | `SessionMemory` 内存 list |
| Pending interrupt 状态 | `AsyncPostgresSaver`（thread_id=user_id）|
| 最近一笔 tx_id | `state["last_tx_id"]` 写回 checkpointer |

### 8.2 长期（PG 结构化）

| 表 | 用什么查询 |
|---|---|
| `user_habit_profile`（视图 / SQL 聚合 + TTL） | 反问推荐备选、budget_recommendation |
| `recurring_transactions` | 周期提醒 / 到期主动问 |
| `merchant_category` | 商家出现时自动补 category |
| `clarification_history` | 反问优先级，常缺字段才问 |
| `conversation_summaries` | compress >50 轮，按月切片 |
| `budget_variance_history` | 月报 "近 3 月连续超" |
| `user_corrections` | 向量检索相似错误 |
| `reminders` / `savings_goals` / `anomalies` / `receipt_templates` | 各自场景 |

### 8.3 长期（pgvector 语义）

| 表 | embedding 文本 |
|---|---|
| `transactions.embedding` | `f"{merchant} {category} {title} {description} {notes} {amount}{currency} {date}"` |
| `user_corrections.embedding` | `f"{intent}: wrong={wrong_value} correct={correct_value}"` |

`vector_memory.search_similar(query, top_k, min_score)`：支撑 query_transactions 的语义路径。

### 8.4 习惯画像刷新策略

惰性查询 SQL 聚合过去 90 天交易 + 请求级 TTL 缓存（5 分钟）：
```python
get_habit_profile(user_id, category) 现调现聚，TTLCache 5 分钟
```
永远新鲜，无额外表/cron 代码/计划任务。个人记账数据量不大，聚合查询几十毫秒可接受。

### 8.5 ConversationSummary 滚动摘要

`summarizer`：触发条件 = `len(conversation) > 50 turns` 或 `> 7 days`。
- LLM 节点压缩 -> 落 `conversation_summaries` + 清 session 前 N
- 保留 `last_result`、未完 pending interrupt

---

## 9. 双入口流水

### 9.1 Signal (改 `routers/signal_webhook.py`)

```python
result = await agent_runtime.chat(
    sender=sender,           # → 内部 upsert User
    text=message,
    image_path=downloaded_attachment
)
# runtime 内部负责 register/upsert User、set thread_id=user:{user_id}、调 graph、send_signal_reply
# webhook 仅返回 200，所有回复走 Signal
```
- attachment 下载到本地临时目录，`image_path` 传给 graph
- Signal 收附件触发 `parse_receipt` 入口（视 detect_pending_interrupt 而定）

### 9.2 REST (新 `routers/agent.py`)

```
POST /api/v1/agent/chat
{ user_id, message, image_path? } -> { reply, intent, status, pending_interrupt_id? }

POST /api/v1/agent/chat/resume
{ user_id, answer } -> { reply, status }

GET  /api/v1/agent/interrupts/{user_id} -> { pending? | null }
```

前端 Streamlit 出一个 `Chat` 页面与 Signal 共享同一 graph 同一 checkpointer 同一 thread_id。

---

## 10. 前端 React + TS 重构

### 10.1 目录

```
frontend/                                -- 顶层，废弃 Streamlit 文件
├── package.json
├── tsconfig.json
├── vite.config.ts
├── tailwind.config.ts
├── postcss.config.js
├── index.html
├── public/
└── src/
    ├── main.tsx                         -- createRoot
    ├── App.tsx                          -- RouterProvider
    ├── router.tsx                       -- createBrowserRouter
    ├── lib/
    │   ├── api.ts                       -- fetcher + TanStack Query client
    │   ├── types.ts                     -- 由 openapi-typescript 生成类型
    │   └── utils.ts                     -- cn() shadcn helper
    ├── components/
    │   ├── ui/                          -- shadcn 组件 (button, card, table, ...)
    │   ├── layout/
    │   │   ├── Sidebar.tsx
    │   │   ├── TopBar.tsx
    │   │   └── AppShell.tsx
    │   ├── ledger/
    │   │   ├── LedgerSwitcher.tsx       -- 顶栏下拉切账本
    │   │   └── CreateLedgerDialog.tsx
    │   └── agent/
    │       ├── ChatPanel.tsx            -- 聊天主面板
    │       ├── MessageBubble.tsx
    │       └── ClarifyPrompt.tsx       -- 选择式反问 UI
    ├── routes/
    │   ├── root.tsx                     -- <Outlet/> + AppShell, loader 取当前 user/ledger
    │   ├── dashboard.tsx                -- 替代 1_Dashboard.py
    │   ├── transactions.tsx             -- 替代 2_Transactions.py
    │   ├── accounts.tsx                 -- 替代 3_Accounts.py
    │   ├── reports.tsx                  -- 替代 4_Reports.py
    │   ├── ledgers.tsx                  -- 新：账本管理
    │   ├── budgets.tsx                  -- 新：预算
    │   └── chat.tsx                     -- 新：agent 聊天
    ├── hooks/
    │   ├── useLedger.ts                 -- 当前活跃 ledger (root route loader 注入)
    │   ├── useTransactions.ts
    │   ├── useAccounts.ts
    │   └── useAgentChat.ts              -- /api/v1/agent/chat polling/streaming
    └── stores/
        └── user-store.ts                -- 当前 user (mock auth v1)
```

### 10.2 技术细节

- **Vite** dev :5173；`vite.config.ts` 配 `server.proxy { "/api": "http://localhost:8000" }`
- **生产** `npm run build` → `frontend/dist/`；nginx :8501 托管静态文件 + Proxypass `/api`→:8000
- **React Router 6** + 路由 loader（root loader 拉 `/api/v1/users/me` + `/api/v1/ledgers/active`）
- **TanStack Query v5**：所有 GET 用 `useQuery`，POST/PUT/DELETE 用 `useMutation`，query key 含 `ledgerId` 实现自动刷新
- **shadcn/ui**：copy 进 `components/ui/`；`npx shadcn-ui@latest init` 后 `add button card table input form select dialog toast dropdown-menu sonner`
- **Tailwind 3** + `tailwind.config` 暗色主题 token 与现有 Streamlit 黑色面板对齐（`#0F172A / #1E293B`）
- **图表**：`recharts`（比 plotly 轻、React 友好），替代 Streamlit 的 plotly
- **表单**：`react-hook-form` + `zod` 配 shadcn `<Form/>`

### 10.3 页面对应

| 旧 Streamlit | 新 React 路由 |
|---|---|
| `1_Dashboard.py` | `/dashboard`：账户余额表 + 摘要 metric 卡 + 最近 10 笔 + Jetson stats |
| `2_Transactions.py` | `/transactions`：filter sidebar + data table + add/delete form |
| `3_Accounts.py` | `/accounts`：table + add/edit/delete |
| `4_Reports.py` | `/reports`：summary + 月度 recharts BarChart + 余额图 + CSV 下载 |
| —（新增）— | `/ledgers`：账本 CRUD + 当前账本卡片 |
| —（新增）— | `/budgets`：预算设置 + 推荐 + 超额列表 |
| —（新增）— | `/chat`：与 Signal 同一 graph 共享 thread_id 的聊天 UI，前端看到 clarify 卡片可点选项回复 |

### 10.4 账本切换 UX

- 顶栏 `<LedgerSwitcher/>` 调 `/api/v1/ledgers`，下拉切 → `useMutation switch_ledger` → `queryClient.invalidateQueries({queryKey:['current_ledger']})` 自动重拉所有 ledger 作用域数据
- 无 ledger 时弹 `<CreateLedgerDialog/>`，与 Signal 上的"反问"体验一致

### 10.5 详描字段在表/表单中的呈现

`title / notes / merchant / item_lines` 分层呈现（`item_lines` 渲染为可展开行）：
- 表单：title 单行输入、description textarea、merchant 单行、item_lines 编辑器（动态增删行：name/qty/unit_price/total）
- 列表：默认显示 title 列，hover 展开 description 与 item_lines
- 报告：分类聚合时按 title 子项再聚合（"午餐 1450 / 晚餐 3200"）

---

## 11. 部署改动

### 11.1 架构

```
                ┌────────────────────────────────────────────────┐
                │                                                 │
   用户 ──:8501──► nginx ────静态文件────► frontend/dist/index.html
                │    │                                            │
                │    └──/api/*──Proxypass──► FastAPI :8000 ──► PostgreSQL
                │                                                 │
   Signal webhook ──:8000/webhook/signal──► agent_runtime ──► graph
                │                                                 │
   AIDI 视觉 ◄──HTTP─┘                                            │
                └────────────────────────────────────────────────┘
```

### 11.2 docker-compose.yml 改动

- 删 `frontend` 段 Streamlit
- 新增 nginx service :8501，挂 `frontend/dist` 静态文件，`/api` Proxypass 到 backend :8000
- 加 frontend build 阶段（multi-stage：node build → copy dist）
- backend Dockerfile 不变（继续 `uv sync --frozen`）
- dev：`npm run dev` 跑 Vite :5173，proxy `/api`→:8000

### 11.3 老 Streamlit 文件处理

删 `frontend/{app.py, pages/, utils.py, pyproject.toml, uv.lock}`。
React 用 `package.json` + `package-lock.json`（或 pnpm-lock.yaml）。

---

## 12. 可观测性

- `observability/metrics.py`：`record_intent_call(intent, status, ms)`, `record_tool_call(name, mode, status)`, `record_clarification(intent)`，Prometheus exposition at `/metrics` (`main.py` 加路由，env 开关)
- `observability/langfuse_client.py`：`get_langfuse_handler()`，`settings.enable_langfuse=false` 返回 NoopHandler；true 时像 AIDI 那样 `build_trace_metadata`，挂在 `app.ainvoke(..., config={"callbacks":[handler]})`
- 所有节点进/出 / 工具调用统一打 structlog：`agent.node.start intent=… user=…`

---

## 13. 测试策略（沿用 backend 既有 pytest 风格）

### 13.1 backend pytest

- `tests/agent/test_intent_classifier.py` — 13 条意图输入样例 + currency mismatch 触发
- `tests/agent/test_parse_receipt_skill.py` — mock AIDI OCR/VLM 的 HTTP，验证字段提取 + 缺字段反问 + OCR 不清晰反问
- `tests/agent/test_cross_currency_account_transfer.py` — 账户跨货币实时汇率确认子流 + interrupt/resume
- `tests/agent/test_currency_mismatch_clarify.py` — 三选项 interrupt 路径（保留原币 + 用户给 rate / agent 查实时 rate / 切账本）
- `tests/agent/test_ledger_bootstrap.py` — 无 ledger 时反问 + 连带创建子流
- `tests/agent/test_budget_check.py` — 超额附警 + budget_alerts 去重
- `tests/agent/test_memory_manager.py` — 习惯聚合 + summary 压缩 + corrections 向量检索（mock embedder）
- `tests/agent/test_runtime_resume.py` — pending interrupt 续答 vs 新意图 路由
- `tests/agent/test_item_lines.py` — JSONB 落库 + sum 校验反问 + 行级 `category` 优先回退 tx 级的归并

所有测试 SQLite in-memory；`agent_runtime` 在测试里用 `InMemorySaver` 而非 Postgres checkpointer；pgvector 相关表在 SQLite 上跳过（schema try/except），`.vector` 列 fallback BLOB；AgENTS.md 增补这条 fallback 约定。

### 13.2 前端 v1 测试

仅 vitest + react-testing-library smoke tests，确认路由加载 / API 调用 mock 通过。

---

## 14. Intersection 注意事项

### 14.1 `_compute_base_amount` 禁止搬迁/重命名

`signal_webhook.py` 当前直接 import `_compute_base_amount` from `routers/transactions.py`（module-level 函数）。新 agent `record` 节点也共用它。**禁止搬迁或重命名**，否则 cross-module 引用断裂。

签名从 `(original_amount, currency, manual_rate, base_currency)` 改为 `(original_amount, currency, manual_rate, ledger_currency)`，body 不变（语义完全等价），仅入参语义从"全局 BASE_CURRENCY"变成"ledger 当前 currency"。

### 14.2 新表三处登记

新模型必须 import 在：
- `backend/app/main.py` `_create_tables`
- `backend/alembic/env.py`
- `backend/tests/conftest.py` `create_tables`

否则 SQLAlchemy autodiscovery 拿不到，autogenerate 也写不出迁移。

### 14.3 工具签名 user_id 由 state 注入

agent 节点严禁信任 LLM 给的 `user_id`。所有 `@tool` 的 `user_id` 参数由 graph state 在节点调用时注入，LLM 不能编造。

### 14.4 per-user categories 与现有 seed 冲突

`_seed_defaults` 原本全局 seed 分类。改为新用户首建 ledger 时按 user 批量 insert 一份默认分类。同时 `categories.name` 的 UNIQUE 约束从全局改为 `(user_id, name)` 联合唯一。

### 14.5 pgvector 在 SQLite 上跳过

测试环境 SQLite 不支持 pgvector，-.vector 列在 SQLAlchemy 上 SQLite 方言 fallback 为 BLOB；所有 pgvector 相关 SQL 路径在 SQLite 上 try/except 跳过，与现有 `_seed_currencies` / `_seed_defaults` 同样策略。

### 14.6 frontend 静态托管方案

选定 nginx 独立 :8501 + Proxypass `/api`→backend :8000（独立容器，职责清晰），不选 backend multi-stage 一体化。

### 14.7 frontend dev 跨域

Vite `server.proxy { "/api": "http://localhost:8000" }`，零 CORS 配置。生产走 nginx，前后端同源（同 :8501）。

---

## 15. 实施顺序（落地时按此分批，便于审）

1. **S0 · DB / 模型**: alembic 加 `ledgers`/迁移 + 清旧数据；新建 `models/ledger.py`、`models/user.py`；扩 `Transaction` 加 `ledger_id`+`user_id`+`title`+`description`+`merchant`+`item_lines`(JSONB, SQLite 跳过)+`foreign_currency`(char3 nullable)+`foreign_currency_rate`(Numeric nullable)+`embedding`(pgvector)；`ItemLine` 加 `category?`；扩 `category.py` 改 per-user `(user_id, name)` 唯一；扩 `users.last_ledger_id`；三处登记；Alembic autogen 后手补 `CREATE EXTENSION IF NOT EXISTS vector;`；`_compute_base_amount` 改签（同币种时 exchange_rate=NULL 写入）
2. **S1 · REST 后端**: 新 `routers/ledgers.py`、扩 `routers/transactions.py` 与 `reports.py` 加 ledger 过滤、`routers/categories.py` 改 per-user；新 `routers/users.py`；退役 `routers/signal_webhook.py` 里的 `classify_message` + switch，全部委托给 `agent_runtime`
3. **S2 · Agent 子包**: 建 `app/agent/` 全套，先打通 `ledger_bootstrap` + `intent_classifier` + `record_txn` + `clarify_interrupt` + `currency_mismatch_clarify`（§3.4 三选项）+ `cross_currency_account_transfer`（§3.5）；其后逐步加其余节点 / skills / tools / mcp / memory
4. **S3 · 前端骨架**: 删 Streamlit；`npm create vite@latest frontend -- --template react-ts`；接入 Tailwind + shadcn + react-router + tanstack-query
5. **S4 · 前端页面**: 先 Dashboard + Transactions 验通；再 Reports + Accounts + Ledgers；再 Budgets；最后 Chat
6. **S5 · Docker/部署**: 新增 nginx 容器 + multi-stage frontend build 阶段；compose 调整端口
7. **S6 · 测试**: backend pytest 加 agent ledger 子流测试；前端 vitest + react-testing-library（v1 只 smoke）
8. **S7 · AGENTS.md 增补**: 沉淀本轮全部约定（含 23 条决策、目录结构、API 入口、_compute_base_amount 禁搬、新表三处登记、pgvector sqlite fallback、frontend 部署架构、proxy 配置）

---

## 16. v2 backlog（不进 v1，备查）

- ReceiptTemplate 自动学习小票布局
- 多语言 OCR 后处理
- LangGraph Studio / 时间旅行调试可视化
- AIDI 风格 DynamicRouter 用于并行调度（v1 节点是静态拓扑，没有并行 demand）
- 跨账本汇总报告（一用户多账本的总资产视图）
- Signal 群组记账（一个群一个 ledger？）
- 移动端 PWA

---

## 17. 已 resolve 的边界项（本轮反馈对齐）

| # | 原 open 问题 | 解决 |
|---|---|---|
| 1 | `item_lines` 是否加 `category?` | **加**。`ItemLine{name, qty?, unit_price?, total?, category?}`。月报分类占比按行级 `category` 优先，缺省回退 tx 级 `category_id` |
| 2 | transfer 是"跨账本"还是"账户跨货币" | **明确是账户跨货币转账**，非跨账本。Transfer 在两账户各自 currency 不同时触发，与 `ledger.currency` 无关。文件名从 `cross_currency_transfer` 改成 `cross_currency_account_transfer` |
| 3 | 货币不匹配时是否换算成账本货币记账 | **不换算存储**。保留用户输入的原始货币与金额；新增两 nullable 字段 `foreign_currency` + `foreign_currency_rate`（货币与账本一致时为 NULL），rate 由 agent 反问用户选「自己输入」或「agent 查实时汇率后让用户确认」 |
| 4 | LangGraph checkpointer 的 PG 表 + 老数据 | DB 内容可全删，迁移脚本一并 DROP；`AsyncPostgresSaver` 的 `checkpoints` / `writes` / `migrations` 三表由其 `setup()` 自动建，不进 Alembic 模型登记（在 S0 实施时由 `runtime.initialize()` 阶段调用 `setup()` 完成）|

---

## 18. 仍可在实施中调整的细节

1. **agent 反问的 prompt 文案**：v1 用直接中文问句（"这次 100 人民币，要换算成 HKD 还是切到人民币账本？"），后续可拆 prompt 文件单独维护。
2. **`foreign_currency_rate` 与 `exchange_rate`/`base_amount` 的冗余**：三者并不严格互斥，v1 同时保留以兼容现有 router/服务调用 (`_compute_base_amount` 读 foreign_currency_rate 优先)，可在 S0 实施时决定是否彻底废弃 `exchange_rate` 列。
3. **`foreign_currency` 与 `currency` 在跨货币情形下取值相同**：v1 接受冗余；好处是单一非空列即可标识跨货币事件，不依赖 NULL 来判，索引查 "所有跨货币交易" 简洁。
4. **transfer 是否允许跨 ledger 写出**：v1 不允许，transfer 必挂单 ledger 下，便于统计；若未来上"账户级流水"页可加 dimension 拆出。