# 月结单 PDF 对账 — 设计

> 状态：已实现（最终版，2026-10-10 完成验证、2026-10-12 归档；实现见 `backend/app/agent/graphs/nodes/statements.py`，设计稿 v2 全部落地，替代已废弃的截图对账方案）。
> 需求：用户上传银行/信用卡**月结单 PDF** → 提取关键信息（日期、收支金额、商户等）→ 与数据库已有记录对比 → **校验漏记 + 记错**。
> 匹配规则（用户定）：以金额为主，日期 ±2 天 buffer，商户仅作补充/辅助。各银行表达不一：正负号 / 全正数 / CR 表收入 / 信用卡入账延迟；商户与用户记录不一致（微信买西瓜 vs 记录"西瓜 信用卡"）。

## 1. 问题模型

对账 = 两个集合的匹配 + 异常配对：

- **S** = PDF 抽出的一组流水（日期、金额、方向、币种、商户）
- **T** = 用户已记录交易（txn_date、original_amount、type、currency、merchant、account）

| 结果 | 含义 | 动作 |
|------|------|------|
| matched | S↔T 精确对应 | 不动；可补充商户的单独列为待确认操作（§7） |
| missing（漏记） | S 有、T 无 | HITL 确认后补记 |
| mismatch（记错） | S 与 T 大概率同一笔但有字段不一致 | HITL 确认后按账单值修正 |
| uncertain | 弱证据（币种存疑 / 余额校验失败 / 多候选） | 列出让用户判断，不动作 |
| reverse-diff | T 有、S 无（限账单期内该账户） | 仅提示（未入账/记错账户的线索） |
| excluded | 还款/手续费/利息行 | 单列不动作（transfer 语义，v2） |

## 2. 入口与文件链路（PDF 是新文件类型）

现状：`upload.py` 只收图片（normalize 后存，MIME 白名单 image/*），`ChatRequest.image_path` → state.image_path → classifier 见图+无文本短路到 parse_receipt。

改动：

1. **`routers/upload.py`**：接受 `application/pdf`（不压缩，原样存 uploads 目录，上限 20MB），返回同样的 `UploadResponse.url`。
2. **前端 `chat.tsx:384`**：MIME 白名单加 `application/pdf`；PDF 显示为 📄 chip（点击新窗口打开），不进 `<img>` 预览。历史消息里 `.pdf` 结尾的 image_url 同样渲染 chip。
3. **`ChatRequest` / runtime / state**：新增 `file_path`（不复用 image_path——语义清晰，receipt 流完全不触发）。state 加 `file_path: Optional[str]`（LangGraph 需在 schema 声明，否则丢键）。
4. **classifier**：`file_path` 存在 → intent 直接 `parse_statement`（节点消费 file_path 前校验路径归属 UPLOAD_DIR，防 payload 直传任意服务器路径）（无文本时短路，有文本时也以文件为主，附言作账户 hint）。图片照旧走 parse_receipt——**不做**图片账单路径（已废弃）。
5. **chat_messages.image_url** 存 PDF 的 url（列复用，前端按扩展名分流渲染）。
6. **PDF 生命周期 = 消息生命周期**：删除对话框里发 PDF 的那条消息 → 复用现有引用计数清理（agent.py 删除端点：无人再引用则连文件一起删；`.pdf` 无 thumb 变体，现有分支天然容错），达到"对完账删消息即清文件省空间/去敏感数据"。pending 中的 resume 不依赖文件（entries 已进 state）；文件删了只影响回看，不影响对账。

Signal 通道不支持 PDF 上传，v1 仅前端（非目标）。

## 3. 提取流水线：文本层优先，OCR 兜底

银行月结单绝大多数是**电子版 PDF（有文本层）**——直接抽文本零错读，比 OCR 质量高得多。分层：

```
PDF 文件
 ├─ pymupdf 打开（加密 → HITL 要密码，见 §6）
 ├─ 文本层抽取（fitz get_text(sort=True)——视觉行序保表格整行；默认块序会把行拆成逐列碎片，真实 HSBC/恒生样本验证过）→ 按页拼接，带页码标记
 │    └─ 文本量充足（≥ N 字符/页均值）→ 走 LLM 解析
 └─ 文本层稀疏（扫描版）→ 每页渲染 PNG (~180dpi) → 逐页现有 vLLM OCR → 拼接
      └─ 页数上限 RECONCILE_MAX_PAGES（默认 12），超出提示按账期拆分上传
 → LLM 解析（STATEMENT_EXTRACTION_PROMPT）→ entries JSON
 → 确定性规范化 normalize_statement_entries()（纯代码）
 → match_statement()（纯代码 + DB）
 → 对账报告 + HITL pending
```

依赖：`uv add pymupdf`（AGPL——自托管个人项目无分发，可用；若介意换 pypdfium2 Apache-2.0，API 稍糙）。

**托管推理模型注意**（实测 deepseek-flash）：thinking 不关会吃光 token 预算（finish=length 且可见输出 0 字节，重跑结果随机）——抽取请求需带 `thinking: {"type": "disabled"}`（或 `reasoning_effort: "none"`）；本地 vLLM 对应用 `chat_template_kwargs.enable_thinking=false`（现有 OCR_SKIP_THINKING 机制）。

### 3.1 STATEMENT_EXTRACTION_PROMPT（prompts.py）

输出 schema（单 JSON，**逐行转录，禁止汇总/跳行/并单**）：

```json
{
  "doc_type": "bank_statement|credit_card_statement|other",
  "statement_meta": {"bank": "", "account_number": "", "card_last4": "", "currency": "HKD",
    "period_start": "2026-09-01", "period_end": "2026-09-30", "has_running_balance": true},
  "entries": [
    {"trade_date": "2026-09-28", "post_date": null, "raw_amount": "-123.45",
     "flag": "DR|CR|-|+|null", "col_direction": "expense|income|null",
     "currency": "HKD", "merchant": "WECHAT PAY", "balance_after": "5000.00",
     "kind": "purchase|refund|repayment|fee|interest|other"}
  ]
}
```

要点：
- raw_amount **原样保留符号**（含尾缀负号 `1571.90-` 与 `CR` 后缀——真实样本里还款行两种都出现）；col_direction 记录所在列表头方向（Deposit/Withdrawal、收入/支出、借/贷、存/取分列都实测存在）。
- **双日期列的列序各银行相反**（HSBC Red 是 Post 在前 Trans 在后，Hang Seng enjoy 相反）——必须按表头文字映射 trade_date/post_date，绝不按位置假设。
- 商户续行（`APPLE PAY-MOBILE:53**`、`OCTOPUS CARD: 0169563*** AUTO ADD-VALUE` 这类无日期无金额的缩进行）并入上一条 entry 的描述，不独立成行。
- **多币种子表**（实测 HSBC One：同一份 PDF 里 HKD Savings 表之后跟 FCY Savings 表，JPY 无小数金额如 `40,232`）——currency 是**逐条字段**，从子表标题/CCY 列取，不能用 statement 级单一货币；金额小数位数灵活（`751.2`、`40,232` 都合法）。B/F、C/F BALANCE 期开/期末行不进 entries。
- **日期列纵向合并**（实测恒生：同一日期组下多笔交易仅首行印日期，后续行无日期前缀）——无日期的行继承上方最近日期；参考号内嵌日期（如 `26SEP`）与列日期可能不一致，以列日期为准，参考号归描述。
- trade_date / post_date 双列都抽（信用卡交易日 vs 入账日）；日期原样（含无年份的 09-28），规范化交给代码。
- 期初/期末余额、汇总行、营销页文字不进 entries。
- kind 标记还款/手续费/利息（进 excluded）。
- 附言（"汇丰 对账"）作为账户 hint 拼进 prompt。
- **同日期组严禁并单**（实测 HSBC One 24 Aug 两笔 2,000 被并成一笔）：金额列出现多个数字 = 多笔交易；换汇/购金腿（"购入金/外汇支出"或裸参考号行）是普通交易照常提取。

### 3.2 normalize_statement_entries()（services/reconciliation.py，纯代码不信 LLM 推断）

1. **方向 type**，优先级：`balance_after` 相邻差额方向 > `col_direction` > `flag`（CR/收入/贷/存/转入/`+` → income；DR/支出/借/取/转出/`-` → expense）> LLM 猜测。冲突标 `dir_conflict=true` → uncertain。
2. **金额**：去千分位/货币符号，`Decimal`（小数位灵活：`751.2`、零小数币种的整数 `40,232` 都合法）；amount = abs(raw)。符号形态：前缀 `-`、尾缀 `-`（`1571.90-`）、`CR` 后缀、分列 Deposit/Withdrawal 均按方向规则归一。
3. **日期**：解析 2026年9月28日 / 2026/9/28 / 28.09.2026 / 14 AUG 2026 / 14AUG 紧凑式 / 09-28（无年份 → period 推断，跨年：月份 > 当前月+1 取上一年）；匹配用 `trade_date ?? post_date`，另一个进 notes。
   **用户记录惯例 = 交易日期（已确认）**：trade_date 是对账锚点；只有 post_date 的条目用宽窗口匹配（§4）——过账滞后不是记错。
4. **余额校验**（has_running_balance）：相邻 balance 差 == 带方向金额，不一致条目标 `balance_mismatch=true` → uncertain（OCR/解析错读的兜底，不静默丢）。余额符号：前缀负号、储蓄 DR 后缀 / 信用卡 CR 后缀 = 负（透支/溢缴），方向推断与校验均用带符号余额。
5. **过滤**：`kind ∈ {repayment, fee, interest}` → excluded 组。
6. 条目上限 `RECONCILE_MAX_ENTRIES`（默认 100，PDF 整月没问题）。

### 3.2b 账户自动匹配（卡号）——G2 增补

- `accounts.number`（"卡号"，全类型可空、不唯一——同号不同币合法，G1 加列）
- 抽取升级：`statement_meta.account_number` 取**完整号码**（银行 `123-456789-001`、卡 `4557 2810 0531 8824`），比较时空格/横线归一
- 解析顺序：**卡号精确匹配 → 匹配不到就问用户**（不做银行名静默模糊自动匹配）；同号多账户（HKD+JPY）按**条目币种分流**到对应货币账户
- 某币种在同号账户中无对应货币账户 → 该币种条目进**未核对（币种无对应账户）**，列出明细，不进补记建议——不让人误记换汇腿
- reverse-diff / 账户记错降级的作用域 = 本次对账匹配到的账户集合（可能多个）
- 信用卡单卡多币（DCC）按卡匹配不拆账户
- **抽取端点 = OCR_* 三件套**（云端 DeepSeek / Jetson 本地 vLLM），托管推理模型关 thinking + 400 回退本地参数
- **防并单三层**：prompt 具体例子（HSBC One 24 Aug）+ `opening_balances` 期初锚（首行组也可校验）+ 余额校验失败触发**一次证据驱动修复轮**（列出对不上的条目要求重抽；修不好保留 uncertain 标记可见）
- **补记账本按条目币种，与激活账本解耦**：唯一同币种账本直接用；**没有或多于一个 → 询问**（列候选账本）；激活账本不参与
- **换汇对 → 转账（H2）**：同一月结单内不同货币的支出+收入配对（信号：kind=fx【购入金/外汇支出/外币兑换/FX】或同日组（±1d）裸 `DEPOSIT` 外币入账的确定性兜底）→ 报告列「🔁 疑似换汇转账」，动词 `转<字母>` → 一笔 transfer：from=支出币种账户、to=入账币种账户、original_amount=支出腿实际值、to_amount=入账腿实际值（不折算）、账本=**支出币种**的账本；已存在的同额转账（同账户对+日期窗）自动消耗不重复建议；配对腿不再出现在漏记里

## 4. 匹配与"记错"检测 match_statement()

一次窗口查询：`Transaction.user_id == uid AND txn_date ∈ [period_start - buffer, period_end + buffer]`，**跨账本、不限账户**（账户/商户都是弱信号——"微信买西瓜"场景），按 type 分池。

**第一轮：Tier-1 精确匹配（贪心一对一）**
- 条件：`currency` 相等 且 `original_amount` 精确相等（Decimal）且 type 一致，日期在窗口内。
- **日期窗口**：有 trade_date 的条目 ±`RECONCILE_DATE_BUFFER_DAYS`（默认 2）；仅 post_date 的条目 ±`RECONCILE_POST_DATE_BUFFER_DAYS`（默认 5，过账滞后跨境可达数日；用户按交易日记账，滞后≠记错）。
- 同额多笔（两杯同价咖啡）：entries 按（候选数升序， 日期）排序逐条分配，已消耗 txn 移出候选池；池内排序用 日期接近度 + 商户/标题模糊相似度。

**第二轮：记错配对（unmatched S × unmatched T，找"大概率同一笔但记错了"）**

| 配对条件 | 判定 | 修正动作（确认后） |
|----------|------|--------------------|
| 日期 ±2d + type 同 + 商户模糊 ≥ 阈值 + 金额不等 | **金额记错** | update amount（重算 base_amount/rate） |
| 日期 ±2d + 金额精确相等 + type 相反 | **方向记反** | update type |
| 日期 ±2d + 数值相等 + currency 不同 | **币种记错** | update currency（重算 base） |
| 商户模糊 ≥ 阈值 + 金额精确 + 日期在 period 内但窗外 + 候选唯一 + **entry 有 trade_date** | **日期记错**（弱：订阅/固定额会误报，唯一候选才报；仅过账日的条目不适用——无法区分滞后与记错，落 uncertain） | update txn_date |
| Tier-1 中一笔 S 消耗了 T₁，剩余 T₂ 同额同窗口且商户相似 | **重复记录** | 提示删除 T₂（确认后 delete） |
| entry 无候选 + 另一**非账单账户**上的 txn 金额/币种/type 精确相等且日期在窗口 | **账户记错**（记在微信/现金，实际走了这张卡；同日同额双付的巧合由确认制兜底） | update account_id → 账单账户 |

记错配对全部进 **mismatch** 桶，回复中并列展示账单值 vs 记录值，**必须用户确认才改**（走现有 update_transaction / delete_transaction 逻辑）。配对窗口同 Tier-1（trade ±2d / 仅过账日 ±5d）。未配上的才落 missing；仅过账日条目若窗口外存在期内同额同币种记录 → uncertain（滞后超预期或漏记待确认，不作补记建议）。

**账期（statement_meta.period）的利用**——period 一律以 PDF 为准（信用卡 cycle 常非自然月，绝不假设日历月）：
1. 匹配 T-pool 查询窗口的锚点：`[period_start - buffer, period_end + buffer]`；
2. 无年份日期的年份推断（§3.2）；
3. **抽取合理性校验**：trade_date 落在 `[period_start - 7d, period_end + 7d]` 之外 → 解析可疑（垃圾行/幻觉行）→ uncertain；
4. PDF 未印 period → 用 entries 的 min/max 日期推导，并在报告标注"账期为推导"（reverse-diff 置信度降级）。

**reverse-diff（账上有、账单没有）具体算法**：
1. 池：`account_id == 账单账户` 且 `type != transfer`（还款对应账单 excluded 行，v2 再自动配）且 `txn_date ∈ [period_start - post_buffer, period_end]`——**期后不报**（月末交易延至下期是常态）；
2. 剔除已被 Tier-1 消耗或被 mismatch/uncertain 配对引用的 txn（不双报）；
3. 分层标注：txn_date 落在 `[period_end - post_buffer, period_end]` → 标"可能延至下期入账"；期初前（period_start 前）→ 标"边界过账，可能属上/本期"；其余 → "记错账户/日期的候选线索"；
4. 仅提示不动作（v1）。

**其余**：无任何候选 → missing；仅弱证据（币种不同金额近似、余额校验失败、多候选难分、period ±7d 外）→ uncertain。

## 5. 报告格式与 HITL

```
🔍 月结单对账（HSBC •1234，2026-09-01~09-30，共 32 笔）
✅ 已记录 26 笔
✏️ 疑似记错 2 笔：
  A. 09-28 微信：账单 128.00 / 记录 182.00 (#123)
  B. 09-15 退款：账单为收入，记录为支出 (#98)
📄 可补充商户 2 笔：
  C. #123 商户空 → 填 WECHAT PAY
  D. #130 与账单商户不同 → notes 追加「账单商户: AMZN」
🕳 疑似漏记 3 笔：
  1. 09-28 微信 128.00 HKD
  2. 09-30 AMZN 1234.00 HKD
❓ 待确认 1 笔：09-15 微信 99.00（账上有 99.10 CNY 同日，币种不同）
💡 账上有、账单没有 2 笔（可能未入账或记在别的账户）
⚠️ 未核对（还款/手续费 1 笔）
回复操作：「1 2」补记漏记；「改A」「删B」修正记错；「填C D」补充商户；也可「全部补记」或「忽略」
```

- `interrupt_payload.options`：`[{全部补记}, {忽略}]`；自由文本 grammar：纯数字/范围 = 补记，`改<字母>` = 修正，`删<字母>` = 删重复，`填<字母>` = 补充商户，`全部补记` / `忽略`。**原则：任何数据变更（补记/修正/删除/填商户）都必须用户确认后才执行，系统不做静默写入。**
- Resume 复用 runtime pending（step=parse_statement，TTL 同现有）；一次回复可混合多操作，执行后汇总回复（每笔带 #ID）。

## 6. HITL 阶段（最多三段，都是现有机制）

1. **密码**：pymupdf 打开失败且 `needs_pass` → 追问"PDF 有密码，请回复密码"；重试一次仍错则放弃（密码不落日志、不持久化）。
2. **账户**（§3.2b）：`statement_meta.account_number` 卡号精确匹配（空格/横线归一）→ 同号多账户按条目币种分流 → 匹配不到 → 反问 + 账户按钮 options。账户决定补记的 account（逐币种）、reverse-diff 范围（账户集合），不影响匹配。账本轮回答匹配不到账本名时重扫该币种唯一账本（`_ledger_answer_or_rescan`，「已新建」场景，chat 2026-10-12 回归）。
3. **操作选择**（§5）。

**0. 断线找回（前置段，stage=file_recover）**：裸文本命中 parse_statement 且无附件时，查 `chat_messages`（role=user、`image_url` 非空、`FILE_RECOVER_WINDOW_H`（默认 24h）窗口内、id 倒序前 10 条），扩展名 ∈ {.pdf,.csv,.xlsx,.xls} 且文件仍在 UPLOAD_DIR → 发确认问「检测到你 N 分钟前上传过…要用它继续对账吗？」（按钮 用/不用）；仅明确肯定词（`_RECOVER_YES_WORDS`）才把该文件当重发重放（yes 词不落附言），其余任何回复回到常规"请发送文件"。收据图片永不触发；pending TTL 断掉后的续接靠持久状态（aliases/已补记块）自动跳过已完成部分，只有当轮"跳过"类决定需要重答。resume 时若用户已带新 file_path → 新文件优先，不劫持。**重放的 file_path 必须随中断结果返回并进 runtime 挂起状态**（节点局部注入无效：后续 HITL 轮 resume 看不到文件会整体掉回"请发送文件"，chat 2026-10-12 939→940 回归）。重放是全新走查，asked_count 归零——不继承死走查的追问预算，否则叠加 runtime 已知的每次保存 +1（阈值 3 实际只剩两问），重走后第二个映射追问轮就被放弃阈值静默吞掉（chat 2026-10-13 989→994 回归：分类映射轮被吞、38 类全部落 NULL）。

账户轮/账本轮两层（P1c）：散文附言（首跑 hint）与散文回答（resume）在确定性解析落空后经 `_normalize_answers_llm`（复用 P1a 映射归一化）映射到账户/账本名，miss 走原重问/放弃；密码轮本身即裸文本。
操作轮两层（P1b）：正则动作语法全空时走与 import 相同的 flash op 归一化（record/fix/fill/ignore，无 remap），校验后翻译进现有 parsed 形状，执行器不变。

## 7. 补记 / 修正 / enrichment

- **补记**：type=规范化方向；account=resolved 账户；category 默认"其它"（复用 correction_hint 纠偏窗口）；title=merchant（无则取备注，再无则"账单补记"，报告明细行同规则 `entry_label`；备注尾部的合成 `入账 日期` 后缀属机核溯源，展示/标题一律 `strip_post_date_note` 剔除）；txn_date=trade_date；notes="账单对账补记" + 入账日；金额/币种 = statement currency，`_compute_base` 折算——historical+live 双取失败抛 `RateFetchError`，该笔"第 N 笔汇率不可得，未补记（留在漏记清单）"，宁可不补不可错折算（换汇转账同理：返回失败不写库）。
- **修正**：amount/type/currency/txn_date 单字段 update，复用 update_transaction 的重算逻辑（base_amount、exchange_rate 联动）；重复记录走 delete。
- **enrichment（matched，列单确认后执行）**：txn.merchant 为空 → 填账单商户（**只填空，绝不覆盖**）；不一致 → notes 追加"账单商户: …"。与补记/修正同属确认制操作（`填<字母>`），报告里逐条列出改什么，确认才写。

## 8. 配置项（agent/config.py + .env）

| 变量 | 默认 | 说明 |
|------|------|------|
| `RECONCILE_DATE_BUFFER_DAYS` | 2 | 匹配日期窗口（trade_date 条目） |
| `RECONCILE_POST_DATE_BUFFER_DAYS` | 5 | 仅过账日条目的宽窗口（过账滞后容差） |
| `RECONCILE_MAX_ENTRIES` | 100 | 单文件条目上限 |
| `RECONCILE_MAX_PAGES` | 12 | 扫描版逐页 OCR 页数上限 |
| `MERCHANT_FUZZY_THRESHOLD` | 0.6 | 记错配对的商户模糊阈值 |
| `FILE_RECOVER_WINDOW_H` | 24 | 断线找回：裸 parse_statement 可重提最近上传账单文件的窗口（小时） |

## 9. 代码落点

| 文件 | 改动 |
|------|------|
| `routers/upload.py` | 收 PDF（白名单 + 大小上限 + 原样存） |
| `routers/agent.py` ChatRequest | +file_path |
| `agent/runtime.py` | chat() 透传 file_path |
| `agent/state.py` | +file_path |
| `agent/graphs/classifier.py` | +parse_statement intent（file_path 短路 + 文本关键词对账/账单/月结单） |
| `agent/graphs/routing.py` | NodeSpec +1 |
| `agent/graphs/prompts.py` | STATEMENT_EXTRACTION_PROMPT |
| `agent/graphs/nodes/statements.py` | **新**：parse_statement_node（密码→账户→报告→操作 四阶段 resume） |
| `services/pdf_extract.py` | **新**：PDF 文本层/渲染 OCR/密码（pymupdf 封装，无 LLM） |
| `services/reconciliation.py` | **新**：normalize_statement_entries / match_statement（纯函数+DB） |
| `backend/pyproject.toml` | +pymupdf（uv add） |
| `frontend/src/routes/chat.tsx` | MIME 白名单 + PDF chip 渲染 |
| `frontend/src/lib/api.ts` | 上传类型说明同步 |

## 10. 测试计划（与实现同批交付，SQLite + mock LLM）

1. `tests/test_pdf_extract.py`：fixture 小 PDF（pymupdf 生成）文本层抽取；扫描路径 mock 渲染+OCR；加密 → needs_pass。
2. `tests/test_reconciliation.py`（纯函数，无 LLM/DB mock）：
   - 方向四形态（±号、全正数+分列、CR/DR、余额差额优先级、冲突标脏）
   - 无年份日期 + period 推断 + 跨年；trade/post 双列
   - 余额校验错读 → uncertain
   - Tier-1：精确、±2d 边界（2d 内/3d 外）、同额两笔贪心、type 不符不配
   - 双日期：trade/post 双列 → 用 trade 匹配、post 进 notes；仅 post_date → ±5d 宽窗口内匹配成功且不触发日期记错建议；有 trade_date 且窗外+商户金额精确唯一 → 日期记错建议
   - 记错六类配对各自成立 + 各自的反例（含账户记错：同日同额但已被消耗不重复配；订阅同额不误报日期记错：候选非唯一即不报）
   - reverse-diff：账户范围（别的账户不进）、transfer 排除、期后不报、月末标"下期"、被 mismatch 引用不双报、period 缺失时推导+降级标注
   - entries 落 period ±7d 外 → uncertain
3. `tests/test_statement_node.py`（mock pdf_extract + get_text_llm）：
   - 全流程：PDF → 报告 → pending；resume「1 2」补记、「改A」修金额（断言 base_amount 联动）、「删B」、「填C」补商户、「忽略」、混合操作一轮
   - 密码 HITL 一轮；账户追问 options
   - 断线找回：近期上传 → offer 中断（stage/options）→ 「用」真重放进 import（账户追问出现）、「不用」回请发文件、超窗/仅 jpeg 不 offer、file_recover 挂起时新 file_path 优先
   - enrichment 确认制：未选「填」不改 merchant/notes；「填C」只填空不覆盖
   - classifier 路由：file_path+无文本 → parse_statement；文本"对账"+file → parse_statement；图片仍 parse_receipt
4. 前端 `chat.test.tsx`：PDF 选择/发送/chip 渲染；REST 测试：删除带 PDF 的消息 → 文件从 uploads 目录移除（引用计数：两条消息同 URL 时保留）。

## 11. 边界与风险

- **扫描版大 PDF 逐页 OCR 慢**（~10s/页）：页数上限 + 回复进度说明；电子版（主流）走文本层秒级。
- **LLM 并单/漏行**：对不上就进 missing，用户可见，不静默错。
- **记错误报**：全部要确认才动数据；弱证据（日期记错）加唯一候选条件。
- **纯组合摘要 PDF**（无交易表，实测 HSBC One 样本）→ entries 为空 → 回复"该 PDF 只有组合摘要、无交易明细，请下载含交易明细的月结单"，不进对账。
- **敏感文件驻留**：月结单含个人信息，靠"删消息即删文件"治理（§2.6）；回复文案在对账完成后提醒一句可删除。
- **跨月补发 PDF / 多文件多次发**：每条消息独立对账，已补记/修正的下轮自动 matched——幂等。
- **同额密集小额**：greedy + 排序缓解；错配最坏后果是漏记误判 matched，reverse-diff 区会露出线索。

## 12. v2 方向（不做）

- 还款/手续费：transfer 语义匹配 + 自动记 fee。
- reconciliation_runs 持久化、前端 diff 视图。
- 对账成功后自动给账户加 alias（HSBC → 汇丰Red）。
- Signal 通道 PDF。
- 跨账单勾稽：银行侧 `CREDIT CARD PAYMENT` ↔ 卡侧还款 CR 行自动配 transfer（实测同一笔 6,618.44 在 one_account 与 red 两份 PDF 里都出现，天然对账锚点）。
- 抽取结果缓存（同文件重发不重复解析）。
