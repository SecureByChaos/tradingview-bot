"""Would holding Agentic AI's scratched trades longer have made more? Replays archived option prices.

Run on the server, read-only, AFTER market close:

    python -m scripts.pull_option_candles --origin AGENTIC_AI --strike-band 0 --start 2026-12-01 --end 2026-12-30
    python -m scripts.agentic_scratch_hold_replay --db data/trading.db

WHY (30 Dec 2026)
-----------------
A Bank Nifty 62900 trade was closed by AGENTIC_SCRATCH_EXIT at 11:57 for
-3.65% (it hadn't been up +1% within 15 minutes), and the index then moved its
way. The scratch rule exists because trades that don't get going usually keep
failing -- but nothing had measured what scratched trades would have done if
held, because the app stops recording a trade's premium the moment it closes.
The only source for "after the exit" is the archived 1-minute option candles
in data/option_candles/ (scripts/pull_option_candles.py). Angel serves roughly
four weeks of 1-minute history and nothing once a contract has expired, so
only recent scratch exits can be replayed; the rest are reported as uncovered.

WHAT IT DOES
------------
For every closed AGENTIC_AI trade whose real exit was AGENTIC_SCRATCH_EXIT, it
continues the trade from its real exit using the contract's own archived
candles, under two kinds of rule:

  * a longer scratch window (default 20, 30 and 45 minutes): at the first bar
    at or after entry + T, exit at that bar's close if the trade has never been
    +1% in profit since entry; otherwise keep holding;
  * no scratch at all.

While held, it applies the exits that would still run live, checked per
1-minute bar with the adverse side first: the trade's own stop and target, the
giveback stop (12% floor, 30% giveback) and the mid-range giveback cap (2%
floor, 70% giveback by default -- pass your own with --midrange-floor/
--midrange-ratio, or --no-midrange / --no-giveback to switch either off), and
the square-off at --square-off (default 15:15). The running peak starts from
the trade's real peak before its exit. Net P&L is recomputed with
app.trade_costs.

Only scratched trades are replayed: every other trade either confirmed (+1%)
inside 15 minutes or closed for another reason first, so a longer window would
not have changed it.

Reports per rule: trades replayed, how many would have ended as winners, how
many would have run to their full stop, the rupee change against reality, a
90% bootstrap CI resampling whole trading days, and each chronological half.
A rule counts as "RELIABLY BETTER" only if the CI is above zero AND both halves
are positive. --list prints every replayed trade.

LIMITS, stated plainly: the model's own every-5-minute HOLD/EXIT call and the
news kill switch can't be replayed -- live, some held trades would have been
closed earlier by them. Within a 1-minute bar the stop is assumed to hit before
the target. A trade can't be re-entered in the replay. Few trades will be
covered at first; read the trade count before the verdict. Nothing in app/ is
changed.
"""
from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from app.trade_costs import estimate_round_trip_cost
from scripts.agentic_early_cut_replay import day_bootstrap
from scripts.stall_exit_backtest import db_timestamp_to_ist, load_premium_series

SCRATCH_EXIT_REASON = "AGENTIC_SCRATCH_EXIT"
CONFIRM_FLOOR_PERCENT = 1.0  # the live scratch rule disarms once the trade has been +1%
GIVEBACK_FLOOR_PERCENT = 12.0  # app.multi_strategy._GIVEBACK_STOP_FLOOR_PERCENT
GIVEBACK_RATIO = 0.30  # app.multi_strategy._GIVEBACK_STOP_RATIO
MIN_DAYS_TRUST = 20


@dataclass
class ScratchTrade:
    trade_id: str
    day: str
    index_symbol: str
    signal: str
    tradingsymbol: str
    symboltoken: str
    entry_ist: datetime
    exit_ist: datetime
    entry: float
    exit_price: float
    stoploss: float
    target: float
    peak_before_exit: float
    quantity: int
    net: float


@dataclass
class ExitRules:
    giveback: bool = True
    midrange: bool = True
    midrange_floor_percent: float = 2.0
    midrange_ratio: float = 0.70
    square_off: time = time(15, 15)


@dataclass
class Outcome:
    exit_price: float
    exit_time: datetime
    reason: str
    net: float


def load_scratch_trades(conn: sqlite3.Connection) -> list[ScratchTrade]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT trade_id, index_symbol, signal, tradingsymbol, symboltoken, entry_time, exit_time, "
        "entry_price, exit_price, stoploss, target, highest_price, quantity, net_pnl "
        "FROM strategy_trades WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED' AND exit_reason = ? "
        "ORDER BY entry_time",
        (SCRATCH_EXIT_REASON,),
    ).fetchall()
    trades = []
    for row in rows:
        if not row["entry_time"] or not row["exit_time"] or not row["entry_price"]:
            continue
        entry_ist = db_timestamp_to_ist(str(row["entry_time"]))
        entry = float(row["entry_price"])
        trades.append(ScratchTrade(
            trade_id=str(row["trade_id"]),
            day=entry_ist.date().isoformat(),
            index_symbol=str(row["index_symbol"]),
            signal=str(row["signal"]),
            tradingsymbol=str(row["tradingsymbol"]),
            symboltoken=str(row["symboltoken"]),
            entry_ist=entry_ist,
            exit_ist=db_timestamp_to_ist(str(row["exit_time"])),
            entry=entry,
            exit_price=float(row["exit_price"] or entry),
            stoploss=float(row["stoploss"] or 0.0),
            target=float(row["target"] or 0.0),
            peak_before_exit=max(entry, float(row["highest_price"] or entry)),
            quantity=int(row["quantity"] or 0),
            net=float(row["net_pnl"] or 0.0),
        ))
    return trades


def _net(trade: ScratchTrade, exit_price: float) -> float:
    gross = (exit_price - trade.entry) * trade.quantity
    return gross - estimate_round_trip_cost(trade.entry, exit_price, trade.quantity).total


def _trail_level(trade: ScratchTrade, peak: float, rules: ExitRules) -> tuple[float | None, str | None]:
    """Tightest active trailing level (and its exit reason) for this running peak."""
    gain = peak - trade.entry
    mfe_percent = gain / trade.entry * 100
    candidates: list[tuple[float, str]] = []
    if rules.giveback and mfe_percent >= GIVEBACK_FLOOR_PERCENT:
        candidates.append((peak - GIVEBACK_RATIO * gain, "GIVEBACK_STOP"))
    if rules.midrange and mfe_percent >= rules.midrange_floor_percent:
        candidates.append((peak - rules.midrange_ratio * gain, "AGENTIC_MIDRANGE_GIVEBACK_STOP"))
    if not candidates:
        return None, None
    return max(candidates)


def replay(
    trade: ScratchTrade,
    bars: list[tuple[datetime, float, float, float]],
    scratch_minutes: float | None,
    rules: ExitRules,
) -> Outcome | None:
    """Continue a scratched trade from its real exit. scratch_minutes=None means no
    scratch rule at all. Returns None when the archive doesn't cover enough of the
    rest of the day to resolve the trade."""
    after = [bar for bar in bars if bar[0] > trade.exit_ist and bar[0].date() == trade.exit_ist.date()]
    if not after:
        return None
    peak = trade.peak_before_exit
    scratch_at = trade.entry_ist + timedelta(minutes=scratch_minutes) if scratch_minutes is not None else None
    square_off = datetime.combine(trade.exit_ist.date(), rules.square_off)
    for ts, high, low, close in after:
        if ts >= square_off:
            return Outcome(close, ts, "TIME_EXIT", _net(trade, close))
        # Adverse side first: the stop and any armed trail use the peak known before this bar.
        trail, trail_reason = _trail_level(trade, peak, rules)
        stop, reason = trade.stoploss, "STOPLOSS"
        if trail is not None and trail > stop:
            stop, reason = trail, trail_reason
        if stop and low <= stop:
            fill = stop if high >= stop else close
            return Outcome(fill, ts, reason, _net(trade, fill))
        if trade.target and high >= trade.target:
            fill = trade.target if low <= trade.target else close
            return Outcome(fill, ts, "TARGET", _net(trade, fill))
        peak = max(peak, high)
        confirmed = (peak - trade.entry) / trade.entry * 100 >= CONFIRM_FLOOR_PERCENT
        if scratch_at is not None and ts >= scratch_at and not confirmed:
            return Outcome(close, ts, f"SCRATCH_{scratch_minutes:g}M", _net(trade, close))
    last_ts, _, _, last_close = after[-1]
    if last_ts >= square_off - timedelta(minutes=1):
        return Outcome(last_close, last_ts, "TIME_EXIT", _net(trade, last_close))
    return None  # archive stops mid-session: can't say how the trade ended


def evaluate(trades: list[ScratchTrade], bars_by_trade: dict[str, list], scratch_minutes: float | None,
             rules: ExitRules) -> dict:
    by_day: dict[str, float] = defaultdict(float)
    rows = []
    for trade in trades:
        bars = bars_by_trade.get(trade.trade_id) or []
        outcome = replay(trade, bars, scratch_minutes, rules) if bars else None
        if outcome is None:
            continue
        delta = outcome.net - trade.net
        by_day[trade.day] += delta
        rows.append((trade, outcome, delta))
    days = sorted(by_day)
    half = len(days) // 2
    halves = (sum(by_day[d] for d in days[:half]), sum(by_day[d] for d in days[half:]))
    return {
        "rows": rows,
        "n": len(rows),
        "winners": sum(1 for _, o, _ in rows if o.net > 0),
        "full_stops": sum(1 for _, o, _ in rows if o.reason == "STOPLOSS"),
        "delta": sum(by_day.values()),
        "ci": day_bootstrap(dict(by_day)),
        "days": len(days),
        "halves": halves,
    }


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
    parser.add_argument("--minutes", default="20,30,45",
                        help="longer scratch windows to test, comma-separated (live rule is 15)")
    parser.add_argument("--midrange-floor", type=float, default=2.0)
    parser.add_argument("--midrange-ratio", type=float, default=0.70)
    parser.add_argument("--no-midrange", action="store_true", help="replay without the mid-range giveback cap")
    parser.add_argument("--no-giveback", action="store_true", help="replay without the 12%%/30%% giveback stop")
    parser.add_argument("--square-off", default="15:15", help="HH:MM IST square-off time")
    parser.add_argument("--list", action="store_true", help="print every replayed trade")
    args = parser.parse_args()

    hour, minute = (int(part) for part in args.square_off.split(":"))
    rules = ExitRules(giveback=not args.no_giveback, midrange=not args.no_midrange,
                      midrange_floor_percent=args.midrange_floor, midrange_ratio=args.midrange_ratio,
                      square_off=time(hour, minute))

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    trades = load_scratch_trades(conn)
    print(f"{len(trades)} Agentic AI trades closed by the 15-minute scratch exit "
          f"(real net Rs {sum(t.net for t in trades):,.0f})")
    if not trades:
        return

    bars_by_trade = {t.trade_id: load_premium_series(t.tradingsymbol, t.symboltoken) for t in trades}
    uncovered = [t for t in trades if not any(
        b[0] > t.exit_ist and b[0].date() == t.exit_ist.date() for b in bars_by_trade[t.trade_id])]
    print(f"  {len(trades) - len(uncovered)} have archived option candles after their exit; "
          f"{len(uncovered)} don't")
    if uncovered:
        first, last = min(t.day for t in uncovered), max(t.day for t in uncovered)
        print(f"  To fill gaps (after market close; expired contracts can't be fetched any more):\n"
              f"    python -m scripts.pull_option_candles --origin AGENTIC_AI --strike-band 0 "
              f"--start {first} --end {last}")
    print(f"\nWhile held: stop and target, giveback stop {'on' if rules.giveback else 'off'}, mid-range cap "
          f"{f'{rules.midrange_floor_percent:g}% / {rules.midrange_ratio:g}' if rules.midrange else 'off'}, "
          f"square-off {args.square_off}. Positive change = holding longer would have made money.\n")

    variants: list[tuple[str, float | None]] = [
        (f"scratch at {float(m):g} min", float(m)) for m in args.minutes.split(",") if m.strip()
    ]
    variants.append(("no scratch at all", None))
    for label, minutes in variants:
        r = evaluate(trades, bars_by_trade, minutes, rules)
        if not r["n"]:
            print(f"  {label}: no trade could be replayed")
            continue
        ci = f"90% CI by day [{r['ci'][0]:+,.0f}, {r['ci'][1]:+,.0f}]" if r["ci"] else "no CI"
        thin = "  [thin: fewer than 20 days]" if r["days"] < MIN_DAYS_TRUST else ""
        print(f"  {label}: {r['n']} trades replayed over {r['days']} day(s) -- {r['winners']} would end as "
              f"winners, {r['full_stops']} would run to the full stop")
        print(f"      change vs reality Rs {r['delta']:+,.0f}   {ci}{thin}")
        print(f"      first half Rs {r['halves'][0]:+,.0f}, second half Rs {r['halves'][1]:+,.0f}   -> {verdict(r)}")
        if args.list:
            for trade, outcome, delta in r["rows"]:
                print(f"        {trade.entry_ist:%d-%b %H:%M} {trade.index_symbol} {trade.signal} "
                      f"{trade.tradingsymbol}: real Rs {trade.net:+,.0f} at {trade.exit_ist:%H:%M} -> "
                      f"{outcome.reason} at {outcome.exit_time:%H:%M} Rs {outcome.net:+,.0f} ({delta:+,.0f})")
    print("\nNot replayed: the model's own HOLD/EXIT calls and the news kill switch -- live, they would have "
          "closed some held trades earlier.")


if __name__ == "__main__":
    main()
