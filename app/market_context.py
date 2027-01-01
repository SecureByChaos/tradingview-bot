"""Structural market context for AI Origination: levels, CPR regime, and setups.

PHASE 1 SCOPE. Everything here is computed, stored and logged, but is NOT fed
to the entry prompt yet. Phase 0 (the trailing stop) needs a clean week of
single-variable measurement first; adding market context to the prompt at the
same time would make it impossible to attribute any change in results. See
docs/ai-origination-roadmap.md.

What this addresses: the diagnosed failure mode is that the model reads *being
at an extreme* as directional evidence -- "price is at session highs with a
steady uptrend" preceded losses of -15.56%, -15.65%, -13.70% and -11.26%. Over
a rising 45-minute window the current price IS the window high by construction,
so that observation restates "price went up" and carries no information.
Structural levels (opening range, previous day, CPR) and a trend-existence
measure (ADX) are what distinguish a high inside a trend from a high at the top
of a range.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from app.indicators import ADXPoint, SupertrendPoint, adx, atr, ema, last_valid, rsi, supertrend
from app.market_data import Bar

logger = logging.getLogger(__name__)

# Opening range. The trading-start gate moved to 09:45 so that the range is
# always complete before any entry is considered -- previously entries began at
# 09:30, leaving a 15-minute window where every ORB-derived setup was undefined
# precisely when breakout logic matters most. Fewer trades with full structural
# context is the direction the cost arithmetic demands anyway.
OPENING_RANGE_START = time(9, 15)
OPENING_RANGE_END = time(9, 45)

# CPR width thresholds, as a percentage of the pivot. Starting values only --
# these MUST be calibrated against a real backtest before being trusted. They
# are the single most assumption-laden numbers in this module.
CPR_NARROW_MAX_PERCENT = 0.20
CPR_WIDE_MIN_PERCENT = 0.50

# ADX bands. Below 20 there is no trend to continue.
ADX_NO_TREND = 20.0
ADX_TRENDING = 25.0

# 27 Aug 2026: nothing in this module (or the prompt) previously measured
# whether price is moving CLEANLY right now, as distinct from whether a
# directional bias has held for a while. ADX/Supertrend/EMA stack are all
# lagging by design (see app/indicators.py's adx() docstring: "ADX typically
# crosses 20 well after a move is underway... a filter against trading in
# chop, not an entry trigger") -- they can keep reading "trending" well after
# the last few bars have gone choppy. CPR is the only existing chop-adjacent
# signal, and it is a static, once-per-session prior computed from
# YESTERDAY's range, not a live read of today's actual path.
#
# Kaufman's Efficiency Ratio: net displacement over the lookback window
# divided by the total bar-to-bar path length covering that same window.
# 1.0 = every bar moved the same direction (a dead-straight trend); values
# near 0 = as much back-and-forth as net progress (chop). A SHORT window
# (~1 hour) is deliberate -- this is meant to catch a trend that has gone
# choppy recently, which is a different question from trend_duration_pct_
# of_session's "how long has the overall bias held" (that can span the
# whole day). Not backtested yet -- see scripts/chop_gate_backtest.py.
CHOP_EFFICIENCY_LOOKBACK_BARS = 12  # ~60 minutes of 5-min bars


def compute_efficiency_ratio(bars_5m: list[Bar], lookback: int = CHOP_EFFICIENCY_LOOKBACK_BARS) -> float | None:
    """Kaufman's Efficiency Ratio over the most recent `lookback` 5-min bars.
    None when there isn't a full window yet, or when every close in the
    window is identical (zero path length -- "no data" is a more honest
    reading than a fabricated 0.0 or 1.0)."""
    closes = [b.close for b in bars_5m[-(lookback + 1):]]
    if len(closes) < lookback + 1:
        return None
    net_change = abs(closes[-1] - closes[0])
    path_length = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    if path_length == 0:
        return None
    return round(net_change / path_length, 3)


# Of the futures volume traded so far today, this share must fall on minutes the
# index also has a bar for, or the blended VWAP is reported as unavailable
# rather than computed from a partial day.
INDEX_VWAP_MIN_VOLUME_COVERAGE = 0.8


def compute_index_vwap(index_bars: list[Bar], futures_bars: list[Bar]) -> float | None:
    """One session's VWAP in INDEX points: the index's own 1-minute typical
    price weighted by the near-month futures contract's volume for the same
    minute (the index itself reports no volume).

    1 Jan 2027: replaces comparing index spot with a VWAP of FUTURES prices.
    Futures normally trade above the index -- by hundreds of points on Bank
    Nifty early in a monthly contract -- so that comparison read "below VWAP"
    on days the index was plainly above its own average, which argued against
    calls and for puts. Weighting index prices keeps both sides of the
    comparison on the same scale whatever the premium is doing.

    Callers pass one day's bars only. None when there is no futures volume, or
    when too much of it falls on minutes the index has no bar for."""
    index_by_minute = {b.ts_ist.replace(second=0, microsecond=0): b for b in index_bars}
    total_volume = matched_volume = price_volume = 0.0
    for future in futures_bars:
        if future.volume <= 0:
            continue
        total_volume += future.volume
        bar = index_by_minute.get(future.ts_ist.replace(second=0, microsecond=0))
        if bar is None:
            continue
        matched_volume += future.volume
        price_volume += (bar.high + bar.low + bar.close) / 3 * future.volume
    if total_volume <= 0 or matched_volume < INDEX_VWAP_MIN_VOLUME_COVERAGE * total_volume:
        return None
    return round(price_volume / matched_volume, 2)


# 11 Sep 2026: compute_efficiency_ratio measures the trailing ~1 HOUR as a
# whole -- if price moved cleanly in one direction for most of that hour and
# only reversed in the last 2-3 bars, the reversal hasn't yet consumed enough
# of the hour's total path length to move the ratio, so it can still read
# CLEAN or MIXED. Two real Autonomous AI entries in the same session (a
# BankNifty BUY_PE at Market Efficiency=MIXED, a Nifty BUY_PE at Market
# Efficiency=CLEAN) both opened directly into a 2-3-candle bounce visible on
# the live chart -- this is that blind spot, not a defect in the ratio
# itself; the two questions are genuinely different. RECENT_MOVE_LOOKBACK_
# BARS is deliberately much shorter (~15 minutes) so it can answer "which way
# has price actually moved in just the last few candles", independent of
# what the longer window says.
RECENT_MOVE_LOOKBACK_BARS = 3  # ~15 minutes of 5-min bars


def compute_recent_price_change_percent(
    bars_5m: list[Bar], lookback: int = RECENT_MOVE_LOOKBACK_BARS
) -> float | None:
    """Signed % change in close over the most recent `lookback` 5-min bars.
    Positive = price has risen over this short window, negative = fallen.
    None when there isn't a full window yet, or the reference close is zero
    (can't express a % change against it)."""
    closes = [b.close for b in bars_5m[-(lookback + 1):]]
    if len(closes) < lookback + 1 or not closes[0]:
        return None
    return round((closes[-1] - closes[0]) / closes[0] * 100, 3)

# A breakout requires a completed bar to CLOSE beyond the level. A wick
# touching it does not qualify -- that distinction is most of the difference
# between a breakout and a failed breakout.
FAILED_BREAKOUT_LOOKBACK_BARS = 6
EXTENDED_ATR_MULTIPLE = 2.0

# Previous-session levels (and therefore CPR, which is derived from them) are
# omitted rather than trusted once the gap to the last available session bar
# exceeds this. Sized to comfortably cover a long weekend plus one holiday --
# a wider gap means the "previous day" row is more likely a stale pre-holiday
# session than yesterday, and a wrong PDH/PDL is worse than none (see
# build_market_context's fail-closed rationale).
_MAX_PREVIOUS_DAY_GAP_DAYS = 5

# Drift lookback windows fed into the prompt's DRIFT section. Each is only
# rendered when the full window fits inside the session that's already
# elapsed -- a truncated window (e.g. a "45-minute" drift computed from 30
# minutes of data) is worse than omitting it, the same fail-closed principle
# as everything else in this module.
DRIFT_WINDOWS_MINUTES = {"drift_15m": 15, "drift_45m": 45, "drift_180m": 180}


@dataclass
class Levels:
    opening_range_high: float | None = None
    opening_range_low: float | None = None
    opening_range_complete: bool = False
    previous_day_high: float | None = None
    previous_day_low: float | None = None
    previous_day_close: float | None = None
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None


@dataclass
class CPR:
    pivot: float
    top: float
    bottom: float
    width_percent: float
    classification: str  # NARROW / MODERATE / WIDE


@dataclass
class MarketContext:
    index_symbol: str
    as_of: datetime
    spot: float
    levels: Levels
    cpr: CPR | None
    adx: float | None
    plus_di: float | None
    minus_di: float | None
    atr_value: float | None
    atr_percent: float | None
    rsi_value: float | None
    ema9: float | None
    ema21: float | None
    ema50: float | None
    supertrend_5m: int | None
    supertrend_15m: int | None
    supertrend_5m_value: float | None
    supertrend_15m_value: float | None
    htf_ema20: float | None
    htf_ema50: float | None
    distance_from_ema21_atr: float | None
    day_range_atr_multiple: float | None
    drift_15m: float | None = None
    drift_45m: float | None = None
    drift_180m: float | None = None
    drift_since_open: float | None = None
    setups: dict[str, bool] = field(default_factory=dict)
    setup_strength: dict[str, float] = field(default_factory=dict)
    regime: str = "UNKNOWN"

    # TREND AGE. ADX and Supertrend describe whether a trend EXISTS; nothing
    # previously described how long it had already run. Continuation and
    # exhaustion look identical on those two indicators, so a move that began
    # at 09:57 and one that began at 13:40 presented to the model as the same
    # setup. The 5 Aug 13:48 Nifty 24500 PE entries -- both providers, both
    # -16% to -18%, at what turned out to be the reversal of a multi-hour
    # decline -- are the clearest instance.
    #
    # These are DESCRIPTIVE only. Nothing here gates an entry; they are inputs
    # the model is asked to weigh. See the note on whether a hard gate should
    # follow.
    trend_duration_bars: int | None = None
    trend_duration_pct_of_session: float | None = None
    move_extent_atr: float | None = None
    # 27 Aug 2026: see compute_efficiency_ratio's own docstring -- a SHORT
    # (~1 hour) recency-weighted read of whether price is moving cleanly
    # right now, distinct from trend_duration_pct_of_session's "how long has
    # the overall bias held" (which can span the whole session). DESCRIPTIVE
    # ONLY, same as the trend-age fields above -- not backtested, does not
    # gate anything.
    chop_efficiency_ratio: float | None = None
    # 11 Sep 2026: see compute_recent_price_change_percent's own docstring --
    # a much SHORTER (~15 min) directional read than chop_efficiency_ratio's
    # ~1 hour window, meant to surface a reversal the longer window hasn't
    # yet consumed enough path length to reflect. DESCRIPTIVE ONLY, same as
    # every other trend-age/chop field above -- not backtested, does not
    # gate anything on its own.
    recent_price_change_percent: float | None = None
    # Filled by the caller, not by build_market_context -- it needs the trade
    # table, and this module is deliberately pure over bars.
    same_direction_entries_today: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "index_symbol": self.index_symbol,
            "as_of": self.as_of.isoformat(),
            "spot": self.spot,
            "levels": {
                "opening_range_high": self.levels.opening_range_high,
                "opening_range_low": self.levels.opening_range_low,
                "opening_range_complete": self.levels.opening_range_complete,
                "previous_day_high": self.levels.previous_day_high,
                "previous_day_low": self.levels.previous_day_low,
                "previous_day_close": self.levels.previous_day_close,
                "day_open": self.levels.day_open,
                "day_high": self.levels.day_high,
                "day_low": self.levels.day_low,
            },
            "cpr": None if self.cpr is None else {
                "pivot": self.cpr.pivot,
                "top": self.cpr.top,
                "bottom": self.cpr.bottom,
                "width_percent": self.cpr.width_percent,
                "classification": self.cpr.classification,
            },
            "adx": self.adx,
            "plus_di": self.plus_di,
            "minus_di": self.minus_di,
            "atr": self.atr_value,
            "atr_percent": self.atr_percent,
            "rsi": self.rsi_value,
            "ema9": self.ema9,
            "ema21": self.ema21,
            "ema50": self.ema50,
            "supertrend_5m": self.supertrend_5m,
            "supertrend_15m": self.supertrend_15m,
            "supertrend_5m_value": self.supertrend_5m_value,
            "supertrend_15m_value": self.supertrend_15m_value,
            "htf_ema20": self.htf_ema20,
            "htf_ema50": self.htf_ema50,
            "distance_from_ema21_atr": self.distance_from_ema21_atr,
            "day_range_atr_multiple": self.day_range_atr_multiple,
            "drift_15m": self.drift_15m,
            "drift_45m": self.drift_45m,
            "drift_180m": self.drift_180m,
            "drift_since_open": self.drift_since_open,
            "regime": self.regime,
            "trend_duration_bars": self.trend_duration_bars,
            "trend_duration_pct_of_session": self.trend_duration_pct_of_session,
            "move_extent_atr": self.move_extent_atr,
            "chop_efficiency_ratio": self.chop_efficiency_ratio,
            "recent_price_change_percent": self.recent_price_change_percent,
            "same_direction_entries_today": self.same_direction_entries_today,
            "setups": {k: v for k, v in self.setups.items() if v},
            "setup_strength": self.setup_strength,
        }


def compute_cpr(prev_high: float, prev_low: float, prev_close: float) -> CPR:
    """Central Pivot Range from the previous session's OHLC.

    The one piece of context none of the existing BNV/NV strategies has, and it
    addresses the gap directly: nothing in the engine currently has any concept
    of "today is likely to chop, stop taking breakout signals."

    Narrow CPR is associated with trending days, wide CPR with range-bound
    ones. Costs nothing -- pure arithmetic on data already stored.
    """
    pivot = (prev_high + prev_low + prev_close) / 3
    bottom = (prev_high + prev_low) / 2
    top = (pivot - bottom) + pivot
    width_percent = abs(top - bottom) / pivot * 100 if pivot else 0.0
    if width_percent <= CPR_NARROW_MAX_PERCENT:
        classification = "NARROW"
    elif width_percent >= CPR_WIDE_MIN_PERCENT:
        classification = "WIDE"
    else:
        classification = "MODERATE"
    return CPR(
        pivot=round(pivot, 2),
        top=round(max(top, bottom), 2),
        bottom=round(min(top, bottom), 2),
        width_percent=round(width_percent, 4),
        classification=classification,
    )


def compute_levels(bars_5m: list[Bar], session_date: date) -> Levels:
    """Opening range, previous session and today-so-far levels from 5-min bars."""
    levels = Levels()
    today_bars = [b for b in bars_5m if b.ts_ist.date() == session_date]
    previous_bars = [b for b in bars_5m if b.ts_ist.date() < session_date]

    if previous_bars:
        last_day = max(b.ts_ist.date() for b in previous_bars)
        gap_days = (session_date - last_day).days
        if gap_days > _MAX_PREVIOUS_DAY_GAP_DAYS:
            # Stale record -- most likely a gap across an unaccounted-for
            # holiday rather than yesterday's actual session. Omit rather than
            # pass a previous-day level (and therefore CPR, which depends on
            # it) that reads as current but isn't.
            logger.info(
                "[CONTEXT] previous-session bars %s days stale (last=%s, today=%s), omitting previous-day levels",
                gap_days, last_day, session_date,
            )
        else:
            prev_day_bars = [b for b in previous_bars if b.ts_ist.date() == last_day]
            if prev_day_bars:
                levels.previous_day_high = round(max(b.high for b in prev_day_bars), 2)
                levels.previous_day_low = round(min(b.low for b in prev_day_bars), 2)
                levels.previous_day_close = round(prev_day_bars[-1].close, 2)

    if today_bars:
        levels.day_open = round(today_bars[0].open, 2)
        levels.day_high = round(max(b.high for b in today_bars), 2)
        levels.day_low = round(min(b.low for b in today_bars), 2)

        opening = [
            b for b in today_bars
            if OPENING_RANGE_START <= b.ts_ist.time() < OPENING_RANGE_END
        ]
        if opening:
            levels.opening_range_high = round(max(b.high for b in opening), 2)
            levels.opening_range_low = round(min(b.low for b in opening), 2)
            # Complete only once a bar starting at or after 09:45 exists --
            # i.e. the range has actually closed, not merely been sampled.
            levels.opening_range_complete = any(
                b.ts_ist.time() >= OPENING_RANGE_END for b in today_bars
            )
    return levels


def _bars_held_beyond(bars: list[Bar], level: float, above: bool) -> int:
    """How many consecutive completed bars have closed beyond a level.

    Follow-through, not a single close. One bar closing past a level is noise
    often enough that acting on it is most of what "false breakout" means.
    """
    count = 0
    for bar in reversed(bars):
        if (above and bar.close > level) or (not above and bar.close < level):
            count += 1
        else:
            break
    return count


def _failed_breakout(bars: list[Bar], level: float, above: bool, lookback: int) -> bool:
    """Closed beyond a level within the lookback, then closed back inside.

    This is the direct counter to the diagnosed defect: the model treats an
    extreme as continuation evidence, and this is the pattern that says the
    extreme was rejected.
    """
    if len(bars) < 2:
        return False
    window = bars[-lookback:]
    breached = any(
        (bar.close > level) if above else (bar.close < level)
        for bar in window[:-1]
    )
    if not breached:
        return False
    latest = window[-1]
    return (latest.close <= level) if above else (latest.close >= level)


def _price_at_or_before(bars_1m: list[Bar], target: datetime) -> float | None:
    """Close of the most recent 1-minute bar at or before `target`, or None if
    no such bar exists (target predates all stored history)."""
    price: float | None = None
    for bar in bars_1m:
        if bar.ts_ist <= target:
            price = bar.close
        else:
            break
    return price


def _compute_drifts(
    bars_1m: list[Bar], as_of: datetime, spot: float, day_open: float | None
) -> dict[str, float | None]:
    """% price change over each DRIFT_WINDOWS_MINUTES window, plus since-open.

    A window is rendered only when it fits entirely inside today's elapsed
    session -- e.g. at 09:51 (36 minutes since the 09:15 open) the 3-hour
    window would reach back to 06:51, before the market even opened, so it's
    None rather than a truncated/misleading figure. Since-open has no such
    truncation risk: it's always anchored to the actual session open.
    """
    session_open = as_of.replace(hour=9, minute=15, second=0, microsecond=0)
    drifts: dict[str, float | None] = {}
    for name, minutes in DRIFT_WINDOWS_MINUTES.items():
        target = as_of - timedelta(minutes=minutes)
        if target < session_open:
            drifts[name] = None
            continue
        reference = _price_at_or_before(bars_1m, target)
        drifts[name] = round((spot - reference) / reference * 100, 3) if reference else None
    drifts["drift_since_open"] = (
        round((spot - day_open) / day_open * 100, 3) if day_open else None
    )
    return drifts


def compute_trend_age(
    bars_5m: list[Bar],
    st_series: list[Any],
    atr_value: float | None,
    as_of: datetime,
) -> tuple[int | None, float | None, float | None]:
    """(duration_bars, pct_of_session_elapsed, move_extent_atr).

    Duration is how many consecutive 5-minute bars the Supertrend direction has
    held, counted backwards from the most recent bar that has one.

    WHY PERCENT OF SESSION AND NOT JUST BARS
    ----------------------------------------
    "Two hours into a move" is a different statement at 10:00 than at 14:00. At
    10:00 the move is most of a young session and could easily be the start of
    a trend day; at 14:00 it has run most of the day and has an hour left to
    pay off. The raw bar count cannot distinguish those, so both are reported.

    WHY MOVE EXTENT AND NOT distance_from_ema21_atr
    -----------------------------------------------
    That existing field measures where the LAST bar sits relative to a moving
    average -- an instantaneous position. It says nothing about how far price
    has travelled in total since the move began, which is the quantity that
    matters for "how much of this move is already spent". A trend can have run
    6 ATR and still sit close to its own EMA21 if the EMA has caught up.

    Returns Nones rather than zeros where the data does not support an answer.
    A zero here would read as "brand new trend", which is the opposite of
    "unknown" and is the more dangerous of the two to get wrong.
    """
    if not bars_5m or not st_series:
        return None, None, None

    last_index = None
    for i in range(len(st_series) - 1, -1, -1):
        if st_series[i] is not None:
            last_index = i
            break
    if last_index is None:
        return None, None, None

    direction = st_series[last_index].direction
    start_index = last_index
    while start_index > 0:
        previous = st_series[start_index - 1]
        if previous is None or previous.direction != direction:
            break
        start_index -= 1
    duration_bars = last_index - start_index + 1

    # Session elapsed in 5-minute bars, from the open to now. Uses wall clock
    # rather than len(bars_5m) because the bar list is a rolling window whose
    # length reflects the load limit, not how much of the session has passed.
    session_open = as_of.replace(
        hour=OPENING_RANGE_START.hour, minute=OPENING_RANGE_START.minute,
        second=0, microsecond=0,
    )
    elapsed_minutes = max((as_of - session_open).total_seconds() / 60.0, 0.0)
    elapsed_bars = elapsed_minutes / 5.0
    pct_of_session = (
        round(min(duration_bars / elapsed_bars, 1.0) * 100, 1) if elapsed_bars >= 1 else None
    )

    # Cumulative travel since the trend began, in ATR units. Signed by the
    # trend direction so a positive value always means "moved as far as the
    # trend claims" -- a negative one would mean the Supertrend direction and
    # the actual price change disagree, which is worth being able to see.
    move_extent = None
    if atr_value:
        start_close = bars_5m[start_index].close if start_index < len(bars_5m) else None
        end_close = bars_5m[last_index].close if last_index < len(bars_5m) else None
        if start_close is not None and end_close is not None:
            move_extent = round((end_close - start_close) * direction / atr_value, 2)
    return duration_bars, pct_of_session, move_extent


def build_market_context(
    index_symbol: str,
    bars_1m: list[Bar],
    bars_5m: list[Bar],
    bars_15m: list[Bar],
    spot: float,
    as_of: datetime,
) -> MarketContext | None:
    """Assemble the full context. Returns None when there isn't enough history
    to compute it honestly.

    Fail-closed by design: a context with three of nine sections populated is
    worse than no context, because partial data still reads as authoritative.
    Callers treat None as "skip origination this cycle" rather than falling
    back to a thinner prompt.
    """
    if len(bars_5m) < 30 or len(bars_15m) < 10:
        logger.info(
            "[CONTEXT] %s: insufficient history (5m=%s, 15m=%s)",
            index_symbol, len(bars_5m), len(bars_15m),
        )
        return None

    closes_5m = [b.close for b in bars_5m]
    ema9_series = ema(closes_5m, 9)
    ema21_series = ema(closes_5m, 21)
    ema50_series = ema(closes_5m, 50)
    atr_series = atr(bars_5m, 14)
    rsi_series = rsi(bars_5m, 14)
    adx_series = adx(bars_5m, 14)
    st_fast = supertrend(bars_5m, period=10, multiplier=2.0)
    st_5m = supertrend(bars_5m, period=10, multiplier=3.0)
    st_15m = supertrend(bars_15m, period=7, multiplier=3.0)

    closes_15m = [b.close for b in bars_15m]
    htf_ema20 = last_valid(ema(closes_15m, 20))
    htf_ema50 = last_valid(ema(closes_15m, 50))

    adx_point: ADXPoint | None = last_valid(adx_series)  # type: ignore[assignment]
    st_5m_point: SupertrendPoint | None = last_valid(st_5m)  # type: ignore[assignment]
    st_15m_point: SupertrendPoint | None = last_valid(st_15m)  # type: ignore[assignment]
    st_fast_point: SupertrendPoint | None = last_valid(st_fast)  # type: ignore[assignment]

    ema9_value = last_valid(ema9_series)
    ema21_value = last_valid(ema21_series)
    ema50_value = last_valid(ema50_series)
    atr_value = last_valid(atr_series)
    rsi_value = last_valid(rsi_series)

    levels = compute_levels(bars_5m, as_of.date())
    cpr = None
    if levels.previous_day_high and levels.previous_day_low and levels.previous_day_close:
        cpr = compute_cpr(levels.previous_day_high, levels.previous_day_low, levels.previous_day_close)

    distance_atr = None
    if ema21_value and atr_value:
        distance_atr = round((spot - float(ema21_value)) / float(atr_value), 2)
    day_range_atr = None
    if levels.day_high and levels.day_low and atr_value:
        day_range_atr = round((levels.day_high - levels.day_low) / float(atr_value), 2)

    adx_now = round(adx_point.adx, 2) if adx_point else None
    completed = bars_5m[:-1] if len(bars_5m) > 1 else bars_5m

    setups: dict[str, bool] = {}
    strength: dict[str, float] = {}

    trend_ok = adx_now is not None and adx_now >= ADX_NO_TREND
    st_aligned_up = bool(st_5m_point and st_15m_point and st_5m_point.direction == 1 and st_15m_point.direction == 1)
    st_aligned_down = bool(st_5m_point and st_15m_point and st_5m_point.direction == -1 and st_15m_point.direction == -1)
    setups["ST_ALIGNED_UP"] = st_aligned_up and trend_ok
    setups["ST_ALIGNED_DOWN"] = st_aligned_down and trend_ok

    stack_up = bool(ema9_value and ema21_value and ema50_value and ema9_value > ema21_value > ema50_value)
    stack_down = bool(ema9_value and ema21_value and ema50_value and ema9_value < ema21_value < ema50_value)
    setups["EMA_STACK_UP"] = stack_up and trend_ok
    setups["EMA_STACK_DOWN"] = stack_down and trend_ok

    orh, orl = levels.opening_range_high, levels.opening_range_low
    if levels.opening_range_complete and orh and orl:
        held_up = _bars_held_beyond(completed, orh, above=True)
        held_down = _bars_held_beyond(completed, orl, above=False)
        setups["ORB_BREAK_UP"] = held_up > 0
        setups["ORB_BREAK_DOWN"] = held_down > 0
        strength["orb_bars_held_up"] = float(held_up)
        strength["orb_bars_held_down"] = float(held_down)
        setups["FAILED_BREAKOUT_UP"] = _failed_breakout(completed, orh, True, FAILED_BREAKOUT_LOOKBACK_BARS)
        setups["FAILED_BREAKOUT_DOWN"] = _failed_breakout(completed, orl, False, FAILED_BREAKOUT_LOOKBACK_BARS)

    pdh, pdl = levels.previous_day_high, levels.previous_day_low
    if pdh and pdl:
        held_pdh = _bars_held_beyond(completed, pdh, above=True)
        held_pdl = _bars_held_beyond(completed, pdl, above=False)
        setups["PDH_BREAK"] = held_pdh > 0
        setups["PDL_BREAK"] = held_pdl > 0
        strength["pdh_bars_held"] = float(held_pdh)
        strength["pdl_bars_held"] = float(held_pdl)

    setups["EXTENDED_FROM_MEAN"] = bool(
        distance_atr is not None
        and abs(distance_atr) >= EXTENDED_ATR_MULTIPLE
        and adx_now is not None
        and adx_now < ADX_NO_TREND
    )

    # Regime, not "day type": CPR is fixed at the open but ADX moves all day,
    # so this legitimately changes during the session and should not be read as
    # a morning verdict.
    regime = "UNKNOWN"
    if cpr and adx_now is not None:
        if cpr.classification == "WIDE" and adx_now < ADX_NO_TREND:
            regime = "RANGE"
        elif cpr.classification == "NARROW" and adx_now > ADX_TRENDING:
            regime = "TREND"
        else:
            regime = "MIXED"
    setups["RANGE_REGIME"] = regime == "RANGE"
    setups["TREND_REGIME"] = regime == "TREND"

    if adx_now is not None:
        strength["adx"] = adx_now
    if st_fast_point:
        strength["supertrend_fast_direction"] = float(st_fast_point.direction)

    drifts = _compute_drifts(bars_1m, as_of, spot, levels.day_open)
    # Computed off the SAME st_5m series the supertrend_5m field reports, so
    # "trend duration" always describes the trend the model is being shown.
    trend_bars, trend_pct, move_atr = compute_trend_age(bars_5m, st_5m, atr_value, as_of)
    efficiency_ratio = compute_efficiency_ratio(bars_5m)
    recent_price_change_percent = compute_recent_price_change_percent(bars_5m)

    return MarketContext(
        index_symbol=index_symbol,
        as_of=as_of,
        spot=spot,
        levels=levels,
        cpr=cpr,
        adx=adx_now,
        plus_di=round(adx_point.plus_di, 2) if adx_point else None,
        minus_di=round(adx_point.minus_di, 2) if adx_point else None,
        atr_value=round(float(atr_value), 2) if atr_value else None,
        atr_percent=round(float(atr_value) / spot * 100, 3) if atr_value and spot else None,
        rsi_value=round(float(rsi_value), 2) if rsi_value else None,
        ema9=round(float(ema9_value), 2) if ema9_value else None,
        ema21=round(float(ema21_value), 2) if ema21_value else None,
        ema50=round(float(ema50_value), 2) if ema50_value else None,
        supertrend_5m=st_5m_point.direction if st_5m_point else None,
        supertrend_15m=st_15m_point.direction if st_15m_point else None,
        supertrend_5m_value=round(st_5m_point.value, 2) if st_5m_point else None,
        supertrend_15m_value=round(st_15m_point.value, 2) if st_15m_point else None,
        htf_ema20=round(float(htf_ema20), 2) if htf_ema20 else None,
        htf_ema50=round(float(htf_ema50), 2) if htf_ema50 else None,
        distance_from_ema21_atr=distance_atr,
        day_range_atr_multiple=day_range_atr,
        drift_15m=drifts["drift_15m"],
        drift_45m=drifts["drift_45m"],
        drift_180m=drifts["drift_180m"],
        drift_since_open=drifts["drift_since_open"],
        setups=setups,
        setup_strength=strength,
        regime=regime,
        trend_duration_bars=trend_bars,
        trend_duration_pct_of_session=trend_pct,
        move_extent_atr=move_atr,
        chop_efficiency_ratio=efficiency_ratio,
        recent_price_change_percent=recent_price_change_percent,
    )


# ---------------------------------------------------------------------------
# Day-position and multi-day trend context (9 Dec 2026)
#
# Every other reading in this module is slow by design: the EMA stack, ADX,
# VWAP and the previous-day levels all describe the session as a whole. On 9
# Dec both indices gapped below the previous day's low, then spent the rest of
# the session climbing back and closed above their own open -- while every one
# of those slow readings kept saying "bearish" and Agentic AI kept buying puts
# into the recovery. Nothing shown to the models said where price sat inside
# today's own range, which way the last hour had gone, or what the trend over
# the last week looked like. These two readings fill that gap from bars the
# callers have already loaded -- no new query, no SmartAPI call. Descriptive
# context for the prompts only: nothing gates or sizes on them.
# ---------------------------------------------------------------------------

LAST_HOUR_MINUTES = 60
MULTI_DAY_SESSIONS = 5
# A reasoned starting point, not backtested: a move under ~1% across five
# sessions is ordinary drift for these indices, not a trend worth naming.
MULTI_DAY_TREND_BAND_PERCENT = 1.0


@dataclass
class TrendContext:
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    change_from_open_percent: float | None = None
    above_day_low_percent: float | None = None
    below_day_high_percent: float | None = None
    last_hour_change_percent: float | None = None
    prior_closes: list[float] = field(default_factory=list)
    multi_day_change_percent: float | None = None
    multi_day_label: str = "UNKNOWN"  # UP / DOWN / SIDEWAYS / UNKNOWN
    up_sessions: int = 0
    down_sessions: int = 0


def _pct(new: float, base: float) -> float | None:
    return round((new - base) / base * 100, 2) if base else None


def compute_trend_context(bars_1m: list[Bar], spot: float, today: date) -> TrendContext:
    """Where `spot` sits inside today's own range, how the last hour moved,
    and the close-to-close trend over the previous MULTI_DAY_SESSIONS
    sessions (each session's last stored 1-minute close, which after 15:45
    is the closing-auction close). Fields are None/UNKNOWN when the bars to
    compute them aren't there -- never a fabricated zero."""
    out = TrendContext()
    today_bars = [b for b in bars_1m if b.ts_ist.date() == today]
    if today_bars and spot:
        first = today_bars[0]
        out.day_open = first.open if first.open else first.close
        highs = [b.high for b in today_bars if b.high] or [spot]
        lows = [b.low for b in today_bars if b.low] or [spot]
        out.day_high = max(max(highs), spot)
        out.day_low = min(min(lows), spot)
        out.change_from_open_percent = _pct(spot, out.day_open)
        out.above_day_low_percent = _pct(spot, out.day_low)
        out.below_day_high_percent = _pct(out.day_high, spot)
        cutoff = today_bars[-1].ts_ist - timedelta(minutes=LAST_HOUR_MINUTES)
        earlier = [b for b in today_bars if b.ts_ist <= cutoff]
        if earlier:
            out.last_hour_change_percent = _pct(spot, earlier[-1].close)

    last_close_by_day: dict[date, float] = {}
    for b in bars_1m:
        d = b.ts_ist.date()
        if d < today and b.close:
            last_close_by_day[d] = b.close  # ascending order -> last one wins
    closes = [last_close_by_day[d] for d in sorted(last_close_by_day)][-MULTI_DAY_SESSIONS:]
    out.prior_closes = [round(c, 2) for c in closes]
    if len(closes) >= 2 and spot:
        out.multi_day_change_percent = _pct(spot, closes[0])
        series = closes + [spot]
        out.up_sessions = sum(1 for a, b in zip(series, series[1:]) if b > a)
        out.down_sessions = sum(1 for a, b in zip(series, series[1:]) if b < a)
        change = out.multi_day_change_percent or 0.0
        if change >= MULTI_DAY_TREND_BAND_PERCENT:
            out.multi_day_label = "UP"
        elif change <= -MULTI_DAY_TREND_BAND_PERCENT:
            out.multi_day_label = "DOWN"
        else:
            out.multi_day_label = "SIDEWAYS"
    return out


def format_trend_context(tc: TrendContext | None) -> str:
    """Two plain lines for a model prompt. Empty string when nothing could be
    computed, so callers omit the section rather than show a blank one."""
    if tc is None:
        return ""
    lines = []
    if tc.day_open is not None and tc.change_from_open_percent is not None:
        text = (
            f"Today so far: opened {tc.day_open:.2f}, now {tc.change_from_open_percent:+.2f}% from the open; "
            f"day range {tc.day_low:.2f}-{tc.day_high:.2f}, currently {tc.above_day_low_percent:.2f}% above "
            f"today's low and {tc.below_day_high_percent:.2f}% below today's high"
        )
        if tc.last_hour_change_percent is not None:
            text += f"; last hour {tc.last_hour_change_percent:+.2f}%"
        lines.append(text + ".")
    if tc.multi_day_change_percent is not None:
        closes = ", ".join(f"{c:.2f}" for c in tc.prior_closes)
        lines.append(
            f"Multi-day trend: last {len(tc.prior_closes)} session closes (oldest first) {closes}; "
            f"now {tc.multi_day_change_percent:+.2f}% versus the oldest -- {tc.multi_day_label} "
            f"({tc.up_sessions} up / {tc.down_sessions} down moves)."
        )
    return "\n".join(lines)
