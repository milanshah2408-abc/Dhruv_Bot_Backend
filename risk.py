"""AEGIS paper-trading guardrails and position sizing."""

import math
import re
from decimal import Decimal
from pathlib import Path


RULES_FILE = Path(__file__).resolve().parent / "rules.txt"


def load_trade_rules() -> dict[str, float | int | str | tuple[str, ...]]:
    """Load trade limits from rules.txt; invalid or missing rules fail closed."""
    if not RULES_FILE.exists():
        raise RuntimeError("Trade rules file is missing: rules.txt")

    rules: dict[str, float | int | str | tuple[str, ...]] = {}
    for raw_line in RULES_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise RuntimeError(f"Invalid rule line in rules.txt: {raw_line}")
        key, value = (part.strip() for part in line.split(":", 1))

        if key == "Max open trades":
            rules["max_open_trades"] = int(value)
        elif key == "Max daily drawdown":
            rules["max_daily_drawdown_pct"] = float(value.rstrip("%"))
        elif key == "Minimum confidence":
            rules["minimum_confidence"] = int(value.split("/", 1)[0])
        elif key == "Minimum risk/reward":
            match = re.fullmatch(r"1\s*:\s*(\d+(?:\.\d+)?)", value)
            if not match:
                raise RuntimeError("Minimum risk/reward must use format 1:N")
            rules["minimum_risk_reward"] = float(match.group(1))
        elif key == "Risk per trade":
            rules["risk_pct"] = float(value.rstrip("%"))
        elif key == "Lot size":
            try:
                lot_size = float(value)
            except ValueError as exc:
                raise RuntimeError("Lot size must be a positive number.") from exc
            if not math.isfinite(lot_size) or lot_size <= 0:
                raise RuntimeError("Lot size must be a positive number.")
            rules["lot_size"] = lot_size
        elif key == "Max risk per trade":
            rules["max_risk_pct"] = float(value.rstrip("%"))
        elif key == "Duplicate trades":
            rules["reject_duplicates"] = value.lower() == "rejected"
        elif key == "Gold trading sessions":
            rules["gold_sessions"] = tuple(
                session.strip() for session in value.split("and") if session.strip()
            )
        else:
            raise RuntimeError(f"Unknown rule in rules.txt: {key}")

    required = (
        "max_open_trades",
        "max_daily_drawdown_pct",
        "minimum_confidence",
        "minimum_risk_reward",
        "risk_pct",
        "lot_size",
        "max_risk_pct",
        "reject_duplicates",
        "gold_sessions",
    )
    missing = [key for key in required if key not in rules]
    if missing:
        raise RuntimeError(f"rules.txt is missing: {', '.join(missing)}")
    if float(rules["lot_size"]) != 0.2:
        raise RuntimeError("Lot size must remain fixed at 0.2.")
    if int(rules["max_open_trades"]) != 2:
        raise RuntimeError("Maximum open trades must remain fixed at 2.")
    if float(rules["minimum_risk_reward"]) != 2:
        raise RuntimeError("Minimum risk/reward must remain fixed at 1:2.")
    if not 0 < float(rules["risk_pct"]) <= float(rules["max_risk_pct"]):
        raise RuntimeError("Risk per trade must be greater than zero and not exceed max risk")
    return rules


def size_position(equity: float, entry: float, stop: float, risk_pct: float = 1.0) -> float:
    """Calculate synthetic size using the configured risk limits."""
    rules = load_trade_rules()
    max_risk_pct = float(rules["max_risk_pct"])
    if equity <= 0 or entry <= 0 or entry == stop or not 0 < risk_pct <= max_risk_pct:
        return 0.0
    return round(equity * min(risk_pct, max_risk_pct) / 100 / abs(entry - stop), 4)


def is_trading_session_allowed(instrument: str, session: str) -> bool:
    """Apply the configured gold-session restriction; 'all' permits every session."""
    if instrument != "XAUUSD":
        return True
    configured_sessions = {
        str(value).strip().casefold()
        for value in load_trade_rules()["gold_sessions"]
    }
    return (
        bool(configured_sessions.intersection({"all", "full"}))
        or session.strip().casefold() in configured_sessions
    )


def evaluate(candidate: dict, equity: float, daily_drawdown_pct: float = 0.0,
             open_trades: int = 0, cooldown: bool = False, killed: bool = False,
             session_allowed: bool = True,
             quantity_override: float | None = None,
             risk_pct: float | None = None) -> tuple[bool, str, float]:
    """Apply only the active rules.txt limits; approved trades remain paper-only."""
    try:
        rules = load_trade_rules()
    except RuntimeError as error:
        return False, str(error), 0.0

    if killed:
        return False, "Kill switch is active; order entry is halted.", 0.0
    max_drawdown = float(rules["max_daily_drawdown_pct"])
    if daily_drawdown_pct >= max_drawdown:
        return False, f"Daily drawdown limit reached ({max_drawdown:g}%).", 0.0
    max_open = int(rules["max_open_trades"])
    if open_trades >= max_open:
        return False, f"Maximum open trades reached ({max_open}).", 0.0
    if cooldown and bool(rules["reject_duplicates"]):
        return False, "This signal was already processed; duplicate entry rejected.", 0.0
    gold_sessions = tuple(rules["gold_sessions"])
    if candidate.get("instrument") == "XAUUSD" and not session_allowed:
        allowed = " and ".join(gold_sessions)
        return False, f"Gold entries are limited to {allowed} sessions.", 0.0
    minimum_confidence = int(rules["minimum_confidence"])
    if candidate.get("confidence_score", 0) < minimum_confidence:
        return False, f"Analyst confidence below the minimum of {minimum_confidence}/10.", 0.0
    plan = candidate.get("trade_plan", candidate)
    entry = plan.get("entry_price", plan.get("entry", 0))
    stop = plan.get("stop_loss", plan.get("stop", 0))
    tp1 = plan.get("take_profit_1", plan.get("tp1", 0))
    tp2 = plan.get("take_profit_2", plan.get("tp2", 0))
    if not all(math.isfinite(value) for value in (entry, stop, tp1, tp2)):
        return False, "Trade plan contains non-finite prices.", 0.0
    bias = candidate.get("bias", "")
    direction = 1 if bias == "BULLISH_LONG" else -1 if bias == "BEARISH_SHORT" else 0
    if not direction or direction * (entry - stop) <= 0 or direction * (tp1 - entry) <= 0 or direction * (tp2 - tp1) < 0:
        return False, "Trade plan prices are invalid for the candidate direction.", 0.0
    actual_rr = abs(Decimal(str(tp2)) - Decimal(str(entry))) / abs(
        Decimal(str(entry)) - Decimal(str(stop))
    )
    minimum_rr = Decimal(str(rules["minimum_risk_reward"]))
    if actual_rr < minimum_rr:
        return False, f"Risk/reward is below the required 1:{minimum_rr:g}.", 0.0
    configured_risk_pct = float(rules["risk_pct"]) if risk_pct is None else risk_pct
    if not 0 < configured_risk_pct <= float(rules["max_risk_pct"]):
        return False, "Strategy risk per trade exceeds the configured maximum.", 0.0
    quantity = (
        quantity_override
        if quantity_override is not None
        else size_position(equity, entry, stop, configured_risk_pct)
    )
    if not quantity:
        return False, "Invalid position sizing inputs.", 0.0
    if (
        quantity_override is not None
        and abs(entry - stop) * quantity > equity * configured_risk_pct / 100
    ):
        return False, "Fixed lot size exceeds the configured risk budget.", 0.0
    return True, "All AEGIS guardrails passed.", quantity
