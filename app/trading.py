def quote_pnl(side: str, entry_price: float, exit_price: float, quote_amount: float) -> float:
    """Return gross P&L for a position funded with quote currency (e.g. USDT)."""
    if side not in {"buy", "sell"}:
        raise ValueError("side must be buy or sell")
    if entry_price <= 0 or exit_price <= 0 or quote_amount <= 0:
        raise ValueError("prices and quote amount must be positive")
    direction = 1 if side == "buy" else -1
    return ((exit_price - entry_price) / entry_price) * quote_amount * direction


def estimated_round_trip_fee(entry_price: float, exit_price: float, quote_amount: float, fee_rate: float) -> tuple[float, float]:
    """Return estimated entry and exit taker fees in quote currency."""
    if min(entry_price, exit_price, quote_amount) <= 0 or not 0 <= fee_rate < 0.1:
        raise ValueError("Prices and order size must be positive; fee rate must be between 0 and 10%")
    return quote_amount * fee_rate, quote_amount * (exit_price / entry_price) * fee_rate


def should_process_signal(signal: str | None, position_side: str | None, requested_side: str | None, last_signal: str | None) -> bool:
    """Only accept a new signal event; while flat, the first event must match the selected side."""
    if signal not in {"buy", "sell"} or signal == last_signal:
        return False
    if position_side is not None:
        return signal != position_side
    return signal == requested_side
