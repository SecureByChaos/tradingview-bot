"""compute_trend_context / format_trend_context (9 Dec 2026) and their wiring
into both AI agents' prompts."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.market_context import compute_trend_context, format_trend_context
from app.market_data import Bar

TODAY = date(2026, 12, 9)


def _day(d: date, closes: list[float], start=(9, 15)) -> list[Bar]:
    t0 = datetime(d.year, d.month, d.day, *start)
    return [Bar(t0 + timedelta(minutes=i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]


def _history(closes_by_day: list[float]) -> list[Bar]:
    bars = []
    for i, close in enumerate(closes_by_day):
        d = TODAY - timedelta(days=len(closes_by_day) - i)
        bars += _day(d, [close - 5, close])
    return bars


def test_gap_down_then_recovery_reads_as_climbing_off_the_low():
    # The 9 Dec shape: open, dip 140 points, then climb above the open.
    closes = [64234 - i for i in range(0, 140)] + [64094 + i for i in range(0, 202)]
    tc = compute_trend_context(_day(TODAY, closes), spot=closes[-1], today=TODAY)
    assert tc.day_open == 64234
    assert tc.change_from_open_percent > 0
    assert tc.above_day_low_percent > 0.25
    assert tc.last_hour_change_percent > 0


def test_last_hour_is_none_before_an_hour_of_bars():
    tc = compute_trend_context(_day(TODAY, [100.0] * 30), spot=100.0, today=TODAY)
    assert tc.last_hour_change_percent is None
    assert tc.change_from_open_percent == 0.0


def test_multi_day_trend_up_down_and_sideways():
    up = compute_trend_context(_history([100, 101, 102, 103, 104]), spot=105.0, today=TODAY)
    assert up.multi_day_label == "UP" and up.prior_closes == [100, 101, 102, 103, 104]
    assert up.up_sessions == 5 and up.down_sessions == 0
    down = compute_trend_context(_history([105, 104, 103, 102, 101]), spot=100.0, today=TODAY)
    assert down.multi_day_label == "DOWN"
    flat = compute_trend_context(_history([100, 100.5, 99.8, 100.2, 100.1]), spot=100.3, today=TODAY)
    assert flat.multi_day_label == "SIDEWAYS"


def test_only_last_five_sessions_and_never_today():
    tc = compute_trend_context(_history([90, 100, 101, 102, 103, 104]) + _day(TODAY, [200.0]), spot=105.0, today=TODAY)
    assert tc.prior_closes == [100, 101, 102, 103, 104]


def test_missing_data_is_unknown_not_zero():
    tc = compute_trend_context([], spot=100.0, today=TODAY)
    assert tc.day_open is None and tc.change_from_open_percent is None
    assert tc.multi_day_change_percent is None and tc.multi_day_label == "UNKNOWN"
    assert format_trend_context(tc) == ""
    assert format_trend_context(None) == ""


def test_format_renders_both_lines():
    bars = _history([100, 101, 102, 103, 104]) + _day(TODAY, [104 + i * 0.01 for i in range(90)])
    text = format_trend_context(compute_trend_context(bars, spot=105.0, today=TODAY))
    assert "Today so far: opened" in text and "last hour" in text
    assert "Multi-day trend:" in text and "UP" in text


def test_autonomous_prompts_carry_day_context():
    import dataclasses

    from app.ai import autonomous as a
    from tests.test_autonomous_ai import _make_features

    tc = compute_trend_context(_history([100, 101, 102, 103, 104]), spot=105.0, today=TODAY)
    features = dataclasses.replace(_make_features(), trend_context=tc)
    prompt = a._build_entry_prompt(features, "Nifty 50")
    assert "Multi-day trend:" in prompt
    assert "Day context" in a.SYSTEM_PROMPT_ENTRY and "fading a recovery" in a.SYSTEM_PROMPT_ENTRY
    assert "Day Context" in a.SYSTEM_PROMPT_EXIT
    features = dataclasses.replace(features, trend_context=None)
    assert "Multi-day trend:" not in a._build_entry_prompt(features, "Nifty 50")


def test_agentic_technical_prompt_carries_day_context():
    from app.ai import agentic as g

    tc = compute_trend_context(_history([100, 101, 102, 103, 104]), spot=105.0, today=TODAY)
    features = g._TechnicalFeatures(
        ema9=1.0, ema21=1.0, trend_regime="BEARISH", adx=25.0, chop_efficiency_ratio=0.6, chop_label="CLEAN",
        recent_price_change_percent=0.1, pdh=None, pdl=None, dist_to_pdh=None, dist_to_pdl=None,
        vwap=None, vwap_relation="UNKNOWN", flow=None, trend_context=tc,
    )
    assert "Multi-day trend:" in g._build_technical_prompt("Nifty 50", features)
    assert "Day context" in g.SYSTEM_PROMPT_TECHNICAL and "lean NEUTRAL" in g.SYSTEM_PROMPT_TECHNICAL
