"""Backtest candidate skip rules for Agentic AI against its real closed trades.

WHAT THIS ASKS
--------------
After the 254-trade review (23 Dec 2026), four ideas looked worth checking:
a cooldown after a win, no new entries late in the day, a confidence floor,
and trading Bank Nifty only / fewer trades per day. Each is a SKIP rule: it
would have stopped some real trades from opening. This script replays every
closed AGENTIC_AI trade in order and reports what each rule would have done.

It reads the Trade History CSV export (`/history/export`), one or more files
(rows are de-duplicated by strategy + entry time + strike), so it can run on
anyone's machine -- no server or SmartAPI access needed.

HOW A RULE IS SCORED
--------------------
* delta = net P&L of the trades the rule blocks, sign flipped (blocking a
  loser helps). Costs are already inside the export's Net P&L column.
* Rules that look at earlier trades (cooldown, trades-per-day) only see the
  trades the rule itself KEPT -- a blocked trade never happened.
* A blocked trade is simply removed. The agent might have opened a different
  trade instead in the freed slot; that can't be known from an export, so
  every delta here is an estimate, not a replay.

A rule PASSES only if all four hold:
  1. delta > 0;
  2. it beats skipping the same number of trades at RANDOM (2,000 draws,
     p <= 0.05) -- when trades lose overall, skipping anything "helps";
  3. a day-resampled 90% CI on delta is above zero;
  4. it helps in BOTH chronological halves of the trading days (the rules
     were suggested by this same data, so a rule that only works in one half
     is likely fitted to it).
About 25 rules are tested, so roughly one could clear checks 2-3 by luck;
check 4 is the guard against that.

Usage:
    python -m scripts.agentic_rule_check --csv trade_history_full.csv
    python -m scripts.agentic_rule_check --csv a.csv --csv b.csv
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Callable

ORIGIN_LABELS = {"Agentic AI", "AGENTIC_AI"}
PERMUTATIONS = 2000
BOOTSTRAPS = 4000
MIN_SKIPPED_TRUST = 10
BIG_WINNER_FRACTION = 0.10  # top 10% of trades by net P&L


@dataclass
class Trade:
    key: tuple
    index: str
    signal: str
    entry: datetime
    exit: datetime | None
    net: float
    win: bool
    confidence: float | None
    big_winner: bool = False

    @property
    def day(self) -> date:
        return self.entry.date()


def _parse_ist(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.replace(" IST", "").strip(), "%d-%b-%Y %I:%M %p")
    except ValueError:
        return None


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def load_trades(paths: list[str]) -> list[Trade]:
    rows: dict[tuple, Trade] = {}
    for path in paths:
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("Origin") not in ORIGIN_LABELS or r.get("Status") != "CLOSED":
                    continue
                entry = _parse_ist(r.get("Entry Time (IST)"))
                net = _float(r.get("Net P&L (Rs)"))
                if entry is None or net is None:
                    continue
                key = (r.get("Strategy"), r.get("Entry Time (IST)"), r.get("Strike"))
                strategy = r.get("Strategy") or ""
                rows[key] = Trade(
                    key=key,
                    index="NIFTY" if "Nifty 50" in strategy else "BANKNIFTY",
                    signal=r.get("Signal") or "",
                    entry=entry,
                    exit=_parse_ist(r.get("Exit Time (IST)")),
                    net=net,
                    win=r.get("Result") == "WIN",
                    confidence=_float(r.get("AI Confidence")),
                )
    trades = sorted(rows.values(), key=lambda t: (t.entry, t.key))
    if trades:
        cutoff_n = max(1, int(len(trades) * BIG_WINNER_FRACTION))
        for t in sorted(trades, key=lambda t: t.net, reverse=True)[:cutoff_n]:
            if t.net > 0:
                t.big_winner = True
    return trades


# --- rules -------------------------------------------------------------------
# A rule is decide(trade, kept_so_far) -> True to BLOCK the trade.
Rule = Callable[[Trade, list[Trade]], bool]


def post_win_cooldown(minutes: int) -> Rule:
    """Mirrors app.ai.agentic._post_win_cooldown_blocks: the most recent
    closed same-index, same-direction trade was a WIN that exited less than
    `minutes` before this entry."""
    def rule(t: Trade, kept: list[Trade]) -> bool:
        prior = [k for k in kept if k.index == t.index and k.signal == t.signal and k.exit and k.exit <= t.entry]
        if not prior:
            return False
        last = max(prior, key=lambda k: k.exit)
        return last.win and (t.entry - last.exit).total_seconds() / 60 < minutes
    return rule


def no_entries_from(hh: int, mm: int) -> Rule:
    return lambda t, kept: t.entry.time() >= time(hh, mm)


def no_entries_before(hh: int, mm: int) -> Rule:
    return lambda t, kept: t.entry.time() < time(hh, mm)


def confidence_floor(floor: float) -> Rule:
    return lambda t, kept: t.confidence is not None and t.confidence < floor


def skip_index(index: str) -> Rule:
    return lambda t, kept: t.index == index


def skip_index_signal(index: str, signal: str) -> Rule:
    return lambda t, kept: t.index == index and t.signal == signal


def max_per_index_per_day(n: int) -> Rule:
    return lambda t, kept: sum(1 for k in kept if k.index == t.index and k.day == t.day) >= n


def stop_after_losses(n: int) -> Rule:
    """Stop an index for the day after n consecutive losses on it."""
    def rule(t: Trade, kept: list[Trade]) -> bool:
        streak = 0
        for k in reversed([k for k in kept if k.index == t.index and k.day == t.day]):
            if k.win:
                break
            streak += 1
        return streak >= n
    return rule


def any_of(*rules: Rule) -> Rule:
    return lambda t, kept: any(r(t, kept) for r in rules)


def rule_catalogue() -> list[tuple[str, Rule]]:
    rules: list[tuple[str, Rule]] = []
    for m in (15, 30, 45, 60):
        rules.append((f"cooldown {m} min after a same-direction win", post_win_cooldown(m)))
    for hh, mm in ((12, 0), (12, 30), (13, 0), (13, 30), (14, 0)):
        rules.append((f"no new entries from {hh}:{mm:02d}", no_entries_from(hh, mm)))
    for hh, mm in ((10, 0), (10, 30)):
        rules.append((f"no entries before {hh}:{mm:02d}", no_entries_before(hh, mm)))
    for f in (0.65, 0.70, 0.75, 0.80):
        rules.append((f"confidence floor {f:.2f}", confidence_floor(f)))
    rules.append(("skip Nifty (Bank Nifty only)", skip_index("NIFTY")))
    rules.append(("skip Bank Nifty puts [in-sample idea]", skip_index_signal("BANKNIFTY", "BUY_PE")))
    for n in (2, 3, 4, 6):
        rules.append((f"max {n} trades per index per day", max_per_index_per_day(n)))
    for n in (2, 3):
        rules.append((f"stop index for day after {n} losses in a row", stop_after_losses(n)))
    rules.append(("cooldown 30 + no entries from 12:30", any_of(post_win_cooldown(30), no_entries_from(12, 30))))
    rules.append(("cooldown 30 + Bank Nifty only", any_of(post_win_cooldown(30), skip_index("NIFTY"))))
    rules.append(("cooldown 30 + max 4 per index per day", any_of(post_win_cooldown(30), max_per_index_per_day(4))))
    return rules


# --- scoring -----------------------------------------------------------------

@dataclass
class Result:
    label: str
    blocked: int = 0
    blocked_winners: int = 0
    blocked_big: int = 0
    delta: float = 0.0
    delta_half: tuple[float, float] = (0.0, 0.0)
    per_index: dict[str, float] = field(default_factory=dict)
    ci: tuple[float, float] | None = None
    p_random: float = 1.0
    random_mean: float = 0.0

    @property
    def passes(self) -> bool:
        return (
            self.delta > 0
            and self.p_random <= 0.05
            and self.ci is not None and self.ci[0] > 0
            and min(self.delta_half) > 0
            and self.blocked >= MIN_SKIPPED_TRUST
        )


def apply_rule(trades: list[Trade], rule: Rule) -> list[bool]:
    kept: list[Trade] = []
    blocked: list[bool] = []
    for t in trades:
        b = rule(t, kept)
        blocked.append(b)
        if not b:
            kept.append(t)
    return blocked


def day_bootstrap(delta_by_day: dict[date, float], seed: int = 17) -> tuple[float, float] | None:
    values = list(delta_by_day.values())
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    totals = sorted(sum(rng.choice(values) for _ in values) for _ in range(BOOTSTRAPS))
    return totals[int(0.05 * BOOTSTRAPS)], totals[int(0.95 * BOOTSTRAPS) - 1]


def random_skip_p(trades: list[Trade], n_blocked: int, delta: float, seed: int = 23) -> tuple[float, float]:
    if n_blocked == 0:
        return 1.0, 0.0
    rng = random.Random(seed)
    nets = [t.net for t in trades]
    draws = [-sum(rng.sample(nets, n_blocked)) for _ in range(PERMUTATIONS)]
    return sum(d >= delta - 1e-9 for d in draws) / PERMUTATIONS, sum(draws) / PERMUTATIONS


def score(label: str, trades: list[Trade], rule: Rule) -> Result:
    blocked = apply_rule(trades, rule)
    res = Result(label)
    days = sorted({t.day for t in trades})
    by_day: dict[date, float] = {d: 0.0 for d in days}
    half_cut = days[len(days) // 2] if days else None
    first = second = 0.0
    per_index: dict[str, float] = defaultdict(float)
    for t, b in zip(trades, blocked):
        if not b:
            continue
        res.blocked += 1
        res.blocked_winners += t.net > 0
        res.blocked_big += t.big_winner
        change = -t.net
        res.delta += change
        by_day[t.day] += change
        per_index[t.index] += change
        if half_cut and t.day < half_cut:
            first += change
        else:
            second += change
    res.delta_half = (first, second)
    res.per_index = dict(per_index)
    res.ci = day_bootstrap(by_day)
    res.p_random, res.random_mean = random_skip_p(trades, res.blocked, res.delta)
    return res


def _fmt(x: float) -> str:
    return f"{x:+,.0f}"


def report(trades: list[Trade]) -> list[Result]:
    days = sorted({t.day for t in trades})
    total = sum(t.net for t in trades)
    big = sum(t.big_winner for t in trades)
    print(f"Agentic AI closed trades: {len(trades)} over {len(days)} trading days "
          f"({days[0]} to {days[-1]}), net Rs {total:,.0f} after costs")
    print(f"Big winners (top {int(BIG_WINNER_FRACTION * 100)}%): {big}, worth Rs "
          f"{sum(t.net for t in trades if t.big_winner):,.0f}")
    print(f"Chronological halves split at {days[len(days) // 2]}\n")
    header = (f"{'rule':46s} {'blocked':>7s} {'wins':>5s} {'big':>4s} {'delta Rs':>10s} "
              f"{'random':>8s} {'p':>5s} {'90% CI (day resample)':>22s} {'1st half':>9s} {'2nd half':>9s}  verdict")
    print(header)
    print("-" * len(header))
    results = []
    for label, rule in rule_catalogue():
        r = score(label, trades, rule)
        results.append(r)
        ci = f"[{_fmt(r.ci[0])}, {_fmt(r.ci[1])}]" if r.ci else "n/a"
        if r.passes:
            verdict = "PASSES"
        elif r.delta <= 0:
            verdict = "costs money"
        elif r.blocked < MIN_SKIPPED_TRUST:
            verdict = "too few blocked"
        else:
            reasons = []
            if r.p_random > 0.05:
                reasons.append("no better than random")
            if not (r.ci and r.ci[0] > 0):
                reasons.append("CI crosses 0")
            if min(r.delta_half) <= 0:
                reasons.append("only one half")
            verdict = "fails: " + ", ".join(reasons)
        print(f"{label:46s} {r.blocked:7d} {r.blocked_winners:5d} {r.blocked_big:4d} {_fmt(r.delta):>10s} "
              f"{_fmt(r.random_mean):>8s} {r.p_random:5.2f} {ci:>22s} {_fmt(r.delta_half[0]):>9s} "
              f"{_fmt(r.delta_half[1]):>9s}  {verdict}")
    passing = [r for r in results if r.passes]
    print()
    if passing:
        print("Rules that pass every check:")
        for r in passing:
            idx = ", ".join(f"{k} {_fmt(v)}" for k, v in sorted(r.per_index.items()))
            print(f"  {r.label}: Rs {_fmt(r.delta)} ({idx}); blocks {r.blocked_big} big winner(s)")
    else:
        print("No rule passes every check.")
    print("\nCaveat: a blocked trade is removed, not replaced -- the agent might have opened a different "
          "trade in that slot. Treat deltas as estimates.")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", action="append", required=True, help="Trade History CSV export (repeatable)")
    args = parser.parse_args(argv)
    trades = load_trades(args.csv)
    if len(trades) < 20:
        print(f"Only {len(trades)} closed Agentic AI trades found -- too few to test rules.")
        return 1
    report(trades)
    return 0


if __name__ == "__main__":
    sys.exit(main())
