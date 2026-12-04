from datetime import datetime, timezone
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .db import Base


def now_utc():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 191 chars keeps the utf8mb4 unique index within older MySQL's 767-byte limit.
    email: Mapped[str] = mapped_column(String(191), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    session_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    bot: Mapped["Bot"] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")


class Bot(Base):
    __tablename__ = "bots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    mode: Mapped[str] = mapped_column(String(12), default="demo")
    exchange: Mapped[str] = mapped_column(String(20), default="binance")
    symbol: Mapped[str] = mapped_column(String(30), default="SOL/USDT")
    timeframe: Mapped[str] = mapped_column(String(8), default="1h")
    running: Mapped[bool] = mapped_column(Boolean, default=False)
    live_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    position_side: Mapped[str | None] = mapped_column(String(5), nullable=True)
    position_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_quote_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_entry_fee: Mapped[float] = mapped_column(Float, default=0.0)
    amount: Mapped[float] = mapped_column(Float, default=25.0)
    max_order_quote: Mapped[float] = mapped_column(Float, default=100.0)
    daily_loss_limit: Mapped[float] = mapped_column(Float, default=25.0)
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, default=3)
    max_daily_entries: Mapped[int] = mapped_column(Integer, default=20)
    emergency_stopped: Mapped[bool] = mapped_column(Boolean, default=False)
    last_signal: Mapped[str | None] = mapped_column(String(5), nullable=True)
    last_market_candle_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    requested_side: Mapped[str | None] = mapped_column(String(5), nullable=True)
    demo_balance: Mapped[float] = mapped_column(Float, default=100.0)
    demo_initial_balance: Mapped[float] = mapped_column(Float, default=100.0)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    user: Mapped[User] = relationship(back_populates="bot")


class ExchangeCredential(Base):
    __tablename__ = "exchange_credentials"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    exchange: Mapped[str] = mapped_column(String(20))
    sandbox: Mapped[bool] = mapped_column(Boolean, default=False)
    api_key_enc: Mapped[str] = mapped_column(Text)
    secret_enc: Mapped[str] = mapped_column(Text)
    password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)


class Trade(Base):
    __tablename__ = "trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    exchange: Mapped[str] = mapped_column(String(20))
    symbol: Mapped[str] = mapped_column(String(30))
    timeframe: Mapped[str] = mapped_column(String(8), default="1h")
    environment: Mapped[str] = mapped_column(String(16), default="local_demo")
    base_quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    side: Mapped[str] = mapped_column(String(5))
    price: Mapped[float] = mapped_column(Float)
    amount: Mapped[float] = mapped_column(Float)
    pnl: Mapped[float] = mapped_column(Float, default=0)
    event_type: Mapped[str] = mapped_column(String(12), default="entry")
    fee: Mapped[float] = mapped_column(Float, default=0.0)
    demo: Mapped[bool] = mapped_column(Boolean, default=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, index=True)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    message: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OrderAttempt(Base):
    __tablename__ = "order_attempts"
    __table_args__ = (UniqueConstraint("bot_id", "symbol", "timeframe", "signal_time", "action", name="uq_order_attempt_signal"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("bots.id"), index=True)
    exchange: Mapped[str] = mapped_column(String(20))
    environment: Mapped[str] = mapped_column(String(16), default="unknown")
    symbol: Mapped[str] = mapped_column(String(30))
    timeframe: Mapped[str] = mapped_column(String(8))
    signal_time: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(8))
    side: Mapped[str] = mapped_column(String(5))
    client_order_id: Mapped[str] = mapped_column(String(32), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="submitting")
    requested_base: Mapped[float] = mapped_column(Float)
    quote_amount: Mapped[float] = mapped_column(Float)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    filled: Mapped[float] = mapped_column(Float, default=0)
    average: Mapped[float | None] = mapped_column(Float, nullable=True)
    fee_quote: Mapped[float] = mapped_column(Float, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
