# Binance Spot API integration

The app uses `ccxt.binance` with `defaultType: spot` in [app/exchange.py](../app/exchange.py). Binance client clocks are synchronized with the selected Binance environment before signed balance calls; CCXT also adjusts timestamps while loading markets before orders. Binance currency metadata via `/sapi` is disabled because it is unnecessary for this app and unavailable on Spot Testnet. Its Testnet mode is checked at startup of each client: both CCXT public and private Spot REST URLs must be exactly `https://testnet.binance.vision/api/v3`, or the app refuses to use that client.

## App calls

| App purpose | CCXT call | Binance Spot operation |
| --- | --- | --- |
| Market list, symbol rules, amount precision | `load_markets()` | `GET /api/v3/exchangeInfo` |
| Chart candles, completed-candle strategy, backtest | `fetch_ohlcv()` | `GET /api/v3/klines` |
| Latest displayed mark price | `fetch_ticker()` | `GET /api/v3/ticker/24hr` |
| API-key validation and USDT/base-balance preflight | `fetch_balance()` | Signed `GET /api/v3/account` |
| Binance server-time synchronization before signed reads | `load_time_difference()` | `GET /api/v3/time` |
| Place a market entry or exit | `create_market_order()` | Signed `POST /api/v3/order` |
| Look up an uncertain order | `fetch_order()` with `origClientOrderId` | Signed `GET /api/v3/order` |

The client order ID is sent as Binance's `newClientOrderId`; reconciliation looks it up as `origClientOrderId`. Exchange results provide order IDs, fills, average/cost where available, and fees. The app stores these in local trade records and estimates fees when quote-convertible fees are absent. The app does not use Binance WebSocket, FIX, Wallet, or `/sapi` endpoints. Binance says Spot Testnet exposes only `/api` endpoints.

## Spot Testnet setup and behavior

1. Sign in to the [Binance Spot Test Network](https://testnet.binance.vision/) and create an API key there. Testnet credentials are separate from production credentials.
2. In the dashboard select Binance, enable **Use Binance Spot Testnet / OKX Demo API keys**, enter the Testnet API key and secret, and click **Connect and verify**. The app makes a signed balance request and saves the credentials encrypted at rest; it does not submit an order during connection.
3. Select **Exchange Sandbox**. Chart candles, ticker, symbol search, bot start checks, backtests, balance reads, and orders then use the Spot Testnet environment. Starting the strategy still waits for a new confirmed buy/sell signal before placing its first order.
4. Use the exchange sandbox balance and order history to confirm test fills. Binance Testnet funds are virtual, cannot be transferred, and the test environment may be reset periodically. Remote testnet order history may therefore reset while this app's local records remain.

If Binance responds with HTTP 451 and says service is unavailable from a restricted location under its eligibility rules, the request was rejected based on the network location of the machine running this app. This can affect both testnet and production market-data endpoints, and happens before API-key validation; changing keys will not resolve it. The app must not switch to production URLs as a workaround. Use OKX Demo Trading if it is available to your account and region, or contact Binance to confirm access eligibility.

Spot Testnet REST base is `https://testnet.binance.vision/api`; the CCXT Spot API URLs are `/api/v3`. The app does not use `/sapi` on Testnet.

## Production

Use production API keys only with the sandbox option disabled. The app then uses Binance's production Spot REST API. Selecting **Live Production** and starting the robot requires a separate confirmation. Create keys with Spot trading permission only, disable withdrawals, and use IP restrictions where available.

Official references: [Binance Spot Testnet](https://developers.binance.com/en/docs/products/spot/testnet), [Spot REST API](https://developers.binance.com/en/docs/products/spot/rest-api), and [CCXT sandbox mode](https://github.com/ccxt/ccxt/wiki/Manual#testnets-and-sandbox-environments).
