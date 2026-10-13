# Agent 灵活度提升计划（设计稿）

> 状态：未实施。证据基础：2026-10-12 全天真实对话（chat_messages 921–966），
> 五次撞墙全部是「轮次语法外的表达死于没看懂」。
> 红线（全阶段不变）：LLM 只产结构化意图；确定性校验 + 确认门处置；
> 绝不静默执行；fail-closed；每阶段配套回归测试 + 设计稿同步。

## 0. 背景与根因

今天的每一次修复（区间 → LLM 归一化 → 「已新建」rescan → 「对应的是」纠正）
都是**给单个轮次加语法**——反模式，永远追不完用户的表达。已验证的正确方向
是「确定性层优先 + 声明式兜底」，本计划把它产品化，并补齐缺失的能力本身。

| 今日撞墙 | 现状 | 由哪个阶段接住 |
|---|---|---|
| 「2-6=跳过」(925) | 已修（正则） | — |
| 「除了1都跳过」(945) | 已修（L2 归一化） | P1 通用化 |
| 「已新建」(947) | 已修（rescan） | P1 通用化 |
| 「wechat 对应的是 WechatHK」(955) | 已修（纠正语法） | P1 通用化 |
| 「八达通w的，全部记到八达通中，删除八达通w」(965) | **没看懂** | P3 能力 + P2 打断 |

## 1. P3（✅ 已实施 2026-10-12，待 commit）：账户合并/批量迁移

**为什么先做**：独立、小、直接接住 965 这类话；用户首次大导入后整理账户是
必然需求（今天 give-up 文案也在让用户「先整理账本」）。

实现落点（均已交付，tests/test_account_merge.py 7 例 + 全量绿（922 含并发
会话新增），classifier eval 91/91 intent 无回退）：

- `services/account_merge.py`：`merge_accounts(db, *, user_id, source_id,
  target_id, execute)`——dry-run 零变更；execute 迁移交易（付款方 + 转入
  方）、余额调整审计行、别名（CI 去重，**源账户名成为目标别名**，导入标签
  此后自动命中）、卡号继承（目标空时）；期初余额同币直加、跨币现汇折算
  （汇率不可得 fail-closed）；off_book/type 不一致进 warnings；LookupError=
  不存在、ValueError=自合并/汇率不可得。
- REST `POST /accounts/{id}/merge {target_account_id, execute}`：
  dry-run 摘要 / execute 执行。
- tool `merge_accounts_tool`（无 execute 先拿摘要，带 execute 才动）。
- manage 家族新成员 `merge_accounts`（槽位：source=被删的，target=保留的；
  前门 INTENT_PROMPT 不动），专用节点 `merge_accounts_node`：槽位缺 →
  追问；dry-run 摘要中断后**明确询问「迁移完成后是否删除源账户」**——
  「删除」=标准合并（别名/期初余额一并转移+删源）/「保留」=只迁交易与
  调整记录（源账户余额、别名原样保留）/「取消」；泛化确认词（确认/是）
  默认标准合并。
- 前端按钮：未做（可用 REST/对话）。

## 2. P1（系统杠杆）：声明式动作路由

**进度：P1a ✅ P1b ✅（2026-10-12，待 commit）——动作轮（import + statements）已并入 op 契约（record/fix/fill/ignore/remap），纠正正则退化为 remap 快路径；非分块报告 payload 自包含修复（remap redo 不再整轮重解析）；eval_phrasing 扩到 17 例（含动作轮 6 例），ds-flash 基线 17/17。1c ✅（statements 账户轮/账本轮接入同一 L2：散文附言/散文回答经 `_normalize_answers_llm` 映射到账户/账本名，miss 走原重问/放弃；密码轮本身即裸文本无需接；descriptor 类统一维持 de-scope）** —— L2 契约已升级为 op 列表
（`_OPS_BY_KIND` 菜单 + `_validated_norm_ops` 校验 + 旧 schema 兼容，
applier 零改动零风险），`scripts/eval_phrasing.py` 语料门禁落地。

**目标**：所有导入 HITL 轮共用一个「轮次描述符」：问题原文 + 编号清单 +
**op 菜单**。确定性解析器（正则/捷径/纠正）产出 op 列表为快路径；全部失手时
一次 flash 调用把自由文本翻成 op 列表，逐项校验后分发。

### 结构

```
RoundDescriptor:
  question: str                      # 追问原文
  items: list[str]                   # 编号清单
  ops: list[OpSpec]                  # 该轮允许的操作 + 参数 schema
  apply(ops) -> Result               # 确定性执行器（现有 applier 重构而来）
```

op 词表（per-round 子集，≤8 个/轮）：
- 映射轮：`map{label→account}` `create{label}` `skip{indices|labels}`
  `remap{label→account}`（即今天的纠正，别名搬家语义）
- 动作轮（import_actions / statements actions）：`record{indices|months}`
  `fix{keys,verb}` `fill{keys}` `ignore` `nav{month|继续|停}`
- 账本轮：`name{ledger}` `rescan`（即今天的「已新建」）
- 通用：`side_request{intent_guess}`（→ P2）

### 落地步骤（渐进，每步可独立合入）

- **1a** 映射三轮（account/category/ledger）的 op 化：现有
  `_parse_answers`/`_apply_*` 重构为 descriptor；L2 归一化 prompt 从
  `{序号:答案}` 升级为 `{ops:[...]}`（向后兼容旧 schema）。~0.5 天
- **1b** 动作轮接入：`_parse_month_actions` + statements 的
  `_parse_action_reply` 并入同一 descriptor；纠正语法（今天临时加的
  `_ACCOUNT_CORRECT_RE`）退化为 `remap` op 的确定性快路径。~1 天
- **1c** statements PDF 轮对齐（密码轮/账户轮/账本轮共享 descriptor）。~0.5 天
- **短语语料回归**：`scripts/eval_phrasing.py`——把今天所有真实撞墙句 +
  变体做成语料，flash 路由打分（类似 eval_classifier），改 prompt 必跑。

### 校验纪律（继承已验证的三层）

1. op ∈ 菜单、参数过 schema、序号在清单内、名称事后确定性解析
2. 非法项丢弃并具名回显（「未理解：xxx」），不猜
3. LLM 异常/超时 → 退回正则行为，不阻塞
4. 数据变更 op 仍走现有确认门（router 只产意图）

## 3. P2：走查可被打断（park → 旁路处理 → 续走）

**目标**：对账途中插入的账户管理/查询/闲聊不再没看懂，也不丢走查进度。

- **2a ✅（2026-10-12 实施，比计划的 ask-first 少一轮且保证相同）**：信号 =
  resume 调用后 `answers_pending=False` 且 intent ∉ {parse_statement, clarify}
  （真实 classifier 在 pending 窗口走 fresh 分类恒置 False）。一问一答旁路
  （查询类）→ walk 当场重挂 + 「⏳ 对账还在进行（desc）」尾注；旁路自带
  HITL（合并确认等）→ `_suspended`（单槽，SUSPEND_TTL_SEC=2h）挂起 walk +
  「⏸️ 对账先挂起（desc）」前注，旁路以 plain reply 收尾那轮自动恢复 +
  「✅ 已回到对账」；超时丢弃 + 找回提示；fresh 路径 plain reply 也尝试恢复。
  **前置修复（分类层根因）**：parse_statement pending 的零 LLM 确定性旁路
  原本吞掉一切消息（965 死因）——收窄为 `_statement_answer_shaped`（纯语法
  token/全词答案才直通），散文走 gate；旁路重挂仅限 step=parse_statement
  （record clarify 保持旧的丢弃语义，tests/test_pending_relevance 裁定）。
  runtime e2e：tests/test_side_detour.py 5 例；eval ds-flash 94/94 intent。
- 原 ask-first 设计（已废弃）：P1 路由器识别出 `side_request` 且
  walk pending 存活时，回复不打断：
  > 现在在对账中途（2026-09 块 1/26）。你的请求我记下了：合并账户。
  > 回「现在处理」挂起对账先办它，办完自动回来；回「稍后」继续对账。
  
  用户选「现在处理」→ runtime 把 walk pending 存入 `_suspended[uid]`
  （独立 TTL，建议 2h）→ 旁路意图正常走（含它自己的 HITL）→ 旁路 pending
  消费完毕后恢复 walk pending，尾注「已回到 2026-09 块」。
- **2b 自动挂起（视 2a 体验再定，~1–1.5 天）**：gate 从二值（答/不答）改
  三值（答/旁路/无关），双 pending 时 gate 选择哪个。状态复杂度明显上升，
  只有 2a 感觉笨重才做。
- 记忆/追问文案同步：walk 恢复时报告当前块位置（carry 已自包含，复用
  TTL-recover 机制，无需新状态）。

## 4. P4（收尾）：文案与文档

- 追问文案从枚举语法改为邀请自然语言（「直接说人话也行，比如…」），
  引导仍优先便宜路径（按钮 + 序号）
- LEDGER_IMPORT_DESIGN / STATEMENT_RECONCILE 同步 descriptor 架构
- AGENTS.md 的 HITL 小节更新

## 顺序与理由

**P3 → 1a → 1b → 2a →（评估）→ 1c/2b/P4**

- P3 独立且直接还债（今天 965 还挂着）
- P1a/b 是一切的地基；2a 依赖 P1 的 side_request op
- 2b、1c、P4 视前序体验决定

总估时：核心路径（P3+1a+1b+2a）约 3 天会话工作量。

## 风险表

| 风险 | 缓解 |
|---|---|
| op 菜单膨胀 | 每轮 ≤8 op；新 op 必须先有过语料证据 |
| 路由 LLM 意图错 | 校验层丢弃 + 具名回显；错误最坏=多一轮确认 |
| 双 pending 劫持错消息 | 2a 显式仲裁优先；2b 才引入 gate 三值 |
| 合并不可逆 | dry-run 摘要 + 确认；事务包裹 |
| 短语回归漂移 | eval_phrasing 语料门禁，改 prompt 必跑 |
