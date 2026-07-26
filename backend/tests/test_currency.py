"""
Tests for multi-currency calculations: exchange rate fetching, caching,
manual rate override, and cross-currency transfer calculations.
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.services.exchange_rate import clear_cache, get_rate
from app.services.signal_parser import parse_transaction_message


# ── Unit tests: exchange rate service ────────────────────────────────────────

class TestGetRate:
    def setup_method(self):
        clear_cache()

    def test_same_currency_returns_1(self):
        assert get_rate("CNY", "CNY") == 1.0
        assert get_rate("USD", "USD") == 1.0

    def test_fetches_rate_from_frankfurter(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"rates": {"CNY": 7.25}}
        mock_resp.raise_for_status = MagicMock()

        with patch("app.services.exchange_rate.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            rate = get_rate("USD", "CNY")

        assert rate == 7.25

    def test_result_is_cached(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"rates": {"EUR": 0.92}}
        mock_resp.raise_for_status = MagicMock()

        with patch("app.services.exchange_rate.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            rate1 = get_rate("USD", "EUR")
            rate2 = get_rate("USD", "EUR")  # should hit cache

            assert mock_client.get.call_count == 1  # only 1 HTTP call
        assert rate1 == rate2 == 0.92

    def test_returns_none_on_network_error(self):
        with patch("app.services.exchange_rate.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.get.side_effect = ConnectionError("network down")
            mock_client_cls.return_value = mock_client

            rate = get_rate("GBP", "CNY")

        assert rate is None

    def test_returns_none_on_missing_currency_in_response(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"rates": {}}  # target not in response
        mock_resp.raise_for_status = MagicMock()

        with patch("app.services.exchange_rate.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            rate = get_rate("USD", "XYZ")

        assert rate is None


# ── Multi-currency transfer calculations ─────────────────────────────────────

class TestMultiCurrencyCalculations:
    """
    Validate that base_amount is correctly computed for cross-currency transactions
    using manual exchange_rate overrides (no network calls required).
    """

    def _make_account(self, client, name, currency="CNY"):
        r = client.post(
            "/api/v1/accounts/",
            json={"name": name, "type": "bank", "default_currency": currency},
        )
        assert r.status_code == 201, r.text
        return r.json()

    def test_usd_to_cny_transfer(self, client):
        """100 USD × 7.25 CNY/USD = 725 CNY base_amount"""
        acc_from = self._make_account(client, "USD_account", "USD")
        acc_to = self._make_account(client, "CNY_account", "CNY")

        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "transfer",
                "ledger_id": 1,
                "account_id": acc_from["id"],
                "to_account_id": acc_to["id"],
                "original_amount": "100",
                "currency": "USD",
                "exchange_rate": "7.25",
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert Decimal(data["base_amount"]) == Decimal("725.0000")
        assert Decimal(data["exchange_rate"]) == Decimal("7.25")
        assert data["base_currency"] == "CNY"

    def test_eur_to_cny_transfer(self, client):
        """250 EUR × 7.80 CNY/EUR = 1950 CNY base_amount"""
        acc = self._make_account(client, "EUR_acc", "EUR")

        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "250",
                "currency": "EUR",
                "exchange_rate": "7.80",
            },
        )
        assert resp.status_code == 201
        assert Decimal(resp.json()["base_amount"]) == Decimal("1950.0000")

    def test_usd_to_eur_via_manual_rate(self, client):
        """200 USD × 7.10 CNY/USD = 1420 CNY base (manual rate → base_currency)"""
        acc = self._make_account(client, "USD_EUR_acc", "USD")

        resp = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": "200",
                "currency": "USD",
                "exchange_rate": "7.10",
            },
        )
        assert resp.status_code == 201
        assert Decimal(resp.json()["base_amount"]) == Decimal("1420.0000")

    def test_auto_rate_fetch_when_no_manual_rate(self, client):
        """When no exchange_rate is provided, the service fetches it automatically."""
        acc = self._make_account(client, "AutoRate_acc", "USD")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"rates": {"CNY": 7.30}}
        mock_resp.raise_for_status = MagicMock()

        with patch("app.services.exchange_rate.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            clear_cache()
            resp = client.post(
                "/api/v1/transactions/",
                json={
                    "type": "expense",
                    "ledger_id": 1,
                    "account_id": acc["id"],
                    "original_amount": "50",
                    "currency": "USD",
                    # no exchange_rate — should be auto-fetched
                },
            )

        assert resp.status_code == 201
        data = resp.json()
        assert Decimal(data["exchange_rate"]) == Decimal("7.30")
        assert Decimal(data["base_amount"]) == Decimal("365.0000")

    def test_missing_rate_returns_503(self, client):
        """If auto-fetch fails and no manual rate provided, endpoint returns 503."""
        acc = self._make_account(client, "NoRate_acc", "GBP")

        with patch(
            "app.routers.transactions.get_rate", return_value=None
        ):
            resp = client.post(
                "/api/v1/transactions/",
                json={
                    "type": "expense",
                    "ledger_id": 1,
                    "account_id": acc["id"],
                    "original_amount": "75",
                    "currency": "GBP",
                },
            )

        assert resp.status_code == 503
        assert "exchange_rate" in resp.json()["detail"].lower()


# ── Signal message parser tests ───────────────────────────────────────────────

class TestSignalParser:
    def test_parse_valid_expense(self):
        result = parse_transaction_message("支出 饮食 50 CNY 支付宝")
        assert result == {
            "type": "expense",
            "category": "饮食",
            "original_amount": 50.0,
            "currency": "CNY",
            "account": "支付宝",
        }

    def test_parse_valid_income(self):
        result = parse_transaction_message("收入 工资 10000 CNY 工商银行")
        assert result["type"] == "income"
        assert result["original_amount"] == 10000.0

    def test_parse_valid_transfer(self):
        result = parse_transaction_message("transfer 转账 500 USD 招商银行")
        assert result["type"] == "transfer"
        assert result["currency"] == "USD"

    def test_english_type_aliases(self):
        result = parse_transaction_message("expense Food 12.5 USD MyCard")
        assert result["type"] == "expense"
        assert result["original_amount"] == 12.5

    def test_currency_lowercased_normalized(self):
        result = parse_transaction_message("支出 饮食 50 cny 支付宝")
        assert result["currency"] == "CNY"

    def test_too_few_parts_returns_error_string(self):
        result = parse_transaction_message("支出 饮食 50")
        assert isinstance(result, str)
        assert "格式错误" in result

    def test_unknown_type_returns_error_string(self):
        result = parse_transaction_message("买入 饮食 50 CNY 支付宝")
        assert isinstance(result, str)
        assert "未知类型" in result

    def test_invalid_amount_returns_error_string(self):
        result = parse_transaction_message("支出 饮食 abc CNY 支付宝")
        assert isinstance(result, str)
        assert "无效金额" in result

    def test_negative_amount_returns_error_string(self):
        result = parse_transaction_message("支出 饮食 -50 CNY 支付宝")
        assert isinstance(result, str)
        assert "大于零" in result

    def test_invalid_currency_returns_error_string(self):
        result = parse_transaction_message("支出 饮食 50 YUAN 支付宝")
        assert isinstance(result, str)
        assert "无效货币" in result
