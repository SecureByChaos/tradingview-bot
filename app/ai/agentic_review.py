"""Agentic AI post-close trade review -- the "learn from today" loop (10 Dec 2026).

Requested directly: "I want agentic ai to learn what went wrong in todays
trade by comparing trades with actual charts and learn in improvise for
future trades." Agentic AI's three agents (Technical, News, Orchestrator)
are stateless API calls -- before this, nothing about how yesterday's trades
actually played out on the chart ever reached tomorrow's decision. The
existing AGENTIC_DAILY_LOG report is a stats digest (counts and rupees),
never compared against the real index chart and never fed back.

Two halves, deliberately different in how much they're trusted:

1. THE REVIEW (always runs once enabled via its scheduler job, read-only):
   after the close, every Agentic AI trade closed that day is replayed
   against the real stored 1-minute index candles -- where price sat in
   the day's range at entry, how the index moved while the position was
   held, and how it moved in the 30 minutes after the exit. Each trade gets
   a deterministic, numbers-only label (``review_trade``), so the
   "what went wrong" verdict is grounded in the chart, not in a model's
   own after-the-fact story. The QA model (if configured) then writes a few
   short lessons FROM those facts; a template writes them otherwise.
   Persisted as an AIReport (ReportType.AGENTIC_TRADE_REVIEW), same reuse
   precedent as AGENTIC_QA / AGENTIC_DAILY_LOG.

2. THE FEEDBACK (admin opt-in, AgenticAISettings.learning_feedback_enabled,
   OFF by default): ``get_recent_lessons_text`` summarizes the last few
   reviews into a short block shown to the Orchestrator before it picks a
   direction. Prompt context only -- nothing gates, sizes or blocks on it.
   It is explicitly framed to the model as small-sample observations, not
   rules, and only a pattern seen on two or more separate days is called
   "repeating". This is the overfitting guard: one day's market (9 Dec's
   recovery, 10 Dec's sell-off) must not teach the model "never buy puts"
   or "always buy puts". The 3-month export checked on 9 Dec already showed
   two obvious single-day lessons (a post-exit cooldown, a same-direction
   loss block) would both have COST money.

Every threshold below is a reasoned starting point, not backtested -- the
same status every new threshold in this project carries before real history
looks at it. The labels are descriptive; once a few weeks of reviews exist,
``label_counts`` across reports is exactly the data a real backtest of any
future rule would start from.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import date as date_type
from datetime import datetime, time, timedelta
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db_models import AIReport, ReportType, StrategyTrade, TradeStatus
from app.market_data import ONE_MINUTE, Bar, load_bars
from app.platform import log_event, today_ist
from app.time_utils import to_ist, utc_now

logger = logging.getLogger(__name__)

AGENTIC_AI_ORIGIN = "AGENTIC_AI"

# Index moves are measured in percent of spot. 0.15% is ~38 points on Nifty
# at 25,800 and ~96 points on Bank Nifty at 64,000 -- comfortably more than
# a few ticks of noise, small enough to register a real continuation inside
# 30 minutes. Not backtested.
MEANINGFUL_INDEX_MOVE_PERCENT = 0.15
# "The index never went your way at all" -- smaller than the meaningful-move
# floor on purpose, so a trade that moved 0.06% in favour and then failed
# still counts as having had a chance.
NO_FAVOURABLE_MOVE_PERCENT = 0.05
# A loss whose own premium ran at least this far in favour first was a
# right idea that gave the profit back -- same 2% floor as the mid-range
# giveback caps, so the label lines up with the mechanism that would fix it.
GAVE_BACK_MFE_PERCENT = 2.0
# How long after the exit to look for "the move kept going".
POST_EXIT_WINDOW_MINUTES = 30
# Buying puts within the bottom 15% of today's range so far (or calls within
# the top 15%) -- the 9 Dec failure shape, "selling the low" into a recovery.
EXTREME_RANGE_PERCENT = 15.0
# How many previous trading days' reviews feed the Orchestrator.
LESSON_LOOKBACK_REVIEWS = 5

LABEL_TEXT = {
    "GOOD_TRADE": "good trade -- won and the move did not run much further after the exit",
    "WIN_EXITED_EARLY": "won, but the index kept moving the right way after the exit (left money on the table)",
    "GAVE_BACK_PROFIT": "was in profit first, then gave it all back and closed at or below zero",
    "RIGHT_DIRECTION_BAD_TIMING": "lost, but the index went the predicted way soon after the exit (right idea, bad timing)",
    "WRONG_DIRECTION": "lost -- the index moved against the position and did not come back",
    "NO_CHART_DATA": "no stored index candles to compare against",
}


@dataclass(frozen=True)
class TradeReview:
    trade_id: str
    index_symbol: str
    signal: str
    entry_time: str
    exit_time: str
    exit_reason: str
    pnl_percent: Optional[float]
    net_pnl: Optional[float]
    mfe_percent: Optional[float]
    spot_at_entry: Optional[float]
    spot_at_exit: Optional[float]
    # All index moves below are signed IN THE TRADE'S FAVOUR: positive means
    # the index went the way the position needed (down for a put).
    index_move_during_hold_percent: Optional[float]
    best_index_move_during_hold_percent: Optional[float]
    index_move_after_exit_percent: Optional[float]
    best_index_move_after_exit_percent: Optional[float]
    entry_position_in_day_range_percent: Optional[float]
    chased_extreme: bool
    day_open: Optional[float]
    day_close: Optional[float]
    label: str


def _naive_ist(value: Optional[datetime]) -> Optional[datetime]:
    converted = to_ist(value)
    return converted.replace(tzinfo=None) if converted is not None else None


def _bar_ts(bar: Bar) -> datetime:
    return bar.ts_ist.replace(tzinfo=None) if bar.ts_ist.tzinfo else bar.ts_ist


def _close_at_or_before(bars: list[Bar], when: datetime) -> Optional[float]:
    value = None
    for bar in bars:
        if _bar_ts(bar) <= when:
            value = bar.close
        else:
            break
    return value


def _signed_pct(direction: int, start: float, end: float) -> float:
    return round(direction * (end - start) / start * 100, 3)


def review_trade(trade: StrategyTrade, bars: list[Bar]) -> TradeReview:
    """Replays one closed trade against that day's stored 1-minute index
    bars and labels it from the numbers alone. Pure -- bars are passed in,
    so this is directly unit-testable and one day's bars are loaded once
    per index, not once per trade."""
    entry = _naive_ist(trade.entry_time)
    exit_ = _naive_ist(trade.exit_time)
    direction = -1 if (trade.option_type == "PE" or str(trade.signal).endswith("PE")) else 1
    base = dict(
        trade_id=trade.trade_id,
        index_symbol=trade.index_symbol,
        signal=str(trade.signal),
        entry_time=entry.strftime("%H:%M") if entry else "",
        exit_time=exit_.strftime("%H:%M") if exit_ else "",
        exit_reason=str(getattr(trade.exit_reason, "value", trade.exit_reason) or ""),
        pnl_percent=trade.pnl_percent,
        net_pnl=trade.net_pnl,
        mfe_percent=trade.mfe_percent,
    )
    spot_entry = _close_at_or_before(bars, entry) if entry else None
    spot_exit = _close_at_or_before(bars, exit_) if exit_ else None
    if not bars or spot_entry is None or spot_exit is None:
        return TradeReview(
            **base, spot_at_entry=spot_entry, spot_at_exit=spot_exit,
            index_move_during_hold_percent=None, best_index_move_during_hold_percent=None,
            index_move_after_exit_percent=None, best_index_move_after_exit_percent=None,
            entry_position_in_day_range_percent=None, chased_extreme=False,
            day_open=bars[0].open if bars else None, day_close=bars[-1].close if bars else None,
            label="NO_CHART_DATA",
        )

    during = [b for b in bars if entry < _bar_ts(b) <= exit_]
    best_during = max(
        (_signed_pct(direction, spot_entry, (b.low if direction < 0 else b.high)) for b in during),
        default=0.0,
    )
    after_end = exit_ + timedelta(minutes=POST_EXIT_WINDOW_MINUTES)
    after = [b for b in bars if exit_ < _bar_ts(b) <= after_end]
    move_after = _signed_pct(direction, spot_exit, after[-1].close) if after else None
    best_after = (
        max(_signed_pct(direction, spot_exit, (b.low if direction < 0 else b.high)) for b in after)
        if after else None
    )

    so_far = [b for b in bars if _bar_ts(b) <= entry]
    position = None
    chased = False
    if so_far:
        low = min(b.low for b in so_far)
        high = max(b.high for b in so_far)
        if high > low:
            position = round((spot_entry - low) / (high - low) * 100, 1)
            # A put bought near today's low, or a call bought near today's
            # high, is buying after the move already happened.
            chased = position <= EXTREME_RANGE_PERCENT if direction < 0 else position >= 100 - EXTREME_RANGE_PERCENT

    pnl = trade.pnl_percent or 0.0
    mfe = trade.mfe_percent or 0.0
    if pnl > 0:
        label = (
            "WIN_EXITED_EARLY"
            if best_after is not None and best_after >= MEANINGFUL_INDEX_MOVE_PERCENT and (move_after or 0) > 0
            else "GOOD_TRADE"
        )
    elif mfe >= GAVE_BACK_MFE_PERCENT:
        label = "GAVE_BACK_PROFIT"
    elif best_after is not None and best_after >= MEANINGFUL_INDEX_MOVE_PERCENT and best_during < NO_FAVOURABLE_MOVE_PERCENT * 4:
        label = "RIGHT_DIRECTION_BAD_TIMING"
    else:
        label = "WRONG_DIRECTION"

    return TradeReview(
        **base,
        spot_at_entry=spot_entry,
        spot_at_exit=spot_exit,
        index_move_during_hold_percent=_signed_pct(direction, spot_entry, spot_exit),
        best_index_move_during_hold_percent=round(best_during, 3),
        index_move_after_exit_percent=move_after,
        best_index_move_after_exit_percent=round(best_after, 3) if best_after is not None else None,
        entry_position_in_day_range_percent=position,
        chased_extreme=chased,
        day_open=bars[0].open,
        day_close=bars[-1].close,
        label=label,
    )


def _closed_trades_on(db: Session, day: date_type) -> list[StrategyTrade]:
    # 30h lookback then an IST-date filter in Python -- SQLite doesn't
    # round-trip tzinfo, so a SQL date() on the UTC column can't be trusted
    # (same pattern every other "today" filter in this codebase uses).
    start_utc = datetime.combine(day, time(0, 0)) - timedelta(hours=30)
    rows = db.scalars(
        select(StrategyTrade).where(
            StrategyTrade.origin == AGENTIC_AI_ORIGIN,
            StrategyTrade.status == TradeStatus.CLOSED,
            StrategyTrade.exit_time >= start_utc,
        ).order_by(StrategyTrade.entry_time.asc())
    )
    return [t for t in rows if t.exit_time is not None and to_ist(t.exit_time).date() == day]


def _day_bars(db: Session, index_symbol: str, day: date_type) -> list[Bar]:
    return load_bars(
        db, index_symbol, ONE_MINUTE,
        start=datetime.combine(day, time(9, 15)),
        end=datetime.combine(day, time(15, 30)),
    )


def _template_lessons(reviews: list[TradeReview]) -> list[str]:
    lessons: list[str] = []
    counts: dict[str, int] = {}
    for r in reviews:
        counts[r.label] = counts.get(r.label, 0) + 1
    losers = [r for r in reviews if (r.pnl_percent or 0) <= 0]
    chased_losers = [r for r in losers if r.chased_extreme]
    if counts.get("WRONG_DIRECTION"):
        lessons.append(
            f"{counts['WRONG_DIRECTION']} trade(s) went against the index from entry and never recovered -- "
            "the setup read did not match how the market actually moved."
        )
    if counts.get("GAVE_BACK_PROFIT"):
        lessons.append(
            f"{counts['GAVE_BACK_PROFIT']} trade(s) were in profit first and gave it all back -- "
            "protecting an open gain mattered more than the entry."
        )
    if counts.get("RIGHT_DIRECTION_BAD_TIMING"):
        lessons.append(
            f"{counts['RIGHT_DIRECTION_BAD_TIMING']} losing trade(s) had the right direction, but the move came "
            "after the exit -- the entry was early, not wrong."
        )
    if counts.get("WIN_EXITED_EARLY"):
        lessons.append(
            f"{counts['WIN_EXITED_EARLY']} winning trade(s) were closed while the index kept moving the right way."
        )
    if chased_losers:
        lessons.append(
            f"{len(chased_losers)} loss(es) were entered right at an extreme of today's range "
            "(puts near the day's low or calls near the day's high)."
        )
    if not lessons and reviews:
        lessons.append("No clear mistake pattern -- the trades broadly matched how the index actually moved.")
    return lessons


_REVIEW_SYSTEM_PROMPT = (
    "You review an options-trading AI's closed trades after the market close, comparing each trade "
    "with how the underlying index actually moved on the chart. You are given numbers only -- never "
    "invent a figure that is not in them. All index moves are already signed in the trade's favour "
    "(positive = the index went the way the position needed). Write 2-4 short, specific lessons a "
    "trader could apply to a future setup, each naming the trade times it comes from. Do not write "
    "blanket rules like 'never buy puts' or 'always trade the trend' -- one day is a small sample. "
    "Respond only with JSON: {\"lessons\": [\"...\", \"...\"]}."
)


def _model_lessons(db: Session, payload: dict[str, Any]) -> tuple[Optional[list[str]], str, str]:
    # Lazy import: app.ai.agentic imports get_recent_lessons_text from this
    # module at load time, so the reverse import must happen at call time.
    from app.ai.agentic import _call_openai_qa, get_agentic_settings
    from app.ai.json_utils import extract_json_object

    settings = get_agentic_settings(db)
    if settings is None or not settings.enabled or not settings.api_key or not settings.qa_model:
        return None, "dummy", ""
    result = _call_openai_qa(
        settings,
        "Today's closed trades compared with the real index chart:\n\n"
        + json.dumps(payload, default=str, indent=2),
        system_prompt=_REVIEW_SYSTEM_PROMPT,
    )
    if not result.content:
        logger.info("[AGENTIC][REVIEW] Model call failed, using template lessons: %s", result.error)
        return None, "dummy", ""
    try:
        parsed = extract_json_object(result.content)
        lessons = [str(x).strip() for x in parsed.get("lessons", []) if str(x).strip()][:4]
    except Exception as exc:
        logger.info("[AGENTIC][REVIEW] Unparseable model lessons (%s), using template", exc)
        return None, "dummy", ""
    return (lessons or None), "openai", settings.qa_model


def run_trade_review(db: Session, report_date: Optional[date_type] = None) -> AIReport:
    """Reviews every Agentic AI trade closed on report_date (default: today
    IST) against the real index chart and persists the result. Re-running
    for the same date replaces that date's earlier review, so a manual
    re-run can never double-count a day in the lessons fed back."""
    if report_date is None:
        report_date = today_ist()
    trades = _closed_trades_on(db, report_date)
    bars_by_index: dict[str, list[Bar]] = {}
    reviews: list[TradeReview] = []
    for trade in trades:
        if trade.index_symbol not in bars_by_index:
            bars_by_index[trade.index_symbol] = _day_bars(db, trade.index_symbol, report_date)
        reviews.append(review_trade(trade, bars_by_index[trade.index_symbol]))

    label_counts: dict[str, int] = {}
    for r in reviews:
        label_counts[r.label] = label_counts.get(r.label, 0) + 1
    index_days = {
        symbol: {
            "open": bars[0].open,
            "close": bars[-1].close,
            "change_percent": round((bars[-1].close - bars[0].open) / bars[0].open * 100, 3),
        }
        for symbol, bars in bars_by_index.items() if bars
    }
    stats: dict[str, Any] = {
        "report_date": str(report_date),
        "trade_count": len(reviews),
        "label_counts": label_counts,
        "chased_extreme_count": sum(1 for r in reviews if r.chased_extreme),
        "chased_extreme_losses": sum(1 for r in reviews if r.chased_extreme and (r.pnl_percent or 0) <= 0),
        "index_days": index_days,
        "trades": [asdict(r) for r in reviews],
    }

    lessons: Optional[list[str]] = None
    provider, model = "dummy", ""
    if reviews:
        lessons, provider, model = _model_lessons(db, {
            "index_days": index_days, "label_counts": label_counts, "trades": stats["trades"],
        })
    if not lessons:
        lessons = _template_lessons(reviews)
    stats["lessons"] = lessons

    if reviews:
        lines = [f"Trade review for {report_date}: {len(reviews)} Agentic AI trade(s) compared with the index chart."]
        for symbol, day in index_days.items():
            lines.append(f"{symbol}: opened {day['open']:.2f}, closed {day['close']:.2f} ({day['change_percent']:+.2f}%).")
        for r in reviews:
            lines.append(f"- {r.entry_time}-{r.exit_time} {r.index_symbol} {r.signal} "
                         f"({(r.pnl_percent or 0):+.2f}%): {LABEL_TEXT.get(r.label, r.label)}"
                         + (" [entered at an extreme of today's range]" if r.chased_extreme else ""))
        lines.append("Lessons:")
        lines.extend(f"- {lesson}" for lesson in lessons)
        summary = "\n".join(lines)
    else:
        summary = f"No Agentic AI trades closed on {report_date} -- nothing to review."

    for old in db.scalars(select(AIReport).where(
        AIReport.report_type == ReportType.AGENTIC_TRADE_REVIEW,
        AIReport.period_end == report_date,
    )):
        db.delete(old)
    report = AIReport(
        report_type=ReportType.AGENTIC_TRADE_REVIEW,
        period_start=report_date,
        period_end=report_date,
        title=f"Agentic AI Trade Review -- {report_date}",
        summary_text=summary,
        stats_json=json.dumps(stats, default=str),
        provider=provider,
        model=model,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    log_event(db, "REPORT", f"{report.title} generated", "INFO",
              {"report_id": report.id, "report_type": ReportType.AGENTIC_TRADE_REVIEW})
    return report


def run_trade_review_job() -> None:
    """Scheduler entry point -- same shape as run_daily_log_job: skips a
    weekend/NSE holiday and never raises out of a scheduler tick."""
    from app.database import SessionLocal
    from app.signal_validation import trading_day_reason

    if trading_day_reason(to_ist(utc_now())) is not None:
        return
    with SessionLocal() as db:
        try:
            run_trade_review(db)
        except Exception:
            logger.exception("[AGENTIC][REVIEW] Trade review failed")


def get_recent_lessons_text(db: Session, today: date_type, limit: int = LESSON_LOOKBACK_REVIEWS) -> str:
    """The feedback half: a short block for the Orchestrator's prompt built
    from the last few reviews BEFORE today (today's own review doesn't exist
    until after the close anyway). Returns "" when there are none, so the
    prompt omits the section entirely rather than showing an empty header.

    A pattern is only called "repeating" once its label shows up on two or
    more separate days -- one day's market must not become a rule."""
    reports = list(db.scalars(
        select(AIReport).where(
            AIReport.report_type == ReportType.AGENTIC_TRADE_REVIEW,
            AIReport.period_end < today,
        ).order_by(AIReport.period_end.desc(), AIReport.id.desc()).limit(limit)
    ))
    parsed: list[tuple[date_type, dict[str, Any]]] = []
    for report in reports:
        try:
            stats = json.loads(report.stats_json or "{}")
        except (TypeError, ValueError):
            continue
        if stats.get("trade_count"):
            parsed.append((report.period_end, stats))
    if not parsed:
        return ""

    total_trades = sum(s["trade_count"] for _, s in parsed)
    totals: dict[str, int] = {}
    days_seen: dict[str, int] = {}
    for _, stats in parsed:
        for label, count in (stats.get("label_counts") or {}).items():
            totals[label] = totals.get(label, 0) + count
            days_seen[label] = days_seen.get(label, 0) + 1
    chased = sum(s.get("chased_extreme_count", 0) for _, s in parsed)
    chased_losses = sum(s.get("chased_extreme_losses", 0) for _, s in parsed)

    breakdown = ", ".join(f"{count} {label.lower().replace('_', ' ')}" for label, count in sorted(totals.items(), key=lambda kv: -kv[1]))
    lines = [
        f"Lessons from your own recent trades (last {len(parsed)} trading day(s), {total_trades} trades, "
        f"each reviewed after the close against the real index chart):",
        f"- Outcomes: {breakdown}.",
    ]
    if chased:
        lines.append(f"- {chased} entries were taken at an extreme of that day's range "
                     f"(puts near the low / calls near the high); {chased_losses} of them lost.")
    mistakes = ("WRONG_DIRECTION", "GAVE_BACK_PROFIT", "RIGHT_DIRECTION_BAD_TIMING", "WIN_EXITED_EARLY")
    repeating = [label for label in mistakes if days_seen.get(label, 0) >= 2]
    if repeating:
        lines.append("- Repeating on 2+ separate days: "
                     + "; ".join(LABEL_TEXT[label] for label in repeating) + ".")
    latest_day, latest = parsed[0]
    latest_lessons = [str(x) for x in (latest.get("lessons") or [])][:4]
    if latest_lessons:
        lines.append(f"- Most recent review ({latest_day}):")
        lines.extend(f"  - {lesson}" for lesson in latest_lessons)
    lines.append(
        "These are observations from a small sample, not rules. Use them to question a setup that looks "
        "like a past mistake and say so in your reasoning; do not refuse a direction just because it lost before."
    )
    return "\n".join(lines)
