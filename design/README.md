# design/ — 设计稿归档

**已实现功能的设计稿正本放这里。** 根目录不留副本，进行中的设计稿留在根目录、完成后再归档。

## 规矩

1. **归档时机**：带设计稿的新功能，代码全部完成且测试通过后，把最终版设计稿 `git mv` 进本文件夹；头部的"未实现/设计稿 vX"状态改为"已实现 + 归档日期"。
2. **动手前先读**：任何 fix bug / enhance feature / add new feature，开工前先读本文件夹里相关的 md，避免重复设计或与既有约定冲突。
3. **完成后同步更新**：需求交付时更新对应设计稿，保持文档与实现一致（as-built）。

## 索引

| 文件 | 主题 | 状态 |
|---|---|---|
| AGENT_DESIGN.md | LangGraph agent 架构（as-built） | 已实现，持续维护 |
| CHATBOT_AGENTS.md | 聊天管线分流流程图（前门 11 意图） | 已实现 |
| HARNESS_PLAN.md | agent 测试 harness 工程计划 | 已实现（2026-10-12 归档） |
| LEDGER_IMPORT_DESIGN.md | 外部账本导入对账（CSV/Excel，P0-P7） | 已实现（2026-10-12） |
| LEDGER_IMPORT_PLAN.md | 外部账本导入对账执行记录（P0-P7 落地过程） | 已实现（2026-10-12 归档） |
| STATEMENT_RECONCILE_DESIGN.md | 月结单 PDF 对账 | 已实现（2026-10-12 归档） |
| SCHEDULED_TXN_DESIGN.md | 定时记账（规则 CRUD + 到期自动记账 + agent/前端） | 已实现（2026-11-22 归档） |
| AA_REPAY_DESIGN.md | AA 还款（refund 冲减口径：路由 + lump 拆分 + 超领追问 + original_ref 日期信号） | 已实现（2026-11-23 归档） |
