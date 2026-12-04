from sqlalchemy import BigInteger, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(settings.database_url, connect_args={"check_same_thread": False} if settings.database_url.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def ensure_bot_wallet_columns() -> None:
    """Add demo wallet/start-state fields to databases created by earlier app versions."""
    inspector = inspect(engine)
    if not inspector.has_table("bots"):
        if inspector.has_table("users"):
            _ensure_user_session_column()
        return
    existing = {column["name"] for column in inspector.get_columns("bots")}
    additions = {
        "requested_side": "VARCHAR(5) NULL",
        "demo_balance": "FLOAT NOT NULL DEFAULT 100",
        "demo_initial_balance": "FLOAT NOT NULL DEFAULT 100",
        "position_entry_fee": "FLOAT NOT NULL DEFAULT 0",
        "position_quantity": "FLOAT NULL",
        "position_quote_amount": "FLOAT NULL",
        "last_error": "VARCHAR(255) NULL",
        "max_order_quote": "FLOAT NOT NULL DEFAULT 100",
        "daily_loss_limit": "FLOAT NOT NULL DEFAULT 25",
        "max_consecutive_losses": "INTEGER NOT NULL DEFAULT 3",
        "max_daily_entries": "INTEGER NOT NULL DEFAULT 20",
        "emergency_stopped": "BOOLEAN NOT NULL DEFAULT 0",
        "last_market_candle_time": "BIGINT NULL",
    }
    had_balance = "demo_balance" in existing
    with engine.begin() as connection:
        for name, declaration in additions.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE bots ADD COLUMN {name} {declaration}"))
        if not had_balance and inspector.has_table("trades"):
            connection.execute(text("""
                UPDATE bots SET demo_balance = 100 + COALESCE(
                    (SELECT SUM(t.pnl) FROM trades t WHERE t.user_id = bots.user_id AND t.demo = 1), 0
                )
            """))
        if "last_market_candle_time" in existing:
            checkpoint_column = next(column for column in inspector.get_columns("bots") if column["name"] == "last_market_candle_time")
            if engine.dialect.name in {"mysql", "mariadb"} and not isinstance(checkpoint_column["type"], BigInteger):
                connection.execute(text("ALTER TABLE bots MODIFY COLUMN last_market_candle_time BIGINT NULL"))
            # Repair values previously saturated by a 32-bit MySQL INTEGER.
            connection.execute(text("UPDATE bots SET last_market_candle_time = NULL WHERE last_market_candle_time IS NOT NULL AND last_market_candle_time < 100000000000"))

    migrate_legacy_trades()
    _ensure_user_session_column()
    trade_columns = {column["name"] for column in inspect(engine).get_columns("trades")} if inspect(engine).has_table("trades") else set()
    if inspect(engine).has_table("trades") and ({"exchange_order_id", "timeframe", "environment", "base_quantity"} - trade_columns):
        with engine.begin() as connection:
            if "exchange_order_id" not in trade_columns:
                connection.execute(text("ALTER TABLE trades ADD COLUMN exchange_order_id VARCHAR(64) NULL"))
            if "timeframe" not in trade_columns:
                connection.execute(text("ALTER TABLE trades ADD COLUMN timeframe VARCHAR(8) NOT NULL DEFAULT 'unknown'"))
            if "environment" not in trade_columns:
                connection.execute(text("ALTER TABLE trades ADD COLUMN environment VARCHAR(16) NOT NULL DEFAULT 'unknown'"))
                connection.execute(text("UPDATE trades SET environment = CASE WHEN demo = 1 THEN 'local_demo' ELSE 'unknown' END"))
            if "base_quantity" not in trade_columns:
                connection.execute(text("ALTER TABLE trades ADD COLUMN base_quantity FLOAT NULL"))
    credential_inspector = inspect(engine)
    if credential_inspector.has_table("exchange_credentials"):
        credential_columns = {column["name"] for column in credential_inspector.get_columns("exchange_credentials")}
        if "sandbox" not in credential_columns:
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE exchange_credentials ADD COLUMN sandbox BOOLEAN NOT NULL DEFAULT 0"))
    attempt_inspector = inspect(engine)
    if attempt_inspector.has_table("order_attempts"):
        attempt_columns = {column["name"] for column in attempt_inspector.get_columns("order_attempts")}
        if {"exchange", "environment"} - attempt_columns:
            with engine.begin() as connection:
                if "exchange" not in attempt_columns:
                    connection.execute(text("ALTER TABLE order_attempts ADD COLUMN exchange VARCHAR(20) NOT NULL DEFAULT 'binance'"))
                if "environment" not in attempt_columns:
                    connection.execute(text("ALTER TABLE order_attempts ADD COLUMN environment VARCHAR(16) NOT NULL DEFAULT 'unknown'"))


def _ensure_user_session_column() -> None:
    inspector = inspect(engine)
    if not inspector.has_table("users"):
        return
    columns = {column["name"] for column in inspector.get_columns("users")}
    if "session_version" not in columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0"))


def migrate_legacy_trades() -> None:
    """Tag old order rows, reconstruct completed paper positions and repair quote-sized P&L."""
    inspector = inspect(engine)
    if not inspector.has_table("trades"):
        return
    columns = {column["name"] for column in inspector.get_columns("trades")}
    needs_migration = "event_type" not in columns
    with engine.begin() as connection:
        if "event_type" not in columns:
            connection.execute(text("ALTER TABLE trades ADD COLUMN event_type VARCHAR(12) NOT NULL DEFAULT 'legacy'"))
        if "fee" not in columns:
            connection.execute(text("ALTER TABLE trades ADD COLUMN fee FLOAT NOT NULL DEFAULT 0"))

        # The previous UI sized trades in quote currency, but its P&L formula treated that
        # value as base-coin quantity. Pair old alternating rows and recompute percentage P&L.
        if needs_migration:
            rows = connection.execute(text("""
                SELECT id, user_id, exchange, symbol, side, price, amount, pnl, demo, event_type
                FROM trades ORDER BY user_id, demo, exchange, symbol, created_at, id
            """)).mappings().all()
            positions: dict[tuple, tuple[str, float, int]] = {}
            for row in rows:
                key = (row["user_id"], bool(row["demo"]), row["exchange"], row["symbol"])
                current = positions.get(key)
                if row["event_type"] == "entry":
                    positions[key] = (row["side"], float(row["price"]), int(row["id"]))
                elif row["event_type"] == "exit":
                    positions.pop(key, None)
                elif current and row["side"] != current[0] and current[1] > 0:
                    direction = 1 if current[0] == "buy" else -1
                    corrected = ((float(row["price"]) - current[1]) / current[1]) * float(row["amount"]) * direction
                    connection.execute(text("UPDATE trades SET event_type='exit', pnl=:pnl WHERE id=:id"), {"pnl": corrected, "id": row["id"]})
                    positions.pop(key, None)
                elif current is None and float(row["pnl"] or 0) == 0:
                    connection.execute(text("UPDATE trades SET event_type='entry', pnl=0 WHERE id=:id"), {"id": row["id"]})
                    positions[key] = (row["side"], float(row["price"]), int(row["id"]))

            # Old bots could leave an entry open with no reliable position ledger. Preserve its
            # order as legacy history, then require an explicit fresh start under the new rules.
            for _, _, entry_id in positions.values():
                connection.execute(text("UPDATE trades SET event_type='legacy' WHERE id=:id"), {"id": entry_id})

            if needs_migration:
                connection.execute(text("""
                    UPDATE bots SET demo_balance = demo_initial_balance + COALESCE(
                        (SELECT SUM(t.pnl) FROM trades t WHERE t.user_id=bots.user_id AND t.demo=1 AND t.event_type='exit'), 0
                    ) - COALESCE(position_entry_fee, 0)
                """))
                # Force the operator to explicitly resume bots after switching from legacy order logic.
                connection.execute(text("UPDATE bots SET running=0, position_side=NULL, position_entry=NULL, position_quantity=NULL, requested_side=NULL, position_entry_fee=0"))
