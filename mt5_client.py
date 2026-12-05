"""MetaTrader 5 account, market-data, and demo-only execution adapter."""

import atexit
import importlib
import json
import logging
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Any
import urllib.parse
import urllib.request

from dotenv import load_dotenv

if __package__:
    from .instruments import SUPPORTED_INSTRUMENTS
    from .risk import load_trade_rules
else:
    from instruments import SUPPORTED_INSTRUMENTS
    from risk import load_trade_rules

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

logger = logging.getLogger("quant-pilot.mt5")
_CACHE_SECONDS = 10
_CALENDAR_CACHE_SECONDS = 300
_CALENDAR_API_URL = "https://economic-calendar.tradingview.com/events"
_MT5_COMMENT_MAX_LENGTH = 29
_ORDER_COMMENT_PREFIX = "QuantPilot|"
_SYMBOL_CANDIDATES = {
    "XAUUSD": ("XAUUSD", "XAUUSDm", "GOLD"),
    "BTCUSD": ("BTCUSD", "BTCUSDm", "BTCUSD.", "BTCUSD#"),
}


class MT5Client:
    """Access MT5 and permit orders only on a connected demo account."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._api: Any = None
        self._initialized = False
        self._checked_at = 0.0
        self._cached: dict[str, Any] | None = None
        self._symbols: dict[str, str] = {}
        self._deal_history_cache: tuple[float, tuple[Any, ...]] | None = None
        self._calendar_cache: (
            tuple[float, datetime, datetime, list[dict[str, Any]]] | None
        ) = None

    def status(self) -> dict[str, Any]:
        """Return broker-reported status without exposing local credentials."""
        with self._lock:
            now = time.monotonic()
            if self._cached is not None and now - self._checked_at < _CACHE_SECONDS:
                return dict(self._cached)
            result = self._status_unlocked()
            self._cached = result
            self._checked_at = now
            return dict(result)

    def live_account_metrics(self) -> dict[str, Any]:
        """Return live P&L and stop risk for this app's managed demo positions."""
        with self._lock:
            ready, message = self._connect_unlocked()
            if not ready:
                return {"ready": False, "message": message}
            account = self._api.account_info()
            terminal = self._api.terminal_info()
            if account is None or terminal is None or not getattr(terminal, "connected", False):
                return {"ready": False, "message": "MT5 account data is unavailable."}
            if not self._demo_account(account):
                return {"ready": False, "message": "Live metrics are restricted to MT5 demo accounts."}

            positions = self._api.positions_get()
            if positions is None:
                return {"ready": False, "message": "MT5 could not retrieve open positions."}
            managed_positions = [
                position for position in positions
                if int(getattr(position, "magic", -1)) == self._magic_number()
            ]
            open_risk = 0.0
            floating_pnl = 0.0
            open_position_ids: set[int] = set()
            for position in managed_positions:
                identifier = int(
                    getattr(position, "identifier", 0) or getattr(position, "ticket", 0)
                )
                if identifier:
                    open_position_ids.add(identifier)
                ticket = int(getattr(position, "ticket", 0) or 0)
                if ticket:
                    open_position_ids.add(ticket)
                floating_pnl += (
                    float(getattr(position, "profit", 0))
                    + float(getattr(position, "swap", 0))
                )
                stop = float(getattr(position, "sl", 0) or 0)
                symbol = str(getattr(position, "symbol", ""))
                if stop <= 0 or not symbol:
                    return {
                        "ready": False,
                        "message": "An MT5 position is missing a stop or symbol; open risk is unavailable.",
                    }
                tick = self._api.symbol_info_tick(symbol)
                if tick is None:
                    return {"ready": False, "message": f"MT5 quote is unavailable for {symbol}."}
                position_type = int(getattr(position, "type", -1))
                buy_type = int(getattr(self._api, "POSITION_TYPE_BUY", 0))
                sell_type = int(getattr(self._api, "POSITION_TYPE_SELL", 1))
                if position_type not in (buy_type, sell_type):
                    return {"ready": False, "message": f"MT5 returned an unknown position type for {symbol}."}
                is_long = position_type == buy_type
                order_type = (
                    self._api.ORDER_TYPE_BUY if is_long else self._api.ORDER_TYPE_SELL
                )
                current_price = float(tick.bid if is_long else tick.ask)
                stop_loss = self._api.order_calc_profit(
                    order_type,
                    symbol,
                    float(getattr(position, "volume", 0)),
                    current_price,
                    stop,
                )
                if stop_loss is None:
                    return {
                        "ready": False,
                        "message": f"MT5 could not calculate open risk for {symbol}.",
                    }
                open_risk += max(0.0, -float(stop_loss))

            now = datetime.now(timezone.utc)
            now_monotonic = time.monotonic()
            cached_history = self._deal_history_cache
            if cached_history is None or now_monotonic - cached_history[0] >= 10:
                history = self._api.history_deals_get(
                    datetime(1970, 1, 1, tzinfo=timezone.utc), now
                )
                if history is None:
                    return {"ready": False, "message": "MT5 trade history is unavailable."}
                cached_history = (now_monotonic, tuple(history))
                self._deal_history_cache = cached_history

            managed_deals = [
                deal for deal in cached_history[1]
                if int(getattr(deal, "magic", -1)) == self._magic_number()
            ]
            start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            realized_today = sum(
                float(getattr(deal, "profit", 0))
                + float(getattr(deal, "commission", 0))
                + float(getattr(deal, "swap", 0))
                + float(getattr(deal, "fee", 0))
                for deal in managed_deals
                if int(getattr(deal, "time", 0)) >= int(start_of_day.timestamp())
            )
            by_position: dict[int, float] = {}
            for deal in managed_deals:
                position_id = int(getattr(deal, "position_id", 0))
                if position_id:
                    by_position[position_id] = by_position.get(position_id, 0.0) + (
                        float(getattr(deal, "profit", 0))
                        + float(getattr(deal, "commission", 0))
                        + float(getattr(deal, "swap", 0))
                        + float(getattr(deal, "fee", 0))
                    )
            closed_pnls = [
                pnl for position_id, pnl in by_position.items()
                if position_id not in open_position_ids
            ]
            closed_count = len(closed_pnls)
            win_rate = (
                sum(pnl > 0 for pnl in closed_pnls) / closed_count * 100
                if closed_count else None
            )
            equity = float(account.equity)
            balance = float(account.balance)
            daily_pnl = realized_today + floating_pnl
            day_start_balance = max(1.0, balance - realized_today)
            return {
                "ready": True,
                "mode": "MT5_DEMO",
                "equity": round(equity, 2),
                "realized_pnl": round(sum(closed_pnls), 2),
                "unrealized_pnl": round(floating_pnl, 2),
                "daily_pnl": round(daily_pnl, 2),
                "daily_drawdown_pct": max(0.0, -daily_pnl / day_start_balance * 100),
                "win_rate": round(win_rate, 1) if win_rate is not None else None,
                "closed_trades": closed_count,
                "open_trades": len(managed_positions),
                "open_risk": round(open_risk, 2),
                "open_risk_pct": round(open_risk / equity * 100, 2) if equity > 0 else 0.0,
            }

    def market_candles(self, instrument: str, count: int = 120) -> list[dict[str, Any]]:
        """Read only completed five-minute candles from the configured demo terminal."""
        if instrument not in SUPPORTED_INSTRUMENTS:
            return []
        with self._lock:
            ready, _ = self._connect_unlocked()
            if not ready:
                return []
            symbol, _ = self._chart_symbol_unlocked(instrument)
            if not symbol:
                return []
            rates = self._api.copy_rates_from_pos(
                symbol, self._api.TIMEFRAME_M5, 1, count
            )
            if rates is None:
                return []
            return [
                {
                    "time": int(row["time"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": int(row["tick_volume"]),
                }
                for row in sorted(rates, key=lambda item: int(item["time"]))
            ]

    def economic_calendar_events(
        self,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """Return USD calendar events from MT5 or the TradingView calendar API."""
        with self._lock:
            ready, _ = self._connect_unlocked()
            history = (
                getattr(self._api, "calendar_value_history", None)
                if ready else None
            )
            if callable(history):
                try:
                    values = history(start, end)
                except TypeError:
                    try:
                        values = history(None, start, end)
                    except (TypeError, RuntimeError, OSError):
                        values = None
                except (RuntimeError, OSError):
                    values = None
                if values is not None:
                    events = []
                    event_lookup = getattr(self._api, "calendar_event_by_id", None)
                    for value in values:
                        event_time = (
                            value.get("time") if isinstance(value, dict)
                            else getattr(value, "time", None)
                        )
                        currency = (
                            value.get("currency") if isinstance(value, dict)
                            else getattr(value, "currency", None)
                        )
                        event_id = (
                            value.get("event_id") if isinstance(value, dict)
                            else getattr(value, "event_id", None)
                        )
                        if currency is None and event_id is not None and callable(event_lookup):
                            try:
                                event = event_lookup(event_id)
                            except (RuntimeError, OSError, TypeError):
                                values = None
                                break
                            if event is not None:
                                currency = (
                                    event.get("currency") if isinstance(event, dict)
                                    else getattr(event, "currency", None)
                                )
                        if event_time is None or currency is None:
                            values = None
                            break
                        if not isinstance(currency, str) or not currency.strip():
                            values = None
                            break
                        if isinstance(event_time, datetime):
                            if event_time.tzinfo is None:
                                event_time = event_time.replace(tzinfo=timezone.utc)
                            timestamp = event_time.timestamp()
                        else:
                            timestamp = float(event_time)
                        if str(currency).upper() == "USD":
                            events.append({"time": timestamp, "currency": "USD"})
                    if values is not None:
                        return {
                            "available": True,
                            "message": "MT5 calendar data available.",
                            "events": events,
                        }
            return self._public_calendar_events(start, end)

    def _public_calendar_events(
        self,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """Use TradingView's calendar API when MT5 has no usable calendar API."""
        now = time.monotonic()
        start_time = (
            start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start
        ).astimezone(timezone.utc)
        end_time = (
            end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end
        ).astimezone(timezone.utc)
        if end_time < start_time:
            return {
                "available": False,
                "message": "Economic-calendar range is invalid.",
                "events": [],
            }
        query_start = start_time.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=(start_time.weekday() + 1) % 7)
        query_end = end_time.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=(end_time.weekday() + 1) % 7) + timedelta(days=7)
        if (
            self._calendar_cache is not None
            and now - self._calendar_cache[0] < _CALENDAR_CACHE_SECONDS
            and self._calendar_cache[1] == query_start
            and self._calendar_cache[2] == query_end
        ):
            feed_events = self._calendar_cache[3]
        else:
            try:
                query = urllib.parse.urlencode({
                    "from": query_start.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                    "to": query_end.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                    "countries": "US",
                })
                url = f"{_CALENDAR_API_URL}?{query}"
                request = urllib.request.Request(
                    url,
                    headers={
                        "Accept": "application/json",
                        "Origin": "https://www.tradingview.com",
                        "Referer": "https://www.tradingview.com/",
                        "User-Agent": "QuantPilot/1.0",
                    },
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except (OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                logger.warning("Economic-calendar API request failed: %s", exc)
                return {
                    "available": False,
                    "message": f"Economic-calendar API is unavailable: {exc}",
                    "events": [],
                }
            if (
                not isinstance(payload, dict)
                or payload.get("status") != "ok"
                or not isinstance(payload.get("result"), list)
            ):
                return {
                    "available": False,
                    "message": "Economic-calendar API returned an invalid response.",
                    "events": [],
                }

            feed_events = []
            try:
                for item in payload["result"]:
                    if not isinstance(item, dict):
                        raise ValueError("calendar event is not an object")
                    if str(item.get("currency", "")).upper() != "USD":
                        continue
                    event_date = item["date"]
                    if not isinstance(event_date, str):
                        raise TypeError("calendar event date is not a string")
                    if event_date.endswith("Z"):
                        event_date = event_date[:-1] + "+00:00"
                    event_time = datetime.fromisoformat(event_date)
                    if event_time.tzinfo is None:
                        event_time = event_time.replace(tzinfo=timezone.utc)
                    feed_events.append({
                        "time": event_time.timestamp(),
                        "currency": "USD",
                    })
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Economic-calendar API returned invalid data: %s", exc)
                return {
                    "available": False,
                    "message": "Economic-calendar API returned invalid event data.",
                    "events": [],
                }
            self._calendar_cache = (now, query_start, query_end, feed_events)

        events = [
            event for event in feed_events
            if start_time.timestamp() <= event["time"] <= end_time.timestamp()
        ]
        return {
            "available": True,
            "message": "TradingView economic-calendar data available.",
            "events": events,
        }

    def manage_automated_positions(
        self,
        instrument: str,
        orders: list[dict[str, Any]],
    ) -> list[str]:
        """Manage app orders after the two-minute hold, keeping their stop active."""
        with self._lock:
            ready, message = self._connect_unlocked()
            if not ready:
                return [f"MT5 position management unavailable: {message}"]
            account = self._api.account_info()
            terminal = self._api.terminal_info()
            if not self._demo_account(account):
                return ["MT5 position management is restricted to demo accounts."]
            if not getattr(terminal, "trade_allowed", False) or not getattr(
                account, "trade_allowed", False
            ):
                return ["MT5 position management requires terminal and account trading permission."]

            positions = self._api.positions_get()
            if positions is None:
                return ["MT5 could not retrieve positions for automated trade management."]

            messages: list[str] = []
            for order in orders:
                if (
                    order.get("instrument") != instrument
                    or order.get("status") != "placed"
                ):
                    continue
                request = order.get("request")
                if not isinstance(request, dict):
                    continue
                initial_stop = float(request.get("sl") or 0)
                initial_volume = Decimal(str(order.get("volume") or request.get("volume") or 0))
                entry = float(order.get("fill_price") or 0)
                if initial_stop <= 0 or entry <= 0 or initial_volume <= 0:
                    continue

                signal_id = str(order["signal_id"])
                comment_suffix = signal_id[-(_MT5_COMMENT_MAX_LENGTH - len(_ORDER_COMMENT_PREFIX)):]
                ticket = int(order.get("ticket") or 0)
                matching = [
                    position for position in positions
                    if int(getattr(position, "magic", -1)) == self._magic_number()
                    and (
                        (ticket and int(getattr(position, "ticket", 0) or 0) == ticket)
                        or str(getattr(position, "comment", "")).endswith(comment_suffix)
                    )
                ]
                if len(matching) != 1:
                    continue
                position = matching[0]
                symbol = str(getattr(position, "symbol", ""))
                position_ticket = int(getattr(position, "ticket", 0) or 0)
                position_type = int(getattr(position, "type", -1))
                buy_type = int(getattr(self._api, "POSITION_TYPE_BUY", 0))
                sell_type = int(getattr(self._api, "POSITION_TYPE_SELL", 1))
                if (
                    not symbol or not position_ticket
                    or position_type not in (buy_type, sell_type)
                ):
                    messages.append(f"Could not identify managed MT5 position for {instrument}.")
                    continue

                is_long = position_type == buy_type
                direction = 1 if is_long else -1
                risk = abs(entry - initial_stop)
                if risk <= 0 or direction * (entry - initial_stop) <= 0:
                    messages.append(f"Invalid initial stop for automated MT5 position #{position_ticket}.")
                    continue
                opened_at = (
                    float(getattr(position, "time_msc", 0) or 0) / 1000
                    or float(getattr(position, "time", 0) or 0)
                )
                if not opened_at and order.get("created_at"):
                    try:
                        opened_at = datetime.fromisoformat(
                            str(order["created_at"]).replace("Z", "+00:00")
                        ).timestamp()
                    except ValueError:
                        opened_at = 0
                if not opened_at:
                    messages.append(
                        f"Position #{position_ticket}: entry time is unavailable; "
                        "managed exits are paused and the protective stop remains active."
                    )
                    continue
                if datetime.now(timezone.utc).timestamp() - opened_at < 120:
                    continue
                one_r = entry + direction * risk
                current_stop = float(getattr(position, "sl", 0) or 0)
                if current_stop <= 0 or direction * (entry - current_stop) < 0:
                    messages.append(
                        f"Position #{position_ticket} has no valid protective stop; "
                        "managed exits were skipped."
                    )
                    continue
                target_two_r = float(
                    request.get("managed_target")
                    or entry + direction * risk * 2
                )
                current_tp = float(getattr(position, "tp", 0) or 0)

                tick = self._api.symbol_info_tick(symbol)
                symbol_info = self._api.symbol_info(symbol)
                if tick is None or symbol_info is None:
                    messages.append(f"MT5 quote or symbol data unavailable for {symbol}.")
                    continue
                point = float(getattr(symbol_info, "point", 0) or 0)
                digits = int(getattr(symbol_info, "digits", 0))
                if point <= 0:
                    messages.append(f"MT5 returned invalid price precision for {symbol}.")
                    continue
                market_price = float(tick.bid if is_long else tick.ask)
                if current_tp <= 0:
                    target_request = {
                        "action": self._api.TRADE_ACTION_SLTP,
                        "symbol": symbol,
                        "position": position_ticket,
                        "sl": current_stop,
                        "tp": round(target_two_r, digits),
                    }
                    target_result = self._send_managed_request_unlocked(target_request)
                    if target_result is not None:
                        messages.append(
                            f"Position #{position_ticket}: 2R target activation failed; "
                            f"protective stop remains active · {target_result}"
                        )
                        continue
                    current_tp = round(target_two_r, digits)
                live_hit_one_r = direction * (market_price - one_r) >= 0
                if not live_hit_one_r:
                    continue

                minimum_distance = max(
                    int(getattr(symbol_info, "trade_stops_level", 0)),
                    int(getattr(symbol_info, "trade_freeze_level", 0)),
                ) * point
                if direction * (market_price - entry) <= minimum_distance:
                    messages.append(
                        f"Position #{position_ticket} reached 1R, but the current quote "
                        "does not allow a broker-valid breakeven stop."
                    )
                    continue

                step = Decimal(str(getattr(symbol_info, "volume_step", 0) or 0))
                minimum_volume = Decimal(str(getattr(symbol_info, "volume_min", 0) or 0))
                half_volume = initial_volume / 2
                current_volume = Decimal(str(getattr(position, "volume", 0) or 0))
                tolerance = max(float(step) * 1e-6, 1e-8)
                if step <= 0 or minimum_volume <= 0:
                    messages.append(f"MT5 returned invalid volume rules for {symbol}.")
                    continue
                half_exit_valid = (
                    abs(float(half_volume % step)) <= tolerance
                    and half_volume >= minimum_volume
                )

                volume_matches_initial = abs(float(current_volume - initial_volume)) <= tolerance
                volume_matches_half = abs(float(current_volume - half_volume)) <= tolerance
                if not volume_matches_initial and not volume_matches_half:
                    messages.append(
                        f"Position #{position_ticket} volume changed unexpectedly; "
                        "automatic management was skipped."
                    )
                    continue

                already_protected = (
                    current_stop > 0
                    and (
                        current_stop >= entry - point / 2
                        if is_long else current_stop <= entry + point / 2
                    )
                )
                stop_moved = False
                if not already_protected:
                    stop_request = {
                        "action": self._api.TRADE_ACTION_SLTP,
                        "symbol": symbol,
                        "position": position_ticket,
                        "sl": round(entry, digits),
                        "tp": current_tp,
                    }
                    stop_result = self._send_managed_request_unlocked(stop_request)
                    if stop_result is not None:
                        messages.append(
                            f"Position #{position_ticket}: breakeven stop update failed; "
                            f"half-close was not attempted · {stop_result}"
                        )
                        continue
                    stop_moved = True

                if volume_matches_initial:
                    if not half_exit_valid:
                        messages.append(
                            f"Position #{position_ticket}: "
                            f"{'stop moved to breakeven' if stop_moved else 'stop is already protected'}, but "
                            "the broker lot step prevents an exact half exit."
                        )
                        continue
                    opposite_type = (
                        self._api.ORDER_TYPE_SELL if is_long else self._api.ORDER_TYPE_BUY
                    )
                    close_request = {
                        "action": self._api.TRADE_ACTION_DEAL,
                        "symbol": symbol,
                        "position": position_ticket,
                        "volume": float(half_volume),
                        "type": opposite_type,
                        "price": round(market_price, digits),
                        "deviation": 20,
                        "magic": self._magic_number(),
                        "comment": f"{_ORDER_COMMENT_PREFIX}1R",
                        "type_time": self._api.ORDER_TIME_GTC,
                    }
                    close_result = self._send_managed_request_unlocked(close_request)
                    if close_result is not None:
                        messages.append(
                            f"Position #{position_ticket}: half-close failed · {close_result}"
                        )
                        continue

                    refreshed_positions = self._api.positions_get(symbol=symbol)
                    if refreshed_positions is None:
                        messages.append(
                            f"Position #{position_ticket}: half-close was sent, but MT5 "
                            "could not confirm the remaining volume."
                        )
                        continue
                    position = next(
                        (
                            item for item in refreshed_positions
                            if int(getattr(item, "ticket", 0) or 0) == position_ticket
                        ),
                        None,
                    )
                    if position is None:
                        messages.append(
                            f"Position #{position_ticket}: half-close was sent, but the "
                            "position could not be reloaded."
                        )
                        continue
                    current_volume = Decimal(str(getattr(position, "volume", 0) or 0))
                    if abs(float(current_volume - half_volume)) > tolerance:
                        messages.append(
                            f"Position #{position_ticket}: half-close was sent, but MT5 "
                            "reported an unexpected remaining volume."
                        )
                        continue
                    messages.append(
                        f"Position #{position_ticket}: half closed at 1R; "
                        f"{'stop moved to breakeven' if stop_moved else 'stop already protected'}."
                    )
                elif stop_moved:
                    messages.append(
                        f"Position #{position_ticket}: stop moved to breakeven after the 1R scale-out."
                    )
            return messages

    def _send_managed_request_unlocked(self, request: dict[str, Any]) -> str | None:
        """Check and send one MT5 position-management request."""
        if request.get("action") == self._api.TRADE_ACTION_DEAL:
            check = None
            candidate_check = None
            for filling_mode in (
                self._api.ORDER_FILLING_FOK,
                self._api.ORDER_FILLING_IOC,
                self._api.ORDER_FILLING_RETURN,
            ):
                request["type_filling"] = filling_mode
                candidate_check = self._api.order_check(request)
                if candidate_check is not None and int(candidate_check.retcode) in (
                    0, self._api.TRADE_RETCODE_DONE
                ):
                    check = candidate_check
                    break
            if check is None:
                retcode = (
                    int(candidate_check.retcode)
                    if candidate_check is not None else -1
                )
                return self._retcode_message(retcode)
        else:
            check = self._api.order_check(request)
            if check is None or int(check.retcode) not in (
                0, self._api.TRADE_RETCODE_DONE
            ):
                retcode = int(check.retcode) if check is not None else -1
                return self._retcode_message(retcode)
        result = self._api.order_send(request)
        if result is None:
            return "MT5 returned no result; position state will be rechecked before retry."
        retcode = int(result.retcode)
        if retcode not in {
            self._api.TRADE_RETCODE_DONE,
            getattr(self._api, "TRADE_RETCODE_DONE_PARTIAL", -2),
        }:
            return self._retcode_message(retcode)
        return None

    def market_chart_candles(
        self, instrument: str, interval: str, count: int = 500, start: int = 0
    ) -> list[dict[str, Any]]:
        """Read a chart history page, refreshing only its newest page from the quote."""
        bars, _ = self.market_chart_candles_with_error(
            instrument, interval, count, start
        )
        return bars

    def market_chart_candles_with_error(
        self, instrument: str, interval: str, count: int = 500, start: int = 0
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return MT5 chart bars and a diagnostic when the broker has no data."""
        if instrument not in SUPPORTED_INSTRUMENTS:
            return [], f"Unsupported MT5 chart instrument: {instrument}."
        timeframes = {
            "5": "TIMEFRAME_M5",
            "15": "TIMEFRAME_M15",
            "60": "TIMEFRAME_H1",
            "240": "TIMEFRAME_H4",
        }
        timeframe_name = timeframes.get(interval)
        if timeframe_name is None:
            return [], f"Unsupported MT5 chart interval: {interval}."

        with self._lock:
            ready, message = self._connect_unlocked()
            if not ready:
                return [], f"MT5 connection unavailable: {message}"
            symbol, _ = self._chart_symbol_unlocked(instrument)
            timeframe = getattr(self._api, timeframe_name, None)
            if not symbol:
                return [], (
                    f"No unique MT5 symbol found for {instrument}. Set "
                    f"MT5_SYMBOL_{instrument} to the exact broker symbol."
                )
            if timeframe is None:
                return [], (
                    f"MT5 does not provide the requested {interval}-minute timeframe."
                )
            rates = self._api.copy_rates_from_pos(symbol, timeframe, start, count)
            if rates is None:
                error = self._api.last_error()
                if error:
                    return [], (
                        f"MT5 could not read {symbol} chart history "
                        f"(error {error[0]}: {error[1]})."
                    )
                return [], f"MT5 returned no chart history for {symbol}."
            bars = [
                {
                    "time": int(row["time"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": int(row["tick_volume"]),
                }
                for row in sorted(rates, key=lambda item: int(item["time"]))
            ]
            if not bars:
                return [], (
                    f"MT5 returned no {interval}-minute candles for {symbol}. "
                    "Open the symbol in MT5 and load its chart history."
                )

            tick = self._api.symbol_info_tick(symbol) if start == 0 else None
            if tick is not None:
                price = float(getattr(tick, "last", 0) or 0)
                if price <= 0:
                    bid = float(getattr(tick, "bid", 0) or 0)
                    ask = float(getattr(tick, "ask", 0) or 0)
                    price = (bid + ask) / 2 if bid > 0 and ask > 0 else max(bid, ask)
                if price > 0:
                    latest = bars[-1]
                    latest["high"] = max(latest["high"], price)
                    latest["low"] = min(latest["low"], price)
                    latest["close"] = price
            return bars, None

    def execution_context(
        self,
        instrument: str,
        bias: str,
        stop: float | None,
        risk_pct: float = 1.0,
        fixed_volume: float | None = None,
        reward_multiple: float | None = None,
    ) -> dict[str, Any]:
        """Return demo-account risk inputs and a broker-valid position size."""
        with self._lock:
            ready, message = self._connect_unlocked()
            if not ready:
                return self._invalid_context(message)
            account = self._api.account_info()
            terminal = self._api.terminal_info()
            if not self._demo_account(account):
                return self._invalid_context("MT5 execution is restricted to demo accounts.")
            if not getattr(terminal, "trade_allowed", False):
                return self._invalid_context("Enable Algo Trading in the MT5 terminal.")
            if not getattr(account, "trade_allowed", False):
                return self._invalid_context("Enable trading permission for the MT5 account.")

            symbol, symbol_info = self._symbol_unlocked(instrument)
            if not symbol or symbol_info is None:
                return self._invalid_context(f"No visible MT5 symbol was found for {instrument}.")
            tick = self._api.symbol_info_tick(symbol)
            if tick is None:
                return self._invalid_context(f"No current MT5 quote is available for {symbol}.")

            is_long = bias == "BULLISH_LONG"
            order_type = self._api.ORDER_TYPE_BUY if is_long else self._api.ORDER_TYPE_SELL
            market_entry = float(tick.ask if is_long else tick.bid)
            point = float(symbol_info.point)
            if point <= 0 or market_entry <= 0:
                return self._invalid_context("MT5 returned invalid symbol pricing.")
            if stop is not None and (
                (is_long and stop >= market_entry)
                or (not is_long and stop <= market_entry)
            ):
                return self._invalid_context(
                    "Current MT5 quote has crossed the previous-candle stop."
                )
            spread_points = max(0.0, (float(tick.ask) - float(tick.bid)) / point)
            try:
                rules = load_trade_rules()
            except RuntimeError as error:
                return self._invalid_context(str(error))
            if not 0 < risk_pct <= float(rules["max_risk_pct"]):
                return self._invalid_context("Invalid MT5 position-sizing inputs.")

            volume_step = Decimal(str(symbol_info.volume_step))
            volume_min = Decimal(str(symbol_info.volume_min))
            volume_max = Decimal(str(symbol_info.volume_max))
            risk_amount = Decimal(str(account.equity)) * Decimal(str(risk_pct)) / 100
            fixed_volume_order = fixed_volume is not None
            generated_levels = fixed_volume_order and stop is None
            if fixed_volume_order:
                volume = Decimal(str(fixed_volume))
                if (
                    volume_step <= 0
                    or volume < volume_min
                    or volume > volume_max
                    or volume % volume_step != 0
                ):
                    return self._invalid_context(
                        "Configured lot size is not supported by this MT5 symbol."
                    )
                if generated_levels:
                    if reward_multiple is None or reward_multiple < 1:
                        return self._invalid_context(
                            "A reward multiple is required to generate fixed-lot trade levels."
                        )
                    tick_size = Decimal(
                        str(getattr(symbol_info, "trade_tick_size", point) or point)
                    )
                    if tick_size <= 0 or risk_amount <= 0:
                        return self._invalid_context("MT5 returned invalid risk or tick-size data.")
                    probe_stop = market_entry - float(tick_size) if is_long else market_entry + float(tick_size)
                    loss_per_tick = self._api.order_calc_profit(
                        order_type, symbol, float(volume), market_entry, probe_stop
                    )
                    if loss_per_tick is None or float(loss_per_tick) >= 0:
                        return self._invalid_context(
                            "MT5 could not calculate the fixed-lot stop-loss risk."
                        )
                    risk_ticks = int(
                        (risk_amount / abs(Decimal(str(loss_per_tick)))).to_integral_value(
                            rounding=ROUND_DOWN
                        )
                    )
                    if risk_ticks < 1:
                        return self._invalid_context(
                            "A one-tick stop at the configured fixed lot size would exceed the risk limit."
                        )
                    entry_decimal = Decimal(str(market_entry))
                    price_precision = Decimal("1").scaleb(-int(symbol_info.digits))
                    minimum_distance = Decimal(
                        str(
                            max(
                                int(getattr(symbol_info, "trade_stops_level", 0)),
                                int(getattr(symbol_info, "trade_freeze_level", 0)),
                            )
                        )
                    ) * Decimal(str(point))
                    reward_multiple_decimal = Decimal(str(reward_multiple))
                    while risk_ticks > 0:
                        stop_distance = tick_size * risk_ticks
                        stop_decimal = (
                            entry_decimal - stop_distance
                            if is_long else entry_decimal + stop_distance
                        )
                        target_decimal = (
                            entry_decimal + stop_distance * reward_multiple_decimal
                            if is_long else entry_decimal - stop_distance * reward_multiple_decimal
                        )
                        stop = float(stop_decimal.quantize(price_precision))
                        take_profit = float(target_decimal.quantize(price_precision))
                        actual_loss = self._api.order_calc_profit(
                            order_type, symbol, float(volume), market_entry, stop
                        )
                        if actual_loss is None or float(actual_loss) >= 0:
                            return self._invalid_context(
                                "MT5 could not verify the generated stop-loss risk."
                            )
                        if abs(Decimal(str(actual_loss))) <= risk_amount:
                            break
                        risk_ticks -= 1
                    if risk_ticks < 1:
                        return self._invalid_context(
                            "MT5 price precision cannot keep the generated stop within the risk limit."
                        )
                    if stop_distance < minimum_distance:
                        return self._invalid_context(
                            "Broker stop distance would exceed the risk limit at the configured fixed lot size."
                        )
                    if stop <= 0 or take_profit <= 0:
                        return self._invalid_context(
                            "Generated stop or target is outside valid MT5 price bounds."
                        )
                else:
                    half_volume = volume / 2
                    if (
                        half_volume < volume_min
                        or half_volume % volume_step != 0
                        or risk_amount <= 0
                    ):
                        return self._invalid_context(
                            "Configured automated lot size does not support a broker-valid half exit."
                        )
                    stop_distance = abs(Decimal(str(market_entry)) - Decimal(str(stop)))
                    minimum_distance = Decimal(
                        str(
                            max(
                                int(getattr(symbol_info, "trade_stops_level", 0)),
                                int(getattr(symbol_info, "trade_freeze_level", 0)),
                            )
                        )
                    ) * Decimal(str(point))
                    if stop_distance < minimum_distance:
                        return self._invalid_context(
                            "The strategy stop is inside the broker's minimum stop distance."
                        )
                    actual_loss = self._api.order_calc_profit(
                        order_type, symbol, float(volume), market_entry, float(stop)
                    )
                    if actual_loss is None or float(actual_loss) >= 0:
                        return self._invalid_context(
                            "MT5 could not calculate the configured automated lot-size risk."
                        )
                    if abs(Decimal(str(actual_loss))) > risk_amount + Decimal("0.01"):
                        return self._invalid_context(
                            "Configured automated lot size exceeds the strategy risk limit at the current MT5 quote."
                        )
            else:
                if stop is None:
                    return self._invalid_context("A stop loss is required for position sizing.")
                risk_distance = abs(market_entry - stop)
                if risk_distance <= 0:
                    return self._invalid_context("Invalid MT5 position-sizing inputs.")
                loss_per_lot = self._api.order_calc_profit(
                    order_type, symbol, 1.0, market_entry, stop
                )
                if loss_per_lot is None or float(loss_per_lot) >= 0:
                    return self._invalid_context("MT5 could not calculate the stop-loss risk.")
                if volume_step <= 0:
                    return self._invalid_context("MT5 returned invalid lot-step data.")
                raw_volume = risk_amount / abs(Decimal(str(loss_per_lot)))
                volume_steps = (raw_volume / volume_step).to_integral_value(
                    rounding=ROUND_DOWN
                )
                max_steps = (volume_max / volume_step).to_integral_value(
                    rounding=ROUND_DOWN
                )
                volume_steps = min(volume_steps, max_steps)
                if int(volume_steps) % 2:
                    volume_steps -= 1
                minimum_half_steps = (
                    (volume_min / volume_step).to_integral_value(rounding=ROUND_UP)
                    * 2
                )
                if volume_steps < minimum_half_steps:
                    return self._invalid_context(
                        "The 1% risk budget is below the broker-valid minimum for a half-position exit."
                    )
                volume = volume_steps * volume_step
                volume = float(volume)
            positions = self._api.positions_get() or ()
            managed_positions = [
                position for position in positions
                if int(getattr(position, "magic", -1)) == self._magic_number()
            ]
            start_of_day = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            deals = self._api.history_deals_get(start_of_day, datetime.now(timezone.utc))
            if deals is None:
                return self._invalid_context(
                    "MT5 daily deal history is unavailable; risk controls cannot verify drawdown."
                )
            realized_today = sum(
                float(getattr(deal, "profit", 0))
                + float(getattr(deal, "commission", 0))
                + float(getattr(deal, "swap", 0))
                for deal in deals
                if int(getattr(deal, "magic", -1)) == self._magic_number()
            )
            floating_today = sum(
                float(getattr(position, "profit", 0))
                + float(getattr(position, "swap", 0))
                for position in managed_positions
            )
            day_start_equity = max(1.0, float(account.balance) - realized_today)
            daily_drawdown_pct = max(
                0.0, -(realized_today + floating_today) / day_start_equity * 100
            )
            context = {
                "ready": True,
                "message": "Connected to a demo account with current MT5 pricing.",
                "symbol": symbol,
                "digits": int(symbol_info.digits),
                "entry_price": market_entry,
                "spread_points": spread_points,
                "equity": float(account.equity),
                "open_trades": len(managed_positions),
                "quantity": float(volume),
                "risk_amount": float(risk_amount),
                "daily_drawdown_pct": daily_drawdown_pct,
            }
            if generated_levels:
                context["stop_loss"] = stop
                context["take_profit"] = take_profit
            return context

    def place_market_order(
        self,
        instrument: str,
        bias: str,
        volume: float,
        stop_loss: float,
        take_profit: float,
        signal_id: str,
        risk_pct: float | None = None,
    ) -> dict[str, Any]:
        """Submit one guarded market order to MT5 demo after order_check."""
        with self._lock:
            ready, message = self._connect_unlocked()
            if not ready:
                return self._order_result("rejected", message)
            account = self._api.account_info()
            terminal = self._api.terminal_info()
            if not self._demo_account(account):
                return self._order_result(
                    "rejected", "MT5 execution is restricted to demo accounts."
                )
            if not getattr(terminal, "trade_allowed", False):
                return self._order_result("rejected", "Enable Algo Trading in the MT5 terminal.")
            if not getattr(account, "trade_allowed", False):
                return self._order_result("rejected", "Enable trading permission for the MT5 account.")
            if bias not in ("BULLISH_LONG", "BEARISH_SHORT"):
                return self._order_result("rejected", "Unsupported trade direction.")
            try:
                rules = load_trade_rules()
            except RuntimeError as error:
                return self._order_result("rejected", str(error))

            symbol, symbol_info = self._symbol_unlocked(instrument)
            if not symbol or symbol_info is None:
                return self._order_result("rejected", f"No visible MT5 symbol was found for {instrument}.")
            tick = self._api.symbol_info_tick(symbol)
            if tick is None:
                return self._order_result("rejected", f"No current MT5 quote is available for {symbol}.")

            is_long = bias == "BULLISH_LONG"
            order_type = self._api.ORDER_TYPE_BUY if is_long else self._api.ORDER_TYPE_SELL
            price = float(tick.ask if is_long else tick.bid)
            point = float(symbol_info.point)
            digits = int(symbol_info.digits)
            minimum_distance = max(
                int(getattr(symbol_info, "trade_stops_level", 0)),
                int(getattr(symbol_info, "trade_freeze_level", 0)),
            ) * point
            stop_loss = round(float(stop_loss), digits)
            take_profit = round(float(take_profit), digits)
            if (
                point <= 0
                or (is_long and not stop_loss < price < take_profit)
                or (not is_long and not take_profit < price < stop_loss)
            ):
                return self._order_result("rejected", "MT5 quote invalidated the approved stop or target.")
            if min(abs(price - stop_loss), abs(take_profit - price)) < minimum_distance:
                return self._order_result(
                    "rejected", "Stop or target is inside the broker's stops/freeze distance."
                )
            actual_rr = abs(take_profit - price) / abs(price - stop_loss)
            if actual_rr < float(rules["minimum_risk_reward"]):
                return self._order_result(
                    "rejected",
                    f"The current MT5 quote is below the required 1:{rules['minimum_risk_reward']:g} risk/reward.",
                )

            positions = self._api.positions_get() or ()
            managed_positions = [
                position for position in positions
                if int(getattr(position, "magic", -1)) == self._magic_number()
            ]
            if len(managed_positions) >= int(rules["max_open_trades"]):
                return self._order_result(
                    "rejected",
                    f"Maximum open MT5 positions reached ({rules['max_open_trades']}).",
                )
            start_of_day = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            deals = self._api.history_deals_get(start_of_day, datetime.now(timezone.utc))
            if deals is None:
                return self._order_result(
                    "rejected",                     "MT5 daily deal history is unavailable; risk controls cannot verify drawdown."
                )
            realized_today = sum(
                float(getattr(deal, "profit", 0))
                + float(getattr(deal, "commission", 0))
                + float(getattr(deal, "swap", 0))
                for deal in deals
                if int(getattr(deal, "magic", -1)) == self._magic_number()
            )
            floating_today = sum(
                float(getattr(position, "profit", 0))
                + float(getattr(position, "swap", 0))
                for position in managed_positions
            )
            day_start_equity = max(1.0, float(account.equity) - realized_today)
            current_drawdown = max(
                0.0, -(realized_today + floating_today) / day_start_equity * 100
            )
            if current_drawdown >= float(rules["max_daily_drawdown_pct"]):
                return self._order_result(
                    "rejected",
                    f"Daily MT5 drawdown limit reached ({rules['max_daily_drawdown_pct']:g}%).",
                )

            step = Decimal(str(symbol_info.volume_step))
            normalized = (
                Decimal(str(volume)) / step
            ).to_integral_value(rounding=ROUND_DOWN) * step
            normalized = min(normalized, Decimal(str(symbol_info.volume_max)))
            if normalized < Decimal(str(symbol_info.volume_min)):
                return self._order_result("rejected", "Order volume is below the broker's minimum lot.")
            trade_loss = self._api.order_calc_profit(
                order_type, symbol, float(normalized), price, stop_loss
            )
            order_risk_pct = float(rules["risk_pct"]) if risk_pct is None else risk_pct
            if not 0 < order_risk_pct <= float(rules["max_risk_pct"]):
                return self._order_result("rejected", "Invalid order risk budget.")
            risk_budget = float(account.equity) * order_risk_pct / 100
            if trade_loss is None or float(trade_loss) >= 0:
                return self._order_result("rejected", "MT5 could not verify the current stop-loss risk.")
            if abs(float(trade_loss)) > risk_budget + 0.01:
                return self._order_result("rejected", "Current quote would exceed the 1% risk budget.")

            comment_suffix = signal_id[
                -(_MT5_COMMENT_MAX_LENGTH - len(_ORDER_COMMENT_PREFIX)):
            ]
            request = {
                "action": self._api.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(normalized),
                "type": order_type,
                "price": round(price, digits),
                "sl": stop_loss,
                "tp": 0.0,
                "deviation": 20,
                "magic": self._magic_number(),
                "comment": f"{_ORDER_COMMENT_PREFIX}{comment_suffix}",
                "type_time": self._api.ORDER_TIME_GTC,
            }
            fill_modes = (
                self._api.ORDER_FILLING_FOK,
                self._api.ORDER_FILLING_IOC,
                self._api.ORDER_FILLING_RETURN,
            )
            check = None
            for filling_mode in fill_modes:
                request["type_filling"] = filling_mode
                candidate_check = self._api.order_check(request)
                if candidate_check is not None and int(candidate_check.retcode) in (
                    0, self._api.TRADE_RETCODE_DONE
                ):
                    check = candidate_check
                    break
            if check is None:
                retcode = (
                    int(candidate_check.retcode)
                    if candidate_check is not None else -1
                )
                return self._order_result(
                    "rejected", self._retcode_message(retcode), retcode=retcode,
                    request=request,
                )

            result = self._api.order_send(request)
            if result is None:
                return self._order_result(
                    "rejected", "MT5 returned no order result; do not retry this signal automatically.",
                    request=request,
                )
            retcode = int(result.retcode)
            success_codes = {
                self._api.TRADE_RETCODE_DONE,
                getattr(self._api, "TRADE_RETCODE_DONE_PARTIAL", -2),
                getattr(self._api, "TRADE_RETCODE_PLACED", -3),
            }
            if retcode not in success_codes:
                return self._order_result(
                    "rejected", self._retcode_message(retcode), retcode=retcode,
                    request=request,
                )

            positions = self._api.positions_get(symbol=symbol) or ()
            position = next(
                (
                    item for item in positions
                    if int(getattr(item, "magic", -1)) == self._magic_number()
                    and str(getattr(item, "comment", "")).endswith(comment_suffix)
                ),
                None,
            )
            ticket = (
                int(position.ticket) if position is not None
                else int(getattr(result, "order", 0) or getattr(result, "deal", 0) or 0)
            )
            fill_price = float(
                getattr(position, "price_open", 0)
                or getattr(result, "price", 0)
                or price
            )
            return self._order_result(
                "placed", f"MT5 demo order placed · Ticket #{ticket}.",
                retcode=retcode, request=request, ticket=ticket,
                fill_price=fill_price, managed_target=take_profit,
            )

    def _status_unlocked(self) -> dict[str, Any]:
        ready, message = self._connect_unlocked()
        if not ready:
            return self._disconnected(message)
        terminal = self._api.terminal_info()
        account = self._api.account_info()
        if terminal is None or account is None or not getattr(terminal, "connected", False):
            self._shutdown_unlocked()
            return self._disconnected(
                "The MT5 terminal is open but not connected to the configured account."
            )
        trade_mode = getattr(account, "trade_mode", None)
        demo_mode = getattr(self._api, "ACCOUNT_TRADE_MODE_DEMO", 0)
        real_mode = getattr(self._api, "ACCOUNT_TRADE_MODE_REAL", 2)
        account_mode = (
            "DEMO" if trade_mode == demo_mode
            else "LIVE" if trade_mode == real_mode else "UNKNOWN"
        )
        return {
            "connected": bool(getattr(terminal, "connected", True)),
            "read_only": False,
            "account_mode": account_mode,
            "balance": float(account.balance),
            "equity": float(account.equity),
            "currency": str(account.currency),
            "server": str(account.server),
            "company": str(account.company),
            "trade_allowed": bool(getattr(account, "trade_allowed", True)),
            "terminal_trade_allowed": bool(getattr(terminal, "trade_allowed", True)),
            "message": (
                "Connected to MT5 demo; orders are sent only after AEGIS approval."
                if account_mode == "DEMO"
                else "Connected for balance display; order execution is restricted to demo accounts."
            ),
        }

    def _connect_unlocked(self) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "MT5 execution is available only on Windows."
        if self._initialized:
            terminal = self._api.terminal_info()
            account = self._api.account_info()
            if terminal is not None and account is not None and getattr(terminal, "connected", False):
                return True, ""
            self._shutdown_unlocked()
        login = os.getenv("MT5_LOGIN", "").strip()
        password = os.getenv("MT5_PASSWORD", "")
        server = os.getenv("MT5_SERVER", "").strip()
        if not login or not password or not server:
            return False, "Set MT5_LOGIN, MT5_PASSWORD, and MT5_SERVER in the local .env file."
        terminal_path = os.getenv("MT5_PATH", "").strip()
        if terminal_path and not Path(terminal_path).is_file():
            return False, "MT5 terminal path is unavailable. Set MT5_PATH to terminal64.exe."
        try:
            self._api = importlib.import_module("MetaTrader5")
        except ImportError:
            return False, "MetaTrader5 is not installed in this Python environment."
        try:
            arguments: dict[str, Any] = {
                "login": int(login),
                "password": password,
                "server": server,
                "timeout": 10_000,
            }
        except ValueError:
            return False, "MT5_LOGIN must contain the numeric account login."
        if terminal_path:
            arguments["path"] = terminal_path
        try:
            self._initialized = bool(self._api.initialize(**arguments))
        except (OSError, RuntimeError) as error:
            logger.warning("MT5 initialization raised %s", type(error).__name__)
            return False, "Could not initialize the MT5 terminal. Check the terminal and account settings."
        if not self._initialized:
            error = self._api.last_error()
            logger.warning("MT5 initialization failed with code %s", error[0] if error else "unknown")
            return False, "MT5 login failed. Verify the account login, password, and server in .env."
        atexit.register(self._shutdown)
        terminal = self._api.terminal_info()
        account = self._api.account_info()
        if terminal is None or account is None or not getattr(terminal, "connected", False):
            self._shutdown_unlocked()
            return False, "The MT5 terminal is open but not connected to the configured account."
        return True, ""

    def _symbol_unlocked(self, instrument: str) -> tuple[str | None, Any]:
        cached = self._symbols.get(instrument)
        candidates = [os.getenv(f"MT5_SYMBOL_{instrument}", "").strip()]
        candidates.extend(_SYMBOL_CANDIDATES.get(instrument, ()))
        if cached:
            candidates.insert(0, cached)
        for symbol in dict.fromkeys(candidate for candidate in candidates if candidate):
            info = self._select_symbol_unlocked(symbol)
            if info is not None:
                self._symbols[instrument] = symbol
                return symbol, info

        prefixes = (instrument, "GOLD") if instrument == "XAUUSD" else (instrument,)
        available = {
            str(getattr(item, "name", ""))
            for item in (self._api.symbols_get() or ())
        }
        matches = sorted(
            name for name in available
            if any(name.upper().startswith(prefix) for prefix in prefixes)
        )
        if len(matches) == 1:
            symbol = matches[0]
            info = self._select_symbol_unlocked(symbol)
            if info is not None:
                self._symbols[instrument] = symbol
                return symbol, info
        return None, None

    def _select_symbol_unlocked(self, symbol: str) -> Any:
        info = self._api.symbol_info(symbol)
        if info is not None and getattr(info, "visible", False):
            return info
        if not self._api.symbol_select(symbol, True):
            return None
        return self._api.symbol_info(symbol)

    def _chart_symbol_unlocked(self, instrument: str) -> tuple[str | None, Any]:
        symbol, info = self._symbol_unlocked(instrument)
        if symbol:
            return symbol, info

        prefixes = (instrument, "GOLD") if instrument == "XAUUSD" else (instrument,)
        available = {
            str(getattr(item, "name", ""))
            for item in (self._api.symbols_get() or ())
        }
        matches = sorted(
            name for name in available
            if any(name.upper().startswith(prefix) for prefix in prefixes)
        )
        if not matches or len(matches) > 1:
            return instrument, None

        symbol = matches[0]
        if not self._api.symbol_select(symbol, True):
            return instrument, None
        info = self._api.symbol_info(symbol)
        if info is None:
            return instrument, None
        self._symbols[instrument] = symbol
        return symbol, self._api.symbol_info(symbol) or info

    def _shutdown_unlocked(self) -> None:
        if self._api is not None and self._initialized:
            self._api.shutdown()
        self._initialized = False

    def _shutdown(self) -> None:
        with self._lock:
            self._shutdown_unlocked()

    def _demo_account(self, account: Any) -> bool:
        if account is None:
            return False
        return getattr(account, "trade_mode", None) == getattr(
            self._api, "ACCOUNT_TRADE_MODE_DEMO", 0
        )

    @staticmethod
    def _magic_number() -> int:
        try:
            return int(os.getenv("MT5_MAGIC", "20260101"))
        except ValueError:
            return 20260101

    @staticmethod
    def _invalid_context(message: str) -> dict[str, Any]:
        return {
            "ready": False,
            "message": message,
            "symbol": None,
            "entry_price": None,
            "spread_points": 0.0,
            "equity": 0.0,
            "open_trades": 0,
            "quantity": 0.0,
            "risk_amount": 0.0,
            "daily_drawdown_pct": 0.0,
        }

    @staticmethod
    def _order_result(
        status: str,
        message: str,
        *,
        retcode: int | None = None,
        request: dict[str, Any] | None = None,
        ticket: int | None = None,
        fill_price: float | None = None,
        managed_target: float | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "message": message,
            "retcode": retcode,
            "request": request,
            "ticket": ticket,
            "fill_price": fill_price,
            "managed_target": managed_target,
        }

    def _retcode_message(self, retcode: int) -> str:
        descriptions = (
            ("TRADE_RETCODE_REQUOTE", "MT5 requoted the order; no order was placed."),
            ("TRADE_RETCODE_INVALID_STOPS", "The broker rejected the stop or target distance."),
            ("TRADE_RETCODE_INVALID_VOLUME", "The broker rejected the order volume."),
            ("TRADE_RETCODE_MARKET_CLOSED", "The MT5 market is closed."),
            ("TRADE_RETCODE_NO_MONEY", "The MT5 account has insufficient free margin."),
            ("TRADE_RETCODE_TRADE_DISABLED", "Trading is disabled by the terminal or broker."),
            ("TRADE_RETCODE_PRICE_CHANGED", "The quote changed before the order could be placed."),
            ("TRADE_RETCODE_PRICE_OFF", "The broker has no current quote for this symbol."),
        )
        for name, message in descriptions:
            if getattr(self._api, name, None) == retcode:
                return message
        return f"MT5 rejected the order (retcode {retcode})."

    @staticmethod
    def _disconnected(message: str) -> dict[str, Any]:
        return {
            "connected": False,
            "read_only": False,
            "account_mode": "PAPER",
            "balance": None,
            "equity": None,
            "currency": None,
            "server": None,
            "company": None,
            "trade_allowed": False,
            "terminal_trade_allowed": False,
            "message": message,
        }


client = MT5Client()
