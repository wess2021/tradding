from __future__ import annotations


def run_backtest(candles: list[dict], first_side: str, initial_balance: float,
                 order_quote: float, fee_rate: float, slippage_bps: float) -> dict:
    """Simulate confirmed candle signals at the following candle open to avoid look-ahead."""
    if first_side not in {"buy", "sell"}:
        raise ValueError("first_side must be buy or sell")
    if initial_balance <= 0 or order_quote <= 0 or fee_rate < 0 or slippage_bps < 0 or slippage_bps >= 10000:
        raise ValueError("Backtest capital, order size, fee, or slippage is invalid")
    if order_quote * (1 + fee_rate) > initial_balance:
        raise ValueError("Order size plus the estimated entry fee cannot exceed starting backtest capital")

    balance = initial_balance
    position: dict | None = None
    last_signal = None
    completed = []
    equity_curve = [initial_balance]
    slip = slippage_bps / 10000

    for index, candle in enumerate(candles[:-1]):
        signal = candle.get("marker")
        if signal in {"buy", "sell"} and signal != last_signal:
            fill_bar = candles[index + 1]
            if fill_bar.get("open") and fill_bar["open"] > 0:
                if position is None and signal == first_side:
                    entry_price = fill_bar["open"] * (1 + slip if signal == "buy" else 1 - slip)
                    quantity = order_quote / entry_price
                    entry_fee = order_quote * fee_rate
                    balance -= entry_fee
                    position = {"side": signal, "entry_price": entry_price, "quantity": quantity,
                                "quote": order_quote, "entry_fee": entry_fee, "entry_time": fill_bar["time"]}
                elif position is not None and signal != position["side"]:
                    exit_price = fill_bar["open"] * (1 + slip if signal == "buy" else 1 - slip)
                    exit_quote = position["quantity"] * exit_price
                    gross = (exit_price - position["entry_price"]) * position["quantity"] * (1 if position["side"] == "buy" else -1)
                    exit_fee = exit_quote * fee_rate
                    net = gross - position["entry_fee"] - exit_fee
                    balance += gross - exit_fee
                    completed.append({"side": position["side"], "entry_time": position["entry_time"],
                        "exit_time": fill_bar["time"], "entry_price": position["entry_price"],
                        "exit_price": exit_price, "quote_size": position["quote"],
                        "fees": position["entry_fee"] + exit_fee, "pnl": net})
                    position = None
            last_signal = signal

        mark_bar = candles[index + 1] if signal in {"buy", "sell"} else candle
        mark = mark_bar.get("close")
        if position and mark and mark > 0:
            unrealized = (mark - position["entry_price"]) * position["quantity"] * (1 if position["side"] == "buy" else -1)
            mark_equity = balance + unrealized - position["quantity"] * mark * fee_rate
        else:
            mark_equity = balance
        equity_curve.append(mark_equity)

    peak = initial_balance
    max_drawdown = 0.0
    for equity in equity_curve:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
    wins = sum(1 for trade in completed if trade["pnl"] > 0)
    losses = sum(1 for trade in completed if trade["pnl"] < 0)
    gains = sum(trade["pnl"] for trade in completed if trade["pnl"] > 0)
    loss_sum = abs(sum(trade["pnl"] for trade in completed if trade["pnl"] < 0))
    return {"initial_balance": initial_balance, "ending_balance": balance,
        "realized_pnl": balance - initial_balance, "return_pct": (balance / initial_balance - 1) * 100,
        "max_drawdown_pct": max_drawdown * 100, "trades": len(completed), "wins": wins,
        "losses": losses, "win_rate_pct": wins / len(completed) * 100 if completed else 0.0,
        "profit_factor": gains / loss_sum if loss_sum else (None if gains == 0 else "inf"),
        "unclosed_position": position is not None, "completed_trades": completed,
        "fee_rate": fee_rate, "slippage_bps": slippage_bps}
