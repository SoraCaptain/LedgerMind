消息 → /api/v1/agent/chat（Signal webhook 同路径）
   │
   ├─ ⓪ 确定性旁路（零 LLM，代码即真相）
   │   ├─ 仅图片无文本 ────────────→ parse_receipt
   │   ├─ 仅 PDF 无文本 ───────────→ parse_statement
   │   ├─ pending + parse_statement 追问中（序号/密码/改A…）→ 原路回流
   │   ├─ pending + 菜单答案（①②③/1/yes/取消…）→ 原路回流
   │   ├─ pending + 账本名（switch 选择轮）────→ 原路回流
   │   └─ pending + 退款候选轮 #id（refund_pick）→ 原路回流
   │
   ├─ L1 前门 router ── classifier.py INTENT_PROMPT（11 意图，无任何槽位）
   │   ├─ record_transaction      记账（支/收/转/补记）
   │   ├─ query_transactions      交易明细/某分类·账户有哪些
   │   ├─ report_summary          当前时段汇总（今天/周/月/年；「换X币统计」归此）
   │   ├─ report_period           过去/特定时段报告（上月/9月账单/2025/区间）
   │   ├─ analysis                对比/趋势/预测/口径质询（「是否包括X账户」）
   │   ├─ update_or_delete_transaction  改/删某笔
   │   ├─ parse_receipt           图片（小票/截图）
   │   ├─ parse_statement         月结单 PDF / 明确要求对账
   │   ├─ budget      ──┐
   │   ├─ manage      ──┼─→ L2 家族分发（见下）
   │   └─ help         闲聊/无关兜底
   │
   ├─ L2 专职小调用（extractors.py + classifier 内 gate）
   │   ├─ pending gate（pending 窗口时最先跑）
   │   │   ├─ 是回答 → 按挂起意图续走（瘦意图 gate 内合并 / 肥意图交 extractor 合并）
   │   │   ├─ 新话题 → 落回 L1 全新分类，answers_pending=false 丢弃旧字段
   │   │   └─ prompt 内 hitl_data 有界（≤2KB 原样，超出缩为键+计数+样本，硬项 2.5KB）：97 条导入块的完整 payload ≈54KB 会把每次散文判定变成 ~18k token 的大 prefill
   │   ├─ 肥意图 extractor ×5（槽位规则 + resume 合并 + 省略继承 + 确定性日期规则*)
   │   │   record / query_transactions / report_summary / report_period / update_or_delete
   │   ├─ dispatch_family("manage") → 13 成员 + 瘦槽位（一次调用）
   │   │   ├─ 账本：create / update / delete / switch / query_ledger_currency
   │   │   ├─ 账户：create / update(含表外) / delete / query_accounts(列表·类型·余额)
   │   │   ├─ 分类：manage_categories（建/列/改）
   │   │   ├─ 货币：add_currency · exchange_rate_query
   │   │   └─ 余额：adjust_balance（set/add，负号语义）
   │   └─ dispatch_family("budget") → 3 成员 + 槽位
   │       budget_set（总额+分类限额）/ budget_advice（建议）/ budget_status（执行情况）
   │
   ├─ L3 handler 节点（NODE_SPECS 单源，16 节点；HITL 追问/确认/按钮选项在此发生）
   │   ├─ record_transaction_node   缺金额/账户追问、币种错配三选、HITL 存储
   │   ├─ query / report_summary / report_period 节点（target_ledger/display_currency）
   │   ├─ update_or_delete_node     序号/tx_id 定位，改删确认
   │   ├─ budget_node               预算三成员共用
   │   ├─ analyst_node              工具循环（≤8 轮，防重复调用断路）
   │   ├─ parse_receipt_node        OCR/VLM → 记账（图片绑定交易）
   │   ├─ parse_statement_node      PDF抽取→对账匹配→六类差异确认→补记/改/删行动轮
   │   ├─ ledgers/accounts 各 3 节点 + tool_node（7 个单工具意图 + help）
   │   └─ （L2 的照片 override 在 dispatch 后重放：receipt 敌对成员 + 图片 → 强制 receipt）
   │
   ├─ L4 工具层（app/agent/tools/）
   │   ├─ analyst 只读集 7 + calculator：find_duplicates · suggest_category ·
   │   │   monthly_summary · compare_periods · spend_forecast · find_recurring ·
   │   │   list_transactions · calc
   │   ├─ 单工具：record/update/delete/query_transaction · ledger 增删改查切 ·
   │   │   account 增删·余额·类型 · category 增删改列 · currency 增·列·汇率·历史汇率 ·
   │   │   budget 设/查/状态/分类拆分建议 · adjust_account_balance
   │   └─ 视觉：ocr_image（deepseek-flash）· vlm_understand_image
   │
   └─ 横切
       ├─ HITL pending store（TTL 10min，静默丢弃陈年追问）
       ├─ SessionMemory（20 轮窗口，冷启动回灌 chat_messages）
       ├─ habit/profile 上下文（仅 record extractor 消费）
       └─ Langfuse

LedgerMind Agent
   │
   └── 消息入口 POST /api/v1/agent/chat（Signal webhook 同路径）
       │
       ├── ⓪ 确定性旁路 【零 LLM】
       │   ├── 仅图片、无文本 ──────────────────────→ parse_receipt
       │   ├── 仅 PDF、无文本 ──────────────────────→ parse_statement
       │   ├── 对账追问进行中（序号/密码/改A…）────→ 回流 parse_statement 节点
       │   ├── 追问 + 菜单答案（①②③/1/yes/取消…）─→ 回流发问节点
       │   ├── 追问 + 账本名（切账本选择轮）───────→ 回流记账节点
       │   └── 追问 + 退款候选轮 #id（refund_pick）→ 回流记账节点
       │
       ├── L1 前门路由 INTENT_PROMPT 【11 意图 · 无槽位】
       │   ├── record_transaction …………… 记一笔（支/收/转/补记）
       │   ├── query_transactions ………… 交易明细、某分类/账户有哪些
       │   ├── report_summary ……………… 当前时段汇总（今天/周/月/年；换X币统计）
       │   ├── report_period ……………… 过去/特定时段（上月/9月账单/2025/区间）
       │   ├── analysis ……………………… 对比/趋势/预测/口径质询
       │   ├── update_or_delete_transaction 改/删某笔交易
       │   ├── parse_receipt ……………… 图片（小票/截图）
       │   ├── parse_statement …………… 月结单 PDF / 明确要求对账
       │   ├── budget ──────────────────────────┐
       │   ├── manage ──────────────────────────┤
       │   └── help ……………………………… 闲聊/无关兜底
       │                                        │
       ├── L2 专职小调用（每类一个聚焦 prompt）◀──┘
       │   ├── pending gate（pending 窗口时最先跑；选项值随 pending 入 state，注进 gate prompt——等于某选项值/明确选某项算回答）
       │   │   ├── 判定=回答 → 按挂起意图续走
       │   │   │   ├── 瘦意图 → gate 内合并字段
       │   │   │   └── 肥意图 → 交 extractor 合并
       │   │   └── 判定=新话题 → 落回 L1 全新分类，answers_pending=false
       │   │
       │   ├── 肥意图 extractor ×5（槽位规则+resume合并+省略继承+日期规则*）
       │   │   ├── record_transaction_extractor
       │   │   ├── query_transactions_extractor
       │   │   ├── report_summary_extractor
       │   │   ├── report_period_extractor
       │   │   └── update_or_delete_extractor
       │   │
       │   └── dispatch_family（成员意图 + 瘦槽位，一次调用）
       │       ├── manage 家族（13 成员）
       │       │   ├── 账本 create / update / delete / switch / query_currency
       │       │   ├── 账户 create / update(含表外) / delete / query(列表·类型·余额)
       │       │   ├── 分类 manage_categories（建/列/改）
       │       │   ├── 货币 add_currency · exchange_rate_query
       │       │   └── 余额 adjust_balance（set/add，负号语义）
       │       └── budget 家族（3 成员）
       │           ├── budget_set（总额+分类限额）
       │           ├── budget_advice（建议规划）
       │           └── budget_status（执行情况）
       │
       ├── L3 handler 节点（NODE_SPECS 单源 · 16 节点 · HITL 在此发生）
       │   ├── record_transaction …… 缺字段追问、币种三选、菜单按钮
       │   ├── query_transactions / report_summary / report_period
       │   ├── update_or_delete …… 序号/tx_id 定位、改删确认
       │   ├── budget ……………………… 三成员共用
       │   ├── analyst …………………… 工具循环 ≤8 轮（防重复断路）
       │   ├── parse_receipt ………… OCR/VLM → 记账（图绑交易）
       │   ├── parse_statement …… PDF抽取→对账匹配→确认→行动轮
       │   ├── ledgers ×3 / accounts ×3
       │   └── tool_node ……………… 7 单工具意图 + help
       │
       ├── L4 工具层 app/agent/tools/
       │   ├── analyst 只读 7+1
       │   │   ├── find_duplicates / suggest_category / monthly_summary
       │   │   ├── compare_periods / spend_forecast / find_recurring
       │   │   └── list_transactions / calculator
       │   ├── 交易 record · update · delete · query
       │   ├── 账本 create · update · delete · list · get_active · switch
       │   ├── 账户 create · delete · list · balance · types · adjust_balance
       │   ├── 分类 create · update · delete · list
       │   ├── 货币 add · list · 汇率 · 历史汇率
       │   ├── 预算 set · get · status · 分类拆分建议
       │   └── 视觉 ocr_image（deepseek-flash）· vlm_understand_image
       │
       └── 横切设施
           ├── HITL pending store（TTL 10min，陈年追问静默丢弃）
           ├── SessionMemory（20 轮窗口，冷启动回灌 chat_messages）
           ├── habit / profile 上下文（仅 record extractor 消费）
           └── Langfuse 全链路追踪
