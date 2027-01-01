"""scripts/agentic_vwap_check.py -- old (futures-price) vs corrected VWAP side."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.ai import agentic
from app.db_models import AgenticAILog, Base, IndexConfig, StrategyTrade
from app.market_data import Bar, store_bars
from app.time_utils import IST
from scripts import agentic_vwap_check as check

OPEN = datetime(2026, 12, 30, 9, 15)


@pytest.fixture()
def db_path(tmp_path):
    """Index rises 2 points a minute from 60,000; futures sit 300 above it."""
    path = tmp_path / "trading.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        db.add(IndexConfig(symbol="BANKNIFTY", display_name="Bank Nifty", enabled=True))
        closes = [60000.0 + 2 * i for i in range(375)]
        store_bars(db, "BANKNIFTY", "ONE_MINUTE", [Bar(OPEN + timedelta(minutes=i), c, c, c, c) for i, c in enumerate(closes)])
        store_bars(db, "BANKNIFTY_FUT", "ONE_MINUTE",
                   [Bar(OPEN + timedelta(minutes=i), c + 300, c + 300, c + 300, c + 300, 50.0) for i, c in enumerate(closes)])
        for trade_id, action, minute, net in (("a", "BUY_PE", 15, -500.0), ("b", "BUY_CE", 30, 700.0)):
            at = datetime(2026, 12, 30, 11, minute, tzinfo=IST)
            db.add(StrategyTrade(
                trade_id=trade_id, strategy_name="Agentic AI - Bank Nifty", origin="AGENTIC_AI", index_symbol="BANKNIFTY",
                signal=action, option_type=action[-2:], strike=60000, expiry="25JAN2027", exchange="NFO",
                tradingsymbol="X", symboltoken="1", quantity=30, entry_price=800.0, entry_time=at.astimezone(timezone.utc),
                stoploss=700.0, target=1000.0, status="CLOSED", mode="PAPER", sl_mode="FIXED", net_pnl=net, result="WIN",
            ))
            db.add(AgenticAILog(timestamp=at.astimezone(timezone.utc), index_name="BANKNIFTY", raw_decision=action))
        db.commit()
    return path


def test_band_matches_the_live_module():
    assert check.BAND_PERCENT == agentic._VWAP_CHOP_BAND_PERCENT
    for price in (99.0, 99.95, 100.0, 100.05, 101.0):
        assert agentic._vwap_relation(price, 100.0) == f"{check.side(price, 100.0)}_VWAP"


def test_reading_shows_the_flip_and_uses_only_completed_bars(db_path):
    conn = sqlite3.connect(db_path)
    sessions = check.Sessions(conn)
    reading = sessions.reading("BANKNIFTY", datetime(2026, 12, 30, 11, 15, 30))
    assert (reading.old, reading.new, reading.premium) == ("BELOW", "ABOVE", 300.0)
    assert reading.spot == 60000.0 + 2 * 119  # the 11:14 bar; 11:15 is still forming
    assert sessions.reading("BANKNIFTY", datetime(2026, 12, 29, 11, 15)) is None


def test_verdict():
    assert check.verdict("BUY_PE", "BELOW") == "backed"
    assert check.verdict("BUY_PE", "ABOVE") == "contradicted"
    assert check.verdict("BUY_CE", "ABOVE") == "backed"
    assert check.verdict("BUY_CE", "AT") == "no side"


def test_report_runs_end_to_end(db_path, capsys):
    check.print_report(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True), "2026-11-23")
    out = capsys.readouterr().out
    assert "average futures premium over the index: +300.0 points" in out
    assert "BUY_PE: 1 trades; old reading backed 1; flipped by the correction: 1" in out
    assert "BUY_CE: 1 trades; old reading backed 0; flipped by the correction: 0" in out
    assert "LOGGED DECISIONS: 2 measured, 0 skipped" in out


def test_report_survives_missing_futures_and_no_trades(tmp_path, capsys):
    path = tmp_path / "empty.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        db.add(IndexConfig(symbol="NIFTY", display_name="Nifty", enabled=True))
        store_bars(db, "NIFTY", "ONE_MINUTE", [Bar(OPEN, 1, 1, 1, 1)])
        db.commit()
    check.print_report(sqlite3.connect(path), "2026-11-23")
    assert "0 days measured, 1 skipped" in capsys.readouterr().out
