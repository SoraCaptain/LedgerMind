# Agent 回复本地化：English 完整支持 + 繁體输入兼容（设计稿，已全部落地）

> 状态：✅ 全部切片完成。切片 1（管道 + record 流 EN 试点）、切片 2（英文答案词 + 繁简折叠进全部确定性解析集与 resolvers 比对层）、切片 3（自由文本语言规则 + 输入鲁棒性 prompt 行 + 7 条 i18n-* eval 用例，gate 107/107 intent 0 回退）、切片 4（核心流程字符串迁移：query/report/budget/manage/accounts/ledgers + record 流长尾 refund/proxy/transfer-sides + runtime 兜底回复）、切片 5（长尾迁移：statements 对账各轮 + ledger_import 全走 walk + receipts 相片记账流 + 服务层对账文案（reconciliation/tabular_import 的 lang 参数）；目录 618 键 parity 绿）均已落地。
> 守门测试 tests/test_i18n_{parity,record_en,answers,prompts,core_flows_en,longtail_en}.py + tests/test_script_fold.py。
> 切片 5 的 EN 显示配套小改（对既有合法 zh 回复零行为变化，纯新增接受面：原先报错的裸字母填商户 / 裸 YYYY-MM 现按新义执行）：动作轮裸字母可指向填商户项（fix/fill 键共用字母池，无歧义）、月份批量接受裸 YYYY-MM、账户新建答案接受 new:XXX（分隔符门控，避免「New X」账户名误伤）、分类确认轮接受 confirm/yes/y、分块粒度轮接受 quarter。
> 动机：英文用户需能流畅走完 agent 全流程；繁體用户的输入（含答案）需被完整理解。

---

## 1. 目标 / 非目标

**目标**
- UI 语言为 English 的用户：agent 的每个问题、菜单、确认、回复都出英文（记帐、查询、报表、分析、预算、管理、对账、导入全流程）。
- 繁體用户：LLM 自由文本回复跟随消息繁简体；简体展示的问题 + 繁體打字的答案被确定性解析层完整理解（零额外 LLM 调用）。
- 中文（简）已合法回复的行为与今天完全一致；切片 5 的纯新增接受面（裸字母填商户、裸 YYYY-MM 等原先报错的输入）对 zh 用户同样生效。

**非目标**
- ❌ zh-Hant 硬编码字符串目录（繁读者被动读简，LLM 自由文本已覆盖繁输出）
- ❌ Signal webhook 路径本地化（`signal_webhook.py:316`；渠道已弃用，ENABLE_SIGNAL_WEBHOOK 默认 false）
- ❌ REST 4xx/5xx 错误体本地化（前端渲染自己的字典）
- ❌ 前端改动（`api.ts:17` 已发 `Accept-Language: zh|en`，zh/en 切换器已存在——预留契约本次兑现，零前端工作）
- ❌ OCR/VLM/结单抽取管线（月结单本来就是英文文档，已工作）
- ❌ legacy `classify_message` fallback 路径
- ❌ `users.lang` 持久化列 / 迁移（见 pin 1：header 每请求必带，无需粘滞）
- ❌ opencc 等新依赖（fold 表 vendored，见 pin 6）

## 2. 现状锚点（树上已核对）

| 事实 | 位置 |
|---|---|
| REST 入口调 runtime，header 可达 | `routers/agent.py:87` `agent_runtime.chat(...)`；签名 `runtime.py:455` `chat(text, sender, user_id, image_path, file_path, tz_offset)` |
| 前端每请求带 Accept-Language（zh\|en），后端从未读 | `frontend/src/lib/api.ts:17`；`rg Accept-Language backend/` 零命中 |
| 用户可见字符串站点 ~266 处，全部硬编码简体 | `rg -c "pending_interrupt_reason\|\"reply\"\|'reply'" nodes/*.py` 合计 266 |
| LLM 自由文本唯一显式中文规则 | `nodes/analyst.py:50` 「回答用中文」 |
| 关键词答案集仅简体 | `classifier.py` `_MENU_ANSWERS`（是/否/好/确认/取消/算了…）、`_STATEMENT_ANSWER_WORDS`（继续/停/忽略/下页/本页全补…）；`_STATEMENT_ANSWER_TOKEN_RE` 字符类已混用改/刪/转 |
| 实体解析脚本敏感 | `resolvers.py:106` `_resolve_account_tiers`：exact/contains 不跨繁简；`_SIMILAR_THRESHOLD=0.6`（`resolvers.py:22`）——「現金」vs「现金」ratio 0.5 < 0.6 落 not_found，「支付寶」vs「支付宝」0.67 恰好过线（运气） |
| 快捷按钮结构 | `routers/agent.py:36` `ClarifyOptionOut{label, value}`；label/value 均为用户实体（账户名）——用户数据不做本地化，原样透传 |
| 前端 i18n parity 先例 | `frontend/src/lib/locales/{zh,en}.ts` + `i18n.test.tsx` 键集强制同步——后端目录复刻该模式 |
| prompt 均为 .format() 模板 | 字面 JSON 花括号必须 `{{}}` 转义（历史坑：未转义呈「处理错误: '"xxx"'」） |
| prompt 改动守门 | AGENTS.md：改后必跑 `eval_classifier.py --models ds-flash` + `--compare` 基线 |

## 3. 行为契约（pins）

1. **一轮一语言，来自 header**：`Accept-Language: en*` → 英文；`zh*`/缺省/其他 → 简体中文（现状）。不做逐消息自动检测、不做持久化——header 每个 web 请求都带，无需粘滞机器。状态字段 `state["reply_lang"]`（proposal）只取 `"en" | "zh"` 两值。
2. **字符串目录 + parity 守门**：全部用户可见字符串迁入后端目录（`zh` 为事实源，`en` 镜像），经 `tr(lang, key, **fmt)`（proposal）渲染；pytest parity 测试强制 `set(en) == set(zh)`（复刻前端 i18n.test.tsx 先例）。缺键回退 zh（生产安全，测试必红）。
3. **LLM 自由文本跟随轮语言**：`ANALYST_SYSTEM` 等的「回答用中文」替换为回复语言规则；当轮语言为 zh 且用户消息为繁体字形时，自由文本用繁体回复。硬编码问题对两种 zh 变体统一简体。
4. **英文答案等价解析**：`yes/no/continue/stop/skip/ignore/all/new/use/next page/previous page/page N` 等英文词加入所有确定性答案解析集（`_MENU_ANSWERS`、`_STATEMENT_ANSWER_WORDS`、翻页词、refund pick 轮），每个 HITL 轮的英文打字路径与中文等价。按钮 option 的 value 保持规范 token（①/1/账户名），不本地化。
5. **输入理解（EN/繁）**：classifier 与 extractor prompt 各加一行鲁棒性说明（输入可能是繁/简/英——按语义判意图与槽位，含英文日期 "last Tuesday"、"the 3rd one"）；eval 基线 intent 不回退，并新增英文 eval 用例证明。
6. **解析边界繁→简折叠**：vendored 繁简字符表，仅在匹配边界折叠，不改写原文——
   - 关键词集合成员判定前折叠 token（「確認」≡「确认」命中零 LLM 直通）；
   - `_resolve_account_tiers` / 分类解析的比对层两侧折叠（「現金」→「现金」exact 命中）；
   - 用户原文（title/merchant/账户名/答案回显）永不变形。

## 4. 机制设计（最小实现）

```
Request(Accept-Language) ─→ routers/agent.py 归一化(en|zh)
    ─→ runtime.chat(..., reply_lang="en")     # 新参，默认 "zh"
        ─→ state["reply_lang"]                 # LedgerGraphState 新增字段
            ─→ 各节点 tr(state["reply_lang"], key, **fmt) 渲染问题/回复
```

- **目录模块** `app/agent/i18n.py`（proposal）：`ZH: dict[str,str]`、`EN: dict[str,str]`，key 命名 `node.flow.slug`（如 `txn.ask_account`, `accounts.confirm_delete`）；`tr(lang,key,**fmt)` = `EN/ZH.get(key).format(**fmt)`，en 缺键回退 zh 并 log warn。
- **折叠模块** 同文件 `fold_script(text)`：vendored 繁→简映射表——OpenCC TSCharacters 全量字符级数据（`i18n_fold_data.py`，`scripts/gen_fold_table.py` 再生成，Apache-2.0；无 opencc 运行时依赖），覆盖完备而非按需增补；纯函数可测。
- **迁移即搬迁**：迁一个字符串 = 原文逐字进 `ZH` + 同 commit 补 `EN` + 调用点改 `tr()`。zh 用户任何切片时刻零行为变化；未迁字符串对 en 用户暂显中文（增量推进，目录外字符串无 parity 约束）。
- **prompt 改动**（配合 pin 3/5）：`ANALYST_SYSTEM` 语言行重写；`INTENT_PROMPT`、`_PENDING_GATE_PROMPT`、extractor 模板加输入语言鲁棒性行。注意 `{{}}` 转义。

## 5. 切片与 done-when

| # | 切片 | 内容 | done-when |
|---|---|---|---|
| 1 | 管道 + 试点 | `reply_lang` 状态字段、`i18n.py`（目录+tr+fold 骨架）、parity 测试、router 读 header→runtime、record_transaction 全 HITL 流（金额/账户/币种不匹配问句+确认）迁 EN | EN-header 会话 "lunch 45" → 英文账户追问 → 答 "Alipay" → 英文确认 → 入账；zh 会话逐字节与现状一致；pytest 绿 |
| 2 | 答案解析 EN + 繁 | pin 4（英文词进全部确定性集合）+ pin 6（fold 进关键词判定与 resolver 比对层） | 「確認」「繼續」走零 LLM 直通；「現金」exact 解析；英文 menu 词各轮可答；新增回归测试绿 |
| 3 | prompt 鲁棒性 + 自由文本 | pin 3（语言行重写）+ pin 5（鲁棒性行 + ~6 条英文 eval 用例） | `eval_classifier.py --compare` intent 不回退；英文用例全过；分析问题英文回复冒烟 |
| 4 | 核心流程迁移 | query/report/budget/manage/accounts/ledgers + runtime 兜底回复的字符串；含 record 流长尾（refund/proxy/transfer-sides，txn_flows 全部） | 上述流程 EN 会话全程英文；parity 绿。✅ 目录 364 键（较切片前 +316）；tests/test_i18n_core_flows_en.py；残留：receipts 相片流未迁（归切片 5）、merge 预警/工具层 error 文本为 REST 共享数据不本地化（carry note 已在节点层从结构化字段重渲染） |
| 5 | 长尾迁移 | statements 对账各轮 + ledger_import 全走 walk（+ receipts 相片记账流） | 对账/导入 EN 会话全程英文；parity 绿；收尾：本文档归档 design/。✅ 目录 618 键（较切片 4 +254：节点层 st./rc./imp./rcpt. + 服务层 rec./imp.mr_*/imp.file_* 文件级解析错误）；tests/test_i18n_longtail_en.py（EN 对账/导入/小票 + zh 字节锚点 + 解析器新增）；遗留 zh 为存储型数据（notes 原分类/单号尾/导入补记、titles 月结单换汇转账）与 LLM 提示语，不属回复 |

## 6. 测试与守门

- `tests/test_i18n_parity.py`：键集同步 + en 值非空。
- `tests/test_script_fold.py`：菜单词繁体等价；resolver 折叠命中（現金/支付寶）；原文不改写断言。
- EN 流程测试：现有 record HITL 测试参数化 `reply_lang="en"`（mock LLM），断言英文字符串。
- eval 守门：切片 3 跑 `uv run python scripts/eval_classifier.py --models ds-flash --compare`（基线在 `scripts/eval_results/`）；注意本机 shell 残留 `MODEL_NAME` 需覆盖（见长期记忆）。
- 回归测试强制：每切片自带复现/覆盖用例，同批交付。

## 7. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 266 处字符串迁移面宽，en 用户中途见中英混杂 | 增量回退 zh 目录值即安全；parity 只锁已迁键 |
| fold 表覆盖不足（生僻字/用户自建繁体账户名） | 已换全量 OpenCC 字符表（生成式，非手维护）；上下文歧义字按 OpenCC 首值，比较型折叠两侧同表无害 |
| 挂起 HITL 存续期间用户切换 UI 语言 | 恢复轮沿用 pending 起始语言（saved state 粘滞），侧路回复暂为旧语言直至流程结束——header 实践中每请求一致；观察到实际案例再考虑反转 |
| prompt 改动引发分类回退 | eval 守门（AGENTS.md 规矩），回退不合入 |
| `.format()` 花括号坑 | 新增 EN 值含 JSON 样例时 `{{}}` 转义；评审点 |
