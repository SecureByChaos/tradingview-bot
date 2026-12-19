"""Would waiting a few minutes for confirmation have improved Agentic AI's entries?

Run on the server, read-only:

    python -m scripts.agentic_confirmation_check --db data/trading.db

WHY (19 Dec 2026)
-----------------
The 991-trade export (19 Jun-18 Dec, every strategy) showed trades that never
reached +1% losing money in every strategy that has run: Agentic AI -Rs 68,605,
Autonomous AI -Rs 73,014, AI Origination -Rs 54,865, Quick Scalp -Rs 25,883.
Those trades go wrong almost at once (median MAE about -8%). A pullback entry
(wait for a dip) was already ruled out -- winners take off without dipping. This
checks the opposite: when the agent says BUY, wait W minutes and enter only if
the move has CONTINUED in the trade's direction; otherwise skip the trade.

TWO WAYS TO CONFIRM, each swept over waits W = 1, 2, 3, 5 minutes
-----------------------------------------------------------------
  index    the index (stored 1-minute candles) moved more than X% in the trade's
           direction between the last completed bar before entry and the last
           completed bar W minutes later. X = 0, 0.03, 0.05, 0.10.
  premium  the option premium (the trade's own 30s strategy_trade_ticks) is at
           least X% above the original entry price W minutes after entry.
           X = 0, 1, 2.

WHAT IT REPORTS, per (confirmation, W, X)
-----------------------------------------
  - trades kept (confirmed) and skipped; bad / good / big winners skipped
    ("bad" = never reached +1% MFE, "big winner" = net > 0 and MFE >= 12%)
  - delta = change in total net vs what actually happened:
      skipped trade   -> its net is removed
      confirmed trade -> re-priced at the premium W minutes later (real tick),
                         same exit price, costs recomputed with app.trade_costs
  - the average re-entry cost on kept trades (how much later = worse price)
  - a 90% bootstrap CI on the delta, resampling whole trading days
  - a random benchmark: wait the same W minutes, then skip the same number of
    trades chosen at random (2,000 draws). p = share of random draws that did at
    least as well. If the trades lose overall, skipping anything "helps", so the
    rule must beat this, not just zero.
  - the delta per index.

Trades that had already CLOSED before the wait ended are reported separately and
left out of the delta: a delayed entry would have happened after the real exit,
and there is no data on what it would have done. Read their count and net
alongside the result -- if they are mostly fast stop-losses, the real rule would
have skipped many of them, which the delta here does not credit.

A rule is worth building only if it beats random skipping (p <= 0.05), its
delta CI is above zero, it skips few or no big winners, and helps on both indices.

LIMITS: the exit is held fixed (a later entry would shift a percentage stop and
target), ticks are ~30s apart, and the index uses 1-minute candles. Nothing in
app/ is changed by this script.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.trade_costs import estimate_round_trip_cost

IST_OFFSET = timedelta(hours=5, minutes=30)
MAX_CANDLE_GAP = timedelta(minutes=3)
TICK_TOLERANCE = timedelta(seconds=60)
BAD_MFE_PERCENT = 1.0
BIG_WIN_MFE_PERCENT = 12.0
MIN_DAYS_TRUST = 20
MIN_SKIPPED_TRUST = 10

WAITS = (1, 2, 3, 5)
INDEX_THRESHOLDS = (0.0, 0.03, 0.05, 0.10)
PREMIUM_THRESHOLDS = (0.0, 1.0, 2.0)


def parse_utc_to_ist(ts) -> datetime | None:
    """DB timestamps come back from plain sqlite3 as naive UTC text; shift to IST."""
    if ts is None:
        return None
    try:
        value = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = (value - value.utcoffset()).replace(tzinfo=None)
    return value + IST_OFFSET


class Candles:
    """1-minute index closes keyed by bar start time (IST)."""

    def __init__(self, bars: list[tuple[datetime, float]]):
        bars = sorted(bars)
        self.times = [t for t, _ in bars]
        self.closes = [c for _, c in bars]

    def close_at_or_before(self, when: datetime) -> tuple[datetime, float] | None:
        i = bisect_right(self.times, when) - 1
        if i < 0 or when - self.times[i] > MAX_CANDLE_GAP:
            return None
        return self.times[i], self.closes[i]


@dataclass
class Trade:
    trade_id: str
    index: str
    direction: int
    entry_ist: datetime
    exit_ist: datetime
    entry_price: float
    exit_price: float
    quantity: int
    net: float
    mfe_pct: float
    ticks: list[tuple[datetime, float]] = field(default_factory=list)

    @property
    def day(self) -> date:
        return self.entry_ist.date()

    @property
    def bad(self) -> bool:
        return self.mfe_pct < BAD_MFE_PERCENT

    @property
    def big_winner(self) -> bool:
        return self.net > 0 and self.mfe_pct >= BIG_WIN_MFE_PERCENT

    def premium_near(self, when: datetime) -> float | None:
        """Nearest recorded premium within TICK_TOLERANCE of `when`."""
        best = None
        for ts, premium in self.ticks:
            gap = abs(ts - when)
            if gap <= TICK_TOLERANCE and (best is None or gap < best[0]):
                best = (gap, premium)
        return best[1] if best else None


def net_at(entry: float, exit_: float, quantity: int) -> float:
    return (exit_ - entry) * quantity - estimate_round_trip_cost(entry, exit_, quantity).total


@dataclass
class Decision:
    """What the rule does with one trade.

    action: keep | skip | closed_early | no_data. `premium` is the option price at
    the moment the wait ended -- the re-entry price if kept, and needed for skipped
    trades too, so the random benchmark can re-price whichever trades it keeps.
    """

    action: str
    premium: float | None = None


def index_decision(trade: Trade, candles: Candles, wait: int, threshold_pct: float) -> Decision:
    entry_minute = trade.entry_ist.replace(second=0, microsecond=0)
    ref = candles.close_at_or_before(entry_minute - timedelta(minutes=1))
    conf = candles.close_at_or_before(entry_minute + timedelta(minutes=wait - 1))
    if ref is None or conf is None or conf[0] <= ref[0]:
        return Decision("no_data")
    confirm_time = conf[0] + timedelta(minutes=1)  # when that bar completed
    if confirm_time >= trade.exit_ist:
        return Decision("closed_early")
    premium = trade.premium_near(confirm_time)
    if premium is None:
        return Decision("no_data")
    move_pct = trade.direction * (conf[1] - ref[1]) / ref[1] * 100
    return Decision("keep" if move_pct > threshold_pct else "skip", premium)


def premium_decision(trade: Trade, wait: int, threshold_pct: float) -> Decision:
    when = trade.entry_ist + timedelta(minutes=wait)
    if when >= trade.exit_ist:
        return Decision("closed_early")
    premium = trade.premium_near(when)
    if premium is None:
        return Decision("no_data")
    confirmed = premium > trade.entry_price if threshold_pct == 0 else premium >= trade.entry_price * (1 + threshold_pct / 100)
    return Decision("keep" if confirmed else "skip", premium)


def day_bootstrap(delta_by_day: dict[date, float], n: int = 4000, seed: int = 17) -> tuple[float, float] | None:
    days = list(delta_by_day.values())
    if len(days) < 2:
        return None
    rng = random.Random(seed)
    totals = sorted(sum(rng.choice(days) for _ in days) for _ in range(n))
    return totals[int(0.05 * n)], totals[int(0.95 * n) - 1]


def permutation_test(skip_changes: list[float], keep_changes: list[float], n_skip: int, rule_delta: float,
                     n: int = 2000, seed: int = 23) -> tuple[float, float, float]:
    """Benchmark: wait the same W minutes, then skip n_skip trades chosen at RANDOM.

    Returns (mean benchmark delta, p_better, p_worse): the share of random draws
    that did at least as well / at least as badly as the rule. When the trades
    lose money overall skipping anything "helps", and waiting re-prices every kept
    trade, so the rule has to beat this, not zero.
    """
    m = len(skip_changes)
    if m == 0:
        return 0.0, 1.0, 1.0
    base = sum(keep_changes)
    swing = [s - k for s, k in zip(skip_changes, keep_changes)]
    rng = random.Random(seed)
    totals = [base + sum(swing[i] for i in rng.sample(range(m), n_skip)) for _ in range(n)]
    better = sum(x >= rule_delta - 1e-9 for x in totals) / n
    worse = sum(x <= rule_delta + 1e-9 for x in totals) / n
    return sum(totals) / n, better, worse


@dataclass
class RuleResult:
    kept: int = 0
    skipped: int = 0
    bad_skipped: int = 0
    good_skipped: int = 0
    big_skipped: int = 0
    closed_early: int = 0
    closed_early_net: float = 0.0
    closed_early_bad: int = 0
    no_data: int = 0
    delta: float = 0.0
    reentry_cost: float = 0.0
    random_delta: float = 0.0
    p_better: float = 1.0
    p_worse: float = 1.0
    per_index: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    ci: tuple[float, float] | None = None
    days: int = 0


def evaluate(trades: list[Trade], decide) -> RuleResult:
    result = RuleResult()
    by_day: dict[date, float] = defaultdict(float)
    skip_changes: list[float] = []
    keep_changes: list[float] = []
    for t in trades:
        d = decide(t)
        if d.action == "no_data":
            result.no_data += 1
            continue
        if d.action == "closed_early":
            result.closed_early += 1
            result.closed_early_net += t.net
            result.closed_early_bad += t.bad
            continue
        skip_change = -t.net
        keep_change = net_at(d.premium, t.exit_price, t.quantity) - net_at(t.entry_price, t.exit_price, t.quantity)
        skip_changes.append(skip_change)
        keep_changes.append(keep_change)
        if d.action == "skip":
            change = skip_change
            result.skipped += 1
            result.bad_skipped += t.bad
            result.good_skipped += not t.bad
            result.big_skipped += t.big_winner
        else:
            change = keep_change
            result.kept += 1
            result.reentry_cost += change
        result.delta += change
        by_day[t.day] += change
        result.per_index[t.index] += change
    result.ci = day_bootstrap(by_day)
    result.days = len(by_day)
    result.random_delta, result.p_better, result.p_worse = permutation_test(
        skip_changes, keep_changes, result.skipped, result.delta)
    return result


def verdict(r: RuleResult) -> str:
    if r.skipped == 0 and r.kept == 0:
        return "nothing measured"
    if r.p_better <= 0.05:
        text = "BEATS random skip"
    elif r.p_worse <= 0.05:
        text = "WORSE than random skip"
    else:
        text = "no better than random skip"
    if r.ci is not None and r.ci[0] > 0:
        text += ", RELIABLY makes money"
    elif r.ci is not None and r.ci[1] < 0:
        text += ", RELIABLY loses money"
    if r.days < MIN_DAYS_TRUST or r.skipped < MIN_SKIPPED_TRUST:
        text += " [thin]"
    return text


def load_trades(conn: sqlite3.Connection) -> list[Trade]:
    rows = conn.execute(
        "SELECT trade_id, index_symbol, signal, entry_time, exit_time, entry_price, exit_price, "
        "quantity, net_pnl, highest_price FROM strategy_trades "
        "WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' ORDER BY entry_time"
    ).fetchall()
    ticks: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for trade_id, premium, recorded_at in conn.execute(
        "SELECT k.trade_id, k.premium, k.recorded_at FROM strategy_trade_ticks k "
        "JOIN strategy_trades t ON t.trade_id = k.trade_id "
        "WHERE t.origin = 'AGENTIC_AI' AND t.status = 'CLOSED'"
    ):
        ts = parse_utc_to_ist(recorded_at)
        if ts is not None and premium is not None:
            ticks[str(trade_id)].append((ts, float(premium)))
    trades = []
    for trade_id, index, signal, entry_t, exit_t, entry_p, exit_p, qty, net, highest in rows:
        entry_ist, exit_ist = parse_utc_to_ist(entry_t), parse_utc_to_ist(exit_t)
        if signal not in ("BUY_CE", "BUY_PE") or not entry_ist or not exit_ist or not entry_p or not exit_p or not qty:
            continue
        own = sorted(ticks.get(str(trade_id), []))
        peak = max([p for _, p in own] + ([highest] if highest else []), default=entry_p)
        trades.append(Trade(str(trade_id), str(index), 1 if signal == "BUY_CE" else -1, entry_ist, exit_ist,
                            float(entry_p), float(exit_p), int(qty), float(net or 0.0),
                            (peak - entry_p) / entry_p * 100, own))
    return trades


def load_candles(conn: sqlite3.Connection, index: str) -> Candles:
    bars = []
    for ts, close in conn.execute(
        "SELECT ts_ist, close FROM candles WHERE index_symbol = ? AND interval = 'ONE_MINUTE'", (index,)
    ):
        try:
            bars.append((datetime.fromisoformat(str(ts)), float(close)))
        except (TypeError, ValueError):
            continue
    return Candles(bars)


def print_result(label: str, r: RuleResult) -> None:
    ci = f"[{r.ci[0]:+,.0f}, {r.ci[1]:+,.0f}]" if r.ci else "n/a"
    avg_cost = f"{r.reentry_cost / r.kept:+,.0f}" if r.kept else "-"
    print(f"    {label:<8} kept {r.kept:3}  skipped {r.skipped:3} (bad {r.bad_skipped:3}, good {r.good_skipped:3}, "
          f"big {r.big_skipped})  delta Rs {r.delta:+9,.0f} CI {ci}  random skip Rs {r.random_delta:+9,.0f} "
          f"(p {r.p_better:.2f})  re-entry/kept Rs {avg_cost} -> {verdict(r)}")
    idx = "  ".join(f"{k} {v:+,.0f}" for k, v in sorted(r.per_index.items()))
    extra = (f"closed before wait ended: {r.closed_early} (bad {r.closed_early_bad}, net Rs {r.closed_early_net:+,.0f})"
             f"  no data: {r.no_data}")
    print(f"             by index: {idx or '-'}   {extra}")


def report(trades: list[Trade], candles: dict[str, Candles]) -> None:
    days = len({t.day for t in trades})
    bad = [t for t in trades if t.bad]
    print(f"{len(trades)} closed Agentic AI trades over {days} trading days; total net Rs {sum(t.net for t in trades):,.0f}")
    print(f"{len(bad)} never reached +{BAD_MFE_PERCENT:g}% (net Rs {sum(t.net for t in bad):,.0f}); "
          f"{sum(t.big_winner for t in trades)} big winners\n")

    print("1) INDEX CONFIRMATION -- enter only if the index moved > X% in the trade's direction")
    for wait in WAITS:
        print(f"  wait {wait} min")
        for x in INDEX_THRESHOLDS:
            r = evaluate(trades, lambda t, w=wait, x=x: index_decision(t, candles.get(t.index, Candles([])), w, x))
            print_result(f"X={x:g}%", r)
    print()
    print("2) PREMIUM CONFIRMATION -- enter only if the option is >= X% above the original entry")
    for wait in WAITS:
        print(f"  wait {wait} min")
        for x in PREMIUM_THRESHOLDS:
            r = evaluate(trades, lambda t, w=wait, x=x: premium_decision(t, w, x))
            print_result(f"X={x:g}%", r)
    print()
    print("Worth building only if: BEATS random skip AND RELIABLY makes money (not [thin]), few or no big "
          "winners skipped, positive on both indices. Check the 'closed before wait ended' line too.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    trades = load_trades(conn)
    if not trades:
        print("No closed Agentic AI trades found.")
        return
    candles = {index: load_candles(conn, index) for index in {t.index for t in trades}}
    report(trades, candles)


if __name__ == "__main__":
    main()
