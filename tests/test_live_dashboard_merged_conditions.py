"""5 Dec 2026: "Market conditions should be merged in charts" and "Todays
highlight should be removed" -- both direct instructions. _live_dashboard_data
now zips get_autonomous_ai_market_conditions onto each get_index_intraday_
charts entry (by symbol) instead of carrying them as two separate top-level
keys, and no longer computes/exposes today_highlights at all (the rendering
is gone from live_dashboard.html; get_autonomous_ai_today_highlights itself
is left unwired in app/platform.py, same "unwire but don't delete" precedent
used elsewhere in this project).

30 Dec 2026: the conditions now come from get_agentic_ai_market_conditions
(Agentic AI's own log/snapshot) -- Autonomous AI was paused 23 Dec and its
log had frozen.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.dashboard_routes import _live_dashboard_data
from app.ai import agentic_snapshot
from app.db_models import AgenticAILog, Base, IndexConfig
from app.time_utils import utc_now


def _make_session() -> Session:
    agentic_snapshot.clear()
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return Session(engine)


class _NullSmartAPI:
    def get_index_spot(self, index):
        raise AssertionError("must not be called in this test")


def _seed_index(db: Session, symbol: str, display_name: str) -> None:
    db.add(IndexConfig(symbol=symbol, display_name=display_name, enabled=True))
    db.commit()


def _seed_log(db: Session, *, index_name: str, trend_regime: str, adx: float) -> None:
    db.add(
        AgenticAILog(
            timestamp=utc_now() - timedelta(minutes=1),
            index_name=index_name,
            raw_decision="NONE",
            trend_regime=trend_regime,
            adx=adx,
            vwap_relation="ABOVE_VWAP",
        )
    )
    db.commit()


def test_payload_has_no_separate_conditions_or_today_highlights_keys():
    db = _make_session()
    _seed_index(db, "BANKNIFTY", "Bank Nifty")

    data = _live_dashboard_data(db, _NullSmartAPI(), live_feed_store=None)

    assert "conditions" not in data
    assert "today_highlights" not in data
    assert "charts" in data


def test_each_chart_entry_carries_its_own_merged_conditions():
    db = _make_session()
    _seed_index(db, "BANKNIFTY", "Bank Nifty")
    _seed_log(db, index_name="BANKNIFTY", trend_regime="BEARISH", adx=26.5)

    data = _live_dashboard_data(db, _NullSmartAPI(), live_feed_store=None)

    assert len(data["charts"]) == 1
    chart = data["charts"][0]
    assert chart["symbol"] == "BANKNIFTY"
    assert chart["conditions"] is not None
    assert chart["conditions"]["trend_regime"] == "BEARISH"
    assert chart["conditions"]["adx"] == 26.5


def test_each_index_gets_its_own_conditions_not_a_shared_or_swapped_one():
    db = _make_session()
    _seed_index(db, "BANKNIFTY", "Bank Nifty")
    _seed_index(db, "NIFTY", "Nifty 50")
    _seed_log(db, index_name="BANKNIFTY", trend_regime="BEARISH", adx=26.5)
    _seed_log(db, index_name="NIFTY", trend_regime="BULLISH", adx=18.2)

    data = _live_dashboard_data(db, _NullSmartAPI(), live_feed_store=None)

    by_symbol = {c["symbol"]: c for c in data["charts"]}
    assert by_symbol["BANKNIFTY"]["conditions"]["trend_regime"] == "BEARISH"
    assert by_symbol["NIFTY"]["conditions"]["trend_regime"] == "BULLISH"


def test_chart_conditions_default_placeholder_when_no_log_exists_yet():
    db = _make_session()
    _seed_index(db, "BANKNIFTY", "Bank Nifty")

    data = _live_dashboard_data(db, _NullSmartAPI(), live_feed_store=None)

    chart = data["charts"][0]
    assert chart["conditions"]["tradability"] == "UNKNOWN"
    assert chart["conditions"]["trend_regime"] is None
