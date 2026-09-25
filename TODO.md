# TODO — Integration Tests

- [ ] pyproject: 注册 `integration` / `llm` markers
- [ ] tests_integration/conftest.py:门控 + Postgres 生命周期 + TRUNCATE + runtime 重置 + FakeLLM helper
- [ ] test_db_migrations.py:alembic head + 表断言
- [ ] test_api_postgres.py:REST 全链路(txn_date 回填 / reports/monthly / 双用户隔离)
- [ ] test_agent_mock_llm.py:HITL 缺金额 resume、货币不匹配、新用户 bootstrap
- [ ] test_signal_webhook.py:webhook agent 路径 + legacy fallback
- [ ] test_agent_llm_real.py:真实 vLLM 场景
- [ ] 验证:无 RUN_INTEGRATION → skip;B/D 层全绿;C 层跑通
- [ ] 更新 AGENTS.md 测试章节
