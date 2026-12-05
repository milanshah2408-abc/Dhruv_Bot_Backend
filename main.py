"""Demo-first Quant Pilot API with an explicit, persistent paper executor."""

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import sqlite3
import threading
import time
from uuid import uuid4
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncGenerator, Literal

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles

if __package__:
    from . import db, mt5_client, paper_engine
    from .demo_data import candles
    from .instruments import SUPPORTED_INSTRUMENTS
    from .models import AgentResult, Candidate, CycleResponse, TradePlan
    from .risk import evaluate, is_trading_session_allowed, load_trade_rules
    from .strategy import (
        analyze_strategy_votes,
        build_trade_plan,
        consensus_signal,
        current_session,
        load_strategy_config,
    )
else:
    import db
    import mt5_client
    import paper_engine
    from demo_data import candles
    from instruments import SUPPORTED_INSTRUMENTS
    from models import AgentResult, Candidate, CycleResponse, TradePlan
    from risk import evaluate, is_trading_session_allowed, load_trade_rules
    from strategy import (
        analyze_strategy_votes,
        build_trade_plan,
        consensus_signal,
        current_session,
        load_strategy_config,
    )

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("quant-pilot")
PUBLIC_MODE = os.getenv("QP_PUBLIC_MODE", "false").strip().lower() == "true"
AUTH_USERNAME = os.getenv("QP_AUTH_USERNAME", "")
AUTH_PASSWORD = os.getenv("QP_AUTH_PASSWORD", "")
SESSION_SECRET = os.getenv("QP_SESSION_SECRET", "")
SESSION_COOKIE = "qp_session"
SESSION_SECONDS = 12 * 60 * 60
PUBLIC_MT5_STATUS = {
    "connected": False,
    "read_only": True,
    "account_mode": "PAPER",
    "balance": None,
    "equity": None,
    "currency": None,
    "server": None,
    "company": None,
    "trade_allowed": False,
    "terminal_trade_allowed": False,
    "message": "Public dashboard mode: broker connections and order entry are disabled.",
}


def _session_cookie_valid(value: str | None) -> bool:
    if not value or not SESSION_SECRET or not AUTH_USERNAME:
        return False
    try:
        expires_text, supplied_signature = value.split(".", 1)
        expires = int(expires_text)
    except (ValueError, TypeError):
        return False
    if expires <= int(time.time()):
        return False
    payload = f"{AUTH_USERNAME}:{expires}".encode()
    expected_signature = hmac.new(
        SESSION_SECRET.encode(), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(supplied_signature, expected_signature)


def _new_session_cookie() -> tuple[str, int]:
    expires = int(time.time()) + SESSION_SECONDS
    payload = f"{AUTH_USERNAME}:{expires}".encode()
    signature = hmac.new(SESSION_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return f"{expires}.{signature}", expires


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    global execution_task
    if PUBLIC_MODE and (
        not AUTH_USERNAME
        or not AUTH_PASSWORD
        or len(SESSION_SECRET) < 32
    ):
        raise RuntimeError(
            "Public mode requires QP_AUTH_USERNAME, QP_AUTH_PASSWORD, "
            "and a QP_SESSION_SECRET of at least 32 characters."
        )
    execution_task = asyncio.create_task(_mt5_execution_loop())
    try:
        yield
    finally:
        if execution_task is not None:
            execution_task.cancel()
            try:
                await execution_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="QUANT PILOT",
    version="1.1.0",
    lifespan=lifespan,
    docs_url=None if PUBLIC_MODE else "/docs",
    openapi_url=None if PUBLIC_MODE else "/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://dhruv-bot-frontend.vercel.app",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)
db.initialize()
killed = False
latest: dict[str, CycleResponse] = {}
execution_task: asyncio.Task | None = None
execution_lock = threading.RLock()


@app.middleware("http")
async def protect_public_api(request: Request, call_next: Any) -> Response:
    if (
        PUBLIC_MODE
        and request.url.path.startswith("/api/")
        and request.url.path not in {
            "/api/auth/status",
            "/api/auth/login",
            "/api/auth/logout",
        }
        and not _session_cookie_valid(request.cookies.get(SESSION_COOKIE))
    ):
        return Response(
            content='{"detail":"Authentication required."}',
            status_code=401,
            media_type="application/json",
        )
    return await call_next(request)


def _paper_trade_history(
    from_date: date | None,
    to_date: date | None,
) -> list[dict[str, Any]]:
    if from_date and to_date and from_date > to_date:
        raise HTTPException(
            status_code=422,
            detail="from_date must be on or before to_date.",
        )

    marks = market_prices()
    history = []
    for trade in db.paper_trades(limit=None):
        opened_at = trade["opened_at"]
        opened_date = date.fromisoformat(opened_at[:10])
        if from_date and opened_date < from_date:
            continue
        if to_date and opened_date > to_date:
            continue

        direction = 1 if trade["bias"] == "BULLISH_LONG" else -1
        mark_price = marks.get(trade["instrument"], trade["entry_price"])
        unrealized_pnl = (
            (mark_price - trade["entry_price"])
            * trade["remaining_quantity"]
            * direction
            if trade["status"] == "open"
            else 0.0
        )
        history.append(
            {
                "signal_id": trade["signal_id"],
                "instrument": trade["instrument"],
                "side": "LONG" if direction == 1 else "SHORT",
                "status": trade["status"],
                "opened_at": opened_at,
                "closed_at": trade["closed_at"],
                "quantity": trade["quantity"],
                "remaining_quantity": trade["remaining_quantity"],
                "entry_price": trade["entry_price"],
                "initial_stop_loss": trade["initial_stop_loss"],
                "stop_loss": trade["stop_loss"],
                "take_profit_1": trade["take_profit_1"],
                "take_profit_2": trade["take_profit_2"],
                "close_price": trade["close_price"],
                "close_reason": trade["close_reason"],
                "realized_pnl": trade["realized_pnl"],
                "unrealized_pnl": unrealized_pnl,
                "total_pnl": trade["realized_pnl"] + unrealized_pnl,
            }
        )
    return history


def _trade_history_workbook(history: list[dict[str, Any]]) -> BytesIO:
    headers = [
        "Signal ID",
        "Instrument",
        "Side",
        "Status",
        "Opened at (UTC)",
        "Closed at (UTC)",
        "Quantity",
        "Remaining quantity",
        "Entry price",
        "Initial stop loss",
        "Current stop loss",
        "Take profit 1",
        "Take profit 2",
        "Exit price",
        "Close reason",
        "Realized P/L",
        "Unrealized P/L",
        "Total P/L",
    ]
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Paper trade history"
    worksheet.append(headers)
    for cell in worksheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="26324A")

    keys = [
        "signal_id",
        "instrument",
        "side",
        "status",
        "opened_at",
        "closed_at",
        "quantity",
        "remaining_quantity",
        "entry_price",
        "initial_stop_loss",
        "stop_loss",
        "take_profit_1",
        "take_profit_2",
        "close_price",
        "close_reason",
        "realized_pnl",
        "unrealized_pnl",
        "total_pnl",
    ]
    for trade in history:
        worksheet.append([trade[key] for key in keys])
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    for column in worksheet.columns:
        width = max(len(str(cell.value or "")) for cell in column)
        worksheet.column_dimensions[column[0].column_letter].width = min(
            max(width + 2, 12), 32
        )

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


class LoginRequest(BaseModel):
    username: str
    password: str


class ExecutionToggle(BaseModel):
    enabled: bool


class ManualOrderRequest(BaseModel):
    instrument: str = "XAUUSD"
    side: Literal["BUY", "SELL"]


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict:
    return {
        "required": PUBLIC_MODE,
        "authenticated": (
            not PUBLIC_MODE
            or _session_cookie_valid(request.cookies.get(SESSION_COOKIE))
        ),
    }


@app.post("/api/auth/login")
def auth_login(credentials: LoginRequest, response: Response) -> dict:
    if not PUBLIC_MODE:
        return {"authenticated": True}
    if not (
        hmac.compare_digest(credentials.username, AUTH_USERNAME)
        and hmac.compare_digest(credentials.password, AUTH_PASSWORD)
    ):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    value, expires = _new_session_cookie()
    response.set_cookie(
        SESSION_COOKIE,
        value,
        max_age=SESSION_SECONDS,
        expires=expires,
        httponly=True,
        secure=PUBLIC_MODE,
        samesite="none" if PUBLIC_MODE else "strict",
        path="/",
    )
    return {"authenticated": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response) -> dict:
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=PUBLIC_MODE,
        samesite="none" if PUBLIC_MODE else "strict",
        path="/",
    )
    return {"authenticated": False}


def mt5_execution_enabled() -> bool:
    return (
        not PUBLIC_MODE
        and db.get_setting("mt5_execution_enabled", "false").lower() == "true"
    )


def agent(
    name: str,
    status: str,
    summary: str,
    data: dict | None = None,
    confidence: float = 0.0,
    started: float | None = None,
) -> AgentResult:
    return AgentResult(
        name=name,
        status=status,
        summary=summary,
        data=data or {},
        confidence=confidence,
        latency_ms=int((time.perf_counter() - started) * 1000) if started else 0,
    )


def market_prices() -> dict[str, float]:
    return {
        instrument: candles(instrument)[-1]["close"]
        for instrument in SUPPORTED_INSTRUMENTS
    }


def market_candles(
    instrument: str,
    prefer_mt5: bool = False,
    count: int = 720,
) -> tuple[list[dict], str]:
    """Prefer completed broker candles when execution mode is enabled."""
    if prefer_mt5:
        broker_bars = mt5_client.client.market_candles(instrument, count=count)
        if len(broker_bars) >= 30:
            return broker_bars, "MT5"
    return candles(instrument, count=count), "synthetic"


def news_calendar_status(instrument: str) -> dict[str, Any]:
    """Block XAUUSD unless MT5 can confirm no USD news in the blackout window."""
    if instrument != "XAUUSD":
        return {
            "available": True,
            "blocked": False,
            "message": "No XAUUSD news filter applies to this instrument.",
            "events": [],
        }
    now = datetime.now(timezone.utc)
    start = now.timestamp() - 30 * 60
    end = now.timestamp() + 30 * 60
    result = mt5_client.client.economic_calendar_events(
        datetime.fromtimestamp(start, timezone.utc),
        datetime.fromtimestamp(end, timezone.utc),
    )
    if not result.get("available"):
        return {
            "available": False,
            "blocked": True,
            "message": result.get("message", "MT5 news calendar is unavailable."),
            "events": [],
        }
    events = [
        event for event in result.get("events", [])
        if start <= float(event["time"]) <= end
    ]
    return {
        "available": True,
        "blocked": bool(events),
        "message": (
            "USD news is within the 30-minute blackout window."
            if events else "No USD news is within the 30-minute blackout window."
        ),
        "events": events,
    }


def run_cycle(
    instrument: str = "XAUUSD",
    *,
    execute_paper: bool = False,
    execute_mt5: bool = False,
    persist: bool = True,
    bars_override: list[dict] | None = None,
) -> CycleResponse:
    """Analyze one instrument and route only Guardian-approved demo signals."""
    global latest
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise ValueError(f"Unsupported instrument: {instrument}")

    started = time.perf_counter()
    mt5_mode = mt5_execution_enabled()
    bars, source = (
        (bars_override, "MT5")
        if bars_override is not None
        else market_candles(instrument, prefer_mt5=mt5_mode, count=720)
    )
    strategy_config = load_strategy_config()
    session = current_session()
    if source == "synthetic":
        paper_engine.process_bars({instrument: bars})
    prices = market_prices()
    account = paper_engine.account_metrics(prices, killed)
    votes = analyze_strategy_votes(bars)
    news_status = news_calendar_status(instrument)
    signal = consensus_signal(instrument, bars, votes, minimum_votes=3)
    if news_status["blocked"]:
        signal = None
    strategy_agents = [
        agent(
            vote["name"],
            vote["status"],
            (
                f"{'BUY' if vote['direction'] > 0 else 'SELL'} confirmation."
                if vote["direction"]
                else "No directional confirmation."
            ),
            {**vote["data"], "direction": vote["direction"]},
            started=started,
        )
        for vote in votes
    ]
    strategy_agents.append(
        agent(
            "News Filter",
            "veto" if news_status["blocked"] else "complete",
            news_status["message"],
            {
                "available": news_status["available"],
                "blocked": news_status["blocked"],
                "events": news_status["events"],
            },
            started=started,
        )
    )
    agents = [
        agent(
            "Scout",
            "complete",
            f"{source} feed · {len(bars)} completed five-minute candles",
            {"bars": len(bars), "source": source.lower()},
            started=started,
        ),
        agent(
            "Cartographer",
            "complete",
            f"UTC market session: {session}.",
            {"session": session},
            started=started,
        ),
    ] + strategy_agents

    if signal is None:
        if news_status["blocked"]:
            no_signal_reason = news_status["message"]
        elif not bars:
            no_signal_reason = "No valid completed five-minute candles are available."
        elif bars[-1]["close"] == bars[-1]["open"]:
            no_signal_reason = "The latest M5 candle is a doji and does not count as confirmation."
        else:
            buy_votes = sum(vote["direction"] > 0 for vote in votes)
            sell_votes = sum(vote["direction"] < 0 for vote in votes)
            no_signal_reason = (
                f"At least 3 aligned strategy confirmations are required; "
                f"BUY={buy_votes}, SELL={sell_votes}."
            )
        agents.extend([
            agent("Hunter", "skipped", no_signal_reason, started=started),
            agent("Analyst", "skipped", "No candidate setup to assess.", started=started),
            agent("AEGIS", "skipped", "No candidate to review.", started=started),
            agent("Executioner", "skipped", "No order submitted.", started=started),
            agent("Chronicler", "complete", "Decision recorded." if persist else "Analysis broadcast; not journaled.", started=started),
        ])
        result = CycleResponse(
            signal_id=None,
            instrument=instrument,
            mode="MT5_DEMO" if mt5_mode else "PAPER",
            decision="NO_TRADE",
            reason=no_signal_reason,
            agents=agents,
        )
        if persist:
            db.record(result)
        latest[instrument] = result
        return result

    bar_time = int(signal["bar_time"] or bars[-1]["time"])
    signal_id = f"{instrument.lower()}-{bar_time}-{signal['bias'].lower()}"
    aligned_votes = signal["details"]["buy_votes"] if signal["bias"] == "BULLISH_LONG" else signal["details"]["sell_votes"]
    confidence_score = min(10, 7 + max(0, aligned_votes - 3))
    one_r_plan = build_trade_plan(signal, signal["entry"], 1.0)
    trade_plan = build_trade_plan(signal, signal["entry"], strategy_config["target_r"])
    plan = TradePlan(
        entry_price=trade_plan["entry"],
        stop_loss=trade_plan["stop"],
        take_profit_1=one_r_plan["target"],
        take_profit_2=trade_plan["target"],
        risk_reward_ratio=trade_plan["rr"],
    )
    execution_context = None
    if mt5_mode and source == "MT5":
        automated_lot_size = float(load_trade_rules()["lot_size"])
        execution_context = mt5_client.client.execution_context(
            instrument,
            signal["bias"],
            plan.stop_loss,
            risk_pct=strategy_config["risk_pct"],
            fixed_volume=automated_lot_size,
        )
        if execution_context["ready"]:
            trade_plan = build_trade_plan(
                signal,
                execution_context["entry_price"],
                strategy_config["target_r"],
                price_digits=execution_context["digits"],
            )
            one_r_plan = build_trade_plan(
                signal,
                execution_context["entry_price"],
                1.0,
                price_digits=execution_context["digits"],
            )
            plan.entry_price = trade_plan["entry"]
            plan.stop_loss = trade_plan["stop"]
            plan.take_profit_1 = one_r_plan["target"]
            plan.take_profit_2 = trade_plan["target"]
            plan.risk_reward_ratio = trade_plan["rr"]
    candidate = Candidate(
        instrument=instrument,
        bias=signal["bias"],
        confidence_score=confidence_score,
        strategy_name="seven_agent_consensus",
        strategy_details=signal["details"],
        trade_plan=plan,
        reasoning=(
            f"{aligned_votes} of the seven strategy agents confirmed "
            f"{'BUY' if signal['bias'] == 'BULLISH_LONG' else 'SELL'}. "
            f"The stop is at the latest completed M5 candle's "
            f"{'low' if signal['bias'] == 'BULLISH_LONG' else 'high'}, "
            f"with half taken at 1R and the remaining position targeted at "
            f"{strategy_config['target_r']:g}R, moving the stop to break-even at 1R; "
            f"{strategy_config['risk_pct']:g}% equity risk. "
            "The score is a rule-gate score, not a probability or profit forecast."
        ),
        invalidation_conditions=[
            "Price reaches the stop before a target.",
            "Daily drawdown reaches 4%.",
        ],
    )
    agents.append(
        agent(
            "Hunter",
            "complete",
            f"Seven-agent strategy consensus · {signal['bias']}",
            signal,
            started=started,
        )
    )
    agents.append(
        agent(
            "Analyst",
            "complete",
            "Rule-based checks passed; this score is not a win-probability estimate.",
            {"confidence_score": confidence_score, "model": "rule-based-demo"},
            confidence=0.7,
            started=started,
        )
    )

    if mt5_mode:
        risk_equity = execution_context["equity"] if execution_context and execution_context["ready"] else 0
        open_trades = execution_context["open_trades"] if execution_context and execution_context["ready"] else 0
        daily_drawdown_pct = (
            execution_context["daily_drawdown_pct"]
            if execution_context and execution_context["ready"] else 0
        )
        spread_points = (
            execution_context["spread_points"]
            if execution_context and execution_context["ready"] else 0
        )
        quantity_override = (
            automated_lot_size
            if execution_context and execution_context["ready"] else None
        )
        cooldown = db.has_mt5_order(signal_id)
    else:
        risk_equity = account["equity"]
        open_trades = account["open_trades"]
        daily_drawdown_pct = account["daily_drawdown_pct"]
        spread_points = 18
        quantity_override = float(load_trade_rules()["lot_size"])
        cooldown = db.has_paper_trade(signal_id)
    risk_input = {
        "instrument": instrument,
        "bias": signal["bias"],
        "confidence_score": confidence_score,
        "spread_points": spread_points,
        "trade_plan": {
            "entry_price": plan.entry_price,
            "stop_loss": plan.stop_loss,
            "take_profit_1": plan.take_profit_1,
            "take_profit_2": plan.take_profit_2,
            "risk_reward_ratio": plan.risk_reward_ratio,
        },
    }
    session_allowed = is_trading_session_allowed(instrument, session)
    approved, reason, quantity = evaluate(
        risk_input,
        risk_equity,
        daily_drawdown_pct=daily_drawdown_pct,
        open_trades=open_trades,
        cooldown=cooldown,
        killed=killed,
        session_allowed=session_allowed,
        quantity_override=quantity_override,
        risk_pct=strategy_config["risk_pct"],
    )
    if mt5_mode and source != "MT5":
        approved = False
        reason = "MT5 candles are unavailable; synthetic data is never sent to the broker."
    elif mt5_mode and (execution_context is None or not execution_context["ready"]):
        approved = False
        reason = (
            execution_context["message"]
            if execution_context else "MT5 execution context is unavailable."
        )
    guardian_state = "complete" if approved else "veto"
    agents.append(
        agent(
            "AEGIS",
            guardian_state,
            reason,
            {
                "approved": approved,
                "quantity": quantity if approved else 0,
                "risk_percent": strategy_config["risk_pct"],
                "session_allowed": session_allowed,
                "open_trades": open_trades,
                "execution_mode": "MT5_DEMO" if mt5_mode else "PAPER",
            },
            confidence=1.0,
            started=started,
        )
    )

    decision = "SIGNAL_APPROVED" if approved else "VETOED"
    execution_status = "skipped"
    execution_summary = (
        "Awaiting a new completed MT5 candle; the scheduler handles demo execution."
        if mt5_mode else "Analysis only; use Run Demo Scenario to open a paper position."
    )
    execution_data: dict[str, Any] = {"signal_id": signal_id, "quantity": 0}
    if approved and execute_mt5 and mt5_mode:
        with execution_lock:
            if killed or not mt5_execution_enabled():
                decision = "VETOED"
                reason = "MT5 order entry was disabled before submission."
                execution_status = "veto"
                execution_summary = reason
            else:
                side = "BUY" if signal["bias"] == "BULLISH_LONG" else "SELL"
                claimed = db.claim_mt5_order(signal_id, instrument, side, quantity)
                if claimed:
                    order_result = mt5_client.client.place_market_order(
                        instrument,
                        signal["bias"],
                        quantity,
                        plan.stop_loss,
                        plan.take_profit_2,
                        signal_id,
                        risk_pct=strategy_config["risk_pct"],
                    )
                    db.update_mt5_order(signal_id, order_result)
                    decision = "MT5_TRADE" if order_result["status"] == "placed" else "EXECUTION_REJECTED"
                    execution_status = "complete" if order_result["status"] == "placed" else "veto"
                    execution_summary = order_result["message"]
                    execution_data = {
                        "signal_id": signal_id,
                        "quantity": quantity,
                        "execution_mode": "MT5_DEMO",
                        "ticket": order_result.get("ticket"),
                        "retcode": order_result.get("retcode"),
                        "fill_price": order_result.get("fill_price"),
                    }
                else:
                    decision = "DUPLICATE"
                    execution_summary = "This signal was already submitted or reserved; duplicate MT5 order blocked."
    elif approved and execute_mt5:
        decision = "VETOED"
        reason = "MT5 execution is disabled; the signal was not sent to a broker."
        execution_status = "veto"
        execution_summary = reason
    elif approved and execute_paper and not mt5_mode:
        stored, created = paper_engine.open_position(
            {
                "instrument": instrument,
                "bias": signal["bias"],
                "quantity": quantity,
                "trade_plan": risk_input["trade_plan"],
            },
            signal_id,
            bar_time + 300,
            last_processed_time=bar_time,
        )
        if created:
            decision = "PAPER_TRADE"
            execution_status = "complete"
            execution_summary = "Paper position opened locally with stop and targets; no broker order was sent."
            execution_data = {
                "signal_id": signal_id,
                "quantity": quantity,
                "position_status": stored["status"],
                "execution_mode": "PAPER",
            }
        else:
            decision = "DUPLICATE"
            execution_status = "skipped"
            execution_summary = "This signal already has a paper position; duplicate entry prevented."
    elif approved and execute_paper and mt5_mode:
        decision = "VETOED"
        reason = "The synthetic demo scenario cannot submit orders in MT5 execution mode."
        execution_status = "veto"
        execution_summary = reason
    elif not approved:
        execution_summary = f"Guardian veto; no order was opened. {reason}"

    agents.append(agent("Executioner", execution_status, execution_summary, execution_data, started=started))
    agents.append(
        agent(
            "Chronicler",
            "complete",
            "Decision recorded." if persist else "Analysis broadcast; not journaled.",
            started=started,
        )
    )
    result = CycleResponse(
        signal_id=signal_id,
        instrument=instrument,
        mode="MT5_DEMO" if mt5_mode else "PAPER",
        decision=decision,
        reason=reason,
        candidate=candidate,
        agents=agents,
    )
    if persist:
        db.record(result)
    latest[instrument] = result
    return result


@app.get("/api/health")
def health() -> dict:
    mt5_status = PUBLIC_MT5_STATUS if PUBLIC_MODE else mt5_client.client.status()
    enabled = mt5_execution_enabled()
    market_source = (
        "MT5"
        if enabled and any(
            len(mt5_client.client.market_candles(instrument)) >= 30
            for instrument in SUPPORTED_INSTRUMENTS
        )
        else "synthetic"
    )
    return {
        "ok": True,
        "service": "QUANT PILOT",
        "mode": "MT5_DEMO" if enabled else "PAPER",
        "market_data": market_source,
        "mt5": "connected_demo" if mt5_status["connected"] else "not_connected",
        "execution_enabled": enabled,
    }


@app.get("/api/status")
def status() -> dict:
    prices = market_prices()
    paper_engine.process_bars({
        instrument: candles(instrument) for instrument in SUPPORTED_INSTRUMENTS
    })
    enabled = mt5_execution_enabled()
    mt5_status = PUBLIC_MT5_STATUS if PUBLIC_MODE else mt5_client.client.status()
    metrics = paper_engine.account_metrics(prices, killed)
    metrics_source = "PAPER"
    metrics_error = None
    if not PUBLIC_MODE and mt5_status["connected"] and mt5_status["account_mode"] == "DEMO":
        live_metrics = mt5_client.client.live_account_metrics()
        if live_metrics["ready"]:
            metrics.update({
                key: value
                for key, value in live_metrics.items()
                if key not in ("ready", "message")
            })
            metrics_source = "MT5"
        else:
            metrics_source = "MT5_UNAVAILABLE"
            metrics_error = live_metrics["message"]
    broker_bars = (
        [
            mt5_client.client.market_candles(instrument)
            for instrument in SUPPORTED_INSTRUMENTS
        ]
        if enabled else []
    )
    return {
        **metrics,
        "metrics_source": metrics_source,
        "metrics_error": metrics_error,
        "mt5": mt5_status,
        "execution_enabled": enabled,
        "execution_mode": "MT5_DEMO" if enabled else "PAPER",
        "market_data_source": (
            "MT5" if any(len(bars) >= 30 for bars in broker_bars) else "synthetic"
        ),
        "mt5_orders": db.mt5_order_log(),
        "agents": [item.model_dump(mode="json") for item in latest.values()],
    }


@app.get("/api/candles/{instrument}")
def get_candles(instrument: str) -> list[dict]:
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise HTTPException(status_code=404, detail="Unsupported instrument.")
    if mt5_execution_enabled():
        broker_bars = mt5_client.client.market_candles(instrument)
        if len(broker_bars) >= 30:
            return broker_bars
    return candles(instrument)


@app.get("/api/live-chart/{instrument}")
def live_chart(
    instrument: str, interval: str = "5", count: int = 500, start: int = 0
) -> dict[str, Any]:
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise HTTPException(status_code=404, detail="Unsupported instrument.")
    if interval not in ("5", "15", "60", "240"):
        raise HTTPException(status_code=422, detail="Unsupported chart interval.")
    if not 1 <= count <= 1000 or not 0 <= start <= 100000:
        raise HTTPException(
            status_code=422,
            detail="Chart history requests must use 1–1,000 candles and a non-negative offset.",
        )
    if PUBLIC_MODE:
        raise HTTPException(
            status_code=503,
            detail="Live MT5 charts are unavailable in public dashboard mode.",
        )

    bars, chart_error = mt5_client.client.market_chart_candles_with_error(
        instrument, interval, count, start
    )
    source = "MT5"
    if not bars and start == 0:
        raise HTTPException(
            status_code=503,
            detail=(
                chart_error
                or f"No live MT5 chart data is available for {instrument}."
            ),
        )
    return {
        "instrument": instrument,
        "interval": interval,
        "source": source,
        "bars": bars,
        "price": bars[-1]["close"] if start == 0 and bars else None,
        "has_more": len(bars) == count,
    }


@app.post("/api/cycle/{instrument}")
def cycle(instrument: str) -> dict:
    try:
        return run_cycle(
            instrument,
            execute_mt5=mt5_execution_enabled(),
            persist=True,
        ).model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/demo/{instrument}")
def run_demo_scenario(instrument: str) -> dict:
    if mt5_execution_enabled():
        raise HTTPException(
            status_code=409,
            detail="Synthetic demo scenarios are paper-only and disabled during MT5 execution.",
        )
    try:
        return run_cycle(instrument, execute_paper=True, persist=True).model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/execution")
def set_execution(toggle: ExecutionToggle) -> dict:
    if not toggle.enabled:
        with execution_lock:
            db.set_setting("mt5_execution_enabled", "false")
        return {"enabled": False, "mode": "PAPER", "message": "MT5 order entry disabled."}
    if PUBLIC_MODE:
        raise HTTPException(
            status_code=409,
            detail="MT5 execution is disabled on public dashboard deployments.",
        )
    if os.getenv("MT5_MODE", "demo_only").strip().lower() != "demo_only":
        raise HTTPException(status_code=409, detail="MT5 execution is locked to demo accounts.")
    mt5_status = mt5_client.client.status()
    if (
        not mt5_status["connected"]
        or mt5_status["account_mode"] != "DEMO"
        or not mt5_status["trade_allowed"]
        or not mt5_status["terminal_trade_allowed"]
    ):
        raise HTTPException(
            status_code=409,
            detail="Connect an MT5 demo account and enable Algo Trading before enabling execution.",
        )
    if len(mt5_client.client.market_candles("XAUUSD")) < 30:
        raise HTTPException(
            status_code=409,
            detail="MT5 candles for XAUUSD are unavailable; synthetic data cant be traded.",
        )
    calendar_status = news_calendar_status("XAUUSD")
    if not calendar_status["available"]:
        raise HTTPException(
            status_code=409,
            detail=(
                "MT5 execution cannot be enabled because the XAUUSD news calendar "
                f"is unavailable: {calendar_status['message']}"
            ),
        )
    with execution_lock:
        db.set_setting("mt5_execution_enabled", "true")
    return {
        "enabled": True,
        "mode": "MT5_DEMO",
        "message": "AEGIS-approved signals will be sent to the connected MT5 demo account.",
    }


def _manual_order_context(instrument: str, side: Literal["BUY", "SELL"]) -> tuple[dict, dict, str]:
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise HTTPException(status_code=404, detail="Unsupported instrument.")
    if PUBLIC_MODE:
        raise HTTPException(
            status_code=409,
            detail="Manual MT5 execution is disabled on public dashboard deployments.",
        )
    if os.getenv("MT5_MODE", "demo_only").strip().lower() != "demo_only":
        raise HTTPException(status_code=409, detail="Manual execution is locked to demo accounts.")
    if killed:
        raise HTTPException(status_code=409, detail="The kill switch is active.")
    bias = "BULLISH_LONG" if side == "BUY" else "BEARISH_SHORT"
    try:
        rules = load_trade_rules()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    news_status = news_calendar_status(instrument)
    if news_status["blocked"]:
        raise HTTPException(status_code=409, detail=news_status["message"])
    bars = mt5_client.client.market_candles(instrument, count=720)
    if not bars:
        raise HTTPException(
            status_code=409,
            detail="At least one completed MT5 candle is required to calculate a manual stop.",
        )
    stop = float(bars[-1]["low"] if side == "BUY" else bars[-1]["high"])
    context = mt5_client.client.execution_context(
        instrument,
        bias,
        stop,
        risk_pct=float(rules["risk_pct"]),
        fixed_volume=float(rules["lot_size"]),
    )
    if not context["ready"]:
        raise HTTPException(status_code=409, detail=context["message"])
    trade_plan = build_trade_plan(
        {"bias": bias, "stop": stop, "target_r": rules["minimum_risk_reward"]},
        context["entry_price"],
        float(rules["minimum_risk_reward"]),
        price_digits=int(context["digits"]),
    )
    context["quantity"] = float(rules["lot_size"])
    context["stop_loss"] = trade_plan["stop"]
    context["take_profit"] = trade_plan["target"]
    if context["open_trades"] >= int(rules["max_open_trades"]):
        raise HTTPException(
            status_code=409,
            detail=f"Maximum open MT5 positions reached ({rules['max_open_trades']}).",
        )
    if context["daily_drawdown_pct"] >= float(rules["max_daily_drawdown_pct"]):
        raise HTTPException(
            status_code=409,
            detail=f"Daily MT5 drawdown limit reached ({rules['max_daily_drawdown_pct']:g}%).",
        )
    return context, rules, bias


@app.get("/api/manual-order-levels")
def manual_order_levels(instrument: str, side: Literal["BUY", "SELL"]) -> dict:
    context, rules, _ = _manual_order_context(instrument, side)
    return {
        "instrument": instrument,
        "side": side,
        "entry_price": context["entry_price"],
        "stop_loss": context["stop_loss"],
        "take_profit": context["take_profit"],
        "volume": context["quantity"],
        "risk_amount": context["risk_amount"],
        "risk_pct": rules["risk_pct"],
        "risk_reward_ratio": rules["minimum_risk_reward"],
    }


@app.post("/api/manual-order", status_code=201)
def submit_manual_order(order: ManualOrderRequest) -> dict:
    with execution_lock:
        context, rules, bias = _manual_order_context(order.instrument, order.side)
        stop_loss = context["stop_loss"]
        take_profit = context["take_profit"]
        entry_price = context["entry_price"]
        if order.side == "BUY":
            valid_levels = stop_loss < entry_price < take_profit
        else:
            valid_levels = take_profit < entry_price < stop_loss
        if not valid_levels:
            raise HTTPException(
                status_code=422,
                detail="MT5 quote invalidated the generated stop or target; refresh and try again.",
            )
        risk_distance = abs(entry_price - stop_loss)
        reward_distance = abs(take_profit - entry_price)
        if reward_distance / risk_distance < float(rules["minimum_risk_reward"]):
            raise HTTPException(
                status_code=409,
                detail="MT5 quote changed the generated risk/reward; refresh and try again.",
            )

        signal_id = f"manual-{uuid4().hex}"
        if not db.claim_mt5_order(
            signal_id, order.instrument, order.side, float(rules["lot_size"])
        ):
            raise HTTPException(status_code=409, detail="This manual order was already submitted.")
        result = mt5_client.client.place_market_order(
            order.instrument,
            bias,
            float(rules["lot_size"]),
            stop_loss,
            take_profit,
            signal_id,
        )
        db.update_mt5_order(signal_id, result)

    if result["status"] != "placed":
        raise HTTPException(status_code=409, detail=result["message"])
    return {
        "signal_id": signal_id,
        "instrument": order.instrument,
        "side": order.side,
        "volume": float(rules["lot_size"]),
        "entry_price": result["fill_price"],
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "ticket": result["ticket"],
        "status": result["status"],
        "message": result["message"],
    }


@app.get("/api/mt5/orders")
def mt5_orders() -> list[dict]:
    return db.mt5_order_log()


def _log_mt5_cycle_result(instrument: str, candle_time: int, result: CycleResponse) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(candle_time))
    execution = next(
        (item for item in result.agents if item.name == "Executioner"),
        None,
    )
    detail = execution.summary if execution else result.reason
    if result.decision == "MT5_TRADE":
        logger.info("MT5 5-minute scan %s %s: TRADE PLACED · %s", instrument, timestamp, detail)
    elif result.candidate is None:
        logger.info("MT5 5-minute scan %s %s: NO AGENT CONSENSUS / NO TRADE", instrument, timestamp)
    else:
        logger.info(
            "MT5 5-minute scan %s %s: AGENT CONSENSUS FOUND, NO TRADE · %s",
            instrument,
            timestamp,
            detail,
        )


async def _mt5_execution_loop() -> None:
    """Manage open strategy positions and evaluate new candles for demo execution."""
    processed: dict[str, int] = {}
    insufficient_data_logged: dict[str, float] = {}
    management_warning_logged: dict[str, float] = {}
    next_market_scan = 0.0
    while True:
        entry_enabled = mt5_execution_enabled() and not killed
        should_scan = entry_enabled and time.monotonic() >= next_market_scan
        try:
            managed_orders = (
                db.mt5_orders_for_management() if not PUBLIC_MODE else []
            )
        except sqlite3.Error:
            logger.exception("Could not load automated MT5 orders for position management.")
            managed_orders = []
        if not PUBLIC_MODE and (should_scan or managed_orders):
            for instrument in SUPPORTED_INSTRUMENTS:
                if managed_orders:
                    try:
                        updates = await asyncio.to_thread(
                            mt5_client.client.manage_automated_positions,
                            instrument,
                            managed_orders,
                        )
                        for update in updates:
                            if any(
                                marker in update.lower()
                                for marker in ("failed", "unavailable", "skipped", "could not")
                            ):
                                warning_key = f"{instrument}:{update}"
                                now = time.monotonic()
                                if now - management_warning_logged.get(warning_key, 0) >= 30:
                                    logger.warning("MT5 management %s: %s", instrument, update)
                                    management_warning_logged[warning_key] = now
                            else:
                                logger.info("MT5 management %s: %s", instrument, update)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        logger.exception("MT5 position management failed for %s.", instrument)
                if not should_scan:
                    continue
                bars = mt5_client.client.market_candles(instrument, count=720)
                if len(bars) < 30:
                    now = time.monotonic()
                    if now - insufficient_data_logged.get(instrument, 0) >= 300:
                        logger.info(
                            "MT5 5-minute scan %s: unavailable; received %d candles, need 30.",
                            instrument,
                            len(bars),
                        )
                        insufficient_data_logged[instrument] = now
                    continue
                insufficient_data_logged.pop(instrument, None)
                closed_bar_time = int(bars[-1]["time"])
                if processed.get(instrument) == closed_bar_time:
                    continue
                processed[instrument] = closed_bar_time
                try:
                    result = await asyncio.to_thread(
                        run_cycle,
                        instrument,
                        execute_mt5=True,
                        persist=True,
                        bars_override=bars,
                    )
                    _log_mt5_cycle_result(instrument, closed_bar_time, result)
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                    logger.exception(
                        "MT5 cycle failed for %s (%s)", instrument, type(error).__name__
                    )
        if should_scan:
            next_market_scan = time.monotonic() + 5
        await asyncio.sleep(1)


@app.get("/api/trades")
def trades() -> list[dict]:
    prices = market_prices()
    paper_engine.process_bars({
        instrument: candles(instrument) for instrument in SUPPORTED_INSTRUMENTS
    })
    result = []
    for trade in db.paper_trades():
        mark = prices.get(trade["instrument"], trade["entry_price"])
        direction = 1 if trade["bias"] == "BULLISH_LONG" else -1
        trade["mark_price"] = mark
        trade["unrealized_pnl"] = (
            (mark - trade["entry_price"]) * trade["remaining_quantity"] * direction
            if trade["status"] == "open" else 0.0
        )
        result.append(trade)
    return result


@app.get("/api/trade-history")
def trade_history(
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[dict[str, Any]]:
    return _paper_trade_history(from_date, to_date)


@app.get("/api/trade-history.xlsx")
def export_trade_history(
    from_date: date | None = None,
    to_date: date | None = None,
) -> StreamingResponse:
    history = _paper_trade_history(from_date, to_date)
    output = _trade_history_workbook(history)
    start = from_date.isoformat() if from_date else "all"
    end = to_date.isoformat() if to_date else "all"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f'attachment; filename="quant-pilot-paper-trades-{start}-to-{end}.xlsx"'
            )
        },
    )


@app.get("/api/journal")
def journal() -> list[dict]:
    return db.recent()


@app.get("/api/backtest/{instrument}")
def backtest(instrument: str) -> dict:
    if instrument not in SUPPORTED_INSTRUMENTS:
        raise HTTPException(status_code=404, detail="Unsupported instrument.")
    bars = candles(instrument, count=720)
    try:
        strategy_config = load_strategy_config()
        trade_rules = load_trade_rules()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    session_allowed = is_trading_session_allowed(instrument, current_session())
    setups_found = 0
    eligible = 0
    calendar_available = True
    news_events: list[dict] = []
    if instrument == "XAUUSD" and bars:
        calendar = mt5_client.client.economic_calendar_events(
            datetime.fromtimestamp(int(bars[0]["time"]) - 1800, timezone.utc),
            datetime.fromtimestamp(int(bars[-1]["time"]) + 3300, timezone.utc),
        )
        calendar_available = bool(calendar.get("available"))
        news_events = calendar.get("events", [])
    for index in range(len(bars)):
        history = bars[:index + 1]
        signal = consensus_signal(
            instrument,
            history,
            analyze_strategy_votes(history),
            minimum_votes=3,
        )
        if signal is None:
            continue
        setups_found += 1
        trade_plan = build_trade_plan(
            signal, signal["entry"], strategy_config["target_r"]
        )
        plan = {
            "entry_price": trade_plan["entry"],
            "stop_loss": trade_plan["stop"],
            "take_profit_1": trade_plan["target"],
            "take_profit_2": trade_plan["target"],
            "risk_reward_ratio": trade_plan["rr"],
        }
        entry_time = int(signal["bar_time"] or bars[index]["time"]) + 300
        inside_news_window = any(
            abs(float(event["time"]) - entry_time) <= 1800
            for event in news_events
        )
        approved, _, _ = evaluate(
            {
                "instrument": instrument,
                "bias": signal["bias"],
                "confidence_score": 7,
                "spread_points": 18,
                "trade_plan": plan,
            },
            paper_engine.INITIAL_BALANCE,
            session_allowed=session_allowed,
            risk_pct=strategy_config["risk_pct"],
            quantity_override=float(trade_rules["lot_size"]),
        )
        eligible += int(
            approved
            and calendar_available
            and not inside_news_window
        )
    return {
        "instrument": instrument,
        "source": "synthetic replay",
        "candles": len(bars),
        "setups_found": setups_found,
        "guardian_approved_setups": eligible,
        "closed_trades": 0,
        "win_rate": None,
        "profit_factor": None,
        "max_drawdown_pct": None,
        "equity_curve": [],
        "message": (
            "This summary counts 3-agent consensus setups and Guardian approvals only; "
            "trade outcomes are not simulated, so performance metrics are unavailable. "
            + (
                "XAUUSD approval is unavailable because the MT5 news calendar could not be checked."
                if instrument == "XAUUSD" and not calendar_available else ""
            )
        ),
    }


@app.post("/api/kill")
def kill_switch() -> dict:
    global killed
    with execution_lock:
        killed = not killed
    return {
        "killed": killed,
        "mode": "MT5_DEMO" if mt5_execution_enabled() else "PAPER",
        "message": "All new order entry halted." if killed else "Order entry resumed.",
    }


@app.websocket("/ws")
async def events(websocket: WebSocket) -> None:
    if PUBLIC_MODE and not _session_cookie_valid(
        websocket.cookies.get(SESSION_COOKIE)
    ):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        while True:
            for instrument in SUPPORTED_INSTRUMENTS:
                result = await asyncio.to_thread(run_cycle, instrument, persist=False)
                await websocket.send_json(
                    {"type": "agent_cycle", "payload": result.model_dump(mode="json")}
                )
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")


frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
if frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")