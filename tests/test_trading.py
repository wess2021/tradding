import pytest

from app.trading import estimated_round_trip_fee, quote_pnl, should_process_signal


@pytest.mark.parametrize(
    ("side", "entry", "exit", "expected"),
    [("buy", 100, 120, 5), ("buy", 100, 80, -5), ("sell", 100, 80, 5), ("sell", 100, 120, -5)],
)
def test_quote_sized_pnl(side, entry, exit, expected):
    assert quote_pnl(side, entry, exit, 25) == pytest.approx(expected)


def test_reject_invalid_pnl_inputs():
    with pytest.raises(ValueError):
        quote_pnl("buy", 0, 100, 25)


def test_round_trip_fees_use_entry_and_exit_notional():
    entry_fee, exit_fee = estimated_round_trip_fee(100, 120, 25, 0.001)
    assert entry_fee == pytest.approx(0.025)
    assert exit_fee == pytest.approx(0.03)


def test_demo_wallet_matches_net_pnl_after_entry_fee_and_exit():
    entry_fee, exit_fee = estimated_round_trip_fee(100, 80, 25, 0.001)
    wallet = 100 - entry_fee
    gross = quote_pnl("buy", 100, 80, 25)
    net_pnl = gross - entry_fee - exit_fee
    wallet += gross - exit_fee
    assert wallet == pytest.approx(100 + net_pnl)


def test_first_trade_waits_for_new_matching_signal():
    assert not should_process_signal("buy", None, "buy", "buy")  # already present when Start was pressed
    assert not should_process_signal("sell", None, "buy", "buy")  # wrong first side
    assert should_process_signal("buy", None, "buy", "sell")  # new first matching event
    assert should_process_signal("sell", "buy", "buy", "buy")  # opposite event closes the open buy
    assert not should_process_signal("buy", "buy", "buy", "sell")  # do not close a long on a buy signal
