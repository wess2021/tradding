import pandas as pd


def enrich(candles: list[list[float]], period: int = 10, multiplier: float = 3.0) -> list[dict]:
    """Candles use ccxt [timestamp, open, high, low, close, volume]."""
    if not candles:
        return []
    df = pd.DataFrame(candles, columns=["time", "open", "high", "low", "close", "volume"])
    prev = df.close.shift(1)
    tr = pd.concat([df.high - df.low, (df.high - prev).abs(), (df.low - prev).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    mid = (df.high + df.low) / 2
    upper, lower = mid + multiplier * atr, mid - multiplier * atr
    st = pd.Series(index=df.index, dtype=float)
    direction = pd.Series(index=df.index, dtype=int)
    for i in range(len(df)):
        if i == 0 or pd.isna(atr.iloc[i]):
            direction.iloc[i] = 1
            st.iloc[i] = lower.iloc[i]
            continue
        upper.iloc[i] = min(upper.iloc[i], upper.iloc[i - 1]) if df.close.iloc[i - 1] <= upper.iloc[i - 1] else upper.iloc[i]
        lower.iloc[i] = max(lower.iloc[i], lower.iloc[i - 1]) if df.close.iloc[i - 1] >= lower.iloc[i - 1] else lower.iloc[i]
        if direction.iloc[i - 1] == -1:
            direction.iloc[i] = 1 if df.close.iloc[i] > upper.iloc[i] else -1
        else:
            direction.iloc[i] = -1 if df.close.iloc[i] < lower.iloc[i] else 1
        st.iloc[i] = lower.iloc[i] if direction.iloc[i] == 1 else upper.iloc[i]
    delta = df.close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, float("nan")))
    ema = df.close.ewm(span=50, adjust=False).mean()
    result = []
    for i, row in df.iterrows():
        trend_name = "buy" if direction.iloc[i] == 1 else "sell"
        result.append({"time": int(row.time), "open": float(row.open), "high": float(row.high), "low": float(row.low), "close": float(row.close),
                       "volume": float(row.volume), "supertrend": None if pd.isna(st.iloc[i]) else float(st.iloc[i]),
                       "trend": trend_name, "marker": None,
                       "rsi": None if pd.isna(rsi.iloc[i]) else float(rsi.iloc[i]), "ema": float(ema.iloc[i])})
    # Mark only completed-bar flips that also pass the strategy's RSI/EMA filters.
    for i in range(1, len(result) - 1):
        result[i]["marker"] = signal_for_bar(result, i)
    return result


def signal_for_bar(candles: list[dict], index: int) -> str | None:
    """Return the one actionable B/S marker for a completed candle."""
    if index < 1 or index >= len(candles) - 1:
        return None
    c = candles[index]
    previous = candles[index - 1]
    if c["trend"] == previous["trend"]:
        return None
    if c["trend"] == "buy" and c["close"] > c["ema"] and c["rsi"] is not None and c["rsi"] < 70:
        return "buy"
    if c["trend"] == "sell" and c["close"] < c["ema"] and c["rsi"] is not None and c["rsi"] > 30:
        return "sell"
    return None


def confirmed_signal(candles: list[dict]) -> str | None:
    """Use exactly the same completed-bar marker that the chart renders."""
    if len(candles) < 51:
        return None
    return candles[-2].get("marker") or signal_for_bar(candles, len(candles) - 2)
