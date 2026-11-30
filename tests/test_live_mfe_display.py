from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db_models import Base, StrategyTrade, TradeStatus, TradingMode
from app.platform import get_open_trades_with_ticks
from app.time_utils import utc_now


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _trade(**overrides) -> StrategyTrade:
    fields = dict(
        trade_id="t-1",
        strategy_name="AUTONOMOUS_AI",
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


def test_mfe_percent_computed_from_highest_price_vs_entry():
    trade = _trade(entry_price=100.0, highest_price=112.5)
    assert trade.mfe_percent == 12.5


def test_mfe_percent_none_when_highest_price_not_yet_recorded():
    # 30 Nov 2026: "null means not recorded", not a fabricated 0.0, same
    # convention as every other derived field on this model -- a trade that
    # hasn't ticked once since open has no real peak to show yet.
    trade = _trade(entry_price=100.0, highest_price=None)
    assert trade.mfe_percent is None


def test_mfe_percent_rounds_to_two_decimals():
    trade = _trade(entry_price=84.85, highest_price=93.4)
    assert trade.mfe_percent == round((93.4 - 84.85) / 84.85 * 100, 2)


def test_mfe_percent_zero_when_highest_price_equals_entry():
    # A trade that has ticked but never moved favorably still gets a real
    # 0.0, distinct from None (never ticked at all).
    trade = _trade(entry_price=100.0, highest_price=100.0)
    assert trade.mfe_percent == 0.0


def test_get_open_trades_with_ticks_surfaces_mfe_percent():
    db = _make_session()
    db.add(_trade(trade_id="t-signal", origin="SIGNAL", entry_price=100.0, highest_price=108.0))
    db.add(_trade(trade_id="t-fresh", origin="AI_ORIGIN_CLAUDE", entry_price=50.0, highest_price=None))
    db.commit()

    trades = {t["trade_id"]: t for t in get_open_trades_with_ticks(db)}

    assert trades["t-signal"]["mfe_percent"] == 8.0
    assert trades["t-fresh"]["mfe_percent"] is None
