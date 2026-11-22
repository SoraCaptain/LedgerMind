# 定时记账 — 设计稿

状态：已实现（2026-11-22 归档）。as-built 与实现一致；细节以代码与 DATABASE_SCHEMA.md §12 为准。

## 目标

1. 管理定时记账规则（CRUD）：金额、周期（每日/每周/每月/每季度/每年，默认每月）、支出账户、账本、货币、指定日期（记账日锚点）、标题、分类、收支类型（默认支出）——全部可改、可删。
2. 到期自动记账：过了记账日锚点后，系统周期性自动创建交易。
3. Agent 全量支持：新建（缺账本时按货币规则走跨账本/切账本 HITL）、查询/罗列、修改、删除。
4. 前端页面 `/scheduled`：列表 + 新建 + 编辑 + 删除，周期用下拉框。

## 非目标

- 暂停/启用开关——删除即停。
- 自动记账后的推送通知（Signal/前端提醒）。
- 多实例部署的调度互斥（当前单副本部署；单 asyncio 任务调度，见「自动执行」）。
- 定时规则的汇率手动锁定——跨账本规则每次记账按记账日当天汇率折算（≈ 披露语义同普通记账）。

（v1 曾把「转账类定时规则」列为非目标；应用户需求于 2026-11-22 补齐，见「转账规则」节。）

## 数据模型 — `scheduled_txns`（新表）

`app/models/scheduled_txn.py` → `ScheduledTxn`：

| 列 | 类型 | 说明 |
|---|---|---|
| id | PK | |
| user_id | FK users.id NOT NULL | 规则属于用户 |
| ledger_id | FK ledgers.id NOT NULL | 记入哪本账（用户口径的「支出账本」） |
| account_id | FK accounts.id NOT NULL | 支出/收入账户 |
| category_id | FK categories.id NULL | 可选分类 |
| type | varchar(10) | expense\|income，默认 expense |
| title | varchar(120) NULL | 空 → 记账时默认「定期支出/定期收入」 |
| frequency | varchar(10) | daily\|weekly\|monthly\|quarterly\|yearly，默认 monthly |
| amount | Numeric(18,4) NOT NULL | > 0 |
| currency | char(3) NOT NULL | 规则货币（不强制等于账户货币，与普通支出一致） |
| start_date | Date NOT NULL | 指定日期 = 周期锚点（创建默认今天） |
| next_due | Date NOT NULL | 服务端派生，客户端只读 |
| created_at / updated_at | DateTime | |

新模型按仓库惯例在 **三处** 登记：`main.py _create_tables`、`alembic/env.py`、`tests/conftest.py create_tables`。Alembic 迁移手写单表 create（本地 PG 在跑，autogenerate 核对）。

## 周期语义（行为钉死）

- 出现日序列 **从锚点推导，永不漂移**：`occurrence(k)` = daily → `anchor + k` 天；weekly → `anchor + 7k` 天；monthly → 「anchor 月+k」的 `min(anchor.day, 当月天数)`；quarterly → 「anchor 月+3k」同钳；yearly → 「anchor 年+k」同钳（2/29 → 2/28）。1/31 月规则：1/31 → 2/28 → **3/31**（钳制不累积漂移）。
- `compute_next_due(anchor, today)` = 序列中 **严格晚于 today** 的第一个出现日（自 k=0 向上扫描，封顶 1500 次防死循环）：锚点在未来 → 首记在锚点当天；锚点是今天或过去 → 首记在下一个出现日（创建时不追溯补记）。「今天/星期N」判断基准：**`USER_TIMEZONE` 时区的当前日期**（与导入管线墙钟约定一致）。
- 调度推进 = 用锚点序列重算（`next_from(anchor, freq, after=刚记的出现日)`），**不做迭代步进**——存 next_due 只为快速筛选，真相永远从 start_date 重推导。
- 编辑：amount/account/ledger/currency/title/category/type 只影响未来记录；**frequency 或 start_date 变更 → 重算 next_due**（同上公式，以新锚点起算）。
- 删除规则不动已生成的交易（它们是普通交易，走正常删改流程）。

## 引用生命周期（防悬空 FK）

- **账本删除**：规则随账本连删（mirror budgets）——REST `routers/ledgers.py` delete 与 agent `delete_ledger_tool` 同步加。
- **账户删除**：被任何规则引用则阻止（mirror `del_acc.has_txns`）——agent `delete_account_node` 的阻断计数与 REST/工具删除路径同步加。
- **分类删除**：被规则引用 → 409 阻止（mirror categories.py 对交易的 409；category_id 不置 NULL，与交易语义完全一致）。

## 自动执行（调度器）

`app/services/scheduled_txn.py`：
- `run_due_schedules(now=None) -> int`：today = `USER_TIMEZONE` 当前日期；查 `next_due <= today` 的规则（全用户）。对每条：从 next_due 起逐个出现日补记，每次出现：
  - 建 Transaction：type/ledger/account/category/title/amount/currency 同规则；`txn_date = 出现日 date-only（00:00）原样入库`（导入管线 `to_storage_utc` 的 date-only 透传约定）；`notes = "定时自动记账 #<规则id>"`（可追溯）；
  - base 折算复用 `_compute_base`（`app/agent/tools/transactions_tools`，带 on_date=出现日的历史汇率；同币种无需汇率）；
  - **交易插入与 next_due 推进在同一个 commit**（原子：崩溃前 = 都没发生，重试；崩溃后 = 都已完成）；
  - 汇率获取失败（RateFetchError）：本 tick 跳过该出现日不推进，下 tick 重试；错过数 **无状态推导**（`[next_due, today]` 区间内的出现日个数，重启不清零），超过 `SCHEDULED_CATCHUP_MAX`（settings 旋钮，默认 6）丢弃最旧的出现日（日志留痕）。**永久无该币对的规则**：每 tick 重试，累计错过超上限后按月逐个丢弃至只剩上限内——规则不永久卡死，也不会旧账刷屏。
- 补记上限 6 个周期（`SCHEDULED_CATCHUP_MAX`，app/core/config.py settings 环境旋钮，仓库惯例）：调度器宕机数月时不刷屏旧账。
- 接线：`main.py` lifespan 启动 `asyncio.create_task(_scheduled_loop())`，**任务引用挂在模块级变量**（防 GC），每 60s（常量）`asyncio.to_thread(run_due_schedules)`，异常仅记日志；启动后首 tick 即覆盖宕机期；关闭时 cancel。`DATABASE_URL` 以 sqlite 开头（测试环境）不启动 loop。
- 单实例假设：docker-compose 单 backend 副本，无行锁；多副本部署前须加互斥（文档注明）。

## REST API — `app/routers/scheduled.py`，prefix `/api/v1/scheduled`

全部 ownership-scoped（外来 id 404）。

- `GET /` → 规则列表（next_due 升序），带 account_name/ledger_name/category_name 展示字段。
- `POST /` → 创建。body：`{type?, amount, currency, frequency?, account_id, ledger_id, category_id?, title?, start_date?}`。校验 amount>0、货币 3 位大写；frequency 缺省 monthly；start_date 缺省今天；next_due 服务端算。
- `PUT /{id}` → 部分更新全部可变字段；frequency/start_date 变更重算 next_due。**body 里的 account_id/ledger_id/category_id 也做属主校验（外来 id 404，同 POST）**。
- `DELETE /{id}` → 204。

Schema：`app/schemas/scheduled.py`（Create/Update/Read）。

## Agent

### 落点判定（按 AGENTS.md 表）

定时记账是对话新类别（改变走哪个 handler，非 manage/budget 家族成员），动前门 **一次**：INTENT_PROMPT 11 → 12 个意图。

- 前门加一行：`scheduled_txn：定时/自动/周期记账的管理——新建（「每月15号自动记一笔3500房租」）、查看/罗列、修改、删除；不是当场记账，也不是预算`；record_transaction 行尾加排除注记（「自动/定时/周期记账」→ scheduled_txn）。
- `scheduled_txn` 加入 `EXTRACTED_INTENTS` + `_PROMPTS`（extractors.py 新 `_SCHEDULED` prompt，含 action: create|list|update|delete + 槽位：amount/currency/frequency/account/ledger/category/title/start_date/schedule_id/updates）。频率词典：每天/每日→daily、每周→weekly、每月（缺省）→monthly、每季度→quarterly、每年→yearly。
- 确定性日期规则（`sanitize_date_fields` 加分支）：`每(个)?月(的)?N[号日]` → 最近将来且当月真有 N 号的那天（短月不钳制：11 月说「每月31号」锚到 12-31；严格晚于 today）；`每周[一二三四五六日天]` → 严格晚于 today 的最近该星期。规则优先于 LLM 输出。
- 节点：`app/agent/graphs/nodes/scheduled.py::scheduled_txn_node`，`NODE_SPECS` 加一项（routing 唯一登记点），ledger_graph re-exports 补导出。

### 新建流程（create）

1. 缺 amount / 缺 account → HITL 追问（账户追问带频次 Top-3 选项，复用 `top_account_options` 模式）；缺 frequency → 默认 monthly 不问。
2. 货币：用户明说（`_currency_stated` 同款证据判定）→ 用之；否则默认 **目标账本货币**（transfer 例外——货币钉转出账户，见「转账规则」节）（与普通记账一致；曾按账户货币默认，实测「花呗(HKD 账户)+人民币账本」场景反直觉，按用户反馈改回账本货币——货币不同时靠菜单披露）。
3. 实体/上下文槽位证据门（`_name_stated`/`_slot_evidenced`/`_trusted`）：extractor 会把 prompt 上下文（当前账本名/已知实体）泄漏进 ledger/account/category/currency/frequency/start_date 槽位——未被用户本条消息文字支撑且非本流程前轮 parked 的槽位一律忽略（中断挂起时对 parked 副本做同样剥离——raw extractor 输出里的泄漏不得经 parked 等值旁路洗白成「用户说过」）（实测：「定时记账 icloud 64 花呗」中泄漏的账本名曾绕过跨账本菜单）。update 路径同款守卫：泄漏槽位不得静默改写既有规则的目标账户/账本。
4. 账本（用户口径；transfer 不走此菜单，见「转账规则」节）：用户点名账本（证据门通过）→ `_resolve_ledger` 解析后直接用（跨币种合法）。未点名：
   - 未说货币（=账本货币）→ 永不触发菜单，直接用当前账本；
   - **明说**货币 ≠ 目标账本货币 → HITL 菜单（与普通记账 mismatch 同款交互）：① 跨账本：记入当前账本，每次按记账日汇率折算 ② 切换账本（列出用户账本，货币匹配者优先）。① → 继续；② → 第二轮选账本：pending 存 `user_choice="switch_ledger"` 标记（**复用 classifier 的确定性恢复钩子**，防账本名答案被自由分类器劫持成 switch_ledger 意图丢 pending——已记录的生产回归路径），节点用 `_find_ledger` 解析答案；**不调用 `_switch_active_ledger`**——选中的账本只成为该规则的账本，不改用户活动账本（标记复用、行为不复用，有意为之）。
5. 创建即生效，回复摘要含 **账户+货币回显** + 下次记账日（`#编号` 便于改/删）。无二次确认（同 record_transaction 语义）。
6. 歧义罗列轮（update/delete 指代不明时）：pending 存 `user_choice="scheduled_pick"`（refund_pick 同构）——裸 `#N` 答案走 classifier 的 bare-#id 确定性恢复（该检查的 user_choice 元组加入 "scheduled_pick"），菜单数字走 `_MENU_ANSWERS` 旁路由回本节点、由节点解析 `state.text`。

### 查询/修改/删除

- list：罗列全部规则（跨账本标注账本名），含 #id、标题、金额货币、频率、账户、下次记账日。
- update/delete：`#N` 直达；否则按标题唯一匹配；歧义 → 罗列并追问。update 只改用户点名字段（updates 槽位），frequency/start_date 变更同 PUT 语义重算 next_due。删除不确认（与 update_or_delete_transaction 一致）。

### i18n

`scheduled.*` 文案键 zh+en 成对（`test_i18n_parity` 守门）。

## 前端

- 路由 `/scheduled` + KEEP_ALIVE_PAGES 注册 + Sidebar/BottomNav 导航项（lucide 图标 CalendarClock；zh「定时记账」/ en "Scheduled"）；chat 页 `AGENT_DATA_QUERY_KEYS` 含 `'scheduled'`——agent 建改删规则后页面缓存自动失效刷新。
- `routes/scheduled.tsx`：react-query 列表（卡片：标题、金额+货币、频率徽章、账户、账本、分类、下次记账日）；「添加」表单（金额、货币下拉、周期下拉（默认每月）、账户下拉、账本下拉、分类下拉（可选）、开始日期（默认今天）、标题（可选）、收支切换（默认支出））；行内编辑对话框（PUT 全字段）；删除确认。选账户时货币自动跟随账户货币（可手改）。
- locales zh/en 键同步（en.ts 类型强制）。

## 测试与守门

- `tests/test_scheduled.py`：occurrence/compute_next_due 纯函数（锚定不漂移：1/31→2/28→3/31、2/29 年锚、严格晚于 today、周锚点）；REST CRUD + ownership 404（含 PUT body FK）+ PUT 重算 next_due；调度器记一笔（同币种）+ 补记 + 上限 + 跨币种（mock 汇率）；生命周期（账本连删/账户阻断/分类 409）。
- `tests/test_scheduled_agent.py`：mock LLM（`test_agent.py` 的 `_patch_llm` 模式）—— create 直通（账户货币=账本货币）、缺账本跨币种 HITL 菜单、②切账本轮、list、update（改金额）、delete。
- 前门改动守门：`scripts/eval_classifier.py` CASES 加 scheduled_txn 用例 ≥2，**必含对抗对**：「记一笔3500房租」→ record_transaction vs「每月15号自动记3500房租」→ scheduled_txn（confusion-family 惯例）；`tests/test_eval_cases.py` ALL_INTENTS 同步；跑 `uv run python scripts/eval_classifier.py --models ds-flash --compare` 对基线，intent 不回退才合入。
- 前端：`npm run build`（tsc）+ 既有测试套件。

## 文档同步

- `DATABASE_SCHEMA.md` 加表；`AGENTS.md`（周期语义一句 + agent 落点）；完成后设计稿归档 `design/SCHEDULED_TXN_DESIGN.md`。

## 转账规则（2026-11-22 增补，用户需求：两账户间自动转账；两轮挑战评审 F1–F13/G1–G7 已并入）

> 本节已实现（2026-11-22 落地，迁移 id 与实际 revision 一致）。

### 模型增量（迁移 `d8c4a2f6b9e1`：ALTER 加列 + 两个 CheckConstraint）

- `to_account_id` FK accounts.id **NULL**；`to_amount` Numeric(18,4) NULL；`to_currency` String(3) NULL（**校验快照**，不作记账值——见下）
- type 扩为 expense | income | transfer；DB 约束钉死形状：`type='transfer' ⇔ to_account_id 非空`；`to_amount 非空 ⇒ type='transfer' 且 to_currency 非空`；`type<>'transfer' ⇒ to_account_id/to_amount/to_currency 全空`（比交易表更严：非 transfer 行不允许带任何转账字段）
- `last_error` varchar(200) NULL：结构性跳过的可见性出口——跳过时写入原因，成功记账或编辑规则时清空；`/scheduled` 列表与 agent list 行披露「⚠️ 已跳过：<原因>」（调度器无推送渠道，规则卡死不能只靠日志）

### 货币与金额语义（F2/F3/F4 钉死）

- **transfer 的货币钉转出账户**，与 expense 路径分流：未明说货币 → **转出账户货币**（不是账本货币）；明说货币 ≠ 转出账户货币 → 拒绝重发（REST 422 / agent 文案同手工转账），**不弹跨账本菜单**——手工转账本无此菜单（mismatch 流对 transfer defer），「跟普通记录交易一样」在此即无菜单、跨账本折算走 live rate + ≈ 披露
- **跨币种规则 to_amount 必填**（建/改规则时校验）：定时转账本质是固定金额流，与手工转账「跨币种两侧必填、绝不自动按汇率折算」精神一致；同币种 to_amount 无意义 → 拒绝（镜像 REST「to_amount is meaningless」422）
- **to_currency 是建规则时的校验快照**：记账时从转入账户**现值**派生交易的 to_currency（服务端派生，不信任存量）；fire 时转入账户当前货币 ≠ 快照（改币漂移）→ 结构性跳过。**to_amount NULL（同币种）规则的有效锚 = rule.currency**：转入账户改币后现值 ≠ rule.currency 同样结构性跳过——否则同币种规则会静默漂成跨币种自动折算，违背固定金额流立论。**PUT 改 to_account 后快照按新转入账户现值重写**（不重写则首个 fire 必误跳）。分歧记录：评审建议完全不存快照（F4），被否——固定 to_amount 的币种含义必须有锚，否则账户改币后金额被静默重新标注；快照只做校验不做记账值，漂移走跳过+last_error，不产生脏数据
- 「非目标：不锁汇率」与固定 to_amount 不冲突：锁的是到账**金额**不是汇率，转出侧 base 折算仍按记账日汇率

### 记账侧（`_record_occurrence` transfer 分支）

- fire 时复校：转出账户当前货币 == rule.currency，否则结构性跳过（跳过=不记账+推进 next_due+写 last_error；重试无意义，区别于汇率的瞬态重试）
- to_currency = 转入账户当前货币；带 to_amount 时要求其 == 快照（漂移跳过）；同币种 to_amount/to_currency 均空
- title 默认「定期转账」；base 折算沿 `_compute_base(on_date=due)`；交易插入与 next_due 推进同 commit 不变。**fire 校验三条**（任一不符即结构性跳过）：①转出账户现值货币 == rule.currency；②to_amount 非空 → 转入账户现值货币 == to_currency 快照；③to_amount 空 → 转入账户现值货币 == rule.currency

### REST / Agent / 前端增量

- REST Create/Update：`to_account_id`（transfer 必填、ownership 404、≠ account_id 同账户 422）、`to_amount`（跨币种必填/同币种拒绝）；PUT 组合重校验（F9 钉死）：transfer 规则**拒绝单独改 currency**（货币随账户——文案指引改账户）；改 account → 重校验货币==新账户货币；改 to_account → 重校验同账户/跨币种/to_amount；expense→transfer 须同次带 to_account_id；transfer→expense 同次清 to_account_id/to_amount/to_currency
- Agent（**前门 INTENT_PROMPT 零改动**——scheduled_txn 意图已覆盖「自动/定时记账」，转账是其内槽位；eval 对抗对验证；若前门误路由，按 AGENTS 落点表升级：先 extractor 措辞/前门行加排除注记，真正新对话类别才动 INTENT_PROMPT）：`_SCHEDULED` shape 扩 `to_account` 槽位 + type 枚举 + transfer 触发词（自动转/定时转/每月转X到Y）；**transfer 在 expense 默认化之前接管**（否则静默降级，F6）；`_TYPE_HINT_RE` 加 `转账|转入|转到|转给|transfer`；`_GATED_FIELDS`/`_UPDATABLE`/`_apply_updates` 加 to_account（实体名证据门 + parked 剥离自动随 `_GATED_FIELDS` 生效，五处接入 F8）；**`_apply_updates` 的 type 枚举放宽为三值**（现仅 expense|income，不放宽则 agent 无法改成转账），type 翻转镜像 REST：expense→transfer 须同轮带 to_account、transfer→expense 同轮清转账字段；**create 回复摘要转账回显双侧**（账户 → 转入账户）；缺转入账户 → HITL 复用 `txn.ask_to_account`；同账户拒绝复用 `txn.same_account`；list 行转账显示 `账户 → 转入账户` + last_error 披露
- 前端：类型三态（支出/收入/转账）；转账时显示转入账户下拉 + 到账金额（跨币种必填、同币种隐藏）；选账户货币自动跟随账户的既有行为恰是转账钉货币语义（复用）；列表转账行 A → B、last_error 警示行
- 账户删除阻断三处扩 `account_id | to_account_id`（对齐交易口径）

### 测试与守门（F13）

- REST 422 族：货币≠转出账户、同币种带 to_amount、跨币种缺 to_amount、非 transfer 带转账字段、同账户、外来 to_account 404、PUT 组合改（含拒绝单独改 currency）
- fire 侧：同币种（两侧空）、跨币种固定额（to_currency 派生+快照校验）、**三个方向**的货币漂移结构性跳过+last_error+推进（转出侧漂移 / 固定额转入侧漂移 / 同币种规则转入侧漂成跨币种）、恢复后 last_error 清空
- agent：transfer 直建、缺转入账户追问、明说错货币拒绝、泄漏 to_account 槽剥离、update 改转入账户证据门、list 行
- 账户删除经 to_account 阻断（REST+agent）；i18n parity；`npm run build`
- eval：新增 `sched-transfer`（「每月1号自动从汇丰转5000到支付宝」→ scheduled_txn，type=transfer/to_account=支付宝）与既有 `rec-transfer` 成对抗对；`--compare` 无回退才合入
