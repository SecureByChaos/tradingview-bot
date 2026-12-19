import sqlite3
from datetime import date, datetime, timedelta

from scripts.agentic_confirmation_check import (
    Candles,
    Trade,
    evaluate,
    index_decision,
    load_trades,
    net_at,
    parse_utc_to_ist,
    premium_decision,
)

ENTRY = datetime(2026, 12, 1, 11, 0, 20)


def _trade(direction=1, net=-500.0, mfe=0.0, exit_after=20, ticks=None, index="BANKNIFTY", day_shift=0):
    entry = ENTRY + timedelta(days=day_shift)
    if ticks is None:
        ticks = [(entry + timedelta(seconds=30 * k), 100.0) for k in range(1, 40)]
    return Trade("t", index, direction, entry, entry + timedelta(minutes=exit_after), 100.0, 95.0, 30, net, mfe, ticks)


def _candles(closes_by_minute):
    """closes_by_minute: {minute offset from 11:00: close}."""
    base = datetime(2026, 12, 1, 11, 0)
    return Candles([(base + timedelta(minutes=m), c) for m, c in closes_by_minute.items()])


def test_parse_utc_to_ist_shifts_naive_utc():
    assert parse_utc_to_ist("2026-12-18 04:17:00") == datetime(2026, 12, 18, 9, 47)


def test_index_confirmation_keeps_when_move_continues_and_reprices_at_tick():
    # reference = bar 10:59, confirmation for wait 2 = bar 11:01 (completed 11:02)
    candles = _candles({-1: 1000.0, 0: 1001.0, 1: 1001.0})
    ticks = [(datetime(2026, 12, 1, 11, 2, 5), 104.0)]
    d = index_decision(_trade(ticks=ticks), candles, wait=2, threshold_pct=0.05)
    assert d.action == "keep" and d.premium == 104.0


def test_index_confirmation_skips_when_move_reverses_or_too_small():
    candles = _candles({-1: 1000.0, 0: 999.0, 1: 999.5})
    assert index_decision(_trade(), candles, wait=2, threshold_pct=0.0).action == "skip"
    small = _candles({-1: 1000.0, 0: 1000.2, 1: 1000.2})
    assert index_decision(_trade(), small, wait=2, threshold_pct=0.05).action == "skip"


def test_index_confirmation_is_signed_for_puts():
    candles = _candles({-1: 1000.0, 0: 999.0, 1: 998.0})
    ticks = [(datetime(2026, 12, 1, 11, 2, 0), 103.0)]
    assert index_decision(_trade(direction=-1, ticks=ticks), candles, wait=2, threshold_pct=0.1).action == "keep"


def test_trade_closed_before_wait_is_reported_not_scored():
    candles = _candles({-1: 1000.0, 0: 1001.0, 4: 1003.0})
    assert index_decision(_trade(exit_after=2), candles, wait=5, threshold_pct=0.0).action == "closed_early"
    assert premium_decision(_trade(exit_after=2), wait=3, threshold_pct=0.0).action == "closed_early"


def test_missing_candles_or_ticks_is_no_data():
    assert index_decision(_trade(), Candles([]), wait=2, threshold_pct=0.0).action == "no_data"
    candles = _candles({-1: 1000.0, 0: 1001.0, 1: 1002.0})
    assert index_decision(_trade(ticks=[]), candles, wait=2, threshold_pct=0.0).action == "no_data"


def test_premium_confirmation_thresholds():
    up = [(ENTRY + timedelta(minutes=3), 101.5)]
    assert premium_decision(_trade(ticks=up), wait=3, threshold_pct=1.0).action == "keep"
    assert premium_decision(_trade(ticks=up), wait=3, threshold_pct=2.0).action == "skip"
    flat = [(ENTRY + timedelta(minutes=3), 100.0)]
    assert premium_decision(_trade(ticks=flat), wait=3, threshold_pct=0.0).action == "skip"


def test_evaluate_skip_removes_net_and_keep_charges_reentry():
    up = [(ENTRY + timedelta(minutes=3), 102.0)]
    flat = [(ENTRY + timedelta(minutes=3, days=1), 99.0)]
    keep = _trade(net=-200.0, mfe=5.0, ticks=up)
    skip = _trade(net=-800.0, mfe=0.2, ticks=flat, day_shift=1)
    r = evaluate([keep, skip], lambda t: premium_decision(t, 3, 0.0))
    reentry = net_at(102.0, 95.0, 30) - net_at(100.0, 95.0, 30)
    assert r.kept == 1 and r.skipped == 1 and r.bad_skipped == 1
    assert abs(r.delta - (800.0 + reentry)) < 1e-6
    assert reentry < 0  # entering later at a higher premium costs money


def test_load_trades_reads_db_and_mfe_from_ticks(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, index_symbol TEXT, signal TEXT,"
                 " entry_time TEXT, exit_time TEXT, entry_price REAL, exit_price REAL, quantity INT, net_pnl REAL,"
                 " highest_price REAL)")
    conn.execute("CREATE TABLE strategy_trade_ticks (trade_id TEXT, premium REAL, recorded_at TEXT)")
    conn.execute("INSERT INTO strategy_trades VALUES ('a','AGENTIC_AI','CLOSED','NIFTY','BUY_PE',"
                 "'2026-12-01 05:30:00','2026-12-01 05:50:00',100,110,65,500,NULL)")
    conn.execute("INSERT INTO strategy_trades VALUES ('b','AUTONOMOUS_AI','CLOSED','NIFTY','BUY_PE',"
                 "'2026-12-01 05:30:00','2026-12-01 05:50:00',100,110,65,500,NULL)")
    conn.execute("INSERT INTO strategy_trade_ticks VALUES ('a',112,'2026-12-01 05:40:00')")
    conn.commit()
    trades = load_trades(conn)
    assert len(trades) == 1
    t = trades[0]
    assert t.direction == -1 and t.entry_ist == datetime(2026, 12, 1, 11, 0)
    assert abs(t.mfe_pct - 12.0) < 1e-9 and t.day == date(2026, 12, 1)


def test_permutation_test_flags_a_rule_that_skips_exactly_the_losers():
    from scripts.agentic_confirmation_check import permutation_test

    skip = [-500.0] * 10 + [800.0] * 10   # skipping a winner costs its net; skipping a loser gains
    keep = [0.0] * 20
    best = 800.0 * 10                     # rule skips exactly the 10 losers
    mean, p_better, p_worse = permutation_test(skip, keep, 10, best)
    assert p_better < 0.01 and p_worse > 0.99 and mean < best
    mean, p_better, _ = permutation_test(skip, keep, 10, mean)
    assert p_better > 0.3
