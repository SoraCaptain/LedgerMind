# LedgerMind 数据库表结构

共 **6 张表**，模型定义位于 `backend/app/models/`。表由 `main.py` lifespan 自动创建（`Base.metadata.create_all()`），Alembic 仅用于迁移历史。

## 1. `users` — 用户

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| phone | String(50) | unique, NOT NULL, index | Signal 发送者号码 |
| name | String(100) | nullable | |
| base_currency | String(3) | NOT NULL, 默认 "HKD" | 用户本位币 |
| last_ledger_id | Integer | nullable | 软引用 → `ledgers.id`（当前活跃账本） |
| created_at | DateTime | 默认 utcnow | |

## 2. `ledgers` — 账本

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| owner_id | Integer | FK → `users.id`, NOT NULL, index | |
| name | String(100) | NOT NULL | UNIQUE(owner_id, name) |
| currency | String(3) | NOT NULL | 创建后不可变（immutable） |
| created_at | DateTime | 默认 utcnow | |

## 3. `accounts` — 账户

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| name | String(100) | unique, NOT NULL | |
| type | Enum(AccountType) | NOT NULL | credit_card / debit_card / alipay / wechat / cash / bank / savings_card / investment / other |
| default_currency | String(3) | NOT NULL, server_default "CNY" | |
| balance | Numeric(12,2) | NOT NULL, 默认 0.00 | |
| notes | Text | nullable | |
| created_at | DateTime | 默认 utcnow | |

## 4. `categories` — 分类（per-user）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| user_id | Integer | FK → `users.id`, nullable, index | NULL = 全局默认分类 |
| name | String(100) | NOT NULL | UNIQUE(user_id, name) |
| type | Enum(CategoryType) | NOT NULL | expense / income / transfer |
| created_at | DateTime | 默认 utcnow | |

分类按用户隔离；新用户首次创建账本时按用户播种默认分类。

## 5. `currencies` — 币种

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| code | String(3) | unique, NOT NULL, index | ISO 4217，如 HKD / CNY / USD |
| name | String(100) | NOT NULL | |
| created_at | DateTime | 默认 utcnow | |

## 6. `transactions` — 交易（核心表）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
|---|---|---|---|
| id | Integer | PK, index | |
| type | Enum(TransactionType) | NOT NULL | expense / income / transfer |
| user_id | Integer | FK → `users.id`, nullable, index | |
| ledger_id | Integer | FK → `ledgers.id`, NOT NULL, index | 交易属于账本 |
| category_id | Integer | FK → `categories.id`, nullable | |
| account_id | Integer | FK → `accounts.id`, NOT NULL | 支出/收入账户 |
| to_account_id | Integer | FK → `accounts.id`, nullable | 仅 transfer 用的目标账户 |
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
| created_at | DateTime | 默认 utcnow | |

## 关系图

```
users 1──* ledgers 1──* transactions *──1 categories
  │                        │  │
  │                        │  └──* accounts (account_id / to_account_id)
  └── last_ledger_id ──────┘
currencies（独立字典表）
```

## 要点

- 多用户多账本模型：用户 → 账本 → 交易；每个用户的活跃账本通过 `users.last_ledger_id` 跟踪。
- 分类按用户隔离（`(user_id, name)` 唯一，`user_id = NULL` 为全局默认）。
- 跨币种信息通过 `foreign_currency` + `foreign_currency_rate` 标记；`exchange_rate` 在交易币种与账本币种相同时为 NULL（S0 改动，此前为 1.000000）。
- 新增模型需在三处注册以被自动发现：`backend/app/main.py`（`_create_tables`）、`backend/alembic/env.py`、`backend/tests/conftest.py`（`create_tables`）。
