import ccxt
from fastapi import HTTPException
from urllib.parse import urlparse

ALLOWED = {"binance", "okx"}


def location_restriction_message(name: str, exc: Exception) -> str | None:
    """Explain Binance's HTTP 451 policy response without suggesting a bypass."""
    if name != "binance":
        return None
    status = getattr(exc, "http_status_code", None)
    detail = str(exc).lower()
    if status == 451 or ("451" in detail and ("restricted location" in detail or "eligibility" in detail)):
        return (
            "Binance refused this server's network location (HTTP 451 eligibility restriction). "
            "This is not an API-key error. Binance market data and trading APIs are unavailable "
            "from this server's current network location. Use OKX Demo Trading if it is available "
            "to you, or contact Binance to confirm supported access. No order was placed by this request."
        )
    return None


def client(name: str, key: str | None = None, secret: str | None = None, password: str | None = None, sandbox: bool = False):
    if name not in ALLOWED:
        raise HTTPException(400, "Exchange must be binance or okx")
    klass = getattr(ccxt, name)
    options = {"defaultType": "spot"}
    if name == "binance":
        options.update({"adjustForTimeDifference": True, "fetchCurrencies": False})
    exchange = klass({"apiKey": key or "", "secret": secret or "", "password": password or "",
                      "enableRateLimit": True, "options": options})
    if sandbox:
        if not hasattr(exchange, "set_sandbox_mode"):
            raise RuntimeError(f"CCXT does not provide a sandbox endpoint for {name}; refusing to use production URLs")
        exchange.set_sandbox_mode(True)
        if name == "binance":
            api_urls = exchange.urls.get("api", {})
            for scope in ("public", "private"):
                endpoint = api_urls.get(scope)
                parsed = urlparse(endpoint) if endpoint else None
                if not parsed or parsed.hostname != "testnet.binance.vision" or parsed.path.rstrip("/") != "/api/v3":
                    raise RuntimeError("Binance Spot sandbox must use https://testnet.binance.vision/api/v3; refusing to continue")
    return exchange


def synchronize_clock(exchange) -> int | None:
    """Align Binance signed-request timestamps with the active API environment."""
    if getattr(exchange, "id", None) == "binance":
        return exchange.load_time_difference()
    return None


def quote_to_base_amount(exchange, symbol: str, quote_amount: float, price: float) -> float:
    """Convert a quote-currency order size to a valid base amount and enforce market minima."""
    if quote_amount <= 0 or price <= 0:
        raise ValueError("Order size and price must be positive")
    return normalize_base_amount(exchange, symbol, quote_amount / price, price)


def normalize_base_amount(exchange, symbol: str, base_amount: float, reference_price: float) -> float:
    if base_amount <= 0 or reference_price <= 0:
        raise ValueError("Base amount and price must be positive")
    market = exchange.market(symbol)
    amount = float(exchange.amount_to_precision(symbol, base_amount))
    if amount <= 0:
        raise ValueError("Order size rounds to zero at this market's precision")
    limits = market.get("limits", {})
    min_amount = (limits.get("amount") or {}).get("min")
    min_cost = (limits.get("cost") or {}).get("min")
    if min_amount is not None and amount < float(min_amount):
        raise ValueError(f"Order is below the market minimum amount ({min_amount})")
    if min_cost is not None and amount * reference_price < float(min_cost):
        raise ValueError(f"Order is below the market minimum cost ({min_cost})")
    return amount


def client_order_id_params(exchange_name: str, client_id: str) -> dict[str, str]:
    """Use stable exchange-supported IDs so a timed-out submission can be queried safely."""
    if exchange_name == "binance":
        return {"newClientOrderId": client_id}
    if exchange_name == "okx":
        return {"clOrdId": client_id}
    raise ValueError("Unsupported exchange")


def fetch_order_by_client_id(client, exchange_name: str, symbol: str, client_id: str):
    if exchange_name == "binance":
        return client.fetch_order(None, symbol, {"origClientOrderId": client_id})
    if exchange_name == "okx":
        return client.fetch_order(client_id, symbol, {"clOrdId": client_id})
    raise ValueError("Unsupported exchange")


def quote_fee_from_order(order: dict, quote_asset: str, base_asset: str, price: float, fallback_rate: float) -> float:
    fees = order.get("fees") or ([order["fee"]] if order.get("fee") else [])
    total = 0.0
    for fee in fees:
        cost = float(fee.get("cost") or 0)
        currency = fee.get("currency")
        if currency == quote_asset:
            total += cost
        elif currency == base_asset:
            total += cost * price
        elif cost:
            # A third-token fee needs a conversion quote the order response may not contain.
            return fallback_rate * float(order.get("cost") or (price * float(order.get("filled") or 0)))
    if total:
        return total
    return fallback_rate * float(order.get("cost") or (price * float(order.get("filled") or 0)))
