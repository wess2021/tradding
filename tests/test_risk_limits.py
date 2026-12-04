from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.main import risk_limit_reason
from app.models import Bot, Trade, User


def make_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def test_daily_realized_loss_trips_configured_limit():
    engine, factory = make_session()
    with factory() as db:
        user = User(email="risk-loss@example.com", password_hash="unused")
        db.add(user)
        db.flush()
        bot = Bot(user_id=user.id, exchange="binance", symbol="SOL/USDT", mode="demo", daily_loss_limit=5)
        db.add(bot)
        db.flush()
        db.add(Trade(user_id=user.id, exchange="binance", symbol="SOL/USDT", side="sell", price=90,
            amount=25, pnl=-5, event_type="exit", demo=True, created_at=datetime.now(timezone.utc)))
        db.flush()
        assert "Daily loss limit" in risk_limit_reason(db, bot)
    engine.dispose()


def test_consecutive_loss_and_daily_entry_caps_are_enforced():
    engine, factory = make_session()
    with factory() as db:
        user = User(email="risk-streak@example.com", password_hash="unused")
        db.add(user)
        db.flush()
        bot = Bot(user_id=user.id, exchange="binance", symbol="SOL/USDT", mode="demo",
                  max_consecutive_losses=2, max_daily_entries=10)
        db.add(bot)
        db.flush()
        for pnl in (-1, -2):
            db.add(Trade(user_id=user.id, exchange="binance", symbol="SOL/USDT", side="sell", price=90,
                amount=25, pnl=pnl, event_type="exit", demo=True, created_at=datetime.now(timezone.utc)))
        db.flush()
        assert "consecutive losing" in risk_limit_reason(db, bot)
        bot.max_consecutive_losses = 10
        bot.max_daily_entries = 1
        db.add(Trade(user_id=user.id, exchange="binance", symbol="SOL/USDT", side="buy", price=100,
            amount=25, pnl=0, event_type="entry", demo=True, created_at=datetime.now(timezone.utc)))
        db.flush()
        assert "Daily entry limit" in risk_limit_reason(db, bot)
    engine.dispose()
