"""
Signal message parser.

Supported syntax (space-separated):
    [Type] [Category] [Amount] [Currency] [Account]

Examples:
    支出 饮食 50 CNY 支付宝
    收入 工资 10000 CNY 工商银行
    transfer 转账 500 USD 招商银行 to 支付宝   (extended syntax for transfer)
"""

from typing import Union

# Chinese ↔ English type aliases
TYPE_ALIASES: dict[str, str] = {
    "支出": "expense",
    "expense": "expense",
    "收入": "income",
    "income": "income",
    "转账": "transfer",
    "transfer": "transfer",
}

ParseResult = Union[dict, str]  # dict on success, error string on failure


def parse_transaction_message(text: str) -> ParseResult:
    """
    Parse a Signal message into a structured transaction dict.

    Returns a dict with keys:
        type, category, original_amount, currency, account

    Returns a human-readable error string if parsing fails.
    """
    parts = text.strip().split()

    if len(parts) < 5:
        return (
            "格式错误。正确格式: [类型] [分类] [金额] [货币] [账户]\n"
            "例如: 支出 饮食 50 CNY 支付宝\n"
            "支持类型: 支出 (expense) | 收入 (income) | 转账 (transfer)"
        )

    type_str = parts[0]
    category = parts[1]
    amount_str = parts[2]
    currency = parts[3]
    account = " ".join(parts[4:])

    # Validate type
    tx_type = TYPE_ALIASES.get(type_str)
    if tx_type is None:
        supported = " | ".join(TYPE_ALIASES.keys())
        return f"未知类型: '{type_str}'。支持: {supported}"

    # Validate amount
    try:
        amount = float(amount_str)
    except ValueError:
        return f"无效金额: '{amount_str}'。请输入数字，如 50 或 12.5"

    if amount <= 0:
        return "金额必须大于零"

    # Validate currency code (ISO 4217 is 3 uppercase letters)
    currency = currency.upper()
    if len(currency) != 3 or not currency.isalpha():
        return f"无效货币代码: '{currency}'。请使用3位ISO代码，如 CNY / USD / EUR"

    return {
        "type": tx_type,
        "category": category,
        "original_amount": amount,
        "currency": currency,
        "account": account,
    }


def format_success_reply(tx_type: str, category: str, amount: float, currency: str, account: str) -> str:
    type_display = {"expense": "支出 💸", "income": "收入 💰", "transfer": "转账 🔄"}.get(tx_type, tx_type)
    return (
        f"✅ 记录成功！\n"
        f"类型: {type_display}\n"
        f"分类: {category}\n"
        f"金额: {amount:,.2f} {currency}\n"
        f"账户: {account}"
    )


def format_error_reply(error_msg: str) -> str:
    return f"❌ 记录失败\n{error_msg}"
