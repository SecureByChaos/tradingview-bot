"""Could Agentic AI's losing entries have been spotted from the index price at entry?

Run on the server, read-only:

    python -m scripts.agentic_entry_stretch_check --db data/trading.db

WHY (18 Dec 2026)
-----------------
The 213-trade export showed 44 trades that never reached +1% lost Rs 68,605 --
most of the strategy's loss -- while the other 169 made Rs 82,882. The working
theory is "late entries": the agent buys after the move, the index snaps back.
Experienced traders handle that with a "don't chase" rule (skip an entry when
price is already stretched) and by checking how far the nearest structural
level sits behind the entry. A pullback-entry rule was already checked from the
export and lost money at every dip size (winners take off without dipping), so
it is not repeated here. This script tests the remaining two ideas.

WHAT IT MEASURES, per closed AGENTIC_AI trade (from stored 1-minute index candles)
------------------------------------------------------------------------------
All moves are signed in the trade's direction (positive = the index had
already moved the way the trade bets, i.e. the entry was "chasing").

  move_15/30/60_atr  index move over the previous 15/30/60 minutes, in ATR
  move_30_pct        the 30-minute move in percent
  range_pos          where entry sat in today's range so far, 0..1, in the
                     trade's direction (1 = at the day high for a call, at
                     the day low for a put)
  level_dist_atr     distance back to the nearest level BEHIND the entry, in
                     ATR. Levels: today's open, the 09:15-09:30 opening range
                     high/low, previous day high/low/close, and the swing
                     low (call) / high (put) of the last 30 minutes, which
                     guarantees one always exists. Far = no support close by.

ATR = mean true range of 5-minute bars built from today's 1-minute candles,
over up to 14 bars before entry (at least 4 required).

Outcome labels: "bad" = never reached +1% (MFE from strategy_trade_ticks,
falling back to highest_price), "big winner" = net > 0 and MFE >= 12%.

WHAT IT REPORTS
---------------
1. Quartile buckets for each measure: trades, bad count, win rate, net, big winners.
2. A "skip the entry" rule swept over cutoffs: bad and good trades blocked,
   the catch ratio (share of bad blocked / share of good blocked -- it must
   beat good_net / bad_loss, about 1.21 on the export, to make money), the
   change in net, big winners blocked, a 90% bootstrap CI on the change that
   resamples whole trading days, and the change per index.

A rule is worth building only if it is RELIABLY BETTER, beats the catch-ratio
bar, blocks no big winner, and helps on both indices. "No reliable
difference" is the likely answer at ~200 trades and is a real answer.

LIMITS: index price only (not the option premium), no VWAP (index candles have
no volume, and futures VWAP sits at a different price level from spot), and
~1-minute candle resolution. Trades without candle coverage are skipped and
counted. Nothing in app/ is changed by this script.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

IST_OFFSET = timedelta(hours=5, minutes=30)
MAX_CANDLE_GAP = timedelta(minutes=3)
SESSION_OPEN = time(9, 15)
OPENING_RANGE_END = time(9, 30)
ATR_BARS = 14
MIN_ATR_BARS = 4
BAD_MFE_PERCENT = 1.0
BIG_WIN_MFE_PERCENT = 12.0
MIN_DAYS_TRUST = 20
MIN_BLOCKED_TRUST = 10

# metric -> (cutoffs, description of the rule "skip when value > cutoff")
RULES = {
    "move_15_atr": ([0.5, 0.75, 1.0, 1.5, 2.0], "already moved > X ATR in last 15 min"),
    "move_30_atr": ([0.5, 0.75, 1.0, 1.5, 2.0], "already moved > X ATR in last 30 min"),
    "move_60_atr": ([0.75, 1.0, 1.5, 2.0, 3.0], "already moved > X ATR in last 60 min"),
    "move_30_pct": ([0.15, 0.25, 0.35, 0.5], "already moved > X% in last 30 min"),
    "range_pos": ([0.7, 0.8, 0.9, 0.95], "entry in top X of today's range (trade direction)"),
    "level_dist_atr": ([1.0, 1.5, 2.0, 3.0], "nearest level behind entry > X ATR away"),
}


@dataclass
class Bar:
    ts: datetime
    high: float
    low: float
    close: float


@dataclass
class TradeRow:
    trade_id: str
    index: str
    signal: str
    entry_ist: datetime
    net: float
    mfe_pct: float
    metrics: dict[str, float] = field(default_factory=dict)

    @property
    def day(self) -> date:
        return self.entry_ist.date()

    @property
    def bad(self) -> bool:
        return self.mfe_pct < BAD_MFE_PERCENT

    @property
    def big_winner(self) -> bool:
        return self.net > 0 and self.mfe_pct >= BIG_WIN_MFE_PERCENT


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


class Series:
    """1-minute bars for one index, with at-or-before lookups."""

    def __init__(self, bars: list[Bar]):
        self.bars = sorted(bars, key=lambda b: b.ts)
        self.times = [b.ts for b in self.bars]

    def index_at(self, when: datetime) -> int | None:
        i = bisect_right(self.times, when) - 1
        if i < 0 or when - self.times[i] > MAX_CANDLE_GAP:
            return None
        return i

    def day_bars(self, day: date, until: datetime) -> list[Bar]:
        start = bisect_right(self.times, datetime.combine(day, time(0, 0)))
        end = bisect_right(self.times, until)
        return [b for b in self.bars[start:end] if b.ts.date() == day]

    def previous_day_bars(self, day: date) -> list[Bar]:
        end = bisect_right(self.times, datetime.combine(day, time(0, 0)))
        if end == 0:
            return []
        prev = self.bars[end - 1].ts.date()
        return [b for b in self.bars[:end] if b.ts.date() == prev]


def five_minute_atr(today: list[Bar]) -> float | None:
    """Mean true range of 5-minute buckets from today's 1-minute bars (last ATR_BARS)."""
    buckets: dict[datetime, list[Bar]] = {}
    for b in today:
        key = b.ts.replace(minute=b.ts.minute - b.ts.minute % 5, second=0, microsecond=0)
        buckets.setdefault(key, []).append(b)
    keys = sorted(buckets)
    if len(keys) < MIN_ATR_BARS:
        return None
    ranges, prev_close = [], None
    for key in keys:
        group = buckets[key]
        high, low, close = max(b.high for b in group), min(b.low for b in group), group[-1].close
        tr = high - low if prev_close is None else max(high - low, abs(high - prev_close), abs(low - prev_close))
        ranges.append(tr)
        prev_close = close
    recent = ranges[-ATR_BARS:]
    atr = sum(recent) / len(recent)
    return atr if atr > 0 else None


def compute_metrics(series: Series, entry: datetime, direction: int) -> dict[str, float] | None:
    """All stretch/structure measures at entry, or None without enough candle data."""
    i = series.index_at(entry)
    if i is None:
        return None
    now = series.bars[i]
    today = series.day_bars(entry.date(), entry)
    atr = five_minute_atr(today)
    if not today or atr is None:
        return None
    close = now.close
    metrics: dict[str, float] = {}

    for minutes in (15, 30, 60):
        then_time = max(entry - timedelta(minutes=minutes), datetime.combine(entry.date(), SESSION_OPEN))
        j = series.index_at(then_time)
        if j is None or series.bars[j].ts.date() != entry.date():
            j_bar = today[0]
        else:
            j_bar = series.bars[j]
        move = direction * (close - j_bar.close)
        metrics[f"move_{minutes}_atr"] = move / atr
        if minutes == 30:
            metrics["move_30_pct"] = move / j_bar.close * 100

    day_high, day_low = max(b.high for b in today), min(b.low for b in today)
    if day_high > day_low:
        pos = (close - day_low) / (day_high - day_low)
        metrics["range_pos"] = pos if direction > 0 else 1 - pos

    levels = [today[0].close]
    opening = [b for b in today if b.ts.time() <= OPENING_RANGE_END]
    if opening:
        levels += [max(b.high for b in opening), min(b.low for b in opening)]
    prev = series.previous_day_bars(entry.date())
    if prev:
        levels += [max(b.high for b in prev), min(b.low for b in prev), prev[-1].close]
    recent = [b for b in today if b.ts >= entry - timedelta(minutes=30)]
    levels.append(min(b.low for b in recent) if direction > 0 else max(b.high for b in recent))
    behind = [direction * (close - level) for level in levels if direction * (close - level) >= 0]
    metrics["level_dist_atr"] = min(behind) / atr if behind else 0.0
    return metrics


def bucket_rows(trades: list[TradeRow], metric: str, n_buckets: int = 4) -> list[tuple[float, float, list[TradeRow]]]:
    have = sorted((t for t in trades if metric in t.metrics), key=lambda t: t.metrics[metric])
    if not have:
        return []
    size = len(have) / n_buckets
    out = []
    for k in range(n_buckets):
        chunk = have[round(k * size):round((k + 1) * size)]
        if chunk:
            out.append((chunk[0].metrics[metric], chunk[-1].metrics[metric], chunk))
    return out


def day_bootstrap(delta_by_day: dict[date, float], n: int = 4000, seed: int = 17) -> tuple[float, float] | None:
    days = list(delta_by_day.values())
    if len(days) < 2:
        return None
    rng = random.Random(seed)
    totals = sorted(sum(rng.choice(days) for _ in days) for _ in range(n))
    return totals[int(0.05 * n)], totals[int(0.95 * n) - 1]


@dataclass
class RuleResult:
    cutoff: float
    blocked: int
    bad_blocked: int
    good_blocked: int
    catch_ratio: float | None
    delta: float
    big_blocked: int
    ci: tuple[float, float] | None
    per_index: dict[str, float]


def evaluate_rule(trades: list[TradeRow], metric: str, cutoff: float) -> RuleResult:
    """Skip every trade whose metric > cutoff. Delta = net no longer taken, sign-flipped."""
    scored = [t for t in trades if metric in t.metrics]
    blocked = [t for t in scored if t.metrics[metric] > cutoff]
    total_bad = sum(t.bad for t in scored)
    total_good = len(scored) - total_bad
    bad_b = sum(t.bad for t in blocked)
    good_b = len(blocked) - bad_b
    ratio = None
    if total_bad and total_good and good_b:
        ratio = (bad_b / total_bad) / (good_b / total_good)
    by_day: dict[date, float] = defaultdict(float)
    for t in scored:
        by_day[t.day] += 0.0
    per_index: dict[str, float] = defaultdict(float)
    for t in blocked:
        by_day[t.day] -= t.net
        per_index[t.index] -= t.net
    return RuleResult(cutoff, len(blocked), bad_b, good_b, ratio, -sum(t.net for t in blocked),
                      sum(t.big_winner for t in blocked), day_bootstrap(by_day), dict(per_index))


def catch_ratio_bar(trades: list[TradeRow]) -> float | None:
    bad_loss = -sum(t.net for t in trades if t.bad)
    good_net = sum(t.net for t in trades if not t.bad)
    # Only meaningful when the bad trades lose and the rest make money overall.
    return good_net / bad_loss if bad_loss > 0 and good_net > 0 else None


def verdict(result: RuleResult, days: int) -> str:
    if result.blocked == 0:
        return "blocks nothing"
    if result.ci is None:
        text = "too few days"
    elif result.ci[0] > 0:
        text = "RELIABLY BETTER"
    elif result.ci[1] < 0:
        text = "RELIABLY WORSE"
    else:
        text = "no reliable difference"
    if days < MIN_DAYS_TRUST or result.blocked < MIN_BLOCKED_TRUST:
        text += " [thin]"
    return text


def load_trades(conn: sqlite3.Connection) -> list[tuple]:
    rows = conn.execute(
        "SELECT t.trade_id, t.index_symbol, t.signal, t.entry_time, t.net_pnl, t.entry_price, "
        "t.highest_price, MAX(k.premium) FROM strategy_trades t "
        "LEFT JOIN strategy_trade_ticks k ON k.trade_id = t.trade_id "
        "WHERE t.origin = 'AGENTIC_AI' AND t.status = 'CLOSED' "
        "GROUP BY t.trade_id ORDER BY t.entry_time"
    ).fetchall()
    return rows


def load_series(conn: sqlite3.Connection, index: str) -> Series:
    rows = conn.execute(
        "SELECT ts_ist, high, low, close FROM candles WHERE index_symbol = ? AND interval = 'ONE_MINUTE'",
        (index,),
    ).fetchall()
    bars = []
    for ts, high, low, close in rows:
        try:
            bars.append(Bar(datetime.fromisoformat(str(ts)), float(high), float(low), float(close)))
        except (TypeError, ValueError):
            continue
    return Series(bars)


def build_trades(raw: list[tuple], series_by_index: dict[str, Series]) -> tuple[list[TradeRow], int]:
    trades, skipped = [], 0
    for trade_id, index, signal, entry_time, net, entry_price, highest, max_tick in raw:
        entry_ist = parse_utc_to_ist(entry_time)
        series = series_by_index.get(index)
        if entry_ist is None or series is None or not entry_price or signal not in ("BUY_CE", "BUY_PE"):
            skipped += 1
            continue
        peak = max_tick if max_tick is not None else highest
        mfe = ((peak - entry_price) / entry_price * 100) if peak else 0.0
        direction = 1 if signal == "BUY_CE" else -1
        metrics = compute_metrics(series, entry_ist.replace(second=0, microsecond=0), direction)
        if metrics is None:
            skipped += 1
            continue
        trades.append(TradeRow(str(trade_id), str(index), signal, entry_ist, float(net or 0.0), mfe, metrics))
    return trades, skipped


def report(trades: list[TradeRow]) -> None:
    days = len({t.day for t in trades})
    bar = catch_ratio_bar(trades)
    bad = [t for t in trades if t.bad]
    print(f"{len(trades)} trades over {days} trading days; {len(bad)} never reached +{BAD_MFE_PERCENT:g}% "
          f"(net Rs {sum(t.net for t in bad):,.0f}); others net Rs {sum(t.net for t in trades if not t.bad):,.0f}; "
          f"{sum(t.big_winner for t in trades)} big winners")
    bar_text = f"{bar:.2f}" if bar else "n/a (the non-bad trades don't make money overall)"
    print(f"Total net Rs {sum(t.net for t in trades):,.0f}.  Catch-ratio bar a skip rule must beat: {bar_text}\n")

    print("1) BUCKETS (quartiles of each measure)")
    for metric in RULES:
        print(f"  {metric}")
        for lo, hi, chunk in bucket_rows(trades, metric):
            nb = sum(t.bad for t in chunk)
            wins = sum(t.net > 0 for t in chunk)
            print(f"    {lo:+7.2f} .. {hi:+7.2f}  n={len(chunk):3}  bad={nb:3} ({100 * nb / len(chunk):4.0f}%)  "
                  f"win {100 * wins / len(chunk):4.0f}%  net Rs {sum(t.net for t in chunk):>9,.0f}  "
                  f"big winners {sum(t.big_winner for t in chunk)}")
    print()

    print("2) SKIP-THE-ENTRY RULES  (delta = change in total net if those trades had not been taken)")
    for metric, (cutoffs, description) in RULES.items():
        print(f"  skip when {description}")
        for cutoff in cutoffs:
            r = evaluate_rule(trades, metric, cutoff)
            ratio = f"{r.catch_ratio:.2f}" if r.catch_ratio is not None else "  - "
            beats = "" if r.catch_ratio is None or bar is None else (" >bar" if r.catch_ratio > bar else " <bar")
            ci = f"[{r.ci[0]:+,.0f}, {r.ci[1]:+,.0f}]" if r.ci else "n/a"
            idx = "  ".join(f"{k} {v:+,.0f}" for k, v in sorted(r.per_index.items()))
            print(f"    X={cutoff:<5g} blocked {r.blocked:3} (bad {r.bad_blocked:3}, good {r.good_blocked:3})  "
                  f"catch {ratio}{beats}  delta Rs {r.delta:+9,.0f}  big winners blocked {r.big_blocked}  "
                  f"CI {ci} -> {verdict(r, days)}")
            if idx:
                print(f"           by index: {idx}")
    print()
    print("Worth building only if: RELIABLY BETTER, catch >bar, 0 big winners blocked, positive on both indices.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    raw = load_trades(conn)
    if not raw:
        print("No closed Agentic AI trades found.")
        return
    series_by_index = {index: load_series(conn, index) for index in {r[1] for r in raw}}
    trades, skipped = build_trades(raw, series_by_index)
    print(f"{len(raw)} closed Agentic AI trades; {len(trades)} with candle coverage "
          f"({skipped} skipped: no candles at entry or too little of the day to measure ATR)\n")
    if trades:
        report(trades)


if __name__ == "__main__":
    main()
