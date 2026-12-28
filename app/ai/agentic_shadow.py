"""Paper-only shadow run of REWRITTEN Agentic AI entry and exit prompts
(24 Dec 2026), beside the current prompts, for a like-for-like comparison.

Asked for after the 258-trade review: every Agentic AI trade whose option
never reached +1% lost money (51 trades, -Rs 81,187) while the rest made
+Rs 92,166, and AI_DISCRETION_EXIT trades with a 1-3% peak lost Rs 18,548.
The rewritten prompts (copied verbatim from the review page, commit a2abbc3)
ask the Orchestrator to answer five true/false checks before any entry
(move not already spent, a fresh trigger, not choppy, no re-entry right after
a win, Technical agrees) and ask the exit check to cut a trade that has
never been green while the index moves against it.

WHAT THIS IS
  - Gated by AgenticAISettings.shadow_prompts_enabled (DEFAULT 0).
  - Runs inside the real agentic-ai-check cycle, AFTER the real exits and
    entries, reusing that cycle's News and Technical verdicts -- so it adds
    one Orchestrator call per eligible index per cycle and one exit call per
    open shadow position per cycle, nothing else.
  - Its positions live only in agentic_shadow_trades. It never creates a
    StrategyTrade, never calls app.live_orders.execute_entry or any
    order-placing method, and never touches risk locks, stats or Telegram.
  - It has its own slot per index (one open shadow position per index, and
    max_concurrent_positions across both, mirroring the real cap), so it can
    hold a position the real strategy doesn't and vice versa.

HOW EXITS ARE SIMULATED
  Each cycle, the open shadow contract's own 1-minute candles since entry
  are fetched (one quote-throttled get_candles call per open position) and
  replayed with the same mechanical rules a real Agentic AI trade gets from
  the 30s monitor: STOPLOSS, TARGET, the GIVEBACK_STOP and Agentic mid-range
  giveback trails (only when those PlatformSettings toggles are on), the
  15-minute AGENTIC_SCRATCH_EXIT, and the square-off. Within a bar the stop is
  checked before the target (adverse first) and before the bar's own high
  raises the giveback trail. If nothing fires, the rewritten exit prompt is
  asked at the latest bar's close. Known differences from a real trade: no
  slippage beyond app.trade_costs' default, 1-minute bars instead of 30s
  ticks, and the real daily-loss risk gate is not applied.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import agentic as agentic_module
from app.ai.agentic_prompt_log import attach_trade, call_label
from app.ai.recent_triggers import format_recent_activity
from app.ai.json_utils import extract_json_object
from app.db_models import AgenticAISettings, AgenticShadowTrade, IndexConfig
from app.market_context import format_trend_context
from app.market_data import ONE_MINUTE, Bar, parse_smartapi_row
from app.models import ExitReason, Signal
from app.platform import get_or_create_settings
from app.premium_model import days_to_expiry, symmetric_premium_percent
from app.time_utils import IST, to_ist, utc_now
from app.trade_costs import estimate_round_trip_cost

logger = logging.getLogger(__name__)

# Same values the 30s monitor applies to real Agentic AI trades
# (app.multi_strategy). Duplicated rather than imported from a private name.
_SCRATCH_WINDOW_MINUTES = 15
_SCRATCH_MFE_FLOOR_PERCENT = 1.0
_GIVEBACK_FLOOR_PERCENT = 12.0
_GIVEBACK_RATIO = 0.30

SHADOW_SYSTEM_PROMPT_ENTRY = """You decide whether to open ONE intraday Nifty/Bank Nifty option buy right now.
The position is closed automatically after 15 minutes if the option has not gained 1%, and has a fixed stop.
So the only question is: is a move of roughly 0.15% or more in the index, in one direction, likely to START within the next 10 minutes?
A direction that has already played out does not count.

Answer these checks first, each true/false, from the data shown only:
  move_not_spent: the last 30 min move in your direction is under 1 ATR AND price is not in the outer 15% of today's range in that direction
  fresh_trigger: something changed in the last 10 min (a level broken or held, OI shift, VWAP cross) - name it
  not_choppy: efficiency ratio is 0.3 or higher
  no_recent_win_reentry: no same-index, same-direction win closed in the last 30 min
  technical_supports: the Technical lean matches your direction
News only counts if it names a scheduled or concrete event from the last 60 minutes; never count it as extra agreement.

If any check is false, decision is NONE. Being flat costs nothing; a losing trade costs the premium plus about Rs 90 in charges.

Respond with JSON only:
{"checks": {"move_not_spent": bool, "fresh_trigger": bool, "not_choppy": bool, "no_recent_win_reentry": bool, "technical_supports": bool},
 "trigger": "one line naming the fresh trigger, or none",
 "decision": "BUY_CE" | "BUY_PE" | "NONE",
 "reasoning": "two sentences at most"}"""

# {stop_pct}/{target_pct} are filled per trade with str.replace, not
# str.format, because the JSON example below contains braces.
SHADOW_SYSTEM_PROMPT_EXIT = """You manage ONE open intraday option buy. Fixed rules already exist:
  - stop at {stop_pct}% below entry; target at {target_pct}% above
  - if the option has not been up 1% within 15 minutes of entry, it is closed automatically
  - everything is closed at 15:15
Decide EXIT or HOLD for the next 5 minutes only.

EXIT when either is true:
  A. The trade has never been green (peak under +1%) AND the index has moved against the trade since entry. Waiting for the 15-minute rule usually only makes this loss bigger.
  B. The trade has given back half or more of a peak of at least +3%, and nothing in the last 5 minutes shows the move resuming.
Otherwise HOLD. Do not exit a trade that is green and still near its peak.

Respond with JSON only:
{"rule": "A" | "B" | "none", "decision": "EXIT" | "HOLD", "reasoning": "one or two sentences with the numbers you used"}"""

CHECK_NAMES = ("move_not_spent", "fresh_trigger", "not_choppy", "no_recent_win_reentry", "technical_supports")


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ShadowEntryDecision:
    action: str  # BUY_CE / BUY_PE / NONE / ERROR
    checks: dict[str, Optional[bool]]
    trigger: str
    reasoning: str
    # True when the model said BUY but at least one check was false or
    # missing -- the prompt says that must be NONE, so the code enforces it.
    overridden_by_checks: bool = False


@dataclass(frozen=True)
class ShadowExitDecision:
    action: str  # EXIT / HOLD / ERROR
    rule: str
    reasoning: str


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    return None


def parse_shadow_entry(text: Optional[str]) -> ShadowEntryDecision:
    if not text:
        return ShadowEntryDecision("ERROR", {}, "", "No response text")
    try:
        data = json.loads(extract_json_object(text))
        if not isinstance(data, dict):
            return ShadowEntryDecision("ERROR", {}, "", "Invalid AI response (not a JSON object)")
        action = str(data.get("decision") or "").strip().upper()
        if action not in {"BUY_CE", "BUY_PE", "NONE"}:
            return ShadowEntryDecision("ERROR", {}, "", f"Unrecognised decision value {action!r}")
        raw_checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
        checks = {name: _as_bool(raw_checks.get(name)) for name in CHECK_NAMES}
        trigger = str(data.get("trigger") or "")
        reasoning = str(data.get("reasoning") or "")
        if action != "NONE" and not all(checks[name] is True for name in CHECK_NAMES):
            return ShadowEntryDecision("NONE", checks, trigger, reasoning, overridden_by_checks=True)
        return ShadowEntryDecision(action, checks, trigger, reasoning)
    except Exception as exc:
        return ShadowEntryDecision("ERROR", {}, "", f"Could not parse AI response ({type(exc).__name__}: {exc})")


def parse_shadow_exit(text: Optional[str]) -> ShadowExitDecision:
    if not text:
        return ShadowExitDecision("ERROR", "", "No response text")
    try:
        data = json.loads(extract_json_object(text))
        if not isinstance(data, dict):
            return ShadowExitDecision("ERROR", "", "Invalid AI response (not a JSON object)")
        action = str(data.get("decision") or "").strip().upper()
        if action not in {"EXIT", "HOLD"}:
            return ShadowExitDecision("ERROR", "", f"Unrecognised decision value {action!r}")
        return ShadowExitDecision(action, str(data.get("rule") or ""), str(data.get("reasoning") or ""))
    except Exception as exc:
        return ShadowExitDecision("ERROR", "", f"Could not parse AI response ({type(exc).__name__}: {exc})")


# --------------------------------------------------------------------------
# Prompt building
# --------------------------------------------------------------------------


def _fmt(value: Optional[float], spec: str = ".2f", suffix: str = "") -> str:
    return f"{value:{spec}}{suffix}" if value is not None else "unavailable"


def _in_atr(move_percent: Optional[float], spot: Optional[float], atr_value: Optional[float]) -> Optional[float]:
    if move_percent is None or not spot or not atr_value:
        return None
    return round(move_percent / 100 * spot / atr_value, 2)


def _range_position_percent(features: Any) -> Optional[float]:
    tc = getattr(features, "trend_context", None)
    if tc is None or tc.above_day_low_percent is None or tc.below_day_high_percent is None:
        return None
    total = tc.above_day_low_percent + tc.below_day_high_percent
    if total <= 0:
        return None
    return round(tc.above_day_low_percent / total * 100, 1)


def _trade_line(trade: AgenticShadowTrade, now_ist: datetime) -> str:
    entry = to_ist(trade.entry_time)
    entry_text = entry.strftime("%H:%M") if entry else "?"
    if trade.status == "OPEN":
        return f"{entry_text} {trade.index_symbol} {trade.signal} OPEN"
    result = "WIN" if (trade.net_pnl or 0) > 0 else "LOSS"
    return f"{entry_text} {trade.index_symbol} {trade.signal} {result} {_fmt(trade.pnl_percent, '+.2f', '%')} ({trade.exit_reason})"


def todays_shadow_trades(db: Session, now_ist: datetime) -> list[AgenticShadowTrade]:
    since = utc_now() - timedelta(hours=30)
    rows = db.scalars(
        select(AgenticShadowTrade).where(AgenticShadowTrade.entry_time >= since).order_by(AgenticShadowTrade.entry_time)
    )
    return [row for row in rows if (to_ist(row.entry_time) or now_ist).date() == now_ist.date()]


def build_shadow_entry_prompt(
    index: IndexConfig,
    figures: dict[str, Any],
    features: Any,
    technical_verdict: Any,
    news_verdict: Any,
    headlines_text: str,
    todays_trades: list[AgenticShadowTrade],
    now_ist: datetime,
    end_hm: tuple[int, int],
) -> str:
    name = index.display_name or index.symbol
    price = figures.get("price")
    end_dt = now_ist.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
    minutes_to_cutoff = max(0, int((end_dt - now_ist).total_seconds() // 60))
    change_abs, change_pct = figures.get("change_abs"), figures.get("change_percent")
    atr_value = getattr(features, "atr_value", None)
    lines = [
        f"Index: {name}",
        f"Time (IST): {now_ist.strftime('%H:%M')}; {minutes_to_cutoff} minutes to the {end_hm[0]:02d}:{end_hm[1]:02d} cutoff",
        f"Current price: {price}",
        "Change vs previous close: "
        + (f"{change_abs:+.2f} ({change_pct:+.2f}%)" if change_abs is not None and change_pct is not None else "unavailable"),
        "",
        agentic_module._format_verdict("Technical Agent lean", technical_verdict),
        "Technical raw numbers:",
    ]
    for minutes in (15, 30, 60):
        move = getattr(features, f"move_{minutes}m_percent", None)
        lines.append(
            f"  Move in last {minutes} min: {_fmt(move, '+.3f', '%')} ({_fmt(_in_atr(move, price, atr_value), '+.2f', ' ATR')})"
        )
    lines += [
        f"  5-min ATR(14): {_fmt(atr_value)} points",
        f"  Position in today's range: {_fmt(_range_position_percent(features), '.1f', '%')} (0% = day low, 100% = day high)",
        f"  Trend share of session: {_fmt(getattr(features, 'trend_duration_pct_of_session', None), '.1f', '%')}",
        f"  Efficiency ratio (last ~1 hr): {_fmt(getattr(features, 'chop_efficiency_ratio', None))}",
        f"  ADX: {_fmt(getattr(features, 'adx', None))}; EMA regime: {getattr(features, 'trend_regime', 'UNKNOWN')}",
        f"  VWAP: {_fmt(getattr(features, 'vwap', None))} ({getattr(features, 'vwap_relation', 'UNKNOWN')})",
        f"  Distance to previous-day high: {_fmt(getattr(features, 'dist_to_pdh', None))}; "
        f"to previous-day low: {_fmt(getattr(features, 'dist_to_pdl', None))}",
    ]
    flow = getattr(features, "flow", None)
    if flow is not None:
        lines.append(
            f"  Option chain: PCR {_fmt(flow.pcr)}, near-strike call OI change {_fmt(flow.call_oi_delta_percent, '+.1f', '%')}, "
            f"put OI change {_fmt(flow.put_oi_delta_percent, '+.1f', '%')} (over ~45 min)"
        )
    lines += ["", *format_recent_activity(getattr(features, "recent_activity", None))]
    today_line = format_trend_context(getattr(features, "trend_context", None))
    if today_line:
        lines += ["", today_line]
    lines += ["", agentic_module._format_verdict("News Agent lean", news_verdict)]
    if headlines_text:
        lines += ["Recent headlines (most recent first):", headlines_text]

    lines += ["", "Today's trades so far (this decision-maker's own):"]
    lines += [f"  {_trade_line(t, now_ist)}" for t in todays_trades] or ["  none"]
    last_exit = next(
        (t for t in reversed(todays_trades) if t.index_symbol == index.symbol and t.status == "CLOSED" and t.exit_time),
        None,
    )
    if last_exit is not None:
        minutes_since = int((now_ist - to_ist(last_exit.exit_time)).total_seconds() // 60)
        result = "WIN" if (last_exit.net_pnl or 0) > 0 else "LOSS"
        lines.append(f"Minutes since the last exit on this index: {minutes_since} ({last_exit.signal} {result})")
    else:
        lines.append("Minutes since the last exit on this index: no exit yet today")
    return "\n".join(lines) + "\n\nAnswer the checks, then respond with your decision."


def shadow_exit_system_prompt(trade: AgenticShadowTrade) -> str:
    stop_pct = round((trade.entry_price - trade.stoploss) / trade.entry_price * 100, 1) if trade.entry_price else 0
    target_pct = round((trade.target - trade.entry_price) / trade.entry_price * 100, 1) if trade.entry_price else 0
    return SHADOW_SYSTEM_PROMPT_EXIT.replace("{stop_pct}", f"{stop_pct}").replace("{target_pct}", f"{target_pct}")


def build_shadow_exit_prompt(
    trade: AgenticShadowTrade,
    current_premium: float,
    current_spot: Optional[float],
    now_ist: datetime,
    end_hm: tuple[int, int],
    technical_verdict: Any = None,
) -> str:
    entry_ist = to_ist(trade.entry_time)
    elapsed = (now_ist - entry_ist).total_seconds() / 60 if entry_ist else 0.0
    pnl = (current_premium - trade.entry_price) / trade.entry_price * 100 if trade.entry_price else 0.0
    peak = (trade.highest_price - trade.entry_price) / trade.entry_price * 100 if trade.entry_price else 0.0
    end_dt = now_ist.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
    favour = None
    if current_spot and trade.spot_at_entry:
        move = (current_spot - trade.spot_at_entry) / trade.spot_at_entry * 100
        favour = move if trade.option_type == "CE" else -move
    lines = [
        f"Position: {trade.signal} on {trade.index_symbol}, strike {trade.strike} {trade.option_type}",
        f"Entry premium: {trade.entry_price}; current premium: {current_premium}",
        f"Running P&L: {pnl:+.2f}%; peak P&L so far: {peak:+.2f}%",
        f"Stop price: {trade.stoploss}; target price: {trade.target}",
        f"Time open: {elapsed:.0f} minutes; minutes left in the 15-minute window: {max(0, 15 - int(elapsed))}",
        f"Minutes to the {end_hm[0]:02d}:{end_hm[1]:02d} close: {max(0, int((end_dt - now_ist).total_seconds() // 60))}",
        f"Index at entry: {_fmt(trade.spot_at_entry)}; index now: {_fmt(current_spot)}",
        f"Index move since entry in the trade's favour: {_fmt(favour, '+.3f', '%')}",
        agentic_module._format_verdict("Technical Agent lean now", technical_verdict),
    ]
    return "\n".join(lines) + "\n\nDecide EXIT or HOLD."


# --------------------------------------------------------------------------
# Mechanical exit simulation (pure)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GivebackConfig:
    giveback_enabled: bool = False
    midrange_enabled: bool = False
    midrange_floor_percent: float = 2.0
    midrange_ratio: float = 0.60


@dataclass
class ReplayResult:
    highest: float
    lowest: float
    exit_price: Optional[float] = None
    exit_reason: Optional[str] = None
    exit_ts: Optional[datetime] = None
    last_close: Optional[float] = None
    bars_used: int = 0
    notes: list[str] = field(default_factory=list)


def replay_mechanical(
    entry_price: float,
    stoploss: float,
    target: float,
    entry_ts: datetime,
    bars: list[Bar],
    end_hm: tuple[int, int],
    giveback: GivebackConfig = GivebackConfig(),
) -> ReplayResult:
    """Walk the contract's 1-minute bars after the entry minute and return
    the first mechanical exit, or none. entry_ts and bar timestamps are
    naive IST. The bar containing the entry instant is skipped, since part
    of it traded before the position existed."""
    entry_minute = entry_ts.replace(second=0, microsecond=0)
    result = ReplayResult(highest=entry_price, lowest=entry_price)
    for bar in sorted(bars, key=lambda b: b.ts_ist):
        if bar.ts_ist <= entry_minute:
            continue
        result.bars_used += 1
        mfe = (result.highest - entry_price) / entry_price * 100 if entry_price else 0.0
        operative, reason = stoploss, ExitReason.STOPLOSS.value
        if giveback.giveback_enabled and mfe >= _GIVEBACK_FLOOR_PERCENT:
            level = result.highest - _GIVEBACK_RATIO * (result.highest - entry_price)
            if level > operative:
                operative, reason = level, ExitReason.GIVEBACK_STOP.value
        if giveback.midrange_enabled and mfe >= giveback.midrange_floor_percent:
            level = result.highest - giveback.midrange_ratio * (result.highest - entry_price)
            if level > operative:
                operative, reason = level, ExitReason.AGENTIC_MIDRANGE_GIVEBACK_STOP.value
        if bar.low <= operative:
            result.exit_price = round(min(bar.open, operative), 2)
            result.exit_reason, result.exit_ts = reason, bar.ts_ist
            return result
        if bar.high >= target:
            result.exit_price = round(max(bar.open, target), 2)
            result.exit_reason, result.exit_ts = ExitReason.TARGET.value, bar.ts_ist
            return result
        result.highest = max(result.highest, bar.high)
        result.lowest = min(result.lowest, bar.low)
        result.last_close = bar.close
        bar_end = bar.ts_ist + timedelta(minutes=1)
        elapsed = (bar_end - entry_ts).total_seconds() / 60
        mfe = (result.highest - entry_price) / entry_price * 100 if entry_price else 0.0
        if elapsed >= _SCRATCH_WINDOW_MINUTES and bar.close < entry_price and mfe < _SCRATCH_MFE_FLOOR_PERCENT:
            result.exit_price = round(bar.close, 2)
            result.exit_reason, result.exit_ts = ExitReason.AGENTIC_SCRATCH_EXIT.value, bar_end
            return result
        if (bar_end.hour, bar_end.minute) >= end_hm:
            result.exit_price = round(bar.close, 2)
            result.exit_reason, result.exit_ts = ExitReason.TIME_EXIT.value, bar_end
            return result
    return result


# --------------------------------------------------------------------------
# Opening and closing shadow positions
# --------------------------------------------------------------------------


def _open_shadow_trades(db: Session) -> list[AgenticShadowTrade]:
    return list(db.scalars(select(AgenticShadowTrade).where(AgenticShadowTrade.status == "OPEN")))


def close_shadow_trade(
    db: Session, trade: AgenticShadowTrade, exit_price: float, reason: str,
    exit_time: Optional[datetime] = None, reasoning: Optional[str] = None,
) -> None:
    trade.status = "CLOSED"
    trade.exit_price = round(exit_price, 2)
    trade.exit_reason = reason
    trade.exit_time = exit_time or utc_now()
    trade.exit_reasoning = reasoning
    trade.profit_loss = round((exit_price - trade.entry_price) * trade.quantity, 2)
    trade.pnl_percent = round((exit_price - trade.entry_price) / trade.entry_price * 100, 2) if trade.entry_price else 0.0
    trade.estimated_cost = estimate_round_trip_cost(trade.entry_price, exit_price, trade.quantity).total
    trade.net_pnl = round(trade.profit_loss - trade.estimated_cost, 2)
    db.commit()
    logger.info(
        "[AGENTIC_AI][SHADOW] %s %s closed %s at %.2f (%.2f%%, net %.2f)",
        trade.index_symbol, trade.signal, reason, exit_price, trade.pnl_percent, trade.net_pnl,
    )


def open_shadow_trade(
    db: Session,
    index: IndexConfig,
    action: str,
    decision: ShadowEntryDecision,
    settings: AgenticAISettings,
    smartapi: Any,
    option_finder: Any,
    spot: Optional[float],
) -> Optional[AgenticShadowTrade]:
    """Same contract choice, stop/target and sizing as
    app.ai.agentic.open_agentic_trade, written to agentic_shadow_trades
    only. No order of any kind is placed."""
    signal = Signal.BUY_CE if action == "BUY_CE" else Signal.BUY_PE
    try:
        contract = option_finder.find_atm_contract(signal, index, 0, min_dte=agentic_module._MIN_DTE_TO_TRADE)
        entry_price = smartapi.get_ltp(contract.exchange, contract.tradingsymbol, contract.symboltoken)
    except Exception as exc:
        logger.info("[AGENTIC_AI][SHADOW] %s: could not resolve contract/price (%s)", index.symbol, exc)
        return None
    if not entry_price:
        return None
    dte = days_to_expiry(contract.expiry, to_ist(utc_now()).date())
    stop_percent, _ = symmetric_premium_percent(settings.nominal_stop_percent, index.symbol, contract.option_type, dte)
    target_percent, _ = symmetric_premium_percent(settings.nominal_target_percent, index.symbol, contract.option_type, dte)
    stoploss = round(entry_price * (1 - stop_percent / 100), 2)
    target = round(entry_price * (1 + target_percent / 100), 2)
    lots = agentic_module.compute_position_size(
        settings.account_capital_rupees, settings.max_risk_percent_per_trade, entry_price, stoploss, contract.lot_size,
    )
    if lots <= 0:
        lots = agentic_module._MIN_LOTS_PAPER_FLOOR
    trade = AgenticShadowTrade(
        shadow_trade_id=uuid4().hex,
        index_symbol=index.symbol,
        signal=signal.value,
        exchange=contract.exchange,
        tradingsymbol=contract.tradingsymbol,
        symboltoken=contract.symboltoken,
        strike=contract.strike,
        expiry=str(contract.expiry) if contract.expiry is not None else None,
        option_type=contract.option_type,
        quantity=lots * contract.lot_size,
        entry_time=utc_now(),
        entry_price=round(entry_price, 2),
        spot_at_entry=spot,
        stoploss=stoploss,
        target=target,
        highest_price=round(entry_price, 2),
        lowest_price=round(entry_price, 2),
        status="OPEN",
        entry_reasoning=decision.reasoning,
        entry_trigger=decision.trigger,
    )
    db.add(trade)
    db.commit()
    logger.info("[AGENTIC_AI][SHADOW] opened %s on %s @ %.2f (trigger: %s)", signal.value, index.symbol, entry_price, decision.trigger)
    return trade


def _fetch_option_bars(smartapi: Any, trade: AgenticShadowTrade, now_ist: datetime) -> list[Bar]:
    entry_ist = to_ist(trade.entry_time)
    rows = smartapi.get_candles(
        exchange=trade.exchange,
        symboltoken=trade.symboltoken,
        interval=ONE_MINUTE,
        from_dt=entry_ist.strftime("%Y-%m-%d %H:%M"),
        to_dt=now_ist.strftime("%Y-%m-%d %H:%M"),
    )
    return [parse_smartapi_row(row) for row in rows or []]


def manage_shadow_exits(
    db: Session,
    settings: AgenticAISettings,
    smartapi: Any,
    figures_by_symbol: dict[str, dict[str, Any]],
    now_ist: datetime,
    end_hm: tuple[int, int],
    is_severe: bool,
    technical_verdicts_by_index: dict[str, Any],
) -> None:
    platform = get_or_create_settings(db)
    giveback = GivebackConfig(
        giveback_enabled=bool(getattr(platform, "giveback_ratio_stop_enabled", False)),
        midrange_enabled=bool(getattr(platform, "agentic_midrange_giveback_enabled", False)),
        midrange_floor_percent=float(getattr(platform, "agentic_midrange_giveback_floor_percent", 2.0) or 2.0),
        midrange_ratio=float(getattr(platform, "agentic_midrange_giveback_ratio", 0.60) or 0.60),
    )
    for trade in _open_shadow_trades(db):
        try:
            try:
                bars = _fetch_option_bars(smartapi, trade, now_ist)
            except Exception as exc:
                logger.info("[AGENTIC_AI][SHADOW] %s: candle fetch failed (%s)", trade.shadow_trade_id, exc)
                bars = []
            entry_ist = to_ist(trade.entry_time).replace(tzinfo=None)
            replay = replay_mechanical(trade.entry_price, trade.stoploss, trade.target, entry_ist, bars, end_hm, giveback)
            trade.highest_price = round(max(trade.highest_price, replay.highest), 2)
            trade.lowest_price = round(min(trade.lowest_price, replay.lowest), 2)
            if replay.exit_reason is not None:
                # Bar times are naive IST; the DB stores UTC like every other trade.
                exit_time = (
                    replay.exit_ts.replace(tzinfo=IST).astimezone(timezone.utc) if replay.exit_ts else None
                )
                close_shadow_trade(db, trade, replay.exit_price, replay.exit_reason, exit_time=exit_time)
                continue

            current = replay.last_close
            if current is None:
                try:
                    current = smartapi.get_ltp(trade.exchange, trade.tradingsymbol, trade.symboltoken)
                except Exception:
                    current = None
            if not current:
                db.commit()
                continue

            if is_severe:
                close_shadow_trade(db, trade, current, ExitReason.NEWS_KILL_SWITCH.value)
                continue
            if (now_ist.hour, now_ist.minute) >= end_hm:
                close_shadow_trade(db, trade, current, ExitReason.TIME_EXIT.value)
                continue

            spot = (figures_by_symbol.get(trade.index_symbol) or {}).get("price")
            user_prompt = build_shadow_exit_prompt(
                trade, current, spot, now_ist, end_hm, technical_verdicts_by_index.get(trade.index_symbol),
            )
            with call_label(
                "EXIT", variant="SHADOW", index_symbol=trade.index_symbol,
                shadow_trade_id=trade.shadow_trade_id, system_prompt_name="SHADOW_EXIT",
            ):
                raw = agentic_module._call_openai_live(settings, shadow_exit_system_prompt(trade), user_prompt)
            if raw.error:
                logger.info("[AGENTIC_AI][SHADOW] %s exit call failed: %s", trade.shadow_trade_id, raw.error)
                db.commit()
                continue
            parsed = parse_shadow_exit(raw.content)
            if parsed.action == "EXIT":
                close_shadow_trade(
                    db, trade, current, ExitReason.AI_DISCRETION_EXIT.value,
                    reasoning=f"rule {parsed.rule}: {parsed.reasoning}",
                )
            else:
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("[AGENTIC_AI][SHADOW] exit management failed for %s", trade.shadow_trade_id)


def run_shadow_cycle(
    db: Session,
    settings: AgenticAISettings,
    smartapi: Any,
    option_finder: Any,
    indexes: list[IndexConfig],
    figures_by_symbol: dict[str, dict[str, Any]],
    now_ist: datetime,
    *,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    is_severe: bool,
    headlines_text: str,
    news_verdict: Any,
    technical_verdicts_by_index: dict[str, Any],
    technical_features_by_index: dict[str, Any],
) -> None:
    """One shadow cycle: manage open shadow positions, then consider new
    shadow entries with the same eligibility as a real entry (severe news,
    the Nifty pause, a live price, a usable Technical verdict, the entry
    window, one position per index, the max-concurrent cap)."""
    manage_shadow_exits(db, settings, smartapi, figures_by_symbol, now_ist, end_hm, is_severe, technical_verdicts_by_index)

    if is_severe or not (start_hm <= (now_ist.hour, now_ist.minute) < end_hm):
        return

    for index in indexes:
        try:
            if agentic_module._entries_paused_for_index(settings, index.symbol):
                continue
            open_now = _open_shadow_trades(db)
            if any(t.index_symbol == index.symbol for t in open_now):
                continue
            if len(open_now) >= max(1, int(settings.max_concurrent_positions or 1)):
                continue
            figures = figures_by_symbol.get(index.symbol)
            verdict = technical_verdicts_by_index.get(index.symbol)
            features = technical_features_by_index.get(index.symbol)
            if not figures or figures.get("price") is None or verdict is None or verdict.lean == "ERROR" or features is None:
                continue
            user_prompt = build_shadow_entry_prompt(
                index, figures, features, verdict, news_verdict, headlines_text,
                todays_shadow_trades(db, now_ist), now_ist, end_hm,
            )
            with call_label(
                "ORCHESTRATOR", variant="SHADOW", index_symbol=index.symbol, system_prompt_name="SHADOW_ORCHESTRATOR",
            ):
                raw = agentic_module._call_openai_live(settings, SHADOW_SYSTEM_PROMPT_ENTRY, user_prompt)
            if raw.error:
                logger.info("[AGENTIC_AI][SHADOW] %s orchestrator call failed: %s", index.symbol, raw.error)
                continue
            parsed = parse_shadow_entry(raw.content)
            logger.info(
                "[AGENTIC_AI][SHADOW] %s -> %s%s", index.symbol, parsed.action,
                " (BUY overridden: a check was false)" if parsed.overridden_by_checks else "",
            )
            if parsed.action not in {"BUY_CE", "BUY_PE"}:
                continue
            trade = open_shadow_trade(
                db, index, parsed.action, parsed, settings, smartapi, option_finder, figures.get("price"),
            )
            if trade is not None:
                attach_trade(raw.log_id, shadow_trade_id=trade.shadow_trade_id)
        except Exception:
            db.rollback()
            logger.exception("[AGENTIC_AI][SHADOW] entry check failed for %s", index.symbol)
