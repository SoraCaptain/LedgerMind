# LedgerMind 数据库表结构

共 **12 张表**，模型定义位于 `backend/app/models/`。表由 `main.py` lifespan 自动创建（`Base.metadata.create_all()`），Alembic 仅用于迁移历史。

## 1. `users` — 用户

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| phone | String(50) | unique, NOT NULL, index | Signal 发送者号码 |
| name | String(100) | nullable | |
| base_currency | String(3) | NOT NULL, 默认 "HKD" | 用户本位币 |
| last_ledger_id | Integer | nullable | 软引用 → `ledgers.id`（当前活跃账本） |
| avatar | String(255) | nullable | 头像 URL（/api/v1/upload/<sha>.jpeg，NULL → 首字母头像） |
| created_at | DateTime | NOT NULL, 默认 utcnow | |

## 2. `ledgers` — 账本

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| owner_id | Integer | FK → `users.id`, NOT NULL, index | |
| name | String(100) | NOT NULL | UNIQUE(owner_id, name) |
| currency | String(3) | NOT NULL | 创建后不可变（immutable） |
| created_at | DateTime | NOT NULL, 默认 utcnow | |

## 3. `accounts` — 账户（per-user）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, NOT NULL, index | 账户归属用户 |
| name | String(100) | NOT NULL | UNIQUE(user_id, name)，按用户隔离 |
| type | Enum(AccountType) | NOT NULL, VARCHAR(20) | credit_card / debit_card / alipay / wechat / cash / bank / savings_card / other / investment |
| default_currency | String(3) | NOT NULL, server_default "CNY" | |
| balance | Numeric(12,2) | NOT NULL, 默认 0.00 | |
| notes | Text | nullable | |
| aliases | JSON | nullable | 用户自定义别名列表（如 支付宝→`["alipay"]`），`_resolve_account` 的最后一层匹配（大小写不敏感）；字面账户名永远优先。种子默认账户带双语别名（迁移 `a7c4e9f1b2d3`） |
| created_at | DateTime | NOT NULL, 默认 utcnow | |

## 4. `categories` — 分类（per-user）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, **NOT NULL**, index | 分类完全按用户隔离，无全局 NULL 分类 |
| name | String(100) | NOT NULL | UNIQUE(user_id, name) |
| type | Enum(CategoryType) | NOT NULL, VARCHAR(20) | expense / income / transfer / adjustment |
| created_at | DateTime | NOT NULL, 默认 utcnow | |

新用户首次创建账本时按用户播种默认分类。

## 5. `currencies` — 币种

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| code | String(3) | unique, NOT NULL, index | ISO 4217，如 HKD / CNY / USD |
| name | String(100) | NOT NULL | |
| created_at | DateTime | NOT NULL, 默认 utcnow | |

## 6. `transactions` — 交易（核心表）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| type | Enum(TransactionType) | NOT NULL, VARCHAR(20) | expense / income / transfer / adjustment / refund（退款，挂 `refunded_txn_id` 冲减原支出）/ proxy_out（代购垫付，毛额不进支出统计）/ proxy_in（代购回款，挂 `proxy_txn_id`，毛额不进收入统计，差价进收入） |
| user_id | Integer | FK → `users.id`, **NOT NULL**, index | |
| ledger_id | Integer | FK → `ledgers.id`, nullable, index | 交易属于账本；**adjustment 为 NULL**（账户级，不关联账本，由 `ck_transactions_ledger_scope` 约束强制：adjustment 必须 NULL，其他类型必须非 NULL） |
| category_id | Integer | FK → `categories.id`, nullable | |
| account_id | Integer | FK → `accounts.id`, NOT NULL | 支出/收入账户 |
| to_account_id | Integer | FK → `accounts.id`, nullable | 仅 transfer 用的目标账户 |
| to_amount | Numeric(18,4) | nullable | 跨币种 transfer 的实际到账金额（转入账户货币）；NULL 时转入侧由 original/base 换算。仅 transfer 可设，且转入账户币种 ≠ 交易币种时才有意义 |
| to_currency | String(3) | nullable | to_amount 的币种快照（服务端从转入账户派生）；账户改币时由 `cascade_account_currency` 同步 re-label |
| refunded_txn_id | Integer | FK → `transactions.id`, nullable, index（迁移 `62dc40a7ddac`，含 `ck_transactions_refund_link`：仅 refund 可非空） | 退款冲减的原支出；创建时从原支出快照复制 category/title/merchant（展示用，统计净额按原交易维度 join）。写入校验（`services/refunds.py`，REST 与 agent 共用）：原交易同 user/同账本/type=expense、Σ退款 base ≤ 原支出 base（封顶防超退）；链接与 type 不可 PUT 修改；原支出有退款时 DELETE 409 |
| proxy_txn_id | Integer | FK → `transactions.id`, nullable, index（迁移 `f2dd8380af53`，含 `ck_transactions_proxy_link`：仅 proxy_in 可非空） | 代购回款结算的垫付腿；写入校验（`services/proxy.py`，REST 与 agent 共用）：原交易同 user/同账本/type=proxy_out，无封顶（超收即差价）；同币种回款继承垫付入账汇率；链接与 type 不可 PUT；垫付有回款时 DELETE 409。统计：毛额两侧永不进收支，差价 = max(0, Σ回款−垫付) 计入收入（归属 crossing 回款腿月份），认赔缺口 = max(0, 垫付−Σ回款) 计入支出（归属垫付月） |
| proxy_closed | Boolean | NOT NULL, default false（`ck_transactions_proxy_closed`：仅 proxy_out 可为 TRUE） | 坏账实现标记：TRUE = 认赔，缺口 restatement 进垫付月支出；纯派生口径开关，重开即回算，不影响余额 |
| original_amount | Numeric(18,4) | NOT NULL | 原始金额 |
| currency | String(3) | NOT NULL | 交易币种 |
| exchange_rate | Numeric(18,6) | nullable | 币种 = 账本币种时为 NULL |
| base_amount | Numeric(18,4) | NOT NULL | 本位币金额 |
| base_currency | String(3) | NOT NULL | |
| foreign_currency | String(3) | nullable | 交易币种 ≠ 账本币种时记录，否则 NULL |
| foreign_currency_rate | Numeric(18,6) | nullable | 外币与账本币种间的汇率 |
| title | String(120) | nullable | 一行摘要（如"午餐"） |
| description | Text | nullable | 长描述 |
| merchant | String(120) | nullable | 商户名 |
| item_lines | JSON | nullable | 行项目 `[{name, qty?, unit_price?, total?, category?}]` |
| notes | Text | nullable | |
| created_at | DateTime | NOT NULL, 默认 utcnow | 记录录入时间 |
| txn_date | DateTime | NOT NULL, 默认 utcnow, index（迁移 `b8e5dc879208`，回填自 created_at） | 交易【实际发生】时间；补记过去的消费时写过去的时间。所有按日期过滤/排序/月度分组均用此列 |

## 7. `budgets` — 月度预算（per-ledger）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, NOT NULL, index | |
| ledger_id | Integer | FK → `ledgers.id`, NOT NULL, index | |
| period | String(6) | NOT NULL | 格式 `yyyymm` |
| total_limit | Numeric(18,4) | nullable | 总预算上限 |
| per_category_limits | JSON | nullable | 分类限额 `{"饮食": 5000, "交通": 1000, ...}` |
| created_at | DateTime | NOT NULL, server_default now() | |
| updated_at | DateTime | NOT NULL, server_default now(), onupdate now() | |

约束：UNIQUE(user_id, ledger_id, period)（`uq_budget_user_ledger_period`）。

## 8. `budget_alerts` — 超支提醒记录

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, NOT NULL, index | |
| ledger_id | Integer | FK → `ledgers.id`, NOT NULL, index | |
| period | String(6) | NOT NULL | 格式 `yyyymm` |
| category | String(100) | nullable | NULL 表示总预算告警 |
| used_amount | Numeric(18,4) | NOT NULL | 已用金额 |
| limit_amount | Numeric(18,4) | NOT NULL | 限额 |
| alerted_at | DateTime | NOT NULL, server_default now() | 记录发送时间，同一分类 24h 内不重复提醒 |

## 9. `balance_adjustments` — 余额调整审计日志

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, NOT NULL, index | |
| account_id | Integer | FK → `accounts.id`, NOT NULL, index | |
| amount | Numeric(12,2) | NOT NULL | 正数=增加，负数=减少 |
| previous_balance | Numeric(12,2) | NOT NULL | 调整前**可见**余额 |
| new_balance | Numeric(12,2) | NOT NULL | 调整后**可见**余额 |
| reason | Text | nullable | |
| adjusted_by | String(100) | nullable | 如用户名、手机号或 'system' |
| created_at | DateTime | NOT NULL， 默认 utcnow | |

每次手动修改账户余额都会写入一条记录。余额调整同时会创建一笔
`type=adjustment`、分类「调整」的 transaction（差额为带符号金额）；调整通过
transaction flows 计入可见余额，`accounts.balance` 不再被修改，删除该笔
交易即自动回滚调整。审计日志的 previous/new 快照为可见余额（历史行仍是
旧语义的存储余额）。

## 10. `chat_messages` — 对话历史

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, NOT NULL, index | |
| session_id | String(64) | nullable, index | 如 `user:{user_id}` |
| role | String(16) | NOT NULL | `user` / `assistant` |
| content | Text | NOT NULL | |
| intent | String(50) | nullable | 意图分类结果 |
| created_at | DateTime | NOT NULL, 默认 utcnow, index | |

由 agent runtime 在每次对话后写入，供前端历史记录接口使用。

## 11. `user_profiles` — L2 用户画像（LLM 总结）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| user_id | Integer | PK, FK → `users.id`, index | 每用户一行 |
| summary | Text | NOT NULL | LLM 从交易统计生成的中文画像（≤120 字） |
| updated_at | DateTime | NOT NULL，默认 utcnow | 超过 24h 视为陈旧 |

由 `services/user_profile.refresh_profile()` 重新生成（幂等覆盖，从不手编）：输入 =
习惯分组（`_fetch_groups`）+ 90 天分类汇总，输出经 classifier prompt 的「用户画像」块注入。
刷新时机：`POST /agent/profile/refresh` 手动；`runtime.chat()` 检测到陈旧时后台 fire-and-forget。
迁移：`c5d9e3f2a1b7`。

## 12. `scheduled_txns` — 定时记账规则

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | NOT NULL, FK → `users.id`, index | 规则属于用户 |
| ledger_id | Integer | NOT NULL, FK → `ledgers.id`, index | 记入哪本账 |
| account_id | Integer | NOT NULL, FK → `accounts.id`, index | 支出/收入账户 |
| category_id | Integer | NULL, FK → `categories.id` | 可选分类 |
| type | String(10) | NOT NULL, 默认 `expense` | expense / income |
| title | String(120) | NULL | 记账时默认「定期支出/定期收入」 |
| frequency | String(10) | NOT NULL, 默认 `monthly` | daily / weekly / monthly / quarterly / yearly |
| amount | Numeric(18,4) | NOT NULL | > 0 |
| currency | String(3) | NOT NULL | 规则货币（默认取账户货币，不强制相等） |
| start_date | Date | NOT NULL | 周期锚点（用户指定的记账日） |
| next_due | Date | NOT NULL, index | 服务端派生：锚点序列中严格晚于今天的首个出现日 |
| to_account_id | Integer | NULL, FK → `accounts.id` | 仅 transfer（CheckConstraint 钉形状：transfer ⇔ 非空；非 transfer 行不得带任何转账字段） |
| to_amount | Numeric(18,4) | NULL | 跨币种转账的固定到账金额（跨币种必填——定时转账绝不按汇率自动折算；同币种必空） |
| to_currency | String(3) | NULL | to_amount 的币种校验快照（记账时从转入账户现值派生交易值，漂移即结构性跳过） |
| last_error | String(200) | NULL | 最近一次结构性跳过的原因；成功记账或编辑后清空；`/scheduled` 页与 agent list 披露 |
| created_at / updated_at | DateTime | 默认 now | |

出现日恒从 `start_date` 重推导（月末锥到目标月长，不漂移：1/31 → 2/28 → 3/31）；`next_due` 只是筛选缓存。调度器（`services/scheduled_txn.run_due_schedules`，`main.py` lifespan 每 60s 单实例 loop）到期自动建交易（`txn_date = 出现日`，`notes = 定时自动记账 #<规则id>`），交易插入与 next_due 推进同 commit；宕机补记上限 `SCHEDULED_CATCHUP_MAX`（默认 6）。跨币种规则每次按出现日当天汇率折算。REST `/api/v1/scheduled` CRUD；agent 前门意图 `scheduled_txn`（nodes/scheduled.py，转账货币钉转出账户、跨币种固定 to_amount、账户货币漂移结构性跳过+last_error）。生命周期：账本删除→规则连删；账户/分类被规则引用→删除被阻断（409，账户检查含 `account_id | to_account_id`）。迁移：`1bf02b9b3a28` 建表、`d8c4a2f6b9e1` 转账列。

## 关系图

```
users 1──* ledgers 1──* transactions *──1 categories
  │  │        │           │  │
  │  │        │           │  └──* accounts (account_id / to_account_id)
  │  │        │           └──* budgets 1──* budget_alerts（user_id + ledger_id + period）
  │  │        └──* chat_messages（user_id）
  │  ├──* accounts 1──* balance_adjustments（手动余额调整审计）
  │  ├──* categories
  │  └── last_ledger_id ──→ ledgers.id（当前活跃账本）
currencies（独立字典表）
```

## 要点

- 多用户多账本模型：用户 → 账本 → 交易；每个用户的活跃账本通过 `users.last_ledger_id` 跟踪。
- 所有业务表（accounts / categories / transactions / chat_messages / balance_adjustments / budgets / budget_alerts）的 `user_id` 均为 **NOT NULL**，数据按用户隔离（迁移 `a3f7c21d94e8` 已将此前 categories/transactions/chat_messages 的 NULL 全局数据回填到用户并收紧为 NOT NULL）。
- 账户名唯一性从全局唯一改为 `UNIQUE(user_id, name)`；分类为 `UNIQUE(user_id, name)`。
- 跨币种信息通过 `foreign_currency` + `foreign_currency_rate` 标记；`exchange_rate` 在交易币种与账本币种相同时为 NULL（S0 改动，此前为 1.000000）。
- 新增模型需在三处注册以被自动发现：`backend/app/main.py`（`_create_tables`）、`backend/alembic/env.py`、`backend/tests/conftest.py`（`create_tables`）。
