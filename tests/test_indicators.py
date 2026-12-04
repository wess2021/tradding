import pytest

from app.indicators import confirmed_signal


def bars(previous: str, current: str, *, close: float, ema: float, rsi: float):
    values = [{"trend": "buy", "close": 105.0, "ema": 100.0, "rsi": 50.0} for _ in range(51)]
    values[-3]["trend"] = previous
    values[-2].update(trend=current, close=close, ema=ema, rsi=rsi)
    return values


@pytest.mark.parametrize(
    ("previous", "current", "close", "ema", "rsi", "expected"),
    [
        ("sell", "buy", 105, 100, 55, "buy"),
        ("buy", "sell", 95, 100, 45, "sell"),
        ("buy", "buy", 105, 100, 55, None),
        ("sell", "buy", 105, 100, 75, None),
        ("buy", "sell", 95, 100, 20, None),
    ],
)
def test_signal_only_occurs_on_confirmed_completed_candle_flip(previous, current, close, ema, rsi, expected):
    assert confirmed_signal(bars(previous, current, close=close, ema=ema, rsi=rsi)) == expected


def test_signal_waits_for_indicator_history():
    assert confirmed_signal([]) is None
