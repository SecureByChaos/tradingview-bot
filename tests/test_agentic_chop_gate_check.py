import sqlite3
from datetime import datetime, timedelta

from scripts.agentic_chop_gate_check import Trade, chop_blocked_ids, cooldown_blocked_ids, load_trades


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, index_symbol TEXT, signal TEXT,"
                 " entry_time TEXT, exit_time TEXT, result TEXT, net_pnl REAL, profit_loss REAL)")
    conn.execute("CREATE TABLE agentic_ai_logs (trade_id TEXT, adx REAL, chop_efficiency_ratio REAL)")
    return conn


T0 = datetime(2026, 12, 15, 5, 0)


def _t(i, sig, entry_min, exit_min, result, index="NIFTY"):
    return Trade(f"t{i}", index, sig, T0 + timedelta(minutes=entry_min), T0 + timedelta(minutes=exit_min), result, 0.0)


def test_cooldown_blocks_only_same_direction_reentry_soon_after_a_win():
    trades = [
        _t(1, "BUY_PE", 0, 15, "WIN"),
        _t(2, "BUY_PE", 20, 35, "LOSS"),      # 5 min after a win -> blocked
        _t(3, "BUY_PE", 40, 55, "WIN"),       # last same-dir was a LOSS -> kept
        _t(4, "BUY_CE", 60, 70, "LOSS"),      # other direction -> kept
        _t(5, "BUY_PE", 100, 110, "LOSS"),    # 45 min after the win -> kept
        _t(6, "BUY_PE", 112, 120, "LOSS", index="BANKNIFTY"),  # other index -> kept
    ]
    assert cooldown_blocked_ids(trades, 30) == {"t2"}


def test_chop_blocked_ids_needs_both_conditions_and_a_reading():
    conn = _db()
    conn.executemany("INSERT INTO agentic_ai_logs VALUES (?,?,?)",
                     [("a", 13.0, 0.22), ("b", 30.0, 0.1), ("c", 15.0, 0.5), ("d", None, 0.1)])
    blocked, covered = chop_blocked_ids(conn)
    assert blocked == {"a"}
    assert covered == {"a", "b", "c"}


def test_load_trades_reads_closed_agentic_rows_only():
    conn = _db()
    conn.executemany(
        "INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?,?)",
        [("x", "AGENTIC_AI", "CLOSED", "NIFTY", "BUY_PE", "2026-12-15 05:00:00", "2026-12-15 05:15:00", "WIN", 10.0, 12.0),
         ("y", "AUTONOMOUS_AI", "CLOSED", "NIFTY", "BUY_PE", "2026-12-15 05:00:00", "2026-12-15 05:15:00", "WIN", 1.0, 1.0),
         ("z", "AGENTIC_AI", "OPEN", "NIFTY", "BUY_PE", "2026-12-15 05:00:00", None, "OPEN", None, None)],
    )
    trades = load_trades(conn)
    assert [t.trade_id for t in trades] == ["x"]
    assert trades[0].net == 10.0
