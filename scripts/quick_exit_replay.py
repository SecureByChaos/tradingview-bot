"""Would Autonomous AI's quick self-exits have recovered if held longer?

THE QUESTION (8 Dec 2026)
-------------------------
Over 1 Sep-8 Dec 2026, 57 Autonomous AI trades were closed by the model's own
AI_DISCRETION_EXIT within 10 minutes of entry, for -Rs 33,237 net -- more than
the strategy's entire three-month loss. Autonomous AI re-asks HOLD/EXIT every
~5 minutes, so these are trades it reversed on its first or second look. The
open question is whether those exits saved it from worse, or cut trades that
would have recovered: i.e. would a minimum-hold rule ("no AI exit in the first
M minutes after entry, unless a mechanical stop fires") have helped?

THE COUNTERFACTUAL
------------------
For each such trade and each candidate M (swept), the position is continued
from its real exit until entry + M minutes, applying only the mechanical
exits that would still have run during that time, in the shared monitor's
order: Autonomous AI's own 15:00 IST cutoff, the never-confirmed loss cap
(-5% while MFE has never cleared +1%), the trade's real stoploss, then its
real target. Intrabar, the adverse extreme is tested before the favourable
one (a bar touching both stop and target scores as the stop) -- the
pessimistic reading, which makes "holding helps" harder to reach, not
easier. If no mechanical exit fires, the trade exits at the close of the last
bar before entry + M. Trades already held >= M are unaffected by that M.

What the model would have decided after the minimum hold is unknowable, so
this scores "exit at the M-minute mark" -- i.e. the rule delays the AI's exit,
it does not predict a better one.

TWO PREMIUM SOURCES, NEVER BLENDED SILENTLY
-------------------------------------------
strategy_trade_ticks stops when a trade closes, so the post-exit premium path
must come from somewhere else:

  * EXACT -- data/option_candles/<SYMBOL>_<TOKEN>.csv, the real 1-minute
    premium of the real contract (scripts/pull_option_candles.py). Only for
    archived contracts; expired contracts vanish from Angel's historical API,
    so older trades are often unrecoverable.
  * ESTIMATE -- the stored 1-minute INDEX candles converted to premium with
    app.premium_model's fitted elasticity (premium % per index %). Covers
    almost everything, but it is a linear model with known 3-20% attenuation
    and NO time decay -- it flatters holding slightly. Reported in its own
    section and never mixed into the exact numbers.

Read the EXACT section first. Trust the ESTIMATE only where it points the same
way.

READ-ONLY. Nothing here changes a setting, a trade, or app behaviour.

Usage:
    # fill the archive first for whatever contracts Angel still serves
    python -m scripts.pull_option_candles --start 2026-11-10 --end 2026-12-08 --origin AUTONOMOUS_AI
    python -m scripts.quick_exit_replay --db data/trading.db
    python -m scripts.quick_exit_replay --db data/trading.db --max-hold 30 --min-holds 10,15,20,30,45
"""

from __future__ import annotations

import argparse
import logging
import random
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from app.premium_model import days_to_expiry, lambda_for
from scripts.stall_exit_backtest import db_timestamp_to_ist, load_premium_series

logger = logging.getLogger("quick_exit_replay")

ORIGIN = "AUTONOMOUS_AI"
EXIT_REASON = "AI_DISCRETION_EXIT"

# Mirrors app/ai/autonomous.py (_TRADING_END) and app/multi_strategy.py
# (_AUTONOMOUS_NEVER_CONFIRMED_*). Duplicated, not imported, per this repo's
# per-script convention -- a backtest must not change because live code did.
TRADING_END = time(15, 0)
NEVER_CONFIRMED_LOSS_PERCENT = 5.0
NEVER_CONFIRMED_MFE_FLOOR_PERCENT = 1.0

DEFAULT_MIN_HOLDS = (10, 15, 20, 30)
MIN_SAMPLE = 20
BOOTSTRAP_ITERATIONS = 5000

Bar = tuple[datetime, float, float, float]  # (ts_ist minute start, high, low, close)


@dataclass
class QuickExit:
    trade_id: str
    index_symbol: str
    option_type: str
    expiry: str
    quantity: int
    entry_price: float
    exit_price: float
    stoploss: float
    target: float
    entry_ist: datetime
    exit_ist: datetime
    highest_price: float
    tradingsymbol: str
    symboltoken: str

    @property
    def held_minutes(self) -> float:
        return (self.exit_ist - self.entry_ist).total_seconds() / 60

    @property
    def actual_pnl_percent(self) -> float:
        return (self.exit_price - self.entry_price) / self.entry_price * 100


@dataclass
class Outcome:
    trade: QuickExit
    reason: str
    exit_premium: float

    @property
    def counterfactual_pnl_percent(self) -> float:
        return (self.exit_premium - self.trade.entry_price) / self.trade.entry_price * 100

    @property
    def delta_percent(self) -> float:
        return self.counterfactual_pnl_percent - self.trade.actual_pnl_percent

    @property
    def delta_rupees(self) -> float:
        # Same round trip either way, so costs cancel out of the difference.
        return (self.exit_premium - self.trade.exit_price) * self.trade.quantity


def replay_min_hold(trade: QuickExit, bars: list[Bar], min_hold_minutes: int) -> tuple[str, float] | None:
    """Continue `trade` past its real exit until entry + min_hold_minutes.

    Returns (reason, exit_premium), ("UNCHANGED", exit_price) when the trade
    was already held that long (or the extra hold is under a minute), or None
    when the bars don't cover the hold window (not scoreable -- reported, not
    guessed).
    """
    horizon = trade.entry_ist + timedelta(minutes=min_hold_minutes)
    if trade.exit_ist + timedelta(minutes=1) >= horizon:
        return "UNCHANGED", trade.exit_price

    window = [bar for bar in bars if trade.exit_ist < bar[0] and bar[0] + timedelta(minutes=1) <= horizon
              and bar[0].date() == trade.exit_ist.date()]
    if not window:
        return None

    entry = trade.entry_price
    high_water = max(trade.highest_price, entry)
    never_confirmed_level = entry * (1 - NEVER_CONFIRMED_LOSS_PERCENT / 100)
    for ts, high, low, close in window:
        if ts.time() >= TRADING_END:
            return "TIME_CUTOFF", close
        mfe_so_far = (high_water - entry) / entry * 100
        if mfe_so_far < NEVER_CONFIRMED_MFE_FLOOR_PERCENT and low <= never_confirmed_level:
            return "NEVER_CONFIRMED_STOP", never_confirmed_level
        if low <= trade.stoploss:
            return "STOPLOSS", trade.stoploss
        if high >= trade.target:
            return "TARGET", trade.target
        high_water = max(high_water, high)

    if window[-1][0] + timedelta(minutes=2) < horizon:
        # Bars stop well before the horizon (archive/candle gap) -- not
        # scoreable rather than silently exiting early.
        return None
    return "HELD_TO_MIN_HOLD", window[-1][3]


def index_bars_to_premium(index_bars: list[Bar], index_at_exit: float, exit_premium: float, lam: float) -> list[Bar]:
    """Linear elasticity conversion: premium % change = lam x index % change.

    lam is signed (PE fits are negative), so for a put the premium's HIGH
    comes from the index's LOW. No time decay is modelled -- see module
    docstring.
    """
    out: list[Bar] = []
    for ts, high, low, close in index_bars:
        def premium_at(level: float) -> float:
            return exit_premium * (1 + lam * (level / index_at_exit - 1))
        p_high, p_low = premium_at(high), premium_at(low)
        out.append((ts, max(p_high, p_low), min(p_high, p_low), premium_at(close)))
    return out


def _load_trades(connection: sqlite3.Connection, max_hold_minutes: float) -> list[QuickExit]:
    rows = connection.execute(
        """
        SELECT trade_id, index_symbol, option_type, expiry, quantity, entry_price, exit_price,
               stoploss, target, entry_time, exit_time, highest_price, tradingsymbol, symboltoken
        FROM strategy_trades
        WHERE origin = ? AND exit_reason = ? AND status = 'CLOSED'
              AND exit_price IS NOT NULL AND exit_time IS NOT NULL
        ORDER BY entry_time
        """,
        (ORIGIN, EXIT_REASON),
    ).fetchall()
    trades = []
    for row in rows:
        trade = QuickExit(
            trade_id=str(row["trade_id"]),
            index_symbol=str(row["index_symbol"]),
            option_type=str(row["option_type"] or ""),
            expiry=str(row["expiry"] or ""),
            quantity=int(row["quantity"] or 0),
            entry_price=float(row["entry_price"]),
            exit_price=float(row["exit_price"]),
            stoploss=float(row["stoploss"]),
            target=float(row["target"]),
            entry_ist=db_timestamp_to_ist(str(row["entry_time"])),
            exit_ist=db_timestamp_to_ist(str(row["exit_time"])),
            highest_price=float(row["highest_price"] or row["entry_price"]),
            tradingsymbol=str(row["tradingsymbol"] or ""),
            symboltoken=str(row["symboltoken"] or ""),
        )
        if trade.entry_price > 0 and trade.held_minutes < max_hold_minutes:
            trades.append(trade)
    return trades


def _index_bars(connection: sqlite3.Connection, index_symbol: str, start: datetime, end: datetime) -> list[Bar]:
    rows = connection.execute(
        """
        SELECT ts_ist, high, low, close FROM candles
        WHERE index_symbol = ? AND interval = 'ONE_MINUTE' AND ts_ist >= ? AND ts_ist <= ?
        ORDER BY ts_ist
        """,
        (index_symbol, start.isoformat(sep=" "), end.isoformat(sep=" ")),
    ).fetchall()
    bars = []
    for ts, high, low, close in rows:
        try:
            bars.append((datetime.fromisoformat(str(ts)).replace(tzinfo=None), float(high), float(low), float(close)))
        except (TypeError, ValueError):
            continue
    return bars


def estimate_premium_bars(connection: sqlite3.Connection, trade: QuickExit, horizon_end: datetime) -> list[Bar] | None:
    """Model-estimated post-exit premium bars, or None when the index candles
    or an elasticity coefficient aren't available."""
    dte = days_to_expiry(trade.expiry, trade.exit_ist.date())
    resolved = lambda_for(trade.index_symbol, trade.option_type, dte) if dte >= 0 else None
    if resolved is None:
        return None
    lam, _extrapolated = resolved
    index_bars = _index_bars(connection, trade.index_symbol, trade.exit_ist - timedelta(minutes=2), horizon_end)
    reference = [bar for bar in index_bars if bar[0] <= trade.exit_ist]
    if not reference:
        return None
    index_at_exit = reference[-1][3]
    if index_at_exit <= 0:
        return None
    after = [bar for bar in index_bars if bar[0] > trade.exit_ist]
    return index_bars_to_premium(after, index_at_exit, trade.exit_price, lam)


def _bootstrap_mean_ci(values: list[float], rng: random.Random) -> tuple[float, float] | None:
    if len(values) < 2:
        return None
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(BOOTSTRAP_ITERATIONS))
    return means[int(0.05 * BOOTSTRAP_ITERATIONS)], means[int(0.95 * BOOTSTRAP_ITERATIONS) - 1]


def _report_section(title: str, outcomes_by_hold: dict[int, list[Outcome]], skipped_by_hold: dict[int, int], seed: int) -> None:
    logger.info("=" * 100)
    logger.info(title)
    logger.info("  min_hold  affected  scored  better/worse  mean delta%   90% CI on delta      delta Rs   reasons")
    for min_hold, outcomes in outcomes_by_hold.items():
        scored = [o for o in outcomes if o.reason != "UNCHANGED"]
        if not scored:
            logger.info("  %4sm     %8s  %6s  (none scoreable; %s not covered)", min_hold, 0, 0, skipped_by_hold[min_hold])
            continue
        deltas = [o.delta_percent for o in scored]
        mean = sum(deltas) / len(deltas)
        ci = _bootstrap_mean_ci(deltas, random.Random(seed))
        ci_text = f"[{ci[0]:+.2f}%,{ci[1]:+.2f}%]" if ci else "n/a"
        better = sum(1 for d in deltas if d > 0)
        worse = sum(1 for d in deltas if d < 0)
        reasons: dict[str, int] = {}
        for o in scored:
            reasons[o.reason] = reasons.get(o.reason, 0) + 1
        reason_text = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]))
        thin = "  [THIN]" if len(scored) < MIN_SAMPLE else ""
        verdict = ""
        if ci and len(scored) >= MIN_SAMPLE:
            verdict = "  ** holding RELIABLY BETTER **" if ci[0] > 0 else "  ** holding RELIABLY WORSE **" if ci[1] < 0 else ""
        rupees = f"{sum(o.delta_rupees for o in scored):+,.0f}"
        logger.info(
            "  %4sm     %8s  %6s  %5s/%-5s    %+7.2f%%   %-20s %10s   %s%s%s",
            min_hold, len(scored) + skipped_by_hold[min_hold], len(scored), better, worse, mean, ci_text,
            rupees, reason_text, thin, verdict,
        )
        if skipped_by_hold[min_hold]:
            logger.info("            (%s more affected trades not covered by this source)", skipped_by_hold[min_hold])


def run(db_path: str, max_hold_minutes: float, min_holds: tuple[int, ...], seed: int = 7) -> int:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        trades = _load_trades(connection, max_hold_minutes)
        logger.info("=" * 100)
        logger.info("Quick-exit replay: would Autonomous AI's fast self-exits have recovered if held?")
        logger.info("=" * 100)
        logger.info("  %s trades closed by %s within %.0f minutes of entry", len(trades), EXIT_REASON, max_hold_minutes)
        if not trades:
            logger.error("  Nothing to replay.")
            return 1
        actual_rupees = sum((t.exit_price - t.entry_price) * t.quantity for t in trades)
        logger.info("  Their actual gross P&L: Rs %s (mean %+.2f%% per trade)",
                    f"{actual_rupees:+,.0f}", sum(t.actual_pnl_percent for t in trades) / len(trades))

        exact: dict[int, list[Outcome]] = {m: [] for m in min_holds}
        exact_skipped = {m: 0 for m in min_holds}
        estimate: dict[int, list[Outcome]] = {m: [] for m in min_holds}
        estimate_skipped = {m: 0 for m in min_holds}
        archive_hits = 0
        longest = max(min_holds)

        for trade in trades:
            horizon_end = trade.entry_ist + timedelta(minutes=longest)
            archived = load_premium_series(trade.tradingsymbol, trade.symboltoken) if trade.tradingsymbol else []
            if archived:
                archive_hits += 1
            modelled = estimate_premium_bars(connection, trade, horizon_end)
            for min_hold in min_holds:
                for bars, bucket, skipped in ((archived, exact, exact_skipped), (modelled, estimate, estimate_skipped)):
                    result = replay_min_hold(trade, bars, min_hold) if bars else None
                    if result is None:
                        if trade.held_minutes + 1 < min_hold:
                            skipped[min_hold] += 1
                        continue
                    bucket[min_hold].append(Outcome(trade, result[0], result[1]))
    finally:
        connection.close()

    logger.info("  Contracts found in data/option_candles/: %s of %s", archive_hits, len(trades))
    _report_section("EXACT -- real archived option premium (trust this first)", exact, exact_skipped, seed)
    _report_section(
        "ESTIMATE -- index candles x fitted elasticity, no time decay (flatters holding; directional only)",
        estimate, estimate_skipped, seed,
    )
    logger.info("=" * 100)
    logger.info(
        "  delta = counterfactual minus actual. Positive means a minimum hold of that length would have "
        "made more on these trades. A bar touching both stop and target is scored as the stop."
    )
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--max-hold", type=float, default=10.0,
                        help="Only replay AI exits that happened within this many minutes of entry (default 10).")
    parser.add_argument("--min-holds", default=",".join(str(m) for m in DEFAULT_MIN_HOLDS),
                        help="Comma-separated candidate minimum-hold lengths in minutes, measured from entry.")
    args = parser.parse_args()
    min_holds = tuple(sorted(int(m) for m in args.min_holds.split(",") if m.strip()))
    return run(args.db, args.max_hold, min_holds)


if __name__ == "__main__":
    sys.exit(main())
