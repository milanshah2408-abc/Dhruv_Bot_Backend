"""Typed response models shared by Quant Pilot's API and agents."""

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


class AgentResult(BaseModel):
    name: str
    status: Literal["complete", "veto", "skipped", "running"]
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.0
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    latency_ms: int = 0


class TradePlan(BaseModel):
    entry_price: float
    stop_loss: float
    take_profit_1: float
    take_profit_2: float
    risk_reward_ratio: float


class Candidate(BaseModel):
    instrument: str
    bias: Literal["BULLISH_LONG", "BEARISH_SHORT", "NO_TRADE"]
    confidence_score: int = Field(ge=1, le=10)
    strategy_name: str
    strategy_details: dict[str, float]
    trade_plan: TradePlan
    reasoning: str
    invalidation_conditions: list[str]


class CycleResponse(BaseModel):
    signal_id: str | None
    instrument: str
    mode: str = "PAPER"
    decision: str
    reason: str
    candidate: Candidate | None = None
    agents: list[AgentResult]
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
