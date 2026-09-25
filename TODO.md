# TODO — adjustment 交易

- [x] 枚举：TransactionType / CategoryType 加 adjustment
- [x] account_balance.py：flows 加 adjustment 项 + record_balance_adjustment 助手
- [x] REST adjust-balance 走助手（422：零差额 / 无活跃账本）
- [x] agent adjust 工具走助手（响应加 transaction_id）
- [x] schema：adjustment 允许负金额（正值校验移入 model_validator）
- [x] ledger 创建种子类别加「调整」
- [x] frontend：TypeBadge/金额色/筛选/signedAmount/编辑负数放行
- [x] 文档：DATABASE_SCHEMA.md / AGENTS.md
- [x] 测试：新增 test_adjustment_txn.py（14 用例）+ 更新 test_accounts/conftest；241 passed
