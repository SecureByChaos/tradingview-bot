"""Persist one row per Agentic AI entry-decision cycle (the Orchestrator's
own decision). Mirrors app.ai.autonomous_log's shape and reasoning almost
exactly -- see AgenticAILog's own docstring (app/db_models.py) for why
this exists and what it does/doesn't cover.

INSTRUMENTATION ONLY. Nothing here influences a decision, a trade, or a
gate. If the write fails, the exception is logged and the cycle continues
-- a logging table must never be able to stop a trading cycle.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.ai.trap_registry import TrapSignal
from app.db_models import AgenticAILog, StrategyTrade
from app.time_utils import utc_now

logger = logging.getLogger(__name__)


def record_entry_decision(
    db: Session,
    *,
    index_symbol: str,
    raw_decision: str,
    confidence: Optional[float] = None,
    reasoning: Optional[str] = None,
    block_reason: Optional[str] = None,
    trade: Optional[StrategyTrade] = None,
    technical_lean: Optional[str] = None,
    news_lean: Optional[str] = None,
    features: Any = None,
    same_direction_ce_losses: Optional[int] = None,
    same_direction_pe_losses: Optional[int] = None,
    trap_signals: Optional[list[TrapSignal]] = None,
) -> None:
    """Write one entry-decision row. Never raises.

    Called only for a decision where the Orchestrator actually reached (or
    attempted to reach) a real directional lean -- a genuine NONE, a
    provider/parse error, a Flow-Confirmation-Gate block, or an opened
    trade. The severe-news kill switch, an already-open position, a risk-
    gate block, a missing live price, and a missing Technical verdict are
    all deliberately NOT logged here, same "no direction was ever
    considered" exclusion app.ai.autonomous_log already applies to its own
    equivalent skips.

    `raw_decision` is always the Orchestrator's own intended action where
    one exists (BUY_CE/BUY_PE/NONE/ERROR) -- never the post-gate outcome
    -- so a query for "what did the model actually want to do" is never
    contaminated by what the Flow Confirmation Gate did about it. `trap_
    signals` is the full app.ai.trap_registry.evaluate_traps() output for
    this cycle (triggered or not); only the triggered ones' names/details
    are persisted, so a future backtest can read exactly which known traps
    were live at decision time without re-deriving them from the raw
    feature snapshot.
    """
    try:
        signals = trap_signals or []
        triggered_names = [signal.name for signal in signals if signal.triggered]
        detail_text = "; ".join(f"{signal.name}={signal.detail}" for signal in signals)
        row = AgenticAILog(
            timestamp=utc_now(),
            index_name=index_symbol,
            raw_decision=raw_decision,
            confidence=confidence,
            reasoning=reasoning or None,
            block_reason=block_reason,
            trade_id=trade.trade_id if trade else None,
            technical_lean=technical_lean,
            news_lean=news_lean,
            adx=getattr(features, "adx", None),
            chop_efficiency_ratio=getattr(features, "chop_efficiency_ratio", None),
            trend_regime=getattr(features, "trend_regime", None),
            vwap_relation=getattr(features, "vwap_relation", None),
            trend_duration_pct_of_session=getattr(features, "trend_duration_pct_of_session", None),
            move_extent_atr=getattr(features, "move_extent_atr", None),
            same_direction_ce_losses=same_direction_ce_losses,
            same_direction_pe_losses=same_direction_pe_losses,
            traps_triggered=",".join(triggered_names) or None,
            traps_detail=detail_text or None,
        )
        db.add(row)
        db.commit()
    except Exception:
        db.rollback()
        # Deliberately broad: see the module docstring. A failed log write
        # must not take down a trading cycle.
        logger.exception("[AGENTIC_AI] Failed to persist decision log (cycle continues)")
