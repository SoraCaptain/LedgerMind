# AA 还款记账设计（AA repay → refund 口径）

> 状态：**已实现（三片全部落地，2026-11-23 归档 `design/`）**。Slice 1：extractor AA 路由 + 支出侧 hint + eval 三例，eval 两连 116/116 intent 零回退；Slice 2：`plan_refund_split` + lump 流三触发源 + 目标集解析/计划 interrupt/一事务 N 腿逐腿快照 + 超领追问（单笔跨币 net<0 检测补齐、① marker 回主 execute、income 行同事务）+ 多 #id 零 LLM 旁路 + i18n 键；Slice 3：`search_refund_candidates` 日期窗口（±2 天）+ 零命中回退 + `resolve_ref_date` 解析器，后端 1347 例全绿。
> 结构 mirror 同目录 `REFUND_DESIGN.md` / `PROXY_DESIGN.md`（refund 是本设计的宿主，proxy 是 lump 拆分的同构先例）。
> 对话拍板记录见 §9。

## 1. 需求与目标口径

场景：AA 消费由我先付全款（一笔或多笔普通 expense，如 40 + 400），朋友事后把他那份一次或分次还我（如 220）。要求：

| 项 | 口径 |
|---|---|
| 总支出 | **净额 = 原支出 − Σ AA 还款**（refund 冲减，restatement 归属原支出月份/维度）。上例净 220 = 我自己的份额 |
| 总收入 | 还款本金**永不计收入**；多还的部分经追问确认后记**一笔独立 income 行（仅超额）** |
| 账户余额 | 真实资金流：还款额 + 入到账账户 |
| 我那份的可见性 | 从付款当月就在支出里（40+400 先入账，还款后冲掉 200）——这是与代购的本质差异：**AA 全款里有我的份**，代购整笔都不是我的 |

与既有两链路的分工（措辞决定路由，金额不参与）：

| 措辞 | 归宿 |
|---|---|
| 退款/退货/退了/冲正 | refund（既有，不变） |
| AA/拼单 语境的还款 | **refund（本设计新增路由）** |
| 代购/垫付/代付/帮朋友付 + 回款 | proxy_out / proxy_in（既有，不变） |

## 2. 方案对比

### 方案 A：AA 套 proxy 口径 —— 否（对话已拍板）

数字终态可达（垫付不入账 + 认赔关闭后缺口=自己份额），但：自己的消费在显式认赔前长期隐形（忘关=永久漏记）；「认赔/坏账」语义对「我自己的份额」是错的；lump 虽现成，但垫付侧触发词（代购/垫付）对 AA 措辞不触发，同样要改路由。

### 方案 B：AA = refund 行 + 三处增量 —— 本设计采用

**不新增交易类型**。AA 还款就是 `type=refund` + `refunded_txn_id` 行；统计/余额/REST/前端对 refund 已全部就绪，**读侧零改动**（REFUND_DESIGN §5/§6 全额白拿）。增量只有三块：extractor 路由词、refund 版 lump 拆分流、candidate 检索的日期信号。

### 方案 C：新类型 aa_in —— 否

读侧所有汇总点要动、迁移、前端徽章，换不来任何 refund 之外的语义。过度工程。

## 3. 行为契约

### 3.1 路由（extractor 层，前门 12 意图不动）

`_RECORD` prompt 的 type 规则在 refund 条目下**扩一句**（proposal 措辞，eval 调）：

> AA/拼单语境的还款 → 同 refund：「AA还我/AA还了我100/把AA那份转我/他把他那份还我了/小明把AA的220转我了」，绝不当 income；original_ref 照抄用户提到的原支出线索（#序号/那两笔/咖啡和晚饭/大概日期均可）。AA 措辞永远走 refund，垫付措辞永远走代购，边界在措辞不在金额。

支出侧提示（轻量）：record 节点对**新记的 expense** 消息含 AA/拼单/aa 制 token 时，回执追加 hint（mirror `txn.proxy_out_hint`）：「⏳ 朋友 AA 还款时说『AA还我100』，会自动冲减这笔支出」。纯提示，不改数据、不追问。

### 3.2 单笔 AA 还款 —— 全复用现有 refund 流

`_refund_prepare` 梯子原样服务：#id 直达 / `search_refund_candidates` 打分 / 唯一命中确认 / top-3 菜单 / 零命中追问（asked_count≤2）/ type 钉死 / `^#\d+$` 零 LLM 旁路。**唯一行为变更**（落 Slice 2，此前维持 422）：确认轮发现超退不再「确认后落库被 422 打回」，转 §3.4 超领追问——现状 `_refund_confirm_interrupt` 仅同币分支判 `net < 0`，跨币分支（`refund.detail_cross`）算了 net 不判负，需补齐。REST 侧 422 语义不变（API 是直连，fail-fast 正确；追问是 agent UX 行为）。

### 3.3 lump 拆分（一笔回款覆盖多笔支出）

**触发**（mirror proxy `_PROXY_SETTLE_WORDS_RE` 的两源 + 一个 refund 特有源；仅在 refund 流内存活期判定，type 钉死已保证）：

1. **lump 词**：消息或追问答案含 几笔/那几笔/一两~九·数字+笔/一起/一次性/全都/都转/全部（与 proxy 共用同一词表；实现取共用或复制为 `_REFUND_SETTLE_WORDS_RE`）；轮次护栏 mirror proxy 源①的 user_choice 白名单（None / pick / settle_account——确认轮不重launch 计划，「确认一起记」是确认不是新计划）；
2. **多 #id 引用**：original_ref 或追问答案解析出 ≥2 个 `#\d+`（findall，分隔 空格/，/、/和）；
3. **单笔超 cap 转入**：唯一候选确认轮超退追问里的选项③（见 §3.4）——refund 超额是错误态，不像 proxy 是合法差价，所以**不自动**转 lump，由用户选。

**目标集解析**（与 proxy 的关键差异：proxy 扫全量未结清 `proxy_out`，refund 的候选全集是所有 expense，不可扫）：

- 多 #id → 逐个 `resolve_refund_original`（必须 expense+同账本，失败逐个报错带 #id）；
- 有 lump 词、无 #id → 追问「这笔 X 冲减哪几笔？回 #id 列表（如 #12 #15）或描述」（options 给 `search_refund_candidates` 的 top-3）；描述答案再跑搜索，**≥2 命中 → 以候选全集出计划**（计划展示即目标集确认，错了取消重说）；1 命中 → 回单笔确认；0 命中 → 复述追问（asked_count≤2 防死循环）；
- 多 #id 形状的追问答案（`^#12 #15$` 类）进 classifier 确定性恢复清单（mirror 单 `^#\d+$` 旁路——gate 对多 id 更是掷硬币）。

**分配计划**（`services/refunds.py::plan_refund_split`，proposal 名；确定性、无 LLM，mirror `plan_proxy_settlement`）：

- 输入：确认的目标支出集（按 txn_date 升序）+ 总额（折账本 base 比较）；
- 精确匹配优先：总额恰清某笔剩余未冲额（<0.005）→ 全归那笔（「那两笔」说松了但恰好只欠一笔时不误拆）；
- 否则 FIFO 逐笔结清；总额耗尽在中间 → 最后一腿为部分冲减；
- **无差价承载概念**（与 proxy 的本质差异）：总额 > Σ 剩余 cap → 不分配剩余，转 §3.4；
- 腿币种与汇率：全额腿用原支出币种（继承原支出入账汇率，与单笔 refund §5 同规则，rate-independent）；跨币种部分腿 = 到账币种按账本 base 折算（mirror `_partial_allocation` 的 collection rail，cap 同规则）。

**计划展示与落库**：一次 interrupt 列全部分配行（`#id 日期 标题 冲减额`）+ 合计 + 各笔净额；总额超 Σ 剩余 cap 时**与 §3.4 追问合并为同一轮**（计划行 + 「多出 X」 + 选项①②）；确认/取消二元（mirror proxy：改挂靠取消后逐笔记，不做计划内改挂）。确认 → **一个 DB 事务写 N 条 refund 行**，逐腿 `check_refund_cap`（bulk confirm-gated 先例：导入/对账 action round）；**逐腿快照**复制自各腿自己的原支出（category/title/merchant，与单笔 execute 逐字段复制同规则），用户消息级的 title/merchant 不覆盖腿快照（proxy 的 `_proxy_settle_execute` 是无快照先例，不 mirror 这一点）。

**到账账户**：单笔流默认原支出付款账户（现状）；lump 覆盖多笔（付款账户可能不同）→ 未点名账户时追问到账账户（mirror `proxy.settle_ask_account`，options 用 `top_account_options`），全部腿 + 超领 income 行共用该账户。

### 3.4 超领（还款 > 可冲余额）

单笔确认轮 net<0（同币/跨币两分支，见 §3.2）、或 lump 计划总额 > Σ 剩余 cap 时，追问（**一个**追问，两处共用；lump 场景与计划展示合并为一轮，见 §3.3）：

> 多出 {X}——①记为我的一笔收入 ②金额记错了（重发金额）〔③这笔覆盖多笔支出——仅单笔流超退时出现，转 lump〕

- ①：置 marker 返回主 execute（**不**自建落库路径——照抄 `_proxy_settle_execute` 会绕过 record 节点的 currency mismatch 菜单与汇率继承，那是 REFUND §5 的腿级契约）：主 execute 同一事务内落 N 条 refund 腿（逐笔封顶，mismatch/继承逻辑全程保留；实现补记：腿是 cap 派生的——全额腿继承原支出汇率、跨币腿/income 行走 live rate——整笔级别的 mismatch 菜单对该形状无可用答案，菜单跳过，否则其 ① 会劫持超领 ①）+ **1 条独立 income 行**：金额=超额、币种=到账币种（跨币种按 live rate 从账本 base 折，≈ 披露）、账户=到账账户、category=NULL（未分类，后续可改）、txn_date 与腿同日、title 自动「AA 多还款」。**真实行，非派生**（与代购差价相反：跑腿费是高频商业行为值得派生模型，AA 多还是一次性怪例，一行真收入更诚实，且保住 Σrefund ≤ 原支出的 cap 不变量）；
- ②：回落标准 ask_amount 追问轮（清 amount 重问，pending 复用；带新金额的答案自然覆盖旧值）；
- ③：带当前候选进 §3.3 目标集追问。

### 3.5 original_ref 日期信号（`search_refund_candidates` 增量）

现状：extractor prompt 承诺 ref 可含「大概日期」，但打分器不消费——「8月15号 100块那笔」只有金额在起作用。

- 从 ref 文本解析**绝对日期**（YYYY-MM-DD / M月D[号日] / M/D / M.D）与 昨天/前天（相对周词「上周」窗口歧义，不做）；
- 解析成功 → 候选窗口：原支出 `txn_date ∈ [d−2, d+2]`（±2 天，模块常量，proposal：`REF_DATE_WINDOW_DAYS = 2`，不共用对账域的 `RECONCILE_DATE_BUFFER_DAYS`）；
- 窗口内**打分零候选** → 回退无日期全量搜索（「零候选」指打分后无命中，非窗口零行——纯日期 ref 无商户/金额信号时窗口有行但零分，同样回退；绝不静默死路）；
- 作用域仅 refunds.py 的搜索；`search_proxy_candidates` 同款跟进是后续项（non-goal）。

**实现落地（Slice 3）**：解析器 `graphs/extractors.py::resolve_ref_date(text, today, amount)`——ISO `YYYY-MM-DD` 专属正则（连字符仅此全年份形态，`10-10` 不当日期，`7-11` 商户不会变成 7月11日）→ 复用记账 date 规则 `_resolve_single_date`（月日 / 今天·昨天·前天·大前天 / N天前 / 上周X 同一套；比设计文本多出 今天·大前天·N天前·上周X——窗口只是预过滤，零分照旧回退，无害）→ `_resolve_dotted_date`（`8.15` / `8/15` / 去年9.20；与退款金额相等的点分 token 是钱不是日期）。月日规则的 号/日 后缀改为可选（设计文本 `M月D[号日]` 的原意）：`8月15那笔` 是一天，后面紧跟钱单位（含俗称 刀）或数字（`8月15块` / `8月15刀` / `8月1500`）则是金额——此改动落在共享的 `_resolve_single_date`，记账消息里的裸 `8月15` 同样确定性落日期；`刀` 同步补进点分规则的单位护栏。窗口在 `services/refunds.py`：模块常量 `REF_DATE_WINDOW_DAYS = 2`，`search_refund_candidates(..., ref_date=)` 先对 `txn_date ∈ [d−2 00:00, d+3 00:00)`（naive UTC，两端日含）的行打分——**打分规则不变（日期本身不选支出，纯日期 ref 窗口有行零分同样回退）**，空结果再跑无日期全量（与此前行为完全一致）；日期 pass 在 SQL 层过滤，可越过 500 行近因上限找到 `2024年8月15号` 的老支出。三个调用点统一走 `txn_flows.py::_search_refund_hits`：单笔解析（`_refund_prepare`）带日期；**lump 目标集两轮（追问选项 / 描述答案）不带日期**——一天描述不了「哪几笔」，`8月15和8月20的晚饭` 取首日期窗口会藏掉另一笔、退化成单笔确认；`today = date.today()`（与其余 date 规则一致）。

### 3.6 统计 / REST / 前端 —— 零改动

净额、restatement、维度对消、汇率继承、净额化范围全部沿用 REFUND_DESIGN §5（契约不重述）；余额 flows §6 同。refund 行的一等公民待遇（TypeBadge、↩ #N 链接、REST CRUD、daySummary 跳过）对 AA 腿天然成立。超领 income 行是普通 income，无新呈现。

## 4. 边界情况

| # | 场景 | 行为 |
|---|---|---|
| 1 | 40+400，还 220 | 计划：#A 全清 40 + #B 冲 180；净 220。用户心里是 20/200 拆法 → 取消计划逐笔手记（逃生舱；总净额两种拆法相同，仅维度归属不同） |
| 2 | 220 只挂 #B（400） | 合法单笔冲减（220≤400），净额同为 220——系统不强迫拆；#A 的朋友份额留在支出里是用户自己的记账选择 |
| 3 | 还 500 > 440 | §3.4 追问 → 440 冲减 + 60 income 行 |
| 4 | 分次还（100+100+20） | 每笔独立走单笔流，cap 剩余自动递减；第三次若超剩余转追问 |
| 5 | 还款先于支出入账 | refund 需原支出先在（resolve 404 → no_match 追问）；补记姿势：先录支出（可回填过去日期）再录还款（mirror proxy #6） |
| 6 | 跨币种 | 腿汇率/维数规则同单笔 refund §5；lump 分配与 cap 比较在账本 base（近似，同 proxy） |
| 7 | 同账本混有代购 | 不同 type 互不干扰；AA 措辞永不路由 proxy（§3.1 边界句） |
| 8 | 历史已误记 income 的 AA 还款 | 不回填（non-goal）；要修正就删该 income 行、用 AA 措辞重发走 refund（type 不可改是既有约束） |
| 9 | lump 轮次 TTL 过期 | pending 10min TTL 现状；过期重发即走全新流程，无残留半账（一个事务要么全落要么没有） |
| 10 | 结单对账/表格导入里的 AA 条目 | 按普通条目匹配（mirror refund/proxy #10，refund 感知的 mismatch kinds 另案） |

## 5. i18n（`app/agent/i18n.py`，zh/en 双字典，`tests/test_i18n_parity.py` 守门）

新增键（实现落地的最终清单）：`txn.aa_pay_hint`（支出侧提示）、`refund.settle_ask_targets`、`refund.settle_ask_account`、`refund.settle_plan_total`、`refund.settle_plan_line`、`refund.settle_confirm_opt`、`refund.settle_cancel_opt`、`refund.settle_recorded`、`refund.settle_leg_error`、`refund.settle_failed`、`refund.settle_account_missing`、`refund.surplus_ask`、`refund.surplus_income_opt`、`refund.surplus_wrong_amt_opt`、`refund.surplus_multi_opt`、`refund.surplus_recorded`。另修 1 个既有键：`refund.detail_over`（zh/en 现文「确认时会被拒绝」与新行为矛盾，改为指向超领追问）。超领 income 行的 title 是 `services/refunds.py::AA_SURPLUS_TITLE` 常量（「AA 多还款」，mirror proxy 的 `PROXY_INCOME_CATEGORY_NAME` 先例，非 i18n 键）。

## 6. eval 守门

新增三例（`scripts/eval_classifier.py`，`tests/test_eval_cases.py` 结构守门自动覆盖）：

- `aa-pay`：「AA吃饭我付了300」→ record_transaction + **type=expense**（守回归：AA 措辞不得误触 proxy_out）
- `aa-repay`：「小明AA还了我100」→ record_transaction + type=refund + amount≈100
- `aa-settle`：「那两笔AA的钱220一起还我了」→ record_transaction + type=refund + amount≈220

跑法（env 覆盖同 REFUND §8）：`MODEL_NAME=deepseek-flash LLM_MODEL= uv run python scripts/eval_classifier.py --models ds-flash` + `--compare` 对基线，intent 零回退才合入。

## 7. 分片与测试

- **Slice 1（路由 + 单笔）**：extractor AA 触发词 + 支出侧 hint + eval 三例。超退维持现状（确认轮警告 + 422 拒单）。
  done-when：eval 零回退；「AA还了我100」全链路（候选→确认→落库→月报净额）正确；「AA吃饭我付了300」仍 expense 且回执带 hint；超退行为与现状完全一致。
- **Slice 2（lump + 超领）**：`plan_refund_split` + lump 流（三触发源、目标集解析、计划 interrupt、一事务 N 行、逐腿快照）+ 超领追问（单笔/跨币 net<0 检测补齐、marker 回主 execute 保留 mismatch、income 行同事务）+ 多 #id 零 LLM 旁路 + i18n 键（含 `refund.detail_over` 修订）。
  done-when：40/400 还 220 → 计划 40+180 一次确认落 2 行、summary 净 220；还 500 → 追问确认落 2 refund + 1 income(60)；跨币种超领同样触发追问、income 行按到账币种 live-rate 折算；取消路径零写入；「#12 #15」形状答案确定性回流；REST 超退仍 422。
- **Slice 3（日期信号）**：`search_refund_candidates` 窗口过滤 + 回退。
  done-when：「8月15号100块那笔」日期+金额唯一命中直达确认轮；窗口零命中回退全量不卡死。
  （已实现；由 `tests/test_extractors.py::TestRefDate` 7 例 + `TestSingleDateRules::test_month_day_bare_suffix` + `TestAgentRefund::test_ref_date_window_*` 4 例（含越过 500 行上限）+ `TestAgentRefDateSignal` 3 例（含 lump 两日期不走窗口）守住。）

测试布局：`tests/test_refund_txn.py` 追加段（TestRefundSplitPlanner / TestAgentAASplit，mirror TestAgentRefund 的自建 session 种子模式）+ eval 三例。实现 caution：lump 各轮 preliminary_data 容器与 `merge_resume_fields` 的空容器跳过规则对齐（proxy 评审修过的坑）。

## 8. Non-goals

前门意图清单不动；无新交易类型/迁移/新表；读侧统计、REST、前端零改动；`search_proxy_candidates` 日期信号（后续另案）；历史误记 income 回填；「请客后收款」变体（请客=我全出，收款是真收入，现有 income 路由正确）；按朋友建 AA 分账明细（谁还了多少只在 chat 历史，不建账）。

## 9. 已定决策（对话拍板）

1. AA 归 **refund 口径**（先入账后冲减），非 proxy——理由见 §2A；
2. lump = refund 版确定性拆分：精确匹配优先 → FIFO，**无差价概念**；
3. 超额 → **独立 income 行（仅超额部分）**，非派生、非整笔——cap 不变量保住，本金不算收入；
4. 单笔超 cap：agent 侧追问（含转 lump 选项），REST 保持 422；
5. original_ref 日期信号并入本期（±2 天窗口，零命中回退）。
