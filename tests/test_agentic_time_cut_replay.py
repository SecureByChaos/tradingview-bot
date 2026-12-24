import sqlite3
from datetime import datetime, timedelta

from scripts.agentic_time_cut_replay import (
    Trade,
    evaluate,
    load_trades,
    parse_ts,
    time_cut_price,
    verdict,
)

T0 = datetime(2026, 12, 24, 8, 32)  # 14:02 IST


def _trade(prices, net=-500.0, day="2026-12-24", tid="t", signal="BUY_PE", step_seconds=30):
    ticks = [(T0 + timedelta(seconds=step_seconds * (i + 1)), p) for i, p in enumerate(prices)]
    return Trade(tid, day, "BANKNIFTY", signal, T0, 100.0, 30, net, ticks)


def test_cuts_a_dead_trade_at_the_first_tick_past_t():
    # ticks every 30s, never above +1%: at 5 min (10th tick) exit at that tick's price
    prices = [99.0 - i for i in range(20)]
    assert time_cut_price(_trade(prices), 5, 1.0) == prices[9]


def test_disarms_once_confirmed_before_t():
    prices = [100.5, 101.2, 98.0, 95.0] + [90.0] * 20
    assert time_cut_price(_trade(prices), 5, 1.0) is None


def test_confirmation_after_t_is_too_late():
    # dead for 5 minutes, then rallies: the 5-minute rule still cuts it
    prices = [99.0] * 10 + [110.0] * 10
    assert time_cut_price(_trade(prices), 5, 1.0) == 99.0


def test_trade_closed_before_t_keeps_its_real_outcome():
    assert time_cut_price(_trade([97.0, 90.0, 85.0]), 5, 1.0) is None


def test_evaluate_counts_winners_and_losers_and_halves():
    dead_loser = _trade([99.0 - 0.5 * i for i in range(30)], net=-1700.0, tid="a", day="2026-12-23")
    late_winner = _trade([99.5] * 12 + [115.0] * 10, net=1500.0, tid="b", day="2026-12-24", signal="BUY_CE")
    r = evaluate([dead_loser, late_winner], 5, 1.0)
    assert r["cut"] == 2 and r["cut_losers"] == 1 and r["cut_winners"] == 1
    assert r["cut_winners_net"] == 1500.0
    assert r["days"] == 2
    assert set(r["by_signal"]) == {"BUY_PE", "BUY_CE"}
    # loser cut at ~95 beats its -1700; winner cut at 99.5 gives up most of +1500
    assert r["halves"][0] > 0 and r["halves"][1] < 0


def test_verdict_requires_both_halves():
    assert verdict({"ci": (100.0, 900.0), "halves": (500.0, 300.0)}).startswith("RELIABLY BETTER")
    assert "NOT positive in both halves" in verdict({"ci": (100.0, 900.0), "halves": (800.0, -50.0)})
    assert verdict({"ci": (-900.0, -100.0), "halves": (-1.0, -1.0)}) == "RELIABLY WORSE"
    assert verdict({"ci": None, "halves": (0.0, 0.0)}) == "too few days to judge"


def test_parse_ts_normalises_offsets_to_utc():
    assert parse_ts("2026-12-24 08:32:00") == datetime(2026, 12, 24, 8, 32)
    assert parse_ts("2026-12-24T14:02:00+05:30") == datetime(2026, 12, 24, 8, 32)


def test_load_trades_reads_ticks_and_ist_day(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, entry_time TEXT, "
                 "index_symbol TEXT, signal TEXT, entry_price REAL, quantity INT, net_pnl REAL)")
    conn.execute("CREATE TABLE strategy_trade_ticks (id INTEGER PRIMARY KEY, trade_id TEXT, premium REAL, recorded_at TEXT)")
    rows = [("a", "AGENTIC_AI", "CLOSED", "2026-12-23 19:00:00.123456"),  # 00:30 IST on 24 Dec
            ("b", "AUTONOMOUS_AI", "CLOSED", "2026-12-24 05:00:00"),
            ("c", "AGENTIC_AI", "CLOSED", "2026-12-24 05:00:00")]
    for tid, origin, status, ts in rows:
        conn.execute("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?,?)",
                     (tid, origin, status, ts, "BANKNIFTY", "BUY_PE", 100.0, 30, -10.0))
    for tid, ts, p in [("a", "2026-12-23 19:00:30", 99.0), ("a", "2026-12-23 19:01:00", 98.0),
                       ("b", "2026-12-24 05:00:30", 99.0), ("b", "2026-12-24 05:01:00", 98.0),
                       ("c", "2026-12-24 05:00:30", 99.0)]:
        conn.execute("INSERT INTO strategy_trade_ticks (trade_id, premium, recorded_at) VALUES (?,?,?)", (tid, p, ts))
    conn.commit()
    trades, skipped = load_trades(sqlite3.connect(db))
    assert [t.trade_id for t in trades] == ["a"]
    assert skipped == 1  # "c" has only one tick
    assert trades[0].day == "2026-12-24"
    assert trades[0].ticks[1] == (datetime(2026, 12, 23, 19, 1), 98.0)
