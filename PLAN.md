# Plan — Reports 页币种化：summary / monthly / balance

## 问题

`base_amount` 以账本货币计，summary/monthly 跨账本直接累加导致不同币种数字混加；
balances 图表把不同币种账户混在一张图里。

## 方案（用户选定，两轮）

**Reports 页统一币种选择器（存 localStorage）：**

- 「所有」（默认）：两表各一张，全部币种折算成 **HKD**（默认，可在旁边的
  「折算为」下拉切换）实时汇率显示；summary 卡片仍按币种分组展示明细。
- 具体币种：两表只显示该币种数据（monthly= 该币种序列，balances= 该币种
  账户），不折算。

**端点：**
- summary：按币种分组 + `display_currency` 折算单组
- monthly：`{year, series:[{currency, months[12]}]}` + `display_currency` 折算单序列
- balance：`currency` 过滤 + `display_currency` 把各账户余额折算（保留 default_currency）

**汇率源：** frankfurter 主 + open.er-api 备（覆盖 TWD 等 frankfurter 不支持的
币种，免 key），共享 1h 缓存；两源皆失败 → 503。

## 改动清单

| # | 文件 | 改动 |
|---|------|------|
| 1 | `backend/app/schemas/transaction.py` | 新增 `TransactionSummaryByCurrency(groups=[...])`，`TransactionSummary` 语义改为单币种组 |
| 2 | `backend/app/routers/reports.py` | `get_summary` 按 `tx.base_currency` 聚合，返回 `{"groups": [...]}` |
| 3 | `backend/tests/`（transactions / off_book_accounts / adjustment_txn）+ `tests_integration/test_feature_matrix.py` | 适配 groups 响应 |
| 4 | `frontend/src/routes/dashboard.tsx`、`reports.tsx` | 循环 `summary.groups` 渲染卡片，币种后缀在值里 |

## 不做

- `/reports/monthly` 跨账本混合币种问题（图表类展示，需另行设计，本 diff 不动）
- 跨币种折算汇总（方案 B）
- DB 迁移（无 schema 变更）
