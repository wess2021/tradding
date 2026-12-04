import pytest

from app.backtest import run_backtest


def test_backtest_executes_after_confirmed_signal_with_fee_aware_pnl():
    candles = [
        {"time": i, "open": 100.0, "close": 100.0, "marker": None}
        for i in range(7)
    ]
    candles[1]["marker"] = "buy"
    candles[3]["marker"] = "sell"
    candles[5]["marker"] = "buy"
    candles[4]["open"] = 110.0
    candles[4]["close"] = 110.0

    result = run_backtest(candles, "buy", 100, 25, .001, 0)

    assert result["trades"] == 1
    assert result["completed_trades"][0]["entry_time"] == 2
    assert result["completed_trades"][0]["exit_time"] == 4
    assert result["completed_trades"][0]["pnl"] == pytest.approx(2.4475)
    assert result["ending_balance"] == pytest.approx(102.4225)  # includes the fee charged on the still-open final entry
    assert result["unclosed_position"] is True


def test_backtest_waits_for_selected_initial_side():
    candles = [{"time": i, "open": 100.0, "close": 100.0, "marker": None} for i in range(6)]
    candles[1]["marker"] = "sell"
    candles[3]["marker"] = "buy"
    result = run_backtest(candles, "buy", 100, 25, .001, 5)
    assert result["completed_trades"] == []
    assert result["unclosed_position"] is True


def test_backtest_rejects_exposure_above_starting_capital():
    with pytest.raises(ValueError, match="cannot exceed starting backtest capital"):
        run_backtest([], "buy", 10, 11, .001, 5)
