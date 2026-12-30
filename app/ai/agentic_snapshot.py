"""Latest Agentic AI market reading per index, kept in memory for the dashboard.

WHY (30 Dec 2026)
-----------------
The dashboard's per-index conditions block (regime, ADX, VWAP, recent move,
chop) read Autonomous AI's decision log. Autonomous AI has been paused since
23 Dec, so that block silently froze at a week-old reading ("Last snapshot:
9986m ago") while looking live. Agentic AI's own decision log
(agentic_ai_logs) is no substitute on its own: it is written only when the
Orchestrator actually reaches a decision, so it also goes quiet while a
position is open on that index, and it doesn't carry the recent ~15-minute
move.

So run_agentic_entry_exit_checks records here the feature snapshot it already
computes for each index every cycle (no new computation, no SmartAPI call),
and app.platform.get_agentic_ai_market_conditions reads it. In memory, not a
table: it is a display-only "latest value" with no history to keep, and the app
runs as one process (scheduler and web together). After a restart it is empty
until the next 5-minute cycle; the dashboard then falls back to the latest
agentic_ai_logs row.

This module imports nothing from app.ai.agentic or app.platform, so both can
import it without a cycle. Nothing here influences a decision or a trade.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional


@dataclass(frozen=True)
class ConditionSnapshot:
    recorded_at: datetime  # aware UTC
    trend_regime: Optional[str]
    adx: Optional[float]
    vwap_relation: Optional[str]
    recent_price_change_percent: Optional[float]
    chop_efficiency_ratio: Optional[float]


_lock = threading.Lock()
_latest: dict[str, ConditionSnapshot] = {}


def record_features(index_symbol: str, features: Any, recorded_at: datetime) -> None:
    """Remember this cycle's reading for one index. Never raises."""
    try:
        snapshot = ConditionSnapshot(
            recorded_at=recorded_at,
            trend_regime=getattr(features, "trend_regime", None),
            adx=getattr(features, "adx", None),
            vwap_relation=getattr(features, "vwap_relation", None),
            recent_price_change_percent=getattr(features, "recent_price_change_percent", None),
            chop_efficiency_ratio=getattr(features, "chop_efficiency_ratio", None),
        )
    except Exception:  # pragma: no cover - getattr with defaults does not raise in practice
        return
    with _lock:
        _latest[index_symbol] = snapshot


def latest(index_symbol: str) -> Optional[ConditionSnapshot]:
    with _lock:
        return _latest.get(index_symbol)


def clear() -> None:
    """Tests only."""
    with _lock:
        _latest.clear()
