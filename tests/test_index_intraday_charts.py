from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db_models import Base, Candle, IndexConfig, StrategyTrade, TradeResult, TradeStatus, TradingMode
from app.market_data import ONE_MINUTE
from app.platform import _nearest_bar_index, get_index_intraday_charts, today_ist


class _Bar:
    def __init__(self, ts_ist: datetime, close: float) -> None:
        self.ts_ist = ts_ist
        self.close = close


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


# Anchored to the real wall-clock IST day, not a fixed date: get_index_intraday_charts
# filters its candidate-trade query with a `entry_time >= utc_now() - 30h` lookback
# (the standard SQLite-tzinfo-round-trip workaround elsewhere in this project), so a
# trade dated on some arbitrary fixed calendar day would fall outside that window
# and never reach the function's own Python-side day filter at all.
_DAY = today_ist()
_SESSION_OPEN = datetime(_DAY.year, _DAY.month, _DAY.day, 9, 15)


def _candle(index_symbol: str, minute_offset: int, close: float) -> Candle:
    ts = _SESSION_OPEN + timedelta(minutes=minute_offset)
    return Candle(
        index_symbol=index_symbol,
        interval=ONE_MINUTE,
        ts_ist=ts,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=0,
    )


def _index(symbol: str, display_name: str = "", enabled: bool = True) -> IndexConfig:
    return IndexConfig(symbol=symbol, display_name=display_name, enabled=enabled)


def _trade(**overrides) -> StrategyTrade:
    fields = dict(
        trade_id="t-1",
        strategy_name="Autonomous AI",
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
        entry_time=_as_utc(_SESSION_OPEN + timedelta(minutes=10)),
        origin="AUTONOMOUS_AI",
        status=TradeStatus.OPEN,
        mode=TradingMode.PAPER,
    )
    fields.update(overrides)
    return StrategyTrade(**fields)


def _as_utc(naive_ist: datetime) -> datetime:
    # IST-naive wall-clock time -> real UTC-aware instant, mirroring how a
    # real StrategyTrade.entry_time is actually stored (utc_now()).
    return (naive_ist - timedelta(hours=5, minutes=30)).replace(tzinfo=UTC)


class TestNearestBarIndex:
    def test_empty_bars_returns_none(self):
        assert _nearest_bar_index([], _SESSION_OPEN) is None

    def test_target_before_first_bar_clamps_to_zero(self):
        bars = [_Bar(_SESSION_OPEN, 100.0), _Bar(_SESSION_OPEN + timedelta(minutes=1), 101.0)]
        assert _nearest_bar_index(bars, _SESSION_OPEN - timedelta(minutes=5)) == 0

    def test_target_after_last_bar_clamps_to_last(self):
        bars = [_Bar(_SESSION_OPEN, 100.0), _Bar(_SESSION_OPEN + timedelta(minutes=1), 101.0)]
        assert _nearest_bar_index(bars, _SESSION_OPEN + timedelta(hours=6)) == 1

    def test_exact_match_returns_that_bar(self):
        bars = [_Bar(_SESSION_OPEN, 100.0), _Bar(_SESSION_OPEN + timedelta(minutes=1), 101.0), _Bar(_SESSION_OPEN + timedelta(minutes=2), 102.0)]
        assert _nearest_bar_index(bars, _SESSION_OPEN + timedelta(minutes=1)) == 1

    def test_between_bars_picks_the_preceding_one(self):
        bars = [_Bar(_SESSION_OPEN, 100.0), _Bar(_SESSION_OPEN + timedelta(minutes=5), 105.0)]
        assert _nearest_bar_index(bars, _SESSION_OPEN + timedelta(minutes=3)) == 0


class TestGetIndexIntradayCharts:
    def test_labels_and_prices_from_seeded_candles(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        db.add(_candle("BANKNIFTY", 1, 57010.0))
        db.commit()

        charts = get_index_intraday_charts(db, day=_DAY)

        assert len(charts) == 1
        chart = charts[0]
        assert chart["symbol"] == "BANKNIFTY"
        assert chart["labels"] == ["09:15", "09:16"]
        assert chart["prices"] == [57000.0, 57010.0]
        assert chart["markers"] == []

    def test_disabled_index_is_excluded(self):
        db = _make_session()
        db.add(_index("BANKNIFTY", enabled=False))
        db.commit()

        assert get_index_intraday_charts(db, day=_DAY) == []

    def test_display_name_falls_back_to_symbol(self):
        db = _make_session()
        db.add(_index("NIFTY", display_name=""))
        db.commit()

        chart = get_index_intraday_charts(db, day=_DAY)[0]
        assert chart["display_name"] == "NIFTY"

    def test_open_trade_gets_an_entry_marker_only(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        db.add(_candle("BANKNIFTY", 10, 57050.0))
        db.add(
            _trade(
                trade_id="t-open",
                origin="AUTONOMOUS_AI",
                status=TradeStatus.OPEN,
                entry_time=_as_utc(_SESSION_OPEN + timedelta(minutes=10)),
                signal="BUY_CE",
            )
        )
        db.commit()

        chart = get_index_intraday_charts(db, day=_DAY)[0]

        assert len(chart["markers"]) == 1
        marker = chart["markers"][0]
        assert marker["kind"] == "ENTRY"
        assert marker["bar_index"] == 1
        assert marker["price"] == 57050.0
        assert marker["time_label"] == "09:25"
        assert marker["direction"] == "BUY_CE"
        assert marker["strategy"] == "Autonomous AI"
        assert marker["trade_id"] == "t-open"
        assert marker["result"] is None

    def test_closed_trade_gets_entry_and_exit_markers(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        db.add(_candle("BANKNIFTY", 10, 57050.0))
        db.add(_candle("BANKNIFTY", 20, 57120.0))
        db.add(
            _trade(
                trade_id="t-closed",
                origin="AGENTIC_AI",
                status=TradeStatus.CLOSED,
                entry_time=_as_utc(_SESSION_OPEN + timedelta(minutes=10)),
                exit_time=_as_utc(_SESSION_OPEN + timedelta(minutes=20)),
                signal="BUY_PE",
                result=TradeResult.WIN,
            )
        )
        db.commit()

        chart = get_index_intraday_charts(db, day=_DAY)[0]

        assert len(chart["markers"]) == 2
        entry, exit_ = chart["markers"]
        assert entry["kind"] == "ENTRY"
        assert entry["bar_index"] == 1
        assert entry["strategy"] == "Agentic AI"
        assert entry["result"] is None
        assert exit_["kind"] == "EXIT"
        assert exit_["bar_index"] == 2
        assert exit_["price"] == 57120.0
        assert exit_["time_label"] == "09:35"
        assert exit_["result"] == "WIN"

    def test_excludes_signal_and_ai_origination_trades(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        db.add(_trade(trade_id="t-signal", origin="SIGNAL"))
        db.add(_trade(trade_id="t-origin", origin="AI_ORIGIN_OPENAI"))
        db.add(_trade(trade_id="t-alt", origin="AI_ALT_CLAUDE"))
        db.commit()

        chart = get_index_intraday_charts(db, day=_DAY)[0]

        assert chart["markers"] == []

    def test_excludes_trade_on_a_different_index(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_index("NIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        db.add(_candle("NIFTY", 0, 24000.0))
        db.add(_trade(trade_id="t-nifty", origin="AUTONOMOUS_AI", index_symbol="NIFTY"))
        db.commit()

        charts = {c["symbol"]: c for c in get_index_intraday_charts(db, day=_DAY)}

        assert charts["BANKNIFTY"]["markers"] == []
        assert len(charts["NIFTY"]["markers"]) == 1

    def test_excludes_trade_from_a_different_day(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.add(_candle("BANKNIFTY", 0, 57000.0))
        other_day = _SESSION_OPEN - timedelta(days=1)
        db.add(
            _trade(
                trade_id="t-yesterday",
                origin="AUTONOMOUS_AI",
                entry_time=_as_utc(other_day + timedelta(minutes=10)),
            )
        )
        db.commit()

        chart = get_index_intraday_charts(db, day=_DAY)[0]

        assert chart["markers"] == []

    def test_defaults_to_today_when_no_day_given(self):
        db = _make_session()
        db.add(_index("BANKNIFTY"))
        db.commit()

        # No candles seeded for "today" (real wall-clock), so this just
        # confirms the call doesn't raise and returns the one enabled index.
        charts = get_index_intraday_charts(db)
        assert len(charts) == 1
        assert charts[0]["symbol"] == "BANKNIFTY"
