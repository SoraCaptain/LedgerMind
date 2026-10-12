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

## P2 — 解析层 `services/tabular_import.py` ✅（2026-10-09 完成）

- [x] 编码级联（utf-8-sig → utf-16 **仅限 BOM** → gbk；utf-16 裸解码器会吞 GBK 文件，实测教训）+ 表头定位（前 20 行扫描）
- [x] wechat_pay profile：serial 日期（openpyxl from_excel，保时分秒）、金额列头币种（金额(元)→CNY/HK$→HKD，未知币种拒收）、中性交易仅按交易类型（红包提现=真实收入入零钱，微信摘要口径：收入22含提现2、中性仅转入零钱通1）、退款/关闭行跳过、收入行 `支付方式=/`+已存入零钱/已到账→零钱
- [x] LLM schema 映射：IMPORT_SCHEMA_MAP_PROMPT（prompts.py）+ 结构化校验（列索引范围/direction_map 枚举/金额列数值比例 ≥0.6，拒收→「无法确定列含义」）
- [x] 中文币词表（37 键→13 币种，未收录 → currency_missing 不猜）
- [x] 产出 NormalizedStatement（period 推导、StmtEntry.raw 带源字段含 txn_dt/account_label/category/ref）+ split_chunks 按月/按季切分（ oldest→newest，空月跳过）
- [x] 附带修复（独立 bug，与 P2 无关）：suggestions 时间炸弹——`_fetch_groups` 回看窗用真实 utcnow，固定时钟测试今天 12:00 起滑出 90 天窗；now_utc 注入贯穿 _get_groups_cached 全链（4 处调用点），生产行为不变
测试：`tests/test_tabular_import.py` 28 例（编码×5 含偶数长 GBK 钉住 BOM 门、wechat 规则×6 含商品列独立保留/负索引哨兵、epoch 锚 25569=1970-01-01、schema 校验拒收×4 含 date_format 类型、真实样本×2：微信 96→95+1中性、团团 4452 全解析 5 币种 26 月块）；金额比较用 Decimal 字面量（float 17.1 ≠ Decimal("17.1") 坑）。
验收：全量 803 passed 全绿。

## P3 — 两个小手术 ✅（2026-10-09 完成，各自独立可合）

- [x] `reconciliation.py`：`match_statement` 拆 `reverse_diff_account_ids` 参数（默认 None=不产出 reverse-diff；账户降级仍由 `stmt_account_ids` 单独控制）；PDF 调用方显式传原集合保持行为不变
- [x] `models/category.py` + alembic `b9e2f4a6c8d1`：`Category.aliases` JSON 列（对齐 accounts.aliases，无 backfill）；migration 冒烟（scratch 库 upgrade→downgrade→re-upgrade，json 类型验证）全过
测试：`test_reconciliation.py` +1 新例（渠道账单 caller 形状：demotion 开、reverse-diff 无）+ 3 处既有 reverse-diff 测试改传新参数（PDF caller 形状）；`test_categories.py` +1 aliases round-trip。
验收：全量 811 passed 全绿；postgres 容器内 migration 冒烟通过。

## P4 — 节点主体：不分块全流程 ✅（2026-10-09 完成）

`agent/graphs/nodes/ledger_import.py`（替换 P1 stub，~700 行）状态机：parse（park 复用免重复 LLM）→ account_map（合并追问）→ ledger → 报告 → actions。

- [x] 账户映射：后四位 endswith 唯一命中 / **alias 精确命中优先于后四位歧义**（用户指认过的知识压过尾号多命中）/ `_resolve_account` 四层 / 收入行零钱特例 / 不计入→off_book 优先
- [x] 合并追问：`N=账户名|新建|新建不计入|跳过` 解析器、单项时裸答退化、asked≥3 放弃落未核对
- [x] 用户指认 → `accounts.aliases` 持久化（重导免问，实测验证）；新建默认值（钱包→wechat 型、卡→number 存后四位+去括号名、不计入→off_book）
- [x] ledger 解析复用 `_resolve_statement_ledgers` + ledger stage
- [x] 报告（设计 §9.1）+ 确认制执行 + 每笔回显 #ID + 中性交易/未核对/跳过账户分行；`补YYYY-MM` 月度语法；明细截 50 + 按月汇总
- [x] 附带修复：`StmtEntry.date` 从未由 tabular parser 填写（PDF normalize 的职责）——match_statement 会炸，两处 ctor 补 `date=dt.date()`；排除 excluded 行的标签也参与映射（P6 transfer 配对需要，跳过要被记住）
- [x] tabular_import 拆两阶段（`prepare_tabular` → LLM 映射 → `parse_prepared`）使异步节点干净注入 LLM；csv 读包 OSError；agent/config +3 旋钮
测试：`tests/test_ledger_import_node.py` 14 例（全流程落库断言 account/ledger/category NULL/txn_date 时分秒/notes 单号尾、后四位唯一/多命中/零命中、追问语法含新建+跳过、alias 持久化重导免问、ledger 追问轮、月度语法、改A+填B（金额修正+base 联动）、忽略混用护栏、LLM 映射路径、fail-closed×2）；P1 的 3 个 stub 断言同步更新为真行为。
验收：真实微信样本 96→95 笔端到端：5 支付账户**零追问全自动**（钱包名直配+双卡后四位），报告+全部补记 95 笔落库（时分秒保留、账户正确）。全量 829 passed。

## P5 — 分类映射 ✅（2026-10-09 完成）

- [x] 精确同名 CI 直通（含 **alias 直通**——确认持久化后的重导免问；同 type 约束：支出源永不映到收入分类），不过 LLM 不问
- [x] CATEGORY_MAP_PROMPT 一次建议（同 type 白名单校验，幻觉目标/类型不符 → null；**响应用 _safe_json 解析**——裸 json.loads 会被 markdown 围栏坑成全 null）
- [x] 确认轮（「确认」/`N=分类名|跳过`/「都不映射」，asked≥3 放弃不阻塞主流程；跳过/不映射不持久化——重导时该源重新建议，预期行为）
- [x] `categories.aliases` 持久化（同用户另一分类已占名/别名 → 拒绝不静默改绑）；补记 category_id 落库、未映射→NULL；报告 🏷 行；payload/re-park 全链携带 category_map
测试：+5 例（直通免 LLM（schema 调用计数=1）、LLM 建议+确认持久化+重导直通+借出 NULL、逐条改写+alias 冲突拒绝、超限放弃、幻觉目标/类型不符按 null）。
验收：真 LLM（deepseek-flash）团团 47 源分类 → 7 直通 + 33 建议（蔬菜/水果/买菜→餐饮、年终奖→工资、银行利息→利息；借出/还款保守 null）。全量 854 passed。
- [x] **P5b 源账本映射（用户点名追加）**：Ledger.aliases 新列（migration `c3f8d2e4a9b6`，冒烟过，dev 已升）+ 同名/别名直取 → 合并追问（映射/新建[众数币种]/跳过回退币种）→ 指认持久化；币种解析降为回退路径；报告 📊/⏭️ 行；notes 原账本留档（schema 映射 +ledger_col 角色）；修复 resume 链 bug（ledger_map/币种轮 carry 缺 category_proposals:[] 导致分类轮重建重弹）。+7 例（同名直取+跳过回退、新建持久化重导直通、原分类/原账本 notes 断言、微信默认×3：账单默认落账本/源账本名微信/目标不存在回退）。**微信账单必问规则（用户定；先实现过「默认进人民币日常」，用户否决改为必问）**：wechat_bill 每次列出同币种账本问用户（唯一也问），asked 超限放弃；源账本名「微信」走常规问询。
⚠️ 环境坑入记忆：本 shell 残留 MODEL_NAME=Qwen 覆盖 backend/.env，直调 get_text_llm 需显式 MODEL_NAME=deepseek-flash；dev postgres 已升 c3f8d2e4a9b6。

## P6 — 分块 + 月份直达 + 批量汇率 ✅（2026-10-09 完成）

- [x] 触发（行数 > `import_chunk_trigger_rows`，默认 500）→ 粒度追问（按月/按季/直接范围）；块边界自然月/季，倒序走，显式范围正序
- [x] 无动作块自动跳过（合并一行 `已自动跳过 N 个无需处理的块`）；导航 stage=chunk_nav（「继续/下一块」前进、「停/到此为止」收尾汇总、月表达式跳转）；「忽略」= 当前块丢弃前进
- [x] 月份直达语法（`parse_month_range`，三处认：粒度回答/导航/附言）：`YYYY-MM`/`N月`/`N-M月`/`YYYY年N月`/跨年 wrap（11-1月）/带前缀词；裸月取跨度内最近；无效/越界回报实际跨度；附言命中范围免粒度问；≤阈值小文件同样过滤条目（重推导 period）；lookaround 防数字粘连（2026-03 不被 6-0 咬）
- [x] TTL 断点恢复 = 重发文件重走（文件级映射 alias 直通免问）+ 已补记块全 matched 自动跳过，无持久化游标（实测验证）；「忽略」的块重走再现（预期）
- [x] `get_rate_series`（frankfurter timeseries，**follow_redirects=True**——.app 域 301 到 .dev，不跟随必挂）；补记按（币种，账本币种，月）一次拉 series，per-entry 取 ≤ 日期最近日；series 失败 → 该笔不补记落「历史汇率不可得」（同币种零汇率）
测试：+8 例（粒度问+倒序+继续+停收尾汇总、无动作块自动跳过、范围直达正序、附言免粒度问、小文件范围过滤、导航跳转+无效月、批量汇率成功[1 次调用/月+精确 rate/base]与失败落未核对、TTL 重发幂等跳过）。
验收：真实团团样本（4452 笔）附言「只对 2026-08 到 2026-09」→ 文件级映射轮 → 块报告 → 全部补记 82 笔（61 按映射分类/21 未分类三态文案）→ 停收尾。全量 874 passed。

## P7 — 前门与收尾 ✅（2026-10-12 完成）

- [x] INTENT_PROMPT parse_statement 描述 +「账单/账本导出文件（CSV/Excel…）或导入账本」→ eval（ds-flash，89 case）：首轮 88/89（唯一 miss `qacc-types` 重跑复现 89/89，确系采样 flaky 非描述引起）；基线 85/85（85 case）→ 89/89（89 case，另一会话加了 case），无回退
- [x] 全量 `uv run pytest -q`：**879 passed**；`RUN_INTEGRATION=1 tests_integration`：7 failed 均为既有失败（stash 对照验证：另一会话 transfer/tracing 领域，与本特性无关）；前端上传/chip/删除已有测试覆盖（P1）
- [x] 文档：AGENTS.md 导入管线段落（入口/映射层/分块/微信必问/红包提现）+ 3 个 IMPORT_* 旋钮入 env 表；设计稿移入 `design_md/`（跟随另一会话的归档）并标记已实现

## 特性完成 ✅ P0-P7 全部落地（2026-10-09 ~ 10-12）。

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
