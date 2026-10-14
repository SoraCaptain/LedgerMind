"""P3-5 D6/D1 — record 路径共享不变量的单测（纯函数，无 DB）。

`_transfer_currency_error`：transfer 币种必须等于转出账户货币（record/update
两处共用）；`_parse_to_amount`：跨币转账到账金额解析（tool/节点共用）。
"""

from decimal import Decimal

from app.agent.tools.transactions_tools import _parse_to_amount, _transfer_currency_error
from app.models.account import Account


def _acc(currency: str) -> Account:
    return Account(name="x", type="cash", default_currency=currency)


def test_transfer_currency_error_on_mismatch():
    err = _transfer_currency_error("USD", _acc("CNY"))
    assert err is not None
    assert "must equal the from-account's currency CNY" in err
    assert "(got USD)" in err


def test_transfer_currency_ok_when_matching_or_base_fallback():
    assert _transfer_currency_error("CNY", _acc("CNY")) is None
    assert _transfer_currency_error("HKD", _acc(None)) is None  # BASE_CURRENCY fallback


def test_transfer_currency_error_allows_missing_account():
    """update 路径：遗留脏行的账户已删时仍可修正币种，不得被校验卡死。"""
    assert _transfer_currency_error("USD", None) is None


def test_parse_to_amount_accepts_finite_positive():
    assert _parse_to_amount(12.8) == Decimal("12.8")
    assert _parse_to_amount("100") == Decimal("100")


def test_parse_to_amount_rejects_garbage():
    for bad in (0, -5, "nan", "inf", "-inf", "abc", "", None):
        assert _parse_to_amount(bad) is None, bad
