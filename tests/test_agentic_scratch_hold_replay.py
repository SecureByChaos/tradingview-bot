"""scripts/agentic_scratch_hold_replay.py (30 Dec 2026): continues scratched
Agentic AI trades from their real exit on archived 1-minute option candles."""

from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta

from scripts import agentic_scratch_hold_replay as mod

ENTRY = datetime(2026, 12, 30, 11, 42)
EXIT = datetime(2026, 12, 30, 11, 57)


def _trade(**overrides) -> mod.ScratchTrade:
    values = dict(trade_id="t1", day="2026-12-30", index_symbol="BANKNIFTY", signal="BUY_PE",
                  tradingsymbol="BANKNIFTY27JAN2662900PE", symboltoken="123", entry_ist=ENTRY, exit_ist=EXIT,
                  entry=100.0, exit_price=96.35, stoploss=83.25, target=133.5, peak_before_exit=100.5,
                  quantity=30, net=-200.0)
    values.update(overrides)
    return mod.ScratchTrade(**values)


def _bars(*prices, start=EXIT + timedelta(minutes=1)):
    """(ts, high, low, close) per minute; each price is (high, low, close) or one value for all three."""
    out = []
    for offset, price in enumerate(prices):
        high, low, close = price if isinstance(price, tuple) else (price, price, price)
        out.append((start + timedelta(minutes=offset), high, low, close))
    return out


RULES = mod.ExitRules()


def test_no_scratch_holds_to_target():
    bars = _bars(97, 105, 120, (140, 130, 138))
    outcome = mod.replay(_trade(), bars, None, RULES)
    assert outcome.reason == "TARGET"
    assert outcome.exit_price == 133.5
    assert outcome.net > 0


def test_no_scratch_can_run_to_the_full_stop():
    outcome = mod.replay(_trade(), _bars(95, 90, (86, 80, 82)), None, RULES)
    assert outcome.reason == "STOPLOSS"
    assert outcome.exit_price == 83.25


def test_stop_checked_before_target_in_the_same_bar():
    outcome = mod.replay(_trade(), _bars((140, 80, 100)), None, RULES)
    assert outcome.reason == "STOPLOSS"


def test_longer_window_scratches_at_t_if_never_confirmed():
    # entry 11:42 -> 20-minute window is 12:02; bars from 11:58 stay below +1%
    bars = _bars(97, 98, 99, 98, 97, 96, 95)
    outcome = mod.replay(_trade(), bars, 20, RULES)
    assert outcome.reason == "SCRATCH_20M"
    assert outcome.exit_time == datetime(2026, 12, 30, 12, 2)
    assert outcome.exit_price == 97


def test_longer_window_disarms_once_the_trade_confirms():
    bars = _bars(99, (101.5, 99, 101), 100, 100, 100, 100, (136, 100, 135))
    outcome = mod.replay(_trade(), bars, 20, RULES)
    assert outcome.reason == "TARGET"


def test_midrange_cap_arms_on_the_peak_and_trails():
    # peak 106 (+6%) arms the 2%/0.70 cap at 106 - 0.7*6 = 101.8
    outcome = mod.replay(_trade(), _bars((106, 100, 105), (104, 101, 101)), None, RULES)
    assert outcome.reason == "AGENTIC_MIDRANGE_GIVEBACK_STOP"
    assert abs(outcome.exit_price - 101.8) < 1e-9


def test_giveback_stop_is_the_tighter_trail_above_twelve_percent():
    # peak 120 (+20%): giveback 120 - 0.3*20 = 114 beats mid-range 120 - 0.7*20 = 106
    outcome = mod.replay(_trade(), _bars((120, 100, 119), (118, 113, 113)), None, RULES)
    assert outcome.reason == "GIVEBACK_STOP"
    assert abs(outcome.exit_price - 114.0) < 1e-9


def test_trails_can_be_switched_off():
    rules = mod.ExitRules(giveback=False, midrange=False)
    outcome = mod.replay(_trade(), _bars((120, 100, 119), (118, 113, 113), 112), None, rules)
    assert outcome is None  # archive ends mid-session with nothing hit: unresolved


def test_square_off_closes_at_the_bar_close():
    bars = _bars(98, 99, start=datetime(2026, 12, 30, 15, 14))
    outcome = mod.replay(_trade(), bars, None, RULES)
    assert outcome.reason == "TIME_EXIT"
    assert outcome.exit_price == 99
    assert outcome.exit_time.time() == time(15, 15)


def test_no_bars_after_exit_is_uncovered():
    bars = _bars(97, start=EXIT - timedelta(minutes=5))
    assert mod.replay(_trade(), bars, None, RULES) is None


def test_evaluate_reports_delta_against_reality():
    trade = _trade(net=-200.0)
    result = mod.evaluate([trade], {"t1": _bars(110, (136, 120, 135))}, None, RULES)
    assert result["n"] == 1
    assert result["winners"] == 1
    assert result["delta"] > 200


def test_load_scratch_trades_reads_only_agentic_scratch_exits(tmp_path):
    path = tmp_path / "t.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, exit_reason TEXT, "
        "index_symbol TEXT, signal TEXT, tradingsymbol TEXT, symboltoken TEXT, entry_time TEXT, exit_time TEXT, "
        "entry_price REAL, exit_price REAL, stoploss REAL, target REAL, highest_price REAL, quantity INTEGER, "
        "net_pnl REAL)"
    )
    row = ("BANKNIFTY", "BUY_PE", "SYM", "1", "2026-12-30 06:12:00", "2026-12-30 06:27:00",
           100.0, 96.35, 83.25, 133.5, 100.5, 30, -200.0)
    conn.execute("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("a", "AGENTIC_AI", "CLOSED", "AGENTIC_SCRATCH_EXIT", *row))
    conn.execute("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("b", "AGENTIC_AI", "CLOSED", "STOPLOSS", *row))
    conn.execute("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("c", "AUTONOMOUS_AI", "CLOSED", "AGENTIC_SCRATCH_EXIT", *row))
    conn.commit()
    trades = mod.load_scratch_trades(conn)
    assert [t.trade_id for t in trades] == ["a"]
    assert trades[0].entry_ist == datetime(2026, 12, 30, 11, 42)  # UTC + 5:30
    assert trades[0].exit_ist == datetime(2026, 12, 30, 11, 57)
    assert trades[0].peak_before_exit == 100.5
