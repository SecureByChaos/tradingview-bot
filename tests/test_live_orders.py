"""Real-money order path for Autonomous AI / Agentic AI (app.live_orders)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.live_orders as live_orders
from app.ai import agentic as agentic_module
from app.ai.agentic import open_agentic_trade
from app.ai.autonomous import open_autonomous_trade
from app.db_models import AgenticAISettings, Base, BotStatus, IndexConfig, SLMode, StrategyTrade, TradeResult, TradeStatus, TradingMode
from app.live_orders import (
    FILLED, PAPER, REJECTED, UNCONFIRMED,
    decide_live_mode, execute_entry, live_net_pnl_today, place_and_confirm,
)
from app.models import ExitReason, OptionContract, Signal
from app.multi_strategy import MultiStrategyTradeManager
from app.platform import get_or_create_settings, set_bot_state
from app.time_utils import to_ist, utc_now


def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent: list[str] = []

    class _Telegram:
        def send(self, _db, message):
            sent.append(message)

    monkeypatch.setattr(live_orders, "TelegramService", _Telegram)
    monkeypatch.setattr(live_orders.time, "sleep", _no_sleep)
    return sent


def _db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _contract(lot_size: int = 35) -> OptionContract:
    expiry = (to_ist(utc_now()).date() + timedelta(days=8)).strftime("%d%b%Y").upper()
    return OptionContract(
        tradingsymbol=f"BANKNIFTY{expiry}57000CE", symboltoken="123", strike=57000,
        expiry=expiry, option_type="CE", lot_size=lot_size,
    )


def _index() -> IndexConfig:
    return IndexConfig(
        symbol="BANKNIFTY", display_name="Bank Nifty", enabled=True,
        exchange_segment="NFO", instrument_name="BANKNIFTY",
        spot_exchange="NSE", spot_symbol="NIFTY BANK", spot_token="99926009",
    )


class FakeBroker:
    """SmartAPI stand-in. statuses is the sequence of order-book rows (or
    None / an Exception) returned on successive get_order_status calls."""

    def __init__(self, *, live: bool = True, ltp: float = 100.0, order_id="OID1", statuses=None, place_error=None):
        self.settings = SimpleNamespace(live_trading=live)
        self.ltp = ltp
        self.order_id = order_id
        self.statuses = list(statuses or [])
        self.place_error = place_error
        self.orders: list[tuple[str, int]] = []

    def get_ltp(self, *_a, **_k):
        return self.ltp

    def place_market_order(self, contract, transaction_type, quantity):
        if self.place_error:
            raise self.place_error
        self.orders.append((transaction_type, quantity))
        return self.order_id if self.settings.live_trading else "PAPER_ORDER"

    def get_order_status(self, _order_id):
        item = self.statuses.pop(0) if self.statuses else None
        if isinstance(item, Exception):
            raise item
        return item


def _filled(price: float, qty: int = 35) -> dict:
    return {"orderid": "OID1", "status": "complete", "averageprice": price, "filledshares": str(qty)}


def _enable(db: Session, *, agentic=False, autonomous=False, limit=2000.0, running=True) -> None:
    settings = get_or_create_settings(db)
    settings.agentic_live_orders_enabled = agentic
    settings.autonomous_live_orders_enabled = autonomous
    settings.live_daily_loss_limit_rupees = limit
    db.commit()
    set_bot_state(db, BotStatus.RUNNING if running else BotStatus.STOPPED, trading_allowed=running)


# ---------------------------------------------------------------- place_and_confirm


def test_place_and_confirm_filled_uses_broker_average_price():
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "open"}, _filled(101.5)])
    result = place_and_confirm(broker, _contract(), "BUY", 35, sleep=_no_sleep)
    assert (result.status, result.average_price, result.order_id) == (FILLED, 101.5, "OID1")


def test_place_and_confirm_rejected_by_broker_carries_reason():
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "rejected", "text": "insufficient funds"}])
    result = place_and_confirm(broker, _contract(), "BUY", 35, sleep=_no_sleep)
    assert result.status == REJECTED
    assert "insufficient funds" in result.message


def test_place_and_confirm_placement_exception_is_rejected_not_raised():
    broker = FakeBroker(place_error=RuntimeError("Order placement failed: None"))
    result = place_and_confirm(broker, _contract(), "BUY", 35, sleep=_no_sleep)
    assert result.status == REJECTED and result.order_id is None


def test_place_and_confirm_paper_order_when_server_flag_off():
    broker = FakeBroker(live=False)
    assert place_and_confirm(broker, _contract(), "BUY", 35, sleep=_no_sleep).status == PAPER


def test_place_and_confirm_unconfirmed_after_polling_window():
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "open"}] * 3 + [RuntimeError("book down")] * 3)
    result = place_and_confirm(broker, _contract(), "BUY", 35, poll_attempts=6, sleep=_no_sleep)
    assert result.status == UNCONFIRMED and result.order_id == "OID1"


def test_place_and_confirm_survives_order_book_errors_then_fills():
    broker = FakeBroker(statuses=[RuntimeError("timeout"), None, _filled(99.0)])
    assert place_and_confirm(broker, _contract(), "BUY", 35, sleep=_no_sleep).status == FILLED


# ---------------------------------------------------------------- decide_live_mode


def test_live_mode_paper_when_opt_in_off():
    db = _db()
    _enable(db)
    assert decide_live_mode(db, "AGENTIC_AI", FakeBroker())[0] == TradingMode.PAPER


def test_live_mode_paper_when_server_flag_off():
    db = _db()
    _enable(db, agentic=True)
    mode, reason = decide_live_mode(db, "AGENTIC_AI", FakeBroker(live=False))
    assert mode == TradingMode.PAPER and "SMARTAPI_LIVE_TRADING" in reason


def test_live_mode_paper_when_bot_stopped_or_killed():
    db = _db()
    _enable(db, agentic=True, running=False)
    assert decide_live_mode(db, "AGENTIC_AI", FakeBroker())[0] == TradingMode.PAPER


def test_live_mode_opt_in_is_per_strategy():
    db = _db()
    _enable(db, agentic=True)
    assert decide_live_mode(db, "AGENTIC_AI", FakeBroker())[0] == TradingMode.LIVE
    assert decide_live_mode(db, "AUTONOMOUS_AI", FakeBroker())[0] == TradingMode.PAPER


def _closed_live_trade(db: Session, origin: str, net: float, mode=TradingMode.LIVE) -> None:
    now = utc_now()
    db.add(StrategyTrade(
        trade_id=f"t{net}{origin}{mode}", strategy_name="x", signal="BUY_CE", index_symbol="BANKNIFTY",
        exchange="NFO", tradingsymbol="X", symboltoken="1", strike=57000, expiry="31DEC2026", option_type="CE",
        quantity=35, entry_price=100, entry_time=now, exit_time=now, mode=mode, status=TradeStatus.CLOSED,
        result=TradeResult.LOSS, origin=origin, net_pnl=net, sl_mode=SLMode.FIXED, stoploss=85.0, target=130.0,
    ))
    db.commit()


def test_live_mode_falls_back_to_paper_after_daily_loss_limit():
    db = _db()
    _enable(db, autonomous=True, limit=1000.0)
    _closed_live_trade(db, "AUTONOMOUS_AI", -600.0)
    _closed_live_trade(db, "AUTONOMOUS_AI", -900.0, mode=TradingMode.PAPER)  # paper losses don't count
    assert decide_live_mode(db, "AUTONOMOUS_AI", FakeBroker())[0] == TradingMode.LIVE
    _closed_live_trade(db, "AUTONOMOUS_AI", -450.0)
    assert live_net_pnl_today(db, "AUTONOMOUS_AI") == -1050.0
    mode, reason = decide_live_mode(db, "AUTONOMOUS_AI", FakeBroker())
    assert mode == TradingMode.PAPER and "loss limit" in reason
    # The other strategy's limit is independent.
    _enable(db, agentic=True, autonomous=True, limit=1000.0)
    assert decide_live_mode(db, "AGENTIC_AI", FakeBroker())[0] == TradingMode.LIVE


# ---------------------------------------------------------------- execute_entry


def test_execute_entry_paper_never_touches_the_broker():
    db = _db()
    broker = FakeBroker()
    execution = execute_entry(db, "AGENTIC_AI", broker, _contract(), 100.0, "Agentic AI - Bank Nifty")
    assert execution.mode == TradingMode.PAPER and execution.quantity is None
    assert broker.orders == []


def test_execute_entry_rejected_returns_none_and_alerts(_quiet):
    db = _db()
    _enable(db, agentic=True)
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "rejected", "text": "RMS"}])
    assert execute_entry(db, "AGENTIC_AI", broker, _contract(), 100.0, "Agentic AI - Bank Nifty") is None
    assert any("rejected" in m for m in _quiet)


# ---------------------------------------------------------------- strategy integration


def test_autonomous_live_entry_uses_fill_price_and_records_quote():
    db = _db()
    _enable(db, autonomous=True)
    broker = FakeBroker(ltp=100.0, statuses=[_filled(102.0)])
    finder = SimpleNamespace(find_atm_contract=lambda *a, **k: _contract())
    trade = open_autonomous_trade(db, _index(), "BUY_CE", "reason", broker, finder)
    assert trade.mode == TradingMode.LIVE
    assert trade.entry_price == 102.0 and trade.live_entry_quote == 100.0
    assert trade.entry_order_id == "OID1" and trade.live_fill_status == FILLED
    assert trade.stoploss == round(102.0 * 0.85, 2)  # stop set off the real fill
    assert broker.orders == [("BUY", 35)]


def test_autonomous_rejected_live_entry_opens_nothing():
    db = _db()
    _enable(db, autonomous=True)
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "rejected"}])
    finder = SimpleNamespace(find_atm_contract=lambda *a, **k: _contract())
    assert open_autonomous_trade(db, _index(), "BUY_CE", "reason", broker, finder) is None
    assert db.query(StrategyTrade).count() == 0


def test_agentic_live_entry_is_capped_to_one_lot(monkeypatch):
    monkeypatch.setattr(agentic_module, "symmetric_premium_percent", lambda pct, *a: (pct, True))
    db = _db()
    _enable(db, agentic=True)
    # Paper sizing here would be 8 lots (see test_open_agentic_trade_opens_with_correct_fields).
    settings = AgenticAISettings(
        id=1, account_capital_rupees=100000.0, max_risk_percent_per_trade=10.0,
        nominal_stop_percent=15.0, nominal_target_percent=30.0,
    )
    broker = FakeBroker(statuses=[_filled(100.5, 75)])
    finder = SimpleNamespace(find_atm_contract=lambda *a, **k: _contract(lot_size=75))
    trade = open_agentic_trade(db, _index(), "BUY_CE", "setup", settings, broker, finder)
    assert trade.mode == TradingMode.LIVE and trade.quantity == 75
    assert broker.orders == [("BUY", 75)]


# ---------------------------------------------------------------- exits via close_trade


def _open_live(db: Session, origin: str = "AUTONOMOUS_AI") -> StrategyTrade:
    trade = StrategyTrade(
        trade_id=f"live-{origin}", strategy_name="Autonomous AI - Bank Nifty", signal=Signal.BUY_CE.value,
        index_symbol="BANKNIFTY", exchange="NFO", tradingsymbol="X", symboltoken="1", strike=57000,
        expiry="31DEC2026", option_type="CE", quantity=35, entry_price=100.0, current_premium=110.0,
        entry_time=utc_now(), mode=TradingMode.LIVE, status=TradeStatus.OPEN, result=TradeResult.OPEN,
        origin=origin, sl_mode=SLMode.FIXED, stoploss=85.0, target=130.0,
    )
    db.add(trade)
    db.commit()
    return trade


def _manager(broker) -> MultiStrategyTradeManager:
    return MultiStrategyTradeManager(None, broker, None, SimpleNamespace(send=lambda *a: None))


def test_live_exit_filled_closes_at_real_fill():
    db = _db()
    trade = _open_live(db)
    broker = FakeBroker(statuses=[_filled(109.0)])
    _manager(broker).close_trade(db, trade, 110.0, ExitReason.AI_DISCRETION_EXIT)
    assert trade.status == TradeStatus.CLOSED
    assert trade.exit_price == 109.0 and trade.live_exit_quote == 110.0
    assert trade.exit_order_id == "OID1" and broker.orders == [("SELL", 35)]


def test_live_exit_rejected_keeps_trade_open_for_retry():
    db = _db()
    trade = _open_live(db, "AGENTIC_AI")
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "rejected"}])
    with pytest.raises(RuntimeError):
        _manager(broker).close_trade(db, trade, 110.0, ExitReason.TIME_EXIT)
    db.rollback()
    db.refresh(trade)
    assert trade.status == TradeStatus.OPEN


def test_live_exit_unconfirmed_closes_at_quote_and_flags():
    db = _db()
    trade = _open_live(db)
    broker = FakeBroker(statuses=[{"orderid": "OID1", "status": "open"}] * 10)
    _manager(broker).close_trade(db, trade, 110.0, ExitReason.TIME_EXIT)
    assert trade.status == TradeStatus.CLOSED and trade.exit_price == 110.0
    assert trade.live_fill_status == UNCONFIRMED


def test_live_exit_refuses_to_close_when_server_flag_turned_off():
    db = _db()
    trade = _open_live(db)
    with pytest.raises(RuntimeError):
        _manager(FakeBroker(live=False)).close_trade(db, trade, 110.0, ExitReason.TIME_EXIT)
    db.rollback()
    db.refresh(trade)
    assert trade.status == TradeStatus.OPEN


def test_paper_exit_of_these_origins_never_touches_the_broker():
    db = _db()
    trade = _open_live(db)
    trade.mode = TradingMode.PAPER
    db.commit()
    broker = FakeBroker()
    _manager(broker).close_trade(db, trade, 110.0, ExitReason.TIME_EXIT)
    assert trade.status == TradeStatus.CLOSED and broker.orders == []
