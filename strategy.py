"""File-configured multi-agent strategy analysis and trade-plan construction."""

from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from pathlib import Path

if __package__:
    from .instruments import SUPPORTED_INSTRUMENTS
else:
    from instruments import SUPPORTED_INSTRUMENTS


STRATEGY_FILE = Path(__file__).with_name("strategy.txt")


def load_strategy_config() -> dict:
    """Load and validate the supported strategy settings from strategy.txt."""
    try:
        lines = STRATEGY_FILE.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError(f"Unable to read strategy file {STRATEGY_FILE}: {exc}") from exc

    values = {}
    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise RuntimeError(f"Invalid strategy setting on line {line_number}.")
        key, value = (part.strip() for part in line.split(":", 1))
        normalized_key = key.lower()
        if not normalized_key or not value or normalized_key in values:
            raise RuntimeError(f"Invalid or duplicate strategy setting on line {line_number}.")
        values[normalized_key] = value

    required = {
        "timeframe", "buy condition", "sell condition", "doji", "stop loss",
        "risk per trade", "take profit",
    }
    if set(values) != required:
        missing = sorted(required - set(values))
        unknown = sorted(set(values) - required)
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unknown:
            details.append(f"unsupported: {', '.join(unknown)}")
        raise RuntimeError(f"Invalid strategy.txt settings ({'; '.join(details)}).")

    if values["timeframe"].upper() != "M5":
        raise RuntimeError("Only the M5 timeframe is currently supported.")
    if values["buy condition"].lower() != "previous candle close > open":
        raise RuntimeError("Unsupported buy condition in strategy.txt.")
    if values["sell condition"].lower() != "previous candle close < open":
        raise RuntimeError("Unsupported sell condition in strategy.txt.")
    if values["doji"].lower() != "skip":
        raise RuntimeError("The configured doji action must be 'skip'.")
    if values["stop loss"].lower() != "previous candle low for buy; high for sell":
        raise RuntimeError("Unsupported stop-loss rule in strategy.txt.")

    try:
        risk_pct = float(values["risk per trade"].rstrip("%"))
        target_r = float(values["take profit"].upper().rstrip("R"))
    except ValueError as exc:
        raise RuntimeError("Risk per trade and take profit must be percentages and R multiples.") from exc
    if not math.isfinite(risk_pct) or not 0 < risk_pct <= 1:
        raise RuntimeError("Strategy risk per trade must be greater than 0% and no more than 1%.")
    if not math.isfinite(target_r) or target_r != 2:
        raise RuntimeError("Strategy take profit must be exactly 2R.")

    return {"risk_pct": risk_pct, "target_r": target_r}


def current_session(now: datetime | None = None) -> str:
    """Return the existing UTC session category used by the gold-session guard."""
    current = now or datetime.now(timezone.utc)
    hour = current.astimezone(timezone.utc).hour
    if 0 <= hour < 7:
        return "Asia"
    if 7 <= hour < 12:
        return "London"
    if 12 <= hour < 21:
        return "New York"
    return "Offhours"


def detect_candle_signal(instrument: str, bars: list[dict], config: dict | None = None) -> dict | None:
    """Generate a direction from the last completed candle, skipping dojis."""
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise ValueError(f"Unsupported instrument: {instrument}")
    if not bars:
        return None

    settings = config or load_strategy_config()
    candle = bars[-1]
    opening = float(candle["open"])
    high = float(candle["high"])
    low = float(candle["low"])
    closing = float(candle["close"])
    if (
        not all(math.isfinite(price) for price in (opening, high, low, closing))
        or low > min(opening, closing)
        or high < max(opening, closing)
        or low > high
    ):
        return None
    if closing == opening:
        return None

    is_long = closing > opening
    stop = low if is_long else high
    entry = closing
    if (is_long and stop >= entry) or (not is_long and stop <= entry):
        return None

    return {
        "bias": "BULLISH_LONG" if is_long else "BEARISH_SHORT",
        "entry": entry,
        "stop": stop,
        "target_r": float(settings["target_r"]),
        "risk_pct": float(settings["risk_pct"]),
        "bar_time": candle.get("time"),
        "details": {
            "candle_open": opening,
            "candle_close": closing,
            "candle_direction": 1.0 if is_long else -1.0,
            "stop_price": stop,
        },
    }


def aggregate_hourly_bars(bars: list[dict]) -> list[dict]:
    """Aggregate only complete, consecutive groups of twelve M5 candles."""
    grouped: dict[int, list[dict]] = {}
    for bar in sorted(bars, key=lambda item: int(item["time"])):
        hour = int(bar["time"]) // 3600 * 3600
        grouped.setdefault(hour, []).append(bar)

    hourly = []
    for hour, candles in sorted(grouped.items()):
        if len(candles) != 12:
            continue
        if any(
            int(current["time"]) - int(previous["time"]) != 300
            for previous, current in zip(candles, candles[1:])
        ):
            continue
        hourly.append({
            "time": hour,
            "open": candles[0]["open"],
            "high": max(float(bar["high"]) for bar in candles),
            "low": min(float(bar["low"]) for bar in candles),
            "close": candles[-1]["close"],
        })
    return hourly


def _candle_direction(bar: dict) -> int:
    opening = float(bar["open"])
    closing = float(bar["close"])
    return 1 if closing > opening else -1 if closing < opening else 0


def _trend_direction(bars: list[dict]) -> int:
    if len(bars) < 4 or _candle_direction(bars[-1]) == 0:
        return 0
    recent = bars[-4:]
    rising = all(
        float(current["high"]) > float(previous["high"])
        and float(current["low"]) > float(previous["low"])
        for previous, current in zip(recent, recent[1:])
    )
    falling = all(
        float(current["high"]) < float(previous["high"])
        and float(current["low"]) < float(previous["low"])
        for previous, current in zip(recent, recent[1:])
    )
    return 1 if rising else -1 if falling else 0


def _pivot_indices(bars: list[dict], field: str, radius: int = 2) -> list[int]:
    pivots = []
    for index in range(radius, len(bars) - radius):
        price = float(bars[index][field])
        neighborhood = [
            float(bar[field])
            for bar in bars[index - radius:index + radius + 1]
            if bar is not bars[index]
        ]
        if (field == "high" and price > max(neighborhood)) or (
            field == "low" and price < min(neighborhood)
        ):
            pivots.append(index)
    return pivots


def _trendline_break(bars: list[dict]) -> int:
    if len(bars) < 8:
        return 0
    previous, current = bars[-2], bars[-1]
    high_pivots = _pivot_indices(bars[:-1], "high")
    low_pivots = _pivot_indices(bars[:-1], "low")
    if len(high_pivots) >= 2:
        first, second = high_pivots[-2:]
        first_price = float(bars[first]["high"])
        second_price = float(bars[second]["high"])
        if second_price < first_price:
            slope = (second_price - first_price) / (second - first)
            line_now = second_price + slope * (len(bars) - 1 - second)
            line_previous = second_price + slope * (len(bars) - 2 - second)
            if (
                float(previous["close"]) <= line_previous
                and float(current["close"]) > line_now
                and _candle_direction(current) > 0
            ):
                return 1
    if len(low_pivots) >= 2:
        first, second = low_pivots[-2:]
        first_price = float(bars[first]["low"])
        second_price = float(bars[second]["low"])
        if second_price > first_price:
            slope = (second_price - first_price) / (second - first)
            line_now = second_price + slope * (len(bars) - 1 - second)
            line_previous = second_price + slope * (len(bars) - 2 - second)
            if (
                float(previous["close"]) >= line_previous
                and float(current["close"]) < line_now
                and _candle_direction(current) < 0
            ):
                return -1
    return 0


def _strong_level(bars: list[dict], field: str, tolerance: float) -> float | None:
    pivots = _pivot_indices(bars[:-1], field)
    levels: list[list[float]] = []
    for index in pivots:
        price = float(bars[index][field])
        matching = next(
            (level for level in levels if abs(sum(level) / len(level) - price) <= tolerance),
            None,
        )
        if matching is None:
            levels.append([price])
        else:
            matching.append(price)
    strong = [level for level in levels if len(level) >= 2]
    if not strong:
        return None
    close = float(bars[-1]["close"])
    nearest = min(strong, key=lambda level: abs(sum(level) / len(level) - close))
    return sum(nearest) / len(nearest)


def _support_resistance_signal(bars: list[dict]) -> int:
    if len(bars) < 12:
        return 0
    recent = bars[-60:]
    average_range = sum(
        float(bar["high"]) - float(bar["low"]) for bar in recent[-10:]
    ) / min(10, len(recent))
    tolerance = max(abs(float(recent[-1]["close"])) * 0.0001, average_range * 0.15)
    current, previous = recent[-1], recent[-2]
    support = _strong_level(recent, "low", tolerance)
    resistance = _strong_level(recent, "high", tolerance)
    direction = _candle_direction(current)
    if support is not None:
        if (
            float(current["low"]) <= support + tolerance
            and float(current["close"]) > support
            and direction > 0
        ):
            return 1
        if (
            float(previous["close"]) >= support - tolerance
            and float(current["close"]) < support - tolerance
            and direction < 0
        ):
            return -1
    if resistance is not None:
        if (
            float(current["high"]) >= resistance - tolerance
            and float(current["close"]) < resistance
            and direction < 0
        ):
            return -1
        if (
            float(previous["close"]) <= resistance + tolerance
            and float(current["close"]) > resistance + tolerance
            and direction > 0
        ):
            return 1
    return 0


def _ema_values(bars: list[dict], period: int) -> list[float]:
    alpha = 2 / (period + 1)
    values = [float(bars[0]["close"])]
    for bar in bars[1:]:
        values.append(alpha * float(bar["close"]) + (1 - alpha) * values[-1])
    return values


def _ema_signal(bars: list[dict]) -> int:
    fast_period, slow_period, shift = 5, 9, 9
    cross_index = len(bars) - shift - 1
    if cross_index < slow_period or len(bars) <= shift + 1:
        return 0
    fast = _ema_values(bars, fast_period)
    slow = _ema_values(bars, slow_period)
    prior_difference = fast[cross_index - 1] - slow[cross_index - 1]
    current_difference = fast[cross_index] - slow[cross_index]
    if prior_difference <= 0 < current_difference and _candle_direction(bars[-1]) > 0:
        return 1
    if prior_difference >= 0 > current_difference and _candle_direction(bars[-1]) < 0:
        return -1
    return 0


def _liquidity_sweep(bars: list[dict], lookback: int = 20) -> int:
    if len(bars) <= lookback:
        return 0
    previous = bars[-lookback - 1:-1]
    current = bars[-1]
    prior_low = min(float(bar["low"]) for bar in previous)
    prior_high = max(float(bar["high"]) for bar in previous)
    if (
        float(current["low"]) < prior_low
        and float(current["close"]) > prior_low
        and _candle_direction(current) > 0
    ):
        return 1
    if (
        float(current["high"]) > prior_high
        and float(current["close"]) < prior_high
        and _candle_direction(current) < 0
    ):
        return -1
    return 0


def _timeframe_confirmation(m5: int, h1: int) -> int:
    if m5 == h1:
        return m5
    if not m5:
        return h1
    if not h1:
        return m5
    return 0


def analyze_strategy_votes(bars: list[dict]) -> list[dict]:
    """Evaluate the six directional strategies and the separate news gate."""
    hourly = aggregate_hourly_bars(bars)
    trend_5m = _trend_direction(bars)
    trend_1h = _trend_direction(hourly)
    line_5m = _trendline_break(bars)
    line_1h = _trendline_break(hourly)
    levels_5m = _support_resistance_signal(bars)
    levels_1h = _support_resistance_signal(hourly)
    hourly_sweep = _liquidity_sweep(hourly)
    five_minute_sweep = _liquidity_sweep(bars)
    last_direction = _candle_direction(bars[-1]) if bars else 0
    results = [
        ("Trend", _timeframe_confirmation(trend_5m, trend_1h),
         {"m5": trend_5m, "h1": trend_1h}),
        ("Trendline", _timeframe_confirmation(line_5m, line_1h),
         {"m5_break": line_5m, "h1_break": line_1h}),
        ("Support/Resistance", _timeframe_confirmation(levels_5m, levels_1h),
         {"m5": levels_5m, "h1": levels_1h}),
        ("EMA", _ema_signal(bars), {"fast_period": 5, "slow_period": 9, "shift": 9}),
        ("Liquidity", _timeframe_confirmation(five_minute_sweep, hourly_sweep),
         {"m5_sweep": five_minute_sweep, "h1_sweep": hourly_sweep}),
        ("Candle Confirmation", last_direction, {"doji": last_direction == 0}),
    ]
    return [
        {
            "name": name,
            "direction": direction,
            "status": "complete" if direction else "skipped",
            "data": details,
        }
        for name, direction, details in results
    ]


def consensus_signal(
    instrument: str,
    bars: list[dict],
    votes: list[dict],
    minimum_votes: int = 3,
) -> dict | None:
    """Create a trade signal only when at least three agents agree."""
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise ValueError(f"Unsupported instrument: {instrument}")
    if not bars:
        return None
    long_votes = sum(vote["direction"] > 0 for vote in votes)
    short_votes = sum(vote["direction"] < 0 for vote in votes)
    if max(long_votes, short_votes) < minimum_votes or long_votes == short_votes:
        return None
    is_long = long_votes > short_votes
    candle = bars[-1]
    opening = float(candle["open"])
    high = float(candle["high"])
    low = float(candle["low"])
    closing = float(candle["close"])
    if (
        not all(math.isfinite(price) for price in (opening, high, low, closing))
        or low > min(opening, closing)
        or high < max(opening, closing)
        or low > high
    ):
        return None
    stop = low if is_long else high
    entry = closing
    if (is_long and stop >= entry) or (not is_long and stop <= entry):
        return None
    return {
        "bias": "BULLISH_LONG" if is_long else "BEARISH_SHORT",
        "entry": entry,
        "stop": stop,
        "target_r": 2.0,
        "risk_pct": 1.0,
        "bar_time": candle.get("time"),
        "details": {
            "candle_open": opening,
            "candle_close": closing,
            "candle_direction": _candle_direction(candle),
            "stop_price": stop,
            "buy_votes": long_votes,
            "sell_votes": short_votes,
            "minimum_votes": minimum_votes,
        },
    }


def build_trade_plan(
    signal: dict,
    entry: float,
    target_r: float | None = None,
    price_digits: int = 2,
) -> dict:
    """Build the single configured R-multiple target from the entry and wick stop."""
    direction = 1 if signal["bias"] == "BULLISH_LONG" else -1
    entry_value = Decimal(str(entry))
    stop_value = Decimal(str(signal["stop"]))
    risk = abs(entry_value - stop_value)
    if risk <= 0 or direction * (entry_value - stop_value) <= 0:
        raise ValueError("The candle stop must be beyond the entry in the loss direction.")

    multiple = Decimal(str(target_r if target_r is not None else signal["target_r"]))
    rounding = ROUND_CEILING if direction > 0 else ROUND_FLOOR
    if price_digits < 0:
        raise ValueError("Price precision cannot be negative.")
    price_precision = Decimal("1").scaleb(-price_digits)
    target = (entry_value + direction * risk * multiple).quantize(
        price_precision, rounding=rounding
    )
    return {
        "entry": float(entry_value),
        "stop": float(stop_value),
        "target": float(target),
        "rr": float(abs(target - entry_value) / risk),
    }
