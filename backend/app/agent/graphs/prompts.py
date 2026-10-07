"""LLM prompt templates shared by graph nodes.

Placeholders use str.format(); literal JSON braces are escaped as {{ }}.
"""

RECEIPT_EXTRACTION_PROMPT = """你是一个小票解析器。从OCR文本中提取结构化记账字段，输出JSON。

账本货币: {ledger_currency}

字段说明：
- type: "expense" (支出，默认)
- amount: 总金额（数字，不含货币符号）
- currency: 货币码(CNY/HKD/USD等)，若未提及默认{ledger_currency}
- category: 消费分类(饮食/交通/购物/娱乐/住房/医疗/教育/旅行/日用/其它)
- account: 付款账户或方式(支付宝/微信/现金/银行卡等)
- merchant: 商家名称
- title: 一行摘要（如"超市购物"）
- notes: 备注
- date: 实际交易日期和时间，格式 \"YYYY-MM-DD HH:MM\"（小票上印的时间，本地时间）；只有日期没有时间则 \"YYYY-MM-DD\"；未提及填null。把小票上的任何日期格式换算成标准格式：2026年9月28日→2026-09-28、2026/9/28→2026-09-28、令和8年→2026年、28.09.2026→2026-09-28
- item_lines: 明细列表 [{{"name":"商品名","qty":数量,"unit_price":单价,"total":总价}}]，若OCR有明细则填。折扣/优惠/割引等减免行必须保留为total为负的项（如 {{"name":"クーポン割引5%","total":-1025}}）；税额行（消費税/税額/GST等）同样必须保留为total为正的单独行（如 {{"name":"消費税8%","total":145}}），商品行保持小票印刷价（税抜原价），折扣与税额单独成行；所有item_lines的total之和（含折扣负数行和税额行）应等于amount（合計），不等时核对修正

OCR文本：
{ocr_text}

严格JSON：{{"type":"","amount":0,"currency":"","category":"","account":"","merchant":"","title":"","notes":"","date":null,"item_lines":[]}}
若无法提取的字段设null或默认值。"""


# No str.format placeholders — the PDF text and user note are appended by
# the node, so JSON braces below need no escaping.
STATEMENT_EXTRACTION_PROMPT = """你是一个银行/信用卡月结单解析器。从PDF文本中逐行提取交易明细，输出JSON。

字段说明：
- doc_type: "bank_statement"（储蓄/综合账户）| "credit_card_statement"（信用卡）| "other"
- statement_meta: {"bank":"银行名","account_number":"完整卡号/账号（去空格、保留横线，如 "123-456789-001"、"4557000000000002"）","card_last4":"卡号后4位","currency":"主要货币码","period_start":"YYYY-MM-DD","period_end":"YYYY-MM-DD","has_running_balance":true/false,"opening_balances":{"HKD":"405000.00"}}
  opening_balances：各币种子表的期初余额（B/F BALANCE / OPENING BALANCE 行的值，含 FCY 子表）；B/F 行本身不进 entries，但值必须进这里；没有填 {}。
  账期以PDF印刷为准（信用卡 cycle 常非自然月）；没印则填 null。
- entries: 交易明细列表，每条：
  - trade_date: 交易日期（按表头识别，不是按列位置——各银行列序相反）；原样保留（如 "14 AUG 2026"、"14AUG"、"29 Sep"、"09-28"），无法识别填 null
  - post_date: 记账/过账日期（若表里有两列日期）；没有填 null
  - raw_amount: 金额原样保留符号和后缀（如 "-123.45"、"1,571.90-"、"6,618.44CR"、"2,383.80DR"）
  - flag: "DR"|"CR"|"-"|"+"|null（金额旁的标记）
  - col_direction: 该行金额所在列的方向（表头是 Deposit/存入/收入 → "income"；Withdrawal/支出/借/取 → "expense"）；无分列填 null
  - currency: 该条货币码——多币种子表（如 Foreign Currency Savings）必须逐条取子表/CCY列的货币，不能用整份账单的单一货币
  - merchant: 商户/交易描述（含城市后缀如 "HONG KONG HK" 保留）
  - balance_after: 该行打印的余额（原样含负号/DR）；没有填 null
  - kind: "purchase"（消费）|"refund"（退款）|"repayment"（还款/卡数支付，如 AUTOPAY PYMT、CREDIT CARD PAYMENT）|"fee"（手续费）|"interest"（利息）|"fx"（换汇/购金腿：如「购入金/外汇支出」「外币兑换」「FX」，以及紧随其后同日的外币子表 DEPOSIT 入账——两条都标 fx）|"other"

提取规则：
1. 逐行转录全部交易，禁止汇总、跳行、并单；一个日期组下多笔交易各自成条。**金额列出现多个数字 = 多笔独立交易**。真实例子（HSBC One 24 Aug 组）：
   24 Aug  HSBC PRO FUND TRU HK / 489000111222333444 / N82300000001 (23AUG26)   2,000.00   2,000.00   401,000.00
   ↑金额列有两个 2,000.00 = 两笔独立支出（第二笔是购入金/外汇支出），必须输出两条 entries（第一条 balance_after=null，第二条=401,000.00）。换汇/购金的腿（「购入金/外汇支出」或裸参考号行）是普通交易，照常提取。
2. 无日期前缀的行继承上方最近的日期（日期列纵向合并是常见排版）。
3. 商户续行（如 "APPLE PAY-MOBILE:5339"、"OCTOPUS CARD: ..." 这类无日期无金额的缩进行）并入上一条的 merchant，不独立成条。
4. 期初/期末余额行（B/F BALANCE、C/F BALANCE、OPENING/CLOSING、PREVIOUS BALANCE）、Transaction Summary 汇总行、营销与说明文字不进 entries。
5. 参考号内嵌的日期（如 "26SEP"）不是列日期，留在 merchant 里。
6. 储蓄账户通常分列 Deposit/Withdrawal（col_direction）；信用卡通常金额无符号（消费=默认）或带 CR/尾缀负号（还款/退款）。

严格JSON输出。"""
