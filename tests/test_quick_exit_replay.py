"""Tests for scripts/quick_exit_replay.py -- the min-hold counterfactual for
Autonomous AI's fast AI_DISCRETION_EXIT closes (8 Dec 2026)."""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timedelta

import pytest

from scripts import quick_exit_replay as qer

ENTRY = datetime(2026, 12, 1, 11, 0)


def _trade(**overrides) -> qer.QuickExit:
    values = dict(
        trade_id="t1", index_symbol="NIFTY", option_type="PE", expiry="15DEC2026", quantity=75,
        entry_price=100.0, exit_price=97.0, stoploss=85.0, target=130.0,
        entry_ist=ENTRY, exit_ist=ENTRY + timedelta(minutes=5, seconds=10), highest_price=100.5,
        tradingsymbol="NIFTY15DEC2625000PE", symboltoken="123",
    )
    values.update(overrides)
    return qer.QuickExit(**values)


def _bars(start_minute: int, closes: list[float], spread: float = 0.5) -> list[qer.Bar]:
    return [(ENTRY + timedelta(minutes=start_minute + i), c + spread, c - spread, c) for i, c in enumerate(closes)]


def test_unchanged_when_already_held_past_min_hold():
    trade = _trade(exit_ist=ENTRY + timedelta(minutes=12))
    assert qer.replay_min_hold(trade, _bars(13, [101.0] * 5), 10) == ("UNCHANGED", 97.0)


def test_held_to_min_hold_exits_at_last_bar_close():
    trade = _trade()
    bars = _bars(6, [98.0, 99.0, 101.0, 103.0])  # 11:06-11:09, each ends by 11:10
    assert qer.replay_min_hold(trade, bars, 10) == ("HELD_TO_MIN_HOLD", 103.0)


def test_bars_before_exit_or_after_horizon_are_ignored():
    trade = _trade()
    before = _bars(3, [50.0])  # would hit the stop, but it's before the real exit
    inside = _bars(6, [98.0, 99.0, 100.0, 104.0])
    after = _bars(10, [200.0])  # would hit the target, but it's past the horizon
    assert qer.replay_min_hold(trade, before + inside + after, 10) == ("HELD_TO_MIN_HOLD", 104.0)


def test_stoploss_fires_during_the_hold():
    trade = _trade(highest_price=103.0)  # MFE 3% so the never-confirmed cap can't fire
    bars = _bars(6, [96.0, 84.0, 90.0, 95.0])
    assert qer.replay_min_hold(trade, bars, 10) == ("STOPLOSS", 85.0)


def test_target_fires_during_the_hold():
    trade = _trade()
    bars = _bars(6, [105.0, 131.0, 110.0, 110.0])
    assert qer.replay_min_hold(trade, bars, 10) == ("TARGET", 130.0)


def test_bar_touching_stop_and_target_scores_as_the_stop():
    trade = _trade(highest_price=103.0)
    bars = [(ENTRY + timedelta(minutes=6), 140.0, 80.0, 100.0)] + _bars(7, [100.0, 100.0, 100.0])
    assert qer.replay_min_hold(trade, bars, 10) == ("STOPLOSS", 85.0)


def test_never_confirmed_cap_fires_when_mfe_never_cleared_one_percent():
    trade = _trade(highest_price=100.5)
    bars = _bars(6, [96.0, 94.0, 95.0, 96.0])
    assert qer.replay_min_hold(trade, bars, 10) == ("NEVER_CONFIRMED_STOP", 95.0)


def test_never_confirmed_cap_does_not_fire_once_mfe_cleared_one_percent():
    trade = _trade(highest_price=102.0)
    bars = _bars(6, [96.0, 94.0, 95.0, 96.0])
    assert qer.replay_min_hold(trade, bars, 10) == ("HELD_TO_MIN_HOLD", 96.0)


def test_trading_end_cutoff_closes_the_position():
    entry = datetime(2026, 12, 1, 14, 52)
    trade = _trade(entry_ist=entry, exit_ist=entry + timedelta(minutes=4))
    bars = [(entry + timedelta(minutes=5 + i), 101.5, 100.5, 101.0) for i in range(20)]  # 14:57 onward
    assert qer.replay_min_hold(trade, bars, 30) == ("TIME_CUTOFF", 101.0)


def test_returns_none_when_bars_do_not_cover_the_window():
    trade = _trade()
    assert qer.replay_min_hold(trade, [], 10) is None
    # Bars stop at 11:06 but the hold runs to 11:15 -- not scoreable.
    assert qer.replay_min_hold(trade, _bars(6, [99.0]), 15) is None


def test_index_bars_to_premium_put_moves_opposite_to_index():
    index_bars = [(ENTRY, 25010.0, 24990.0, 24990.0)]
    out = qer.index_bars_to_premium(index_bars, 25000.0, 100.0, lam=-80.0)
    ts, high, low, close = out[0]
    assert close == pytest.approx(100.0 * (1 + -80.0 * (24990.0 / 25000.0 - 1)))
    assert close > 100.0  # index fell, put rose
    assert high >= close >= low


def test_index_bars_to_premium_call_moves_with_index():
    out = qer.index_bars_to_premium([(ENTRY, 25010.0, 24990.0, 25010.0)], 25000.0, 100.0, lam=60.0)
    assert out[0][3] > 100.0


def test_outcome_rupee_delta_uses_quantity_and_exit_prices():
    outcome = qer.Outcome(_trade(), "HELD_TO_MIN_HOLD", 103.0)
    assert outcome.delta_rupees == pytest.approx((103.0 - 97.0) * 75)
    assert outcome.delta_percent == pytest.approx(6.0)


def _seed_db(path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE strategy_trades (
            trade_id TEXT, origin TEXT, exit_reason TEXT, status TEXT, index_symbol TEXT, option_type TEXT,
            expiry TEXT, quantity INTEGER, entry_price REAL, exit_price REAL, stoploss REAL, target REAL,
            entry_time TEXT, exit_time TEXT, highest_price REAL, tradingsymbol TEXT, symboltoken TEXT
        );
        CREATE TABLE candles (index_symbol TEXT, interval TEXT, ts_ist TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);
        """
    )
    # Stored as naive UTC, the way the app writes them (05:30 UTC = 11:00 IST).
    rows = [
        ("quick", "AUTONOMOUS_AI", "AI_DISCRETION_EXIT", "CLOSED", "2026-12-01 05:30:00.000000", "2026-12-01 05:35:10.000000"),
        ("slow", "AUTONOMOUS_AI", "AI_DISCRETION_EXIT", "CLOSED", "2026-12-01 05:30:00.000000", "2026-12-01 05:55:00.000000"),
        ("other_reason", "AUTONOMOUS_AI", "STOPLOSS", "CLOSED", "2026-12-01 05:30:00.000000", "2026-12-01 05:33:00.000000"),
        ("other_origin", "AGENTIC_AI", "AI_DISCRETION_EXIT", "CLOSED", "2026-12-01 05:30:00.000000", "2026-12-01 05:33:00.000000"),
    ]
    for trade_id, origin, reason, status, entry, exit_ in rows:
        connection.execute(
            "INSERT INTO strategy_trades VALUES (?,?,?,?,'NIFTY','PE','15DEC2026',75,100,97,85,130,?,?,100.5,'NIFTY15DEC2625000PE','123')",
            (trade_id, origin, reason, status, entry, exit_),
        )
    for i in range(40):
        ts = ENTRY + timedelta(minutes=i)
        connection.execute(
            "INSERT INTO candles VALUES ('NIFTY','ONE_MINUTE',?,25000,25005,24995,?,0)",
            (ts.isoformat(sep=" "), 25000.0 - i),
        )
    connection.commit()
    connection.close()


def test_load_trades_filters_origin_reason_and_hold(tmp_path):
    db = tmp_path / "t.db"
    _seed_db(db)
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    trades = qer._load_trades(connection, max_hold_minutes=10)
    connection.close()
    assert [t.trade_id for t in trades] == ["quick"]
    assert trades[0].entry_ist == ENTRY  # +5:30 shift applied


def test_run_end_to_end_with_archive_and_model(tmp_path, monkeypatch, caplog):
    db = tmp_path / "t.db"
    _seed_db(db)
    archive = tmp_path / "option_candles"
    archive.mkdir()
    with (archive / "NIFTY15DEC2625000PE_123.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp_ist", "open", "high", "low", "close", "volume"])
        for i in range(6, 40):
            ts = ENTRY + timedelta(minutes=i)
            writer.writerow([ts.isoformat(), 100, 101 + i * 0.1, 99 + i * 0.1, 100 + i * 0.1, 0])
    monkeypatch.setattr("scripts.stall_exit_backtest.OPTION_CANDLE_DIR", archive)
    monkeypatch.setattr(qer, "lambda_for", lambda *a, **k: (-80.0, False))

    with caplog.at_level("INFO", logger="quick_exit_replay"):
        assert qer.run(str(db), 10.0, (10, 15)) == 0
    text = caplog.text
    assert "1 trades closed by AI_DISCRETION_EXIT within 10 minutes" in text
    assert "Contracts found in data/option_candles/: 1 of 1" in text
    assert "EXACT" in text and "ESTIMATE" in text
    assert "HELD_TO_MIN_HOLD=1" in text


def test_run_reports_nothing_to_replay(tmp_path, caplog):
    db = tmp_path / "t.db"
    _seed_db(db)
    with caplog.at_level("INFO", logger="quick_exit_replay"):
        assert qer.run(str(db), 1.0, (10,)) == 1
