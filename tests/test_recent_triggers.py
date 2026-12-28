from __future__ import annotations

from datetime import datetime

from app.ai.recent_triggers import compute_recent_activity, format_recent_activity
from app.market_context import Levels
from app.market_data import Bar

DAY = datetime(2026, 12, 28)


def _bar(hh, mm, o, h, l, c, v=0.0, day=DAY) -> Bar:
    return Bar(day.replace(hour=hh, minute=mm), o, h, l, c, v)


def _flat(start_mm, end_mm, price, hh=13):
    return [_bar(hh, m, price, price + 2, price - 2, price) for m in range(start_mm, end_mm)]


NOW = DAY.replace(hour=13, minute=12)


def test_none_without_a_bar_before_the_window():
    bars = _flat(5, 12, 63000)  # all inside the 13:02-13:12 window
    assert compute_recent_activity(bars, 63000, NOW) is None
    assert "unavailable" in format_recent_activity(None)[0]


def test_flat_window_reports_no_trigger():
    bars = _flat(0, 13, 63000)
    activity = compute_recent_activity(bars, 63000, NOW, Levels(previous_day_high=63500, previous_day_low=62500))
    lines = format_recent_activity(activity)
    assert activity.level_events == ()
    assert any("none broken or tested" in line for line in lines)
    assert any("VWAP cross: unavailable" in line for line in lines)
    assert any("OI over the last 10 min: unavailable" in line for line in lines)


def test_close_above_previous_day_high_is_a_break_and_holding():
    bars = _flat(0, 6, 63180) + [_bar(13, 6, 63185, 63230, 63180, 63220), _bar(13, 7, 63220, 63240, 63210, 63230)]
    activity = compute_recent_activity(bars, 63235, NOW, Levels(previous_day_high=63200))
    event = next(e for e in activity.level_events if e.name == "previous-day high")
    assert event.kind == "broke above" and event.at.minute == 6 and event.holding
    assert any("broke above previous-day high 63,200.00 at 13:06; still holding" in line
               for line in format_recent_activity(activity))


def test_wick_through_a_level_is_not_a_break_and_a_bounce_is_a_hold():
    bars = _flat(0, 6, 63150) + [_bar(13, 6, 63155, 63230, 63150, 63160)]
    activity = compute_recent_activity(bars, 63190, NOW, Levels(previous_day_high=63200))
    assert not any(e.name == "previous-day high" for e in activity.level_events)  # no bounce yet
    bounced = compute_recent_activity(bars, 63120, NOW, Levels(previous_day_high=63200))
    event = next(e for e in bounced.level_events if e.name == "previous-day high")
    assert event.kind == "held below"
    assert any("held below previous-day high 63,200.00 at 13:06" in line for line in format_recent_activity(bounced))


def test_chop_next_to_todays_high_is_not_a_hold():
    bars = _flat(0, 13, 63000)  # every bar's wick tags the same high
    activity = compute_recent_activity(bars, 63000, NOW)
    assert activity.level_events == ()


def test_break_that_failed_says_back_through_it():
    bars = _flat(0, 6, 63180) + [_bar(13, 6, 63185, 63230, 63180, 63220), _bar(13, 8, 63220, 63222, 63170, 63175)]
    activity = compute_recent_activity(bars, 63175, NOW, Levels(previous_day_high=63200))
    event = next(e for e in activity.level_events if e.name == "previous-day high")
    assert event.kind == "broke above" and not event.holding
    assert any("now back through it" in line for line in format_recent_activity(activity))


def test_new_session_high_counts_against_todays_earlier_high():
    bars = _flat(0, 4, 63000) + [_bar(13, 6, 63000, 63060, 63000, 63050)]
    activity = compute_recent_activity(bars, 63050, NOW)
    assert any(e.name == "today's earlier high" and e.kind == "broke above" for e in activity.level_events)


def test_opening_range_only_once_complete():
    bars = _flat(0, 6, 62990) + [_bar(13, 7, 62990, 63020, 62990, 63010)]
    incomplete = compute_recent_activity(bars, 63010, NOW, Levels(opening_range_high=63000, opening_range_complete=False))
    complete = compute_recent_activity(bars, 63010, NOW, Levels(opening_range_high=63000, opening_range_complete=True))
    assert not any(e.name == "opening-range high" for e in incomplete.level_events)
    assert any(e.name == "opening-range high" and e.kind == "broke above" for e in complete.level_events)


def test_futures_vwap_cross_uses_futures_own_vwap():
    index_bars = _flat(0, 13, 63000)
    # Futures sit ~250 points above spot (the basis); price below its own VWAP
    # until 13:07, then closes above it.
    futures = [_bar(13, m, 63260, 63262, 63258, 63250 if m < 7 else 63275, v=100) for m in range(0, 13)]
    activity = compute_recent_activity(index_bars, 63000, NOW, futures_bars=futures)
    assert activity.vwap_cross == "UP" and activity.vwap_cross_at.minute == 7 and activity.vwap_side_now == "ABOVE"
    assert any("futures crossed above their session VWAP at 13:07; now above" in line
               for line in format_recent_activity(activity))


def test_no_vwap_cross_reports_the_side():
    futures = [_bar(13, m, 63260, 63262, 63258, 63250, v=100) for m in range(0, 13)]
    activity = compute_recent_activity(_flat(0, 13, 63000), 63000, NOW, futures_bars=futures)
    assert activity.vwap_cross is None and activity.vwap_side_now == "BELOW"


def test_moves_and_ten_minute_oi():
    class Flow:
        call_oi_delta_percent = -4.2
        put_oi_delta_percent = 3.1

    bars = _flat(0, 3, 63000) + [_bar(13, 7, 63000, 63050, 63000, 63050)]
    activity = compute_recent_activity(bars, 63063, NOW, flow_10m=Flow())
    assert activity.move_10m_percent == 0.1 and activity.move_5m_percent == 0.021
    assert any("nearest call above spot -4.2%, nearest put below spot +3.1%" in line
               for line in format_recent_activity(activity))


def test_other_days_bars_are_ignored():
    yesterday = DAY.replace(day=24)
    bars = [_bar(13, m, 70000, 70000, 70000, 70000, day=yesterday) for m in range(0, 13)] + _flat(5, 13, 63000)
    assert compute_recent_activity(bars, 63000, NOW) is None
