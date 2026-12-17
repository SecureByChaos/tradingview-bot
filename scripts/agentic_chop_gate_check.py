"""Would Agentic AI's two 17 Dec 2026 opt-in entry gates have helped, on real history?

Run on the server, read-only:

    python -m scripts.agentic_chop_gate_check --db data/trading.db

PART 1 -- weak-and-choppy block (AgenticAISettings.chop_gate_enabled).
Joins agentic_ai_logs (one row per decision, with the ADX and last-hour
efficiency ratio the model saw) to strategy_trades on trade_id, so only
decisions that actually opened a trade -- i.e. have a real outcome -- are
counted. A trade is "would be blocked" when ADX < 25 AND efficiency ratio
< 0.3, the trap registry's CHOP_WEAK_TREND rule exactly. agentic_ai_logs only
exists from 7 Dec 2026, so this population is small by construction.

PART 2 -- post-win re-entry cooldown (post_win_cooldown_enabled). Needs only
strategy_trades: a trade "would be blocked" when the most recent earlier
CLOSED AGENTIC_AI trade on the same index and direction was a WIN that
exited less than --cooldown minutes before this one's entry. Uses the full
AGENTIC_AI history.

For each part: n / win rate / net P&L for the would-be-blocked group and the
rest, plus a bootstrap 90% CI on the per-trade net P&L difference. Same
discipline as every gate backtest here: only call it supported when the CI
excludes zero and both sides have at least 20 trades. "Not enough evidence"
is a normal result, not a failure. Nothing in app/ is changed by this.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

ADX_FLOOR = 25.0  # app.ai.trap_registry.ADX_CHOP_FLOOR
EFFICIENCY_FLOOR = 0.3  # app.ai.trap_registry.CHOP_EFFICIENCY_FLOOR
MIN_TRUST = 20


@dataclass
class Trade:
    trade_id: str
    index_symbol: str
    signal: str
    entry: datetime
    exit: datetime | None
    result: str
    net: float


def _parse(ts) -> datetime | None:
    if ts is None:
        return None
    text = str(ts).replace("Z", "+00:00")
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    # Stored as UTC; strip any offset so naive and aware rows compare alike.
    return value.replace(tzinfo=None) if value.tzinfo is None else (value - value.utcoffset()).replace(tzinfo=None)


def _net(row: sqlite3.Row) -> float:
    for key in ("net_pnl", "profit_loss"):
        value = row[key] if key in row.keys() else None
        if value is not None:
            return float(value)
    return 0.0


def load_trades(conn: sqlite3.Connection) -> list[Trade]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM strategy_trades WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' ORDER BY entry_time"
    ).fetchall()
    trades = []
    for row in rows:
        entry = _parse(row["entry_time"])
        if entry is None:
            continue
        trades.append(Trade(row["trade_id"], row["index_symbol"], row["signal"], entry,
                            _parse(row["exit_time"]), str(row["result"]), _net(row)))
    return trades


def chop_blocked_ids(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """(trade_ids the chop gate would block, trade_ids with a reading at all)."""
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT trade_id, adx, chop_efficiency_ratio FROM agentic_ai_logs WHERE trade_id IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return set(), set()
    blocked, covered = set(), set()
    for row in rows:
        if row["adx"] is None or row["chop_efficiency_ratio"] is None:
            continue
        covered.add(row["trade_id"])
        if row["adx"] < ADX_FLOOR and row["chop_efficiency_ratio"] < EFFICIENCY_FLOOR:
            blocked.add(row["trade_id"])
    return blocked, covered


def cooldown_blocked_ids(trades: list[Trade], minutes: int) -> set[str]:
    blocked = set()
    for i, trade in enumerate(trades):
        earlier = [
            t for t in trades[:i]
            if t.index_symbol == trade.index_symbol and t.signal == trade.signal
            and t.exit is not None and t.exit <= trade.entry
        ]
        if not earlier:
            continue
        last = max(earlier, key=lambda t: t.exit)
        if last.result == "WIN" and trade.entry - last.exit < timedelta(minutes=minutes):
            blocked.add(trade.trade_id)
    return blocked


def _bootstrap_diff(a: list[float], b: list[float], n: int = 4000, seed: int = 7) -> tuple[float, float] | None:
    if len(a) < 2 or len(b) < 2:
        return None
    rng = random.Random(seed)
    diffs = sorted(
        sum(rng.choice(a) for _ in a) / len(a) - sum(rng.choice(b) for _ in b) / len(b) for _ in range(n)
    )
    return diffs[int(0.05 * n)], diffs[int(0.95 * n) - 1]


def _line(label: str, group: list[Trade]) -> str:
    if not group:
        return f"  {label:28} n=  0"
    wins = sum(t.result == "WIN" for t in group)
    net = sum(t.net for t in group)
    return (f"  {label:28} n={len(group):3}  win={100 * wins / len(group):5.1f}%  "
            f"net=Rs{net:10.2f}  per_trade=Rs{net / len(group):8.2f}")


def report(title: str, blocked: list[Trade], kept: list[Trade]) -> None:
    print(title)
    print(_line("would be BLOCKED", blocked))
    print(_line("would be kept", kept))
    ci = _bootstrap_diff([t.net for t in blocked], [t.net for t in kept])
    if ci is None:
        print("  not enough trades on one side to compare")
    else:
        lo, hi = ci
        thin = min(len(blocked), len(kept)) < MIN_TRUST
        if hi < 0:
            verdict = "blocked group RELIABLY WORSE -- supports the gate"
        elif lo > 0:
            verdict = "blocked group RELIABLY BETTER -- gate would hurt"
        else:
            verdict = "no reliable difference"
        print(f"  per-trade difference (blocked - kept) 90% CI: [{lo:.0f}, {hi:.0f}]  -> {verdict}"
              + ("  [below the 20-trade trust minimum]" if thin else ""))
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--cooldown", type=int, default=30, help="post-win cooldown minutes (default 30)")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    trades = load_trades(conn)
    print(f"{len(trades)} closed Agentic AI trades\n")

    blocked, covered = chop_blocked_ids(conn)
    with_reading = [t for t in trades if t.trade_id in covered]
    report(
        f"PART 1 -- weak-and-choppy block (ADX < {ADX_FLOOR:.0f} and efficiency < {EFFICIENCY_FLOOR}); "
        f"{len(with_reading)} trades have a logged reading",
        [t for t in with_reading if t.trade_id in blocked],
        [t for t in with_reading if t.trade_id not in blocked],
    )

    cool = cooldown_blocked_ids(trades, args.cooldown)
    report(
        f"PART 2 -- post-win re-entry cooldown ({args.cooldown} min), all history",
        [t for t in trades if t.trade_id in cool],
        [t for t in trades if t.trade_id not in cool],
    )


if __name__ == "__main__":
    main()
