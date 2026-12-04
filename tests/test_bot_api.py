from fastapi.testclient import TestClient
import asyncio
import time
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import sessionmaker

from app import main
from app.db import Base
from app.models import Bot, ExchangeCredential, Notification, OrderAttempt, Trade, User


class FakeMarketClient:
    def __init__(self):
        self.orders = []
        self.market_requests = []

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self.market_requests.append((symbol, timeframe, limit))
        return [[i * 60_000, 100, 102, 98, 100, 10] for i in range(100)]

    def create_market_order(self, *args, **kwargs):
        self.orders.append((args, kwargs))


def test_start_only_arms_bot_and_waits_for_fresh_signal(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="signal-test@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="demo", symbol="SOL/USDT", timeframe="1h", amount=25)
        session.add(bot)
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    test_user = User(id=user_id, email="signal-test@example.com", password_hash="unused")
    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: test_user
    fake_client = FakeMarketClient()
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: fake_client)
    try:
        client = TestClient(main.app)
        response = client.post("/api/bot/start", json={"first_side": "buy"})
        assert response.status_code == 200
        assert "no order has been placed" in response.json()["message"]
        assert fake_client.orders == []
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            trades = session.scalars(select(Trade).where(Trade.user_id == user_id)).all()
            assert bot.running is True
            assert bot.position_side is None
            assert bot.requested_side == "buy"
            assert bot.last_market_candle_time == 98 * 60_000
            assert trades == []
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_start_resumes_an_existing_local_demo_position_without_connecting_credentials(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="resume-demo@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", symbol="BTC/USDT", timeframe="1m",
                        position_side="buy", position_entry=100, position_quantity=0.1,
                        position_quote_amount=10, demo_balance=95))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(
        id=user_id, email="resume-demo@example.com", password_hash="unused")
    market_client = FakeMarketClient()
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: market_client)
    try:
        response = TestClient(main.app).post("/api/bot/start", json={"first_side": "buy"})
        assert response.status_code == 200
        assert "no order has been placed" in response.json()["message"]
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            assert bot.running is True
            assert bot.position_side == "buy"
            assert bot.demo_balance == 95
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_connect_same_exchange_testnet_while_stopped_local_demo_position_is_open(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="demo-connect@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", exchange="binance", position_side="buy",
                        position_entry=100, position_quantity=0.1, position_quote_amount=10))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    class BalanceClient:
        id = "binance"
        clock_synchronized = False

        def load_time_difference(self):
            self.clock_synchronized = True

        def fetch_balance(self):
            assert self.clock_synchronized
            return {"USDT": {"free": 100}}

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(
        id=user_id, email="demo-connect@example.com", password_hash="unused")
    monkeypatch.setattr(main, "require_secure_live_config", lambda: None)
    monkeypatch.setattr(main, "encrypt", lambda value: f"encrypted:{value}")
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: BalanceClient())
    try:
        client = TestClient(main.app)
        connected = client.post("/api/exchange/connect", json={
            "exchange": "binance", "api_key": "testnet-key", "secret": "testnet-secret", "sandbox": True,
        })
        assert connected.status_code == 200
        assert connected.json()["environment"] == "exchange_sandbox"
        different_exchange = client.post("/api/exchange/connect", json={
            "exchange": "okx", "api_key": "another-key", "secret": "another-secret", "sandbox": True,
        })
        assert different_exchange.status_code == 409
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            credential = session.scalar(select(ExchangeCredential).where(ExchangeCredential.user_id == user_id))
            assert bot.position_side == "buy"
            assert bot.mode == "demo"
            assert credential.exchange == "binance"
            assert credential.sandbox is True
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def _demo_position_app_fixture(email):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email=email, password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="demo", exchange="binance", symbol="BTC/USDT", timeframe="1m",
                  running=False, position_side="buy", position_entry=100, position_quantity=0.25,
                  position_quote_amount=25, position_entry_fee=.025, demo_balance=99.975)
        session.add(bot)
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email=email, password_hash="unused")
    return engine, factory, user_id


def test_stopped_demo_position_has_manual_close_action_and_records_realized_pnl(monkeypatch):
    engine, factory, user_id = _demo_position_app_fixture("close-demo@example.com")

    class PriceClient:
        def fetch_ticker(self, _symbol):
            return {"last": 110}

    monkeypatch.setattr(main, "make_market_data_client", lambda _db, _bot: PriceClient())
    try:
        response = TestClient(main.app).post("/api/bot/demo-position/close")
        assert response.status_code == 200
        assert response.json()["realized_pnl"] == pytest.approx(2.4475)
        assert response.json()["demo_balance"] == pytest.approx(102.4475)
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            trade = session.scalar(select(Trade).where(Trade.user_id == user_id, Trade.event_type == "exit"))
            assert bot.position_side is None
            assert trade.environment == "local_demo"
            assert trade.side == "sell"
            assert trade.price == 110
            assert trade.pnl == pytest.approx(2.4475)
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_stopped_demo_position_can_be_settled_when_switching_to_exchange_sandbox(monkeypatch):
    engine, factory, user_id = _demo_position_app_fixture("switch-demo@example.com")
    with factory() as session:
        session.add(ExchangeCredential(user_id=user_id, exchange="binance", sandbox=True,
                                       api_key_enc="encrypted-key", secret_enc="encrypted-secret"))
        session.commit()

    class PriceClient:
        def fetch_ticker(self, _symbol):
            return {"last": 90}

    monkeypatch.setattr(main, "make_market_data_client", lambda _db, _bot: PriceClient())
    try:
        client = TestClient(main.app)
        unconfirmed = client.put("/api/bot/mode", json={"mode": "sandbox"})
        assert unconfirmed.status_code == 409
        switched = client.put("/api/bot/mode", json={"mode": "sandbox", "close_demo_position": True})
        assert switched.status_code == 200
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            trade = session.scalar(select(Trade).where(Trade.user_id == user_id, Trade.event_type == "exit"))
            assert bot.mode == "live"
            assert bot.position_side is None
            assert bot.demo_balance == pytest.approx(97.4525)
            assert trade.environment == "local_demo"
            assert trade.price == 90
            assert trade.pnl == pytest.approx(-2.5475)
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_pro_mode_requires_matching_exchange_credentials():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory() as session:
        user = User(email="pro-test@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", exchange="binance"))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="pro-test@example.com", password_hash="unused")
    try:
        client = TestClient(main.app)
        response = client.put("/api/bot/mode", json={"mode": "pro"})
        assert response.status_code == 400
        assert "Connect API credentials" in response.json()["detail"]
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_saved_pair_and_timeframe_feed_chart_and_bot_start(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="settings-test@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo"))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="settings-test@example.com", password_hash="unused")
    fake_client = FakeMarketClient()
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: fake_client)
    try:
        client = TestClient(main.app)
        response = client.put("/api/bot/settings", json={
            "exchange": "binance", "symbol": "BTC/USDT", "timeframe": "15m", "amount": 40,
        })
        assert response.status_code == 200
        market = client.get("/api/market")
        assert market.status_code == 200
        assert (market.json()["symbol"], market.json()["timeframe"]) == ("BTC/USDT", "15m")
        assert fake_client.market_requests[-1] == ("BTC/USDT", "15m", 150)
        started = client.post("/api/bot/start", json={"first_side": "buy"})
        assert started.status_code == 200
        assert fake_client.market_requests[-1] == ("BTC/USDT", "15m", 100)
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            assert bot.symbol == "BTC/USDT"
            assert bot.timeframe == "15m"
            assert bot.amount == 40
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_exchange_sandbox_bot_uses_testnet_for_public_market_data(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="testnet-market@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance")
        session.add(bot)
        session.add(ExchangeCredential(user_id=user.id, exchange="binance", sandbox=True,
                                       api_key_enc="encrypted-key", secret_enc="encrypted-secret"))
        session.commit()
        bot_id = bot.id

    calls = []
    monkeypatch.setattr(main.exchange, "client", lambda name, sandbox=False: calls.append((name, sandbox)) or object())
    try:
        with factory() as session:
            bot = session.get(Bot, bot_id)
            assert main.market_data_sandbox_enabled(session, bot) is True
            assert main.make_market_data_client(session, bot) is not None
            assert calls == [("binance", True)]
    finally:
        engine.dispose()


def test_start_rejects_demo_order_above_wallet(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="wallet-limit@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", amount=100, demo_balance=100))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="wallet-limit@example.com", password_hash="unused")
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: FakeMarketClient())
    try:
        response = TestClient(main.app).post("/api/bot/start", json={"first_side": "buy"})
        assert response.status_code == 400
        assert "estimated entry fee" in response.json()["detail"]
        with factory() as session:
            bot = session.scalar(select(Bot).where(Bot.user_id == user_id))
            assert bot.running is False
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_emergency_stop_locks_start_until_explicit_reset(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="kill-switch@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo"))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="kill-switch@example.com", password_hash="unused")
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: FakeMarketClient())
    try:
        client = TestClient(main.app)
        assert client.post("/api/bot/emergency-stop").status_code == 200
        assert client.post("/api/bot/start", json={"first_side": "buy"}).status_code == 409
        assert client.post("/api/bot/emergency-reset").status_code == 200
        assert client.post("/api/bot/start", json={"first_side": "buy"}).status_code == 200
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_pro_mode_rejects_development_jwt_secret(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="weak-secret@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", exchange="binance"))
        session.add(ExchangeCredential(user_id=user.id, exchange="binance", api_key_enc="encrypted", secret_enc="encrypted"))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="weak-secret@example.com", password_hash="unused")
    monkeypatch.setattr(main.settings, "jwt_secret", "development-only-change-me")
    try:
        response = TestClient(main.app).put("/api/bot/mode", json={"mode": "pro"})
        assert response.status_code == 503
        assert "unique JWT_SECRET" in response.json()["detail"]
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_html_responses_include_security_headers():
    response = TestClient(main.app).get("/")
    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_production_config_never_exposes_seeded_login(monkeypatch):
    monkeypatch.setattr(main.settings, "app_environment", "production")
    monkeypatch.setattr(main.settings, "bootstrap_enabled", False)
    result = TestClient(main.app).get("/api/app-config").json()
    assert result == {"demo_login_enabled": False, "demo_email": None, "demo_password": None}


def test_production_config_requires_secure_session_and_unique_keys(monkeypatch):
    monkeypatch.setattr(main.settings, "app_environment", "production")
    monkeypatch.setattr(main.settings, "bootstrap_enabled", False)
    monkeypatch.setattr(main.settings, "session_cookie_secure", True)
    monkeypatch.setattr(main.settings, "jwt_secret", "a-unique-production-secret-that-is-long-enough")
    monkeypatch.setattr(main.settings, "credential_encryption_key", Fernet.generate_key().decode())
    main.validate_runtime_config()
    monkeypatch.setattr(main.settings, "session_cookie_secure", False)
    with pytest.raises(RuntimeError, match="SESSION_COOKIE_SECURE"):
        main.validate_runtime_config()


def test_order_submit_failure_is_persisted_as_uncertain_and_stops_bot():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    class TimeoutClient:
        def create_market_order(self, *args):
            raise TimeoutError("response timed out after submission")

    with factory() as session:
        user = User(email="uncertain-order@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance", symbol="BTC/USDT", running=True, live_enabled=True)
        session.add(bot)
        session.commit()
        with pytest.raises(RuntimeError, match="outcome is uncertain"):
            asyncio.run(main.submit_live_order(session, bot, TimeoutClient(), 123456, "entry", "buy", .01, 1000, 100000))
        attempt = session.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot.id))
        assert attempt.status == "unknown"
        assert bot.running is False
        assert bot.live_enabled is False
    engine.dispose()


def test_live_submission_persists_id_before_order_and_refuses_duplicate():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    class FillClient:
        def __init__(self):
            self.calls = 0

        def create_market_order(self, symbol, side, amount, price, params):
            self.calls += 1
            assert params.get("newClientOrderId")
            return {"id": "x1", "status": "closed", "filled": amount, "remaining": 0,
                    "average": 100000, "cost": 1000, "fee": {"cost": .5, "currency": "USDT"}}

    with factory() as session:
        user = User(email="idempotent@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance", symbol="BTC/USDT")
        session.add(bot)
        session.flush()
        client = FillClient()
        order, attempt = asyncio.run(main.submit_live_order(session, bot, client, 987654321, "entry", "buy", .01, 1000, 100000))
        assert attempt.status == "filled"
        assert attempt.fee_quote == pytest.approx(.5)
        with pytest.raises(RuntimeError, match="already has a recorded"):
            asyncio.run(main.submit_live_order(session, bot, client, 987654321, "entry", "buy", .01, 1000, 100000))
        assert client.calls == 1
    engine.dispose()


def test_order_reconcile_endpoint_applies_partial_fill_once(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="reconcile@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance", symbol="BTC/USDT", amount=100, position_side=None)
        session.add(bot)
        session.flush()
        session.add(ExchangeCredential(user_id=user.id, exchange="binance", api_key_enc="key", secret_enc="secret"))
        attempt = OrderAttempt(user_id=user.id, bot_id=bot.id, exchange="binance", symbol="BTC/USDT", timeframe="1h",
            signal_time=123456, action="entry", side="buy", client_order_id="nabc123e", status="unknown", requested_base=.01, quote_amount=100)
        session.add(attempt)
        session.commit()
        user_id, bot_id = user.id, bot.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="reconcile@example.com", password_hash="unused")
    monkeypatch.setattr(main, "decrypt", lambda value: value)
    class ReconcileClient:
        def fetch_order(self, order_id, symbol, params):
            return {"id": "exchange-1", "status": "closed", "filled": .006, "remaining": 0,
                "average": 10000, "cost": 60, "fee": {"cost": .06, "currency": "USDT"}}

    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: ReconcileClient())
    try:
        client = TestClient(main.app)
        response = client.post("/api/orders/reconcile")
        assert response.status_code == 200
        assert response.json()["items"][0]["status"] == "partial_applied"
        with factory() as session:
            bot = session.get(Bot, bot_id)
            trade = session.scalar(select(Trade).where(Trade.user_id == user_id))
            attempt = session.scalar(select(OrderAttempt).where(OrderAttempt.bot_id == bot_id))
            assert bot.position_quantity == pytest.approx(.006)
            assert bot.position_quote_amount == pytest.approx(60)
            assert trade.amount == pytest.approx(60)
            assert trade.fee == pytest.approx(.06)
            assert attempt.status == "partial_applied"
            assert session.scalar(select(func.count(Notification.id)).where(Notification.user_id == user_id)) == 1
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_registration_returns_token_and_starts_with_one_hundred_demo_funds():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides.clear()
    main.app.dependency_overrides[main.db_session] = override_db
    try:
        client = TestClient(main.app)
        response = client.post("/api/auth/register", json={"email": "new@example.com", "password": "valid-password-123"})
        assert response.status_code == 200
        assert "access_token" not in response.json()
        assert "httponly" in response.headers["set-cookie"].lower()
        assert client.get("/api/me").status_code == 200
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/me").status_code == 401
        with factory() as session:
            user = session.scalar(select(User).where(User.email == "new@example.com"))
            bot = session.scalar(select(Bot).where(Bot.user_id == user.id))
            assert bot.mode == "demo"
            assert bot.demo_balance == 100
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_exchange_sandbox_mode_is_distinct_and_history_keeps_market_context():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="sandbox-mode@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", exchange="binance"))
        session.add(ExchangeCredential(user_id=user.id, exchange="binance", api_key_enc="key", secret_enc="secret", sandbox=True))
        session.add(Trade(user_id=user.id, exchange="binance", symbol="SOL/USDT", timeframe="15m",
                          environment="exchange_sandbox", base_quantity=0.16666667, side="buy", price=150, amount=25,
                          event_type="entry", demo=False, exchange_order_id="sandbox-123"))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="sandbox-mode@example.com", password_hash="unused")
    try:
        client = TestClient(main.app)
        changed = client.put("/api/bot/mode", json={"mode": "sandbox"})
        assert changed.status_code == 200
        assert changed.json()["mode"] == "sandbox"
        data = client.get("/api/me").json()
        assert data["bot"]["mode"] == "sandbox"
        order = data["trades"][0]
        assert (order["exchange"], order["symbol"], order["timeframe"]) == ("binance", "SOL/USDT", "15m")
        assert order["environment"] == "exchange_sandbox"
        assert order["exchange_order_id"] == "sandbox-123"
        assert order["base_quantity"] == pytest.approx(0.16666667)
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_exchange_sandbox_mode_rejects_production_credentials():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="wrong-env@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        session.add(Bot(user_id=user.id, mode="demo", exchange="okx"))
        session.add(ExchangeCredential(user_id=user.id, exchange="okx", api_key_enc="key", secret_enc="secret", sandbox=False))
        session.commit()
        user_id = user.id

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="wrong-env@example.com", password_hash="unused")
    try:
        response = TestClient(main.app).put("/api/bot/mode", json={"mode": "sandbox"})
        assert response.status_code == 400
        assert "sandbox option enabled" in response.json()["detail"]
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_notifications_can_page_through_the_full_list():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="notifications-page@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        user_id = user.id
        session.add_all([Notification(user_id=user_id, kind="trade", message=f"Notification {i}") for i in range(35)])
        session.commit()

    def override_db():
        with factory() as session:
            yield session

    main.app.dependency_overrides[main.db_session] = override_db
    main.app.dependency_overrides[main.current_user] = lambda: User(id=user_id, email="notifications-page@example.com", password_hash="unused")
    try:
        client = TestClient(main.app)
        first = client.get("/api/notifications?limit=30").json()
        assert first["unread"] == 35
        assert first["has_more"] is True
        assert len(first["items"]) == 30
        older = client.get(f"/api/notifications?limit=30&before_id={first['items'][-1]['id']}").json()
        assert older["has_more"] is False
        assert len(older["items"]) == 5
    finally:
        main.app.dependency_overrides.clear()
        engine.dispose()


def test_live_bot_retries_temporary_market_network_failure_without_stopping(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="market-retry@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance", running=True, live_enabled=True)
        session.add(bot)
        session.commit()
        bot_id, user_id = bot.id, user.id

    class OfflineMarketClient:
        def fetch_ohlcv(self, *args, **kwargs):
            raise main.ccxt.NetworkError("temporary disconnect")

    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: OfflineMarketClient())

    async def end_after_one_cycle(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.asyncio, "sleep", end_after_one_cycle)
    main._market_fetch_failures.pop(bot_id, None)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.trading_loop())
        with factory() as session:
            bot = session.get(Bot, bot_id)
            assert bot.running is True
            assert bot.live_enabled is True
            assert "retrying automatically" in bot.last_error
            notification = session.scalar(select(Notification).where(Notification.user_id == user_id))
            assert notification is not None
            assert "Market data temporarily unavailable" in notification.message
        assert main._market_fetch_failures[bot_id][0] == 1
    finally:
        main._market_fetch_failures.pop(bot_id, None)
        engine.dispose()


def test_market_gap_pauses_open_live_position_instead_of_using_a_stale_signal(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="market-gap@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="live", exchange="binance", symbol="BTC/USDT", timeframe="1m",
                  running=True, live_enabled=True, position_side="buy", position_entry=100,
                  position_quantity=0.1, position_quote_amount=10, last_market_candle_time=96 * 60_000)
        session.add(bot)
        session.commit()
        bot_id, user_id = bot.id, user.id

    class OnlineMarketClient:
        def fetch_ohlcv(self, *args, **kwargs):
            return [[i * 60_000, 100, 102, 98, 100, 10] for i in range(100)]

    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: OnlineMarketClient())

    async def end_after_one_cycle(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.asyncio, "sleep", end_after_one_cycle)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.trading_loop())
        with factory() as session:
            bot = session.get(Bot, bot_id)
            assert bot.running is False
            assert bot.live_enabled is False
            assert "market-data gap" in bot.last_error
            assert bot.last_market_candle_time == 98 * 60_000
            alerts = session.scalars(select(Notification).where(Notification.user_id == user_id)).all()
            assert any("position was open" in item.message for item in alerts)
    finally:
        engine.dispose()


def test_late_signal_with_no_missing_candle_does_not_pause_open_position(monkeypatch):
    from types import SimpleNamespace

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        user = User(email="late-signal@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="demo", exchange="binance", symbol="BTC/USDT", timeframe="1m",
                  running=True, position_side="buy", position_entry=100, position_quantity=0.1,
                  position_quote_amount=10, last_market_candle_time=97 * 60_000)
        session.add(bot)
        session.commit()
        bot_id, user_id = bot.id, user.id

    class OnlineMarketClient:
        def fetch_ohlcv(self, *args, **kwargs):
            return [[i * 60_000, 100, 102, 98, 100, 10] for i in range(100)]

    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: OnlineMarketClient())
    monkeypatch.setattr(main, "confirmed_signal", lambda _rows: "sell")
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: 101 * 60, monotonic=lambda: 0))
    monkeypatch.setattr(main, "set_system_awake", lambda _required: None)

    async def end_after_one_cycle(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.asyncio, "sleep", end_after_one_cycle)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.trading_loop())
        with factory() as session:
            bot = session.get(Bot, bot_id)
            assert bot.running is True
            assert bot.position_side == "buy"
            assert bot.last_market_candle_time == 98 * 60_000
            assert bot.last_signal == "sell"
            assert bot.last_error is None
            alerts = session.scalars(select(Notification).where(Notification.user_id == user_id)).all()
            assert not any(item.kind == "risk" for item in alerts)
            assert any("late SELL signal was skipped" in item.message for item in alerts)
    finally:
        engine.dispose()


def test_open_buy_position_closes_on_sell_after_intervening_buy_signal(monkeypatch):
    from types import SimpleNamespace

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    base_time = int(time.time() // 60 * 60_000)
    with factory() as session:
        user = User(email="resume-signal@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        bot = Bot(user_id=user.id, mode="demo", exchange="binance", symbol="BTC/USDT", timeframe="1m",
                  running=True, position_side="buy", position_entry=100, position_quantity=0.1,
                  position_quote_amount=10, last_market_candle_time=base_time - 60_000,
                  last_signal="sell")
        session.add(bot)
        session.commit()
        bot_id = bot.id

    class SequentialMarketClient:
        def __init__(self):
            self.calls = 0

        def fetch_ohlcv(self, *args, **kwargs):
            self.calls += 1
            last_open = base_time + self.calls * 60_000
            first_open = last_open - 99 * 60_000
            return [[first_open + i * 60_000, 100, 101, 99, 100, 10] for i in range(100)]

    market_client = SequentialMarketClient()
    signals = iter(["buy", "sell"])
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main.exchange, "client", lambda *args, **kwargs: market_client)
    monkeypatch.setattr(main, "confirmed_signal", lambda _rows: next(signals))
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: (base_time + 60_000) / 1000, monotonic=lambda: 0))
    monkeypatch.setattr(main, "set_system_awake", lambda _required: None)
    main._market_fetch_failures.pop(bot_id, None)
    sleeps = 0

    async def cancel_after_two_cycles(_seconds):
        nonlocal sleeps
        if sleeps:
            raise asyncio.CancelledError()
        sleeps += 1

    monkeypatch.setattr(main.asyncio, "sleep", cancel_after_two_cycles)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.trading_loop())
        with factory() as session:
            bot = session.get(Bot, bot_id)
            exits = session.scalars(select(Trade).where(Trade.user_id == bot.user_id, Trade.event_type == "exit")).all()
            assert bot.position_side is None
            assert len(exits) == 1
            assert exits[0].side == "sell"
    finally:
        main._market_fetch_failures.pop(bot_id, None)
        engine.dispose()
