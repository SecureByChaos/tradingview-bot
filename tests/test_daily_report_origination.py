from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db_models import Base, Candle, IndexConfig, StrategyTrade, TradeResult, TradeStatus, TradingMode
from app.market_data import ONE_MINUTE
from app.reports import (
    _market_alignment_narrative_lines,
    _template_narrative,
    _template_pattern_narrative,
    generate_daily_summary,
    generate_monthly_report,
    generate_pattern_discovery,
    generate_weekly_report,
)
from app.time_utils import utc_now


def _candle(index_symbol: str, ts_ist, close: float) -> Candle:
    return Candle(index_symbol=index_symbol, interval=ONE_MINUTE, ts_ist=ts_ist, open=close, high=close, low=close, close=close)


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _trade(**overrides) -> StrategyTrade:
    fields = dict(
        trade_id="t-1",
        strategy_name="BNV7",
        signal="BUY_CE",
        index_symbol="BANKNIFTY",
        tradingsymbol="X",
        symboltoken="1",
        strike=57800,
        expiry="28AUG2026",
        option_type="CE",
        quantity=35,
        entry_price=100.0,
        exit_price=110.0,
        stoploss=90.0,
        target=120.0,
        entry_time=utc_now(),
        exit_time=utc_now(),
        profit_loss=350.0,
        pnl_percent=10.0,
        result=TradeResult.WIN,
        status=TradeStatus.CLOSED,
        mode=TradingMode.PAPER,
        origin="SIGNAL",
        exit_reason="TARGET",
    )
    fields.update(overrides)
    return StrategyTrade(**fields)


# ---------------------------------------------------------------------------
# 30 Nov 2026: "Daily summary should only report Autonomous AI and Agentic
# AI, remove everything else (saves AI tokens)" -- Daily no longer computes a
# SIGNAL population or origination_stats at all. 5 Dec 2026: "Daily, Weekly
# and monthly report should analyze active strategies only" extended the
# exact same rescoping to Weekly and Monthly (see the tests further below
# asserting their new autonomous_stats/agentic_stats shape) -- Pattern
# Discovery was not named in that instruction and is untouched, still
# asserting the old SIGNAL + origination_stats shape.
# ---------------------------------------------------------------------------

def test_generate_daily_summary_includes_autonomous_and_agentic_stats_only():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL", profit_loss=100.0, result=TradeResult.WIN))
    db.add(_trade(
        trade_id="o-1", origin="AI_ORIGIN_OPENAI", strategy_name="AI Origination - Bank Nifty",
        profit_loss=-50.0, pnl_percent=-5.0, result=TradeResult.LOSS,
    ))
    db.add(_trade(
        trade_id="a-1", origin="AUTONOMOUS_AI", strategy_name="Autonomous AI",
        profit_loss=75.0, pnl_percent=7.5, result=TradeResult.WIN,
    ))
    db.add(_trade(
        trade_id="g-1", origin="AGENTIC_AI", strategy_name="Agentic AI - Nifty 50",
        profit_loss=-30.0, pnl_percent=-3.0, result=TradeResult.LOSS,
    ))
    db.commit()

    report = generate_daily_summary(db, report_date=date.today())

    stats = json.loads(report.stats_json)
    # SIGNAL and AI Origination no longer appear anywhere in Daily's stats --
    # the whole point of this change.
    assert "total_trades" not in stats
    assert "origination_stats" not in stats
    assert stats["autonomous_stats"]["total_trades"] == 1
    assert stats["autonomous_stats"]["wins"] == 1
    assert stats["agentic_stats"]["total_trades"] == 1
    assert stats["agentic_stats"]["losses"] == 1


def test_generate_daily_summary_reports_zero_trades_for_both_when_none_closed():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))  # ignored entirely now
    db.commit()

    report = generate_daily_summary(db, report_date=date.today())

    stats = json.loads(report.stats_json)
    assert stats["autonomous_stats"]["total_trades"] == 0
    assert stats["agentic_stats"]["total_trades"] == 0
    assert "No closed Autonomous AI trades were recorded in this period." in report.summary_text
    assert "No closed Agentic AI trades were recorded in this period." in report.summary_text


def test_generate_daily_summary_reports_agentic_trades_with_zero_autonomous_trades():
    # Equivalent of the old origination early-return regression: confirm
    # Agentic AI's own section still renders correctly on a day with zero
    # Autonomous AI trades.
    db = _make_session()
    db.add(_trade(
        trade_id="g-1", origin="AGENTIC_AI", strategy_name="Agentic AI - Bank Nifty",
        profit_loss=60.0, pnl_percent=6.0, result=TradeResult.WIN,
    ))
    db.commit()

    report = generate_daily_summary(db, report_date=date.today())

    stats = json.loads(report.stats_json)
    assert stats["autonomous_stats"]["total_trades"] == 0
    assert stats["agentic_stats"]["total_trades"] == 1
    assert "Agentic AI: 1 trades" in report.summary_text


def test_template_narrative_dispatches_to_daily_shape_and_mentions_both_strategies():
    stats = {
        "autonomous_stats": {"total_trades": 2, "wins": 1, "losses": 1, "win_rate": 50.0, "net_pnl": 20.0, "by_strategy": {}},
        "agentic_stats": {"total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 40.0, "by_strategy": {}},
    }

    text = _template_narrative("daily summary", "30 Nov 2026", stats)

    assert text.startswith("Daily Summary for 30 Nov 2026.")
    assert "Autonomous AI: 2 trades" in text
    assert "Agentic AI: 1 trades" in text


def test_template_narrative_dispatches_to_strategy_shape_for_weekly_and_monthly_too():
    # 5 Dec 2026: the same autonomous_stats/agentic_stats dispatch branch is
    # now also reached by Weekly/Monthly report labels, not just Daily --
    # confirms the report-type label (not a hardcoded "Daily") drives the
    # rendered header.
    stats = {
        "autonomous_stats": {"total_trades": 3, "wins": 2, "losses": 1, "win_rate": 66.67, "net_pnl": 90.0, "by_strategy": {}},
        "agentic_stats": {"total_trades": 2, "wins": 0, "losses": 2, "win_rate": 0.0, "net_pnl": -40.0, "by_strategy": {}},
    }

    weekly_text = _template_narrative("weekly report", "01 Dec 2026 - 05 Dec 2026", stats)
    monthly_text = _template_narrative("monthly report", "December 2026", stats)

    assert weekly_text.startswith("Weekly Report for 01 Dec 2026 - 05 Dec 2026.")
    assert "Autonomous AI: 3 trades" in weekly_text
    assert "Agentic AI: 2 trades" in weekly_text
    assert monthly_text.startswith("Monthly Report for December 2026.")
    assert "Autonomous AI: 3 trades" in monthly_text


def test_template_narrative_mentions_origination_when_present_and_populated():
    stats = {
        "total_trades": 2, "wins": 1, "losses": 1, "win_rate": 50.0, "net_pnl": 50.0,
        "origination_stats": {
            "total_trades": 3, "wins": 2, "losses": 1, "win_rate": 66.67, "net_pnl": 120.0,
            "best_provider": "OPENAI",
            "by_provider": {"OPENAI": {"net_pnl": 120.0, "win_rate": 66.67}},
        },
    }

    text = _template_narrative("daily summary", "25 Aug 2026", stats)

    assert "AI Origination: 3 trades" in text
    assert "Best AI Origination provider: OPENAI" in text


def test_template_narrative_reports_no_origination_trades_when_block_present_but_empty():
    stats = {
        "total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 50.0,
        "origination_stats": {"total_trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "net_pnl": 0.0},
    }

    text = _template_narrative("daily summary", "25 Aug 2026", stats)

    assert "No closed AI Origination trades were recorded in this period." in text


def test_template_narrative_omits_origination_section_when_key_absent():
    # weekly/monthly reports don't populate origination_stats -- confirms
    # this addition is a true no-op for them, not just an empty section.
    stats = {"total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 50.0}

    text = _template_narrative("weekly report", "25 Aug 2026", stats)

    assert "AI Origination" not in text


def test_template_narrative_dispatch_is_not_confused_by_origination_stats_key():
    # origination_stats' OWN inner dict has a by_provider key, but that must
    # not leak to the top level and misroute this into
    # _template_origination_narrative (which would print "AI Origination
    # Summary for ..." as the report's own title, wrong for a daily report).
    stats = {
        "total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 50.0,
        "origination_stats": {"total_trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "net_pnl": 0.0},
    }

    text = _template_narrative("daily summary", "25 Aug 2026", stats)

    assert text.startswith("Daily Summary for 25 Aug 2026.")


# ---------------------------------------------------------------------------
# 25 Aug 2026: "make ai origination part of every summary" -- originally
# extended from Daily-only to Weekly, Monthly and Pattern Discovery too.
# 5 Dec 2026: "Daily, Weekly and monthly report should analyze active
# strategies only" rescoped Weekly and Monthly the same way Daily already
# was (30 Nov 2026) -- SIGNAL and AI Origination no longer appear in either,
# replaced by the same autonomous_stats/agentic_stats shape. Only Pattern
# Discovery (not named in the 5 Dec instruction) still carries
# origination_stats, per the tests further below.
# ---------------------------------------------------------------------------

def test_generate_weekly_report_includes_autonomous_and_agentic_stats_only():
    # A fixed Thu reference (weekday 3) rather than date.today(), since
    # _week_bounds only spans Mon-Fri -- date.today() can itself land on a
    # weekend, which would put a "today"-stamped trade's exit outside the
    # computed week and make this test flaky depending on when it runs.
    reference = date(2026, 12, 3)
    within_week = datetime.combine(reference, datetime.min.time()) + timedelta(hours=10)
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL", entry_time=within_week, exit_time=within_week))
    db.add(_trade(
        trade_id="o-1", origin="AI_ORIGIN_OPENAI", strategy_name="AI Origination - Bank Nifty",
        profit_loss=25.0, pnl_percent=2.5, result=TradeResult.WIN,
        entry_time=within_week, exit_time=within_week,
    ))
    db.add(_trade(
        trade_id="a-1", origin="AUTONOMOUS_AI", strategy_name="Autonomous AI",
        profit_loss=75.0, pnl_percent=7.5, result=TradeResult.WIN,
        entry_time=within_week, exit_time=within_week,
    ))
    db.add(_trade(
        trade_id="g-1", origin="AGENTIC_AI", strategy_name="Agentic AI - Nifty 50",
        profit_loss=-30.0, pnl_percent=-3.0, result=TradeResult.LOSS,
        entry_time=within_week, exit_time=within_week,
    ))
    db.commit()

    report = generate_weekly_report(db, reference=reference)

    stats = json.loads(report.stats_json)
    # SIGNAL and AI Origination no longer appear anywhere in Weekly's stats.
    assert "total_trades" not in stats
    assert "origination_stats" not in stats
    assert stats["autonomous_stats"]["total_trades"] == 1
    assert stats["autonomous_stats"]["wins"] == 1
    assert stats["agentic_stats"]["total_trades"] == 1
    assert stats["agentic_stats"]["losses"] == 1


def test_generate_weekly_report_reports_zero_trades_for_both_when_none_closed():
    reference = date(2026, 12, 3)
    within_week = datetime.combine(reference, datetime.min.time()) + timedelta(hours=10)
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL", entry_time=within_week, exit_time=within_week))  # ignored entirely now
    db.commit()

    report = generate_weekly_report(db, reference=reference)

    stats = json.loads(report.stats_json)
    assert stats["autonomous_stats"]["total_trades"] == 0
    assert stats["agentic_stats"]["total_trades"] == 0
    assert "No closed Autonomous AI trades were recorded in this period." in report.summary_text
    assert "No closed Agentic AI trades were recorded in this period." in report.summary_text


def test_generate_weekly_report_reports_agentic_trades_with_zero_autonomous_trades():
    # Same early-return regression class fixed for Daily on 30 Nov 2026 --
    # confirm Agentic AI's own section still renders correctly on a week
    # with zero Autonomous AI trades.
    reference = date(2026, 12, 3)
    within_week = datetime.combine(reference, datetime.min.time()) + timedelta(hours=10)
    db = _make_session()
    db.add(_trade(
        trade_id="g-1", origin="AGENTIC_AI", strategy_name="Agentic AI - Bank Nifty",
        profit_loss=60.0, pnl_percent=6.0, result=TradeResult.WIN,
        entry_time=within_week, exit_time=within_week,
    ))
    db.commit()

    report = generate_weekly_report(db, reference=reference)

    stats = json.loads(report.stats_json)
    assert stats["autonomous_stats"]["total_trades"] == 0
    assert stats["agentic_stats"]["total_trades"] == 1
    assert "Agentic AI: 1 trades" in report.summary_text


def test_generate_monthly_report_includes_autonomous_and_agentic_stats_only():
    db = _make_session()
    today = date.today()
    db.add(_trade(
        trade_id="o-1", origin="AI_ORIGIN_CLAUDE", strategy_name="AI Origination - Nifty 50",
        profit_loss=-15.0, pnl_percent=-1.5, result=TradeResult.LOSS,
        entry_time=utc_now(), exit_time=utc_now(),
    ))
    db.add(_trade(
        trade_id="a-1", origin="AUTONOMOUS_AI", strategy_name="Autonomous AI",
        profit_loss=-20.0, pnl_percent=-2.0, result=TradeResult.LOSS,
        entry_time=utc_now(), exit_time=utc_now(),
    ))
    db.commit()

    report = generate_monthly_report(db, reference=today)

    stats = json.loads(report.stats_json)
    assert "total_trades" not in stats
    assert "origination_stats" not in stats
    assert stats["autonomous_stats"]["total_trades"] == 1
    assert stats["autonomous_stats"]["losses"] == 1
    assert stats["agentic_stats"]["total_trades"] == 0


def test_generate_monthly_report_reports_zero_trades_for_both_when_none_closed():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))  # ignored entirely now
    db.commit()

    report = generate_monthly_report(db, reference=date.today())

    stats = json.loads(report.stats_json)
    assert stats["autonomous_stats"]["total_trades"] == 0
    assert stats["agentic_stats"]["total_trades"] == 0


def test_generate_pattern_discovery_includes_origination_stats():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL", entry_time=utc_now(), exit_time=utc_now()))
    db.add(_trade(
        trade_id="o-1", origin="AI_ORIGIN_OPENAI", strategy_name="AI Origination - Nifty 50",
        profit_loss=40.0, pnl_percent=4.0, result=TradeResult.WIN,
        entry_time=utc_now(), exit_time=utc_now(),
    ))
    db.commit()

    report = generate_pattern_discovery(db, lookback_days=90)

    stats = json.loads(report.stats_json)
    assert "origination_stats" in stats
    assert stats["origination_stats"]["total_trades"] == 1
    assert "trade_stats" in stats  # confirms the existing nested shape is unchanged


def test_pattern_narrative_includes_origination_even_with_zero_signal_trades():
    # Same early-return bug class fixed in _template_narrative's default
    # branch also existed in _template_pattern_narrative -- confirm it's
    # fixed here too.
    stats = {
        "trade_stats": {"total_trades": 0},
        "ai_correlation": {},
        "time_patterns": {},
        "origination_stats": {
            "total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 40.0,
        },
    }

    text = _template_pattern_narrative("25 Aug 2026", stats)

    assert "No closed trades were recorded in this period." in text
    assert "AI Origination: 1 trades" in text


def test_pattern_narrative_unaffected_when_origination_stats_absent():
    stats = {
        "trade_stats": {"total_trades": 1, "win_rate": 100.0, "net_pnl": 40.0},
        "ai_correlation": {},
        "time_patterns": {},
    }

    text = _template_pattern_narrative("25 Aug 2026", stats)

    assert "AI Origination" not in text


# ---------------------------------------------------------------------------
# 22 Sep 2026: "implement this in the portal end of the day" -- Autonomous
# AI's market-direction-vs-CE/PE-lean comparison, persisted into the Daily
# Report (Daily only, not Weekly/Monthly/Pattern Discovery) so it survives
# past the day it describes, instead of only existing on the live dashboard
# for the few hours before the date rolls over.
# ---------------------------------------------------------------------------

def test_generate_daily_summary_includes_market_alignment_for_the_report_date():
    db = _make_session()
    db.add(IndexConfig(symbol="BANKNIFTY", display_name="Bank Nifty", enabled=True))
    db.add(IndexConfig(symbol="NIFTY", display_name="Nifty 50", enabled=True))
    report_date = date(2026, 9, 21)
    prev_day = report_date - timedelta(days=1)
    db.add(_candle("BANKNIFTY", datetime.combine(prev_day, datetime.min.time()) + timedelta(hours=15), 56000.0))
    db.add(_candle("BANKNIFTY", datetime.combine(report_date, datetime.min.time()) + timedelta(hours=10), 56300.0))
    db.add(_trade(
        trade_id="a-1", origin="AUTONOMOUS_AI", index_symbol="BANKNIFTY", option_type="CE",
        result=TradeResult.WIN, profit_loss=100.0, pnl_percent=10.0,
        exit_time=datetime.combine(report_date, datetime.min.time()) + timedelta(hours=9),
    ))
    db.commit()

    report = generate_daily_summary(db, report_date=report_date)

    stats = json.loads(report.stats_json)
    assert "market_alignment" in stats
    bn = next(e for e in stats["market_alignment"] if e["symbol"] == "BANKNIFTY")
    assert bn["market_direction"] == "BULLISH"
    assert bn["trades"] == 1
    assert bn["alignment"] == "ALIGNED"
    assert "Bank Nifty moved" in report.summary_text
    assert "ALIGNED" in report.summary_text


def test_generate_daily_summary_reports_no_autonomous_trades_correctly():
    db = _make_session()
    db.add(IndexConfig(symbol="BANKNIFTY", display_name="Bank Nifty", enabled=True))
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))
    db.commit()

    report = generate_daily_summary(db, report_date=date.today())

    stats = json.loads(report.stats_json)
    bn = next(e for e in stats["market_alignment"] if e["symbol"] == "BANKNIFTY")
    assert bn["trades"] == 0
    assert bn["alignment"] in ("NO_TRADES",)


def test_generate_weekly_report_does_not_include_market_alignment():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))
    db.commit()

    report = generate_weekly_report(db, reference=date.today())

    stats = json.loads(report.stats_json)
    assert "market_alignment" not in stats


def test_generate_monthly_report_does_not_include_market_alignment():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))
    db.commit()

    report = generate_monthly_report(db, reference=date.today())

    stats = json.loads(report.stats_json)
    assert "market_alignment" not in stats


def test_generate_pattern_discovery_does_not_include_market_alignment():
    db = _make_session()
    db.add(_trade(trade_id="s-1", origin="SIGNAL"))
    db.commit()

    report = generate_pattern_discovery(db, lookback_days=7)

    stats = json.loads(report.stats_json)
    assert "market_alignment" not in stats


def test_market_alignment_narrative_lines_reports_aligned_case():
    lines = _market_alignment_narrative_lines([
        {
            "display_name": "Nifty 50", "market_change_percent": 0.32, "market_direction": "BULLISH",
            "trades": 1, "ce_count": 1, "pe_count": 0, "alignment": "ALIGNED",
        },
    ])

    assert lines == ["Nifty 50 moved 0.32% (BULLISH) today; Autonomous AI closed 1 trade(s) (1 CE / 0 PE) -- ALIGNED."]


def test_market_alignment_narrative_lines_handles_no_trades_and_unknown_direction():
    lines = _market_alignment_narrative_lines([
        {
            "display_name": "Bank Nifty", "market_change_percent": None, "market_direction": "UNKNOWN",
            "trades": 0, "ce_count": 0, "pe_count": 0, "alignment": "NO_TRADES",
        },
    ])

    assert lines == ["Bank Nifty's market direction today is unknown; no Autonomous AI trades closed."]


def test_market_alignment_narrative_lines_returns_empty_when_key_absent():
    assert _market_alignment_narrative_lines(None) == []


def test_template_narrative_omits_market_alignment_section_when_key_absent():
    stats = {"total_trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0, "net_pnl": 50.0}

    text = _template_narrative("daily summary", "21 Sep 2026", stats)

    assert "moved" not in text
