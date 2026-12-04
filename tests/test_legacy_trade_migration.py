from sqlalchemy import create_engine, text
import pytest

from app import db


def test_old_quote_amount_pnl_is_repaired_and_wallet_reconciled():
    old_engine = db.engine
    test_engine = create_engine("sqlite://")
    db.engine = test_engine
    try:
        with test_engine.begin() as connection:
            connection.execute(text("CREATE TABLE bots (id INTEGER PRIMARY KEY, user_id INTEGER, demo_initial_balance FLOAT DEFAULT 100, running BOOLEAN DEFAULT 0, position_side VARCHAR(5), position_entry FLOAT, last_market_candle_time INTEGER NULL)"))
            connection.execute(text("CREATE TABLE trades (id INTEGER PRIMARY KEY, user_id INTEGER, exchange VARCHAR(20), symbol VARCHAR(30), side VARCHAR(5), price FLOAT, amount FLOAT, pnl FLOAT, demo BOOLEAN, created_at DATETIME)"))
            connection.execute(text("INSERT INTO bots (id,user_id,demo_initial_balance,last_market_candle_time) VALUES (1,1,100,2147483647)"))
            connection.execute(text("INSERT INTO trades VALUES (1,1,'binance','SOL/USDT','sell',73.49,25,0,1,'2026-12-01 16:00:00')"))
            connection.execute(text("INSERT INTO trades VALUES (2,1,'binance','SOL/USDT','buy',73.61,25,-3,1,'2026-12-01 16:00:01')"))
            connection.execute(text("INSERT INTO trades VALUES (3,1,'binance','SOL/USDT','buy',73.61,25,0,1,'2026-12-01 16:00:01')"))

        db.ensure_bot_wallet_columns()
        with test_engine.connect() as connection:
            rows = connection.execute(text("SELECT id,event_type,pnl FROM trades ORDER BY id")).fetchall()
            bot = connection.execute(text("SELECT demo_balance,running,position_side,last_market_candle_time FROM bots WHERE id=1")).fetchone()
        assert [row[1] for row in rows] == ["entry", "exit", "legacy"]
        assert rows[1][2] == pytest.approx(-((73.61 - 73.49) / 73.49) * 25)
        assert bot[0] == pytest.approx(100 + rows[1][2])
        assert bot[1] == 0 and bot[2] is None
        assert bot[3] is None
    finally:
        db.engine = old_engine
