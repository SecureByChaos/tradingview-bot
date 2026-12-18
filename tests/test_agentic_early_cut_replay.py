import sqlite3

from scripts.agentic_early_cut_replay import (
    Trade,
    counterfactual_net,
    cut_price,
    day_bootstrap,
    evaluate,
    load_trades,
)


def _trade(ticks, net=-500.0, day="2026-12-18", index="BANKNIFTY", tid="t"):
    return Trade(tid, day, index, 100.0, 30, net, ticks)


def test_cut_fires_on_a_never_confirmed_trade():
    assert cut_price(_trade([99.5, 97.0, 94.0, 90.0]), 5, 1.0) == 94.0


def test_cut_disarms_once_the_trade_confirms_first():
    # +1.5% first, then a deep dip: the rule must not fire
    assert cut_price(_trade([101.5, 96.0, 90.0]), 5, 1.0) is None


def test_cut_never_fires_above_the_line():
    assert cut_price(_trade([99.0, 96.0, 98.0]), 5, 1.0) is None


def test_counterfactual_net_includes_costs():
    trade = _trade([95.0])
    net = counterfactual_net(trade, 95.0)
    assert net < (95.0 - 100.0) * 30  # costs make it worse than the gross loss


def test_evaluate_counts_winners_given_up():
    loser = _trade([98.0, 94.0, 85.0], net=-500.0, tid="a")
    dipping_winner = _trade([96.0, 94.5, 110.0], net=300.0, tid="b", day="2026-12-17")
    result = evaluate([loser, dipping_winner], 5, 1.0)
    assert result["cut"] == 2
    assert result["cut_winners"] == 1 and result["cut_winners_net"] == 300.0
    expected = (counterfactual_net(loser, 94.0) + 500.0) + (counterfactual_net(dipping_winner, 94.5) - 300.0)
    assert abs(result["delta"] - expected) < 1e-6


def test_day_bootstrap_detects_consistent_gain():
    lo, hi = day_bootstrap({f"d{i}": 100.0 + i for i in range(15)})
    assert lo > 0


def test_day_bootstrap_needs_two_days():
    assert day_bootstrap({"d1": 50.0}) is None


def test_load_trades_orders_ticks_and_skips_thin():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE strategy_trades (trade_id TEXT, origin TEXT, status TEXT, entry_time TEXT,"
                 " index_symbol TEXT, entry_price REAL, quantity INTEGER, net_pnl REAL)")
    conn.execute("CREATE TABLE strategy_trade_ticks (id INTEGER PRIMARY KEY, trade_id TEXT, premium REAL, recorded_at TEXT)")
    conn.executemany("INSERT INTO strategy_trades VALUES (?,?,?,?,?,?,?,?)", [
        ("a", "AGENTIC_AI", "CLOSED", "2026-12-18 05:00:00", "NIFTY", 100.0, 75, -200.0),
        ("b", "AGENTIC_AI", "CLOSED", "2026-12-18 06:00:00", "NIFTY", 100.0, 75, 50.0),
        ("c", "AUTONOMOUS_AI", "CLOSED", "2026-12-18 06:00:00", "NIFTY", 100.0, 75, 50.0),
    ])
    conn.executemany("INSERT INTO strategy_trade_ticks (trade_id, premium, recorded_at) VALUES (?,?,?)", [
        ("a", 97.0, "2026-12-18 05:01:00"), ("a", 99.0, "2026-12-18 05:00:30"),
        ("b", 101.0, "2026-12-18 06:00:30"),
        ("c", 90.0, "2026-12-18 06:00:30"), ("c", 80.0, "2026-12-18 06:01:00"),
    ])
    trades, skipped = load_trades(conn)
    assert [t.trade_id for t in trades] == ["a"]
    assert trades[0].ticks == [99.0, 97.0]
    assert skipped == 1
