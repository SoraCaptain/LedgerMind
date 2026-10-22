# 代购记账设计（proxy）

> 状态：**全部四个 Slice 已实现并测试通过**（Slice 1：迁移 `f2dd8380af53`、后端全量零回归含 tests/test_proxy_txn.py 33 例；Slice 2：agent 全链路——extractor 槽位/触发词、`search_proxy_candidates`+`plan_proxy_settlement`（服务层补齐）、HITL confirm/pick（sticky/钉死/#id 旁路/同币种跳菜单）、lump settlement 计划流（§8 的「确认时可改挂」未实现，接受/取消二元，改挂靠取消后逐笔记）、认赔关闭与预览、agent 报表差价与缺口、eval 四例；测试 54 例，全量 1139 例零回归，eval 100/100 intent 零回退（两次连跑）；Slice 3：前端——TypeBadge 两型（teal/cyan）与筛选项、`↩ #N` 链接（refund 与 proxy 共用 `openLinkedOriginal`）、认赔 chip（amber）、locales 双字典 4 新键（i18n parity 自动守门）、daySummary 跳过两型钉回归（变异验证）；前端 108 例全过，tsc 零错。前端测试基线 104→108；Slice 4：次级口径——`account_flow_summary` 差价→total_income（锚 crossing 回款腿账户）/缺口→total_expense（锚垫付账户，全时窗、含表外，跨币种走 live rate 同款换算）、月报披露行（代购差价/认赔缺口，非零才出现，差价行标注「代购收入」桶）、`monthly_summary_tool` 新增 proxy_surplus/proxy_shortfall 字段；测试 +8 例（合计 62），全量 1147 例零回归）。前门 11 意图集合不变，仅给 update_or_delete 描述加了认赔消歧子句（§8 落点判定：不是新对话类别，是既有意图的措辞消歧）。三个 open question 已拍板（§13 已并入正文）：缺口显式关闭后计支出（§5.1）；差价挂固定类别「代购收入」（§5.5）；类型值用英文（proxy_out / proxy_in）。口径规则（§1、§5）是本设计的契约，不接受隐式偏离。正本归档于 `design/`。
> 结构镜像 `design/REFUND_DESIGN.md`（refund 是最近的同构先例：链接式对消 + 统计层净额）。

## 1. 需求与目标口径

场景：替朋友垫付 100（代购支出），事后朋友回款 105（代购收入，多出的 5 是跑腿差价）。要求：

| 项 | 口径 |
|---|---|
| 总支出 | **不含代购垫付毛额**（从记录当刻起就不进，不是 refund 那种"先入账、退款后冲减"的 restatement） |
| 总收入 | **不含代购回款毛额**；仅当 Σ回款 > 垫付时，**差价计入总收入** |
| 差价归属月份 | 把累计回款推过垫付额的那笔回款所在的月份（单笔回款场景 = 回款当月；垫付当月两侧皆 0） |
| 回款不足的缺口 | **垫付腿显式关闭（认赔）后**，缺口 = max(0, 垫付 − Σ回款) 计入总支出，**归属垫付当月**；关闭前不进统计（等待期不算坏账，否则垫付本金会被误算成我的消费，功能自毁） |
| 账户余额 | 真实资金流：垫付账户 −100，回款账户 +105 |
| 收入分组归属 | 差价挂固定类别**「代购收入」**（懒创建 per-user 真实类别行，§5.5） |

与 refund 的口径差异必须显式记住的一点：refund 的原支出**当月照常入账**、退款后 restatement 冲减；代购垫付**从第一天就不进支出**。这是需求明说的，不是实现顺手。

## 2. 方案对比

### 方案 A：清算账户挂账（transfer 进出自建"代购"账户）——零代码，但只适合偶发手记

垫付 transfer 100 → 清算账户；回款 105 → 清算账户；差价 5 从清算转出记 income。

对代购比对 refund 更可行（"支出延迟入账"在代购不是缺陷——本来就不想入账），但缺陷依旧：

1. **纯人肉纪律**：哪笔代购没结清、清算余额是给谁垫的，全靠脑子记；忘结算则永久挂差额。
2. **多笔混账**：一个清算账户混多笔代购，差价归属哪笔靠人拆。
3. **最常见的姿势不适用**：垫付时多半已按普通 expense 记账（或根本没记），几周后回款才想到要归类——挂账模式要求改写历史。
4. **agent / 报表零感知**：无法问答"我还有多少代购垫付款没收回来"。

结论：偶发单笔可用（与正式功能不冲突，保留），系统化走类型化。

### 方案 B：两个新交易类型 + 链接列——本设计采用

`type` 增加 `proxy_out`（代购垫付）/ `proxy_in`（代购回款），回款腿经 `proxy_txn_id`（proposal 名）链回垫付腿。与 refund 的 `refunded_txn_id` 结构同构，但方向相反：refund 是"支出被冲减"，代购是"支出整个让渡、回款只认差价、认赔时缺口回归支出"。

**杀手论据（已对树核实）**：全库习惯学习 / 基线 / 建议 / 预算 / 商户检测的查询全部是 `type == TransactionType.expense` 或 `type == TransactionType.income` **精确匹配**（suggestions.py:133,273；user_profile.py:55；expense_stats.py:58；analysis_tools.py:352；nodes/reports.py:158,263；reports.py:72,249 等）——新类型**零改动自动排除**在所有毛额侧；需要动手的只剩"加差价/加缺口"的汇总点（§5.3 列全）。

排除的变体：

- **expense/income + `is_daigou` 布尔**：破坏"类型决定进不进统计 / 进不进余额矩阵"的既有惯例（adjustment、refund 两代先例）；精确匹配的自动排除优势全部丧失——每个 `type==expense` 点都要追加 `AND NOT is_daigou`，漏一处就污染一处。否。
- **复用 refund 类型反向挂**：语义错位（refund = 我的消费被退回），且两条硬规则冲突——refund 有 Σ封顶（超退拒绝），代购超收恰是功能点；refund 是 restatement，代购是即时排除。否。
- **单类型 + 符号金额**（adjustment 的做法）：垫付/回款两腿时序跨周，方向不共生于一行；拆两行则方向无法从"无链接/有链接"推断（预付场景链接时序颠倒）。否。
- **缺口连续计入支出**（不加关闭标记，查询时按当前缺口算）：垫付当月"暂时缺口 = 全额"会把等回款的垫付本金算成我的消费；每笔回款都在 restatement 历史且方向反复。必须事件化（显式认赔）。否。

## 3. 数据模型

```python
class TransactionType(str, enum.Enum):
    ...
    # 代购垫付：余额 −（flows else 分支自动）；毛额永不进支出统计；
    # 关闭（认赔）后缺口按垫付月 restatement 进支出（§5.1）。
    proxy_out = "proxy_out"
    # 代购回款：余额 +；毛额永不进收入统计；对链接垫付的差价进收入（§5.1）。
    proxy_in = "proxy_in"

# transactions 表新增列（additive migration，mirror refunded_txn_id）：
proxy_txn_id: Mapped[int | None] = mapped_column(
    Integer, ForeignKey("transactions.id", name="fk_transactions_proxy_txn_id"),
    nullable=True, index=True,
)
proxy_txn = relationship("Transaction", remote_side=[id], foreign_keys=[proxy_txn_id])
# 坏账实现标记：仅 proxy_out 可为 TRUE（check 见下）；默认 FALSE。
proxy_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
```

Check constraints（mirror `ck_transactions_refund_link` 风格）：

```
(type = 'proxy_in' AND proxy_txn_id IS NOT NULL)
OR (type <> 'proxy_in' AND proxy_txn_id IS NULL)          -- ck_transactions_proxy_link

proxy_closed = FALSE OR type = 'proxy_out'                -- ck_transactions_proxy_closed
```

- 两型都带 `ledger_id` NOT NULL（`ck_transactions_ledger_scope` 的非 adjustment 分支天然覆盖）。
- **配对必须同 user 同 ledger**（服务层校验，mirror refund 的 `resolve_refund_original`；模型层 FK 只保证存在性）。
- `proxy_out`：`currency` = 垫付账户货币（与 expense 的账户-币种规则一致）；`category_id`/`title`/`merchant` 可选，纯展示——统计永不见。
- `proxy_in`：`currency` = 回款到账账户货币；`txn_date` = 回款日；跨币种走现有 FX 机制。
- 无快照复制（refund 从原支出复制 category/title 是为了展示冲减来源；回款不是修正，是独立对价，不复制）。
- `proxy_closed` 是**垫付腿的属性**（缺口是垫付的缺口）；重开（置回 FALSE）允许，统计为无状态派生、自动回算。

## 4. 写入校验（REST + agent 共用服务层，mirror `services/refunds.py`）

新文件 `app/services/proxy.py`：

- `resolve_proxy_original(db, user_id, proxy_txn_id, ledger_id)`：原交易存在、同 user、`type=proxy_out`、同 ledger。
- **故意没有 `check_refund_cap` 的对应物**：Σ回款可超垫付（差价即功能点），不设上限。这是与 refund 服务层唯一的结构性差异，值得在代码注释里写明，防止后人"补齐"封顶。
- `proxy_legs(db, original_id)`：垫付的回款腿列表（DELETE 409 用，mirror `refund_legs`）。
- `search_proxy_candidates(db, user_id, ledger_id, proxy_ref, collect_amount, collect_currency, limit=3)`：mirror `search_refund_candidates` 的确定性打分（商户模糊 `MERCHANT_FUZZY_THRESHOLD` / 标题包含 / 金额相近 / 时间新近 tiebreaker），检索对象 `type=proxy_out`。金额信号方向与 refund 相反但不影响形状：回款找垫付，同币种比 `original_amount`、跨币种折账本 base 比 `base_amount`（live rate 缺失 → 无金额信号，不给错信号，同 refund 策略）。
- `proxy_settlement_window(db, from_date, to_date_exclusive, off_book, user_id, ledger_id) -> (surplus_rows, shortfall_rows)`：统计共用查询——`surplus_rows = [(crossing 回款腿, 增量差价 sₖ)]`（§5.1），`shortfall_rows = [(closed 垫付腿, 缺口)]`（§5.1）。差价与缺口一次取齐，调用点不跑两遍查询。
- `plan_proxy_settlement(db, user_id, ledger_id, total_amount, currency) -> 结算计划`：一次性结清多笔的确定性分配器（无 LLM，规则见 §8 lump settlement）。
- `ensure_proxy_income_category(db, user_id) -> Category`：懒创建 per-user 固定类别**「代购收入」**（首个 proxy 交易创建时调用；(user_id, name) 唯一约束防重；不动新用户默认种子，免迁移回填）。

REST 语义（mirror refund §4 逐条）：

1. `POST` type=proxy_in 必填 `proxy_txn_id`、`amount`、`account_id`；其他 type 禁带该字段（schema validator）；错误码：原交易不存在 / 非 proxy_out / 跨账本 / 跨用户 → 422。type=proxy_out 无特殊必填（account/amount 本来就必填）。
2. `PUT`：`proxy_txn_id` 出现在 Update 即 422（fail-fast，链接不可改）；type 变更涉及任一 proxy 型（转入或转出）一律 422——代购腿只能新建/删除，不转型。金额/账户/日期可改；`proxy_closed` 仅 proxy_out 可设（true = 认赔关闭，false = 重开），他型带该字段 → 422。**差价与缺口都是无状态派生值**，PUT（含关闭/重开）后统计自动按新值重算，无 refund 那种 cap 式重校验需求（超收本就合法）——写明这句防后人照抄 refund 给 proxy 补多余校验。
3. `DELETE` 垫付腿：存在关联回款腿时 409，提示先删回款；删回款腿本身无限制。

## 5. 统计口径（本设计的核心契约）

### 5.1 差价与缺口公式（互斥、自愈）

对每个垫付腿 O，其回款腿按 `(txn_date, id)` 排序为 I₁..Iₙ，记 Cₖ = Σ_{j≤k} base(Iⱼ)、C₀ = 0：

```
sₖ = max(0, Cₖ − base(O)) − max(0, Cₖ₋₁ − base(O))    # 每腿增量差价，sₖ ≥ 0
Σₖ sₖ = max(0, Σ base(I) − base(O))                     # 总差价 → 计入总收入
```

- sₖ 归属 **Iₖ 的 txn_date 月份** 与其 `base_currency` 组（配对同账本 → 两腿同 base 币）。
- 退化情形 n=1：回款当月收入 + max(0, in − out)——即需求的字面场景。
- 拆分回款 60 + 50 对垫付 100：第一腿 s=0，第二腿 s=10 落第二腿当月。Σ增量 = 总差价，无重复计。
- 公式只依赖回款腿之间的相对顺序，**与垫付腿日期无关**（预付场景数据补齐后顺序无关，见 §10 #6）。
- **缺口（认赔）**：`proxy_closed = TRUE` 的垫付腿，shortfall = max(0, base(O) − Σ base(I))，**计入总支出、归属垫付腿 txn_date 月份**（restatement：那笔消费实际花了我多少，6 月认赔不改 3 月事实——refund 同款心智）。未关闭的垫付缺口恒为 0（等待期不算坏账）。
- **互斥**：同一垫付腿 max(0, Σin − out) 与 max(0, out − Σin) 至多一侧非零，差价与缺口不会双计。
- **自愈**：认赔后朋友又还钱 → 缺口自动缩小、Σin 过垫付额后翻成差价（收入侧照常计）；认赔早了不产生任何不可逆写入。重开同理。
- **归属不对称是有意的**：收入方向锚点 = 差价产生的那笔回款（落袋时点）；支出方向锚点 = 垫付月（真实成本发生期，mirror refund）。两个方向各自模仿"事件发生"的心智，不是同一条规则硬套两次。

### 5.2 同币种回款继承垫付汇率（mirror refund §5 同款，防汇率漂移伪差价）

回款币种 == 垫付币种 → 回款腿**继承垫付腿的 exchange_rate / base 折算**，忽略自报汇率，并**跳过货币 mismatch 菜单**。效果：100 USD 垫付（base 780 HKD）+ 100 USD 回款（当时汇率已漂到 7.85）→ 差价恰为 0，而非 5 HKD 汇差伪利润。两腿同汇率 → 差价**与缺口**都率无关（垫 100 收 60 认赔 → 缺口恰 40 原币）。跨币种回款（回款币 ≠ 垫付币）才有独立汇率决策，走 mismatch 流程，真实汇差计入。

### 5.3 各统计点

| 调用点 | 改动 |
|---|---|
| `reports.py::get_summary` | 主查询 `type != refund` 已含 proxy 腿：count 计入 ✓、income/expense 精确匹配自动跳过 ✓；加 `proxy_settlement_window` → 差价行 `g["income"] += sₖ`、缺口行 `g["expense"] += shortfall`（mirror 下方 refund 循环） |
| `reports.py::get_monthly` | 同上；差价落 `(crossing 腿月份, base_currency)` 格，缺口落 `(垫付腿月份, base_currency)` 格 |
| agent `nodes/reports.py`（两处 income 求和，250/416 附近）+ `analysis_tools.py` 月度工具 | 同一 helper 补差价与缺口——**必须做**，否则 REST 与 agent 报表数字打架 |
| `expense_stats.py::expense_breakdown` | **零改动**：proxy_out 本就不进 expense 维度分组；缺口不进分类分组（它没有分类语义，见 §5.5） |
| 预算 / 建议 / 用户画像 / 商户重复检测 | **零改动**：`type == expense` 精确匹配，垫付自动不可见；缺口同理不进预算/习惯口径（认赔是一次性损失，不是消费习惯——与 refund"基线保持毛额排除"同一论证） |
| `transaction_count` | 主查询按行计数，proxy 腿天然计入；差价/缺口是派生值，不加 count |
| `account_flow_summary` | 两腿不在 `type.in_([income, expense, refund])` 里 → 自动不进账户毛收支；差价/缺口进账户合计（slice 4 已实现：差价锚 crossing 回款腿账户入 total_income，缺口锚垫付账户入 total_expense，全时窗、含表外，跨币种 base×live rate 换算） |

### 5.4 窗口与 off_book 语义

- **差价**：窗口过滤作用于 **crossing 回款腿的 txn_date**——5 月窗口要拾起 5/10 回款产生的差价，即使垫付在 4 月（查询实现：取窗口内回款腿 + 其配对的垫付与更早回款腿，Python 合并——mirror refund"窗口拾起 4/2 退款因原支出在 3/5"的对称实现，锚点是"差价产生的那条腿"）。off_book 按回款腿的到账账户。
- **缺口**：窗口过滤作用于**垫付腿 txn_date**（3 月窗口要拾起 3 月垫付、6 月才认赔的缺口）——与 refund 的窗口语义**逐字相同**，off_book 按垫付腿付款账户。实现上缺口行就是 `refunds_by_original_window` 的镜像。

### 5.5 收入分组归属：固定类别「代购收入」

- 差价**仍是派生值，不是合成交易行**（统计层加总，mirror refund 不造合成行的哲学）；在收入维度分组/报表呈现时挂进固定类别**「代购收入」**——类别行是 per-user 真实数据（`ensure_proxy_income_category` 懒创建），分组逻辑引用其 id/name，用户可改名/配色，与其他类别在 UI 上一致。
- 缺口不进分类分组（无分类语义）；月报「代购差价 / 认赔缺口」披露行已实现（slice 4：agent 月报两行仅在非零时出现，差价行标注「代购收入」桶名；`monthly_summary_tool` 以 proxy_surplus/proxy_shortfall 字段披露，供 analyst 归因）。

## 6. 余额 flows（`account_balance.transaction_flows`）

```python
flows += amount if txn.type in (income, adjustment, refund, proxy_in) else -amount
```

`proxy_out` 落 else 分支自动为 −；`proxy_in` 显式加入 + 集。跨币种换算沿用 `_in_account_currency`。无 `to_account` 语义。账户余额始终是真实资金真相：垫付未回款 → 余额净 −out 可见（这是"谁还欠我代购款"的天然观察口）；`proxy_closed` 不影响余额（认赔是统计口径事件，不是资金事件）。

## 7. REST API

- `POST /api/v1/transactions`：规则见 §4；`_compute_base_amount` 复用无签名变更。
- 第一版 `TransactionRead` 加 `proxy_txn_id`、`proxy_closed` 裸列（`from_attributes` 直出，mirror refund 第一版不给关联摘要）。
- Schema（`schemas/transaction.py`）type 枚举扩两值 + proxy_in 的字段联动 validator + `proxy_closed` 的类型限定 validator。

## 8. Agent 落点（判定表合规，前门 11 意图不动）

- **前门不变**："帮朋友垫付了 100"、"他把代购的钱 105 转我了" 都归 record（记账）肥意图。风险点 mirror refund：回款句会被读成 income——extractor prompt 用规则词堵。
- **extractor（`graphs/extractors.py::_RECORD`）**：type 槽位加 `proxy_out` / `proxy_in`。触发词（proposal，eval 调）：垫付侧 = 代购 / 垫付 / 代付 / 帮(朋友|他|她)付 / 帮买；回款侧 = 代购收 / 回款 / 把(钱|款)给我 / (垫付|代购).{0,6}还我 / 报销给我。新增槽位 `proxy_ref`（自由文本：买的是什么 / 商户 / 大概日期 / 序号，mirror `original_ref`）。
- **垫付解析（确定性优先）**：`proxy_ref` 为 `#N`/纯数字 → 直达交易 id（query 回复带 #id 的既有惯例）；否则 `search_proxy_candidates` 打分 top-3。
- **HITL confirm（全盘 mirror refund 流，逐特性点名）**：唯一命中 → 确认文案算好差价预览（同币种原币直减：105 − 100 = +5；跨币种按 live rate 折 ≈ 披露）；多候选 → options top-3；零候选 → 追问线索（`asked_count` 防死循环）；确认必须 **sticky**（`proxy_confirmed` 跨 interrupt 存活，防 mismatch 问答乒乓重弹确认）；proxy 流存活期 **type 钉死 proxy_in**（prose 答案不得翻回 income，mirror refund 的 #280 教训）；**`^#\d+$` 形状回答走零 LLM 确定性旁路**回流记账节点（mirror refund_pick，防 gate 掷硬币 + update 误吞）；同币种跳 mismatch 菜单（§5.2 继承汇率）；确认后才落库（confirm-gated 同款门禁）。
- **一次性结清多笔（lump settlement）**：消息说"几笔一起/一次性给了"，或 extractor 金额显著大于唯一候选垫付时，不走单对确认，改走结算计划流：
  1. `plan_proxy_settlement` 取当前账本**未结清** proxy_out（Σ该对回款 < 垫付，按 txn_date 升序），金额**精确匹配优先 → FIFO 结清 → 最后剩余 = 差价**，挂到金额最大/最后一笔垫付（确认时可改挂）。
  2. **一次 interrupt 展示完整分配计划**（例："445 = 100→#12 奶茶 + 250→#15 球鞋 + 95→#18 书（含差价 15）"），一次确认 → 一个 DB 事务落 N 行 proxy_in（bulk confirm-gated 先例：导入/对账 action round）。
  3. **不变量**：贪心规则保证除"差价承载腿"外任何垫付不被超收 → 各对差价之和恒等于真实总差价 = max(0, 总回款 − Σ被覆盖垫付)。分配只影响每对结清状态的展示，不影响总口径。
  4. 部分到账（300 < 430 未结清）：同规则 FIFO，无超收 → 差价 0，缺口自动正确（等待后续或认赔）。
  5. 只扫当前账本的未结清腿（配对同账本约束）；跨账本垫付各自结算。
- **认赔关闭**："剩下的他不会给了 / 这笔认赔关了 / 差的部分算我的" → update 意图既有改字段机制设 `proxy_closed`（落 update_or_delete 家族，前门不动）；确认文案预览缺口金额与归属月份（"缺口 40 将计入 3 月支出"）；重开同路径置回 false。关闭预览口径与 §5.1 一致（同币种原币直减）。
- **agent 报表**：两处 income 求和 + analysis 月度工具补差价与缺口（§5.3），agent 回复把差价列为收入一部分、缺口列为支出一部分；分组呈现时挂「代购收入」类别。
- **eval 守门**：`proxy-pay`、`proxy-collect`、`proxy-settle`、`proxy-close` 四例（跑法 env 覆盖同 refund 设计 §8：`MODEL_NAME=deepseek-flash LLM_MODEL= uv run python scripts/eval_classifier.py --models ds-flash` + `--compare`；`tests/test_eval_cases.py` 补用例）。

## 9. UI 呈现

- 交易列表 `TypeBadge` 加两型（proxy_out = 代购垫付、proxy_in = 代购回款，zh 文案；en 字典同步）；回款腿同 refund 的 ↩ 惯例：`proxy_txn_id` 行显示 `↩ #N` 链接，点击拉原垫付腿开编辑弹窗（链接服务端不可改）；垫付腿关闭态显示认赔标记。
- Type 筛选下拉加两型（`tx_type` 透传）。
- `daySummary` 日小计**自动跳过**两型（现有实现只数 income/expense）——理由要说诚实版本：daySummary 数的是**行级毛额**，而差价/缺口是统计层派生值、不是一行交易，没有可数的行；毛额腿与 transfer/adjustment/refund 同惯例不进日小计，差价的披露（月报「代购差价」行）归 slice 4。回归测试钉住的是"两型不进日小计"这个行为，不是借来的 refund 论证。
- i18n：文案键同时进 `src/lib/locales/{zh,en}.ts`，`i18n.test.tsx` parity 守门（MEMORY 2026-10-14）。

## 10. 边界情况

| # | 场景 | 行为 |
|---|---|---|
| 1 | 垫付后未回款 | 两侧统计皆 0；账户余额 −out（欠款观察口） |
| 2 | 回款 < 垫付（部分/不足） | 关闭前不进统计；认赔关闭后缺口进总支出（垫付当月）；后续回款自愈缩小缺口、过垫付额翻成差价 |
| 3 | 回款 > 垫付 | 差价进总收入，落 crossing 回款当月 |
| 4 | 多笔回款拆分 | 逐腿增量差价（§5.1），Σ无封顶（超收合法，与 refund cap 相反） |
| 5 | 跨币种 | 各自 FX → base_amount 求差；同币种继承垫付汇率（率无关，差价与缺口同理） |
| 6 | 预付（先收款后垫付） | 创建序要求 out 腿先在（FK）；补记时先录垫付（可真实过去日期）再录回款 |
| 7 | 回款到不同账户 | 允许；余额按真实资金流 |
| 8 | 一笔回款覆盖多笔垫付 | 结算计划流（§8 lump settlement）：一次确认拆 N 条 proxy_in 各自链接（单 FK 不变）；贪心分配保证总差价恒对。**纪律约束**：手工把 445 全挂单个 100 垫付会虚增收入 345——agent 永远不这么提议，但超收无法与合法差价机械区分（105/100 合法），无服务层硬校验 |
| 9 | 垫付本身被商家退款 | v1 不支持（refund 原交易限 expense）：无回款腿时删垫付腿、改记普通 expense、再走 refund |
| 10 | 结单对账 / 表格导入联动 | **本期不做**（mirror refund #10）；结单/账单里的代购条目按普通条目匹配 |
| 11 | 遗留数据 | 纯增量，无回填 |
| 12 | 代购腿的 category / item_lines | 可选，纯展示，统计永不见（差价的类别归属是「代购收入」桶，与腿上的 category 无关） |
| 13 | 误关 / 认赔后反悔 | `proxy_closed` 置回 FALSE 即重开；差价/缺口全为无状态派生，历史月报自动回算，无不可逆写入 |

## 11. 迁移

Alembic additive revision：`proxy_txn_id` nullable FK（带索引）+ `proxy_closed` boolean（server_default false）+ 两个 check constraint（`ck_transactions_proxy_link`、`ck_transactions_proxy_closed`）；枚举 `native_enum=False` 为 VARCHAR + check，加值安全。无新表 → 三处模型导入（main/env/conftest）无需动。SQLite 测试无感。

## 12. 分片与测试

- **Slice 1（核心记账 + 总口径）**：✅ 已实现（模型/迁移/服务层/REST/flows/summary+monthly 差价与缺口；测试 33 例）
  done-when：垫付 100 + 回款 105 → summary `income=5, expense=0`，count 含两腿；只垫付 → `0/0` 且账户余额 −100；垫 100 回 60 + 认赔关闭 → 垫付月 `expense=40`，关闭后余额不变；认赔后再回 50 → 缺口回 0、差价 +10 落新回款月；拆分回款 60+50 → 第二腿当月差价 10；同币种跨期汇率漂移 → 差价恰为原币差（0）、缺口恰为原币差；PUT 改链 / 转型 / 他型带字段 422、删带链垫付 409。
- **Slice 2（agent）**：✅ 已实现（extractor type/proxy_ref 槽位与触发词；`search_proxy_candidates`/`plan_proxy_settlement`/`proxy_repayment_totals`/`unsettled_advances` 服务层；HITL confirm/pick：sticky `proxy_confirmed`、type 钉死、`^#\d+$` 零 LLM 旁路（marker `proxy_pick`）、同币种继承垫付汇率跳 mismatch 菜单、未提币种默认垫付币种、未提账户默认垫付账户（回执披露）；lump settlement：触发=lump 词（几笔/一起/一次性等，仅在 proxy_in 流内）或唯一候选金额>2×剩余且≥2 未结清，流程=账户问→计划 interrupt→一次确认→一个事务落 N 行（全额腿=垫付币种继承汇率，尾腿=回款币种）；认赔：update 意图 + `proxy_closed`（字符串先纠正），确认 interrupt 预览缺口与归属月，重开同路径；agent 报表：reports 两处 + monthly_summary_tool 补差价/缺口；eval 四例全过，连续两次 100/100 intent、零回退）。
  done-when："帮朋友垫付了100" 落 proxy_out；"他把代购的钱105转我了" 候选确认带差价预览后落链接的 proxy_in；"他把之前三笔的钱445一起转我了" 出完整分配计划、一次确认落 3 行；"剩下的40他不会给了" 关闭带缺口预览；eval (96+4)/(96+4) 零回退。独立 review 修复：`merge_resume_fields` 跳过空容器（认赔散文确认轮 updates:{} 不再拍掉存量）、`_proxy_pair_net` 跨币种历史腿改 base 口径、trigger №2 统一账本币比较。
- **Slice 3（前端）**：✅ 已实现（TypeBadge/TYPE_LABEL_KEYS 加两型，proxy_out=teal、proxy_in=cyan；筛选下拉两型透传 tx_type；`openRefundOriginal` 改名 `openLinkedOriginal`，refund 与 proxy_in 的 `↩ #N` 共用，proxy 链接 title=「打开原垫付」；认赔 chip=「认赔」/"Written off" 挂 TypeBadge 旁（desktop+mobile）；locales 新增 type.proxy_out/proxy_in、tx.openProxyAdvance、tx.proxyClosed 四键双字典，parity 测试自动守门；daySummary 零改动（本就只数 income/expense），回归测试钉住且变异验证）。
  done-when（全满足）：TypeBadge/报表文案 zh-en 双语；筛选 tx_type=proxy_out 直达；proxy_in 行 ↩ 点击拉原垫付开编辑弹窗；关闭垫付显认赔标记；daySummary 不数两型。
- **Slice 4（次级口径）**：✅ 已实现（`account_flow_summary` 差价/缺口进账户合计——锚点各随己腿：差价入 crossing 回款腿账户的 total_income、缺口入垫付账户的 total_expense，全时窗含表外，跨币种派生额按 base×live rate 换算（`_base_amount_in_account_currency`，与既有 `_converted_to_account_currency` 共享 `_live_rate`）；agent 月报（report_period_node）披露行：`💬 代购差价: X（计入收入，类别「代购收入」）` / `⚠️ 认赔缺口: X（计入支出，归属垫付当月）`，仅非零时出现；`monthly_summary_tool` 新增 proxy_surplus/proxy_shortfall JSON 字段供 analyst 归因披露）。
  done-when：垫100/回105 同账户 → 账户 summary income=5.00；关闭垫100/回60 → 垫付账户 expense=40.00；跨账户锚点各自只计己侧派生值；未关闭缺口不入；TWD base 派生额 ×live rate 入 HKD 账户；月报双零时无披露行；全量 1147 例零回归。

测试布局 mirror refund：`tests/test_proxy_txn.py`（DB 约束 / REST / 统计净额 / agent 流四段）+ eval 四例 + 前端回归。agent 多轮 runtime 测试用自建 session 提交种子（test_refund_txn 的 TestAgentRefund 模式，MEMORY 2026-10-14）。

## 13. 已定决策（原 open questions，2026-拍板）

1. ~~回款不足的缺口算不算总支出~~ → **算，但必须显式认赔**（`proxy_closed`），归属垫付当月；机制与理由见 §2 排除变体、§5.1。
2. ~~差价在收入维度分组里的归属~~ → 固定类别**「代购收入」**（懒创建 per-user），见 §5.5。
3. ~~类型值命名~~ → 英文 `proxy_out` / `proxy_in`，链接列 `proxy_txn_id`，服务层 `services/proxy.py`。
