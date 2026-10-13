# Agent 灵活度提升计划（as-built）

> 状态（2026-10-12）：**核心路径全部落地并提交**——P3（6bd962f）、
> P1a+P1b（620fcd6）、P2a（ee2f78f）、P1c（ff65722）。剩 2b / P4 为
> 标注「视体验再定」的可选项。证据基础：2026-10-12 全天真实对话
> （chat_messages 921–966），五次撞墙全部是「轮次语法外的表达死于没看懂」。
> 红线（全程未破）：LLM 只产结构化意图；确定性校验 + 确认门处置；
> 绝不静默执行；fail-closed；每阶段配套回归测试 + 设计稿同步。

## 0. 背景与根因

当天的每一次临时修复（区间 → LLM 归一化 → 「已新建」rescan → 「对应的是」
纠正）都是**给单个轮次加语法**——反模式，永远追不完用户的表达。本计划把
已验证的「确定性层优先 + 声明式兜底」方向产品化，并补齐缺失的能力本身。

| 当日撞墙 | 最终接住方式 |
|---|---|
| 「2-6=跳过」(925) | L1 正则区间（`_parse_indexed_answers`） |
| 「除了1都跳过」(945) | L2 op 归一化（`_normalize_answers_llm`） |
| 「已新建」(947) | 账本轮重扫（`_ledger_answer_or_rescan`） |
| 「wechat 对应的是 WechatHK」(955) | remap op（正则快路径 + L2 兜底，`_remap_account_label`） |
| 「八达通w的，全部记到八达通中，删除八达通w」(965) | P3 合并能力 + P2a 分类层旁路收窄 |

## 1. 现行架构（as-built 四层）

任何导入/对账 HITL 轮的回复按成本递增逐层处理，逐层 fail-closed：

```
L0 零成本确定性：整句捷径（全部跳过/都跳过…）、正则语法
   （N=答案 / N-M=答案 / 改A / 填C / 补YYYY-MM / 继续 / 停 / 忽略）
L1 确定性解析器：_parse_indexed_answers（区间展开/倒序交换/跨度上限）、
   _resolve_account/_ledger_answer_or_rescan 四层名址解析 + 唯一同币重扫
L2 一次 flash 归一化（仅 L0/L1 留下坏 token 或零结果时）：
   - 映射轮/名词轮：{_ops:[map/create/skip]}（P1a/P1c），名词轮取唯一答案
     （_sole_llm_name——L2 按菜单序号返回，非 1）
   - 动作轮：{record/fix/fill/ignore/remap}（P1b），remap 走别名搬家+redo
   - 校验：op∈菜单、序号界内、字母键在报告内、名称事后确定性复解；
     旧 flat {序号:答案} schema 兼容；异常退回 L1 行为
L3 旁路（P2a）：gate 判定与本轮无关且 intent≠parse_statement →
   一问一答当场重挂 walk（⏳）；旁路自带 HITL 则挂起（_suspended，2h，⏸️）
   办完自动恢复（✅）；新 parse_statement pending 作废挂起（防陈年重放）
```

门禁：`scripts/eval_phrasing.py`（17 例语料 = 当日全部撞墙句 + 变体，
按翻译后效果比对，`--compare` 回归检测；ds-flash 基线 17/17）+
`eval_classifier`（改 classifier/gate 必跑，94/94 intent 无回退）。
原 RoundDescriptor 数据类统一**已 de-scope**：翻译层模式（op → 现有
applier 形状）以零改动代价获得同等契约，不再重构。

## 2. P3 ✅ 账户合并/批量迁移（6bd962f）

独立还债：首次大导入后整理账户是必然需求。

- `services/account_merge.py` `merge_accounts(execute, keep_source)`：
  dry-run 零变更；迁移交易（付款方+转入方）、余额调整审计行、别名
  （CI 去重，**源账户名成为目标别名**→导入标签此后自动命中）、卡号空位
  继承；期初余额同币直加/跨币现汇折算（汇率不可得 fail-closed）；
  `keep_source=True` 只迁交易与调整（余额/别名/账户原样保留，免汇率）
- REST `POST /accounts/{id}/merge`；tool `merge_accounts_tool`；
  manage 家族成员 `merge_accounts`（前门不动）+ 专用节点：
  dry-run 摘要中断 → **明确问「迁移完成后是否删除源账户」**（删除/保留/
  取消；泛化确认词默认标准合并；「别删」计入保留）
- tests/test_account_merge.py 7 例；前端按钮未做（对话/REST 可用）

## 3. P1 ✅ 声明式 op 契约（1a+1b=620fcd6，1c=ff65722）

- **1a 映射三轮**：`_OPS_BY_KIND` 菜单（account/ledger=map+create+skip，
  category=map+skip）+ `_validated_norm_ops`（界内/跨度/截断/CI）；
  `_ANSWER_NORM_PROMPT` v2 输出 ops；applier 零改动
- **1b 动作轮**（import + statements PDF）：`_ACTION_OP_PROMPT`
  （record{index,to}/fix{key,verb∈改删转}/fill/ignore/remap{label,value}），
  `_validated_action_ops` + `_action_ops_to_parsed` 喂原封执行器；ignore
  与动作混出动作赢（比 regex 守卫的整轮拒绝更宽松，有意为之）；remap op
  与 `_ACCOUNT_CORRECT_RE` 正则快路径共用 `_remap_account_label`
  （别名搬家 + 当前块 redo）。**顺带修复**：非分块报告 payload 此前不带
  parse_result/映射状态，remap redo 会整轮重解析（通用 CSV 撞 schema LLM）
  ——现与分块 chunk_ctx 一致自包含
- **1c statements 名词轮**：账户轮（resume 散文回答 + 首跑散文附言两处）、
  账本轮（重扫落空后）各接一次 `_normalize_answers_llm`，`_sole_llm_name`
  取唯一答案（L2 按菜单序号返回——round-1 review 抓出的序号 bug 现为
  回归测试）；密码轮本身即裸文本不接

## 4. P2a ✅ 走查可打断（ee2f78f）

- **分类层根因修复**：parse_statement pending 的零 LLM 确定性旁路原本
  吞掉一切消息（965 死因）——收窄为 `_statement_answer_shaped`（纯语法
  token/全词答案直通，多词纯拉丁散文与 CJK 散文走 gate）；~95% 轮次
  保持零 LLM
- **runtime park/restore**：见 §1 L3。挂起/重挂/恢复全部限定
  step=parse_statement（record clarify 保持 test_pending_relevance 裁定的
  丢弃语义）；`_set_pending` 武装新 parse_statement pending 时作废挂起
  （防 walk2 完成后复活 walk1 重放已录块）；walk 优先于一次性纠偏窗口
  占 pending 槽（注释在代码）
- tests/test_side_detour.py 5 例 runtime e2e；eval 94/94

## 5. 可选项（未做）

- **2b 自动挂起**：gate 二值→三值（答/旁路/无关），双 pending 选择。
  2a 的显式结果（⏳/⏸️/✅ 全程可见）实测已够用；状态复杂度上升明显，
  只有 2a 的挂起-恢复在实际使用中显得笨重才做
- **P4 收尾**：追问文案从枚举语法改为邀请自然语言（「直接说人话也行，
  比如…」）——设计稿/AGENTS.md 已随各阶段同步，仅剩文案本身；
  2b/P4 落地或明确放弃后本文件归档 design_md/

## 6. 执行记录

计划顺序 P3 → 1a → 1b → 2a →（评估）→ 1c/2b/P4；实际同序完成核心路径
（1c 提前于评估点做完）。全部经独立 dispatched review 门（共 3 轮 BLOCK：
分类器 hunk 泄漏、commit 构造混流、序号 bug/测试污染——均已修复入档），
全量测试 947 passed，classifier/phrasing 双 eval 基线无回退。

## 风险表（现行）

| 风险 | 缓解 |
|---|---|
| op 菜单膨胀 | 每轮 ≤8 op；新 op 必须先有语料证据 + eval_phrasing 过门 |
| 路由 LLM 意图错 | 校验层丢弃 + 具名回显；错误最坏=多一轮确认 |
| 挂起复活陈年 walk | `_set_pending` 作废语义 + SUSPEND_TTL 2h + 回归测试 |
| 合并不可逆 | dry-run 摘要 + 删除/保留确认门；事务包裹 |
| 短语/分类回归漂移 | eval_phrasing / eval_classifier 双门禁，改 prompt 必跑 |
