# Running the bot continuously

## Local computer sleep

While at least one strategy is running, the Windows app asks the operating system to keep the computer awake. This request ends when all strategies stop or the app shuts down; the display may still turn off. Windows policy or closing a laptop lid can still force sleep, and a sleeping or disconnected exchange feed can still produce a data gap. On macOS/Linux, use the operating system's power settings or an always-on host.

If a candle gap is detected, stale signals are skipped; if a position was open, automation pauses and asks the user to check that position before restarting. The alert reports the number of missing candles and distinguishes a local demo position from an exchange position. The app does not replay signals from candles that elapsed while data was unavailable, because submitting a delayed signal at a later price would not match the strategy's intended fill.

If Windows does enter sleep (for example, because of lid-close policy), open **Settings > System > Power & battery > Screen and sleep** and adjust the sleep timeout or plugged-in lid-close action. The screen can still turn off while the bot is running.

## Unattended operation

For unattended trading, run the app and its database on an always-on VPS or server instead of relying on a sleeping personal computer. Set up the server to start the application at boot and restart it after a process failure. Use the production deployment settings in the README, HTTPS, one trading worker, and a database backup. The development command with `--reload` is for local development, not unattended production use.

## Network interruptions

The trading worker retries CCXT `NetworkError` failures while fetching candles, reports the retry state in the bot error field, and creates a notification when the feed recovers. This retry applies before an order is submitted. An order submission with an uncertain outcome still stops automation and requires client-order-ID reconciliation; do not retry such an order blindly.

If the computer slept or the exchange feed was unavailable, check the exchange balance and open position before resuming. Signals that passed while the app could not poll are not replayed. Legacy trades may show **Not recorded (legacy order)** for timeframe because old rows did not store that value; the current settings cannot reliably reconstruct historical timeframes.
