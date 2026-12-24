from __future__ import annotations

import logging
import os
import time

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()


def _resolve_database_url(raw_url: str) -> str:
    if not raw_url.startswith("sqlite:///"):
        return raw_url
    sqlite_path = raw_url.replace("sqlite:///", "", 1)
    if not sqlite_path or sqlite_path == ":memory:":
        return raw_url
    path = Path(sqlite_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.getenv("DATABASE_URL"):
        return raw_url
    if path.name != "platform.sqlite3":
        return raw_url
    fallback = path.parent / "banknifty_bot.db"
    if not fallback.exists():
        return raw_url
    try:
        probe_engine = create_engine(
            raw_url,
            connect_args={"check_same_thread": False},
            future=True,
        )
        with probe_engine.connect() as connection:
            count = connection.execute(text("SELECT COUNT(1) FROM ai_context_logs")).scalar_one()
        probe_engine.dispose()
        if int(count) > 0:
            return raw_url
    except Exception:
        pass
    return f"sqlite:///{fallback.as_posix()}"


resolved_database_url = _resolve_database_url(settings.database_url)
if resolved_database_url.startswith("sqlite:///"):
    sqlite_path = resolved_database_url.replace("sqlite:///", "", 1)
    if sqlite_path and sqlite_path != ":memory:":
        Path(sqlite_path).expanduser().parent.mkdir(parents=True, exist_ok=True)

# timeout=10: sqlite3's own busy-wait budget (seconds) before raising
# "database is locked" -- the driver default is only 5s. Six-plus scheduler
# jobs (as of the 5 Sep Validated Signal rebuild, including a 5-second
# interval job) can now genuinely land concurrent writes against this one
# file; 7 Sep 2026 saw a real ~20-minute cascade of "database is locked"
# errors that ended with systemd SIGKILLing the process on a timeout. 10s
# gives real headroom without letting one stuck job tie up a scheduler
# thread for too long.
#
# pool_timeout=5 (9 Sep 2026): this sits IN FRONT OF the busy_timeout above,
# and until now had no explicit value -- SQLAlchemy's QueuePool default is
# 30s. That default was masking, not preventing, a real problem: when the
# pool's 15 slots (pool_size=5 + max_overflow=10, also SQLAlchemy defaults,
# still unset on purpose -- see the module docstring note below on why a
# bigger pool is not the fix) are all checked out -- which the 9 Sep "portal
# unresponsive during market hours" investigation traced to several
# scheduler jobs holding a session open across a SmartAPI call serialized by
# the shared 1.3s quote throttle -- a 16th request used to hang silently for
# up to 30 seconds before finally raising. 5s makes exhaustion fail LOUDLY
# and quickly (a clear "QueuePool limit... reached, connection timed out"
# in the log) instead of reading as a generic, unexplained slow request.
# This is deliberately NOT a pool_size increase: a bigger pool would let the
# same underlying contention (sessions held across throttled network calls)
# hide for longer before the ceiling is hit, not remove it. Phase 2a of that
# investigation (never hold a session across a SmartAPI/LLM/throttle wait)
# is the actual fix; this is the fast-failure/observability half of it.
engine = create_engine(
    resolved_database_url,
    connect_args={"check_same_thread": False, "timeout": 10} if settings.database_url.startswith("sqlite") else {},
    pool_timeout=5,
    future=True,
)


_POOL_CHECKOUT_WARN_SECONDS = 1.0


def _wrap_pool_connect_with_timing(pool: object, threshold_seconds: float = _POOL_CHECKOUT_WARN_SECONDS) -> None:
    """Logs a WARNING whenever checking a connection out of `pool` takes
    longer than `threshold_seconds` -- the actual signal that request-side
    DB sessions are starting to queue for a pool slot, not just that one
    query happened to be slow. SQLAlchemy's own Pool events (checkout/
    checkin/connect) all fire only AFTER a connection has already been
    obtained -- there is no built-in "waited Ns for a slot" event -- so this
    wraps Pool.connect() itself, the actual method that blocks on
    QueuePool's internal queue when every slot is checked out, rather than
    only observing that a connection eventually arrived."""
    original_connect = pool.connect

    def _timed_connect(*args: object, **kwargs: object) -> object:
        started = time.monotonic()
        try:
            return original_connect(*args, **kwargs)
        finally:
            elapsed = time.monotonic() - started
            if elapsed > threshold_seconds:
                checked_out = getattr(pool, "checkedout", lambda: "?")()
                overflow = getattr(pool, "overflow", lambda: "?")()
                logger.warning(
                    "[DB_POOL] Connection checkout took %.2fs (> %.1fs threshold) -- "
                    "the pool may be under contention (checked_out=%s, overflow=%s)",
                    elapsed, threshold_seconds, checked_out, overflow,
                )

    pool.connect = _timed_connect


_wrap_pool_connect_with_timing(engine.pool)

if resolved_database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, connection_record) -> None:
        # WAL mode is the other half of the 7 Sep fix: the default rollback-
        # journal mode blocks every reader while a writer holds the lock,
        # which is exactly the contention pattern that produced that
        # incident's error cascade. WAL lets readers proceed concurrently
        # with a single writer -- only writer-vs-writer still serializes,
        # which the busy_timeout above now absorbs instead of raising
        # immediately. synchronous=NORMAL is the documented safe pairing
        # with WAL (still durable across an application crash, only trades
        # away safety against an OS-level power loss, an acceptable trade
        # for this app's own risk profile).
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from app import db_models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _ensure_columns()
    _backfill_trade_costs()
    _seed_default_strategy()
    _seed_default_ai_settings()
    _seed_default_indexes()


def _backfill_trade_costs() -> None:
    """Populate estimated_cost/net_pnl on closed trades that predate those
    columns. Unlike the forward-only diagnostic fields, cost IS fully derivable
    after the fact -- it's a pure function of entry price, exit price and
    quantity, all of which every closed row already has. Backfilling means the
    cost picture is available immediately on the existing 21-24 Jul set rather
    than only on trades from here on.

    Converges after one pass: any real round trip costs at least the Rs 40
    brokerage, so a backfilled row never matches the estimated_cost == 0 filter
    again. Re-runs on later startups are a single cheap query.
    """
    from app.db_models import StrategyTrade
    from app.trade_costs import estimate_round_trip_cost

    with Session(engine) as session:
        pending = list(
            session.scalars(
                select(StrategyTrade).where(
                    StrategyTrade.status == "CLOSED",
                    StrategyTrade.estimated_cost == 0.0,
                    StrategyTrade.exit_price.is_not(None),
                )
            )
        )
        if not pending:
            return
        for trade in pending:
            trade.estimated_cost = estimate_round_trip_cost(
                trade.entry_price, trade.exit_price, trade.quantity
            ).total
            trade.net_pnl = round(trade.profit_loss - trade.estimated_cost, 2)
        session.commit()


def _ensure_columns() -> None:
    inspector = inspect(engine)
    table_names = inspector.get_table_names()
    if "strategy_configs" not in table_names:
        return
    existing = {column["name"] for column in inspector.get_columns("strategy_configs")}
    statements = {
        "paper_trade": "ALTER TABLE strategy_configs ADD COLUMN paper_trade BOOLEAN NOT NULL DEFAULT 1",
        "live_trade": "ALTER TABLE strategy_configs ADD COLUMN live_trade BOOLEAN NOT NULL DEFAULT 0",
        "lots_per_trade": "ALTER TABLE strategy_configs ADD COLUMN lots_per_trade INTEGER NOT NULL DEFAULT 1",
        "capital_per_trade": "ALTER TABLE strategy_configs ADD COLUMN capital_per_trade FLOAT NOT NULL DEFAULT 0.0",
        "sl_mode": "ALTER TABLE strategy_configs ADD COLUMN sl_mode VARCHAR(16) NOT NULL DEFAULT 'FIXED'",
        "trailing_activation_percent": "ALTER TABLE strategy_configs ADD COLUMN trailing_activation_percent FLOAT NOT NULL DEFAULT 10.0",
        "trailing_offset_percent": "ALTER TABLE strategy_configs ADD COLUMN trailing_offset_percent FLOAT NOT NULL DEFAULT 5.0",
        "max_trades_per_day": "ALTER TABLE strategy_configs ADD COLUMN max_trades_per_day INTEGER NOT NULL DEFAULT 2",
        "max_consecutive_losses": "ALTER TABLE strategy_configs ADD COLUMN max_consecutive_losses INTEGER NOT NULL DEFAULT 2",
        "daily_max_loss_percent": "ALTER TABLE strategy_configs ADD COLUMN daily_max_loss_percent FLOAT NOT NULL DEFAULT -20.0",
        "index_symbol": "ALTER TABLE strategy_configs ADD COLUMN index_symbol VARCHAR(32) NOT NULL DEFAULT 'BANKNIFTY'",
        "expiry_itm_strikes": "ALTER TABLE strategy_configs ADD COLUMN expiry_itm_strikes INTEGER NOT NULL DEFAULT 1",
    }
    with engine.begin() as connection:
        for column, statement in statements.items():
            if column not in existing:
                connection.execute(text(statement))
    if "strategy_trades" in table_names:
        existing_trade_columns = {column["name"] for column in inspector.get_columns("strategy_trades")}
        trade_statements = {
            "highest_price": "ALTER TABLE strategy_trades ADD COLUMN highest_price FLOAT",
            "live_entry_quote": "ALTER TABLE strategy_trades ADD COLUMN live_entry_quote FLOAT",
            "live_exit_quote": "ALTER TABLE strategy_trades ADD COLUMN live_exit_quote FLOAT",
            "live_fill_status": "ALTER TABLE strategy_trades ADD COLUMN live_fill_status VARCHAR(16)",
            "lowest_price": "ALTER TABLE strategy_trades ADD COLUMN lowest_price FLOAT",
            "trailing_active": "ALTER TABLE strategy_trades ADD COLUMN trailing_active BOOLEAN NOT NULL DEFAULT 0",
            "trailing_stop": "ALTER TABLE strategy_trades ADD COLUMN trailing_stop FLOAT",
            "index_symbol": "ALTER TABLE strategy_trades ADD COLUMN index_symbol VARCHAR(32) NOT NULL DEFAULT 'BANKNIFTY'",
            "origin": "ALTER TABLE strategy_trades ADD COLUMN origin VARCHAR(32) NOT NULL DEFAULT 'SIGNAL'",
            "source_trade_id": "ALTER TABLE strategy_trades ADD COLUMN source_trade_id VARCHAR(64)",
            "ai_action": "ALTER TABLE strategy_trades ADD COLUMN ai_action VARCHAR(16)",
            "ai_confidence": "ALTER TABLE strategy_trades ADD COLUMN ai_confidence FLOAT",
            "ai_reasoning": "ALTER TABLE strategy_trades ADD COLUMN ai_reasoning TEXT",
            "sl_mode": "ALTER TABLE strategy_trades ADD COLUMN sl_mode VARCHAR(16)",
            "investment_amount": "ALTER TABLE strategy_trades ADD COLUMN investment_amount FLOAT NOT NULL DEFAULT 0.0",
            # Nullable on purpose -- these are forward-only diagnostic captures
            # and cannot be backfilled, so NULL honestly means "not recorded
            # for this trade" rather than a fabricated default.
            "estimated_cost": "ALTER TABLE strategy_trades ADD COLUMN estimated_cost FLOAT NOT NULL DEFAULT 0.0",
            "net_pnl": "ALTER TABLE strategy_trades ADD COLUMN net_pnl FLOAT NOT NULL DEFAULT 0.0",
            "spot_at_entry": "ALTER TABLE strategy_trades ADD COLUMN spot_at_entry FLOAT",
            "day_ohlc_present": "ALTER TABLE strategy_trades ADD COLUMN day_ohlc_present BOOLEAN",
            "tick_sample_count": "ALTER TABLE strategy_trades ADD COLUMN tick_sample_count INTEGER",
            "market_context_json": "ALTER TABLE strategy_trades ADD COLUMN market_context_json TEXT",
            "stop_index_points": "ALTER TABLE strategy_trades ADD COLUMN stop_index_points FLOAT",
            "stop_atr_multiple": "ALTER TABLE strategy_trades ADD COLUMN stop_atr_multiple FLOAT",
            "target_index_points": "ALTER TABLE strategy_trades ADD COLUMN target_index_points FLOAT",
            "target_atr_multiple": "ALTER TABLE strategy_trades ADD COLUMN target_atr_multiple FLOAT",
            "risk_units_extrapolated": "ALTER TABLE strategy_trades ADD COLUMN risk_units_extrapolated BOOLEAN",
            "calibration_bucket_matched": "ALTER TABLE strategy_trades ADD COLUMN calibration_bucket_matched BOOLEAN",
            "trail_activate_percent": "ALTER TABLE strategy_trades ADD COLUMN trail_activate_percent FLOAT",
            "trail_width_percent": "ALTER TABLE strategy_trades ADD COLUMN trail_width_percent FLOAT",
            "data_stale": "ALTER TABLE strategy_trades ADD COLUMN data_stale BOOLEAN",
            # Forward-only, like data_stale: whether the other provider held the
            # same strike and side at entry is not reconstructible for trades
            # that predate the column, and a fabricated False would read as an
            # observed fact.
            "concurrent_correlated_entry": "ALTER TABLE strategy_trades ADD COLUMN concurrent_correlated_entry BOOLEAN",
            "correlated_with_trade_id": "ALTER TABLE strategy_trades ADD COLUMN correlated_with_trade_id VARCHAR(64)",
            "ai_setup_quality": "ALTER TABLE strategy_trades ADD COLUMN ai_setup_quality FLOAT",
            "ai_entry_quality": "ALTER TABLE strategy_trades ADD COLUMN ai_entry_quality FLOAT",
            "ai_risk_quality": "ALTER TABLE strategy_trades ADD COLUMN ai_risk_quality FLOAT",
            "ai_market_alignment": "ALTER TABLE strategy_trades ADD COLUMN ai_market_alignment FLOAT",
            "structural_stop_level": "ALTER TABLE strategy_trades ADD COLUMN structural_stop_level FLOAT",
            "structural_target_level": "ALTER TABLE strategy_trades ADD COLUMN structural_target_level FLOAT",
        }
        with engine.begin() as connection:
            for column, statement in trade_statements.items():
                if column not in existing_trade_columns:
                    connection.execute(text(statement))
            # Backfill: existing rows get investment_amount=0.0 from the ALTER
            # above, but it's directly derivable from columns that already
            # exist on every row (entry_price * quantity) -- compute it once
            # for any row still sitting at the default so historical trades
            # aren't stuck showing zero capital invested.
            if "investment_amount" not in existing_trade_columns:
                connection.execute(
                    text(
                        "UPDATE strategy_trades SET investment_amount = ROUND(entry_price * quantity, 2) "
                        "WHERE investment_amount = 0.0"
                    )
                )
    if "index_configs" in table_names:
        existing_index_columns = {column["name"] for column in inspector.get_columns("index_configs")}
        index_statements = {
            "ai_origination_live_trade": "ALTER TABLE index_configs ADD COLUMN ai_origination_live_trade BOOLEAN NOT NULL DEFAULT 0",
        }
        with engine.begin() as connection:
            for column, statement in index_statements.items():
                if column not in existing_index_columns:
                    connection.execute(text(statement))
    if "daily_stats" in table_names:
        existing_daily_stats_columns = {column["name"] for column in inspector.get_columns("daily_stats")}
        daily_stats_statements = {
            "pnl_amount": "ALTER TABLE daily_stats ADD COLUMN pnl_amount FLOAT NOT NULL DEFAULT 0.0",
        }
        with engine.begin() as connection:
            for column, statement in daily_stats_statements.items():
                if column not in existing_daily_stats_columns:
                    connection.execute(text(statement))
    if "ai_settings" in table_names:
        existing_ai_columns = {column["name"] for column in inspector.get_columns("ai_settings")}
        ai_statements = {
            "secondary_enabled": "ALTER TABLE ai_settings ADD COLUMN secondary_enabled BOOLEAN NOT NULL DEFAULT 0",
            "secondary_provider": "ALTER TABLE ai_settings ADD COLUMN secondary_provider VARCHAR(32) NOT NULL DEFAULT 'claude'",
            "secondary_model": "ALTER TABLE ai_settings ADD COLUMN secondary_model VARCHAR(128) NOT NULL DEFAULT ''",
            "secondary_api_key": "ALTER TABLE ai_settings ADD COLUMN secondary_api_key VARCHAR(512) NOT NULL DEFAULT ''",
            "secondary_base_url": "ALTER TABLE ai_settings ADD COLUMN secondary_base_url VARCHAR(512) NOT NULL DEFAULT ''",
            "ai_origination_max_sl_percent": "ALTER TABLE ai_settings ADD COLUMN ai_origination_max_sl_percent FLOAT NOT NULL DEFAULT 50.0",
            "ai_origination_max_same_direction_losses": "ALTER TABLE ai_settings ADD COLUMN ai_origination_max_same_direction_losses INTEGER NOT NULL DEFAULT 2",
            "ai_origination_trail_activate_percent": "ALTER TABLE ai_settings ADD COLUMN ai_origination_trail_activate_percent FLOAT NOT NULL DEFAULT 8.0",
            "ai_origination_chop_gate_enabled": "ALTER TABLE ai_settings ADD COLUMN ai_origination_chop_gate_enabled BOOLEAN NOT NULL DEFAULT 0",
            "ai_origination_chop_gate_min_efficiency_ratio": "ALTER TABLE ai_settings ADD COLUMN ai_origination_chop_gate_min_efficiency_ratio FLOAT NOT NULL DEFAULT 0.3",
            "ai_origination_enabled": "ALTER TABLE ai_settings ADD COLUMN ai_origination_enabled BOOLEAN NOT NULL DEFAULT 1",
            "reasoning_effort": "ALTER TABLE ai_settings ADD COLUMN reasoning_effort VARCHAR(16) NOT NULL DEFAULT 'medium'",
        }
        with engine.begin() as connection:
            for column, statement in ai_statements.items():
                if column not in existing_ai_columns:
                    connection.execute(text(statement))
    if "agentic_ai_settings" in table_names:
        existing_agentic_columns = {column["name"] for column in inspector.get_columns("agentic_ai_settings")}
        agentic_statements = {
            "account_capital_rupees": "ALTER TABLE agentic_ai_settings ADD COLUMN account_capital_rupees FLOAT NOT NULL DEFAULT 100000.0",
            "max_risk_percent_per_trade": "ALTER TABLE agentic_ai_settings ADD COLUMN max_risk_percent_per_trade FLOAT NOT NULL DEFAULT 1.0",
            "max_daily_loss_percent": "ALTER TABLE agentic_ai_settings ADD COLUMN max_daily_loss_percent FLOAT NOT NULL DEFAULT 3.0",
            "max_concurrent_positions": "ALTER TABLE agentic_ai_settings ADD COLUMN max_concurrent_positions INTEGER NOT NULL DEFAULT 1",
            "max_capital_deployed_percent": "ALTER TABLE agentic_ai_settings ADD COLUMN max_capital_deployed_percent FLOAT NOT NULL DEFAULT 20.0",
            "nominal_stop_percent": "ALTER TABLE agentic_ai_settings ADD COLUMN nominal_stop_percent FLOAT NOT NULL DEFAULT 15.0",
            "nominal_target_percent": "ALTER TABLE agentic_ai_settings ADD COLUMN nominal_target_percent FLOAT NOT NULL DEFAULT 30.0",
            # 22 Nov 2026: preserves current behaviour -- DEFAULT 0, so
            # deploying this changes nothing until an admin opts in.
            "flow_confirmation_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN flow_confirmation_enabled BOOLEAN NOT NULL DEFAULT 0",
            # 10 Dec 2026: DEFAULT 0 -- lessons only reach the live prompt
            # once an admin opts in.
            "learning_feedback_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN learning_feedback_enabled BOOLEAN NOT NULL DEFAULT 0",
            "post_win_cooldown_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN post_win_cooldown_enabled BOOLEAN NOT NULL DEFAULT 0",
            "post_win_cooldown_minutes": "ALTER TABLE agentic_ai_settings ADD COLUMN post_win_cooldown_minutes INTEGER NOT NULL DEFAULT 30",
            "chop_gate_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN chop_gate_enabled BOOLEAN NOT NULL DEFAULT 0",
            # 19 Dec 2026: DEFAULT 0 -- Nifty keeps trading until an admin pauses it.
            "nifty_entries_paused": "ALTER TABLE agentic_ai_settings ADD COLUMN nifty_entries_paused BOOLEAN NOT NULL DEFAULT 0",
            # 24 Dec 2026: both DEFAULT 0 -- nothing is logged and no shadow
            # runs until an admin ticks them on Agentic AI > Settings.
            "prompt_logging_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN prompt_logging_enabled BOOLEAN NOT NULL DEFAULT 0",
            "shadow_prompts_enabled": "ALTER TABLE agentic_ai_settings ADD COLUMN shadow_prompts_enabled BOOLEAN NOT NULL DEFAULT 0",
        }
        with engine.begin() as connection:
            for column, statement in agentic_statements.items():
                if column not in existing_agentic_columns:
                    connection.execute(text(statement))
    if "settings" in table_names:
        existing_settings_columns = {column["name"] for column in inspector.get_columns("settings")}
        settings_statements = {
            "trading_start_time": "ALTER TABLE settings ADD COLUMN trading_start_time VARCHAR(8) NOT NULL DEFAULT '09:45'",
            "giveback_ratio_stop_enabled": "ALTER TABLE settings ADD COLUMN giveback_ratio_stop_enabled BOOLEAN NOT NULL DEFAULT 0",
            # 18 Nov 2026: DEFAULT 0 is deliberate, not this table's usual
            # "preserve current behaviour" default -- see PlatformSettings.
            # quick_scalp_enabled's own comment. SQLite applies this literal
            # default to the existing settings row too, so the migration
            # itself turns Quick Scalp off on deploy.
            "quick_scalp_enabled": "ALTER TABLE settings ADD COLUMN quick_scalp_enabled BOOLEAN NOT NULL DEFAULT 0",
            # 18 Nov 2026: mid-range (1-12% MFE) giveback cap for Agentic AI --
            # see PlatformSettings.agentic_midrange_giveback_enabled's own
            # comment. DEFAULT 0/2.0/0.6 here matches each column's own model
            # default -- this table's usual "preserve current behaviour"
            # convention, unlike quick_scalp_enabled above.
            "agentic_midrange_giveback_enabled": "ALTER TABLE settings ADD COLUMN agentic_midrange_giveback_enabled BOOLEAN NOT NULL DEFAULT 0",
            "agentic_midrange_giveback_floor_percent": "ALTER TABLE settings ADD COLUMN agentic_midrange_giveback_floor_percent FLOAT NOT NULL DEFAULT 2.0",
            "agentic_midrange_giveback_ratio": "ALTER TABLE settings ADD COLUMN agentic_midrange_giveback_ratio FLOAT NOT NULL DEFAULT 0.6",
            # 2 Dec 2026: same mid-range giveback cap, now for Autonomous AI --
            # see PlatformSettings.autonomous_midrange_giveback_enabled's own
            # comment. DEFAULT 0/2.0/0.6 matches each column's own model
            # default -- this table's usual "preserve current behaviour"
            # convention.
            "autonomous_midrange_giveback_enabled": "ALTER TABLE settings ADD COLUMN autonomous_midrange_giveback_enabled BOOLEAN NOT NULL DEFAULT 0",
            "autonomous_midrange_giveback_floor_percent": "ALTER TABLE settings ADD COLUMN autonomous_midrange_giveback_floor_percent FLOAT NOT NULL DEFAULT 2.0",
            "autonomous_midrange_giveback_ratio": "ALTER TABLE settings ADD COLUMN autonomous_midrange_giveback_ratio FLOAT NOT NULL DEFAULT 0.6",
            # 9 Dec 2026: Autonomous AI minimum hold before a model discretion
            # exit -- see PlatformSettings.autonomous_min_hold_enabled. Off by
            # default, preserving current behaviour.
            "autonomous_min_hold_enabled": "ALTER TABLE settings ADD COLUMN autonomous_min_hold_enabled BOOLEAN NOT NULL DEFAULT 0",
            "autonomous_min_hold_minutes": "ALTER TABLE settings ADD COLUMN autonomous_min_hold_minutes INTEGER NOT NULL DEFAULT 20",
            "agentic_live_orders_enabled": "ALTER TABLE settings ADD COLUMN agentic_live_orders_enabled BOOLEAN NOT NULL DEFAULT 0",
            "autonomous_live_orders_enabled": "ALTER TABLE settings ADD COLUMN autonomous_live_orders_enabled BOOLEAN NOT NULL DEFAULT 0",
            "live_daily_loss_limit_rupees": "ALTER TABLE settings ADD COLUMN live_daily_loss_limit_rupees FLOAT NOT NULL DEFAULT 2000.0",
        }
        with engine.begin() as connection:
            for column, statement in settings_statements.items():
                if column not in existing_settings_columns:
                    connection.execute(text(statement))
    if "ai_origination_logs" in table_names:
        existing_log_columns = {column["name"] for column in inspector.get_columns("ai_origination_logs")}
        log_statements = {
            "setup_quality": "ALTER TABLE ai_origination_logs ADD COLUMN setup_quality FLOAT",
            "entry_quality": "ALTER TABLE ai_origination_logs ADD COLUMN entry_quality FLOAT",
            "risk_quality": "ALTER TABLE ai_origination_logs ADD COLUMN risk_quality FLOAT",
            "market_alignment": "ALTER TABLE ai_origination_logs ADD COLUMN market_alignment FLOAT",
            "chop_efficiency_ratio": "ALTER TABLE ai_origination_logs ADD COLUMN chop_efficiency_ratio FLOAT",
        }
        with engine.begin() as connection:
            for column, statement in log_statements.items():
                if column not in existing_log_columns:
                    connection.execute(text(statement))


def _seed_default_strategy() -> None:
    from sqlalchemy import select

    from app.db_models import StrategyConfig, StrategyStats, TradingMode

    with SessionLocal() as db:
        strategies = db.scalars(select(StrategyConfig)).all()
        if strategies:
            # At least one strategy already exists (possibly renamed by the user via
            # the settings UI), so never attempt to create another "default" one.
            # Just make sure every existing strategy has a matching stats row.
            existing_stat_names = {row.strategy_name for row in db.scalars(select(StrategyStats)).all()}
            added = False
            for strategy in strategies:
                if strategy.name not in existing_stat_names:
                    db.add(StrategyStats(strategy_name=strategy.name))
                    added = True
            if added:
                db.commit()
            return
        strategy = StrategyConfig(
            name=settings.default_strategy_name,
            enabled=True,
            mode=TradingMode.PAPER,
            tp_percent=20.0,
            sl_percent=10.0,
            max_active_trades=1,
            lots_per_trade=1,
            paper_trade=True,
            live_trade=False,
        )
        db.add(strategy)
        db.add(StrategyStats(strategy_name=strategy.name))
        db.commit()


def _seed_default_ai_settings() -> None:
    from sqlalchemy import select

    from app.db_models import AISettings

    with SessionLocal() as db:
        settings_row = db.scalar(select(AISettings).limit(1))
        if settings_row is None:
            db.add(AISettings(id=1))
            db.commit()


def _seed_default_indexes() -> None:
    from sqlalchemy import select

    from app.db_models import IndexConfig, IndexSymbol

    defaults = [
        dict(
            symbol=IndexSymbol.BANKNIFTY,
            display_name="Bank Nifty",
            exchange_segment="NFO",
            instrument_name="BANKNIFTY",
            spot_exchange=settings.banknifty_spot_exchange,
            spot_symbol=settings.banknifty_spot_symbol,
            spot_token=settings.banknifty_spot_token,
            lot_size=settings.banknifty_lot_size,
            strike_interval=100,
            enabled=True,
        ),
        dict(
            symbol=IndexSymbol.NIFTY,
            display_name="Nifty 50",
            exchange_segment="NFO",
            instrument_name="NIFTY",
            spot_exchange="NSE",
            spot_symbol="Nifty 50",
            spot_token="",
            lot_size=75,
            strike_interval=50,
            enabled=False,
        ),
        dict(
            symbol=IndexSymbol.SENSEX,
            display_name="Sensex",
            exchange_segment="BFO",
            instrument_name="SENSEX",
            spot_exchange="BSE",
            spot_symbol="SENSEX",
            spot_token="",
            lot_size=20,
            strike_interval=100,
            enabled=False,
        ),
    ]
    with SessionLocal() as db:
        for row in defaults:
            existing = db.scalar(select(IndexConfig).where(IndexConfig.symbol == row["symbol"]))
            if existing is None:
                db.add(IndexConfig(**row))
        db.commit()
