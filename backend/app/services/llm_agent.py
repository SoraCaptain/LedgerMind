"""
LLM Agent — Intent recognition and data extraction for Signal messages.

Uses an OpenAI-compatible API (local model at LLM_API_URL).
Returns a structured dict describing the user's intent and extracted data.

Supported intents:
  record_transaction  – 记录一笔收支/转账
  create_account      – 新建一个账户
  query_summary       – 查询总收支摘要
  query_transactions  – 查询最近交易列表
  add_currency        – 添加新货币
  unknown             – 无法理解，返回帮助文本
"""

import json
import re
from typing import Any

import httpx
import structlog

logger = structlog.get_logger()

SYSTEM_PROMPT = """\
你是 LedgerMind 记账助手。用户通过 Signal 发来消息，你需要识别意图并提取结构化数据。

严格按照以下 JSON 格式回复，不要输出任何额外内容：

{
  "intent": "<意图>",
  "data": { <意图对应的字段> }
}

支持的意图及data字段：

1. record_transaction（记账）
   data: {"type": "expense|income|transfer", "category": "分类名", "amount": 数字, "currency": "3位货币码", "account": "账户名", "to_account": "转入账户名(仅transfer)"}

2. create_account（新建账户）
   data: {"name": "账户名", "type": "credit_card|debit_card|alipay|wechat|cash|bank|other", "currency": "3位货币码", "notes": "备注或null"}

3. query_summary（查询汇总）
   data: {"period": "today|week|month|year|all"}

4. query_transactions（查询交易）
   data: {"limit": 数字(默认10), "type": "expense|income|transfer|null", "account": "账户名或null"}

5. add_currency（添加货币）
   data: {"code": "3位货币码", "name": "货币中文或英文名称"}

6. unknown（无法理解）
   data: {"message": "简短说明为什么无法理解"}

示例输入 → 输出：
"支出 饮食 50 HKD 支付宝" → {"intent":"record_transaction","data":{"type":"expense","category":"饮食","amount":50,"currency":"HKD","account":"支付宝","to_account":null}}
"新建账户 汇丰银行 港币 银行卡" → {"intent":"create_account","data":{"name":"汇丰银行","type":"bank","currency":"HKD","notes":null}}
"本月花了多少钱" → {"intent":"query_summary","data":{"period":"month"}}
"最近10笔交易" → {"intent":"query_transactions","data":{"limit":10,"type":null,"account":null}}
"添加货币 EUR 欧元" → {"intent":"add_currency","data":{"code":"EUR","name":"欧元"}}
"""


def _extract_json(text: str) -> dict:
    """Extract the first JSON object from LLM response text."""
    # Try direct parse first
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    # Try to find JSON block in markdown
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    # Find first { ... } block
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError(f"无法从LLM响应中提取JSON: {text[:200]}")


def classify_message(text: str, llm_api_url: str, model: str = "", api_key: str = "") -> dict[str, Any]:
    """
    Send a message to an OpenAI-compatible LLM and return structured intent + data.

    api_key is optional: local vLLM needs none, online token APIs require it
    (sent as Authorization: Bearer <key>).

    Returns:
        {"intent": str, "data": dict}
    On LLM failure, falls back to {"intent": "unknown", "data": {"message": reason}}
    """
    payload = {
        "model": model or "default",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "temperature": 0.0,
        "max_tokens": 512,
    }
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None

    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{llm_api_url}/chat/completions", json=payload, headers=headers)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            result = _extract_json(content)
            logger.info("llm_agent_classified", intent=result.get("intent"), text=text[:50])
            return result
    except httpx.HTTPStatusError as e:
        logger.error("llm_agent_http_error", status=e.response.status_code, error=e.response.text[:200])
    except httpx.ConnectError:
        logger.error("llm_agent_connect_error", url=llm_api_url)
    except Exception as e:
        logger.error("llm_agent_error", error=str(e))

    return {"intent": "unknown", "data": {"message": "LLM服务暂时不可用，请稍后重试"}}
