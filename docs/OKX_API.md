# OKX Spot API integration

The app's OKX integration is through `ccxt.okx` configured with `defaultType: spot` in [app/exchange.py](../app/exchange.py).

## App calls

| App purpose | CCXT call | OKX REST operation |
| --- | --- | --- |
| Market list, instrument rules, amount precision | `load_markets()` | `GET /api/v5/public/instruments` and public metadata calls as needed |
| Chart candles, completed-candle strategy, backtest | `fetch_ohlcv()` | `GET /api/v5/market/candles` |
| Latest displayed mark price | `fetch_ticker()` | `GET /api/v5/market/ticker` |
| API-key validation and USDT/base-balance preflight | `fetch_balance()` | Authenticated `GET /api/v5/account/balance` |
| Place a market entry or exit | `create_market_order()` | Authenticated `POST /api/v5/trade/order` |
| Look up an uncertain order | `fetch_order()` with `clOrdId` | Authenticated `GET /api/v5/trade/order` |

The app sends its stable client order ID as OKX's `clOrdId`; reconciliation queries by that ID and the instrument ID. OKX API credentials require API key, secret, and passphrase. The dashboard passphrase input may be left blank for exchanges that do not require one.

## Demo and production

- **Demo Trading:** enable the dashboard sandbox checkbox and connect an API key created under OKX Demo Trading. CCXT sandbox mode adds the required `x-simulated-trading: 1` header before requests. Use demo credentials, not production credentials.
- **Production:** leave the sandbox checkbox off and connect production credentials. Requests use the production environment. Selecting Live Production and starting the robot requires a separate confirmation.
- OKX's REST domain can depend on the account's region; CCXT selects the configured OKX REST host. Sandbox and production are distinguished by the simulated-trading header/configuration, not by different app credentials being inferred automatically.
- Chart candles and tickers use public production market data, including when the private account and orders use Demo Trading.

Official reference: [OKX API v5 documentation](https://my.okx.com/docs-v5/en/). It documents the Demo Trading API-key flow and the required simulated-trading request header.

Before testing, create a Demo Trading API key in the OKX Demo Trading area. Verify private balance reads, spot market fills, partial fills, fees, `clOrdId` lookups, and stop behavior before production use.
