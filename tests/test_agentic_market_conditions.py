"""get_agentic_ai_market_conditions (30 Dec 2026) -- the dashboard's conditions
block now reads Agentic AI's own latest reading: the in-memory per-cycle
snapshot (app.ai.agentic_snapshot), else the latest agentic_ai_logs row.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.ai import agentic_snapshot
from app.db_models import AgenticAILog, AutonomousAILog, Base, IndexConfig
from app.platform import get_agentic_ai_market_conditions
from app.time_utils import utc_now


@pytest.fixture()
def db() -> Session:
    agentic_snapshot.clear()
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = Session(engine)
    session.add(IndexConfig(symbol="BANKNIFTY", display_name="Bank Nifty", enabled=True))
    session.commit()
    yield session
    agentic_snapshot.clear()


def _features(**overrides):
    values = dict(trend_regime="BEARISH", adx=27.0, vwap_relation="BELOW_VWAP",
                  recent_price_change_percent=-0.12, chop_efficiency_ratio=0.55)
    values.update(overrides)
    return SimpleNamespace(**values)


def _log(db: Session, *, minutes_ago: float, **fields) -> None:
    db.add(AgenticAILog(timestamp=utc_now() - timedelta(minutes=minutes_ago), index_name="BANKNIFTY",
                        raw_decision=fields.pop("raw_decision", "NONE"), **fields))
    db.commit()


def test_placeholder_when_nothing_recorded(db):
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["tradability"] == "UNKNOWN"
    assert entry["last_updated"] is None
    assert entry["session_phase"] is None


def test_snapshot_feeds_every_field_including_recent_move(db):
    agentic_snapshot.record_features("BANKNIFTY", _features(), utc_now())
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["trend_regime"] == "BEARISH"
    assert entry["adx"] == 27.0
    assert entry["tradability"] == "TRENDING"
    assert entry["vwap_relation"] == "BELOW_VWAP"
    assert entry["recent_price_change_percent"] == -0.12
    assert entry["chop_label"] == "CLEAN"
    assert entry["last_updated"] is not None


def test_falls_back_to_latest_log_row_after_a_restart(db):
    _log(db, minutes_ago=3, trend_regime="BULLISH", adx=18.0, chop_efficiency_ratio=0.2, confidence=0.7)
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["trend_regime"] == "BULLISH"
    assert entry["tradability"] == "NOT_TRADABLE"
    assert entry["chop_label"] == "CHOPPY"
    assert entry["recent_price_change_percent"] is None  # the log doesn't carry it
    assert entry["confidence"] == 0.7


def test_newer_snapshot_beats_older_log_row_but_confidence_still_from_today(db):
    _log(db, minutes_ago=10, trend_regime="BULLISH", adx=18.0, confidence=0.66)
    agentic_snapshot.record_features("BANKNIFTY", _features(trend_regime="BEARISH"), utc_now())
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["trend_regime"] == "BEARISH"
    assert entry["confidence"] == 0.66


def test_same_cycle_log_row_does_not_hide_the_recent_move(db):
    """The decision row is written seconds after the cycle's snapshot; it has
    no recent-move column, so using it blanked "Recent (~15m)" (1 Jan 2027)."""
    agentic_snapshot.record_features("BANKNIFTY", _features(), utc_now() - timedelta(minutes=3, seconds=20))
    _log(db, minutes_ago=3, trend_regime="BEARISH", adx=27.0, confidence=0.82)
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["recent_price_change_percent"] == -0.12
    assert entry["confidence"] == 0.82


def test_newer_log_row_beats_older_snapshot(db):
    agentic_snapshot.record_features("BANKNIFTY", _features(trend_regime="BEARISH"),
                                     utc_now() - timedelta(minutes=20))
    _log(db, minutes_ago=1, trend_regime="BULLISH", adx=30.0)
    assert get_agentic_ai_market_conditions(db)[0]["trend_regime"] == "BULLISH"


def test_old_decision_confidence_is_not_shown_as_today(db):
    _log(db, minutes_ago=60 * 24 * 3, trend_regime="BULLISH", adx=30.0, confidence=0.9)
    entry = get_agentic_ai_market_conditions(db)[0]
    assert entry["trend_regime"] == "BULLISH"
    assert entry["confidence"] is None


def test_autonomous_ai_log_is_ignored(db):
    db.add(AutonomousAILog(timestamp=utc_now(), index_name="BANKNIFTY", raw_decision="NONE",
                           trend_regime="BULLISH", adx=30.0))
    db.commit()
    assert get_agentic_ai_market_conditions(db)[0]["trend_regime"] is None


def test_snapshot_is_recorded_by_the_real_cycle():
    import inspect

    from app.ai import agentic
    source = inspect.getsource(agentic.run_agentic_entry_exit_checks)
    assert "record_condition_snapshot(index.symbol, features" in source
