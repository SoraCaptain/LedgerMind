# PLAN: transactions 增加 txn_date（交易实际发生时间）

## 问题
目前交易只有 `created_at`（记账时间）。补记过去的消费（如今天记周二的支出）时，日期落在今天，导致按日期查询/统计（本周、本月、月报、预算扣减）都算错。

## 设计
- 新列 `transactions.txn_date` (DateTime, NOT NULL, indexed)：交易实际发生时间。
- `created_at` 保留，语义 = 记录录入时间。
- **所有按时间过滤/排序/分组的逻辑从 `created_at` 切到 `txn_date`**（列表、报表、月度、预算、习惯分析、agent 查询）。
- 所有创建路径接受可选 `txn_date`，缺省 = 当前时间（行为不变）。
- 分类器 prompt 增加 `date` 字段（相对日期"昨天/上周二"→绝对 YYYY-MM-DD），记账节点解析并写入；小票节点把已提取的 `date` 接上。
- Alembic 迁移：加列（nullable）→ 用 `created_at` 回填 → 改 NOT NULL → 建索引。

## 改动清单
| 文件 | 改动 |
|---|---|
| `backend/app/models/transaction.py` | +`txn_date` 列 |
| `backend/app/schemas/transaction.py` | Create/Update 可选 txn_date；Read 返回 |
| `backend/app/routers/transactions.py` | create 写入；list 过滤/排序用 txn_date |
| `backend/app/routers/reports.py` | summary/monthly 用 txn_date |
| `backend/app/agent/tools/transactions_tools.py` | record/update/query 支持 txn_date；查询过滤排序切换 |
| `backend/app/agent/tools/budget_tools.py` | 日期范围过滤切换 |
| `backend/app/agent/tools/habit_tools.py` | lookback 切换 |
| `backend/app/agent/graphs/nodes/reports.py` | 报表节点切换 |
| `backend/app/agent/graphs/nodes/transactions.py` | 记账节点解析 `data.date` → txn_date |
| `backend/app/agent/graphs/nodes/receipts.py` | 小票记账接上提取的 date |
| `backend/app/agent/graphs/classifier.py` | record_transaction data 加 date 字段说明 |
| `backend/alembic/versions/xxxx_add_txn_date.py` | 迁移 + 回填 |
| `frontend/src/routes/transactions.tsx` | 表单日期输入（默认今天）；列表显示 txn_date |
| `frontend/src/routes/dashboard.tsx` | 显示 txn_date |
| `backend/tests/test_transactions.py` | 新增 txn_date 测试 |
| `DATABASE_SCHEMA.md` | 文档更新 |

## 验证
- `cd backend && uv run pytest -v`（SQLite 全量）
- 前端 `npm run build`（tsc 通过）
- 迁移文件仅静态审查（本机无 PostgreSQL 时无法 `alembic upgrade`，用户部署时执行）
