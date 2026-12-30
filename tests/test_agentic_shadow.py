from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.ai.agentic as agentic_module
import app.ai.agentic_shadow as shadow
from app.ai.agentic import _AgentVerdict, _LiveCallResult, _recent_move_percent, _TechnicalFeatures
from app.ai.agentic_prompt_log import attach_trade, call_label, prompt_log_cycle, record_call
from app.db_models import (
    AgenticAIPromptLog,
    AgenticAISettings,
    AgenticShadowTrade,
    Base,
    IndexConfig,
    StrategyTrade,
)
from app.market_context import TrendContext
from app.market_data import Bar
from app.models import OptionContract
from app.time_utils import IST, to_ist, utc_now
from scripts import agentic_shadow_report as report


def _make_db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _settings(**overrides) -> AgenticAISettings:
    base = dict(
        id=1, enabled=True, api_key="sk-real", base_url="", live_model="gpt-6-luna",
        live_reasoning_effort="medium", qa_model="", qa_reasoning_effort="max", timeout_seconds=20,
        account_capital_rupees=100000.0, max_risk_percent_per_trade=1.0, max_daily_loss_percent=3.0,
        max_concurrent_positions=1, max_capital_deployed_percent=20.0,
        nominal_stop_percent=15.0, nominal_target_percent=30.0, flow_confirmation_enabled=False,
        nifty_entries_paused=False, prompt_logging_enabled=True, shadow_prompts_enabled=True,
    )
    base.update(overrides)
    return AgenticAISettings(**base)


def _index(symbol="BANKNIFTY") -> IndexConfig:
    return IndexConfig(symbol=symbol, display_name="Bank Nifty", enabled=True, lot_size=35, strike_interval=100,
                       spot_token="99926009", spot_exchange="NSE")


def _features(**overrides) -> _TechnicalFeatures:
    base = dict(
        ema9=57010.0, ema21=56990.0, trend_regime="BULLISH", adx=24.0, chop_efficiency_ratio=0.45,
        chop_label="MIXED", recent_price_change_percent=0.05, pdh=57200.0, pdl=56500.0,
        dist_to_pdh=200.0, dist_to_pdl=500.0, vwap=56950.0, vwap_relation="ABOVE_VWAP", flow=None,
        trend_duration_pct_of_session=40.0, move_extent_atr=2.0,
        trend_context=TrendContext(day_open=56900.0, day_high=57100.0, day_low=56800.0, change_from_open_percent=0.18,
                                   above_day_low_percent=0.35, below_day_high_percent=0.18),
        move_15m_percent=0.05, move_30m_percent=0.10, move_60m_percent=0.20, atr_value=40.0,
    )
    base.update(overrides)
    return _TechnicalFeatures(**base)


ALL_TRUE = '{"move_not_spent": true, "fresh_trigger": true, "not_choppy": true, "no_recent_win_reentry": true, "technical_supports": true}'


class FakeSmartAPI:
    def __init__(self, ltp=200.0, candle_rows=None):
        self.ltp = ltp
        self.candle_rows = candle_rows or []
        self.candle_calls = 0

    def get_ltp(self, *_a, **_k):
        return self.ltp

    def get_candles(self, **_k):
        self.candle_calls += 1
        return self.candle_rows

    def place_market_order(self, *_a, **_k):
        raise AssertionError("the shadow must never place an order")


class FakeOptionFinder:
    def __init__(self):
        self.calls = 0

    def find_atm_contract(self, signal, index, offset, min_dte=None):
        self.calls += 1
        expiry = (to_ist(utc_now()).date() + timedelta(days=8)).strftime("%d%b%Y").upper()
        return OptionContract(tradingsymbol=f"BANKNIFTY{expiry}57000CE", symboltoken="777", strike=57000,
                              expiry=expiry, option_type="CE", lot_size=35)


def _now_ist(hh=11, mm=0) -> datetime:
    return to_ist(utc_now()).replace(hour=hh, minute=mm, second=0, microsecond=0)


# --------------------------------------------------------------------------
# Prompt logging
# --------------------------------------------------------------------------


def test_record_call_writes_nothing_outside_a_cycle():
    db = _make_db()
    with call_label("NEWS"):
        assert record_call(model="m", system_prompt="s", user_prompt="u", response_text="r", error=None) is None
    assert db.query(AgenticAIPromptLog).count() == 0


def test_record_call_writes_nothing_when_logging_is_off():
    db = _make_db()
    with prompt_log_cycle(db, enabled=False), call_label("NEWS"):
        assert record_call(model="m", system_prompt="s", user_prompt="u", response_text="r", error=None) is None
    assert db.query(AgenticAIPromptLog).count() == 0


def test_record_call_writes_prompt_reply_and_tokens():
    db = _make_db()
    body = {"usage": {"prompt_tokens": 812, "completion_tokens": 140}}
    with prompt_log_cycle(db, enabled=True) as cycle_id, call_label("EXIT", index_symbol="BANKNIFTY", trade_id="t1"):
        log_id = record_call(model="gpt-6-luna", system_prompt="SYS", user_prompt="the prompt",
                             response_text='{"decision":"HOLD"}', error=None, response_body=body, latency_ms=812.5)
    row = db.get(AgenticAIPromptLog, log_id)
    assert row.cycle_id == cycle_id
    assert (row.variant, row.role, row.index_symbol, row.trade_id) == ("CURRENT", "EXIT", "BANKNIFTY", "t1")
    assert row.user_prompt == "the prompt" and row.response_text == '{"decision":"HOLD"}'
    assert (row.prompt_tokens, row.completion_tokens, row.latency_ms) == (812, 140, 812.5)
    assert row.system_prompt_sha and len(row.system_prompt_sha) == 12


def test_record_call_never_raises_on_a_broken_session():
    class Broken:
        def add(self, _row):
            raise RuntimeError("db down")

        def rollback(self):
            pass

    with prompt_log_cycle(Broken(), enabled=True), call_label("NEWS"):
        assert record_call(model="m", system_prompt="s", user_prompt="u", response_text=None, error="x") is None


def test_attach_trade_links_an_orchestrator_row():
    db = _make_db()
    with prompt_log_cycle(db, enabled=True):
        with call_label("ORCHESTRATOR", index_symbol="BANKNIFTY"):
            log_id = record_call(model="m", system_prompt="s", user_prompt="u", response_text="r", error=None)
        attach_trade(log_id, trade_id="trade-9")
    assert db.get(AgenticAIPromptLog, log_id).trade_id == "trade-9"


def test_call_openai_live_logs_success_and_returns_unchanged_result(monkeypatch):
    db = _make_db()
    monkeypatch.setattr(
        agentic_module, "_send_openai_live",
        lambda s, sp, up: ('{"lean":"NEUTRAL"}', None, {"usage": {"prompt_tokens": 10, "completion_tokens": 5}}, 99.0),
    )
    with prompt_log_cycle(db, enabled=True), call_label("NEWS"):
        result = agentic_module._call_openai_live(_settings(), agentic_module.SYSTEM_PROMPT_NEWS, "headlines")
    assert result.content == '{"lean":"NEUTRAL"}' and result.error is None and result.log_id is not None
    row = db.get(AgenticAIPromptLog, result.log_id)
    assert row.system_prompt_name == "NEWS" and row.prompt_tokens == 10


def test_call_openai_live_logs_errors_too(monkeypatch):
    db = _make_db()
    monkeypatch.setattr(agentic_module, "_send_openai_live", lambda s, sp, up: (None, "HTTP 500", None, 12.0))
    with prompt_log_cycle(db, enabled=True), call_label("TECHNICAL", index_symbol="BANKNIFTY"):
        result = agentic_module._call_openai_live(_settings(), agentic_module.SYSTEM_PROMPT_TECHNICAL, "x")
    assert result.error == "HTTP 500"
    assert db.get(AgenticAIPromptLog, result.log_id).error == "HTTP 500"


def test_run_checks_logs_the_news_call_and_runs_the_shadow(monkeypatch):
    from app.ai.news import Headline

    monkeypatch.setattr(agentic_module, "check_market_hours", lambda _now: None)
    monkeypatch.setattr(agentic_module, "fetch_market_headlines", lambda: [Headline("RBI keeps rates unchanged", "Feed", None)])
    monkeypatch.setattr(agentic_module, "get_todays_premarket_briefing_text", lambda db, day: "")
    monkeypatch.setattr(agentic_module, "list_index_configs", lambda db: [])
    monkeypatch.setattr(agentic_module, "get_index_live_figures", lambda db, s, f: [])
    monkeypatch.setattr(
        agentic_module, "_send_openai_live",
        lambda s, sp, up: ('{"lean":"NEUTRAL","confidence":0.2,"reasoning":"routine"}', None, {"usage": {"prompt_tokens": 300, "completion_tokens": 40}}, 5.0),
    )
    captured = {}
    monkeypatch.setattr(shadow, "run_shadow_cycle", lambda *a, **k: captured.setdefault("called", True))
    db = _make_db()
    db.add(_settings())
    db.commit()

    agentic_module.run_agentic_entry_exit_checks(FakeSmartAPI(), FakeOptionFinder(), object(), None, db)

    rows = db.scalars(select(AgenticAIPromptLog)).all()
    assert [(r.variant, r.role) for r in rows] == [("CURRENT", "NEWS")]
    assert rows[0].prompt_tokens == 300
    assert captured.get("called") is True


def test_run_checks_skips_the_shadow_and_logging_when_both_off(monkeypatch):
    from app.ai.news import Headline

    monkeypatch.setattr(agentic_module, "check_market_hours", lambda _now: None)
    monkeypatch.setattr(agentic_module, "fetch_market_headlines", lambda: [Headline("RBI keeps rates unchanged", "Feed", None)])
    monkeypatch.setattr(agentic_module, "get_todays_premarket_briefing_text", lambda db, day: "")
    monkeypatch.setattr(agentic_module, "list_index_configs", lambda db: [])
    monkeypatch.setattr(agentic_module, "get_index_live_figures", lambda db, s, f: [])
    monkeypatch.setattr(agentic_module, "_send_openai_live", lambda s, sp, up: ('{"lean":"NEUTRAL"}', None, None, 1.0))
    monkeypatch.setattr(shadow, "run_shadow_cycle", lambda *a, **k: (_ for _ in ()).throw(AssertionError("shadow ran")))
    db = _make_db()
    db.add(_settings(prompt_logging_enabled=False, shadow_prompts_enabled=False))
    db.commit()

    agentic_module.run_agentic_entry_exit_checks(FakeSmartAPI(), FakeOptionFinder(), object(), None, db)
    assert db.query(AgenticAIPromptLog).count() == 0


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def test_parse_shadow_entry_buy_with_every_check_true():
    text = '{"checks": ' + ALL_TRUE + ', "trigger": "broke PDH", "decision": "BUY_CE", "reasoning": "fresh break"}'
    parsed = shadow.parse_shadow_entry(text)
    assert parsed.action == "BUY_CE" and parsed.trigger == "broke PDH" and not parsed.overridden_by_checks


def test_parse_shadow_entry_buy_with_a_false_check_becomes_none():
    checks = ALL_TRUE.replace('"move_not_spent": true', '"move_not_spent": false')
    parsed = shadow.parse_shadow_entry('```json\n{"checks": ' + checks + ', "decision": "BUY_PE"}\n```')
    assert parsed.action == "NONE" and parsed.overridden_by_checks
    assert parsed.checks["move_not_spent"] is False


def test_parse_shadow_entry_missing_checks_cannot_buy():
    assert shadow.parse_shadow_entry('{"decision": "BUY_CE"}').action == "NONE"


def test_parse_shadow_entry_rejects_bad_values():
    assert shadow.parse_shadow_entry('{"decision": "MAYBE"}').action == "ERROR"
    assert shadow.parse_shadow_entry(None).action == "ERROR"


def test_parse_shadow_exit():
    parsed = shadow.parse_shadow_exit('{"rule": "A", "decision": "exit", "reasoning": "never green, index -0.1%"}')
    assert (parsed.action, parsed.rule) == ("EXIT", "A")
    assert shadow.parse_shadow_exit('{"decision": "SELL"}').action == "ERROR"


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------


def test_entry_prompt_carries_the_review_template_additions():
    db = _make_db()
    now = _now_ist(14, 45)
    text = shadow.build_shadow_entry_prompt(
        _index(), {"price": 57000.0, "change_abs": 120.0, "change_percent": 0.21}, _features(),
        _AgentVerdict("BULLISH", 0.7, "EMA up"), _AgentVerdict("NEUTRAL", None, "routine"), "",
        shadow.todays_shadow_trades(db, now), now, (15, 15),
    )
    assert "Time (IST): 14:45; 30 minutes to the 15:15 cutoff" in text
    assert "Move in last 30 min: +0.100% (+1.43 ATR)" in text  # 0.10% of 57000 = 57 pts / 40 ATR
    assert "Position in today's range: 66.0%" in text
    assert "Efficiency ratio (last ~1 hr): 0.45" in text
    assert "Today so far:" in text
    assert "Today's trades so far" in text and "  none" in text
    assert "no exit yet today" in text


def test_exit_system_prompt_fills_stop_and_target():
    trade = AgenticShadowTrade(entry_price=200.0, stoploss=170.0, target=260.0)
    text = shadow.shadow_exit_system_prompt(trade)
    assert "stop at 15.0% below entry; target at 30.0% above" in text
    assert "{stop_pct}" not in text and '"decision": "EXIT" | "HOLD"' in text


def test_exit_prompt_reports_index_move_in_the_trades_favour():
    trade = AgenticShadowTrade(
        signal="BUY_PE", index_symbol="BANKNIFTY", strike=57000, option_type="PE", entry_price=200.0,
        stoploss=170.0, target=260.0, highest_price=201.0, spot_at_entry=57000.0,
        entry_time=utc_now() - timedelta(minutes=6),
    )
    text = shadow.build_shadow_exit_prompt(trade, 190.0, 57057.0, to_ist(utc_now()), (15, 15))
    assert "Index move since entry in the trade's favour: -0.100%" in text
    assert "minutes left in the 15-minute window: 9" in text
    assert "Stop price: 170.0; target price: 260.0" in text


def test_recent_move_percent_uses_same_day_bars_only():
    now = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    bars = [
        Bar(datetime(2026, 12, 23, 15, 29), 1, 1, 1, 57000.0),
        Bar(datetime(2026, 12, 24, 10, 30), 1, 1, 1, 57000.0),
        Bar(datetime(2026, 12, 24, 10, 45), 1, 1, 1, 57100.0),
    ]
    assert _recent_move_percent(bars, 57114.2, now, 15) == 0.025
    assert _recent_move_percent(bars, 57057.0, now, 30) == 0.1
    assert _recent_move_percent(bars, 57057.0, now, 120) is None  # only yesterday is that old


# --------------------------------------------------------------------------
# Mechanical replay
# --------------------------------------------------------------------------

ENTRY = datetime(2026, 12, 24, 10, 0, 30)


def _bar(minute: int, o, h, l, c, hour=10) -> Bar:
    return Bar(datetime(2026, 12, 24, hour, minute), o, h, l, c)


def test_replay_skips_the_entry_minute_and_hits_the_stop():
    bars = [_bar(0, 100, 100, 50, 60), _bar(1, 100, 101, 84, 90)]
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, bars, (15, 15))
    assert (result.exit_reason, result.exit_price) == ("STOPLOSS", 85.0)


def test_replay_gap_below_the_stop_exits_at_the_open():
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, [_bar(1, 80, 82, 78, 79)], (15, 15))
    assert result.exit_price == 80.0


def test_replay_checks_the_stop_before_the_target_in_one_bar():
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, [_bar(1, 100, 135, 80, 120)], (15, 15))
    assert result.exit_reason == "STOPLOSS"


def test_replay_target():
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, [_bar(1, 100, 131, 99, 128)], (15, 15))
    assert (result.exit_reason, result.exit_price) == ("TARGET", 130.0)


def test_replay_scratch_at_fifteen_minutes_when_never_up_one_percent():
    bars = [_bar(m, 99.5, 100.5, 97, 98) for m in range(1, 20)]
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, bars, (15, 15))
    assert result.exit_reason == "AGENTIC_SCRATCH_EXIT"
    assert result.exit_ts == datetime(2026, 12, 24, 10, 16)  # first bar end >= 15 min after 10:00:30


def test_replay_no_scratch_once_the_trade_was_up_one_percent():
    bars = [_bar(1, 100, 102, 99, 101)] + [_bar(m, 99.5, 100.5, 97, 98) for m in range(2, 20)]
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, bars, (15, 15))
    assert result.exit_reason is None and result.last_close == 98 and result.highest == 102


def test_replay_midrange_giveback_only_when_enabled():
    bars = [_bar(1, 100, 110, 100, 109), _bar(2, 109, 109, 103, 104)]
    off = shadow.replay_mechanical(100.0, 85.0, 130.0, ENTRY, bars, (15, 15))
    assert off.exit_reason is None
    on = shadow.replay_mechanical(
        100.0, 85.0, 130.0, ENTRY, bars, (15, 15),
        shadow.GivebackConfig(midrange_enabled=True, midrange_floor_percent=2.0, midrange_ratio=0.70),
    )
    assert on.exit_reason == "AGENTIC_MIDRANGE_GIVEBACK_STOP" and on.exit_price == 103.0  # 110 - 0.7*10


def test_replay_time_exit_at_square_off():
    bars = [_bar(14, 100, 101, 99, 100.5, hour=15)]
    result = shadow.replay_mechanical(100.0, 85.0, 130.0, datetime(2026, 12, 24, 15, 13, 10), bars, (15, 15))
    assert (result.exit_reason, result.exit_price) == ("TIME_EXIT", 100.5)


# --------------------------------------------------------------------------
# The shadow cycle
# --------------------------------------------------------------------------


def _run(db, settings, smartapi, finder, indexes, now, responses, verdict=None, features=None, severe=False,
         end_hm=(15, 15)):
    def _fake_call(s, system_prompt, user_prompt):
        key = "entry" if system_prompt == shadow.SHADOW_SYSTEM_PROMPT_ENTRY else "exit"
        return _LiveCallResult(responses[key], None)

    import pytest

    mp = pytest.MonkeyPatch()
    mp.setattr(agentic_module, "_call_openai_live", _fake_call)
    mp.setattr(shadow, "symmetric_premium_percent", lambda nominal, *_a: (nominal, True))
    try:
        shadow.run_shadow_cycle(
            db, settings, smartapi, finder, indexes, {i.symbol: {"price": 57000.0} for i in indexes}, now,
            start_hm=(9, 45), end_hm=end_hm, is_severe=severe, headlines_text="",
            news_verdict=_AgentVerdict("NEUTRAL", None, "routine"),
            technical_verdicts_by_index={i.symbol: verdict or _AgentVerdict("BULLISH", 0.7, "up") for i in indexes},
            technical_features_by_index={i.symbol: features or _features() for i in indexes},
        )
    finally:
        mp.undo()


BUY = '{"checks": ' + ALL_TRUE + ', "trigger": "VWAP reclaim", "decision": "BUY_CE", "reasoning": "fresh"}'


def test_shadow_cycle_opens_a_paper_shadow_trade_and_never_a_real_one():
    db = _make_db()
    finder = FakeOptionFinder()
    _run(db, _settings(), FakeSmartAPI(ltp=200.0), finder, [_index()], _now_ist(), {"entry": BUY, "exit": ""})
    trades = db.scalars(select(AgenticShadowTrade)).all()
    assert len(trades) == 1
    t = trades[0]
    assert (t.signal, t.entry_price, t.stoploss, t.target, t.status) == ("BUY_CE", 200.0, 170.0, 260.0, "OPEN")
    assert t.spot_at_entry == 57000.0 and t.entry_trigger == "VWAP reclaim"
    assert t.quantity % 35 == 0 and t.quantity >= 35
    assert db.query(StrategyTrade).count() == 0


def test_shadow_cycle_none_opens_nothing():
    db = _make_db()
    none = '{"checks": ' + ALL_TRUE.replace("true", "false") + ', "decision": "NONE"}'
    _run(db, _settings(), FakeSmartAPI(), FakeOptionFinder(), [_index()], _now_ist(), {"entry": none, "exit": ""})
    assert db.query(AgenticShadowTrade).count() == 0


def test_shadow_cycle_respects_pause_window_and_severe_news():
    finder = FakeOptionFinder()
    nifty = _index("NIFTY")
    db = _make_db()
    _run(db, _settings(nifty_entries_paused=True), FakeSmartAPI(), finder, [nifty], _now_ist(), {"entry": BUY, "exit": ""})
    _run(db, _settings(), FakeSmartAPI(), finder, [_index()], _now_ist(9, 30), {"entry": BUY, "exit": ""})
    _run(db, _settings(), FakeSmartAPI(), finder, [_index()], _now_ist(), {"entry": BUY, "exit": ""}, severe=True)
    _run(db, _settings(), FakeSmartAPI(), finder, [_index()], _now_ist(),
         {"entry": BUY, "exit": ""}, verdict=_AgentVerdict("ERROR", None, "failed"))
    assert finder.calls == 0 and db.query(AgenticShadowTrade).count() == 0


def test_shadow_cycle_holds_one_position_per_index():
    db = _make_db()
    finder = FakeOptionFinder()
    hold = '{"rule": "none", "decision": "HOLD", "reasoning": "green"}'
    _run(db, _settings(), FakeSmartAPI(), finder, [_index()], _now_ist(), {"entry": BUY, "exit": hold})
    _run(db, _settings(), FakeSmartAPI(), finder, [_index()], _now_ist(), {"entry": BUY, "exit": hold})
    assert db.query(AgenticShadowTrade).count() == 1 and finder.calls == 1


def _seed_shadow(db, minutes_ago=10) -> AgenticShadowTrade:
    trade = AgenticShadowTrade(
        shadow_trade_id="s1", index_symbol="BANKNIFTY", signal="BUY_CE", exchange="NFO", tradingsymbol="X",
        symboltoken="777", strike=57000, option_type="CE", quantity=35,
        entry_time=utc_now() - timedelta(minutes=minutes_ago), entry_price=200.0, spot_at_entry=57000.0,
        stoploss=170.0, target=260.0, highest_price=200.0, lowest_price=200.0, status="OPEN",
    )
    db.add(trade)
    db.commit()
    return trade


def _rows_after(entry_ist: datetime, bars: list[tuple]) -> list:
    out = []
    for offset, (o, h, l, c) in enumerate(bars, start=1):
        ts = entry_ist.replace(second=0, microsecond=0) + timedelta(minutes=offset)
        out.append([ts.strftime("%Y-%m-%dT%H:%M:%S+05:30"), o, h, l, c, 0])
    return out


def test_shadow_exit_closes_on_the_stop_from_option_candles_with_costs():
    db = _make_db()
    trade = _seed_shadow(db)
    rows = _rows_after(to_ist(trade.entry_time), [(200, 201, 168, 175)])
    _run(db, _settings(), FakeSmartAPI(candle_rows=rows), FakeOptionFinder(), [_index()], to_ist(utc_now()),
         {"entry": '{"decision": "NONE"}', "exit": ""}, end_hm=(23, 59))
    db.refresh(trade)
    assert (trade.status, trade.exit_reason, trade.exit_price) == ("CLOSED", "STOPLOSS", 170.0)
    assert trade.profit_loss == -1050.0  # (170 - 200) * 35
    assert trade.estimated_cost > 0 and trade.net_pnl == round(trade.profit_loss - trade.estimated_cost, 2)
    # exit time stored as UTC, not IST wall-clock numbers
    assert abs((to_ist(trade.exit_time) - to_ist(trade.entry_time)).total_seconds()) < 3 * 60


def test_shadow_exit_model_exit_closes_at_the_latest_close():
    db = _make_db()
    trade = _seed_shadow(db, minutes_ago=4)
    rows = _rows_after(to_ist(trade.entry_time), [(200, 201, 195, 196), (196, 197, 192, 193)])
    exit_reply = '{"rule": "A", "decision": "EXIT", "reasoning": "never green, index down"}'
    _run(db, _settings(), FakeSmartAPI(candle_rows=rows), FakeOptionFinder(), [_index()], to_ist(utc_now()),
         {"entry": '{"decision": "NONE"}', "exit": exit_reply}, end_hm=(23, 59))
    db.refresh(trade)
    assert (trade.exit_reason, trade.exit_price) == ("AI_DISCRETION_EXIT", 193.0)
    assert trade.exit_reasoning.startswith("rule A")


def test_shadow_calls_are_logged_as_shadow_variant_and_linked():
    db = _make_db()
    with prompt_log_cycle(db, enabled=True):
        def _send(s, system_prompt, user_prompt):
            return BUY, None, {"usage": {"prompt_tokens": 900, "completion_tokens": 120}}, 50.0

        import pytest

        mp = pytest.MonkeyPatch()
        mp.setattr(agentic_module, "_send_openai_live", _send)
        mp.setattr(shadow, "symmetric_premium_percent", lambda nominal, *_a: (nominal, True))
        try:
            shadow.run_shadow_cycle(
                db, _settings(), FakeSmartAPI(), FakeOptionFinder(), [_index()], {"BANKNIFTY": {"price": 57000.0}},
                _now_ist(), start_hm=(9, 45), end_hm=(15, 15), is_severe=False, headlines_text="",
                news_verdict=None, technical_verdicts_by_index={"BANKNIFTY": _AgentVerdict("BULLISH", 0.7, "up")},
                technical_features_by_index={"BANKNIFTY": _features()},
            )
        finally:
            mp.undo()
    row = db.scalars(select(AgenticAIPromptLog)).one()
    shadow_trade = db.scalars(select(AgenticShadowTrade)).one()
    assert (row.variant, row.role, row.system_prompt_name) == ("SHADOW", "ORCHESTRATOR", "SHADOW_ORCHESTRATOR")
    assert row.shadow_trade_id == shadow_trade.shadow_trade_id


# --------------------------------------------------------------------------
# The comparison report
# --------------------------------------------------------------------------


def test_report_summarize_counts_dead_trades_and_early_exits():
    day = datetime(2026, 12, 26, 10, 0)
    rows = [
        report.Row(day.date(), day, day + timedelta(minutes=6), 100, 100.5, -800, 90, -890, "AI_DISCRETION_EXIT"),
        report.Row(day.date(), day, day + timedelta(minutes=15), 100, 100.2, -1500, 90, -1590, "AGENTIC_SCRATCH_EXIT"),
        report.Row(day.date(), day, day + timedelta(minutes=40), 100, 120, 2000, 95, 1905, "GIVEBACK_STOP"),
    ]
    s = report.summarize(rows)
    assert (s["trades"], s["wins"], s["dead"], s["dead_exited_early"]) == (3, 1, 2, 1)
    assert round(s["net"], 2) == -575 and round(s["dead_net"], 2) == -2480


def test_report_verdict_needs_ci_and_both_halves():
    days = [datetime(2026, 12, d).date() for d in range(1, 9)]
    cur = [report.Row(d, datetime(2026, 12, d.day, 10), None, 100, 100, 0, 0, -500, "x") for d in days]
    new = [report.Row(d, datetime(2026, 12, d.day, 10), None, 100, 100, 0, 0, 300 + d.day, "x") for d in days]
    assert report.compare_days(cur, new, days)["verdict"] == "NEW RELIABLY BETTER"
    mixed = [report.Row(d, datetime(2026, 12, d.day, 10), None, 100, 100, 0, 0, (2000 if d.day <= 4 else -2000), "x") for d in days]
    assert report.compare_days(cur, mixed, days)["verdict"] == "no reliable difference yet"


def test_report_end_to_end_on_a_real_schema(tmp_path, capsys):
    path = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        db.add(StrategyTrade(
            trade_id="r1", strategy_name="Agentic AI - Bank Nifty", signal="BUY_CE", index_symbol="BANKNIFTY",
            option_type="CE", tradingsymbol="X", symboltoken="1", strike=57000, expiry="30DEC2026", quantity=35,
            entry_price=200.0, target=260.0, stoploss=170.0, entry_time=utc_now(), exit_time=utc_now(),
            origin="AGENTIC_AI", status="CLOSED", result="LOSS", highest_price=200.5, lowest_price=180.0,
            sl_mode="FIXED", profit_loss=-700.0, estimated_cost=90.0, net_pnl=-790.0, exit_reason="AGENTIC_SCRATCH_EXIT",
        ))
        db.add(AgenticShadowTrade(
            shadow_trade_id="s1", index_symbol="BANKNIFTY", signal="BUY_CE", exchange="NFO", tradingsymbol="X",
            symboltoken="1", option_type="CE", quantity=35, entry_time=utc_now(), entry_price=200.0, stoploss=170.0,
            target=260.0, highest_price=230.0, lowest_price=199.0, status="CLOSED", exit_time=utc_now(),
            exit_price=225.0, exit_reason="GIVEBACK_STOP", profit_loss=875.0, estimated_cost=95.0, net_pnl=780.0,
        ))
        db.add(AgenticAIPromptLog(timestamp=utc_now(), variant="SHADOW", role="ORCHESTRATOR", user_prompt="u",
                                  response_text='{"checks": ' + ALL_TRUE + ', "decision": "BUY_CE"}',
                                  prompt_tokens=1000, completion_tokens=200))
        db.add(AgenticAIPromptLog(timestamp=utc_now(), variant="CURRENT", role="NEWS", user_prompt="u",
                                  response_text="{}", prompt_tokens=500, completion_tokens=100))
        db.commit()
    assert report.main(["--db", str(path), "--input-price", "1", "--output-price", "10", "--usd-inr", "85"]) == 0
    out = capsys.readouterr().out
    assert "Net after costs (Rs)" in out and "-790" in out and "+780" in out
    assert "SHADOW   1 calls/day" in out and "about Rs 0/day" in out
    assert "1 BUY, 0 NONE" in out


# Last-10-minutes block and entry/exit points (28 Dec 2026)
# --------------------------------------------------------------------------


def test_entry_prompt_shows_last_10_minutes_block():
    from app.ai.recent_triggers import LevelEvent, RecentActivity

    db = _make_db()
    now = _now_ist(13, 12)
    activity = RecentActivity(
        window_start=now.replace(tzinfo=None, minute=2), window_end=now.replace(tzinfo=None), bars_in_window=10,
        move_5m_percent=0.04, move_10m_percent=0.12, vwap_side_now="ABOVE", vwap_cross="UP",
        vwap_cross_at=now.replace(tzinfo=None, minute=6),
        level_events=(LevelEvent("previous-day high", 57200.0, "broke above", now.replace(tzinfo=None, minute=8), True),),
    )
    text = shadow.build_shadow_entry_prompt(
        _index(), {"price": 57000.0}, _features(recent_activity=activity),
        _AgentVerdict("BULLISH", 0.7, "EMA up"), _AgentVerdict("NEUTRAL", None, "routine"), "",
        shadow.todays_shadow_trades(db, now), now, (15, 15),
    )
    assert "Last 10 minutes (13:02-13:12 IST" in text
    assert "futures crossed above their session VWAP at 13:06; now above" in text
    assert "broke above previous-day high 57,200.00 at 13:08; still holding" in text
    # Without a reading the prompt says so rather than going quiet.
    text = shadow.build_shadow_entry_prompt(
        _index(), {"price": 57000.0}, _features(), _AgentVerdict("BULLISH", 0.7, "x"), None, "", [], now, (15, 15),
    )
    assert "Last 10 minutes: unavailable" in text


def test_compute_recent_activity_never_breaks_technical_features(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("bad candles")

    monkeypatch.setattr(agentic_module, "compute_recent_activity", boom)
    db = _make_db()
    assert agentic_module._compute_recent_activity(db, _index(), [], 57000.0, _now_ist(), None) is None


def _seed_points_db(path):
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=engine)
    entry = utc_now().replace(hour=5, minute=27, second=21, microsecond=0)  # 10:57 IST
    with Session(engine) as db:
        db.add(StrategyTrade(
            trade_id="r1", strategy_name="Agentic AI - Bank Nifty", signal="BUY_CE", index_symbol="BANKNIFTY",
            option_type="CE", tradingsymbol="X", symboltoken="1", strike=63100, expiry="25JAN2027", quantity=30,
            entry_price=1347.0, target=1751.1, stoploss=1144.95, entry_time=entry, exit_time=entry + timedelta(minutes=10),
            exit_price=1339.45, origin="AGENTIC_AI", status="CLOSED", result="LOSS", highest_price=1370.55,
            lowest_price=1339.4, sl_mode="FIXED", profit_loss=-226.5, estimated_cost=122.48, net_pnl=-348.98,
            exit_reason="AI_DISCRETION_EXIT",
        ))
        db.add(AgenticShadowTrade(
            shadow_trade_id="s1", index_symbol="BANKNIFTY", signal="BUY_PE", exchange="NFO", tradingsymbol="X",
            symboltoken="1", strike=62900, option_type="PE", quantity=30, entry_time=entry + timedelta(minutes=80),
            entry_price=880.0, spot_at_entry=62950.0, stoploss=730.0, target=1170.0, highest_price=930.0,
            lowest_price=875.0, status="CLOSED", exit_time=entry + timedelta(minutes=95), exit_price=905.0,
            exit_reason="GIVEBACK_STOP", profit_loss=750.0, estimated_cost=97.0, net_pnl=653.0,
            entry_trigger="broke below opening-range low at 12:16",
        ))
        db.add(AgenticAIPromptLog(timestamp=entry, cycle_id="c1", variant="CURRENT", role="ORCHESTRATOR",
                                  index_symbol="BANKNIFTY", trade_id="r1", user_prompt="u", response_text="{}"))
        db.add(AgenticAIPromptLog(
            timestamp=entry + timedelta(seconds=20), cycle_id="c1", variant="SHADOW", role="ORCHESTRATOR",
            index_symbol="BANKNIFTY", user_prompt="u",
            response_text='{"checks": {"move_not_spent": false, "fresh_trigger": false, "not_choppy": true, '
                          '"no_recent_win_reentry": true, "technical_supports": true}, "decision": "NONE", '
                          '"reasoning": "The bullish move is already extended at 1.45 ATR."}',
        ))
        db.commit()
    return entry


def test_report_lists_entry_and_exit_points_with_the_shadow_answer(tmp_path, capsys):
    path = tmp_path / "t.db"
    entry = _seed_points_db(path)
    day = (entry + timedelta(hours=5, minutes=30)).date().isoformat()
    assert report.main(["--db", str(path), "--day", day]) == 0
    out = capsys.readouterr().out
    assert "Entry and exit points -- NEW (shadow)" in out
    assert "12:17  BANKNIFTY BUY_PE 62900  in 880.00 (spot 62,950.00)  -> 12:32 out 905.00  GIVEBACK_STOP  net Rs +653" in out
    assert "trigger: broke below opening-range low at 12:16" in out
    assert "10:57  BANKNIFTY BUY_CE 63100  in 1,347.00  -> 11:07 out 1,339.45  AI_DISCRETION_EXIT  net Rs -349" in out
    assert "shadow: NONE; failed: move_not_spent, fresh_trigger" in out
    assert "already extended at 1.45 ATR" in out


def test_report_matches_by_time_when_the_cycle_link_is_missing(tmp_path):
    path = tmp_path / "t.db"
    _seed_points_db(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE agentic_ai_prompt_logs SET trade_id = NULL, cycle_id = NULL")
    conn.commit()
    points = report.load_points(conn, shadow=False, since=None, until=None)
    answers = report.shadow_answers_at(conn, points)
    assert answers["r1"]["decision"] == "NONE"
    conn.close()


def test_report_day_option_excludes_other_days(tmp_path, capsys):
    path = tmp_path / "t.db"
    entry = _seed_points_db(path)
    other = (entry + timedelta(hours=5, minutes=30) - timedelta(days=3)).date().isoformat()
    assert report.main(["--db", str(path), "--day", other]) == 0
    out = capsys.readouterr().out
    assert "BUY_CE 63100" not in out and "BUY_PE 62900" not in out


def test_report_says_no_logs_in_range_rather_than_logging_off(tmp_path, capsys):
    # 30 Dec 2026: --day for a session with no logs used to say "tick 'Save every
    # Agentic AI prompt and reply'" even with logging on.
    path = tmp_path / "t.db"
    entry = _seed_points_db(path)
    other = (entry + timedelta(hours=5, minutes=30) - timedelta(days=3)).date().isoformat()
    assert report.main(["--db", str(path), "--day", other]) == 0
    out = capsys.readouterr().out
    assert "No prompt logs in this date range" in out
    assert "tick 'Save every Agentic AI prompt and reply'" not in out
