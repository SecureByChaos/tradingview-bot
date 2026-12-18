import sqlite3
from datetime import datetime, timedelta

from scripts.agentic_momentum_miss_check import (
    CandleSeries,
    Cycle,
    build_cycles,
    load_candles,
    session_bootstrap_mean,
)

DAY = datetime(2026, 12, 17)


def _series(start, closes):
    return CandleSeries([(start + timedelta(minutes=i), c) for i, c in enumerate(closes)])


def test_close_at_uses_latest_candle_within_gap():
    s = _series(DAY.replace(hour=10), [100.0, 101.0, 102.0])
    assert s.close_at(DAY.replace(hour=10, minute=1)) == 101.0
    assert s.close_at(DAY.replace(hour=10, minute=4)) == 102.0       # 2 min after last -> ok
    assert s.close_at(DAY.replace(hour=10, minute=9)) is None        # stale
    assert s.close_at(DAY.replace(hour=9, minute=59)) is None        # before first


def test_build_cycles_signs_forward_move_by_prior_direction():
    # 10:00 -> 11:00 up 1%, then +0.5% more by 11:30, back to start of move by 12:00.
    closes = {DAY.replace(hour=10): 100.0, DAY.replace(hour=11): 101.0,
              DAY.replace(hour=11, minute=30): 101.505, DAY.replace(hour=12): 100.0}
    s = CandleSeries(list(closes.items()))
    # log timestamp is UTC: 11:00 IST == 05:30 UTC
    cycles, skipped = build_cycles([("2026-12-17 05:30:00", "NIFTY", "NONE", "NEUTRAL")], {"NIFTY": s})
    assert skipped == 0
    c = cycles[0]
    assert round(c.prior_pct, 3) == 1.0
    assert round(c.forward_pct[30], 3) == 0.5      # carried on
    assert c.forward_pct[60] < 0                    # reversed by +60


def test_build_cycles_down_move_continuation_is_positive():
    closes = {DAY.replace(hour=10): 100.0, DAY.replace(hour=11): 99.0,
              DAY.replace(hour=11, minute=30): 98.0, DAY.replace(hour=12): 97.0}
    cycles, _ = build_cycles([("2026-12-17 05:30:00", "NIFTY", "NONE", None)],
                             {"NIFTY": CandleSeries(list(closes.items()))})
    assert cycles[0].prior_pct < 0
    assert cycles[0].forward_pct[30] > 0 and cycles[0].forward_pct[60] > 0


def test_build_cycles_skips_late_and_missing_data():
    closes = {DAY.replace(hour=13, minute=45): 100.0, DAY.replace(hour=14, minute=45): 101.0,
              DAY.replace(hour=15, minute=15): 101.0, DAY.replace(hour=15, minute=45): 101.0}
    s = CandleSeries(list(closes.items()))
    rows = [
        ("2026-12-17 09:15:00", "NIFTY", "NONE", None),     # 14:45 IST -> +60 runs past 15:30
        ("2026-12-17 05:30:00", "BANKNIFTY", "NONE", None),  # no candles for this index
    ]
    cycles, skipped = build_cycles(rows, {"NIFTY": s})
    assert cycles == [] and skipped == 2


def _cycle(day_offset, fwd, index="NIFTY"):
    return Cycle(DAY + timedelta(days=day_offset), index, "NONE", None, 0.5, {30: fwd, 60: fwd})


def test_session_bootstrap_detects_consistent_continuation():
    cycles = [_cycle(d, 0.3 + 0.01 * d) for d in range(10) for _ in range(3)]
    lo, hi = session_bootstrap_mean(cycles, 30)
    assert lo > 0


def test_session_bootstrap_needs_two_sessions():
    assert session_bootstrap_mean([_cycle(0, 0.3), _cycle(0, 0.4)], 30) is None


def test_load_candles_reads_one_minute_only():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE candles (index_symbol TEXT, interval TEXT, ts_ist TEXT, close REAL)")
    conn.executemany("INSERT INTO candles VALUES (?,?,?,?)", [
        ("NIFTY", "ONE_MINUTE", "2026-12-17 10:00:00", 100.0),
        ("NIFTY", "FIVE_MINUTE", "2026-12-17 10:00:00", 999.0),
    ])
    series = load_candles(conn, {"NIFTY"})
    assert series["NIFTY"].close_at(DAY.replace(hour=10)) == 100.0
