import sqlite3
from datetime import date, datetime, timedelta

from scripts.agentic_entry_stretch_check import (
    Bar,
    Series,
    TradeRow,
    build_trades,
    catch_ratio_bar,
    compute_metrics,
    evaluate_rule,
    five_minute_atr,
    load_trades,
    parse_utc_to_ist,
)


def _ramp(day, start_price, step, minutes, start=(9, 15), width=2.0):
    """1-minute bars rising by `step` per minute, each with a fixed high-low width."""
    t0 = datetime(day.year, day.month, day.day, *start)
    bars, price = [], start_price
    for k in range(minutes):
        bars.append(Bar(t0 + timedelta(minutes=k), price + width / 2, price - width / 2, price))
        price += step
    return bars


def _trade(net, mfe, value, day=date(2026, 12, 1), index="BANKNIFTY", metric="move_30_atr"):
    return TradeRow("t", index, "BUY_CE", datetime.combine(day, datetime.min.time()), net, mfe, {metric: value})


def test_parse_utc_to_ist_shifts_naive_utc():
    assert parse_utc_to_ist("2026-12-18 04:17:00") == datetime(2026, 12, 18, 9, 47)


def test_five_minute_atr_needs_four_buckets():
    day = date(2026, 12, 1)
    assert five_minute_atr(_ramp(day, 100, 0.0, 15)) is None
    atr = five_minute_atr(_ramp(day, 100, 0.0, 30, width=2.0))
    assert abs(atr - 2.0) < 1e-9


def test_move_is_signed_in_trade_direction():
    day = date(2026, 12, 1)
    series = Series(_ramp(day, 100, 1.0, 90))
    entry = datetime(2026, 12, 1, 10, 30)
    up = compute_metrics(series, entry, +1)
    down = compute_metrics(series, entry, -1)
    assert up["move_30_atr"] > 0 and down["move_30_atr"] < 0
    assert abs(up["move_30_pct"] - (30 / (175 - 30) * 100)) < 1e-6
    assert up["range_pos"] > 0.95 and down["range_pos"] < 0.05


def test_lookback_is_clipped_at_the_open():
    day = date(2026, 12, 1)
    series = Series(_ramp(day, 100, 1.0, 40))
    m = compute_metrics(series, datetime(2026, 12, 1, 9, 45), +1)
    # 60-minute lookback can't go before 09:15, so it equals the move since the open
    assert m["move_60_atr"] == m["move_30_atr"]


def test_level_distance_uses_nearest_level_behind():
    day = date(2026, 12, 1)
    prev = _ramp(date(2026, 11, 30), 50, 0.0, 30)  # prev-day levels ~50, far below
    today = _ramp(day, 100, 0.0, 60)                # flat at 100: open/OR levels at entry
    series = Series(prev + today)
    m = compute_metrics(series, datetime(2026, 12, 1, 10, 10), +1)
    assert m["level_dist_atr"] == 0.0


def test_no_metrics_without_candles():
    series = Series(_ramp(date(2026, 12, 1), 100, 1.0, 60))
    assert compute_metrics(series, datetime(2026, 12, 2, 10, 0), +1) is None


def test_evaluate_rule_counts_and_delta():
    trades = [
        _trade(-1000, 0.2, 2.0, date(2026, 12, 1)),  # bad, blocked
        _trade(-500, 0.5, 0.2, date(2026, 12, 2)),   # bad, kept
        _trade(800, 5.0, 2.5, date(2026, 12, 3)),    # good, blocked
        _trade(3000, 20.0, 0.1, date(2026, 12, 4)),  # big winner, kept
    ]
    r = evaluate_rule(trades, "move_30_atr", 1.0)
    assert (r.blocked, r.bad_blocked, r.good_blocked) == (2, 1, 1)
    assert r.delta == 200  # skipping -1000 and +800
    assert r.big_blocked == 0
    assert abs(r.catch_ratio - (0.5 / 0.5)) < 1e-9


def test_catch_ratio_bar():
    trades = [_trade(-1000, 0.2, 0), _trade(1210, 5.0, 0)]
    assert abs(catch_ratio_bar(trades) - 1.21) < 1e-9


def test_build_trades_end_to_end():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, index_symbol TEXT,"
                 " signal TEXT, entry_time TEXT, net_pnl REAL, entry_price REAL, highest_price REAL)")
    conn.execute("CREATE TABLE strategy_trade_ticks (id INTEGER PRIMARY KEY, trade_id TEXT, premium REAL)")
    conn.executemany("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?)", [
        ("a", "AGENTIC_AI", "CLOSED", "BANKNIFTY", "BUY_CE", "2026-12-01 04:45:00", -900, 100, 100),
        ("b", "AUTONOMOUS_AI", "CLOSED", "BANKNIFTY", "BUY_CE", "2026-12-01 04:45:00", 50, 100, 100),
    ])
    conn.executemany("INSERT INTO strategy_trade_ticks (trade_id, premium) VALUES (?,?)",
                     [("a", 100.5), ("a", 95.0)])
    raw = load_trades(conn)
    assert [r[0] for r in raw] == ["a"]
    series = {"BANKNIFTY": Series(_ramp(date(2026, 12, 1), 100, 1.0, 120))}
    trades, skipped = build_trades(raw, series)
    assert skipped == 0 and len(trades) == 1
    t = trades[0]
    assert t.bad and abs(t.mfe_pct - 0.5) < 1e-9
    assert t.entry_ist == datetime(2026, 12, 1, 10, 15)
