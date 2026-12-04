import pytest

from app.exchange import quote_to_base_amount
from app import exchange as exchange_module


class FakeExchange:
    def market(self, symbol):
        assert symbol == "SOL/USDT"
        return {"limits": {"amount": {"min": 0.01}, "cost": {"min": 5}}}

    def amount_to_precision(self, symbol, amount):
        return f"{amount:.2f}"


def test_quote_size_is_precision_adjusted():
    assert quote_to_base_amount(FakeExchange(), "SOL/USDT", 25, 100) == pytest.approx(0.25)


def test_quote_size_respects_market_minimum_cost():
    with pytest.raises(ValueError, match="minimum cost"):
        quote_to_base_amount(FakeExchange(), "SOL/USDT", 2, 100)


def test_quote_size_rejects_zero_after_precision():
    with pytest.raises(ValueError, match="rounds to zero"):
        quote_to_base_amount(FakeExchange(), "SOL/USDT", 0.01, 100)


def test_sandbox_client_activates_testnet_before_use(monkeypatch):
    class FakeCcxtExchange:
        def __init__(self, config):
            self.config = config
            self.sandbox = False
            self.urls = {"api": {"public": "https://testnet.binance.vision/api/v3",
                                  "private": "https://testnet.binance.vision/api/v3"}}

        def set_sandbox_mode(self, enabled):
            self.sandbox = enabled

    fake = FakeCcxtExchange({})
    monkeypatch.setattr(exchange_module.ccxt, "binance", lambda config: fake)
    configured = exchange_module.client("binance", "key", "secret", sandbox=True)
    assert configured is fake
    assert configured.sandbox is True


def test_binance_clients_enable_time_adjustment_and_skip_sapi_currency_lookup():
    configured = exchange_module.client("binance", "key", "secret", sandbox=True)
    assert configured.options["adjustForTimeDifference"] is True
    assert configured.options["fetchCurrencies"] is False
    assert "testnet.binance.vision" in configured.urls["api"]["public"]


def test_binance_clock_synchronization_uses_exchange_server_time():
    class FakeBinance:
        id = "binance"

        def load_time_difference(self):
            return 1024

    class FakeOkx:
        id = "okx"

    assert exchange_module.synchronize_clock(FakeBinance()) == 1024
    assert exchange_module.synchronize_clock(FakeOkx()) is None


@pytest.mark.parametrize("name", ["binance", "okx"])
def test_installed_ccxt_adapter_uses_exchange_sandbox_configuration(name):
    sandbox = exchange_module.client(name, "key", "secret", "passphrase", sandbox=True)
    production = exchange_module.client(name, "key", "secret", "passphrase", sandbox=False)
    if name == "binance":
        assert sandbox.urls["api"]["public"] == "https://testnet.binance.vision/api/v3"
        assert sandbox.urls["api"]["private"] == "https://testnet.binance.vision/api/v3"
        assert "testnet" not in production.urls["api"]["public"]
    else:
        assert sandbox.headers.get("x-simulated-trading") == "1"
        assert "x-simulated-trading" not in production.headers


def test_sandbox_fails_closed_if_ccxt_adapter_has_no_sandbox_switch(monkeypatch):
    class UnsupportedCcxtExchange:
        def __init__(self, config):
            self.config = config

    monkeypatch.setattr(exchange_module.ccxt, "binance", UnsupportedCcxtExchange)
    with pytest.raises(RuntimeError, match="refusing to use production URLs"):
        exchange_module.client("binance", "key", "secret", sandbox=True)


@pytest.mark.parametrize(
    ("name", "expected"),
    [("binance", {"newClientOrderId": "stable-id"}), ("okx", {"clOrdId": "stable-id"})],
)
def test_client_order_id_parameters_are_exchange_specific(name, expected):
    assert exchange_module.client_order_id_params(name, "stable-id") == expected


@pytest.mark.parametrize(
    ("name", "expected_id", "expected_params"),
    [("binance", None, {"origClientOrderId": "stable-id"}), ("okx", "stable-id", {"clOrdId": "stable-id"})],
)
def test_order_lookup_uses_exchange_client_order_id(name, expected_id, expected_params):
    class Fake:
        def fetch_order(self, order_id, symbol, params):
            assert order_id == expected_id
            assert symbol == "BTC/USDT"
            assert params == expected_params
            return {"status": "closed"}

    assert exchange_module.fetch_order_by_client_id(Fake(), name, "BTC/USDT", "stable-id")["status"] == "closed"


def test_order_fees_are_converted_to_quote_currency_or_estimated():
    assert exchange_module.quote_fee_from_order(
        {"cost": 100, "fees": [{"cost": .1, "currency": "BTC"}]}, "USDT", "BTC", 10000, .001
    ) == pytest.approx(1000)
    assert exchange_module.quote_fee_from_order(
        {"cost": 100, "fees": [{"cost": .2, "currency": "BNB"}]}, "USDT", "BTC", 10000, .001
    ) == pytest.approx(.1)
