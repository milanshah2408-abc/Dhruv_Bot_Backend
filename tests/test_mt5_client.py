import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mt5_client import MT5Client


class MT5ClientTests(unittest.TestCase):
    def test_calendar_uses_tradingview_when_mt5_api_has_no_calendar(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        now = datetime.now(timezone.utc)
        week_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=(now.weekday() + 1) % 7
        )
        week_end = week_start + timedelta(days=7)
        start = now.replace(minute=0, second=0, microsecond=0)
        if start < week_start or start + timedelta(hours=1) >= week_end:
            start = week_end - timedelta(hours=2)
        end = start + timedelta(hours=1)
        event_time = start + timedelta(minutes=30)
        feed = {
            "status": "ok",
            "result": [
                {"currency": "USD", "date": event_time.isoformat(), "title": "USD event"},
                {"currency": "EUR", "date": event_time.isoformat(), "title": "EUR event"},
                {
                    "currency": "USD",
                    "date": (end + timedelta(hours=1)).isoformat(),
                    "title": "Outside requested interval",
                },
            ],
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }

        with (
            patch.dict(os.environ, config),
            patch.dict("sys.modules", {"MetaTrader5": api}),
            patch(
                "mt5_client.urllib.request.urlopen",
                return_value=io.BytesIO(json.dumps(feed).encode("utf-8")),
            ) as urlopen,
        ):
            result = MT5Client().economic_calendar_events(start, end)

        self.assertTrue(result["available"])
        self.assertEqual(
            result["events"],
            [{"time": event_time.timestamp(), "currency": "USD"}],
        )
        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        self.assertIn("economic-calendar.tradingview.com/events", request.full_url)
        self.assertEqual(request.get_header("Origin"), "https://www.tradingview.com")

    def test_calendar_remains_unavailable_when_calendar_api_fails(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }

        with (
            patch.dict(os.environ, config),
            patch.dict("sys.modules", {"MetaTrader5": api}),
            patch("mt5_client.urllib.request.urlopen", side_effect=OSError("offline")),
        ):
            result = MT5Client().economic_calendar_events(
                datetime.now(timezone.utc), datetime.now(timezone.utc)
            )

        self.assertFalse(result["available"])
        self.assertIn("API is unavailable", result["message"])
        self.assertEqual(result["events"], [])

    def test_calendar_accepts_historical_ranges_supported_by_api(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }

        with (
            patch.dict(os.environ, config),
            patch.dict("sys.modules", {"MetaTrader5": api}),
            patch(
                "mt5_client.urllib.request.urlopen",
                return_value=io.BytesIO(b'{"status":"ok","result":[]}'),
            ) as urlopen,
        ):
            result = MT5Client().economic_calendar_events(
                datetime(2024, 1, 1, tzinfo=timezone.utc),
                datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
            )

        self.assertTrue(result["available"])
        self.assertEqual(result["events"], [])
        urlopen.assert_called_once()

    def test_calendar_returns_only_usd_events_when_api_supports_it(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        event_time = int(datetime.now(timezone.utc).timestamp())
        api.calendar_value_history = Mock(return_value=[
            SimpleNamespace(time=event_time, currency="USD"),
            SimpleNamespace(time=event_time, currency="EUR"),
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }

        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            result = MT5Client().economic_calendar_events(
                datetime.now(timezone.utc), datetime.now(timezone.utc)
            )

        self.assertTrue(result["available"])
        self.assertEqual(result["events"], [{"time": event_time, "currency": "USD"}])

    def test_live_account_metrics_use_broker_pnl_win_rate_and_stop_risk(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        now = int(datetime.now(timezone.utc).timestamp())
        api.positions_get = Mock(return_value=[
            SimpleNamespace(
                magic=20260101,
                identifier=101,
                ticket=101,
                type=0,
                symbol="XAUUSD.pro",
                volume=0.1,
                sl=1990.0,
                profit=-5.0,
                swap=-0.5,
            )
        ])
        api.history_deals_get = Mock(return_value=[
            SimpleNamespace(
                magic=20260101, position_id=101, time=now,
                profit=0, commission=-1, swap=0, fee=0,
            ),
            SimpleNamespace(
                magic=20260101, position_id=202, time=now,
                profit=50, commission=-1, swap=0, fee=0,
            ),
            SimpleNamespace(
                magic=20260101, position_id=303, time=now,
                profit=-20, commission=-1, swap=0, fee=0,
            ),
        ])
        api.order_calc_profit = Mock(
            side_effect=lambda _order_type, _symbol, volume, price, stop:
            -1000.0 * volume * abs(price - stop)
        )
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            metrics = MT5Client().live_account_metrics()

        self.assertTrue(metrics["ready"], metrics.get("message"))
        self.assertEqual(metrics["mode"], "MT5_DEMO")
        self.assertEqual(metrics["unrealized_pnl"], -5.5)
        self.assertEqual(metrics["daily_pnl"], 21.5)
        self.assertEqual(metrics["realized_pnl"], 28.0)
        self.assertEqual(metrics["closed_trades"], 2)
        self.assertEqual(metrics["win_rate"], 50.0)
        self.assertEqual(metrics["open_risk"], 999.0)

    def test_chart_candles_use_requested_interval_and_current_quote(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.TIMEFRAME_M5 = 5
        api.TIMEFRAME_M15 = 15
        api.TIMEFRAME_H1 = 60
        api.TIMEFRAME_H4 = 240
        api.copy_rates_from_pos = Mock(return_value=[
            {"time": 200, "open": 1998, "high": 2000, "low": 1997,
             "close": 1999, "tick_volume": 8},
            {"time": 100, "open": 1996, "high": 1999, "low": 1995,
             "close": 1998, "tick_volume": 7},
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            bars = MT5Client().market_chart_candles("XAUUSD", "15")

        api.copy_rates_from_pos.assert_called_once_with("XAUUSD", 15, 0, 500)
        self.assertEqual([bar["time"] for bar in bars], [100, 200])
        self.assertAlmostEqual(bars[-1]["close"], 1999.995)

    def test_chart_resolves_a_unique_broker_symbol_suffix(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbols_get = Mock(return_value=[
            SimpleNamespace(name="XAUUSD.pro"),
            SimpleNamespace(name="BTCUSD"),
        ])
        api.symbol_info = Mock(
            side_effect=lambda symbol: symbol_info if symbol == "XAUUSD.pro" else None
        )
        api.TIMEFRAME_M5 = 5
        api.copy_rates_from_pos = Mock(return_value=[
            {"time": 100, "open": 1996, "high": 1999, "low": 1995,
             "close": 1998, "tick_volume": 7},
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            bars = MT5Client().market_chart_candles("XAUUSD", "5")

        self.assertEqual(len(bars), 1)
        api.copy_rates_from_pos.assert_called_once_with("XAUUSD.pro", 5, 0, 500)

    def test_chart_fetches_exact_symbol_when_symbol_api_does_not_list_it(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbols_get = Mock(return_value=[SimpleNamespace(name="EURUSD")])
        api.symbol_info = Mock(return_value=None)
        api.TIMEFRAME_M5 = 5
        api.copy_rates_from_pos = Mock(return_value=[
            {"time": 100, "open": 1996, "high": 1999, "low": 1995,
             "close": 1998, "tick_volume": 7},
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            bars = MT5Client().market_chart_candles("XAUUSD", "5")

        self.assertEqual(len(bars), 1)
        api.copy_rates_from_pos.assert_called_once_with("XAUUSD", 5, 0, 500)

    def test_strategy_candles_resolve_unique_broker_symbol_suffix(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbols_get = Mock(return_value=[
            SimpleNamespace(name="XAUUSD.pro"),
            SimpleNamespace(name="BTCUSD"),
        ])
        api.symbol_info = Mock(
            side_effect=lambda symbol: symbol_info if symbol == "XAUUSD.pro" else None
        )
        api.TIMEFRAME_M5 = 5
        api.copy_rates_from_pos = Mock(return_value=[
            {"time": 100, "open": 1996, "high": 1999, "low": 1995,
             "close": 1998, "tick_volume": 7},
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            bars = MT5Client().market_candles("XAUUSD")

        self.assertEqual(len(bars), 1)
        api.copy_rates_from_pos.assert_called_once_with("XAUUSD.pro", 5, 1, 120)

    def test_chart_tries_exact_symbol_before_ambiguous_suffixes(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbols_get = Mock(return_value=[
            SimpleNamespace(name="XAUUSD.pro"),
            SimpleNamespace(name="XAUUSD.raw"),
        ])
        api.symbol_info = Mock(
            side_effect=lambda symbol: (
                symbol_info if symbol in {"XAUUSD.pro", "XAUUSD.raw"} else None
            )
        )
        api.TIMEFRAME_M5 = 5
        api.copy_rates_from_pos = Mock(return_value=None)
        api.last_error = Mock(return_value=(-4, "No history"))
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            client = MT5Client()
            bars, error = client.market_chart_candles_with_error("XAUUSD", "5")

        self.assertEqual(bars, [])
        self.assertIn("error -4: No history", error)
        api.copy_rates_from_pos.assert_called_once_with("XAUUSD", 5, 0, 500)

    def test_historical_chart_page_does_not_replace_old_close_with_current_quote(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.TIMEFRAME_M15 = 15
        api.copy_rates_from_pos = Mock(return_value=[
            {"time": 100, "open": 1996, "high": 1999, "low": 1995,
             "close": 1998, "tick_volume": 7},
        ])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            bars = MT5Client().market_chart_candles("XAUUSD", "15", 500, 500)

        api.copy_rates_from_pos.assert_called_once_with("XAUUSD", 15, 500, 500)
        api.symbol_info_tick.assert_not_called()
        self.assertEqual(bars[0]["close"], 1998)

    def test_chart_history_failure_reports_mt5_error(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.TIMEFRAME_M5 = 5
        api.copy_rates_from_pos = Mock(return_value=None)
        api.last_error = Mock(return_value=(-4, "No history"))
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            client = MT5Client()
            bars, error = client.market_chart_candles_with_error("XAUUSD", "5")

        self.assertEqual(bars, [])
        self.assertEqual(
            error,
            "MT5 could not read XAUUSD chart history (error -4: No history).",
        )

    def test_connected_account_returns_balance_without_credentials(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            terminal = Path(temp_dir) / "terminal64.exe"
            terminal.touch()
            api = SimpleNamespace(
                initialize=Mock(return_value=True),
                terminal_info=Mock(return_value=SimpleNamespace(connected=True)),
                account_info=Mock(return_value=SimpleNamespace(
                    balance=1234.5,
                    equity=1220.0,
                    currency="USD",
                    server="Demo-Server",
                    company="Demo Broker",
                    trade_mode=0,
                )),
                shutdown=Mock(),
                ACCOUNT_TRADE_MODE_DEMO=0,
                ACCOUNT_TRADE_MODE_REAL=2,
            )
            config = {
                "MT5_LOGIN": "123456",
                "MT5_PASSWORD": "test-secret",
                "MT5_SERVER": "Demo-Server",
                "MT5_PATH": str(terminal),
            }
            with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
                result = MT5Client().status()

        self.assertTrue(result["connected"])
        self.assertFalse(result["read_only"])
        self.assertEqual(result["account_mode"], "DEMO")
        self.assertEqual(result["balance"], 1234.5)
        self.assertEqual(result["equity"], 1220.0)
        self.assertNotIn("test-secret", str(result))
        api.initialize.assert_called_once()

    def test_login_failure_does_not_expose_password(self):
        api = SimpleNamespace(
            initialize=Mock(return_value=False),
            last_error=Mock(return_value=(-6, "authorization failed")),
        )
        config = {
            "MT5_LOGIN": "123456",
            "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server",
            "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            result = MT5Client().status()

        self.assertFalse(result["connected"])
        self.assertIsNone(result["balance"])
        self.assertNotIn("test-secret", result["message"])

    def test_execution_context_sizes_broker_lots_from_mt5_risk(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbol_info = Mock(
            side_effect=lambda symbol: symbol_info if symbol == "XAUUSD.pro" else None
        )
        api.order_calc_profit = Mock(return_value=-1000.0)
        api.positions_get = Mock(return_value=[])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD", "BULLISH_LONG", 1990
            )

        self.assertTrue(context["ready"])
        self.assertEqual(context["quantity"], 0.1)
        self.assertEqual(context["open_trades"], 0)
        api.order_calc_profit.assert_called_once()

    def test_automated_order_volume_is_even_broker_steps_for_half_exit(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.order_calc_profit = Mock(return_value=-2000.0)
        rules = {
            "risk_pct": 1.0,
            "max_risk_pct": 2.0,
            "max_open_trades": 2,
            "max_daily_drawdown_pct": 4.0,
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with (
            patch.dict(os.environ, config),
            patch.dict("sys.modules", {"MetaTrader5": api}),
            patch("mt5_client.load_trade_rules", return_value=rules),
        ):
            context = MT5Client().execution_context("XAUUSD", "BULLISH_LONG", 1990)

        self.assertTrue(context["ready"], context["message"])
        self.assertEqual(context["quantity"], 0.04)

    def test_execution_context_generates_fixed_lot_one_percent_stop_and_two_r_target(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.order_calc_profit = Mock(
            side_effect=lambda _order_type, _symbol, volume, price, stop:
            -1000.0 * volume * abs(price - stop)
        )
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD",
                "BULLISH_LONG",
                None,
                risk_pct=1.0,
                fixed_volume=0.1,
                reward_multiple=2.0,
            )

        self.assertTrue(context["ready"], context["message"])
        self.assertEqual(context["quantity"], 0.1)
        self.assertEqual(context["stop_loss"], 1999.0)
        self.assertEqual(context["take_profit"], 2002.0)
        self.assertEqual(context["risk_amount"], 100.0)

    def test_automated_fixed_lot_respects_the_one_percent_risk_limit(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD", "BULLISH_LONG", 1990, fixed_volume=0.1
            )

        self.assertTrue(context["ready"], context["message"])
        self.assertEqual(context["quantity"], 0.1)

    def test_automated_fixed_lot_is_rejected_if_risk_budget_is_exceeded(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.order_calc_profit = Mock(return_value=-101.0)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD", "BULLISH_LONG", 1990, fixed_volume=0.1
            )

        self.assertFalse(context["ready"])
        self.assertIn("exceeds the strategy risk limit", context["message"])

    def test_execution_context_rejects_fixed_lot_not_supported_by_broker_step(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD.pro", point=0.01, digits=2, volume_min=0.03,
            volume_step=0.03, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD",
                "BULLISH_LONG",
                None,
                risk_pct=1.0,
                fixed_volume=0.1,
                reward_multiple=2.0,
            )

        self.assertFalse(context["ready"])
        self.assertIn("Configured lot size", context["message"])

    def test_execution_context_uses_visible_symbol_when_reselection_returns_false(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", visible=True, point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbol_select = Mock(return_value=False)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            context = MT5Client().execution_context(
                "XAUUSD", "BULLISH_LONG", 1990
            )

        self.assertTrue(context["ready"])
        self.assertEqual(context["symbol"], "XAUUSD")
        api.symbol_select.assert_not_called()

    def test_order_check_precedes_single_order_send(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        signal_id = "manual-0123456789abcdef0123456789abcdef"
        comment_suffix = signal_id[-18:]
        api = self.make_api(symbol_info)
        api.order_check = Mock(return_value=SimpleNamespace(retcode=0))
        api.order_send = Mock(return_value=SimpleNamespace(
            retcode=10009, order=123, deal=456, price=2000.0
        ))
        api.positions_get = Mock(return_value=[SimpleNamespace(
            magic=20260101, comment=f"QuantPilot|{comment_suffix}", ticket=123,
            price_open=2000.0,
        )])
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            result = MT5Client().place_market_order(
                "XAUUSD", "BULLISH_LONG", 0.1, 1990, 2020, signal_id
            )

        self.assertEqual(result["status"], "placed")
        self.assertEqual(result["ticket"], 123)
        request = api.order_send.call_args.args[0]
        self.assertEqual(request["tp"], 0.0)
        self.assertEqual(result["managed_target"], 2020)
        self.assertLessEqual(len(request["comment"]), 29)
        self.assertTrue(request["comment"].endswith(comment_suffix))
        api.order_check.assert_called_once()
        api.order_send.assert_called_once()

    def test_automated_position_closes_half_at_one_r_and_moves_stop_to_entry(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=2010.5, ask=2010.51))
        signal_id = "xauusd-100-bullish_long"
        suffix = signal_id[-18:]
        initial = SimpleNamespace(
            magic=20260101, ticket=321, comment=f"QuantPilot|{suffix}",
            type=api.POSITION_TYPE_BUY, symbol="XAUUSD", volume=0.1,
            price_open=2000.0, sl=1990.0, tp=2020.0,
            time=int(datetime.now(timezone.utc).timestamp()) - 300,
        )
        partial = SimpleNamespace(
            **{**vars(initial), "volume": 0.05}
        )
        api.positions_get = Mock(
            side_effect=lambda **kwargs: [partial] if kwargs else [initial]
        )
        api.order_send = Mock(return_value=SimpleNamespace(retcode=10009))
        order = {
            "signal_id": signal_id,
            "instrument": "XAUUSD",
            "volume": 0.1,
            "request": {"volume": 0.1, "sl": 1990.0, "tp": 2020.0},
            "ticket": 321,
            "fill_price": 2000.0,
            "status": "placed",
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            updates = MT5Client().manage_automated_positions("XAUUSD", [order])

        self.assertEqual(len(updates), 1)
        self.assertIn("half closed at 1R", updates[0])
        self.assertIn("stop moved to breakeven", updates[0])
        stop_request = api.order_send.call_args_list[0].args[0]
        close_request = api.order_send.call_args_list[1].args[0]
        self.assertEqual(stop_request["action"], api.TRADE_ACTION_SLTP)
        self.assertEqual(close_request["volume"], 0.05)
        self.assertEqual(close_request["position"], 321)
        self.assertEqual(stop_request["sl"], 2000.0)
        self.assertEqual(stop_request["tp"], 2020.0)

    def test_automated_position_manager_does_not_repeat_a_confirmed_partial_close(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        api.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=2010.5, ask=2010.51))
        signal_id = "xauusd-100-bullish_long"
        position = SimpleNamespace(
            magic=20260101, ticket=321, comment=f"QuantPilot|{signal_id[-18:]}",
            type=api.POSITION_TYPE_BUY, symbol="XAUUSD", volume=0.05,
            price_open=2000.0, sl=2000.0, tp=2020.0,
            time=int(datetime.now(timezone.utc).timestamp()) - 300,
        )
        api.positions_get = Mock(return_value=[position])
        order = {
            "signal_id": signal_id, "instrument": "XAUUSD", "volume": 0.1,
            "request": {"volume": 0.1, "sl": 1990.0, "tp": 2020.0},
            "ticket": 321, "fill_price": 2000.0, "status": "placed",
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            updates = MT5Client().manage_automated_positions("XAUUSD", [order])

        self.assertEqual(updates, [])
        api.order_send.assert_not_called()

    def test_automated_position_manager_waits_for_a_live_one_r_quote(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        signal_id = "xauusd-100-bullish_long"
        position = SimpleNamespace(
            magic=20260101, ticket=321, comment=f"QuantPilot|{signal_id[-18:]}",
            type=api.POSITION_TYPE_BUY, symbol="XAUUSD", volume=0.1,
            price_open=2000.0, sl=1990.0, tp=2020.0,
            time=int(datetime.now(timezone.utc).timestamp()) - 300,
        )
        api.positions_get = Mock(return_value=[position])
        order = {
            "signal_id": signal_id, "instrument": "XAUUSD", "volume": 0.1,
            "request": {"volume": 0.1, "sl": 1990.0, "tp": 2020.0},
            "ticket": 321, "fill_price": 2000.0, "status": "placed",
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            updates = MT5Client().manage_automated_positions("XAUUSD", [order])

        self.assertEqual(updates, [])
        api.order_send.assert_not_called()

    def test_automated_target_is_deferred_until_two_minute_hold_expires(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        signal_id = "xauusd-100-bullish_long"
        position = SimpleNamespace(
            magic=20260101, ticket=321, comment=f"QuantPilot|{signal_id[-18:]}",
            type=api.POSITION_TYPE_BUY, symbol="XAUUSD", volume=0.2,
            price_open=2000.0, sl=1990.0, tp=0.0,
            time=int(datetime.now(timezone.utc).timestamp()) - 60,
        )
        api.positions_get = Mock(return_value=[position])
        order = {
            "signal_id": signal_id, "instrument": "XAUUSD", "volume": 0.2,
            "request": {"volume": 0.2, "sl": 1990.0, "tp": 0.0, "managed_target": 2020.0},
            "ticket": 321, "fill_price": 2000.0, "status": "placed",
        }
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            early_updates = MT5Client().manage_automated_positions("XAUUSD", [order])
            self.assertEqual(early_updates, [])
            api.order_send.assert_not_called()

            position.time = int(datetime.now(timezone.utc).timestamp()) - 180
            later_updates = MT5Client().manage_automated_positions("XAUUSD", [order])

        self.assertEqual(later_updates, [])
        target_request = api.order_send.call_args.args[0]
        self.assertEqual(target_request["action"], api.TRADE_ACTION_SLTP)
        self.assertEqual(target_request["sl"], 1990.0)
        self.assertEqual(target_request["tp"], 2020.0)

    def test_invalid_stops_never_reach_order_check_or_send(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            result = MT5Client().place_market_order(
                "XAUUSD", "BULLISH_LONG", 0.1, 2001, 2020, "signal-123"
            )

        self.assertEqual(result["status"], "rejected")
        self.assertIn("invalidated", result["message"])
        api.order_check.assert_not_called()
        api.order_send.assert_not_called()

    def test_real_account_is_rejected_before_order_check(self):
        symbol_info = SimpleNamespace(
            name="XAUUSD", point=0.01, digits=2, volume_min=0.01,
            volume_step=0.01, volume_max=100, trade_stops_level=10,
            trade_freeze_level=0,
        )
        api = self.make_api(symbol_info, trade_mode=2)
        config = {
            "MT5_LOGIN": "123456", "MT5_PASSWORD": "test-secret",
            "MT5_SERVER": "Demo-Server", "MT5_PATH": "",
        }
        with patch.dict(os.environ, config), patch.dict("sys.modules", {"MetaTrader5": api}):
            result = MT5Client().place_market_order(
                "XAUUSD", "BULLISH_LONG", 0.1, 1990, 2020, "signal-123"
            )

        self.assertEqual(result["status"], "rejected")
        self.assertIn("demo accounts", result["message"])
        api.order_send.assert_not_called()

    @staticmethod
    def make_api(symbol_info, trade_mode=0):
        return SimpleNamespace(
            initialize=Mock(return_value=True),
            terminal_info=Mock(return_value=SimpleNamespace(
                connected=True, trade_allowed=True
            )),
            account_info=Mock(return_value=SimpleNamespace(
                balance=10000, equity=10000, currency="USD",
                server="Demo-Server", company="Demo Broker",
                trade_mode=trade_mode, trade_allowed=True,
            )),
            symbols_get=Mock(return_value=[SimpleNamespace(name=symbol_info.name)]),
            symbol_info=Mock(return_value=symbol_info),
            symbol_select=Mock(return_value=True),
            symbol_info_tick=Mock(return_value=SimpleNamespace(bid=1999.99, ask=2000.0)),
            positions_get=Mock(return_value=[]),
            history_deals_get=Mock(return_value=[]),
            order_calc_profit=Mock(
                side_effect=lambda _order_type, _symbol, volume, _price, _stop: -1000.0 * volume
            ),
            order_check=Mock(return_value=SimpleNamespace(retcode=0)),
            order_send=Mock(return_value=SimpleNamespace(
                retcode=10009, order=123, deal=456, price=2000.0
            )),
            shutdown=Mock(),
            last_error=Mock(return_value=(-6, "authorization failed")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            ACCOUNT_TRADE_MODE_REAL=2,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            TRADE_ACTION_DEAL=1,
            TRADE_ACTION_SLTP=6,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_RETURN=2,
            TRADE_RETCODE_DONE=10009,
            TRADE_RETCODE_DONE_PARTIAL=10010,
            TRADE_RETCODE_PLACED=10008,
            POSITION_TYPE_BUY=0,
            POSITION_TYPE_SELL=1,
        )
