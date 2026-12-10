"""app.ai.agentic_review (10 Dec 2026): post-close chart review of Agentic AI
trades, and the lessons fed back into the Orchestrator's prompt."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.ai.agentic_review as review_module
from app.ai.agentic import _build_orchestrator_prompt
from app.ai.agentic_review import get_recent_lessons_text, review_trade, run_trade_review
from app.db_models import AIReport, Base, ReportType, StrategyTrade, TradeResult, TradeStatus
from app.market_data import ONE_MINUTE, Bar, store_bars
from app.time_utils import IST

DAY = date(2026, 12, 10)


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _bars(closes: list[float], start=(9, 15)) -> list[Bar]:
    t0 = datetime(DAY.year, DAY.month, DAY.day, *start)
    return [Bar(t0 + timedelta(minutes=i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]


def _at(hh: int, mm: int) -> datetime:
    # Stored in UTC, like utc_now() in production: SQLite drops tzinfo and
    # to_ist() reads a naive value back as UTC.
    return datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=IST).astimezone(timezone.utc)


def _trade(signal="BUY_PE", entry=(9, 45), exit_=(10, 0), pnl=-5.0, entry_price=100.0, high=None,
           trade_id="t1", index_symbol="NIFTY", origin="AGENTIC_AI") -> StrategyTrade:
    return StrategyTrade(
        trade_id=trade_id, strategy_name="Agentic AI - Nifty 50", signal=signal, index_symbol=index_symbol,
        option_type=signal[-2:], tradingsymbol="X", symboltoken="1", strike=25800, expiry="15DEC2026",
        quantity=65, entry_price=entry_price, target=130.0, stoploss=85.0,
        entry_time=_at(*entry), exit_time=_at(*exit_), origin=origin, status=TradeStatus.CLOSED,
        result=TradeResult.WIN if pnl > 0 else TradeResult.LOSS, pnl_percent=pnl, net_pnl=pnl * 10,
        highest_price=high if high is not None else entry_price, lowest_price=entry_price, sl_mode="FIXED",
        exit_reason="AI_DISCRETION_EXIT",
    )


# 30 bars falling 1000 -> 971, then 120 bars rising 971 -> 1090 (a sell-off that recovers).
_FALL_THEN_RISE = [1000.0 - i for i in range(30)] + [971.0 + i for i in range(120)]


def test_put_bought_at_the_low_before_a_recovery_is_wrong_direction_and_chased():
    # Entry 09:44 (close 971, the day's low so far), exit 10:00 after the bounce.
    r = review_trade(_trade(entry=(9, 44), exit_=(10, 0), pnl=-6.0), _bars(_FALL_THEN_RISE))
    assert r.label == "WRONG_DIRECTION"
    assert r.chased_extreme is True
    assert r.entry_position_in_day_range_percent is not None and r.entry_position_in_day_range_percent <= 15
    assert r.index_move_during_hold_percent < 0  # index went up -> against a put


def test_loss_that_was_in_profit_first_is_gave_back():
    r = review_trade(_trade(entry=(9, 30), exit_=(9, 50), pnl=-1.0, high=105.0), _bars(_FALL_THEN_RISE))
    assert r.label == "GAVE_BACK_PROFIT"


def test_winner_whose_move_kept_going_is_exited_early():
    closes = [1000.0 - i for i in range(120)]  # steady fall all morning
    r = review_trade(_trade(entry=(9, 30), exit_=(9, 45), pnl=4.0), _bars(closes))
    assert r.label == "WIN_EXITED_EARLY"
    assert r.index_move_after_exit_percent > 0


def test_winner_with_no_continuation_is_a_good_trade():
    closes = [1000.0 - i for i in range(30)] + [971.0] * 90
    r = review_trade(_trade(entry=(9, 20), exit_=(9, 44), pnl=4.0), _bars(closes))
    assert r.label == "GOOD_TRADE"


def test_loss_followed_by_the_predicted_move_is_bad_timing():
    # Flat-ish up while held, then a fall right after the exit.
    closes = [1000.0 + 0.5 * i for i in range(30)] + [1015.0 - 2 * i for i in range(60)]
    r = review_trade(_trade(entry=(9, 20), exit_=(9, 44), pnl=-3.0), _bars(closes))
    assert r.label == "RIGHT_DIRECTION_BAD_TIMING"


def test_no_bars_is_labelled_not_guessed():
    r = review_trade(_trade(), [])
    assert r.label == "NO_CHART_DATA" and r.index_move_during_hold_percent is None


def test_run_trade_review_persists_and_replaces_same_day(monkeypatch):
    db = _session()
    store_bars(db, "NIFTY", ONE_MINUTE, _bars(_FALL_THEN_RISE))
    db.add(_trade(entry=(9, 44), exit_=(10, 0), pnl=-6.0))
    db.add(_trade(trade_id="sig", pnl=5.0, origin="SIGNAL"))
    db.commit()
    report = run_trade_review(db, DAY)
    stats = json.loads(report.stats_json)
    assert stats["trade_count"] == 1  # SIGNAL trade excluded
    assert stats["label_counts"] == {"WRONG_DIRECTION": 1}
    assert stats["chased_extreme_losses"] == 1
    assert stats["lessons"]  # template lessons when no QA model is configured
    assert report.provider == "dummy"
    run_trade_review(db, DAY)
    assert len(list(db.scalars(select(AIReport).where(AIReport.report_type == ReportType.AGENTIC_TRADE_REVIEW)))) == 1


def test_run_trade_review_with_no_trades():
    db = _session()
    report = run_trade_review(db, DAY)
    assert "nothing to review" in report.summary_text
    assert get_recent_lessons_text(db, DAY + timedelta(days=1)) == ""


def _save_review(db: Session, day: date, label_counts: dict[str, int], lessons: list[str], chased=0, chased_losses=0):
    db.add(AIReport(
        report_type=ReportType.AGENTIC_TRADE_REVIEW, period_start=day, period_end=day, title="r",
        summary_text="", provider="dummy", model="",
        stats_json=json.dumps({"trade_count": sum(label_counts.values()), "label_counts": label_counts,
                               "chased_extreme_count": chased, "chased_extreme_losses": chased_losses,
                               "lessons": lessons}),
    ))
    db.commit()


def test_lessons_only_call_a_pattern_repeating_after_two_separate_days():
    db = _session()
    _save_review(db, date(2026, 12, 8), {"WRONG_DIRECTION": 3, "GOOD_TRADE": 2}, ["old lesson"])
    one_day = get_recent_lessons_text(db, date(2026, 12, 9))
    assert "Repeating" not in one_day and "old lesson" in one_day

    _save_review(db, date(2026, 12, 9), {"WRONG_DIRECTION": 1, "GAVE_BACK_PROFIT": 1}, ["newest lesson"], 2, 2)
    text = get_recent_lessons_text(db, date(2026, 12, 10))
    assert "Repeating on 2+ separate days" in text and "did not come back" in text
    assert "gave it all back" not in text.split("Repeating")[1].split("\n")[0]  # only seen once
    assert "newest lesson" in text and "old lesson" not in text  # latest review's lessons only
    assert "not rules" in text
    assert "2 of them lost" in text


def test_lessons_never_include_todays_own_review():
    db = _session()
    _save_review(db, DAY, {"WRONG_DIRECTION": 2}, ["today"])
    assert get_recent_lessons_text(db, DAY) == ""


def test_orchestrator_prompt_carries_lessons_only_when_given():
    figures = {"price": 25800.0}
    assert "Lessons from" not in _build_orchestrator_prompt("Nifty 50", figures, None, None)
    with_lessons = _build_orchestrator_prompt("Nifty 50", figures, None, None, lessons_text="Lessons from your own recent trades: x")
    assert "Lessons from your own recent trades" in with_lessons


def test_model_lessons_used_when_qa_model_configured(monkeypatch):
    db = _session()
    store_bars(db, "NIFTY", ONE_MINUTE, _bars(_FALL_THEN_RISE))
    db.add(_trade(entry=(9, 44), exit_=(10, 0), pnl=-6.0))
    db.commit()
    monkeypatch.setattr(review_module, "_model_lessons", lambda _db, _payload: (["model lesson"], "openai", "gpt-x"))
    report = run_trade_review(db, DAY)
    assert json.loads(report.stats_json)["lessons"] == ["model lesson"]
    assert report.provider == "openai"
