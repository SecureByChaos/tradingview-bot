"""How often was Agentic AI told the wrong side of VWAP, and did it lean on that?

Read-only. Run on the server:

    python -m scripts.agentic_vwap_check --db data/trading.db

WHY (1 Jan 2027)
----------------
From 22 Nov 2026 the Technical Agent was shown "Spot vs session VWAP", computed
by comparing the INDEX price with a VWAP of near-month FUTURES prices. Futures
normally trade above the index, so the reading could say BELOW_VWAP on a day
the index was plainly above its own average (seen live 1 Jan 2027). Agentic AI
went from mostly calls before 23 Nov to mostly puts after. This measures how
much of that the wrong reading could explain. The live reading is now
app.market_context.compute_index_vwap; this script recomputes both versions
from stored 1-minute candles.

WHAT IT REPORTS
---------------
1. Every 5 minutes of each stored session (09:45-15:10): how often the old and
   the corrected reading said above / at / below, and the average futures
   premium. This needs no trades, so it shows the bias itself.
2. Agentic AI trades since --since, split by what the corrected reading said at
   entry: did it back the trade, contradict it, or take no side -- with win rate
   and net P&L. "Flipped" counts trades the old reading backed and the
   corrected one contradicts.
3. Logged decisions (agentic_ai_logs, from 7 Dec): the same split for the
   cycles that ended in BUY_CE, BUY_PE and NONE.

LIMITS: it says what the agent was shown, not what it would have done with the
right number -- a model call can't be replayed. Days without stored futures
candles are skipped and counted. The entry price used is the last completed
1-minute index close, so a reading within a few points of the 0.1% band can
differ from the one the agent saw.
"""
from __future__ import annotations

import argparse
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.market_context import compute_index_vwap
from app.market_data import FUTURES_CANDLE_SUFFIX, ONE_MINUTE, Bar
from scripts.stall_exit_backtest import db_timestamp_to_ist

BAND_PERCENT = 0.1  # app.ai.agentic._VWAP_CHOP_BAND_PERCENT
VWAP_SHOWN_SINCE = "2026-11-23"
MIN_BUCKET = 20
SIDES = ("ABOVE", "AT", "BELOW")


def side(price: float, vwap: float | None) -> str | None:
    if not vwap:
        return None
    if abs(price - vwap) / vwap * 100 <= BAND_PERCENT:
        return "AT"
    return "ABOVE" if price > vwap else "BELOW"


def futures_price_vwap(futures_bars: list[Bar]) -> float | None:
    """The old calculation: VWAP of the futures' own prices."""
    volume = sum(b.volume for b in futures_bars)
    if volume <= 0:
        return None
    return sum((b.high + b.low + b.close) / 3 * b.volume for b in futures_bars) / volume


@dataclass(frozen=True)
class Reading:
    spot: float
    old: str
    new: str
    premium: float  # futures close minus index close


class Sessions:
    """Stored 1-minute index and futures bars, one (index, day) at a time."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cache: dict[tuple[str, date], tuple[list[Bar], list[Bar]]] = {}

    def _bars(self, key: str, day: date) -> list[Bar]:
        rows = self._conn.execute(
            "SELECT ts_ist, open, high, low, close, volume FROM candles "
            "WHERE index_symbol = ? AND interval = ? AND ts_ist >= ? AND ts_ist < ? ORDER BY ts_ist",
            (key, ONE_MINUTE, f"{day} 00:00:00", f"{day + timedelta(days=1)} 00:00:00"),
        )
        return [Bar(datetime.fromisoformat(str(r[0])), r[1], r[2], r[3], r[4], r[5] or 0.0) for r in rows]

    def bars(self, symbol: str, day: date) -> tuple[list[Bar], list[Bar]]:
        if (symbol, day) not in self._cache:
            self._cache[symbol, day] = (self._bars(symbol, day), self._bars(symbol + FUTURES_CANDLE_SUFFIX, day))
        return self._cache[symbol, day]

    def reading(self, symbol: str, at: datetime) -> Reading | None:
        """Both readings from bars completed by `at` (a bar stamped 10:00
        completes at 10:01, so it is not visible at 10:00:30)."""
        index_all, futures_all = self.bars(symbol, at.date())
        cutoff = at - timedelta(minutes=1)
        index_bars = index_all[: bisect_right([b.ts_ist for b in index_all], cutoff)]
        futures_bars = futures_all[: bisect_right([b.ts_ist for b in futures_all], cutoff)]
        if not index_bars or not futures_bars:
            return None
        # A feed gap would compare prices from different times of day.
        if at - index_bars[-1].ts_ist > timedelta(minutes=5) or at - futures_bars[-1].ts_ist > timedelta(minutes=5):
            return None
        spot = index_bars[-1].close
        old = side(spot, futures_price_vwap(futures_bars))
        new = side(spot, compute_index_vwap(index_bars, futures_bars))
        if old is None or new is None:
            return None
        return Reading(spot, old, new, futures_bars[-1].close - spot)


def verdict(action: str, reading_side: str) -> str:
    """Does this side of VWAP back the trade, contradict it, or neither?"""
    if reading_side == "AT":
        return "no side"
    return "backed" if (reading_side == "ABOVE") == action.endswith("CE") else "contradicted"


def stored_days(conn: sqlite3.Connection, symbol: str, since: str) -> list[date]:
    rows = conn.execute(
        "SELECT DISTINCT substr(ts_ist, 1, 10) FROM candles WHERE index_symbol = ? AND interval = ? AND ts_ist >= ? ORDER BY 1",
        (symbol, ONE_MINUTE, since),
    )
    return [date.fromisoformat(r[0]) for r in rows]


def market_bias(sessions: Sessions, symbol: str, days: list[date]) -> dict:
    pairs: Counter = Counter()
    premiums: list[float] = []
    covered = 0
    for day in days:
        at = datetime.combine(day, time(9, 45))
        found = False
        while at <= datetime.combine(day, time(15, 10)):
            reading = sessions.reading(symbol, at)
            if reading:
                found = True
                pairs[reading.old, reading.new] += 1
                premiums.append(reading.premium)
            at += timedelta(minutes=5)
        covered += found
    return {"pairs": pairs, "premium": sum(premiums) / len(premiums) if premiums else None,
            "days": covered, "missing_days": len(days) - covered}


def load_trades(conn: sqlite3.Connection, since: str) -> list[dict]:
    rows = conn.execute(
        "SELECT index_symbol, signal, entry_time, COALESCE(net_pnl, profit_loss, 0) FROM strategy_trades "
        "WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' ORDER BY entry_time"
    )
    trades = [{"symbol": r[0], "action": r[1], "at": db_timestamp_to_ist(r[2]), "net": float(r[3])} for r in rows]
    return [t for t in trades if t["at"].date() >= date.fromisoformat(since)]


def load_decisions(conn: sqlite3.Connection, since: str) -> list[dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agentic_ai_logs'").fetchone():
        return []
    rows = conn.execute("SELECT index_name, raw_decision, timestamp FROM agentic_ai_logs ORDER BY timestamp")
    decisions = [{"symbol": r[0], "action": r[1], "at": db_timestamp_to_ist(r[2])} for r in rows]
    return [d for d in decisions
            if d["action"] in ("BUY_CE", "BUY_PE", "NONE") and d["at"].date() >= date.fromisoformat(since)]


def attach(sessions: Sessions, rows: list[dict]) -> tuple[list[dict], int]:
    out = []
    for row in rows:
        reading = sessions.reading(row["symbol"], row["at"])
        if reading:
            out.append({**row, "reading": reading})
    return out, len(rows) - len(out)


def _share(count: int, total: int) -> str:
    return f"{count:5d} ({count / total:4.0%})" if total else f"{count:5d}"


def print_report(conn: sqlite3.Connection, since: str) -> None:
    sessions = Sessions(conn)
    symbols = [r[0] for r in conn.execute("SELECT symbol FROM index_configs WHERE enabled = 1 ORDER BY symbol")]

    print(f"1. THE READING ITSELF -- every 5 minutes, 09:45-15:10, since {since}")
    for symbol in symbols:
        result = market_bias(sessions, symbol, stored_days(conn, symbol, since))
        pairs, total = result["pairs"], sum(result["pairs"].values())
        print(f"\n  {symbol}: {result['days']} days measured, {result['missing_days']} skipped (no futures candles)")
        if not total:
            continue
        print(f"    average futures premium over the index: {result['premium']:+.1f} points")
        for name, pick in (("old (shown to the agent)", 0), ("corrected", 1)):
            counts = Counter()
            for pair, n in pairs.items():
                counts[pair[pick]] += n
            print(f"    {name:26}" + "  ".join(f"{s.lower()} {_share(counts[s], total)}" for s in SIDES))
        wrong = sum(n for (old, new), n in pairs.items() if old != new)
        print(f"    wrong side or wrong call: {_share(wrong, total)}; "
              f"said BELOW when really ABOVE: {_share(pairs['BELOW', 'ABOVE'], total)}; "
              f"said ABOVE when really BELOW: {_share(pairs['ABOVE', 'BELOW'], total)}")

    trades, skipped = attach(sessions, load_trades(conn, since))
    print(f"\n2. TRADES since {since}: {len(trades)} measured, {skipped} skipped (no candles at entry)")
    for action in ("BUY_CE", "BUY_PE"):
        mine = [t for t in trades if t["action"] == action]
        flipped = sum(verdict(action, t["reading"].old) == "backed"
                      and verdict(action, t["reading"].new) == "contradicted" for t in mine)
        print(f"\n  {action}: {len(mine)} trades; old reading backed "
              f"{sum(verdict(action, t['reading'].old) == 'backed' for t in mine)}; flipped by the correction: {flipped}")
        for label in ("backed", "no side", "contradicted"):
            rows = [t for t in mine if verdict(action, t["reading"].new) == label]
            if rows:
                net = sum(t["net"] for t in rows)
                print(f"    corrected reading {label:13} n={len(rows):4}  win {sum(t['net'] > 0 for t in rows) / len(rows):4.0%}"
                      f"  net {net:+10,.0f}  avg {net / len(rows):+7,.0f}{'  [THIN]' if len(rows) < MIN_BUCKET else ''}")

    decisions, skipped = attach(sessions, load_decisions(conn, since))
    print(f"\n3. LOGGED DECISIONS: {len(decisions)} measured, {skipped} skipped")
    by_action = defaultdict(list)
    for decision in decisions:
        by_action[decision["action"]].append(decision["reading"])
    for action in ("BUY_CE", "BUY_PE", "NONE"):
        readings = by_action[action]
        if not readings:
            continue
        print(f"  {action:7} n={len(readings):5}  said BELOW: {_share(sum(r.old == 'BELOW' for r in readings), len(readings))}"
              f"  really BELOW: {_share(sum(r.new == 'BELOW' for r in readings), len(readings))}"
              f"  really ABOVE: {_share(sum(r.new == 'ABOVE' for r in readings), len(readings))}")
    print("\nThis shows what the agent was told, not what it would have done with the right number.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--since", default=VWAP_SHOWN_SINCE, help="First day, YYYY-MM-DD (default: when VWAP was added)")
    args = parser.parse_args()
    date.fromisoformat(args.since)
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        print_report(conn, args.since)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
