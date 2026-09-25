# Integration Test Plan

## 目标

为 LedgerMind backend 建立独立集成测试层,与现有 SQLite 单元测试(`tests/`)隔离。

## 范围(用户确认:全按默认)

| 层 | 内容 | LLM | 文件 |
|---|---|---|---|
| B | Alembic 迁移 + REST API + Agent graph/runtime + mock LLM,跑在真实 PostgreSQL | FakeLLM | `tests_integration/test_db_migrations.py` `test_api_postgres.py` `test_agent_mock_llm.py` `test_signal_webhook.py` |
| C | 真实 vLLM 全链路(bootstrap / HITL / 多轮) | 真实 | `test_agent_llm_real.py` |
| D | Signal webhook 入站模拟(不发送真 Signal) | 两者 | `test_signal_webhook.py` |

## 关键设计

1. **目录**: `backend/tests_integration/`(不在 `testpaths=["tests"]` 内,默认 `uv run pytest` 不跑)
2. **门控**: `RUN_INTEGRATION=1` 才收集执行,否则全部 skip(带说明)
3. **数据库**: 每次会话 DROP/CREATE `ledgermind_test`(env `INTEGRATION_DATABASE_URL` 可覆盖,默认 `postgresql://ledger:ledger@localhost:5432/ledgermind_test`),schema 由 `alembic upgrade head` 建立(顺带验证迁移);每个测试后 TRUNCATE RESTART IDENTITY CASCADE
4. **引擎替换**: conftest 在导入任何 app 模块前设 `DATABASE_URL` 并替换 `app.database.engine/SessionLocal`(沿用 `tests/conftest.py` 的手法,指向 Postgres)
5. **agent_runtime 隔离**: 每测试清 `_pending`/`memory_managers`、重建 graph(B 层需重建以拾取 FakeLLM patch)
6. **LLM**: B 层 patch `app.agent.graphs.classifier.get_text_llm`(handler 节点本身不调 LLM);C 层先探测 `LLM_API_URL/models`,不可达则 skip
7. **汇率**: frankfurter.app 不可达 → patch `get_rate`(在 `app.agent.graphs.nodes.transactions` 与 `app.services.exchange_rate` 两处);REST 层 foreign-currency 测试用 manual_rate
8. **Signal 回复**: conftest 置 `SIGNAL_PHONE_NUMBER=""` → `_send_signal_reply` 仅记日志,无副作用
9. **MemoryManager SQLite**: 置 `MEMORY_DB_PATH` 指向临时目录,不污染 repo
10. **markers**: pyproject 注册 `integration` / `llm`;C 层断言只看 DB 状态 + intent + `_pending` 结构

## 场景(优先级序)

1. Alembic 从零升 head,10 张表存在 ✅(=B6)
2. REST: 建 user/ledger/account → 记账(含 txn_date 回填、JSONB item_lines、foreign_currency)→ /reports/monthly 按 txn_date 分组 ✅(=B4)
3. REST: 双用户 last_ledger_id 切换隔离 ✅(=B5)
4. FakeLLM runtime: 缺金额 → interrupt → resume "50" → 落库 ✅(=B1)
5. FakeLLM runtime: 货币不匹配 ①→输汇率→确认 → 落库带 foreign_currency_rate ✅(=B2)
6. FakeLLM runtime: 新用户 → 软提示 → 建账本 → categories 播种 → 记第一笔 ✅(=B3)
7. Webhook: agent 路径(FakeLLM)→ 落库;legacy fallback(mock classify_message)
8. 真实 LLM: bootstrap + HITL 记账 + 查询(C 层,DB 状态断言)

## 运行方式

```bash
cd backend
uv run pytest                                    # 单元测试,不变
RUN_INTEGRATION=1 uv run pytest tests_integration -v          # B+D 层
RUN_INTEGRATION=1 uv run pytest tests_integration -m llm -v   # C 层(需 vLLM)
```

服务前置:`docker compose up -d postgres`(+ vLLM 可达,仅 C 层)。服务未起 → skip 并说明,不 error。
