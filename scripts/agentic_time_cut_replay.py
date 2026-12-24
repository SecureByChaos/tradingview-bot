"""Would a shorter, time-based scratch exit have helped Agentic AI? Replays real premium ticks.

Run on the server, read-only:

    python -m scripts.agentic_time_cut_replay --db data/trading.db

WHY (24 Dec 2026)
-----------------
On 24 Dec three Bank Nifty call wins made +Rs 2,262 and one put (bought 14:02)
lost Rs 1,726: it never traded above entry (MFE 0.18%), fell ~17%, and was
closed by AGENTIC_SCRATCH_EXIT at the 15-minute mark. The 254-trade review
showed the same shape across history: 48 trades closed by the scratch exit or
the stop lost Rs 86,578, and 9 in 10 of them never reached +1%.

The loss-based cut (scripts/agentic_early_cut_replay.py: exit at -X% while
never +1%) was not reliably better, because real winners also dip that far
before running. This asks the other question: cut on TIME instead of depth.
The live scratch rule already exits at 15 minutes if the trade has never been
+1%; would the same rule at 5, 7 or 10 minutes have been better? It only helps
if dead trades fall faster than eventual winners take to get going.

WHAT IT DOES
------------
For every closed AGENTIC_AI trade with recorded ticks, walk its 30-second
premium ticks in time order. For each candidate T minutes: at the first tick
at least T minutes after entry, if the running peak has never reached
+--mfe-floor% (default 1%, the same floor the live scratch rule uses), the
trade is exited at that tick's price. A trade that confirmed earlier, or that
had already closed before T (stop, target, giveback), keeps its real outcome.
Net P&L for a cut trade is recomputed with app.trade_costs at the cut price.

Reports per T: trades cut, how many of those actually ended as winners (what
the rule gives up), how many were real losers it shortened, the rupee change
overall, by index and by direction, a 90% bootstrap CI that resamples whole
trading days, and the change in each chronological half (a rule that only
works in one half is not trusted).

LIMITS: ticks are ~30s apart, so the exit is the first sampled price at or
after T minutes -- the same granularity the live 30s monitor has. A cut trade
can't be re-entered in the replay, though live it might have been. Trades with
fewer than 2 ticks are skipped and counted. Nothing in app/ is changed.
"""
from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone

from scripts.agentic_early_cut_replay import day_bootstrap
from app.trade_costs import estimate_round_trip_cost

MIN_DAYS_TRUST = 20


@dataclass
class Trade:
    trade_id: str
    day: str
    index_symbol: str
    signal: str
    entry_time: datetime
    entry: float
    quantity: int
    net: float
    ticks: list[tuple[datetime, float]]


def parse_ts(value) -> datetime:
    """A DB timestamp as naive UTC. Plain sqlite3 returns both entry_time (written by
    Python as UTC) and recorded_at (SQLite CURRENT_TIMESTAMP, UTC) as text with no
    offset; if one ever carries an offset, normalise it to UTC first."""
    text = str(value).replace("Z", "+00:00").replace("T", " ")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def load_trades(conn: sqlite3.Connection) -> tuple[list[Trade], int]:
    """(trades with >= 2 ticks, count skipped)."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT trade_id, entry_time, index_symbol, signal, entry_price, quantity, net_pnl "
        "FROM strategy_trades WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' ORDER BY entry_time"
    ).fetchall()
    ticks: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for tick in conn.execute(
        "SELECT t.trade_id, t.premium, t.recorded_at FROM strategy_trade_ticks t "
        "JOIN strategy_trades s ON s.trade_id = t.trade_id "
        "WHERE s.origin = 'AGENTIC_AI' AND s.status = 'CLOSED' ORDER BY t.trade_id, t.recorded_at, t.id"
    ):
        ticks[str(tick["trade_id"])].append((parse_ts(tick["recorded_at"]), float(tick["premium"])))
    trades, skipped = [], 0
    for row in rows:
        series = ticks.get(str(row["trade_id"]), [])
        if len(series) < 2 or not row["entry_price"] or not row["entry_time"]:
            skipped += 1
            continue
        entry_time = parse_ts(row["entry_time"])
        # Day in IST for grouping (UTC + 5:30); trading days never straddle midnight IST.
        ist_day = datetime.fromtimestamp(entry_time.replace(tzinfo=timezone.utc).timestamp() + 19800,
                                         tz=timezone.utc).date().isoformat()
        trades.append(Trade(str(row["trade_id"]), ist_day, str(row["index_symbol"]), str(row["signal"]),
                            entry_time, float(row["entry_price"]), int(row["quantity"] or 0),
                            float(row["net_pnl"] or 0.0), series))
    return trades, skipped


def time_cut_price(trade: Trade, minutes: float, mfe_floor_percent: float) -> float | None:
    """Premium at which the T-minute rule would have exited, or None if it never fires."""
    peak = trade.entry
    for ts, price in trade.ticks:
        peak = max(peak, price)
        if (peak - trade.entry) / trade.entry * 100 >= mfe_floor_percent:
            return None  # confirmed: the rule disarms, same as the live scratch rule
        if (ts - trade.entry_time).total_seconds() >= minutes * 60:
            return price
    return None  # closed before T minutes: keeps its real outcome


def counterfactual_net(trade: Trade, price: float) -> float:
    gross = (price - trade.entry) * trade.quantity
    return gross - estimate_round_trip_cost(trade.entry, price, trade.quantity).total


def evaluate(trades: list[Trade], minutes: float, mfe_floor_percent: float) -> dict:
    cut = cut_winners = cut_losers = 0
    cut_winners_net = 0.0
    by_day: dict[str, float] = defaultdict(float)
    by_index: dict[str, float] = defaultdict(float)
    by_signal: dict[str, float] = defaultdict(float)
    for trade in trades:
        by_day[trade.day] += 0.0
        price = time_cut_price(trade, minutes, mfe_floor_percent)
        if price is None:
            continue
        delta = counterfactual_net(trade, price) - trade.net
        cut += 1
        if trade.net > 0:
            cut_winners += 1
            cut_winners_net += trade.net
        else:
            cut_losers += 1
        by_day[trade.day] += delta
        by_index[trade.index_symbol] += delta
        by_signal[trade.signal] += delta
    days = sorted(by_day)
    half = len(days) // 2
    halves = (sum(by_day[d] for d in days[:half]), sum(by_day[d] for d in days[half:]))
    return {"cut": cut, "cut_winners": cut_winners, "cut_losers": cut_losers,
            "cut_winners_net": cut_winners_net, "delta": sum(by_day.values()),
            "by_index": dict(by_index), "by_signal": dict(by_signal),
            "ci": day_bootstrap(by_day), "days": len(days), "halves": halves}


def verdict(result: dict) -> str:
    if not result["ci"]:
        return "too few days to judge"
    lo, hi = result["ci"]
    if lo > 0 and all(h > 0 for h in result["halves"]):
        return "RELIABLY BETTER (CI above zero and positive in both halves)"
    if hi < 0:
        return "RELIABLY WORSE"
    if lo > 0:
        return "CI above zero but NOT positive in both halves -- not trusted"
    return "no reliable difference"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--minutes", default="5,7,10",
                        help="comma-separated exit times in minutes (default 5,7,10; live rule is 15)")
    parser.add_argument("--mfe-floor", type=float, default=1.0,
                        help="rule disarms once the trade has been this %% in profit (default 1, as live)")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    trades, skipped = load_trades(conn)
    actual = sum(t.net for t in trades)
    print(f"{len(trades)} closed Agentic AI trades with tick history ({skipped} skipped: fewer than 2 ticks)")
    print(f"actual net on these trades: Rs {actual:,.0f}\n")
    print(f"Rule: at T minutes after entry, exit if the trade has never been +{args.mfe_floor:g}% in profit\n")
    minutes_list = [float(x) for x in args.minutes.split(",") if x.strip()]
    if 15.0 not in minutes_list:
        minutes_list.append(15.0)  # reference: what the live 15-minute rule looks like in this replay
    for minutes in minutes_list:
        r = evaluate(trades, minutes, args.mfe_floor)
        ci = f"90% CI by day [{r['ci'][0]:+,.0f}, {r['ci'][1]:+,.0f}]" if r["ci"] else "no CI"
        thin = "  [thin: fewer than 20 days]" if r["days"] < MIN_DAYS_TRUST else ""
        label = " (reference: live rule; change vs reality should be near 0)" if minutes == 15.0 else ""
        print(f"  exit at {minutes:g} min{label}: {r['cut']:3} trades cut -- {r['cut_losers']} real losers shortened, "
              f"{r['cut_winners']} real winners cut (Rs {r['cut_winners_net']:,.0f} of wins given up)")
        print(f"      net change Rs {r['delta']:+,.0f} -> new total Rs {actual + r['delta']:,.0f}   {ci}{thin}")
        print(f"      first half Rs {r['halves'][0]:+,.0f}, second half Rs {r['halves'][1]:+,.0f}   -> {verdict(r)}")
        idx = "  ".join(f"{k} {v:+,.0f}" for k, v in sorted(r["by_index"].items()))
        sig = "  ".join(f"{k} {v:+,.0f}" for k, v in sorted(r["by_signal"].items()))
        if idx:
            print(f"      by index: {idx}    by direction: {sig}")
    print("\nPositive change = the shorter rule would have made money. Ticks are ~30s apart, like the live monitor.")


if __name__ == "__main__":
    main()
