import asyncio
import ctypes
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ccxt
from fastapi import Depends, FastAPI, Form, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.requests import Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from . import exchange
from .backtest import run_backtest
from .config import settings
from .db import Base, SessionLocal, engine, ensure_bot_wallet_columns
from .indicators import confirmed_signal, enrich
from .models import Bot, ExchangeCredential, Notification, OrderAttempt, Trade, User
from .security import current_user, db_session, decrypt, encrypt, hash_password, make_token, require_secure_live_config, verify_password
from .trading import estimated_round_trip_fee, quote_pnl, should_process_signal

logger = logging.getLogger(__name__)


def set_system_awake(required: bool) -> None:
    """Prevent Windows system sleep while a strategy is armed; allow display sleep."""
    if os.name != "nt":
        return
    flags = 0x80000000 | (0x00000001 if required else 0)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    result = ctypes.windll.kernel32.SetThreadExecutionState(flags)
    if result == 0:
        logger.warning("Windows could not update the system sleep request (required=%s)", required)


def add_notification(db: Session, user_id: int, kind: str, message: str) -> None:
    stale_before = datetime.now(timezone.utc) - timedelta(days=90)
    db.execute(delete(Notification).where(Notification.user_id == user_id, Notification.created_at < stale_before))
    db.add(Notification(user_id=user_id, kind=kind, message=message[:255]))


def create_live_attempt(db: Session, bot: Bot, signal_time: int, action: str, side: str,
                        base_amount: float, quote_amount: float) -> OrderAttempt:
    existing = db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
        OrderAttempt.symbol == bot.symbol, OrderAttempt.timeframe == bot.timeframe,
        OrderAttempt.signal_time == signal_time, OrderAttempt.action == action))
    if existing:
        raise RuntimeError(f"Signal already has a recorded live order attempt ({existing.status}); refusing duplicate order")
    client_id = f"n{bot.id:x}{signal_time:x}{'e' if action == 'entry' else 'x'}"
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == bot.user_id))
    environment = "exchange_sandbox" if credential and credential.sandbox else "production"
    attempt = OrderAttempt(user_id=bot.user_id, bot_id=bot.id, symbol=bot.symbol,
        exchange=bot.exchange, environment=environment, timeframe=bot.timeframe, signal_time=signal_time, action=action, side=side,
        client_order_id=client_id, requested_base=base_amount, quote_amount=quote_amount, status="submitting")
    db.add(attempt)
    db.commit()  # Persist the idempotency key before the external side effect.
    return attempt


async def submit_live_order(db: Session, bot: Bot, client, signal_time: int, action: str,
                            side: str, base_amount: float, quote_amount: float, reference_price: float):
    attempt = create_live_attempt(db, bot, signal_time, action, side, base_amount, quote_amount)
    params = exchange.client_order_id_params(bot.exchange, attempt.client_order_id)
    try:
        order = await asyncio.to_thread(client.create_market_order, bot.symbol, side, base_amount, None, params)
    except Exception as exc:
        attempt.status, attempt.error = "unknown", str(exc)[:1000]
        bot.running, bot.live_enabled = False, False
        db.commit()
        raise RuntimeError(f"Order submission outcome is uncertain; bot stopped and order {attempt.client_order_id} must be reconciled") from exc
    filled = float((order or {}).get("filled") or 0)
    average = float((order or {}).get("average") or (order or {}).get("price") or reference_price)
    remaining = (order or {}).get("remaining")
    status = str((order or {}).get("status") or "").lower()
    if status in {"open", "new", "pending"} or (remaining is not None and float(remaining or 0) > 0):
        attempt.status, attempt.error = "unknown", "Exchange reports an open or partially filled order; reconcile before resuming."
        attempt.exchange_order_id = str((order or {}).get("id") or "") or None
        attempt.filled, attempt.average = filled, average
        attempt.fee_quote = exchange.quote_fee_from_order(order or {}, bot.symbol.split("/")[1], bot.symbol.split("/")[0], average, settings.estimated_fee_rate)
        bot.running, bot.live_enabled = False, False
        db.commit()
        raise RuntimeError(f"Order {attempt.client_order_id} is still open; robot stopped pending reconciliation")
    if filled <= 0:
        attempt.status, attempt.error = "failed", "Exchange returned no filled quantity."
        attempt.exchange_order_id = str((order or {}).get("id") or "") or None
        db.commit()
        raise RuntimeError(f"Order {attempt.client_order_id} returned no fill; it will not be retried automatically")
    if filled - base_amount > max(1e-12, base_amount * 1e-8):
        attempt.status, attempt.error = "unknown", "Exchange fill exceeds the requested quantity; manual reconciliation required."
        bot.running, bot.live_enabled = False, False
        db.commit()
        raise RuntimeError(attempt.error)
    attempt.status = "partial" if filled + max(1e-12, base_amount * 1e-8) < base_amount else "filled"
    attempt.exchange_order_id = str((order or {}).get("id") or "") or None
    attempt.filled, attempt.average = filled, average
    attempt.quote_amount = float((order or {}).get("cost") or filled * average)
    attempt.fee_quote = exchange.quote_fee_from_order(order or {}, bot.symbol.split("/")[1], bot.symbol.split("/")[0], average, settings.estimated_fee_rate)
    return order, attempt


def risk_limit_reason(db: Session, bot: Bot) -> str | None:
    demo = bot.mode == "demo"
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == bot.user_id))
    environment = "local_demo" if demo else "exchange_sandbox" if credential and credential.sandbox else "production"
    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    query = select(Trade).where(Trade.user_id == bot.user_id, Trade.exchange == bot.exchange,
        Trade.symbol == bot.symbol, Trade.environment == environment, Trade.event_type == "exit")
    today_exits = db.scalars(query.where(Trade.created_at >= day_start)).all()
    realized_today = sum(float(t.pnl or 0) for t in today_exits)
    if realized_today <= -bot.daily_loss_limit:
        return f"Daily loss limit reached ({realized_today:.2f}); robot stopped before another entry."
    if len(today_exits) and bot.max_consecutive_losses > 0:
        recent = db.scalars(query.order_by(Trade.created_at.desc(), Trade.id.desc()).limit(bot.max_consecutive_losses)).all()
        losses = 0
        for trade in recent:
            if trade.pnl >= 0:
                break
            losses += 1
        if losses >= bot.max_consecutive_losses:
            return f"Stopped after {losses} consecutive losing trades."
    entries_today = db.scalar(select(func.count(Trade.id)).where(Trade.user_id == bot.user_id,
        Trade.exchange == bot.exchange, Trade.symbol == bot.symbol, Trade.environment == environment,
        Trade.event_type == "entry", Trade.created_at >= day_start)) or 0
    if entries_today >= bot.max_daily_entries:
        return f"Daily entry limit reached ({entries_today}); robot stopped."
    return None


def market_data_sandbox_enabled(db: Session, bot: Bot, exchange_name: str | None = None) -> bool:
    name = exchange_name or bot.exchange
    if name == bot.exchange and bot.mode == "live":
        credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == bot.user_id))
        return bool(credential and credential.exchange == name and credential.sandbox)
    return False


def make_market_data_client(db: Session, bot: Bot, exchange_name: str | None = None):
    """Use the matching sandbox market-data host when the bot is in Exchange Sandbox."""
    name = exchange_name or bot.exchange
    return exchange.client(name, sandbox=market_data_sandbox_enabled(db, bot, name))


async def demo_mark_price(db: Session, bot: Bot) -> float:
    market_client = make_market_data_client(db, bot)
    try:
        ticker = await asyncio.to_thread(market_client.fetch_ticker, bot.symbol)
        price = float((ticker or {}).get("last") or (ticker or {}).get("close") or 0)
        if price > 0:
            return price
    except Exception:
        pass
    try:
        candles = await asyncio.to_thread(market_client.fetch_ohlcv, bot.symbol, bot.timeframe, None, 3)
        price = float(candles[-2][4]) if len(candles) >= 2 else 0
        if price > 0:
            return price
    except Exception as exc:
        raise HTTPException(502, f"Could not get a market price to close the Local Demo position: {str(exc)[:140]}")
    raise HTTPException(502, "Could not get a valid market price to close the Local Demo position")


def settle_demo_position(db: Session, bot: Bot, price: float, reason: str) -> dict[str, float]:
    if bot.mode != "demo" or not bot.position_side or not bot.position_entry or bot.position_entry <= 0:
        raise HTTPException(409, "There is no open Local Demo position to close")
    side = bot.position_side
    entry = float(bot.position_entry)
    quote_amount = float(bot.position_quote_amount or bot.amount)
    quantity = float(bot.position_quantity or (quote_amount / entry))
    gross = quote_pnl(side, entry, price, quote_amount)
    exit_notional = quote_amount * price / entry
    exit_fee = exit_notional * settings.estimated_fee_rate
    realized = gross - float(bot.position_entry_fee or 0) - exit_fee
    bot.demo_balance += gross - exit_fee
    db.add(Trade(user_id=bot.user_id, exchange=bot.exchange, symbol=bot.symbol, timeframe=bot.timeframe,
        environment="local_demo", base_quantity=quantity, side="sell" if side == "buy" else "buy",
        price=price, amount=exit_notional, pnl=realized, fee=exit_fee, event_type="exit", demo=True))
    add_notification(db, bot.user_id, "trade",
        f"Local Demo {side.upper()} position manually closed at {price:.8g}; realized P&L {realized:+.2f} USDT ({reason}).")
    bot.position_side, bot.position_entry, bot.position_entry_fee = None, None, 0.0
    bot.position_quantity, bot.position_quote_amount = None, None
    bot.requested_side = None
    bot.last_error = None
    return {"price": price, "realized_pnl": realized, "demo_balance": bot.demo_balance}


async def trading_loop():
    """Trade once per confirmed Supertrend reversal; wait for the selected first signal."""
    awake_requested = False
    try:
        while True:
            try:
                with SessionLocal() as db:
                    bots = db.scalars(select(Bot).where(Bot.running.is_(True)).with_for_update()).all()
                    should_stay_awake = bool(bots)
                    if should_stay_awake != awake_requested:
                        set_system_awake(should_stay_awake)
                        awake_requested = should_stay_awake
                    for bot in bots:
                        attempt = None
                        try:
                            ex = make_market_data_client(db, bot)
                            retry = _market_fetch_failures.get(bot.id)
                            if retry and time.monotonic() < retry[1]:
                                continue
                            try:
                                candles = await asyncio.to_thread(ex.fetch_ohlcv, bot.symbol, bot.timeframe, None, 100)
                            except ccxt.NetworkError as exc:
                                location_error = exchange.location_restriction_message(bot.exchange, exc)
                                if location_error:
                                    _market_fetch_failures.pop(bot.id, None)
                                    bot.running, bot.live_enabled = False, False
                                    bot.last_error = location_error
                                    add_notification(db, bot.user_id, "market", location_error)
                                    logger.warning("Stopped bot %s because the exchange restricted this server location", bot.id)
                                    continue
                                failures = (retry[0] if retry else 0) + 1
                                delay = min(20 * (2 ** min(failures - 1, 4)), 300)
                                _market_fetch_failures[bot.id] = (failures, time.monotonic() + delay)
                                message = f"Market data temporarily unavailable; retrying automatically in about {delay} seconds."
                                if not (bot.last_error or "").startswith("Market data temporarily unavailable"):
                                    add_notification(db, bot.user_id, "market", message)
                                bot.last_error = message
                                logger.warning("Market data request failed for bot %s; retrying in %ss: %s", bot.id, delay, str(exc)[:180])
                                continue
                            recovered = _market_fetch_failures.pop(bot.id, None)
                            if recovered:
                                message = "Market data connection restored. Old signals are not replayed; stale signals are skipped, and an open position pauses for review after a detected candle gap."
                                if (bot.last_error or "").startswith("Market data temporarily unavailable"):
                                    bot.last_error = None
                                add_notification(db, bot.user_id, "market", message)
                            rows = enrich(candles)
                            if len(rows) < 2:
                                continue
                            signal = confirmed_signal(rows)
                            latest_candle_time = int(rows[-2]["time"])
                            interval = timeframe_milliseconds(bot.timeframe)
                            previous_candle_time = bot.last_market_candle_time
                            bot.last_market_candle_time = latest_candle_time
                            missed_bars = max(0, (latest_candle_time - previous_candle_time) // interval - 1) if previous_candle_time is not None else 0
                            signal_age = max(0, int(time.time() * 1000) - (latest_candle_time + interval))
                            stale_signal_limit = max(90_000, min(interval // 2, 300_000))
                            missing_checkpoint = previous_candle_time is None
                            if missing_checkpoint or missed_bars > 0:
                                if signal:
                                    bot.last_signal = signal
                                if bot.position_side:
                                    bot.running, bot.live_enabled = False, False
                                    gap_description = ("the last-candle checkpoint was unavailable" if missing_checkpoint
                                                       else f"{missed_bars} completed {bot.timeframe} candle(s) missing")
                                    position_kind = "demo position" if bot.mode == "demo" else "exchange position"
                                    bot.last_error = f"Robot paused after a market-data gap ({gap_description}) while a {position_kind} was open. Check it before restarting."
                                    add_notification(db, bot.user_id, "risk", bot.last_error)
                                else:
                                    add_notification(db, bot.user_id, "market", "A stale signal was skipped after a market-data gap. The bot is waiting for a fresh confirmed signal.")
                                logger.warning("Skipped stale market signal for bot %s (missing bars=%s, missing checkpoint=%s)", bot.id, missed_bars, missing_checkpoint)
                                continue
                            if signal and signal_age > stale_signal_limit:
                                if signal != bot.last_signal:
                                    bot.last_signal = signal
                                    add_notification(db, bot.user_id, "market", f"A late {signal.upper()} signal was skipped. The strategy remains active and is waiting for a fresh signal.")
                                continue
                            if not bot.position_side:
                                risk_reason = risk_limit_reason(db, bot)
                                if risk_reason:
                                    bot.running, bot.live_enabled, bot.last_error = False, False, risk_reason
                                    add_notification(db, bot.user_id, "risk", risk_reason)
                                    continue
                            if bot.emergency_stopped:
                                bot.running, bot.live_enabled = False, False
                                bot.last_error = "Emergency stop is active. Reset it explicitly before starting the robot."
                                add_notification(db, bot.user_id, "risk", bot.last_error)
                                continue
                            if not should_process_signal(signal, bot.position_side, bot.requested_side, bot.last_signal):
                                if signal and signal != bot.last_signal:
                                    bot.last_signal = signal
                                continue
                            price = float(rows[-2]["close"])
                            signal_time = int(rows[-2]["time"])
                            if bot.position_side:
                                execution_price = price
                                quantity = float(bot.position_quantity or (bot.amount / float(bot.position_entry)))
                                prior_quantity = quantity
                                order_id = None
                                if bot.mode == "live":
                                    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == bot.user_id))
                                    if not credential or not bot.live_enabled:
                                        bot.running = False
                                        bot.live_enabled = False
                                        bot.last_error = "Robot stopped because live trading is not enabled for the connected account. Reconnect and select the correct trading mode."
                                        add_notification(db, bot.user_id, "bot", bot.last_error)
                                        continue
                                    live_ex = exchange.client(credential.exchange, decrypt(credential.api_key_enc), decrypt(credential.secret_enc), decrypt(credential.password_enc) if credential.password_enc else None, sandbox=credential.sandbox)
                                    await asyncio.to_thread(live_ex.load_markets)
                                    close_side = "sell" if bot.position_side == "buy" else "buy"
                                    quantity = exchange.normalize_base_amount(live_ex, bot.symbol, quantity, price)
                                    order, attempt = await submit_live_order(db, bot, live_ex, signal_time, "exit", close_side, quantity, bot.position_quote_amount or bot.amount, price)
                                    execution_price, quantity, exit_fee = attempt.average or price, attempt.filled, attempt.fee_quote
                                    order_id = attempt.exchange_order_id
                                    gross_pnl = (execution_price - float(bot.position_entry)) * quantity * (1 if bot.position_side == "buy" else -1)
                                else:
                                    gross_pnl = quote_pnl(bot.position_side, float(bot.position_entry), price, bot.amount)
                                entry_fee_allocated = float(bot.position_entry_fee or 0.0) * (quantity / prior_quantity) if bot.mode == "live" and prior_quantity else float(bot.position_entry_fee or 0.0)
                                exit_notional = quantity * execution_price if bot.mode == "live" else bot.amount * (price / float(bot.position_entry))
                                if bot.mode == "demo":
                                    exit_fee = exit_notional * settings.estimated_fee_rate
                                pnl = gross_pnl - entry_fee_allocated - exit_fee
                                environment = "local_demo" if bot.mode == "demo" else "exchange_sandbox" if credential.sandbox else "production"
                                db.add(Trade(user_id=bot.user_id, exchange=bot.exchange, symbol=bot.symbol, timeframe=bot.timeframe, environment=environment, base_quantity=quantity, side=signal, price=execution_price, amount=exit_notional, pnl=pnl, fee=exit_fee, event_type="exit", demo=bot.mode == "demo", exchange_order_id=order_id))
                                add_notification(db, bot.user_id, "trade", f"Exit fill for {bot.position_side.upper()} {bot.symbol} at {execution_price:.8g}; realized P&L {pnl:+.2f}.")
                                if bot.mode == "demo":
                                    bot.demo_balance += gross_pnl - exit_fee
                                remaining_quantity = max(0.0, prior_quantity - quantity) if bot.mode == "live" else 0.0
                                if remaining_quantity > max(1e-12, prior_quantity * 1e-8):
                                    bot.position_quantity = remaining_quantity
                                    bot.position_quote_amount = remaining_quantity * float(bot.position_entry)
                                    bot.position_entry_fee = max(0.0, float(bot.position_entry_fee or 0.0) - entry_fee_allocated)
                                else:
                                    bot.position_side, bot.position_entry, bot.position_entry_fee, bot.position_quantity, bot.position_quote_amount = None, None, 0.0, None, None
                                    bot.requested_side = "buy" if signal == "sell" else "sell"
                            elif signal != bot.requested_side:
                                bot.last_signal = signal
                                continue
                            else:
                                if bot.mode == "demo" and bot.amount > bot.demo_balance:
                                    bot.last_error = "Demo balance is too low for the configured order size."
                                    bot.running = False
                                    add_notification(db, bot.user_id, "risk", bot.last_error)
                                    continue
                                if bot.amount > bot.max_order_quote:
                                    bot.last_error = "Configured order size is above the per-trade exposure limit."
                                    bot.running = False
                                    add_notification(db, bot.user_id, "risk", bot.last_error)
                                    continue
                                entry_fee = bot.amount * settings.estimated_fee_rate
                                if bot.mode == "live":
                                    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == bot.user_id))
                                    if not credential or not bot.live_enabled:
                                        bot.running = False
                                        bot.live_enabled = False
                                        bot.last_error = "Robot stopped because live trading is not enabled for the connected account. Reconnect and select the correct trading mode."
                                        add_notification(db, bot.user_id, "bot", bot.last_error)
                                        continue
                                    live_ex = exchange.client(credential.exchange, decrypt(credential.api_key_enc), decrypt(credential.secret_enc), decrypt(credential.password_enc) if credential.password_enc else None, sandbox=credential.sandbox)
                                    await asyncio.to_thread(live_ex.load_markets)
                                    base_amount = exchange.quote_to_base_amount(live_ex, bot.symbol, bot.amount, price)
                                    order, attempt = await submit_live_order(db, bot, live_ex, signal_time, "entry", signal, base_amount, bot.amount, price)
                                    base_amount, price, entry_fee = attempt.filled, attempt.average or price, attempt.fee_quote
                                    order_id, actual_quote = attempt.exchange_order_id, attempt.quote_amount
                                else:
                                    base_amount = bot.amount / price
                                    order_id, actual_quote = None, bot.amount
                                environment = "local_demo" if bot.mode == "demo" else "exchange_sandbox" if credential.sandbox else "production"
                                db.add(Trade(user_id=bot.user_id, exchange=bot.exchange, symbol=bot.symbol, timeframe=bot.timeframe, environment=environment, base_quantity=base_amount, side=signal, price=price, amount=actual_quote, pnl=0.0, fee=entry_fee, event_type="entry", demo=bot.mode == "demo", exchange_order_id=order_id))
                                add_notification(db, bot.user_id, "trade", f"Opened {signal.upper()} {bot.symbol} at {price:.8g} for {bot.amount:.2f} quote currency.")
                                if bot.mode == "demo":
                                    bot.demo_balance -= entry_fee
                                bot.position_side, bot.position_entry, bot.position_entry_fee, bot.position_quantity, bot.position_quote_amount = signal, price, entry_fee, base_amount, actual_quote
                            bot.last_signal, bot.last_error = signal, None
                            if attempt is not None:
                                attempt.status = "partial_applied" if attempt.status == "partial" else "applied"
                        except Exception as exc:
                            error_message = f"Order or market-data error: {str(exc)[:180]}"
                            if attempt is not None and attempt.status in {"filled", "partial"}:
                                attempt.status, attempt.error = "unknown", error_message
                            if bot.last_error != error_message:
                                add_notification(db, bot.user_id, "error", error_message)
                            bot.last_error = error_message
                            logger.exception("Trading cycle failed for bot %s", bot.id)
                            if bot.mode == "live":
                                bot.running = False
                            continue
                    db.commit()
            except Exception:
                logger.exception("Trading worker cycle failed")
            await asyncio.sleep(20)
    finally:
        if awake_requested:
            set_system_awake(False)


async def trading_supervisor():
    """Restart the polling worker after an unexpected failure with bounded backoff."""
    delay = 2
    while True:
        try:
            await trading_loop()
            delay = 2
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Trading worker stopped unexpectedly; restarting")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def validate_runtime_config() -> None:
    if settings.app_environment not in {"development", "test", "production"}:
        raise RuntimeError("APP_ENVIRONMENT must be development, test, or production")
    if settings.app_environment != "production":
        return
    if settings.bootstrap_enabled:
        raise RuntimeError("Set BOOTSTRAP_ENABLED=false in production; seeded development credentials must be disabled")
    if not settings.session_cookie_secure:
        raise RuntimeError("Set SESSION_COOKIE_SECURE=true in production")
    if settings.jwt_secret == "development-only-change-me" or len(settings.jwt_secret) < 32 or settings.jwt_secret.startswith("replace-with-"):
        raise RuntimeError("Set a unique JWT_SECRET of at least 32 characters in production")
    try:
        require_secure_live_config()
    except HTTPException as exc:
        raise RuntimeError(exc.detail) from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_runtime_config()
    Base.metadata.create_all(bind=engine)
    ensure_bot_wallet_columns()
    if settings.bootstrap_enabled and settings.app_environment != "production":
        # Convenience login for a fresh local install; the production profile never seeds this account.
        with SessionLocal() as db:
            if not db.scalar(select(User).where(User.email == settings.bootstrap_email.lower())):
                demo_user = User(email=settings.bootstrap_email.lower(), password_hash=hash_password(settings.bootstrap_password))
                db.add(demo_user)
                db.flush()
                db.add(Bot(user_id=demo_user.id, mode="demo"))
                db.commit()
    worker = asyncio.create_task(trading_supervisor())
    yield
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass


app = FastAPI(title="Crypto Trading Robot", lifespan=lifespan)
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
_market_cache: dict[tuple[str, bool], tuple[float, dict]] = {}
_market_fetch_failures: dict[int, tuple[int, float]] = {}


def timeframe_milliseconds(timeframe: str) -> int:
    return {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
            "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "1d": 86_400_000}[timeframe]
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if settings.app_environment == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie("trade_session", token, max_age=settings.access_token_minutes * 60, httponly=True,
                        secure=settings.session_cookie_secure, samesite="strict", path="/")


@app.get("/api/app-config")
def app_config():
    development_login = settings.app_environment == "development" and settings.bootstrap_enabled
    return {"demo_login_enabled": development_login,
        "demo_email": settings.bootstrap_email if development_login else None,
        "demo_password": settings.bootstrap_password if development_login else None}


class RegisterBody(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=72)


class SettingsBody(BaseModel):
    exchange: str = "binance"
    symbol: str = "SOL/USDT"
    timeframe: str = "1h"
    amount: float = Field(default=25, gt=0, le=100000)
    max_order_quote: float = Field(default=100, gt=0, le=100000)
    daily_loss_limit: float = Field(default=25, gt=0, le=1000000)
    max_consecutive_losses: int = Field(default=3, ge=1, le=100)
    max_daily_entries: int = Field(default=20, ge=1, le=1000)


class ConnectBody(BaseModel):
    exchange: str
    api_key: str
    secret: str
    password: str | None = None
    sandbox: bool = False


class StartBody(BaseModel):
    first_side: str


class ModeBody(BaseModel):
    mode: str
    close_demo_position: bool = False


class BacktestBody(BaseModel):
    first_side: str = "buy"
    initial_balance: float = Field(default=100, gt=0, le=10000000)
    slippage_bps: float = Field(default=5, ge=0, le=500)


def get_bot(db: Session, user_id: int) -> Bot:
    bot = db.scalar(select(Bot).where(Bot.user_id == user_id))
    if not bot:
        bot = Bot(user_id=user_id)
        db.add(bot)
        db.commit()
        db.refresh(bot)
    return bot


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@app.get("/", response_class=HTMLResponse)
def home():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/register", response_class=HTMLResponse)
def register_page():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.post("/api/auth/register")
@limiter.limit("5/minute")
def register(request: Request, response: Response, body: RegisterBody, db: Session = Depends(db_session)):
    email = body.email.lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "Email is already registered")
    user = User(email=email, password_hash=hash_password(body.password))
    db.add(user)
    db.flush()
    db.add(Bot(user_id=user.id, mode="demo"))
    db.commit()
    set_session_cookie(response, make_token(user.id, user.session_version))
    return {"ok": True, "email": email}


@app.post("/api/auth/login")
@limiter.limit("5/minute")
def login(request: Request, response: Response, username: str = Form(...), password: str = Form(...), db: Session = Depends(db_session)):
    user = db.scalar(select(User).where(User.email == username.lower()))
    if not user or not verify_password(password, user.password_hash):
        raise HTTPException(401, "Incorrect email or password")
    if settings.app_environment == "production" and user.email == settings.bootstrap_email.lower():
        raise HTTPException(403, "The development bootstrap account is disabled in production")
    set_session_cookie(response, make_token(user.id, user.session_version))
    return {"ok": True, "email": user.email}


@app.post("/api/auth/logout")
def logout(response: Response, user: User = Depends(current_user), db: Session = Depends(db_session)):
    user.session_version += 1
    db.commit()
    response.delete_cookie("trade_session", path="/", httponly=True, secure=settings.session_cookie_secure, samesite="strict")
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    trades = db.scalars(select(Trade).where(Trade.user_id == user.id).order_by(Trade.created_at.desc(), Trade.id.desc()).limit(100)).all()
    display_mode = "demo" if bot.mode == "demo" else "sandbox" if credential and credential.sandbox else "production"
    selected_environment = {"demo": "local_demo", "sandbox": "exchange_sandbox", "production": "production"}[display_mode]
    selected_trades = [t for t in trades if t.environment == selected_environment]
    exits = [t for t in selected_trades if t.event_type == "exit"]
    demo_pnl = bot.demo_balance - bot.demo_initial_balance
    realized_pnl = demo_pnl if display_mode == "demo" else sum(float(t.pnl or 0) for t in exits)
    return {"email": user.email, "bot": {"mode": display_mode, "exchange": bot.exchange, "symbol": bot.symbol,
        "timeframe": bot.timeframe, "running": bot.running, "live_enabled": bot.live_enabled,
        "position_side": bot.position_side, "requested_side": bot.requested_side, "amount": bot.amount,
        "max_order_quote": bot.max_order_quote, "daily_loss_limit": bot.daily_loss_limit,
        "max_consecutive_losses": bot.max_consecutive_losses, "max_daily_entries": bot.max_daily_entries,
        "emergency_stopped": bot.emergency_stopped,
        "connected": bool(credential), "sandbox": bool(credential.sandbox) if credential else False,
        "demo_balance": bot.demo_balance,
        "demo_initial_balance": bot.demo_initial_balance, "last_error": bot.last_error},
        "summary": {"trades": len(selected_trades), "pnl": realized_pnl, "demo_pnl": demo_pnl,
        "wins": sum(1 for t in exits if t.pnl > 0), "losses": sum(1 for t in exits if t.pnl < 0)},
        "trades": [{"id": t.id, "time": as_utc(t.created_at).isoformat(), "exchange": t.exchange,
                    "symbol": t.symbol, "timeframe": t.timeframe, "environment": t.environment,
                    "base_quantity": t.base_quantity,
                    "side": t.side, "event_type": t.event_type, "price": t.price,
                    "amount": t.amount, "pnl": t.pnl, "fee": t.fee,
                    "exchange_order_id": t.exchange_order_id, "demo": t.demo} for t in trades]}


@app.get("/api/notifications")
def notifications(limit: int = Query(default=30, ge=1, le=100), before_id: int | None = Query(default=None, gt=0),
                  user: User = Depends(current_user), db: Session = Depends(db_session)):
    unread = db.scalar(select(func.count(Notification.id)).where(
        Notification.user_id == user.id, Notification.read_at.is_(None))) or 0
    query = select(Notification).where(Notification.user_id == user.id)
    if before_id is not None:
        query = query.where(Notification.id < before_id)
    rows = db.scalars(query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit + 1)).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {"unread": unread, "has_more": has_more, "items": [{"id": row.id, "kind": row.kind, "message": row.message,
        "time": as_utc(row.created_at).isoformat(), "read": row.read_at is not None} for row in rows]}


@app.post("/api/notifications/read")
def mark_notifications_read(user: User = Depends(current_user), db: Session = Depends(db_session)):
    rows = db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))).all()
    now = datetime.now(timezone.utc)
    for row in rows:
        row.read_at = now
    db.commit()
    return {"ok": True, "marked": len(rows)}


@app.put("/api/bot/settings")
def bot_settings(body: SettingsBody, user: User = Depends(current_user), db: Session = Depends(db_session)):
    if body.exchange not in exchange.ALLOWED:
        raise HTTPException(400, "Exchange must be binance or okx")
    if body.timeframe not in {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}:
        raise HTTPException(400, "Unsupported timeframe")
    normalized_symbol = body.symbol.upper().replace("-", "/")
    if len(normalized_symbol.split("/")) != 2 or normalized_symbol.split("/")[1] != "USDT":
        raise HTTPException(400, "Choose a USDT-quoted spot pair so demo balance, risk limits, and P&L use one consistent currency")
    bot = get_bot(db, user.id)
    if bot.running:
        raise HTTPException(409, "Stop the bot before changing its settings")
    pending_order = db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
        OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"])))
    if pending_order:
        raise HTTPException(409, "Reconcile pending live orders before changing strategy settings")
    if body.amount > body.max_order_quote:
        raise HTTPException(400, "Order size cannot exceed the per-trade exposure limit")
    bot.exchange, bot.symbol, bot.timeframe, bot.amount = body.exchange, normalized_symbol, body.timeframe, body.amount
    bot.max_order_quote, bot.daily_loss_limit = body.max_order_quote, body.daily_loss_limit
    bot.max_consecutive_losses, bot.max_daily_entries = body.max_consecutive_losses, body.max_daily_entries
    db.commit()
    return {"ok": True}


@app.put("/api/bot/mode")
async def set_bot_mode(body: ModeBody, user: User = Depends(current_user), db: Session = Depends(db_session)):
    if body.mode not in {"demo", "sandbox", "production", "pro"}:
        raise HTTPException(400, "Mode must be local demo, exchange sandbox, or production")
    bot = get_bot(db, user.id)
    if bot.running:
        raise HTTPException(409, "Stop the bot before changing modes")
    if db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
            OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"]))):
        raise HTTPException(409, "Reconcile pending live orders before changing modes")
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    selected = "production" if body.mode == "pro" else body.mode
    if selected in {"sandbox", "production"} and (not credential or credential.exchange != bot.exchange):
        raise HTTPException(400, "Connect API credentials for the selected exchange before selecting this mode")
    if selected == "sandbox" and not credential.sandbox:
        raise HTTPException(400, "Connect with the exchange sandbox option enabled before selecting Exchange Sandbox")
    if selected == "production" and credential.sandbox:
        raise HTTPException(400, "Connect production API credentials with sandbox disabled before selecting Live Production")
    if selected == "production":
        require_secure_live_config()
    requested_mode = "live" if selected in {"sandbox", "production"} else "demo"
    if bot.position_side and bot.mode != requested_mode:
        if bot.mode == "demo" and body.close_demo_position:
            price = await demo_mark_price(db, bot)
            settle_demo_position(db, bot, price, "mode change")
        elif bot.mode == "demo":
            raise HTTPException(409, "Confirm closing the Local Demo position at the current market price to switch modes")
        else:
            raise HTTPException(409, "Close the open exchange position before switching environments")
    bot.mode, bot.live_enabled = requested_mode, False
    db.commit()
    return {"ok": True, "mode": selected}


@app.post("/api/exchange/connect")
async def connect(body: ConnectBody, user: User = Depends(current_user), db: Session = Depends(db_session)):
    if body.exchange not in exchange.ALLOWED:
        raise HTTPException(400, "Exchange must be binance or okx")
    bot = get_bot(db, user.id)
    if bot.running:
        raise HTTPException(409, "Stop the robot before changing exchange credentials")
    existing_credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    if bot.position_side and (bot.mode != "demo" or bot.exchange != body.exchange):
        raise HTTPException(409, "Close the open exchange position, or keep the current exchange, before changing credentials")
    if bot.mode == "live" and existing_credential and existing_credential.sandbox != body.sandbox:
        raise HTTPException(409, "Switch to Local Demo before changing between sandbox and production credentials")
    pending_order = db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
        OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"])))
    if pending_order and (body.exchange != pending_order.exchange or not existing_credential
                          or existing_credential.exchange != body.exchange or existing_credential.sandbox != body.sandbox):
        raise HTTPException(409, "Reconnect the same exchange and environment before reconciling the pending order")
    require_secure_live_config()
    # Validate keys without submitting an order. Credentials must have trading access only; disable withdrawals.
    try:
        ex = exchange.client(body.exchange, body.api_key, body.secret, body.password, sandbox=body.sandbox)
        await asyncio.to_thread(exchange.synchronize_clock, ex)
        await asyncio.to_thread(ex.fetch_balance)
    except Exception as exc:
        location_error = exchange.location_restriction_message(body.exchange, exc)
        if location_error:
            raise HTTPException(400, f"Exchange connection failed: {location_error}")
        if body.exchange == "binance" and "-2008" in str(exc):
            if body.sandbox:
                detail = "Binance Spot Testnet rejected this API key. Confirm it was created in the Spot Testnet portal and copy the matching secret."
            else:
                detail = "If this is a Binance Spot Testnet key, enable the Testnet checkbox before connecting; Testnet keys cannot authenticate on production."
            raise HTTPException(400, f"Exchange connection failed: {detail}")
        raise HTTPException(400, f"Exchange connection failed: {str(exc)[:180]}")
    row = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    if not row:
        row = ExchangeCredential(user_id=user.id)
        db.add(row)
    row.exchange, row.api_key_enc, row.secret_enc = body.exchange, encrypt(body.api_key), encrypt(body.secret)
    row.password_enc = encrypt(body.password) if body.password else None
    row.sandbox = body.sandbox
    bot = get_bot(db, user.id)
    bot.exchange = body.exchange
    bot.live_enabled = False
    db.commit()
    return {"ok": True, "environment": "exchange_sandbox" if body.sandbox else "production",
            "message": "Account connected and verified. Select its matching mode; orders still require an explicit start confirmation."}


@app.get("/api/exchange/balance")
async def balance(user: User = Depends(current_user), db: Session = Depends(db_session)):
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    if not credential:
        raise HTTPException(404, "Connect an exchange account first")
    ex = exchange.client(credential.exchange, decrypt(credential.api_key_enc), decrypt(credential.secret_enc), decrypt(credential.password_enc) if credential.password_enc else None, sandbox=credential.sandbox)
    try:
        await asyncio.to_thread(exchange.synchronize_clock, ex)
        response = await asyncio.to_thread(ex.fetch_balance)
    except Exception as exc:
        location_error = exchange.location_restriction_message(credential.exchange, exc)
        if location_error:
            raise HTTPException(502, f"Could not read exchange balance: {location_error}")
        raise HTTPException(502, f"Could not read exchange balance: {str(exc)[:160]}")
    balances = {asset: values.get("free", 0) for asset, values in response.items()
                if isinstance(values, dict) and float(values.get("free") or 0) > 0 and asset not in {"info", "free", "used", "total"}}
    return {"exchange": credential.exchange, "balances": balances}


@app.post("/api/bot/start")
async def start_bot(body: StartBody, user: User = Depends(current_user), db: Session = Depends(db_session)):
    if body.first_side not in {"buy", "sell"}:
        raise HTTPException(400, "Choose buy or sell for the first position")
    bot = get_bot(db, user.id)
    if len(bot.symbol.split("/")) != 2 or bot.symbol.split("/")[1] != "USDT":
        raise HTTPException(400, "Choose a USDT-quoted spot pair before starting")
    if bot.emergency_stopped:
        raise HTTPException(409, "Emergency stop is active. Unlock it before starting the robot.")
    if bot.amount > bot.max_order_quote:
        raise HTTPException(400, "Configured order size exceeds the per-trade exposure limit")
    if bot.running:
        raise HTTPException(409, "Bot is already running")
    unresolved = db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
        OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"])))
    if unresolved:
        raise HTTPException(409, f"Live order {unresolved.client_order_id} needs reconciliation before restarting")
    requested_mode = bot.mode
    if bot.position_side and bot.mode != requested_mode:
        raise HTTPException(409, "A position is still open in the other mode. Resume it there before switching modes.")
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    if requested_mode == "live":
        if not credential or credential.exchange != bot.exchange:
            raise HTTPException(400, "Connect the selected exchange first")
        require_secure_live_config()
        bot.mode, bot.live_enabled = "live", True
    else:
        bot.mode, bot.live_enabled = "demo", False
    try:
        market_client = make_market_data_client(db, bot)
        candles = await asyncio.to_thread(market_client.fetch_ohlcv, bot.symbol, bot.timeframe, None, 100)
        # Ignore a signal already active when Start was pressed; only a later flip can trigger the first order.
        baseline_signal = confirmed_signal(enrich(candles))
    except Exception as exc:
        raise HTTPException(502, f"Cannot start until market data is available: {str(exc)[:160]}")
    if len(candles) < 2 or float(candles[-2][4]) <= 0:
        raise HTTPException(502, "Not enough valid market candles to arm the strategy")
    reference_price = float(candles[-2][4])
    if not bot.position_side and bot.mode == "demo":
        required_demo_funds = bot.amount * (1 + settings.estimated_fee_rate)
        if required_demo_funds > bot.demo_balance:
            raise HTTPException(400, f"Demo balance is ${bot.demo_balance:.2f}; the configured order plus estimated entry fee needs ${required_demo_funds:.2f}")
    if not bot.position_side and bot.mode == "live":
        try:
            live_ex = exchange.client(credential.exchange, decrypt(credential.api_key_enc), decrypt(credential.secret_enc), decrypt(credential.password_enc) if credential.password_enc else None, sandbox=credential.sandbox)
            await asyncio.to_thread(exchange.synchronize_clock, live_ex)
            live_balances = await asyncio.to_thread(live_ex.fetch_balance)
            base_asset, quote_asset = bot.symbol.split("/", 1)
            asset = quote_asset if body.first_side == "buy" else base_asset
            free = (live_balances.get(asset) or {}).get("free")
            if free is None:
                free = (live_balances.get("free") or {}).get(asset, 0)
            required = bot.amount * (1 + settings.estimated_fee_rate) if body.first_side == "buy" else (bot.amount / reference_price) * (1 + settings.estimated_fee_rate)
            if float(free or 0) < required:
                raise HTTPException(400, f"Insufficient free {asset} balance for the selected first {body.first_side.upper()} order")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, f"Could not verify funds for the first Pro order: {str(exc)[:160]}")
    if not bot.position_side:
        bot.requested_side = body.first_side
    bot.last_signal, bot.last_error, bot.running = baseline_signal, None, True
    bot.last_market_candle_time = int(candles[-2][0])
    db.commit()
    return {"ok": True, "mode": bot.mode, "message": f"Bot started. Waiting for the first confirmed {body.first_side.upper()} signal; no order has been placed."}


@app.post("/api/bot/stop")
def stop_bot(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    bot.running = False
    add_notification(db, user.id, "bot", "Robot stopped by user. Any open exchange position remains open.")
    db.commit()
    return {"ok": True}


@app.post("/api/bot/demo-position/close")
async def close_demo_position(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    if bot.running:
        raise HTTPException(409, "Stop the robot before manually closing its Local Demo position")
    if bot.mode != "demo" or not bot.position_side:
        raise HTTPException(409, "There is no open Local Demo position to close")
    price = await demo_mark_price(db, bot)
    result = settle_demo_position(db, bot, price, "manual close")
    db.commit()
    return {"ok": True, **result}


@app.post("/api/orders/reconcile")
async def reconcile_orders(user: User = Depends(current_user), db: Session = Depends(db_session)):
    attempts = db.scalars(select(OrderAttempt).where(OrderAttempt.user_id == user.id,
        OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"]))
        .order_by(OrderAttempt.created_at)).all()
    if not attempts:
        return {"ok": True, "items": []}
    credential = db.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user.id))
    if not credential:
        raise HTTPException(400, "Reconnect your exchange account before reconciling orders")
    live_ex = exchange.client(credential.exchange, decrypt(credential.api_key_enc), decrypt(credential.secret_enc),
        decrypt(credential.password_enc) if credential.password_enc else None, sandbox=credential.sandbox)
    await asyncio.to_thread(exchange.synchronize_clock, live_ex)
    results = []
    for attempt in attempts:
        try:
            if credential.exchange != attempt.exchange:
                results.append({"client_order_id": attempt.client_order_id, "status": "pending", "error": f"Reconnect {attempt.exchange} to reconcile this order"})
                continue
            order = await asyncio.to_thread(exchange.fetch_order_by_client_id, live_ex, attempt.exchange, attempt.symbol, attempt.client_order_id)
            status = str((order or {}).get("status") or "").lower()
            filled = float((order or {}).get("filled") or 0)
            remaining = (order or {}).get("remaining")
            if status in {"open", "new", "pending"} or (remaining is not None and float(remaining or 0) > 0):
                attempt.status, attempt.error = "unknown", "Order remains open or partially filled; reconcile again after it becomes terminal."
                results.append({"client_order_id": attempt.client_order_id, "status": "pending"})
                continue
            if status not in {"closed", "canceled", "cancelled", "expired", "rejected"}:
                attempt.status, attempt.error = "unknown", f"Exchange returned non-terminal status: {status or 'unknown'}"
                results.append({"client_order_id": attempt.client_order_id, "status": "pending"})
                continue
            if filled <= 0:
                attempt.status, attempt.error = "canceled", status
                bot = db.get(Bot, attempt.bot_id)
                bot.running, bot.live_enabled = False, False
                bot.last_signal = attempt.side
                add_notification(db, user.id, "order", f"Order {attempt.client_order_id} was {status} without a fill; it will not be retried automatically.")
                results.append({"client_order_id": attempt.client_order_id, "status": status})
                continue
            average = float((order or {}).get("average") or (order or {}).get("price") or 0)
            bot = db.get(Bot, attempt.bot_id)
            if average <= 0 or filled > attempt.requested_base + max(1e-12, attempt.requested_base * 1e-8):
                attempt.status, attempt.error = "unknown", "Fill quantity or average price requires manual review."
                results.append({"client_order_id": attempt.client_order_id, "status": "pending"})
                continue
            fee = exchange.quote_fee_from_order(order or {}, attempt.symbol.split("/")[1], attempt.symbol.split("/")[0], average, settings.estimated_fee_rate)
            order_id = str((order or {}).get("id") or "") or None
            quote_amount = float((order or {}).get("cost") or filled * average)
            environment = attempt.environment if attempt.environment in {"exchange_sandbox", "production"} else ("exchange_sandbox" if credential.sandbox else "production")
            if attempt.action == "entry":
                if bot.position_side:
                    attempt.status, attempt.error = "unknown", "Position state conflicts with recovered entry; manual review required."
                    results.append({"client_order_id": attempt.client_order_id, "status": "pending"})
                    continue
                db.add(Trade(user_id=user.id, exchange=credential.exchange, symbol=attempt.symbol, side=attempt.side,
                    timeframe=attempt.timeframe, environment=environment, base_quantity=filled,
                    price=average, amount=quote_amount, pnl=0, fee=fee, event_type="entry", demo=False, exchange_order_id=order_id))
                bot.position_side, bot.position_entry, bot.position_quantity = attempt.side, average, filled
                bot.position_quote_amount, bot.position_entry_fee = quote_amount, fee
            else:
                if not bot.position_side or not bot.position_quantity or filled > bot.position_quantity + max(1e-12, bot.position_quantity * 1e-8):
                    attempt.status, attempt.error = "unknown", "Recovered exit does not match the stored position; manual review required."
                    results.append({"client_order_id": attempt.client_order_id, "status": "pending"})
                    continue
                previous_quantity = bot.position_quantity
                allocated_entry_fee = bot.position_entry_fee * filled / previous_quantity
                gross = (average - bot.position_entry) * filled * (1 if bot.position_side == "buy" else -1)
                pnl = gross - allocated_entry_fee - fee
                db.add(Trade(user_id=user.id, exchange=credential.exchange, symbol=attempt.symbol, side=attempt.side,
                    timeframe=attempt.timeframe, environment=environment, base_quantity=filled,
                    price=average, amount=quote_amount, pnl=pnl, fee=fee, event_type="exit", demo=False, exchange_order_id=order_id))
                remaining_quantity = max(0.0, previous_quantity - filled)
                if remaining_quantity > max(1e-12, previous_quantity * 1e-8):
                    bot.position_quantity = remaining_quantity
                    bot.position_quote_amount = remaining_quantity * bot.position_entry
                    bot.position_entry_fee -= allocated_entry_fee
                else:
                    bot.position_side, bot.position_entry, bot.position_entry_fee = None, None, 0.0
                    bot.position_quantity, bot.position_quote_amount = None, None
                    bot.requested_side = "buy" if attempt.side == "sell" else "sell"
            bot.last_signal, bot.last_error, bot.running, bot.live_enabled = attempt.side, None, False, False
            attempt.exchange_order_id, attempt.filled, attempt.average = order_id, filled, average
            attempt.quote_amount, attempt.fee_quote = quote_amount, fee
            attempt.status = "partial_applied" if filled + max(1e-12, attempt.requested_base * 1e-8) < attempt.requested_base else "applied"
            attempt.error = None
            add_notification(db, user.id, "order", f"Reconciled {attempt.action} order {attempt.client_order_id}: {filled:.8g} filled at {average:.8g}.")
            results.append({"client_order_id": attempt.client_order_id, "status": attempt.status, "filled": filled, "average": average})
        except Exception as exc:
            attempt.status, attempt.error = "unknown", str(exc)[:1000]
            results.append({"client_order_id": attempt.client_order_id, "status": "pending", "error": str(exc)[:180]})
    db.commit()
    return {"ok": True, "items": results}


@app.post("/api/bot/emergency-stop")
def emergency_stop(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    bot.running, bot.live_enabled, bot.emergency_stopped = False, False, True
    bot.last_error = "Emergency stop is active. Any existing exchange position remains open."
    add_notification(db, user.id, "risk", bot.last_error)
    db.commit()
    return {"ok": True, "position_open": bool(bot.position_side)}


@app.post("/api/bot/emergency-reset")
def emergency_reset(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    if bot.running:
        raise HTTPException(409, "Stop the robot before resetting the emergency lock")
    if db.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id,
            OrderAttempt.status.in_(["submitting", "unknown", "filled", "partial"]))):
        raise HTTPException(409, "Reconcile pending live orders before resetting the emergency lock")
    bot.emergency_stopped, bot.last_error = False, None
    db.commit()
    return {"ok": True}


@app.get("/api/market")
async def market(user: User = Depends(current_user), db: Session = Depends(db_session)):
    bot = get_bot(db, user.id)
    try:
        ex = make_market_data_client(db, bot)
        candles = await asyncio.to_thread(ex.fetch_ohlcv, bot.symbol, bot.timeframe, None, 150)
    except Exception as exc:
        location_error = exchange.location_restriction_message(bot.exchange, exc)
        if location_error:
            raise HTTPException(502, f"Market data unavailable: {location_error}")
        raise HTTPException(502, f"Market data unavailable: {str(exc)[:160]}")
    rows = enrich(candles)
    try:
        ticker = await asyncio.to_thread(ex.fetch_ticker, bot.symbol)
        mark_price = float((ticker or {}).get("last") or rows[-1]["close"])
    except Exception:
        mark_price = float(rows[-1]["close"]) if rows else None
    orders = db.scalars(select(Trade).where(Trade.user_id == user.id, Trade.symbol == bot.symbol).order_by(Trade.created_at.desc()).limit(150)).all()
    return {"symbol": bot.symbol, "timeframe": bot.timeframe, "candles": rows, "signal": confirmed_signal(rows),
            "mark_price": mark_price, "estimated_fee_rate": settings.estimated_fee_rate,
            "orders": [{"time": int(as_utc(t.created_at).timestamp() * 1000), "side": t.side, "demo": t.demo} for t in orders]}


@app.post("/api/backtest")
async def backtest(body: BacktestBody, user: User = Depends(current_user), db: Session = Depends(db_session)):
    if body.first_side not in {"buy", "sell"}:
        raise HTTPException(400, "Choose buy or sell for the first backtest position")
    bot = get_bot(db, user.id)
    if bot.amount > bot.max_order_quote:
        raise HTTPException(400, "Configured order size exceeds the per-trade exposure limit")
    try:
        market_client = make_market_data_client(db, bot)
        candles = await asyncio.to_thread(market_client.fetch_ohlcv, bot.symbol, bot.timeframe, None, 1000)
        result = run_backtest(enrich(candles), body.first_side, body.initial_balance, bot.amount,
                              settings.estimated_fee_rate, body.slippage_bps)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        location_error = exchange.location_restriction_message(bot.exchange, exc)
        if location_error:
            raise HTTPException(502, f"Backtest data unavailable: {location_error}")
        raise HTTPException(502, f"Backtest data unavailable: {str(exc)[:160]}")
    return {"symbol": bot.symbol, "timeframe": bot.timeframe, "order_quote": bot.amount, **result}


@app.get("/api/markets")
async def search_markets(q: str = "", exchange_name: str = "binance", user: User = Depends(current_user), db: Session = Depends(db_session)):
    if exchange_name not in exchange.ALLOWED:
        raise HTTPException(400, "Exchange must be binance or okx")
    if len(q.strip()) < 1:
        return {"markets": []}
    try:
        bot = get_bot(db, user.id)
        sandbox = market_data_sandbox_enabled(db, bot, exchange_name)
        cache_key = (exchange_name, sandbox)
        cached = _market_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 300:
            markets = cached[1]
        else:
            ex = exchange.client(exchange_name, sandbox=sandbox)
            markets = await asyncio.to_thread(ex.load_markets)
            _market_cache[cache_key] = (time.monotonic(), markets)
    except Exception as exc:
        location_error = exchange.location_restriction_message(exchange_name, exc)
        if location_error:
            raise HTTPException(502, f"Could not search markets: {location_error}")
        raise HTTPException(502, f"Could not search markets: {str(exc)[:160]}")
    query = q.strip().upper().replace("-", "/")
    matched = [symbol for symbol, details in markets.items()
               if details.get("spot") and details.get("active", True) and details.get("quote") == "USDT"
               and (query in symbol.upper() or query in str(details.get("base", "")).upper())]
    return {"markets": matched[:40]}
