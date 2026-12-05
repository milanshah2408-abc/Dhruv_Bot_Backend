import unittest
import tempfile
import sqlite3
import os
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.websockets import WebSocketDisconnect

from demo_data import candles
import db, paper_engine
import risk
from risk import evaluate, size_position
import strategy
from strategy import (
    aggregate_hourly_bars,
    build_trade_plan,
    consensus_signal,
    detect_candle_signal,
    load_strategy_config,
)
from models import Candidate
from main import (
    ExecutionToggle,
    app,
    live_chart,
    _new_session_cookie,
    _session_cookie_valid,
    _log_mt5_cycle_result,
    mt5_execution_enabled,
    news_calendar_status,
    run_cycle,
    set_execution,
    status as account_status,
)


class StrategyTests(unittest.TestCase):
    def test_strategy_file_contains_confirmed_settings(self):
        self.assertEqual(load_strategy_config(), {"risk_pct": 1.0, "target_r": 2.0})

    def test_green_candle_buys_with_wick_stop_and_two_r_target(self):
        bars = [{"time": 100, "open": 100, "high": 106, "low": 98, "close": 104}]
        signal = detect_candle_signal("XAUUSD", bars)

        self.assertEqual(signal["bias"], "BULLISH_LONG")
        self.assertEqual(signal["stop"], 98)
        plan = build_trade_plan(signal, signal["entry"])
        self.assertEqual(plan["target"], 116)
        self.assertEqual(plan["rr"], 2)

    def test_red_candle_sells_with_wick_stop_and_two_r_target(self):
        bars = [{"time": 100, "open": 104, "high": 106, "low": 99, "close": 100}]
        signal = detect_candle_signal("BTCUSD", bars)

        self.assertEqual(signal["bias"], "BEARISH_SHORT")
        self.assertEqual(signal["stop"], 106)
        plan = build_trade_plan(signal, signal["entry"])
        self.assertEqual(plan["target"], 88)
        self.assertEqual(plan["rr"], 2)

    def test_doji_is_skipped(self):
        bars = [{"time": 100, "open": 100, "high": 102, "low": 98, "close": 100}]
        self.assertIsNone(detect_candle_signal("XAUUSD", bars))

    def test_strategy_consensus_requires_three_directional_votes(self):
        bars = [{"time": 100, "open": 100, "high": 106, "low": 98, "close": 104}]
        three_buys = [{"direction": 1}, {"direction": 1}, {"direction": 1}]
        two_buys = [{"direction": 1}, {"direction": 1}, {"direction": 0}]

        self.assertEqual(
            consensus_signal("XAUUSD", bars, three_buys)["bias"],
            "BULLISH_LONG",
        )
        self.assertIsNone(consensus_signal("XAUUSD", bars, two_buys))

    def test_strategy_timeframe_confirmation_accepts_either_timeframe(self):
        self.assertEqual(strategy._timeframe_confirmation(1, 0), 1)
        self.assertEqual(strategy._timeframe_confirmation(0, -1), -1)
        self.assertEqual(strategy._timeframe_confirmation(-1, -1), -1)
        self.assertEqual(strategy._timeframe_confirmation(1, -1), 0)

    def test_hourly_liquidity_confirmation_votes_without_m5_structure_swap(self):
        bars = [{"time": 0, "open": 10, "high": 12, "low": 9, "close": 11}]
        with (
            patch.object(strategy, "aggregate_hourly_bars", return_value=[{}]),
            patch.object(strategy, "_trend_direction", return_value=0),
            patch.object(strategy, "_trendline_break", return_value=0),
            patch.object(strategy, "_support_resistance_signal", return_value=0),
            patch.object(strategy, "_liquidity_sweep", side_effect=[1, 0]),
            patch.object(strategy, "_ema_signal", return_value=0),
        ):
            votes = strategy.analyze_strategy_votes(bars)

        liquidity_vote = next(vote for vote in votes if vote["name"] == "Liquidity")
        self.assertEqual(liquidity_vote["direction"], 1)

    def test_hourly_bars_include_only_full_m5_groups(self):
        bars = [
            {
                "time": 300 * index,
                "open": index,
                "high": index + 2,
                "low": index - 1,
                "close": index + 1,
            }
            for index in range(13)
        ]

        hourly = aggregate_hourly_bars(bars)

        self.assertEqual(len(hourly), 1)
        self.assertEqual(hourly[0]["high"], 13)
        self.assertEqual(hourly[0]["low"], -1)

    def test_doji_cannot_confirm_a_trend_or_liquidity_sweep(self):
        rising = [
            {"open": 10 + index, "high": 12 + index, "low": 9 + index, "close": 11 + index}
            for index in range(4)
        ]
        rising[-1] = {**rising[-1], "open": 14, "close": 14}
        self.assertEqual(strategy._trend_direction(rising), 0)

        sweep = [
            {"open": 10, "high": 11, "low": 9, "close": 10},
            {"open": 10, "high": 11, "low": 9, "close": 10},
            {"open": 10, "high": 11, "low": 8, "close": 10},
        ]
        self.assertEqual(strategy._liquidity_sweep(sweep, lookback=2), 0)

    def test_invalid_or_missing_strategy_file_fails_closed(self):
        with patch.object(strategy, "STRATEGY_FILE", Path("missing-strategy.txt")):
            with self.assertRaises(RuntimeError):
                load_strategy_config()
        with tempfile.TemporaryDirectory() as temp_dir:
            strategy_file = Path(temp_dir) / "strategy.txt"
            strategy_file.write_text("Timeframe: M15\n", encoding="utf-8")
            with patch.object(strategy, "STRATEGY_FILE", strategy_file):
                with self.assertRaises(RuntimeError):
                    load_strategy_config()

    def test_strategy_rejects_a_take_profit_other_than_two_r(self):
        strategy_text = strategy.STRATEGY_FILE.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temp_dir:
            strategy_file = Path(temp_dir) / "strategy.txt"
            strategy_file.write_text(
                strategy_text.replace("Take profit: 2R", "Take profit: 3R"),
                encoding="utf-8",
            )
            with patch.object(strategy, "STRATEGY_FILE", strategy_file):
                with self.assertRaises(RuntimeError):
                    load_strategy_config()

    def test_unsupported_strategy_instrument_is_rejected(self):
        with self.assertRaises(ValueError):
            detect_candle_signal("EURUSD", candles())

    def test_news_blackout_covers_thirty_minutes_before_and_after(self):
        now = datetime.now(timezone.utc).timestamp()
        with patch(
            "main.mt5_client.client.economic_calendar_events",
            return_value={
                "available": True,
                "message": "available",
                "events": [{"time": now + 20 * 60, "currency": "USD"}],
            },
        ):
            self.assertTrue(news_calendar_status("XAUUSD")["blocked"])
        with patch(
            "main.mt5_client.client.economic_calendar_events",
            return_value={
                "available": True,
                "message": "available",
                "events": [{"time": now + 40 * 60, "currency": "USD"}],
            },
        ):
            self.assertFalse(news_calendar_status("XAUUSD")["blocked"])


class RiskTests(unittest.TestCase):
    def test_rules_file_accepts_the_configured_lot_size(self):
        rules = risk.load_trade_rules()
        self.assertEqual(rules["lot_size"], 0.2)
        self.assertIn("all", {session.casefold() for session in rules["gold_sessions"]})

    def test_all_gold_session_rule_allows_all_sessions(self):
        self.assertTrue(risk.is_trading_session_allowed("XAUUSD", "Asia"))
        self.assertTrue(risk.is_trading_session_allowed("XAUUSD", "Offhours"))
        self.assertTrue(risk.is_trading_session_allowed("BTCUSD", "Asia"))

    def test_gold_session_rule_without_all_restricts_to_configured_sessions(self):
        with patch(
            "risk.load_trade_rules",
            return_value={"gold_sessions": ("London", "New York")},
        ):
            self.assertTrue(risk.is_trading_session_allowed("XAUUSD", "London"))
            self.assertFalse(risk.is_trading_session_allowed("XAUUSD", "Asia"))

    def test_rules_reject_nonfixed_volume_trade_limit_or_risk_reward(self):
        rules_text = risk.RULES_FILE.read_text(encoding="utf-8")
        invalid_rules = (
            ("Lot size: 0.2", "Lot size: 0.1"),
            ("Max open trades: 2", "Max open trades: 3"),
            ("Minimum risk/reward: 1:2", "Minimum risk/reward: 1:3"),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            rules_file = Path(temp_dir) / "rules.txt"
            for original, replacement in invalid_rules:
                rules_file.write_text(
                    rules_text.replace(original, replacement),
                    encoding="utf-8",
                )
                with patch.object(risk, "RULES_FILE", rules_file):
                    with self.assertRaises(RuntimeError):
                        risk.load_trade_rules()

    def test_size_respects_risk_cap_and_invalid_inputs(self):
        self.assertEqual(size_position(10000, 2000, 1990), 10.0)
        self.assertEqual(size_position(10000, 2000, 1990, 3), 0.0)
        self.assertEqual(size_position(10000, 2000, 2000), 0.0)

    def test_drawdown_kill_and_approval(self):
        candidate = {
            "instrument": "XAUUSD", "bias": "BULLISH_LONG",
            "confidence_score": 8, "spread_points": 10,
            "trade_plan": {
                "entry_price": 100, "stop_loss": 95,
                "take_profit_1": 105, "take_profit_2": 110,
                "risk_reward_ratio": 2,
            },
        }
        self.assertFalse(evaluate(candidate, 10000, daily_drawdown_pct=4)[0])
        self.assertTrue(evaluate(candidate, 10000)[0])
        single_target = {
            **candidate,
            "trade_plan": {
                **candidate["trade_plan"],
                "take_profit_1": 110,
                "take_profit_2": 110,
            },
        }
        self.assertTrue(evaluate(single_target, 10000)[0])
        invalid_rr = {**candidate, "trade_plan": {**candidate["trade_plan"], "take_profit_2": 107.5}}
        self.assertFalse(evaluate(invalid_rr, 10000)[0])

    def test_minimum_risk_reward_uses_the_final_target_after_partial_exit(self):
        rules = {
            "max_open_trades": 2,
            "max_daily_drawdown_pct": 4.0,
            "minimum_confidence": 7,
            "minimum_risk_reward": 2.0,
            "risk_pct": 1.0,
            "max_risk_pct": 2.0,
            "reject_duplicates": True,
            "gold_sessions": ("London", "New York"),
        }
        candidate = {
            "instrument": "BTCUSD",
            "bias": "BULLISH_LONG",
            "confidence_score": 8,
            "trade_plan": {
                "entry_price": 100,
                "stop_loss": 95,
                "take_profit_1": 105,
                "take_profit_2": 110,
            },
        }
        with patch("risk.load_trade_rules", return_value=rules):
            self.assertTrue(evaluate(candidate, 10000)[0])
            candidate["trade_plan"]["take_profit_2"] = 107.5
            self.assertFalse(evaluate(candidate, 10000)[0])


class PaperEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(db, "DB_PATH", Path(self.temp_dir.name) / "ledger.sqlite3")
        self.db_path_patch.start()
        db.initialize()

    def tearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def open_trade(self, signal_id="fixture-signal", quantity=2, target_1=105, target_2=110):
        return paper_engine.open_position(
            {
                "instrument": "XAUUSD",
                "bias": "BULLISH_LONG",
                "quantity": quantity,
                "trade_plan": {
                    "entry_price": 100,
                    "stop_loss": 95,
                    "take_profit_1": target_1,
                    "take_profit_2": target_2,
                },
            },
            signal_id,
            100,
        )

    def test_account_metrics_are_empty_without_executed_positions(self):
        metrics = paper_engine.account_metrics({"XAUUSD": 100})
        self.assertEqual(metrics["equity"], 10000)
        self.assertEqual(metrics["daily_pnl"], 0)
        self.assertIsNone(metrics["win_rate"])
        self.assertEqual(metrics["closed_trades"], 0)
        self.assertEqual(metrics["open_trades"], 0)

    def test_paper_execution_is_persisted_and_idempotent(self):
        first, created = self.open_trade()
        duplicate, duplicate_created = self.open_trade()
        self.assertTrue(created)
        self.assertFalse(duplicate_created)
        self.assertEqual(first["signal_id"], duplicate["signal_id"])
        self.assertEqual(len(db.open_paper_trades()), 1)

    def test_stop_wins_when_stop_and_target_hit_in_same_candle(self):
        position, _ = self.open_trade(quantity=1)
        result = paper_engine.advance_position(
            position, {"time": 101, "high": 116, "low": 94, "close": 105}
        )
        self.assertEqual(result["status"], "closed")
        self.assertEqual(result["close_reason"], "STOP_LOSS")
        self.assertEqual(result["realized_pnl"], -5)

    def test_managed_target_waits_two_minutes_while_stop_remains_active(self):
        position, _ = self.open_trade()
        early = paper_engine.advance_position(
            position, {"time": 219, "high": 106, "low": 99, "close": 105}
        )
        self.assertEqual(early["remaining_quantity"], 2)
        self.assertEqual(early["status"], "open")

        stopped = paper_engine.advance_position(
            position, {"time": 101, "high": 102, "low": 94, "close": 95}
        )
        self.assertEqual(stopped["status"], "closed")
        self.assertEqual(stopped["close_reason"], "STOP_LOSS")

    def test_tp1_closes_half_and_moves_remaining_stop_to_break_even(self):
        position, _ = self.open_trade()
        partial = paper_engine.advance_position(
            position, {"time": 220, "high": 106, "low": 99, "close": 105}
        )
        self.assertEqual(partial["status"], "open")
        self.assertEqual(partial["remaining_quantity"], 1)
        self.assertEqual(partial["stop_loss"], 100)
        self.assertEqual(partial["realized_pnl"], 5)

        closed = paper_engine.advance_position(
            partial, {"time": 221, "high": 102, "low": 99, "close": 100}
        )
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["close_reason"], "BREAK_EVEN")
        self.assertEqual(closed["realized_pnl"], 5)

    def test_one_r_and_two_r_in_one_bar_scale_out_then_close_remainder(self):
        position, _ = self.open_trade(target_1=110, target_2=110)
        closed = paper_engine.advance_position(
            position, {"time": 220, "high": 111, "low": 99, "close": 110}
        )
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["close_reason"], "TAKE_PROFIT_2")
        self.assertEqual(closed["remaining_quantity"], 0)
        self.assertEqual(closed["realized_pnl"], 15)

    def test_short_position_scales_out_at_one_r_and_moves_stop_to_entry(self):
        position, _ = paper_engine.open_position(
            {
                "instrument": "XAUUSD",
                "bias": "BEARISH_SHORT",
                "quantity": 2,
                "trade_plan": {
                    "entry_price": 100,
                    "stop_loss": 105,
                    "take_profit_1": 95,
                    "take_profit_2": 90,
                },
            },
            "short-fixture",
            100,
        )
        partial = paper_engine.advance_position(
            position, {"time": 220, "high": 101, "low": 94, "close": 95}
        )
        self.assertEqual(partial["remaining_quantity"], 1)
        self.assertEqual(partial["stop_loss"], 100)
        self.assertEqual(partial["realized_pnl"], 5)


class MT5OrderStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(db, "DB_PATH", Path(self.temp_dir.name) / "ledger.sqlite3")
        self.db_path_patch.start()
        db.initialize()

    def tearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_management_lookup_returns_all_placed_orders(self):
        request = {"volume": 0.2, "sl": 1990.0, "tp": 2020.0}
        db.claim_mt5_order("xauusd-100-bullish_long", "XAUUSD", "BUY", 0.2)
        db.update_mt5_order(
            "xauusd-100-bullish_long",
            {
                "status": "placed", "message": "Placed.", "ticket": 321,
                "fill_price": 2000.0, "request": request,
            },
        )
        db.claim_mt5_order("manual-123", "XAUUSD", "BUY", 0.1)
        db.update_mt5_order(
            "manual-123",
            {"status": "placed", "message": "Placed.", "request": request},
        )
        db.claim_mt5_order("xauusd-101-bearish_short", "XAUUSD", "SELL", 0.2)

        orders = db.mt5_orders_for_management()

        self.assertEqual(len(orders), 2)
        by_signal = {order["signal_id"]: order for order in orders}
        self.assertEqual(
            by_signal["xauusd-100-bullish_long"]["request"], request
        )
        self.assertIn("manual-123", by_signal)


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(db, "DB_PATH", Path(self.temp_dir.name) / "ledger.sqlite3")
        self.db_path_patch.start()
        db.initialize()
        self.bars = candles("XAUUSD")
        self.votes_patch = patch(
            "main.analyze_strategy_votes",
            return_value=[
                {"name": "Trend", "direction": 1, "status": "complete", "data": {}},
                {"name": "Support/Resistance", "direction": 1, "status": "complete", "data": {}},
                {"name": "Candle Confirmation", "direction": 1, "status": "complete", "data": {}},
                {"name": "Trendline", "direction": 0, "status": "skipped", "data": {}},
                {"name": "EMA", "direction": 0, "status": "skipped", "data": {}},
                {"name": "Liquidity", "direction": 0, "status": "skipped", "data": {}},
            ],
        )
        self.votes_patch.start()
        self.news_patch = patch(
            "main.news_calendar_status",
            return_value={
                "available": True,
                "blocked": False,
                "message": "No USD news is within the 30-minute blackout window.",
                "events": [],
            },
        )
        self.news_patch.start()
        self.session_patch = patch("main.current_session", return_value="New York")
        self.session_patch.start()

    def tearDown(self):
        self.session_patch.stop()
        self.news_patch.stop()
        self.votes_patch.stop()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_analysis_only_cycle_does_not_create_paper_position(self):
        with patch("backend.main.candles", return_value=self.bars):
            result = run_cycle("XAUUSD", execute_paper=False, persist=False)
        self.assertIn(result.decision, ("SIGNAL_APPROVED", "VETOED"))
        self.assertEqual(len(db.paper_trades()), 0)

    def test_demo_cycle_opens_one_guardian_approved_position(self):
        with patch("backend.main.candles", return_value=self.bars):
            result = run_cycle("XAUUSD", execute_paper=True, persist=False)
            duplicate = run_cycle("XAUUSD", execute_paper=True, persist=False)
        self.assertEqual(result.decision, "PAPER_TRADE")
        self.assertEqual(duplicate.decision, "VETOED")
        self.assertEqual(len(db.paper_trades()), 1)
        stored_trade = db.paper_trades()[0]
        self.assertEqual(stored_trade["entry_time"], self.bars[-1]["time"] + 300)
        self.assertEqual(stored_trade["last_processed_time"], self.bars[-1]["time"])
        strategy_names = {
            "Trend", "Trendline", "Support/Resistance", "EMA",
            "Liquidity", "Candle Confirmation", "News Filter",
        }
        self.assertTrue(strategy_names.issubset({item.name for item in result.agents}))
        guardian = next(agent for agent in result.agents if agent.name == "AEGIS")
        executioner = next(agent for agent in result.agents if agent.name == "Executioner")
        self.assertTrue(guardian.data["approved"])
        self.assertEqual(executioner.status, "complete")
        plan = result.candidate.trade_plan
        risk = abs(plan.entry_price - plan.stop_loss)
        self.assertAlmostEqual(abs(plan.take_profit_1 - plan.entry_price), risk)
        self.assertAlmostEqual(abs(plan.take_profit_2 - plan.entry_price), 2 * risk)
        self.assertEqual(db.paper_trades()[0]["quantity"], 0.2)

    def test_missing_news_calendar_blocks_xauusd(self):
        with patch(
            "main.news_calendar_status",
            return_value={
                "available": False,
                "blocked": True,
                "message": "MT5 calendar unavailable.",
                "events": [],
            },
        ):
            result = run_cycle("XAUUSD", execute_paper=True, persist=False)

        self.assertEqual(result.decision, "NO_TRADE")
        news_agent = next(item for item in result.agents if item.name == "News Filter")
        self.assertEqual(news_agent.status, "veto")
        self.assertEqual(len(db.paper_trades()), 0)

    def test_mt5_execution_cannot_enable_without_news_calendar(self):
        demo_status = {
            "connected": True,
            "account_mode": "DEMO",
            "trade_allowed": True,
            "terminal_trade_allowed": True,
        }
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.mt5_client.client.status", return_value=demo_status),
            patch("main.mt5_client.client.market_candles", return_value=self.bars),
            patch(
                "main.news_calendar_status",
                return_value={
                    "available": False,
                    "blocked": True,
                    "message": "MT5 calendar unavailable.",
                    "events": [],
                },
            ),
        ):
            with self.assertRaises(HTTPException) as error:
                set_execution(ExecutionToggle(enabled=True))

        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("news calendar is unavailable", error.exception.detail)
        self.assertEqual(db.get_setting("mt5_execution_enabled", "false"), "false")

    def test_bitcoin_demo_cycle_opens_a_paper_position(self):
        bars = candles("BTCUSD")
        with patch("backend.main.candles", return_value=bars):
            result = run_cycle("BTCUSD", execute_paper=True, persist=False)

        self.assertEqual(result.instrument, "BTCUSD")
        self.assertEqual(result.decision, "PAPER_TRADE")
        self.assertEqual(db.paper_trades()[0]["instrument"], "BTCUSD")

    def test_synthetic_replay_cannot_submit_an_mt5_order(self):
        with (
            patch("backend.main.candles", return_value=self.bars),
            patch("backend.main.mt5_execution_enabled", return_value=True),
            patch("backend.main.mt5_client.client.market_candles", return_value=[]),
            patch(
                "main.news_calendar_status",
                return_value={
                    "available": True, "blocked": False,
                    "message": "No USD news.", "events": [],
                },
            ),
            patch("backend.main.mt5_client.client.place_market_order") as send_order,
        ):
            result = run_cycle("XAUUSD", execute_mt5=True, persist=False)

        self.assertEqual(result.decision, "VETOED")
        self.assertIn("synthetic data", result.reason)
        send_order.assert_not_called()

    def test_mt5_order_uses_candle_color_wick_stop_and_two_r_target(self):
        bars = [
            {"time": 100, "open": 100, "high": 106, "low": 98, "close": 104}
        ]
        context = {
            "ready": True,
            "message": "Demo account ready.",
            "entry_price": 105.0,
            "digits": 2,
            "equity": 10000.0,
            "open_trades": 0,
            "daily_drawdown_pct": 0.0,
            "spread_points": 10.0,
            "quantity": 0.2,
        }
        order_result = {"status": "placed", "message": "Order placed."}
        with (
            patch("backend.main.mt5_execution_enabled", return_value=True),
            patch("backend.main.market_prices", return_value={"XAUUSD": 105.0}),
            patch(
                "main.news_calendar_status",
                return_value={
                    "available": True, "blocked": False,
                    "message": "No USD news.", "events": [],
                },
            ),
            patch(
                "backend.main.mt5_client.client.execution_context",
                return_value=context,
            ) as execution_context,
            patch(
                "backend.main.mt5_client.client.place_market_order",
                return_value=order_result,
            ) as place_order,
        ):
            result = run_cycle(
                "XAUUSD", execute_mt5=True, persist=False, bars_override=bars
            )

        self.assertEqual(result.decision, "MT5_TRADE")
        self.assertEqual(result.candidate.bias, "BULLISH_LONG")
        self.assertEqual(result.candidate.trade_plan.stop_loss, 98)
        self.assertEqual(result.candidate.trade_plan.take_profit_1, 112)
        self.assertEqual(result.candidate.trade_plan.take_profit_2, 119)
        execution_context.assert_called_once_with(
            "XAUUSD", "BULLISH_LONG", 98.0, risk_pct=1.0, fixed_volume=0.2
        )
        self.assertEqual(place_order.call_args.args[2:6], (0.2, 98.0, 119.0, result.signal_id))
        self.assertEqual(place_order.call_args.kwargs["risk_pct"], 1.0)

    def test_mt5_order_claim_is_idempotent(self):
        self.assertTrue(db.claim_mt5_order("signal-1", "XAUUSD", "BUY", 0.01))
        self.assertFalse(db.claim_mt5_order("signal-1", "XAUUSD", "BUY", 0.01))
        self.assertTrue(db.has_mt5_order("signal-1"))

    def test_demo_execution_requires_gold_candles_but_not_bitcoin(self):
        demo_status = {
            "connected": True,
            "account_mode": "DEMO",
            "trade_allowed": True,
            "terminal_trade_allowed": True,
        }
        with (
            patch("backend.main.PUBLIC_MODE", False),
            patch("backend.main.mt5_client.client.status", return_value=demo_status),
            patch(
                "backend.main.mt5_client.client.market_candles",
                return_value=self.bars,
            ) as market_candles,
        ):
            result = set_execution(ExecutionToggle(enabled=True))

        self.assertTrue(result["enabled"])
        self.assertEqual(db.get_setting("mt5_execution_enabled"), "true")
        market_candles.assert_called_once_with("XAUUSD")

    def test_mt5_execution_cannot_enable_when_account_is_disconnected(self):
        disconnected = {
            "connected": False,
            "account_mode": "PAPER",
            "trade_allowed": False,
            "terminal_trade_allowed": False,
        }
        with patch("backend.main.mt5_client.client.status", return_value=disconnected):
            with self.assertRaises(HTTPException) as error:
                set_execution(ExecutionToggle(enabled=True))

        self.assertEqual(error.exception.status_code, 409)

    def test_kill_switch_veto_prevents_demo_execution(self):
        with (
            patch("backend.main.candles", return_value=self.bars),
            patch("backend.main.killed", True),
            patch(
                "main.news_calendar_status",
                return_value={
                    "available": True, "blocked": False,
                    "message": "No USD news.", "events": [],
                },
            ),
        ):
            result = run_cycle("XAUUSD", execute_paper=True, persist=False)
        self.assertEqual(result.decision, "VETOED")
        self.assertEqual(len(db.paper_trades()), 0)

    def test_mt5_scan_logs_trade_and_no_trade_outcomes(self):
        cases = (
            ("NO_TRADE", None, [], "NO AGENT CONSENSUS / NO TRADE"),
            (
                "VETOED",
                object(),
                [SimpleNamespace(name="Executioner", summary="Risk limit reached.")],
                "AGENT CONSENSUS FOUND, NO TRADE",
            ),
            (
                "MT5_TRADE",
                object(),
                [SimpleNamespace(name="Executioner", summary="Ticket #123 placed.")],
                "TRADE PLACED",
            ),
        )
        for decision, candidate, agents, expected in cases:
            with self.subTest(decision=decision), self.assertLogs("quant-pilot", level="INFO") as logs:
                _log_mt5_cycle_result(
                    "XAUUSD",
                    1_700_000_000,
                    SimpleNamespace(
                        decision=decision,
                        candidate=candidate,
                        agents=agents,
                        reason="No setup found.",
                    ),
                )
            self.assertIn(expected, logs.output[0])


class SchemaTests(unittest.TestCase):
    def test_candidate_schema_rejects_out_of_range_confidence(self):
        with self.assertRaises(ValueError):
            Candidate(instrument="XAUUSD", bias="NO_TRADE", confidence_score=11,
                      strategy_name="previous_candle_color", strategy_details={},
                      trade_plan={"entry_price": 1, "stop_loss": 1, "take_profit_1": 1,
                                  "take_profit_2": 1, "risk_reward_ratio": 2},
                      reasoning="test", invalidation_conditions=[])


class TradeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(
            db, "DB_PATH", Path(self.temp_dir.name) / "history.sqlite3"
        )
        self.db_path_patch.start()
        db.initialize()

    def tearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def add_closed_trade(self, signal_id, opened_at):
        paper_engine.open_position(
            {
                "instrument": "XAUUSD",
                "bias": "BULLISH_LONG",
                "quantity": 1,
                "trade_plan": {
                    "entry_price": 100,
                    "stop_loss": 95,
                    "take_profit_1": 110,
                    "take_profit_2": 115,
                },
            },
            signal_id,
            100,
        )
        connection = sqlite3.connect(db.DB_PATH)
        try:
            connection.execute(
                """UPDATE paper_trades SET opened_at=?, status='closed',
                    realized_pnl=10, close_price=110, close_reason='TAKE_PROFIT_1',
                    closed_at='2024-01-15T13:00:00+00:00'
                    WHERE signal_id=?""",
                (opened_at, signal_id),
            )
            connection.commit()
        finally:
            connection.close()

    def test_date_filtered_history_and_excel_export(self):
        self.add_closed_trade("in-range", "2024-01-15T12:00:00+00:00")
        self.add_closed_trade("out-of-range", "2024-02-01T12:00:00+00:00")
        with TestClient(app) as client:
            response = client.get(
                "/api/trade-history",
                params={"from_date": "2024-01-01", "to_date": "2024-01-31"},
            )
            self.assertEqual(response.status_code, 200)
            rows = response.json()
            self.assertEqual([row["signal_id"] for row in rows], ["in-range"])
            self.assertEqual(rows[0]["realized_pnl"], 10)
            self.assertEqual(rows[0]["close_price"], 110)
            self.assertEqual(rows[0]["closed_at"], "2024-01-15T13:00:00+00:00")

            export = client.get(
                "/api/trade-history.xlsx",
                params={"from_date": "2024-01-01", "to_date": "2024-01-31"},
            )
        self.assertEqual(export.status_code, 200)
        self.assertEqual(
            export.headers["content-type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        workbook = load_workbook(BytesIO(export.content), read_only=True)
        try:
            worksheet = workbook.active
            self.assertEqual(worksheet["A1"].value, "Signal ID")
            self.assertEqual(worksheet["P2"].value, 10)
            self.assertEqual(worksheet["A2"].value, "in-range")
            self.assertEqual(worksheet.max_row, 2)
        finally:
            workbook.close()

    def test_reversed_date_range_is_rejected(self):
        with TestClient(app) as client:
            response = client.get(
                "/api/trade-history",
                params={"from_date": "2024-02-01", "to_date": "2024-01-01"},
            )
        self.assertEqual(response.status_code, 422)


class LiveChartApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(
            db, "DB_PATH", Path(self.temp_dir.name) / "live-chart.sqlite3"
        )
        self.db_path_patch.start()
        db.initialize()

    def tearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_chart_api_returns_mt5_bars_for_selected_interval(self):
        bars = [
            {"time": 100, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 5}
        ]
        with patch(
            "main.mt5_client.client.market_chart_candles_with_error",
            return_value=(bars, None),
        ) as market_chart, TestClient(app) as client:
            response = client.get("/api/live-chart/XAUUSD?interval=15")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "MT5")
        self.assertEqual(response.json()["bars"], bars)
        self.assertFalse(response.json()["has_more"])
        market_chart.assert_called_once_with("XAUUSD", "15", 500, 0)

    def test_chart_api_requests_older_history_without_overwriting_live_price(self):
        bars = [
            {"time": 100, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 5}
        ]
        with patch(
            "main.mt5_client.client.market_chart_candles_with_error",
            return_value=(bars, None),
        ) as market_chart, TestClient(app) as client:
            response = client.get("/api/live-chart/XAUUSD?interval=15&count=500&start=500")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["price"])
        self.assertFalse(response.json()["has_more"])
        market_chart.assert_called_once_with("XAUUSD", "15", 500, 500)

    def test_chart_api_surfaces_mt5_data_error(self):
        with patch(
            "main.mt5_client.client.market_chart_candles_with_error",
            return_value=([], "MT5 returned no 5-minute candles for XAUUSD."),
        ), TestClient(app) as client:
            response = client.get("/api/live-chart/XAUUSD")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["detail"],
            "MT5 returned no 5-minute candles for XAUUSD.",
        )

    def test_chart_api_rejects_out_of_range_history_requests(self):
        with self.assertRaises(HTTPException) as error:
            live_chart("XAUUSD", count=1001)

        self.assertEqual(error.exception.status_code, 422)

    def test_bitcoin_candles_and_backtest_are_supported(self):
        with TestClient(app) as client:
            candles_response = client.get("/api/candles/BTCUSD")
            backtest_response = client.get("/api/backtest/BTCUSD")

        self.assertEqual(candles_response.status_code, 200)
        self.assertEqual(len(candles_response.json()), 120)
        self.assertEqual(backtest_response.status_code, 200)
        self.assertEqual(backtest_response.json()["instrument"], "BTCUSD")

    def test_unsupported_instrument_is_rejected(self):
        with TestClient(app) as client:
            response = client.get("/api/candles/EURUSD")

        self.assertEqual(response.status_code, 404)

    def test_public_mode_disables_live_mt5_chart_data(self):
        with patch("main.PUBLIC_MODE", True), patch(
            "main.mt5_client.client.market_chart_candles_with_error"
        ) as market_chart:
            with self.assertRaises(HTTPException) as error:
                live_chart("XAUUSD")

        self.assertEqual(error.exception.status_code, 503)
        market_chart.assert_not_called()


class ManualOrderApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(
            db, "DB_PATH", Path(self.temp_dir.name) / "manual-orders.sqlite3"
        )
        self.db_path_patch.start()
        db.initialize()
        self.news_patch = patch(
            "main.news_calendar_status",
            return_value={
                "available": True,
                "blocked": False,
                "message": "No USD news is within the 30-minute blackout window.",
                "events": [],
            },
        )
        self.news_patch.start()
        self.bars_patch = patch(
            "main.mt5_client.client.market_candles",
            return_value=[
                {
                    "time": 300 * index,
                    "open": 1995,
                    "high": 2005,
                    "low": 1990,
                    "close": 2000,
                }
                for index in range(30)
            ],
        )
        self.bars_patch.start()
    def tearDown(self):
        self.bars_patch.stop()
        self.news_patch.stop()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_manual_order_submits_and_logs_without_enabling_auto_strategy(self):
        context = {
            "ready": True,
            "message": "Demo account ready.",
            "entry_price": 2000.0,
            "stop_loss": 1990.0,
            "take_profit": 2020.0,
            "digits": 2,
            "spread_points": 10,
            "open_trades": 0,
            "daily_drawdown_pct": 0,
            "quantity": 0.1,
        }
        order_result = {
            "status": "placed",
            "message": "MT5 demo order placed · Ticket #123.",
            "ticket": 123,
            "fill_price": 2001.0,
            "retcode": 10009,
            "request": {"price": 2000.0, "sl": 1990.0, "tp": 0.0},
        }
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.killed", False),
            patch(
                "main.mt5_client.client.execution_context",
                return_value=context,
            ) as execution_context,
            patch(
                "main.mt5_client.client.place_market_order",
                return_value=order_result,
            ) as place_market_order,
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/manual-order",
                json={
                    "instrument": "XAUUSD",
                    "side": "BUY",
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["ticket"], 123)
        self.assertEqual(response.json()["volume"], 0.2)
        execution_context.assert_called_once_with(
            "XAUUSD",
            "BULLISH_LONG",
            1990.0,
            risk_pct=1.0,
            fixed_volume=0.2,
        )
        self.assertEqual(place_market_order.call_args.args[2:5], (0.2, 1990.0, 2020.0))
        place_market_order.assert_called_once()
        self.assertEqual(db.get_setting("mt5_execution_enabled", "false"), "false")
        logged_order = db.mt5_order_log()[0]
        self.assertEqual(logged_order["status"], "placed")
        self.assertEqual(logged_order["side"], "BUY")
        self.assertEqual(logged_order["ticket"], 123)

    def test_manual_order_does_not_require_agent_votes_or_strategy_history(self):
        context = {
            "ready": True,
            "message": "Demo account ready.",
            "entry_price": 2000.0,
            "stop_loss": 1990.0,
            "take_profit": 2015.0,
            "digits": 2,
            "spread_points": 10,
            "open_trades": 0,
            "daily_drawdown_pct": 0,
            "quantity": 0.1,
        }
        order_result = {
            "status": "placed",
            "message": "MT5 demo order placed · Ticket #456.",
            "ticket": 456,
            "fill_price": 2000.0,
            "retcode": 10009,
        }
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.killed", False),
            patch(
                "main.mt5_client.client.market_candles",
                return_value=[{
                    "time": 9000, "open": 1995, "high": 2005,
                    "low": 1990, "close": 2000,
                }],
            ),
            patch(
                "main.analyze_strategy_votes",
                side_effect=AssertionError("Manual orders must not require agent votes."),
            ),
            patch("main.mt5_client.client.execution_context", return_value=context),
            patch(
                "main.mt5_client.client.place_market_order",
                return_value=order_result,
            ) as place_market_order,
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/manual-order",
                json={
                    "instrument": "XAUUSD",
                    "side": "BUY",
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["ticket"], 456)
        place_market_order.assert_called_once()
        self.assertEqual(place_market_order.call_args.args[1], "BULLISH_LONG")

    def test_manual_xauusd_order_is_blocked_without_news_calendar(self):
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.killed", False),
            patch(
                "main.news_calendar_status",
                return_value={
                    "available": False,
                    "blocked": True,
                    "message": "MT5 calendar unavailable.",
                    "events": [],
                },
            ),
            patch("main.mt5_client.client.execution_context") as execution_context,
            patch("main.mt5_client.client.place_market_order") as place_market_order,
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/manual-order",
                json={"instrument": "XAUUSD", "side": "BUY"},
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("calendar unavailable", response.json()["detail"])
        execution_context.assert_not_called()
        place_market_order.assert_not_called()

    def test_manual_order_levels_endpoint_returns_live_fixed_lot_plan(self):
        context = {
            "ready": True,
            "message": "Demo account ready.",
            "entry_price": 2000.0,
            "stop_loss": 1990.0,
            "take_profit": 2020.0,
            "digits": 2,
            "quantity": 0.1,
            "risk_amount": 100.0,
            "open_trades": 0,
            "daily_drawdown_pct": 0.0,
        }
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.killed", False),
            patch("main.mt5_client.client.execution_context", return_value=context),
            TestClient(app) as client,
        ):
            response = client.get(
                "/api/manual-order-levels",
                params={"instrument": "XAUUSD", "side": "BUY"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["volume"], 0.2)
        self.assertEqual(response.json()["stop_loss"], 1990.0)
        self.assertEqual(response.json()["take_profit"], 2020.0)

    def test_manual_order_respects_kill_switch(self):
        with (
            patch("main.PUBLIC_MODE", False),
            patch.dict(os.environ, {"MT5_MODE": "demo_only"}),
            patch("main.killed", True),
            patch("main.mt5_client.client.execution_context") as execution_context,
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/manual-order",
                json={
                    "instrument": "XAUUSD",
                    "side": "SELL",
                },
            )

        self.assertEqual(response.status_code, 409)
        execution_context.assert_not_called()


class LiveAccountMetricsApiTests(unittest.TestCase):
    def test_demo_status_prefers_live_broker_metrics(self):
        paper_metrics = {
            "mode": "PAPER",
            "initial_balance": 10000,
            "equity": 10000,
            "daily_pnl": 0,
            "realized_pnl": 0,
            "unrealized_pnl": 0,
            "win_rate": None,
            "closed_trades": 0,
            "open_trades": 0,
            "open_risk": 0,
            "open_risk_pct": 0,
            "drawdown_pct": 0,
            "daily_drawdown_pct": 0,
            "killed": False,
        }
        live_metrics = {
            "ready": True,
            "mode": "MT5_DEMO",
            "equity": 12000,
            "daily_pnl": 42,
            "realized_pnl": 100,
            "unrealized_pnl": -8,
            "win_rate": 60,
            "closed_trades": 5,
            "open_trades": 1,
            "open_risk": 25,
            "open_risk_pct": 0.21,
            "daily_drawdown_pct": 0,
        }
        demo_status = {"connected": True, "account_mode": "DEMO"}
        with (
            patch("main.PUBLIC_MODE", False),
            patch("main.market_prices", return_value={"XAUUSD": 2000, "BTCUSD": 50000}),
            patch("main.paper_engine.process_bars"),
            patch("main.paper_engine.account_metrics", return_value=paper_metrics),
            patch("main.mt5_execution_enabled", return_value=False),
            patch("main.mt5_client.client.status", return_value=demo_status),
            patch("main.mt5_client.client.live_account_metrics", return_value=live_metrics),
        ):
            result = account_status()

        self.assertEqual(result["metrics_source"], "MT5")
        self.assertEqual(result["mode"], "MT5_DEMO")
        self.assertEqual(result["daily_pnl"], 42)
        self.assertEqual(result["win_rate"], 60)
        self.assertEqual(result["open_risk"], 25)


class PublicDeploymentTests(unittest.TestCase):
    def test_public_mode_cannot_enable_mt5_orders(self):
        with patch("backend.main.PUBLIC_MODE", True), patch(
            "backend.main.mt5_client.client.status"
        ) as account_status:
            with self.assertRaises(HTTPException) as error:
                set_execution(ExecutionToggle(enabled=True))

        self.assertEqual(error.exception.status_code, 409)
        account_status.assert_not_called()

    def test_public_mode_ignores_a_stored_mt5_enabled_flag(self):
        with patch("backend.main.PUBLIC_MODE", True), patch(
            "backend.main.db.get_setting", return_value="true"
        ):
            self.assertFalse(mt5_execution_enabled())

    def test_session_cookie_detects_tampering_and_expiration(self):
        with patch("backend.main.AUTH_USERNAME", "desk"), patch(
            "backend.main.SESSION_SECRET", "s" * 40
        ):
            cookie, expires = _new_session_cookie()
            self.assertTrue(_session_cookie_valid(cookie))
            self.assertFalse(_session_cookie_valid(cookie[:-1] + "0"))
            with patch("backend.main.time.time", return_value=expires):
                self.assertFalse(_session_cookie_valid(cookie))

    def test_public_api_requires_login_and_refuses_mt5_execution(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("backend.main.PUBLIC_MODE", True),
                patch("backend.main.AUTH_USERNAME", "desk"),
                patch("backend.main.AUTH_PASSWORD", "long-test-password"),
                patch("backend.main.SESSION_SECRET", "s" * 40),
                patch.object(db, "DB_PATH", Path(temp_dir) / "public.sqlite3"),
            ):
                db.initialize()
                with TestClient(app, base_url="https://testserver") as client:
                    preflight = client.options(
                        "/api/auth/status",
                        headers={
                            "Origin": "https://dhruv-bot-frontend.vercel.app",
                            "Access-Control-Request-Method": "GET",
                        },
                    )
                    self.assertEqual(
                        preflight.headers["access-control-allow-origin"],
                        "https://dhruv-bot-frontend.vercel.app",
                    )
                    self.assertEqual(
                        preflight.headers["access-control-allow-credentials"],
                        "true",
                    )
                    self.assertEqual(client.get("/api/status").status_code, 401)
                    with self.assertRaises(WebSocketDisconnect):
                        with client.websocket_connect("/ws"):
                            pass
                    failed_login = client.post(
                        "/api/auth/login",
                        json={"username": "desk", "password": "wrong"},
                    )
                    self.assertEqual(failed_login.status_code, 401)
                    login = client.post(
                        "/api/auth/login",
                        json={"username": "desk", "password": "long-test-password"},
                    )
                    self.assertEqual(login.status_code, 200)
                    self.assertTrue(client.cookies.get("qp_session"))
                    self.assertIn("samesite=none", login.headers["set-cookie"].lower())
                    self.assertIn("; secure", login.headers["set-cookie"].lower())
                    self.assertEqual(
                        client.get("/api/status").json()["mt5"]["connected"],
                        False,
                    )
                    self.assertEqual(
                        client.post("/api/execution", json={"enabled": True}).status_code,
                        409,
                    )
                    with client.websocket_connect("wss://testserver/ws") as websocket:
                        self.assertEqual(
                            websocket.receive_json()["type"],
                            "agent_cycle",
                        )


if __name__ == "__main__":
    unittest.main()
