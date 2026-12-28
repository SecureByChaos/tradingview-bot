"""What changed in the last ~10 minutes, as plain facts, for the rewritten
(shadow) Agentic AI entry prompt. Pure functions, no DB or broker access.

WHY THIS EXISTS (28 Dec 2026)
-----------------------------
The rewritten Orchestrator prompt (app.ai.agentic_shadow) only allows a buy
when ``fresh_trigger`` is true: "something changed in the last 10 min (a
level broken or held, OI shift, VWAP cross)". Its first real day logged 63
entry checks and fresh_trigger was false on every one, with the model
repeatedly answering that no such change "is shown". It was right: the
prompt only carried snapshots -- spot vs VWAP now, distance to the
previous-day high/low now, 15/30/60-minute moves, and a 45-minute OI change
-- so a cross, a break or a 10-minute OI shift could never be seen and the
shadow could never buy. This module computes those facts from the 1-minute
candles the Technical features already load, so the model can name a real
trigger or correctly say there is none.

DEFINITIONS (reasoned starting points, not backtested)
------------------------------------------------------
Window: the reference is the last same-day 1-minute bar at or before
now - 10 min (the same convention as agentic._recent_move_percent); window
bars are the same-day bars after it, up to now.

Level break: the reference close was on one side of a level and a window
bar CLOSED on the other side (a wick alone does not count). "Holding" means
the current price is still on the new side.
Level held: the reference close was clearly on one side (more than
LEVEL_TOUCH_BAND_PERCENT away), a window bar's wick came within that band of
the level, no window bar closed through it, and the current price has
bounced at least HOLD_BOUNCE_PERCENT back off it.
Levels: previous-day high/low, opening-range high/low once 09:15-09:45 is
complete, and today's high/low as they stood at the reference bar (so a
new session high inside the window shows up as a break of the earlier one).

VWAP cross: measured on the near-month futures against ITS OWN running
session VWAP. Not spot vs futures VWAP: futures trade at a premium or
discount to spot, so comparing the two would show crosses that are only
the basis.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence

WINDOW_MINUTES = 10
LEVEL_TOUCH_BAND_PERCENT = 0.05
# A "held" test only counts once price has bounced at least this far back off
# the level, and only if the reference close was not already sitting on it --
# otherwise ordinary chop next to today's high/low reads as a trigger.
HOLD_BOUNCE_PERCENT = 0.10


@dataclass(frozen=True)
class LevelEvent:
    name: str
    level: float
    kind: str  # "broke above" / "broke below" / "held above" / "held below"
    at: datetime  # naive IST bar time
    holding: bool


@dataclass(frozen=True)
class RecentActivity:
    window_start: datetime
    window_end: datetime
    bars_in_window: int
    move_5m_percent: Optional[float]
    move_10m_percent: Optional[float]
    vwap_side_now: str  # ABOVE / BELOW / UNKNOWN (futures vs its own VWAP)
    vwap_cross: Optional[str]  # UP / DOWN / None
    vwap_cross_at: Optional[datetime]
    level_events: tuple[LevelEvent, ...]
    call_oi_delta_percent: Optional[float] = None
    put_oi_delta_percent: Optional[float] = None


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None)


def _move_percent(today: Sequence[Any], price: float, now: datetime, minutes: int) -> Optional[float]:
    cutoff = now - timedelta(minutes=minutes)
    reference = None
    for bar in today:
        if bar.ts_ist > cutoff:
            break
        reference = bar.close
    if not reference or not price:
        return None
    return round((price - reference) / reference * 100, 3)


def _split(bars: Sequence[Any], now: datetime, minutes: int) -> tuple[Optional[Any], list[Any], list[Any]]:
    """(reference bar, same-day bars up to and including it, window bars)."""
    cutoff = now - timedelta(minutes=minutes)
    today = sorted((b for b in bars if b.ts_ist.date() == now.date() and b.ts_ist <= now), key=lambda b: b.ts_ist)
    before = [b for b in today if b.ts_ist <= cutoff]
    window = [b for b in today if b.ts_ist > cutoff]
    return (before[-1] if before else None), before, window


def _level_event(name: str, level: float, ref_close: float, window: list[Any], price: float) -> Optional[LevelEvent]:
    if not level:
        return None
    band = level * LEVEL_TOUCH_BAND_PERCENT / 100
    bounce = level * HOLD_BOUNCE_PERCENT / 100
    can_hold = abs(ref_close - level) > band
    if ref_close <= level:
        crossed = next((b for b in window if b.close > level), None)
        if crossed is not None:
            return LevelEvent(name, level, "broke above", crossed.ts_ist, price > level)
        touched = next((b for b in window if b.high >= level - band), None)
        if touched is not None and can_hold and level - price >= bounce:
            return LevelEvent(name, level, "held below", touched.ts_ist, True)
    if ref_close >= level:
        crossed = next((b for b in window if b.close < level), None)
        if crossed is not None:
            return LevelEvent(name, level, "broke below", crossed.ts_ist, price < level)
        touched = next((b for b in window if b.low <= level + band), None)
        if touched is not None and can_hold and price - level >= bounce:
            return LevelEvent(name, level, "held above", touched.ts_ist, True)
    return None


def _vwap_cross(futures_bars: Sequence[Any], now: datetime, minutes: int) -> tuple[str, Optional[str], Optional[datetime]]:
    today = sorted((b for b in futures_bars if b.ts_ist.date() == now.date() and b.ts_ist <= now), key=lambda b: b.ts_ist)
    cutoff = now - timedelta(minutes=minutes)
    pv = vol = 0.0
    side: Optional[int] = None
    ref_side: Optional[int] = None
    cross: Optional[str] = None
    cross_at: Optional[datetime] = None
    for bar in today:
        pv += (bar.high + bar.low + bar.close) / 3 * (bar.volume or 0)
        vol += bar.volume or 0
        if vol <= 0:
            continue
        vwap = pv / vol
        new_side = 1 if bar.close > vwap else -1 if bar.close < vwap else side
        if bar.ts_ist > cutoff and side is not None and new_side is not None and new_side != side:
            cross, cross_at = ("UP" if new_side > 0 else "DOWN"), bar.ts_ist
        side = new_side
        if bar.ts_ist <= cutoff:
            ref_side = side
    if side is None:
        return "UNKNOWN", None, None
    if ref_side is None and cross is None:
        # No bar before the window: a "cross" would only be the first bar
        # settling relative to a one-bar VWAP, not a real change.
        return ("ABOVE" if side > 0 else "BELOW"), None, None
    return ("ABOVE" if side > 0 else "BELOW"), cross, cross_at


def compute_recent_activity(
    bars_1m: Sequence[Any],
    spot: float,
    now_ist: datetime,
    levels: Any = None,
    futures_bars: Sequence[Any] = (),
    flow_10m: Any = None,
    minutes: int = WINDOW_MINUTES,
) -> Optional[RecentActivity]:
    """None when today has no 1-minute bar before the window (early in the
    session, or a candle gap) -- nothing to compare against."""
    now = _naive(now_ist)
    reference, before, window = _split(bars_1m, now, minutes)
    if reference is None:
        return None
    today = before + window
    price = spot or (window[-1].close if window else reference.close)

    candidates: list[tuple[str, Optional[float]]] = []
    if levels is not None:
        candidates += [
            ("previous-day high", getattr(levels, "previous_day_high", None)),
            ("previous-day low", getattr(levels, "previous_day_low", None)),
        ]
        if getattr(levels, "opening_range_complete", False):
            candidates += [
                ("opening-range high", getattr(levels, "opening_range_high", None)),
                ("opening-range low", getattr(levels, "opening_range_low", None)),
            ]
    candidates += [
        ("today's earlier high", max(b.high for b in before)),
        ("today's earlier low", min(b.low for b in before)),
    ]
    events = []
    for name, level in candidates:
        event = _level_event(name, float(level), reference.close, window, price) if level else None
        if event is not None:
            events.append(event)
    events.sort(key=lambda e: e.at)

    vwap_side, cross, cross_at = _vwap_cross(futures_bars, now, minutes) if futures_bars else ("UNKNOWN", None, None)
    return RecentActivity(
        window_start=now - timedelta(minutes=minutes),
        window_end=now,
        bars_in_window=len(window),
        move_5m_percent=_move_percent(today, price, now, 5),
        move_10m_percent=_move_percent(today, price, now, minutes),
        vwap_side_now=vwap_side,
        vwap_cross=cross,
        vwap_cross_at=cross_at,
        level_events=tuple(events),
        call_oi_delta_percent=getattr(flow_10m, "call_oi_delta_percent", None),
        put_oi_delta_percent=getattr(flow_10m, "put_oi_delta_percent", None),
    )


def _pct(value: Optional[float]) -> str:
    return f"{value:+.3f}%" if value is not None else "unavailable"


def format_recent_activity(activity: Optional[RecentActivity]) -> list[str]:
    """Plain lines for the shadow entry prompt. Always says something, so a
    missing reading is never mistaken for 'nothing happened'."""
    if activity is None:
        return ["Last 10 minutes: unavailable (no 1-minute candle from before the window today)"]
    start, end = activity.window_start.strftime("%H:%M"), activity.window_end.strftime("%H:%M")
    lines = [
        f"Last 10 minutes ({start}-{end} IST, from 1-minute candles):",
        f"  Index move: last 5 min {_pct(activity.move_5m_percent)}, last 10 min {_pct(activity.move_10m_percent)}",
    ]
    if activity.vwap_side_now == "UNKNOWN":
        lines.append("  VWAP cross: unavailable (no futures volume)")
    elif activity.vwap_cross is not None:
        direction = "above" if activity.vwap_cross == "UP" else "below"
        lines.append(
            f"  VWAP cross: futures crossed {direction} their session VWAP at {activity.vwap_cross_at:%H:%M}; "
            f"now {activity.vwap_side_now.lower()}"
        )
    else:
        lines.append(f"  VWAP cross: none in the window (futures {activity.vwap_side_now.lower()} their session VWAP)")
    if activity.level_events:
        for event in activity.level_events:
            status = "" if event.kind.startswith("held") else ("; still holding" if event.holding else "; now back through it")
            lines.append(f"  Level: {event.kind} {event.name} {event.level:,.2f} at {event.at:%H:%M}{status}")
    else:
        lines.append("  Levels: none broken or tested (previous-day, opening-range and today's earlier high/low)")
    if activity.call_oi_delta_percent is None and activity.put_oi_delta_percent is None:
        lines.append("  Option-chain OI over the last 10 min: unavailable")
    else:
        call = f"{activity.call_oi_delta_percent:+.1f}%" if activity.call_oi_delta_percent is not None else "unavailable"
        put = f"{activity.put_oi_delta_percent:+.1f}%" if activity.put_oi_delta_percent is not None else "unavailable"
        lines.append(f"  Option-chain OI over the last 10 min: nearest call above spot {call}, nearest put below spot {put}")
    return lines
