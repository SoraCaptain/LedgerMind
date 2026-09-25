# TODO: txn_date column

- [x] model + schema
- [x] router (create/list) + reports router
- [x] agent tools (transactions/budget/habit)
- [x] graph nodes (transactions/receipts/reports) + classifier prompt (date 字段 + 今天日期上下文)
- [x] alembic migration (b8e5dc879208, backfill from created_at)
- [x] frontend (transactions 表单+列表 / dashboard)
- [x] tests (3 new, hermetic) + docs (DATABASE_SCHEMA.md / AGENTS.md)

验证：pytest 204 passed（7 个失败为改动前已存在：本机 BASE_CURRENCY=HKD + 无汇率网络）；`npm run build` 通过。
待用户在有 PostgreSQL 的环境执行：`cd backend && uv run alembic upgrade head`
