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
- date: 日期 YYYY-MM-DD，若未提及填null
- item_lines: 明细列表 [{{"name":"商品名","qty":数量,"unit_price":单价,"total":总价}}]，若OCR有明细则填

OCR文本：
{ocr_text}

严格JSON：{{"type":"","amount":0,"currency":"","category":"","account":"","merchant":"","title":"","notes":"","date":null,"item_lines":[]}}
若无法提取的字段设null或默认值。"""
