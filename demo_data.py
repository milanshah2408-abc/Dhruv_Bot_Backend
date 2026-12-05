"""Deterministic synthetic OHLCV data for the candle-color strategy."""

from datetime import datetime, timedelta, timezone
import math
import random

if __package__:
    from .instruments import SUPPORTED_INSTRUMENTS
else:
    from instruments import SUPPORTED_INSTRUMENTS


def candles(instrument: str = "XAUUSD", count: int = 120) -> list[dict]:
    """Return deterministic, realistic-looking five-minute candles."""
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise ValueError(f"Unsupported instrument: {instrument}")
    bitcoin = instrument == "BTCUSD"
    rng = random.Random(38 if bitcoin else 37)
    price = 65000.0 if bitcoin else 2358.0
    scale = 300.0 if bitcoin else 1.4
    now = datetime.now(timezone.utc)
    now = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    rows = []
    for index in range(count):
        drift = math.sin(index / 8) * scale * 0.12 + rng.uniform(-scale * 0.22, scale * 0.22)
        opening = price
        closing = price + drift
        high = max(opening, closing) + rng.uniform(scale * 0.03, scale * 0.2)
        low = min(opening, closing) - rng.uniform(scale * 0.03, scale * 0.2)
        rows.append({
            "time": int((now - timedelta(minutes=5 * (count - index - 1))).timestamp()),
            "open": round(opening, 2), "high": round(high, 2),
            "low": round(low, 2), "close": round(closing, 2),
            "volume": rng.randint(70, 260),
        })
        price = closing

    return rows
