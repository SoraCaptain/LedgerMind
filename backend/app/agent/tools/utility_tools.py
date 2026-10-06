"""Utility tools — pure computation, no data access."""

import ast
import json
from decimal import Decimal, DivisionByZero, InvalidOperation

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)



def _safe_decimal_eval(expr: str) -> Decimal:
    """Exact Decimal evaluation of a +,-,*,/,( ) expression. Anything outside
    that grammar (names, calls, comparisons, power) raises ValueError — the
    calculator must never execute arbitrary code."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"invalid expression: {expr!r}") from e

    def ev(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BINOPS):
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            return left / right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            val = ev(node.operand)
            return -val if isinstance(node.op, ast.USub) else val
        raise ValueError(f"disallowed syntax: {type(node).__name__}")

    # ev() only descends through explicitly whitelisted node types, so any
    # other construct (Name/Call/Compare/Pow…) raises during evaluation
    return ev(tree)


@tool
def calculator_tool(expression: str, config: RunnableConfig | None = None) -> str:
    """Exact-arithmetic calculator for + - * / ( ) expressions (Decimal, no
    floating-point drift). For splits, tips, tax, per-person shares and
    percentages — LLM mental arithmetic is not a fact source.

    Args:
        expression: An arithmetic expression, e.g. "(30+60)/4" or "128*0.85".

    Returns:
        JSON {"result": "<exact decimal>"} or {"error": ...} for anything
        outside the grammar (names, functions, powers) or math errors.
    """
    try:
        return json.dumps({"result": str(_safe_decimal_eval(expression.strip()))})
    except (ValueError, InvalidOperation, DivisionByZero, ZeroDivisionError) as e:
        return json.dumps({"error": str(e)})
