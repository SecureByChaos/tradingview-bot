"""Tests for app.ai.trap_registry -- the shared, strategy-agnostic trap
checks built 7 Dec 2026. Every check must fail closed on missing data and
must never fire on a genuinely clear reading."""

from app.ai.trap_registry import (
    ADX_CHOP_FLOOR,
    CHOP_EFFICIENCY_FLOOR,
    MOVE_EXTENT_MATURE_ATR,
    SAME_DIRECTION_LOSS_FLOOR,
    TREND_DURATION_MATURE_PERCENT,
    TrapContext,
    build_trap_caution_block,
    check_chop_weak_trend,
    check_same_direction_repeat_loss,
    check_trend_already_mature,
    evaluate_traps,
)


class TestCheckChopWeakTrend:
    def test_triggers_when_both_adx_and_chop_are_weak(self):
        ctx = TrapContext(adx=15.0, chop_efficiency_ratio=0.1)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is True
        assert signal.name == "CHOP_WEAK_TREND"
        assert signal.caution_text != ""

    def test_does_not_trigger_on_adx_alone(self):
        ctx = TrapContext(adx=15.0, chop_efficiency_ratio=0.6)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is False
        assert signal.caution_text == ""

    def test_does_not_trigger_on_chop_alone(self):
        ctx = TrapContext(adx=30.0, chop_efficiency_ratio=0.1)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is False

    def test_fails_closed_when_adx_missing(self):
        ctx = TrapContext(adx=None, chop_efficiency_ratio=0.1)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is False

    def test_fails_closed_when_chop_missing(self):
        ctx = TrapContext(adx=10.0, chop_efficiency_ratio=None)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is False

    def test_boundary_adx_at_floor_does_not_trigger(self):
        ctx = TrapContext(adx=ADX_CHOP_FLOOR, chop_efficiency_ratio=0.1)
        assert check_chop_weak_trend(ctx).triggered is False

    def test_boundary_chop_at_floor_does_not_trigger(self):
        ctx = TrapContext(adx=10.0, chop_efficiency_ratio=CHOP_EFFICIENCY_FLOOR)
        assert check_chop_weak_trend(ctx).triggered is False

    def test_reproduces_the_real_7_dec_trigger_shape(self):
        """Bank Nifty dashboard reading at the time of the 7 Dec trades:
        ADX 21.1 ("Marginal"), efficiency ratio 0.06 ("Choppy")."""
        ctx = TrapContext(adx=21.1, chop_efficiency_ratio=0.06)
        signal = check_chop_weak_trend(ctx)
        assert signal.triggered is True


class TestCheckTrendAlreadyMature:
    def test_triggers_on_duration_alone(self):
        ctx = TrapContext(trend_duration_pct_of_session=95.0, move_extent_atr=1.0)
        assert check_trend_already_mature(ctx).triggered is True

    def test_triggers_on_move_extent_alone(self):
        ctx = TrapContext(trend_duration_pct_of_session=10.0, move_extent_atr=7.0)
        assert check_trend_already_mature(ctx).triggered is True

    def test_does_not_trigger_when_neither_is_mature(self):
        ctx = TrapContext(trend_duration_pct_of_session=40.0, move_extent_atr=2.0)
        assert check_trend_already_mature(ctx).triggered is False

    def test_fails_closed_when_both_missing(self):
        ctx = TrapContext()
        assert check_trend_already_mature(ctx).triggered is False

    def test_boundary_duration_at_floor_triggers(self):
        ctx = TrapContext(trend_duration_pct_of_session=TREND_DURATION_MATURE_PERCENT)
        assert check_trend_already_mature(ctx).triggered is True

    def test_boundary_move_extent_at_floor_triggers(self):
        ctx = TrapContext(move_extent_atr=MOVE_EXTENT_MATURE_ATR)
        assert check_trend_already_mature(ctx).triggered is True


class TestCheckSameDirectionRepeatLoss:
    def test_triggers_at_floor(self):
        ctx = TrapContext(same_direction_consecutive_losses=SAME_DIRECTION_LOSS_FLOOR)
        assert check_same_direction_repeat_loss(ctx).triggered is True

    def test_does_not_trigger_below_floor(self):
        ctx = TrapContext(same_direction_consecutive_losses=SAME_DIRECTION_LOSS_FLOOR - 1)
        assert check_same_direction_repeat_loss(ctx).triggered is False

    def test_fails_closed_when_missing(self):
        ctx = TrapContext(same_direction_consecutive_losses=None)
        assert check_same_direction_repeat_loss(ctx).triggered is False

    def test_zero_streak_does_not_trigger(self):
        ctx = TrapContext(same_direction_consecutive_losses=0)
        assert check_same_direction_repeat_loss(ctx).triggered is False


class TestEvaluateTraps:
    def test_returns_all_checks_triggered_or_not(self):
        ctx = TrapContext(adx=15.0, chop_efficiency_ratio=0.1, same_direction_consecutive_losses=3)
        signals = evaluate_traps(ctx)
        names = {s.name for s in signals}
        assert names == {"CHOP_WEAK_TREND", "TREND_ALREADY_MATURE", "SAME_DIRECTION_REPEAT_LOSS"}
        triggered = {s.name for s in signals if s.triggered}
        assert triggered == {"CHOP_WEAK_TREND", "SAME_DIRECTION_REPEAT_LOSS"}

    def test_clean_context_triggers_nothing(self):
        ctx = TrapContext(adx=30.0, chop_efficiency_ratio=0.6, same_direction_consecutive_losses=0)
        signals = evaluate_traps(ctx)
        assert all(not s.triggered for s in signals)


class TestBuildTrapCautionBlock:
    def test_empty_when_nothing_triggered(self):
        ctx = TrapContext(adx=30.0, chop_efficiency_ratio=0.6)
        block = build_trap_caution_block(evaluate_traps(ctx))
        assert block == ""

    def test_includes_only_triggered_signals(self):
        ctx = TrapContext(adx=15.0, chop_efficiency_ratio=0.1, trend_duration_pct_of_session=10.0, move_extent_atr=1.0)
        block = build_trap_caution_block(evaluate_traps(ctx))
        assert "CHOP_WEAK_TREND" in block
        assert "TREND_ALREADY_MATURE" not in block
