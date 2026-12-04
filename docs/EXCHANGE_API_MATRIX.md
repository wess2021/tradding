# Exchange API matrix

This project uses the Python `ccxt` library with its `binance` and `okx` Spot adapters. The matrix below describes the exchange operations called by the application. CCXT handles request signing, exchange-specific symbol formatting, precision, rate limiting, and the exact REST request shape.

| App operation | CCXT method | Binance Spot REST operation | OKX Spot REST operation | Environment |
| --- | --- | --- | --- | --- |
| Load supported markets and trading limits | `load_markets()` | `GET /api/v3/exchangeInfo` | `GET /api/v5/public/instruments` (plus public metadata as needed) | Public production market metadata |
| Candle history for chart, signals, start check, and backtest | `fetch_ohlcv(symbol, timeframe, ...)` | `GET /api/v3/klines` | `GET /api/v5/market/candles` | Public production market data |
| Latest mark for chart and open P&L estimate | `fetch_ticker(symbol)` | `GET /api/v3/ticker/24hr` | `GET /api/v5/market/ticker` | Public production market data |
| Verify credentials, show available balances, check entry funds | `fetch_balance()` | `GET /api/v3/account` | `GET /api/v5/account/balance` | Sandbox or production, according to the saved credential |
| Submit a signal order | `create_market_order(symbol, side, amount, ...)` | `POST /api/v3/order` | `POST /api/v5/trade/order` | Sandbox or production, according to the saved credential |
| Reconcile an uncertain order by client ID | `fetch_order(...)` | `GET /api/v3/order` with `origClientOrderId` | `GET /api/v5/trade/order` with `instId` and `clOrdId` | Same credential environment used to submit the order |

## Environments and scope

- **Local Demo** does not call an authenticated exchange endpoint or submit exchange orders. It simulates fills and wallet changes in the local database. Public candles and tickers still come from the selected exchange's production public market API.
- **Exchange Sandbox** uses authenticated Binance Spot Testnet or OKX Demo Trading credentials for balance and order operations. The chart's candles and signals remain based on production public market data; test orders therefore use live-market signals against simulated funds.
- **Live Production** uses production API credentials for balance and real Spot orders. Starting this mode requires explicit confirmation in the dashboard.
- The app is Spot-only and currently supports market orders, one bot position per user, balance reads, and client-ID order reconciliation. It does not fetch a complete exchange order-history feed, place limit orders, cancel exchange orders, use WebSocket user streams, or trade futures/margin.
- Stopping the bot stops automation. It does not cancel an already-submitted exchange order or close an existing exchange position.

Use API keys with the minimum required read/trade permissions and disable withdrawals. OKX requires the API-key passphrase as well as key and secret. Do not put API secrets in source control, logs, issue reports, or chat.

See [Binance API notes](BINANCE_API.md) and [OKX API notes](OKX_API.md). External authenticated sandbox fills still need verification with account-owned test credentials; unit tests only verify client configuration and application behavior.
