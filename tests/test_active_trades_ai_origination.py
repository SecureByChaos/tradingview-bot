from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db_models import Base, StrategyTrade, TradeStatus, TradingMode
from app.platform import get_open_trades_with_ticks, origin_label
from app.time_utils import utc_now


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
        tradingsymbol="BANKNIFTY28AUG2657800CE",
        symboltoken="123",
        strike=57800,
        expiry="28AUG2026",
        option_type="CE",
        quantity=35,
        entry_price=100.0,
        stoploss=90.0,
        target=120.0,
        entry_time=utc_now(),
        origin="SIGNAL",
        status=TradeStatus.OPEN,
        mode=TradingMode.PAPER,
    )
    fields.update(overrides)
    return StrategyTrade(**fields)


def test_includes_open_ai_origin_trades_alongside_signal_trades():
    # 15 Aug 2026: the AI Origination page is gone -- its open positions
    # (paper and live alike) now surface here on the main dashboard instead.
    db = _make_session()
    db.add(_trade(trade_id="t-signal", origin="SIGNAL"))
    db.add(_trade(trade_id="t-claude", origin="AI_ORIGIN_CLAUDE"))
    db.add(_trade(trade_id="t-openai", origin="AI_ORIGIN_OPENAI"))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert {t["trade_id"] for t in trades} == {"t-signal", "t-claude", "t-openai"}


def test_still_excludes_ai_alt_shadow_trades():
    # AI_ALT_* is a separate shadow/comparison feature, never a position
    # anyone is holding -- must not be swept in by a loose origin filter.
    # CLAUDE.md: match with LIKE 'AI_ORIGIN_%%', never != 'SIGNAL'.
    db = _make_session()
    db.add(_trade(trade_id="t-signal", origin="SIGNAL"))
    db.add(_trade(trade_id="t-alt", origin="AI_ALT_CLAUDE"))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert [t["trade_id"] for t in trades] == ["t-signal"]


def test_excludes_closed_ai_origin_trades():
    db = _make_session()
    db.add(_trade(trade_id="t-open", origin="AI_ORIGIN_CLAUDE", status=TradeStatus.OPEN))
    db.add(_trade(trade_id="t-closed", origin="AI_ORIGIN_CLAUDE", status=TradeStatus.CLOSED))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert [t["trade_id"] for t in trades] == ["t-open"]


def test_signal_trade_carries_origin_and_mode_fields():
    db = _make_session()
    db.add(_trade(trade_id="t-signal", origin="SIGNAL", mode=TradingMode.LIVE))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert trades[0]["origin"] == "SIGNAL"
    assert trades[0]["source_label"] == "Signal"
    assert trades[0]["mode"] == TradingMode.LIVE


def test_ai_origin_trade_carries_provider_source_label():
    db = _make_session()
    db.add(_trade(trade_id="t-claude", origin="AI_ORIGIN_CLAUDE", mode=TradingMode.PAPER))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert trades[0]["origin"] == "AI_ORIGIN_CLAUDE"
    assert trades[0]["source_label"] == "AI Origin · Claude"
    assert trades[0]["mode"] == TradingMode.PAPER


def test_origin_label_helper_covers_signal_ai_origin_and_ai_alt():
    assert origin_label("SIGNAL") == "Signal"
    assert origin_label(None) == "Signal"
    assert origin_label("AI_ORIGIN_CLAUDE") == "AI Origin · Claude"
    assert origin_label("AI_ORIGIN_OPENAI") == "AI Origin · Openai"
    assert origin_label("AI_ALT_CLAUDE") == "AI Alt · Claude"


def test_origin_label_helper_covers_autonomous_and_agentic():
    # 5 Dec 2026: both gained a dashboard presence alongside SIGNAL/AI Origin.
    assert origin_label("AUTONOMOUS_AI") == "Autonomous AI"
    assert origin_label("AGENTIC_AI") == "Agentic AI"


def test_includes_open_autonomous_and_agentic_ai_trades():
    # 5 Dec 2026: "Dashboard page should accommodate agentic ai trades" --
    # Autonomous AI had the identical gap and was fixed alongside it.
    db = _make_session()
    db.add(_trade(trade_id="t-signal", origin="SIGNAL"))
    db.add(_trade(trade_id="t-autonomous", origin="AUTONOMOUS_AI"))
    db.add(_trade(trade_id="t-agentic", origin="AGENTIC_AI"))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert {t["trade_id"] for t in trades} == {"t-signal", "t-autonomous", "t-agentic"}


def test_autonomous_and_agentic_trades_carry_their_own_source_label():
    db = _make_session()
    db.add(_trade(trade_id="t-autonomous", origin="AUTONOMOUS_AI", mode=TradingMode.PAPER))
    db.add(_trade(trade_id="t-agentic", origin="AGENTIC_AI", mode=TradingMode.PAPER))
    db.commit()

    by_id = {t["trade_id"]: t for t in get_open_trades_with_ticks(db)}

    assert by_id["t-autonomous"]["origin"] == "AUTONOMOUS_AI"
    assert by_id["t-autonomous"]["source_label"] == "Autonomous AI"
    assert by_id["t-agentic"]["origin"] == "AGENTIC_AI"
    assert by_id["t-agentic"]["source_label"] == "Agentic AI"


def test_excludes_closed_autonomous_and_agentic_ai_trades():
    db = _make_session()
    db.add(_trade(trade_id="t-open", origin="AUTONOMOUS_AI", status=TradeStatus.OPEN))
    db.add(_trade(trade_id="t-closed", origin="AGENTIC_AI", status=TradeStatus.CLOSED))
    db.commit()

    trades = get_open_trades_with_ticks(db)

    assert [t["trade_id"] for t in trades] == ["t-open"]
