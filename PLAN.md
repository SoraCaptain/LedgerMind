# Plan — 余额调整记为 adjustment 交易

## 目标

账户余额调整（`/accounts/{id}/adjust-balance` + agent `adjust_account_balance_tool`）的差额
以一笔 **type=adjustment、category=调整** 的 transaction 记录，出现在交易列表中，
并计入账户可见余额。

## 核心设计（已定）

调整从「直接改 `accounts.balance`」改为「创建 adjustment 交易，由 transaction flows 计入余额」：

- `accounts.balance` 只保留 opening + 历史调整（不再被新调整修改）
- `transaction_flows()` 新增 adjustment 有符号求和项
- `current_balance = accounts.balance + flows（含 adjustment）` → 数学上与旧行为等价
- 删除 adjustment 交易即自动回滚余额（flows 重算）
- `BalanceAdjustment` 审计日志保留，previous/new 语义改为**可见余额**快照
- 调整差额按 base（ledger currency）计，currency=base_currency、exchange_rate=None
  ——与旧实现「盲加到 balance」的数学完全一致，不引入汇率抓取

## 改动清单

| # | 文件 | 改动 |
|---|------|------|
| 1 | `models/transaction.py` | `TransactionType.adjustment` |
| 2 | `models/category.py` | `CategoryType.adjustment` |
| 3 | `services/account_balance.py` | flows 加 adjustment 项；`record_balance_adjustment()` 助手（get-or-create 调整类别、建 txn+审计、不改 balance） |
| 4 | `routers/accounts.py` | adjust-balance 走助手；无活跃 ledger → 422 |
| 5 | `agent/tools/accounts_tools.py` | adjust 工具走助手；响应加 transaction_id、去掉 stored_* |
| 6 | `schemas/transaction.py` | adjustment 允许负数金额（正值校验移入 model_validator） |
| 7 | `agent/graphs/nodes/ledgers.py` | 默认类别加（"调整", adjustment） |
| 8 | frontend `dashboard.tsx` / `transactions.tsx` / `account-detail.tsx` | TypeBadge/金额色/筛选加 adjustment；signedAmount 对 adjustment 原样返回（金额自带符号） |
| 9 | `DATABASE_SCHEMA.md` / `AGENTS.md` | 枚举值 + 语义说明 |
| 10 | tests | 更新 stored_* 断言 + 跨测试清理（工具测试会持久化 txn）；新增 REST/回滚/负数/422 用例 |

## 不做

- 不加 DB 迁移（type 列是 VARCHAR(20)，无 CHECK 约束）
- 不改收入/支出报表（均按 type= 精确过滤，adjustment 天然不进收支统计）
- 前端手动新增表单不加 adjustment 选项（走账户页/agent 调整）
