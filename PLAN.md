# 外部账本导入对账（CSV/Excel）— 执行计划

规格：`LEDGER_IMPORT_DESIGN.md`（v2，含四条已确认评审结论）。本计划只管怎么落地，语义细节以设计稿为准。
样本验收：`~/statement-samples/wechat_china_2026.xlsx`（96 笔/9 月/CNY）、`tuantuan_2024.08.01-2026.10.08.csv`（4452 笔/26 月/5 币种）——本地 dev 库验收，绝不入生产。

## Goals

1. 聊天框上传 csv/xlsx → 确定性解析 → 复用月结单匹配内核对账 → 确认制缺漏少补
2. 逐条资金账户映射（后四位/钱包/具名）+ 合并追问 + aliases 持久化
3. 分类语义映射（精确直通 + LLM 建议 + 确认 + `Category.aliases` 持久化）
4. 大文件分块（按月/按季，倒序走，无动作块自动跳过）+ 月份直达（"只对5-7月"）
5. 前门 11 意图不动；PDF 对账路径行为零回归

## Non-Goals（设计稿 §14）

中性交易 transfer 配对、reverse-diff、支付宝专属 profile、`.xls`、导入会话持久化、前端 diff 视图。

---

## P0 — 基线确认 ✅（2026-10-09 完成）

- [x] `cd backend && uv run pytest -q`：**747 passed, 6 skipped**（18 warnings 为既有 asyncio-mark 误标，非本特性引入）；`scripts/eval_results/` 基线 5 份在（ds-flash×3 最新 20261009-1646、ds-v4-pro、local-nothink）
- [x] csv 死路实测（两层）：① `/upload` 对 csv 直接 **422「无法解码为图片」**（Image.open 分支，死在 router，活不到 agent）→ P1 挂点；② 手工绕过 upload、file_path 直指 csv → `extract_pdf_text` 抛 pymupdf `FileDataError`（节点内未捕获）→ P4 挂点。设计稿 §2 已同步修正。

## P1 — 文件链路：csv/xlsx/xls 进得来 ✅（2026-10-09 完成）

改动：`routers/upload.py`（文档类分支泛化：`DOC_MAX_BYTES`/magic 校验/`_MIME_BY_EXT`，`PDF_MAX_BYTES`→`DOC_MAX_BYTES` 重命名连带 2 处测试引用）、`pyproject.toml`+`uv.lock`（openpyxl）、`frontend/src/routes/chat.tsx`（`isDocFile` 判定/accept/📄📊 chip 双格式/占位文案）、`nodes/ledger_import.py`（新：stub 节点）、`nodes/statements.py`（顶部扩展名分流 +5 行）。
测试：`tests/test_upload_tabular.py` 13 例（存取/magic 拒收/空 MIME csv/无扩展名取 MIME/413/txt 拒/node 分流证明不经 PDF 管线/runtime e2e 占位回复且不 park pending/删消息清文件）；`chat.test.tsx` +2 例（csv 发 file_path、📊 账单文件 chip）。
验收：后端 767 passed 全绿；前端 tsc + 59 tests 全绿。真实浏览器手测待用户环境验证。

## P2 — 解析层 `services/tabular_import.py`（2-3 天，纯函数无 DB）

- [ ] 编码级联（utf-8-sig/utf-16/gbk）+ 表头定位（前 20 行扫描）
- [ ] wechat_pay profile：serial 日期（保时分秒）、金额列头币种、中性交易按交易类型（红包提现≠收入！）、收入行 `支付方式=/` + `已存入零钱` → 零钱、退款/关闭行跳过
- [ ] LLM schema 映射：IMPORT_SCHEMA_MAP_PROMPT + 输出校验（索引越界/金额列非数值比例 → 拒收）
- [ ] 中文币词表（港币→HKD…，未收录 → uncertain 不猜）
- [ ] 产出 `NormalizedStatement`（period 推导、`StmtEntry.raw` 带源字段）+ 分块切分（按月/按季边界）
测试：`tests/test_tabular_import.py` 全量（设计 §12.1），两个真实样本文件直接当 fixture 读（路径外置 env，CI 无样本则 skip）。

## P3 — 两个小手术（1 天，各自独立可合）

- [ ] `reconciliation.py`：`match_statement` 拆 `reverse_diff_account_ids` 参数（默认 None；PDF 调用方传原值，行为回归断言）
- [ ] `models/category.py` + alembic migration：`Category.aliases` JSON 列（对齐 accounts.aliases；`RUN_INTEGRATION=1` 升级/回滚冒烟）
测试：`tests/test_reconciliation.py` 增补 + migration 冒烟。

## P4 — 节点主体：不分块全流程（3 天）

`agent/graphs/nodes/ledger_import.py`（新）状态机：报告 → actions（复用 `_parse_actions` 扩 `补YYYY-MM`）→ 执行（`_record_missing` 改造为逐条 account/ledger/category）。

- [ ] 账户映射：后四位 endswith 唯一命中 / `_resolve_account` 四层 / 收入行特例 / 不计入账户→off_book
- [ ] 合并追问：`N=账户名|新建|跳过` 解析器、坏语法退化单问、asked_count≥3 放弃落未核对
- [ ] 用户指认 → `accounts.aliases` 持久化；新建默认值（钱包→wechat 型、卡→number 存后四位）
- [ ] ledger 解析复用 `_resolve_statement_ledgers` + ledger stage
- [ ] 报告格式（设计 §9.1）+ 确认制执行 + 每笔回显 #ID
测试：`tests/test_ledger_import_node.py`（设计 §12.2 的非分块部分：全流程落库断言、后四位三分支、追问语法、aliases 持久化重导免问）。
验收：微信样本（mock LLM 的 schema 路径 + 真 LLM 各跑一遍）96 笔对账 + 补记正确。

## P5 — 分类映射（1 天）

- [ ] 精确同名 CI 直通 → CATEGORY_MAP_PROMPT 一次建议（同 type 白名单校验，防幻觉）→ 确认轮（「确认」/`N=分类|跳过`，超限全按不映射不阻塞）
- [ ] `categories.aliases` 持久化（冲突拒绝不静默改绑）；补记 category 落库
测试：§12.2 分类映射全部分支。
验收：团团样本 蔬菜/水果→餐饮 映射生效且重导直通。

## P6 — 分块 + 月份直达 + 批量汇率（2 天）

- [ ] 触发（>500 行）→ 粒度追问（按月/按季/直接范围）→ 倒序逐块（报告→actions→「继续/停」导航）
- [ ] 无动作块自动跳过合并一行；TTL 断点恢复 = 重解析 + 幂等跳过（无持久化游标）
- [ ] 月份直达语法（三处认：粒度回答/导航/附言；裸月份取最近、无效回跨度、显式范围正序、小文件同样过滤）
- [ ] `exchange_rate.py` + timeseries 批量（按块一次拉币种对；失败落"未核对（历史汇率不可得）"不硬折算）
测试：§12.2 分块/直达/timeseries 全部分支。
验收：团团样本全程走通（挑 2-3 块 + 一段 5-7 月直达），断点恢复手工演练（>TTL 后重发）。

## P7 — 前门与收尾（1 天）

- [ ] INTENT_PROMPT parse_statement 描述 +「导入账单/账本文件（CSV/Excel）」→ `eval_classifier.py --models ds-flash --compare` 不回退才合入
- [ ] 全量 `uv run pytest -q` + `RUN_INTEGRATION=1 tests_integration`；前端手测上传/发送/chip/删除
- [ ] 文档：AGENTS.md 落点段落（入口/配置/样本命令）、设计稿标记已实现

## 风险与对策

| 风险 | 对策 |
|---|---|
| 账户映射写错账户 | 自动映射仅后四位唯一命中 + 四层解析；一切写入确认制 + 报告回显映射表 |
| LLM schema/分类映射幻觉 | 输出白名单校验（列索引/分类名/type），非法即拒/按跳过 |
| 分块状态机复杂度（stage 最多：chunk_size→account_map→category_map→ledger→块循环） | 全部 stage 走现有 pending/resume 机制，payload 自带 stage 与游标；P4 先做不分块路径再叠加 |
| 团团 4452 行性能 | 解析纯代码；匹配一条窗口查询；补记批量 commit；timeseries 每块一次 |
| 多会话并发踩 backend | 每阶段独立 commit（commit-gate 流程），改动面集中在两个新文件 |

## 里程碑对齐

P1+P2 结束 → 可演示"上传解析出条目数"；P4 结束 → 微信账单全流程可用（最小可用版）；P6 结束 → 团团全量可用；P7 → 合入。
