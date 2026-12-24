from datetime import datetime

from scripts import agentic_rule_check as m

HEADER = ["Strategy", "Origin", "Entry Time (IST)", "Exit Time (IST)", "Signal", "Strike", "Result", "Status",
          "Net P&L (Rs)", "AI Confidence"]


def _write(path, rows):
    import csv
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        w.writerows(rows)


def _row(idx, entry, exit_, net, signal="BUY_PE", conf="0.70", origin="Agentic AI", status="CLOSED"):
    strategy = f"Agentic AI - {'Nifty 50' if idx == 'N' else 'Bank Nifty'}"
    return [strategy, origin, entry, exit_, signal, "100", "WIN" if net > 0 else "LOSS", status, str(net), conf]


def _trade(idx="BANKNIFTY", signal="BUY_PE", entry=(10, 0), exit_=(10, 10), net=100.0, conf=0.7, day=1):
    return m.Trade(key=(idx, entry, day), index=idx, signal=signal,
                   entry=datetime(2026, 12, day, *entry), exit=datetime(2026, 12, day, *exit_),
                   net=net, win=net > 0, confidence=conf)


def test_load_filters_origin_status_and_dedupes(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    rows = [
        _row("B", "22-Dec-2026 10:00 AM IST", "22-Dec-2026 10:10 AM IST", 500),
        _row("N", "22-Dec-2026 11:00 AM IST", "22-Dec-2026 11:10 AM IST", -200),
        _row("B", "22-Dec-2026 12:00 PM IST", "", 50, status="OPEN"),
        _row("B", "22-Dec-2026 12:05 PM IST", "22-Dec-2026 12:10 PM IST", 50, origin="Autonomous AI"),
    ]
    _write(a, rows)
    _write(b, rows[:1])
    trades = m.load_trades([str(a), str(b)])
    assert [t.index for t in trades] == ["BANKNIFTY", "NIFTY"]
    assert trades[0].entry == datetime(2026, 12, 22, 10, 0)


def test_cooldown_blocks_only_after_a_win_in_same_direction():
    rule = m.post_win_cooldown(30)
    win = _trade(entry=(10, 0), exit_=(10, 10), net=500)
    assert rule(_trade(entry=(10, 20)), [win])
    assert not rule(_trade(entry=(10, 45)), [win])          # 35 min after exit
    assert not rule(_trade(entry=(10, 20), signal="BUY_CE"), [win])
    assert not rule(_trade(entry=(10, 20), idx="NIFTY"), [win])
    loss = _trade(entry=(10, 0), exit_=(10, 10), net=-500)
    assert not rule(_trade(entry=(10, 20)), [loss])


def test_cooldown_ignores_blocked_trades():
    # first trade wins, second is blocked by cooldown, third arrives 35 min after the win: allowed.
    trades = [
        _trade(entry=(10, 0), exit_=(10, 10), net=500),
        _trade(entry=(10, 20), exit_=(10, 30), net=-300),
        _trade(entry=(10, 45), exit_=(10, 55), net=200),
    ]
    assert m.apply_rule(trades, m.post_win_cooldown(30)) == [False, True, False]


def test_max_per_day_and_stop_after_losses():
    trades = [_trade(entry=(10, i), exit_=(10, i + 1), net=-100) for i in range(0, 10, 2)]
    assert m.apply_rule(trades, m.max_per_index_per_day(3)) == [False, False, False, True, True]
    assert m.apply_rule(trades, m.stop_after_losses(2)) == [False, False, True, True, True]


def test_score_delta_halves_and_pass_logic():
    trades = []
    for day in range(1, 21):
        trades.append(_trade(idx="NIFTY", entry=(10, 0), exit_=(10, 5), net=-300, day=day))
        trades.append(_trade(idx="BANKNIFTY", entry=(11, 0), exit_=(11, 5), net=200, day=day))
    r = m.score("skip nifty", trades, m.skip_index("NIFTY"))
    assert r.blocked == 20 and r.delta == 6000
    assert r.delta_half == (3000, 3000)
    assert r.ci[0] > 0 and r.p_random <= 0.05
    assert r.passes
    worse = m.score("skip bank", trades, m.skip_index("BANKNIFTY"))
    assert worse.delta == -4000 and not worse.passes
