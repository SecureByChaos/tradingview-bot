"""The Agentic AI decision log must capture NONE and blocked decisions,
not just opened trades -- same reasoning as test_autonomous_log.py, see
AgenticAILog's own docstring (app/db_models.py) and CLAUDE.md's 7 Dec
2026 entry for why this table exists.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.ai.agentic_log import record_entry_decision
from app.ai.trap_registry import TrapSignal
from app.db_models import AgenticAILog, Base, StrategyTrade, TradeStatus, TradingMode
from app.time_utils import utc_now


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


@dataclass
class FakeFeatures:
    adx: float | None = 21.1
    chop_efficiency_ratio: float | None = 0.06
    trend_regime: str = "BEARISH"
    vwap_relation: str = "BELOW_VWAP"
    trend_duration_pct_of_session: float | None = 92.0
    move_extent_atr: float | None = 3.1


def _only_row(db: Session) -> AgenticAILog:
    rows = list(db.scalars(select(AgenticAILog)))
    assert len(rows) == 1
    return rows[0]


def test_records_a_none_decision_with_full_feature_snapshot():
    db = _make_session()
    record_entry_decision(
        db, index_symbol="BANKNIFTY", raw_decision="NONE", confidence=0.4,
        reasoning="chop, no clean setup", technical_lean="NEUTRAL", news_lean="NEUTRAL",
        features=FakeFeatures(), same_direction_ce_losses=0, same_direction_pe_losses=1,
    )
    row = _only_row(db)
    assert row.index_name == "BANKNIFTY"
    assert row.raw_decision == "NONE"
    assert row.block_reason is None
    assert row.confidence == 0.4
    assert row.reasoning == "chop, no clean setup"
    assert row.trade_id is None
    assert row.technical_lean == "NEUTRAL"
    assert row.news_lean == "NEUTRAL"
    assert row.adx == 21.1
    assert row.chop_efficiency_ratio == 0.06
    assert row.trend_regime == "BEARISH"
    assert row.vwap_relation == "BELOW_VWAP"
    assert row.trend_duration_pct_of_session == 92.0
    assert row.move_extent_atr == 3.1
    assert row.same_direction_ce_losses == 0
    assert row.same_direction_pe_losses == 1


def test_records_trade_id_when_a_trade_actually_opened():
    db = _make_session()
    trade = StrategyTrade(
        trade_id="abc123", strategy_name="Agentic AI - Bank Nifty", signal="BUY_PE",
        index_symbol="BANKNIFTY", tradingsymbol="X", symboltoken="1", strike=63800,
        expiry="10DEC2026", option_type="PE", quantity=35, entry_price=951.9,
        current_premium=951.9, stoploss=800.0, target=1100.0, entry_time=utc_now(),
        origin="AGENTIC_AI", status=TradeStatus.OPEN, mode=TradingMode.PAPER,
    )
    db.add(trade)
    db.commit()

    record_entry_decision(
        db, index_symbol="BANKNIFTY", raw_decision="BUY_PE", confidence=0.69,
        reasoning="bearish RBI catalyst", trade=trade,
    )
    row = _only_row(db)
    assert row.trade_id == "abc123"
    assert row.block_reason is None


def test_records_execution_failed_when_open_returns_none_after_passing_gates():
    db = _make_session()
    record_entry_decision(
        db, index_symbol="BANKNIFTY", raw_decision="BUY_PE", block_reason="EXECUTION_FAILED",
        confidence=0.69, reasoning="bearish RBI catalyst", trade=None,
    )
    row = _only_row(db)
    assert row.block_reason == "EXECUTION_FAILED"
    assert row.trade_id is None


def test_records_a_flow_gate_block():
    db = _make_session()
    record_entry_decision(
        db, index_symbol="NIFTY", raw_decision="BUY_CE", block_reason="FLOW_GATE",
        confidence=0.7, reasoning="clean breakout",
    )
    row = _only_row(db)
    assert row.raw_decision == "BUY_CE"
    assert row.block_reason == "FLOW_GATE"


def test_records_an_orchestrator_error_with_no_feature_snapshot_field_crashing():
    db = _make_session()
    record_entry_decision(db, index_symbol="NIFTY", raw_decision="ERROR", block_reason="ORCHESTRATOR_ERROR", reasoning="HTTP 500")
    row = _only_row(db)
    assert row.raw_decision == "ERROR"
    assert row.block_reason == "ORCHESTRATOR_ERROR"
    assert row.reasoning == "HTTP 500"


def test_empty_reasoning_is_stored_as_none_not_an_empty_string():
    db = _make_session()
    record_entry_decision(db, index_symbol="NIFTY", raw_decision="NONE", reasoning="")
    row = _only_row(db)
    assert row.reasoning is None


def test_trap_signals_persist_only_triggered_names_but_every_detail():
    db = _make_session()
    signals = [
        TrapSignal("CHOP_WEAK_TREND", True, "ADX=21.1, efficiency_ratio=0.06", "KNOWN TRAP -- ..."),
        TrapSignal("TREND_ALREADY_MATURE", False, "trend age unavailable", ""),
        TrapSignal("SAME_DIRECTION_REPEAT_LOSS", True, "same_direction_consecutive_losses=2", "KNOWN TRAP -- ..."),
    ]
    record_entry_decision(db, index_symbol="BANKNIFTY", raw_decision="BUY_PE", trap_signals=signals)
    row = _only_row(db)
    assert row.traps_triggered == "CHOP_WEAK_TREND,SAME_DIRECTION_REPEAT_LOSS"
    assert "CHOP_WEAK_TREND=ADX=21.1" in row.traps_detail
    assert "TREND_ALREADY_MATURE=trend age unavailable" in row.traps_detail
    assert "SAME_DIRECTION_REPEAT_LOSS=same_direction_consecutive_losses=2" in row.traps_detail


def test_no_triggered_traps_persists_null_not_an_empty_string():
    db = _make_session()
    signals = [TrapSignal("CHOP_WEAK_TREND", False, "ADX or efficiency ratio unavailable", "")]
    record_entry_decision(db, index_symbol="NIFTY", raw_decision="NONE", trap_signals=signals)
    row = _only_row(db)
    assert row.traps_triggered is None


def test_never_raises_when_the_write_fails(monkeypatch):
    db = _make_session()

    def _exploding_add(_obj):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "add", _exploding_add)
    record_entry_decision(db, index_symbol="NIFTY", raw_decision="NONE")
    assert list(db.scalars(select(AgenticAILog))) == []


def test_missing_features_object_does_not_crash():
    db = _make_session()
    record_entry_decision(db, index_symbol="NIFTY", raw_decision="ERROR", reasoning="no features", features=None)
    row = _only_row(db)
    assert row.adx is None
    assert row.chop_efficiency_ratio is None
