"""Persistent, explicitly simulated paper-position execution and accounting."""

from datetime import datetime, timezone
from typing import Any

if __package__:
    from . import db
else:
    import db

INITIAL_BALANCE = 10_000.0
MAX_OPEN_TRADES = 2


def open_position(
    candidate: dict[str, Any],
    signal_id: str,
    entry_time: int,
    last_processed_time: int | None = None,
) -> tuple[dict, bool]:
    """Persist a paper position after the strategy and Guardian have approved it."""
    plan = candidate["trade_plan"]
    return db.insert_paper_trade({
        "signal_id": signal_id,
        "instrument": candidate["instrument"],
        "bias": candidate["bias"],
        "quantity": candidate["quantity"],
        "entry_price": plan["entry_price"],
        "stop_loss": plan["stop_loss"],
        "take_profit_1": plan["take_profit_1"],
        "take_profit_2": plan["take_profit_2"],
        "entry_time": entry_time,
        "last_processed_time": (
            last_processed_time if last_processed_time is not None else entry_time
        ),
        "opened_at": datetime.now(timezone.utc).isoformat(),
    })


def advance_position(position: dict, bar: dict) -> dict:
    """Apply one later candle conservatively; when stop and target both hit, stop wins."""
    updated = dict(position)
    if position["status"] != "open" or bar["time"] <= position["last_processed_time"]:
        return updated

    is_long = position["bias"] == "BULLISH_LONG"
    direction = 1 if is_long else -1
    entry = position["entry_price"]
    risk = abs(entry - position["initial_stop_loss"])
    stop = position["stop_loss"]
    hit_stop = bar["low"] <= stop if is_long else bar["high"] >= stop
    hit_tp2 = bar["high"] >= position["take_profit_2"] if is_long else bar["low"] <= position["take_profit_2"]
    one_r_price = entry + direction * risk
    hit_one_r = bar["high"] >= one_r_price if is_long else bar["low"] <= one_r_price
    realized_delta = 0.0
    remaining = position["remaining_quantity"]
    price = None
    reason = None

    if not hit_stop and bar["time"] - position["entry_time"] < 120:
        updated["last_processed_time"] = bar["time"]
        return updated

    if hit_stop:
        price, reason = stop, "STOP_LOSS" if stop != entry else "BREAK_EVEN"
        realized_delta = direction * (price - entry) * remaining
        remaining = 0.0
    elif not position["partial_closed"] and hit_one_r:
        closed_quantity = remaining / 2
        price, reason = one_r_price, "TAKE_PROFIT_1_PARTIAL"
        realized_delta = direction * (price - entry) * closed_quantity
        remaining -= closed_quantity
        updated["partial_closed"] = 1
        updated["stop_loss"] = entry
        if hit_tp2:
            price, reason = position["take_profit_2"], "TAKE_PROFIT_2"
            realized_delta += direction * (price - entry) * remaining
            remaining = 0.0
    elif position["partial_closed"] and hit_tp2:
        price, reason = position["take_profit_2"], "TAKE_PROFIT_2"
        realized_delta = direction * (price - entry) * remaining
        remaining = 0.0

    updated["remaining_quantity"] = remaining
    updated["realized_pnl"] = position["realized_pnl"] + realized_delta
    updated["last_processed_time"] = bar["time"]
    if remaining <= 1e-10:
        updated["remaining_quantity"] = 0.0
        updated["status"] = "closed"
        updated["close_price"] = price
        updated["close_reason"] = reason
        updated["closed_at"] = datetime.fromtimestamp(bar["time"], timezone.utc).isoformat()
    return updated


def process_bars(bars_by_instrument: dict[str, list[dict]]) -> None:
    """Manage open paper positions against each newly observed replay candle."""
    for position in db.open_paper_trades():
        for bar in bars_by_instrument.get(position["instrument"], []):
            if bar["time"] <= position["last_processed_time"]:
                continue
            position = advance_position(position, bar)
            db.update_paper_trade(position)
            if position["status"] == "closed":
                break


def account_metrics(mark_prices: dict[str, float], killed: bool = False) -> dict[str, Any]:
    """Calculate account figures only from persisted paper positions and marks."""
    trades = db.paper_trades(limit=10000)
    opened = [trade for trade in trades if trade["status"] == "open"]
    closed = [trade for trade in trades if trade["status"] == "closed"]
    realized = sum(trade["realized_pnl"] for trade in trades)
    unrealized = sum(
        (mark_prices.get(trade["instrument"], trade["entry_price"]) - trade["entry_price"])
        * trade["remaining_quantity"]
        * (1 if trade["bias"] == "BULLISH_LONG" else -1)
        for trade in opened
    )
    open_risk = sum(abs(trade["entry_price"] - trade["stop_loss"]) * trade["remaining_quantity"]
                    for trade in opened)
    today = datetime.now(timezone.utc).date().isoformat()
    daily_pnl = sum(
        trade["realized_pnl"] + (
            (mark_prices.get(trade["instrument"], trade["entry_price"]) - trade["entry_price"])
            * trade["remaining_quantity"]
            * (1 if trade["bias"] == "BULLISH_LONG" else -1)
            if trade["status"] == "open" else 0
        )
        for trade in trades if trade["opened_at"][:10] == today
    )
    equity = INITIAL_BALANCE + realized + unrealized
    peak_equity = INITIAL_BALANCE
    max_drawdown = 0.0
    realized_curve = INITIAL_BALANCE
    for trade in sorted(closed, key=lambda item: item["closed_at"] or ""):
        realized_curve += trade["realized_pnl"]
        peak_equity = max(peak_equity, realized_curve)
        max_drawdown = max(max_drawdown, (peak_equity - realized_curve) / peak_equity * 100)
    drawdown_pct = max(max_drawdown, (peak_equity - equity) / peak_equity * 100)
    closed_count = len(closed)
    win_rate = (
        sum(trade["realized_pnl"] > 0 for trade in closed) / closed_count * 100
        if closed_count else None
    )
    return {
        "mode": "PAPER",
        "initial_balance": INITIAL_BALANCE,
        "equity": round(equity, 2),
        "realized_pnl": round(realized, 2),
        "unrealized_pnl": round(unrealized, 2),
        "daily_pnl": round(daily_pnl, 2),
        "win_rate": round(win_rate, 1) if win_rate is not None else None,
        "closed_trades": closed_count,
        "open_trades": len(opened),
        "open_risk": round(open_risk, 2),
        "open_risk_pct": round(open_risk / equity * 100, 2) if equity > 0 else 0.0,
        "drawdown_pct": round(max(0.0, drawdown_pct), 2),
        "daily_drawdown_pct": max(0.0, -daily_pnl / INITIAL_BALANCE * 100),
        "killed": killed,
    }
