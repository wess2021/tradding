# Agent handoff

## Current state
- FastAPI + MySQL app; default connection is local `tradding` database on port 3306 as `root` with a blank password. Override with `DATABASE_URL`.
- Demo mode is the default. User accounts use bcrypt password hashing and JWT sessions.
- Default local demo user: `demo@local.test` / `DemoTrading123!`; configure via `BOOTSTRAP_EMAIL` and `BOOTSTRAP_PASSWORD`. Do not use the known default password in production.
- The dashboard has three modes: `demo` is the local virtual wallet; `sandbox` uses verified Binance Testnet or OKX Demo keys; `production` uses verified production keys. Server checks ensure selected mode matches key environment. The database still stores exchange trading as `demo` or `live`; `/api/me` maps live plus credential environment to sandbox/production. `live_enabled` stays false until explicit bot start.
- Exchange credentials can be verified against Binance Testnet or OKX demo endpoints via the dashboard sandbox checkbox. Account-level order/fill validation still needs the user's testnet keys.
- Demo accounts start with a per-user $100 wallet. Start snapshots the active signal; a later, matching completed-candle Supertrend flip is required before the first order.
- Every new order is tagged entry or exit. Quote-size P&L is percentage-based; estimated fees are applied to demo wallet and exit P&L. Legacy rows are paired and repaired at migration.
- `python -m app.init_db` initializes the schema and safely seeds the demo user. Older MySQL installations may need the email index repair performed by this command.
- Existing demo history was migrated to entry/exit events. The prior -$3 report was corrected to about -$0.0408 gross for its $25 quote-sized short; demo wallet is $99.9592. The unmatched old BUY is tagged legacy, and the bot is stopped with a clean signal state.
- Run automated checks with `python -m pytest -q`.
- Market pair search is served by `/api/markets`; results cache per exchange for five minutes. Chart SVG overlays candles, date/price axes, crosshair readouts, Supertrend, and actionable signal circles.
- Exchange API keys are encrypted at rest; the app never requests exchange login passwords.
- Exchange connections and Pro mode fail closed when the known development JWT secret is still configured; a valid Fernet key is also required.
- The first order is checked against available demo or exchange funds before the bot is armed. Stopping with an open position pauses automation but does not close the exchange position.
- Persistent user notifications cover completed orders, failures, and risk/bot stops. Risk caps are stored on each bot and checked before opening new positions.
- Dashboard mode switching sits in the header. The notification bell opens a paginated list with unread count; balances are shown in a compact strip below the chart. Trade history detail modal exposes exchange, environment, pair, timeframe, fill quantity, quote size, fees, P&L, and exchange order ID.
- Exchange REST operation mappings and Sandbox/Production notes are in `docs/EXCHANGE_API_MATRIX.md`, `docs/BINANCE_API.md`, and `docs/OKX_API.md`.
- Temporary CCXT market-data `NetworkError`s retry with exponential backoff and do not immediately stop live mode. A sleeping local PC still suspends the process; see `docs/RUNNING_CONTINUOUSLY.md`. Historical rows without a stored timeframe must display as not recorded; do not infer a timeframe from the current bot settings.
- Backtests simulate confirmed signals at the next candle open and include configurable slippage plus estimated fees.
- Live submissions use persistent client order IDs; an uncertain submission stops the bot and blocks restart until the exchange order is reconciled. Partial terminal fills are stored at actual filled size.
- Strategy uses Supertrend as its primary direction signal with RSI/EMA context and alternates position side after a successful exit.
- `app/exchange.py` isolates ccxt exchange access. Live mode requires explicit opt-in.

## Next work
Read `TASKS.md` first and continue from `[}]` items. Keep demo mode the default and withdrawals disabled. Live fees remain estimates when exchange responses do not include quote-convertible fees; verify exchange sandbox/testnet before live unattended trading.

Unit tests validate both CCXT sandbox configurations and mode enforcement. The remaining external check is authenticated Binance Testnet and OKX Demo fill/reconciliation testing with user-owned credentials. See pending items in `TASKS.md`; do not ask users to share exchange secrets in chat.
