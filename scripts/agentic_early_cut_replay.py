"""Would an early loss cut have helped Agentic AI? Replays real 30-second premium ticks.

Run on the server, read-only:

    python -m scripts.agentic_early_cut_replay --db data/trading.db

WHY (18 Dec 2026)
-----------------
The 213-trade export showed the losses are concentrated in trades that never
work: 44 trades that never reached +1% lost Rs 68,605, and the 15-minute
AGENTIC_SCRATCH_EXIT fires only after they are typically 7-16% down. Autonomous
AI already has a "never-confirmed loss cap" (exit at -5% if it has never been
+1%, checked every 30s). Whether the same idea helps Agentic AI could not be
answered from the export: it has each trade's best and worst point, but not
which came first, so a winner that dipped 5% before running can't be told
apart from a loser. strategy_trade_ticks has the order.

WHAT IT DOES
------------
For every closed AGENTIC_AI trade with recorded ticks, walk its premium ticks
in time order (the 30s samples the live monitor wrote while the trade was
open). For each candidate cut X%: if the premium falls to -X% or worse from
entry while the running peak has never reached +--mfe-floor% (default 1%), the
trade is cut at that tick's price. Otherwise it keeps its real outcome. Net
P&L for a cut trade is recomputed with app.trade_costs at the cut price.

Reports per X: trades cut, how many of those actually ended as winners (the
cost of the rule), the rupee change overall and by index, and a 90% bootstrap
CI on the total change that resamples whole trading days (trades on one day
are not independent).

LIMITS, stated plainly: ticks are ~30s apart, so the replay exits at the first
sampled price past the line, which approximates the live 30s monitor rather
than an exact stop fill. Trades with fewer than 2 ticks are skipped and
counted. Nothing in app/ is changed by this script.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from app.trade_costs import estimate_round_trip_cost

MIN_DAYS_TRUST = 20


@dataclass
class Trade:
    trade_id: str
    day: str
    index_symbol: str
    entry: float
    quantity: int
    net: float
    ticks: list[float]


def _day(ts) -> str:
    text = str(ts).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        return text[:10]


def load_trades(conn: sqlite3.Connection) -> tuple[list[Trade], int]:
    """(trades with >= 2 ticks, count skipped for missing ticks)."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT trade_id, entry_time, index_symbol, entry_price, quantity, net_pnl "
        "FROM strategy_trades WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' ORDER BY entry_time"
    ).fetchall()
    ticks: dict[str, list[float]] = defaultdict(list)
    for tick in conn.execute(
        "SELECT t.trade_id, t.premium FROM strategy_trade_ticks t "
        "JOIN strategy_trades s ON s.trade_id = t.trade_id "
        "WHERE s.origin = 'AGENTIC_AI' AND s.status = 'CLOSED' ORDER BY t.trade_id, t.recorded_at, t.id"
    ):
        ticks[str(tick["trade_id"])].append(float(tick["premium"]))
    trades, skipped = [], 0
    for row in rows:
        series = ticks.get(str(row["trade_id"]), [])
        if len(series) < 2 or not row["entry_price"]:
            skipped += 1
            continue
        trades.append(Trade(str(row["trade_id"]), _day(row["entry_time"]), str(row["index_symbol"]),
                            float(row["entry_price"]), int(row["quantity"] or 0),
                            float(row["net_pnl"] or 0.0), series))
    return trades, skipped


def cut_price(trade: Trade, cut_percent: float, mfe_floor_percent: float) -> float | None:
    """Premium at which the rule would have exited, or None if it never fires."""
    peak = trade.entry
    for price in trade.ticks:
        peak = max(peak, price)
        if (peak - trade.entry) / trade.entry * 100 >= mfe_floor_percent:
            return None  # confirmed: the rule disarms for the rest of the trade
        if (price - trade.entry) / trade.entry * 100 <= -cut_percent:
            return price
    return None


def counterfactual_net(trade: Trade, price: float) -> float:
    gross = (price - trade.entry) * trade.quantity
    cost = estimate_round_trip_cost(trade.entry, price, trade.quantity).total
    return gross - cost


def day_bootstrap(deltas_by_day: dict[str, float], n: int = 4000, seed: int = 13) -> tuple[float, float] | None:
    days = list(deltas_by_day.values())
    if len(days) < 2:
        return None
    rng = random.Random(seed)
    totals = sorted(sum(rng.choice(days) for _ in days) for _ in range(n))
    return totals[int(0.05 * n)], totals[int(0.95 * n) - 1]


def evaluate(trades: list[Trade], cut_percent: float, mfe_floor_percent: float) -> dict:
    cut, cut_winners, cut_winners_net = 0, 0, 0.0
    by_day: dict[str, float] = defaultdict(float)
    by_index: dict[str, float] = defaultdict(float)
    for trade in trades:
        by_day[trade.day] += 0.0
        price = cut_price(trade, cut_percent, mfe_floor_percent)
        if price is None:
            continue
        delta = counterfactual_net(trade, price) - trade.net
        cut += 1
        if trade.net > 0:
            cut_winners += 1
            cut_winners_net += trade.net
        by_day[trade.day] += delta
        by_index[trade.index_symbol] += delta
    return {"cut": cut, "cut_winners": cut_winners, "cut_winners_net": cut_winners_net,
            "delta": sum(by_day.values()), "by_index": dict(by_index),
            "ci": day_bootstrap(by_day), "days": len(by_day)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--cuts", default="3,4,5,6,8", help="comma-separated loss cuts in %% (default 3,4,5,6,8)")
    parser.add_argument("--mfe-floor", type=float, default=1.0,
                        help="rule disarms once the trade has been this %% in profit (default 1)")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    trades, skipped = load_trades(conn)
    actual = sum(t.net for t in trades)
    print(f"{len(trades)} closed Agentic AI trades with tick history ({skipped} skipped: fewer than 2 ticks)")
    print(f"actual net on these trades: Rs {actual:,.0f}\n")
    print(f"Rule: exit when down X% while the trade has never been +{args.mfe_floor:g}% in profit\n")
    for cut in [float(x) for x in args.cuts.split(",") if x.strip()]:
        r = evaluate(trades, cut, args.mfe_floor)
        if r["ci"]:
            lo, hi = r["ci"]
            verdict = ("RELIABLY BETTER" if lo > 0 else "RELIABLY WORSE" if hi < 0 else "no reliable difference")
            ci = f"90% CI by day [{lo:+,.0f}, {hi:+,.0f}] -> {verdict}"
        else:
            ci = "too few days for a CI"
        thin = "  [thin: fewer than 20 days]" if r["days"] < MIN_DAYS_TRUST else ""
        idx = "  ".join(f"{k} {v:+,.0f}" for k, v in sorted(r["by_index"].items()))
        print(f"  cut at -{cut:g}%: {r['cut']:3} trades cut, {r['cut_winners']} of them were real winners "
              f"(Rs {r['cut_winners_net']:,.0f} given up)")
        print(f"      net change Rs {r['delta']:+,.0f}  ->  new total Rs {actual + r['delta']:,.0f}   {ci}{thin}")
        if idx:
            print(f"      by index: {idx}")
    print("\nPositive change = the rule would have made money. Ticks are ~30s apart, matching the live monitor.")


if __name__ == "__main__":
    main()
