# Crypto Trading Robot

A Python, demo-first trading dashboard for Binance and OKX. It includes local account registration/login, persisted trade history, chart data, indicator signals, and an alternating buy/sell strategy. Live exchange trading is opt-in and requires API keys with trading permission only (withdrawals disabled).

## Quick start

1. Use Python 3.11 or newer.
2. On Windows, create the environment with `py -3.11 -m venv .venv` (on macOS/Linux, use `python3.11 -m venv .venv`).
3. Activate it in PowerShell with `.\.venv\Scripts\Activate.ps1` (or use the activation command for your shell).
4. Install packages with `python -m pip install -r requirements.txt`.
5. Copy `.env.example` to `.env` and set a unique `JWT_SECRET` (at least 32 characters) and `CREDENTIAL_ENCRYPTION_KEY` (generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`). The default database URL targets local MySQL `tradding` as `root` with an empty password. Ensure MySQL is running and the database exists in phpMyAdmin. Set `DATABASE_URL` if your MySQL port or credentials differ.
6. (Optional) initialize the schema with `python -m app.init_db`. In development it also seeds the demo account; production configuration disables that account. The server creates missing tables on startup.
7. Start the server with `python -m uvicorn app.main:app --reload`. Using `python -m` ensures Uvicorn runs from the activated Python 3.11 environment.
8. Open http://127.0.0.1:8000 for the home page. Login is at `/login`, registration at `/register`, and the authenticated dashboard at `/dashboard`.

## Local demo login

On a fresh database, the app seeds a development-only account: **demo@local.test** / **DemoTrading123!**. Change `BOOTSTRAP_EMAIL` and `BOOTSTRAP_PASSWORD` in `.env` before first startup if needed. The seeded account is created only when that email is absent. Never expose this known demo password in a deployed environment; change it before deployment. Users can also register their own account.

Trading has three separate modes: Local Demo uses the per-user virtual $100 wallet; Exchange Sandbox uses Binance Spot Testnet or OKX Demo Trading credentials and simulated funds; Live Production uses the exchange account and real funds. Sandbox and production credentials are checked against their selected environment, and the user must select the matching mode. Selecting a mode does not place an order: the robot only arms until a new confirmed signal; starting Live Production requires a clear real-money confirmation. Start only arms the robot; a new confirmed signal must appear before any order is submitted. The app never asks for exchange account passwords. Exchange API credentials are encrypted in MySQL. Exchange credential modes require a unique JWT secret and a valid Fernet key. Start in demo mode. Trading can lose all funds; indicators do not guarantee results.

Demo users receive a persistent $100 starting wallet. Trading is restricted to USDT-quoted spot pairs so the demo balance, exposure limits, and P&L use a consistent quote currency. Starting the robot only arms the strategy; the first order waits for a new, matching confirmed Supertrend reversal on a completed candle. Position exits update the demo wallet with simulated realized profit or loss using quote-sized P&L and an estimated taker fee from `ESTIMATED_FEE_RATE` (default 0.1%). Configure exposure and loss limits in Risk limits; the emergency stop halts automation but cannot cancel an already-submitted exchange order or close an existing position. The historical backtest uses next-candle-open fills with configurable slippage and estimated fees; it is not a prediction of future results. Exchange fill fees are recorded when CCXT provides quote/base fee details, with estimates used when fees are returned in an unpriced third currency.

## Project status

For continuous operation, see [Running the bot continuously](docs/RUNNING_CONTINUOUSLY.md). A sleeping local computer suspends the bot process; use an always-on host for unattended operation. See [TASKS.md](TASKS.md) for the implementation checklist and [AGENTS.md](AGENTS.md) for contributor handoff notes. Exchange API calls and the Sandbox/Production endpoint mapping are documented in [the API matrix](docs/EXCHANGE_API_MATRIX.md), [Binance notes](docs/BINANCE_API.md), and [OKX notes](docs/OKX_API.md).

## Recovery and deployment

- For a detailed Ubuntu EC2 deployment walkthrough, see [AWS deployment](docs/AWS_DEPLOYMENT.md). For Render/PostgreSQL configuration, set the service's `DATABASE_URL` to the Render Postgres internal URL; the app supports PostgreSQL through psycopg 3.
- Reset a local account password from the server console with `python -m app.reset_password user@example.com`.
- Login and registration are limited to 5 attempts per minute per IP. The limiter is in-memory; multi-instance deployments need shared rate-limit storage.
- Browser authentication uses an HttpOnly, SameSite=Strict, revocable session cookie; bearer tokens are not stored in localStorage. Security headers include a restrictive Content Security Policy and frame/content-type protections.
- Logout revokes the account's current session version; signing out invalidates sessions on other browsers for the same account too.
- For production set `APP_ENVIRONMENT=production`, `BOOTSTRAP_ENABLED=false`, and `SESSION_COOKIE_SECURE=true`; provide a unique JWT secret and Fernet key, use HTTPS, use a dedicated MySQL account with a strong password, restrict database/network access, and back up the Fernet key separately from the encrypted database. Production startup fails if the seeded development login is enabled or secure cookies/secrets are missing.
- Run one application worker while trading is enabled. The poller is in-process; use a dedicated supervised worker/queue before scaling app processes.
- Use Binance/OKX sandbox credentials and validate symbol minimums, fills, fees, and stop behavior before enabling unattended live operation. No exchange testnet credentials were available for this project session.
- To use Exchange Sandbox, create API credentials in Binance Spot Testnet or OKX Demo Trading, enable the sandbox checkbox, and connect. The app verifies credentials by requesting account balance; sandbox API clients switch endpoints before any authenticated request. OKX Demo Trading requires its demo API key and simulated-trading header, which CCXT configures. To use Live Production, connect production API credentials with the sandbox checkbox off. Start with keys that have spot trading permission only and withdrawals disabled. Order history records exchange, environment, pair, timeframe, fees, fills, and exchange order ID. The order Details button shows each record. Credentials were not available for a real authenticated sandbox order test in this development run; do that before enabling unattended production trading.

.\.venv\Scripts\Activate.ps1
python -m uvicorn app.main:app --reload
http://127.0.0.1:8000/dashboard
