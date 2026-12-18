"""When Agentic AI said NONE while the index was already moving hard, did the move carry on?

Run on the server, read-only:

    python -m scripts.agentic_momentum_miss_check --db data/trading.db

WHY (18 Dec 2026)
-----------------
15-17 Dec the agent sat out visible momentum moves -- every cycle "weak ADX,
choppy, no clear direction" -- then entered once ADX finally crossed ~25,
i.e. after the move. Before loosening how it treats low ADX on a fresh move
we need to know whether those skipped moves actually kept going. If they
mostly reversed, staying out was right.

WHAT IT MEASURES
----------------
Every agentic_ai_logs row (one per cycle where the Orchestrator weighed a
direction; starts 7 Dec 2026). For each, from stored 1-minute index candles:

  prior move   -- % change of the index over the 60 minutes BEFORE the cycle
  forward move -- % change over the next 30 and 60 minutes AFTER it,
                  signed in the direction of the prior move (positive = the
                  move carried on, negative = it reversed)

A cycle counts as "already moving" when |prior move| >= --threshold (swept,
default 0.25/0.40/0.60%). Reported separately for cycles the agent declined
(NONE) and cycles where it chose a direction, so the two can be compared.

Consecutive 5-minute cycles share most of their forward window, so treating
them as independent would overstate certainty. The bootstrap therefore
resamples whole (index, day) sessions, not individual cycles.

LIMITS, stated plainly: this is index direction only -- no option premium, no
theta, no costs. An ATM option needs the index to keep moving a meaningful
amount, not just a few points, to pay; --worth (default 0.20%) reports how
often the continuation was at least that big as a rough bar. Moves near
15:30 have their forward window clipped and are skipped. Three days of
anecdote prompted this; a small sample here is an expected outcome, not a
reason to act anyway. Nothing in app/ is changed by this script.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta

IST_OFFSET = timedelta(hours=5, minutes=30)
LOOKBACK_MIN = 60
HORIZONS = (30, 60)
MAX_CANDLE_GAP = timedelta(minutes=3)
MIN_TRUST = 20


@dataclass
class Cycle:
    ts_ist: datetime
    index: str
    decision: str
    tech_lean: str | None
    prior_pct: float
    forward_pct: dict[int, float]  # horizon -> signed in the prior move's direction

    @property
    def session(self) -> tuple[str, object]:
        return (self.index, self.ts_ist.date())


def _parse_utc(ts) -> datetime | None:
    if ts is None:
        return None
    try:
        value = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = (value - value.utcoffset()).replace(tzinfo=None)
    return value


def _parse_naive(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


class CandleSeries:
    """Close at-or-before a minute, from ONE_MINUTE candles for one index."""

    def __init__(self, rows: list[tuple[datetime, float]]):
        rows = sorted(rows)
        self.times = [t for t, _ in rows]
        self.closes = [c for _, c in rows]

    def close_at(self, when: datetime) -> float | None:
        i = bisect_right(self.times, when) - 1
        if i < 0 or when - self.times[i] > MAX_CANDLE_GAP:
            return None
        return self.closes[i]


def load_candles(conn: sqlite3.Connection, indexes: set[str]) -> dict[str, CandleSeries]:
    series = {}
    for index in indexes:
        rows = conn.execute(
            "SELECT ts_ist, close FROM candles WHERE index_symbol = ? AND interval = 'ONE_MINUTE'", (index,)
        ).fetchall()
        parsed = [(t, float(c)) for t, c in ((_parse_naive(r[0]), r[1]) for r in rows) if t is not None]
        series[index] = CandleSeries(parsed)
    return series


def build_cycles(log_rows, candles: dict[str, CandleSeries]) -> tuple[list[Cycle], int]:
    """(cycles with full prior and forward data, count skipped for missing data)."""
    cycles, skipped = [], 0
    for ts, index, decision, tech in log_rows:
        utc = _parse_utc(ts)
        series = candles.get(index)
        if utc is None or series is None:
            skipped += 1
            continue
        now = (utc + IST_OFFSET).replace(second=0, microsecond=0)
        close_now = series.close_at(now)
        close_then = series.close_at(now - timedelta(minutes=LOOKBACK_MIN))
        forwards = {h: series.close_at(now + timedelta(minutes=h)) for h in HORIZONS}
        session_close = now.replace(hour=15, minute=30)
        if (close_now is None or close_then is None
                or any(v is None for v in forwards.values())
                or now + timedelta(minutes=max(HORIZONS)) > session_close
                or (now - timedelta(minutes=LOOKBACK_MIN)).date() != now.date()):
            skipped += 1
            continue
        prior = (close_now - close_then) / close_then * 100
        sign = 1 if prior >= 0 else -1
        forward = {h: sign * (v - close_now) / close_now * 100 for h, v in forwards.items()}
        cycles.append(Cycle(now, index, decision, tech, prior, forward))
    return cycles, skipped


def session_bootstrap_mean(cycles: list[Cycle], horizon: int, n: int = 4000,
                           seed: int = 11) -> tuple[float, float] | None:
    """90% CI on the mean forward move, resampling whole sessions."""
    by_session: dict = {}
    for c in cycles:
        by_session.setdefault(c.session, []).append(c.forward_pct[horizon])
    groups = list(by_session.values())
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(n):
        values = [v for _ in groups for v in rng.choice(groups)]
        means.append(sum(values) / len(values))
    means.sort()
    return means[int(0.05 * n)], means[int(0.95 * n) - 1]


def summarize(label: str, cycles: list[Cycle], worth: float) -> list[str]:
    lines = []
    if not cycles:
        return [f"    {label:30} n=  0"]
    sessions = len({c.session for c in cycles})
    for h in HORIZONS:
        values = [c.forward_pct[h] for c in cycles]
        mean = sum(values) / len(values)
        carried = 100 * sum(v > 0 for v in values) / len(values)
        big = 100 * sum(v >= worth for v in values) / len(values)
        ci = session_bootstrap_mean(cycles, h)
        if ci is None:
            verdict = "too few sessions"
        elif ci[0] > 0:
            verdict = "RELIABLY CARRIED ON"
        elif ci[1] < 0:
            verdict = "RELIABLY REVERSED"
        else:
            verdict = "no reliable direction"
        ci_text = f"[{ci[0]:+.3f}, {ci[1]:+.3f}]" if ci else "n/a"
        thin = "  [thin]" if sessions < MIN_TRUST else ""
        lines.append(
            f"    {label if h == HORIZONS[0] else '':30} +{h:2}m n={len(values):4} sessions={sessions:3}  "
            f"carried on {carried:5.1f}%  >= {worth:.2f}% further {big:5.1f}%  "
            f"mean {mean:+.3f}%  90% CI {ci_text} -> {verdict}{thin}"
        )
    return lines


def report(cycles: list[Cycle], thresholds: list[float], worth: float) -> None:
    for threshold in thresholds:
        moving = [c for c in cycles if abs(c.prior_pct) >= threshold]
        print(f"Index already moved >= {threshold:.2f}% in the previous {LOOKBACK_MIN} min "
              f"({len(moving)} of {len(cycles)} cycles)")
        groups = [
            ("agent said NONE", [c for c in moving if c.decision == "NONE"]),
            ("  ...technical lean NEUTRAL", [c for c in moving if c.decision == "NONE" and c.tech_lean == "NEUTRAL"]),
            ("agent chose a direction", [c for c in moving if c.decision in ("BUY_CE", "BUY_PE")]),
        ]
        for label, group in groups:
            for line in summarize(label, group, worth):
                print(line)
        print()
    print("Forward moves are signed in the direction the index was already moving: positive = it kept")
    print("going, negative = it reversed. Index only -- no premium, theta or costs. Sessions, not cycles,")
    print(f"are the unit of evidence; fewer than {MIN_TRUST} sessions is marked [thin].")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--thresholds", default="0.25,0.40,0.60",
                        help="comma-separated prior-move thresholds in %% (default 0.25,0.40,0.60)")
    parser.add_argument("--worth", type=float, default=0.20,
                        help="continuation size in %% counted as 'worth an option trade' (default 0.20)")
    args = parser.parse_args()
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        log_rows = conn.execute(
            "SELECT timestamp, index_name, raw_decision, technical_lean FROM agentic_ai_logs "
            "WHERE raw_decision IN ('NONE', 'BUY_CE', 'BUY_PE') ORDER BY timestamp"
        ).fetchall()
    except sqlite3.OperationalError:
        print("No agentic_ai_logs table in this database -- nothing to check.")
        return
    candles = load_candles(conn, {r[1] for r in log_rows})
    cycles, skipped = build_cycles(log_rows, candles)
    print(f"{len(log_rows)} logged Agentic AI decision cycles; {len(cycles)} have full candle data "
          f"({skipped} skipped: no candles, or forward window runs past 15:30 / prior window before the open)\n")
    if not cycles:
        return
    report(cycles, thresholds, args.worth)


if __name__ == "__main__":
    main()
