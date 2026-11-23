# 退款记账设计（refund）

> 状态：**已实现并测试通过**（迁移 `62dc40a7ddac`；后端 1052 例全绿 + eval 96/96 intent 零回退 + 前端套件全绿）。正本归档于 `design/`。

## 1. 需求与目标口径

场景：支出 100 后退款 97（手续费 3 被扣）。要求：

| 项 | 口径 |
|---|---|
| 总收入 | **不变**（退款不得伪装成 income） |
| 总支出 | 净额：原支出 − 退款额。上例净 +3（=手续费），全额无费退款净 0 |
| 账户余额 | 真实资金流：付款账户 −100，收款账户 +97 |
| 原支出可见性 | 支出当月即入账（退款未发生时照常显示 100），退款发生后再冲减 |

## 2. 方案对比

### 方案 A：清算账户（挂账转移）——不推荐作主设计

把"可能被退回的钱"先记 transfer 到一个自建"清算/在途"账户，退回时 transfer 回来，手续费从清算账户记一笔 expense。**零代码改动**，今天就能用。

致命缺陷：

1. **支出延迟入账**：钱挂在清算账户期间月报看不到这笔支出——违背"支出当月入账、退款再冲减"的目标口径。
2. **最常见的场景不适用**：正常消费早已按普通 expense 记账，几周后才发生退款。挂账模式要求改写历史（把原支出改成 transfer）。
3. 纯人肉纪律：忘结算则清算账户永久挂差额；清算余额本质上是一个无人提醒的 TODO。
4. 账户维度支出分析会把消费算到清算账户头上。

**保留用途**：在途/未定资金（预授权、担保交易、还没决定退不退的大额）用 transfer 挂自建"在途"账户，与本设计互补，不冲突。

### 方案 B：退款交易类型（linked refund）——本设计采用

`type` 增加 `refund`，通过 `refunded_txn_id` 挂回原支出。统计层净额对消，收入零污染，手续费隐式成立（净额 = 手续费 + 未退部分），余额走真实资金流。与 `adjustment` 的先例同构：类型决定"进不进统计 / 进不进余额"的矩阵，refund = 进余额（+向）、冲减支出统计。

排除的变体：

- **负数金额 expense**（零统计代码改动）：破坏 amount 校验/展示/agent 槽位抽取，语义混浊，否。
- **复用 adjustment**：账户级、无账本、无链接，完全不适配，否。

## 3. 数据模型

```python
class TransactionType(str, enum.Enum):
    expense = "expense"
    income = "income"
    transfer = "transfer"
    adjustment = "adjustment"
    refund = "refund"          # ← 新增

# transactions 表新增列（additive migration）：
refunded_txn_id: Mapped[int | None] = mapped_column(
    Integer, ForeignKey("transactions.id"), nullable=True, index=True
)
```

Check constraint 扩展（沿用 `ck_transactions_ledger_scope` 风格）：

```
(type = 'refund' AND refunded_txn_id IS NOT NULL)
OR (type <> 'refund' AND refunded_txn_id IS NULL)
```

列带索引（cap 校验按 `refunded_txn_id` 聚合查询）。模型层 check 在 SQLite `create_all` 直接生效；Alembic revision 供 PG（additive）。

- refund 行：`ledger_id` NOT NULL 且 **必须等于原支出的 ledger_id**（沿用非 adjustment 分支的 ledger 约束，另加同账本校验）。
- `account_id` = 退款实际到账账户，**允许 ≠ 原支出账户**（信用卡付、退到支付宝）。
- `currency` = 到账账户货币（与 expense 的账户-币种规则保持一致，不新增差异）；跨币种走现有 FX 机制算 `base_amount`。
- `category_id`/`title`/`merchant` 写入时从原支出**复制快照**（展示用；统计冲减不依赖它，见 §5）。
- `txn_date` = 退款到账日。
- 手续费**无字段**：净额 = 原支出 − Σ退款，恰好等于手续费+未退部分，自动正确。

## 4. 写入校验（REST + agent 共用服务层）

现状：交易创建无共享服务层（REST 与 agent handler 各自构造 `Transaction`）——退款校验抽到 `app/services/refunds.py` 供两端共用：

- `resolve_refund_original(db, user_id, refunded_txn_id, ledger_id)`：原交易存在、同 user、`type=expense`、同 ledger。
- `check_refund_cap(db, original, new_original_amount, new_currency, new_base_amount, exclude_id=None)`：**维度规则**——所有腿（含新笔）币种 == 原支出币种 → 按**原币**精确比对（rate-independent：351.99 HKD 全额退永不是超退，无论两腿间汇率怎么漂）；任一跨币种腿 → 按 base 近似。Σ封顶防超退；`exclude_id` 供 PUT 重校验；原支出 PUT 改小低于已退累计同规则拒绝（`refund_legs`）。
- `search_refund_candidates(...)`：原支出候选检索（agent 专用，见 §8）。

REST 语义：

1. `POST` type=refund 必填 `refunded_txn_id`、`amount`、`account_id`；其他 type 禁带（schema validator）；错误码：原交易不存在/非 expense/跨账本 → 422，超退 → 422（附已退累计）。
2. `PUT`：`refunded_txn_id` 出现在 Update 即 422（fail-fast，不静默忽略）；type 变更涉及 refund（转入或转出）一律 422——退款只能新建，不转型。金额/账户/日期可改。
3. `DELETE` 原支出：存在关联 refund 时 409，提示先删退款行；删 refund 本身无限制。

## 5. 统计口径

- **总收入**：`Σ WHERE type=income`，不变。
- **总支出**：`Σ(expense.base_amount) − Σ(refund.base_amount)`，按账本币。
- **月度归属：冲减原支出所在月份（restatement）**。3月支出 100、4月退款 97 → 3月净支出 3，4月收支合计 0（月报现金流段可另列"退款入账 97"披露行，不进收支合计）。理由：用户心智是"那笔消费实际花了 3"；冲减退款月会让原月份虚高失真。跨月由 `refunded_txn.txn_date` 决定归属，退款自身 `txn_date` 只管余额与披露行。
- **维度冲减以原交易为准**：group by category / account 时，refund 按 `refunded_txn_id` join 原支出取其维度（category、account、off_book 归属），保证对消落在同一格。实现选 join 原交易而非依赖快照列，避免冗余漂移；快照列仅作交易列表展示。
- **同币种退款继承原支出入账汇率**（refund.currency == original.currency → exchange_rate/base 继承，忽略自报汇率，也**跳过货币 mismatch 菜单**）：两腿同汇率 → 账本币净额恰为手续费（历史成本口径，11.02 HKD 手续费 → 净 43.83 TWD），不受两腿间汇率漂移影响。跨币种退款（refund 币种 ≠ 原支出币种）才有独立汇率决策，走 mismatch 流程。
- **实现模式**（三处统计调用点统一）：`reports.py::get_summary`、`get_monthly`（逐行 Python）与 `expense_stats.py::expense_breakdown`（SQL group）均为——expense 侧照旧取数 + refund 侧 join aliased 原交易取维度与日期，Python 合并。窗口/月份过滤作用于**原交易的 txn_date**（restatement 的查询含义：3月窗口要拾起 4/2 的退款，因其原支出在 3/5）；off_book 过滤按**原交易的付款账户** join；refund 行计入 `transaction_count`（它是一笔交易）。
- 手续费单独打标签（如记成"手续费"分类的独立 expense）是另一种记账姿势：`refund 97` + `expense 3` 分开记，统计同样正确（净 3），系统两种都兼容，默认推荐净额模型（一笔退款一笔账）。
- **净额化范围**：面向用户的收支合计全部净额（REST summary/monthly、agent 两个报表节点、analysis 月度工具、expense_breakdown）；**基线学习/建议类保持毛额**（分类月均基线 `_category_monthly_avg`、`suggest_category`、重复商户检测——退款不该反向扭曲习惯学习，expense-only 查询天然排除 refund）。

## 6. 余额 flows（`account_balance.transaction_flows`）

refund 对其 `account_id` 是 `+` 入账（钱真实回来了）：

```python
flows += amount if txn.type in (income, adjustment, refund) else -amount
```

跨币种换算沿用 `_in_account_currency` 现有逻辑。无 `to_account` 语义。

## 7. REST API

- `POST /api/v1/transactions`：`type=refund` 时必填 `refunded_txn_id`、`amount`、`account_id`；错误码：原交易不存在/非 expense/跨账本 → 422；超退 → 422（附已退累计）；删原支出带退款 → 409。
- 第一版响应：`TransactionRead` 只加 `refunded_txn_id` 裸列（`from_attributes` 直出）；`refunded_txn` 摘要与原支出 `refund_total` 累计作为后续增强（需要 join/聚合，不值得为此改 Read 模型）。
- Schema（`schemas/transaction.py`）与 `_compute_base_amount` 复用，无签名变更。

## 8. Agent 落点（遵守落点判定表，前门不动）

- **前门 11 意图不变**："XX 退款了 97" 由 record（记账）肥意图承接。风险点：分类器可能误判为 income——在 extractor prompt 中用规则词堵住，不走新前门意图。
- **extractor（`graphs/extractors.py::_RECORD`）**：type 槽位增加 `refund` 值，触发词：退款/退货/退了/退回/冲正；amount = 实际退回金额（不是原价）；account = 到账账户；新增槽位 `original_ref`（自由文本：商户/标题/原价/大概日期/序号）。
- **原支出解析（确定性优先，学 date 规则的路子）**：`original_ref` 为 `#N`/纯数字 → 直达交易 id（query 回复带 #id，同 update/delete handler 的解析惯例）；否则在 用户+当前账本 内检索 expense——商户模糊（复用 `MERCHANT_FUZZY_THRESHOLD`）、标题包含、金额（原支出 base ≥ 退款 base 的相近匹配）、日期窗口——打分产出 top-3 候选；ref 里解析出绝对日期时先只对 ±2 天窗口内的行打分、零打分命中回退全量（`AA_REPAY_DESIGN.md` §3.5）。金额信号的可比口径（生产 970/972：TWD 原支出 vs HKD 退款得分 0）：同币种比 `original_amount`；否则把退款折到账本 base 比 `base_amount`（账本币直接比；跨币种走 live rate（≈，缓存 1h；取不到率则无金额信号，不给错信号））。
- **HITL confirm（复用 options 按钮 + pending 合并路径）**：唯一命中 → 确认文案算好净差额；多候选 → options 列 top-3；零候选 → 追问原交易线索（`asked_count` 防死循环）；追问答案经 record_transaction pending 合并路径回填 `original_ref`；**refund_pick 追问存活的，`^#\d+$` 形状的回答走零 LLM 确定性旁路回流记账节点**（gate 看不到 options、对裸 #id 是掷硬币，temp=0 也救不了；一旦判 false，router 的省略式规则又把裸 #id 确定性推向 update_or_delete，空更新还报 ✅——预防性加固，尚未在生产观测到）；options 值随 pending 持久化并注入 gate prompt（等于某选项值/明确选某项 = 回答）；update 节点对空 updates 追问改哪一项而非空 PUT 报 ✅；确认后才落库（对账/导入同款 confirm-gated 门禁）。净差额口径与 cap 同规则：**退款币种 == 原支出币种 → 原币直减**（手续费直觉口径，与汇率无关，如 351.99 HKD 退 340.97 → 净 11.02 HKD）；不同才把退款按 live rate 折到**原支出币种**比较（≈ 披露）。落库回复同币种时双报：原币净支出 + 账本币净支出（后者依赖入账汇率）。
- **确认必须 sticky**（`refund_confirmed` marker 跨 interrupt 存活）：退款确认后若触发货币 mismatch ①②③，每个后续 resume 都会重入 `_refund_prepare`——不粘性化会把 mismatch 的答案劫持成重新弹确认，死锁乒乓（生产实踩：确认→菜单→确认→菜单循环）。同理跨币种确认预览必须按 live rate 折算（≈ 披露），不能拿外币原始金额直接减 base；候选打分的金额比对见上条（同币种 original_amount / 否则账本 base，跨币种原支出不再隐身）。
- **退款流存活的，type 钉死 refund**：refund 轮次的 prose 答案（商户/日期描述，无「退款」字样）重跑 record extractor 会被读成新支出——type 翻回 expense + 金额/账户从 hitl 继承 → 直接记一笔重复支出而非续走退款（生产 #280）。恢复中（`answers_pending is not False` 且 hitl type=refund）record 节点强制 `type=refund`；无关消息由 gate 判 false 丢弃 hitl，不受钉。
- prompt 改动后跑 eval 守门（`MODEL_NAME=deepseek-flash LLM_MODEL= uv run python scripts/eval_classifier.py --models ds-flash` + `--compare`；env 覆盖见 MEMORY 2026-10-09；`tests/test_eval_cases.py` 补 refund 用例）。
- **实测**：首跑 95/96 —— `#12 那笔退款了 45` 被前门误判 update_or_delete（#id 形状像改删）。修复：前门 update_or_delete 意图说明加一句边界（退款/退货/冲正是记新账不是修改，即使用 #序号 指代原交易；11 意图清单不变）。复跑 96/96，`--compare` 基线 0 回退 0 改善（共享用例持平）。

## 9. UI 呈现（已落地）

- 交易列表：桌面 type 列与移动卡片统一 `TypeBadge`（refund = 靛紫「Refund」）；有 `refunded_txn_id` 的行显示 `↩ #N` 链接，点击拉取原交易并打开编辑弹窗（链接不可改，能改的是原支出）。
- Type 筛选下拉加「Refund」（`tx_type=refund` 透传）。
- `daySummary` 日小计**有意跳过 refund**（与 transfer/adjustment 同惯例）：退款是对历史的修正，冲减落点在原支出侧（月报净额），不在退款当天；有回归测试钉住。
- 月报：支出合计为净额（含跨月 restatement）；「退款冲减披露行」未做（后续增强）。

## 10. 边界情况

| # | 场景 | 行为 |
|---|---|---|
| 1 | 全额退款无手续费 | 净 0，不进任何收支合计 |
| 2 | 全额退款带手续费 | 净 +3 入总支出 |
| 3 | 部分退款 | 净 = 未退部分 + 手续费 |
| 4 | 多次部分退款 | 均挂同一原支出，Σ 封顶校验 |
| 5 | 跨月退款 | 冲减原支出月份 |
| 6 | 跨币种退款 | 各自 FX → base_amount，账本币对消 |
| 7 | 退款到不同账户 | 允许；余额按真实资金流 |
| 8 | 退了又重买 | refund 只挂原支出；新购买独立 expense |
| 9 | 遗留数据 | 无 refund 行 = 现状，纯增量，无回填 |
| 10 | 结单对账联动 | **本期不做**。结单里的退款条目暂按普通条目匹配；refund 感知的 mismatch kinds 留给 `STATEMENT_RECONCILE_DESIGN.md` 后续扩展 |

## 11. 迁移

Alembic additive revision：`refunded_txn_id` nullable FK + 新 check constraint（`native_enum=False` 为 VARCHAR+check，加枚举值安全）。SQLite 测试无感。

## 12. 测试（已全部落地）

- **后端** `tests/test_refund_txn.py` 33 例：DB 约束 3；REST 14（快照/缺链/禁带/非 expense 原交易/跨账本/封顶/币种封顶/同币种继承原汇率/PUT 改链/转型/账本迁移/重校验/原支出缩小/删 409）；统计净额 6（跨月 restatement/月报/余额/部分多次/维度跟随原交易/off_book 归属）；agent 流 10（唯一候选确认/多候选选项直达/零候选追问/#id 确认+取消/超退拒绝/同币种跳菜单/未说币种默认原币/跨币种四轮 sticky/预览折原币/打分单测）。
- **eval**：`refund-amazon`、`refund-by-id` 两例守门（96/96，零回退）。
- **前端** `transactions.test.tsx`：筛选参数 tx_type=refund、退款行 ↩ 链接拉取原交易、日小计跳过 refund（毛额展示钉住）。
