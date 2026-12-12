"""Real-money order path for Autonomous AI and Agentic AI (12 Dec 2026).

Both strategies were structurally paper-only until this module: their open
functions hard-coded TradingMode.PAPER and never called the broker. This adds
the live path, deliberately behind more gates than the older rule-based
strategies' live path (app.multi_strategy), because these are the first
LLM-driven strategies in this app that can move real money.

A new entry goes LIVE only when ALL of these hold (decide_live_mode):

1. The strategy's own admin opt-in (PlatformSettings.agentic_live_orders_enabled
   / autonomous_live_orders_enabled), OFF by default -- deploying this changes
   nothing.
2. The server-side SMARTAPI_LIVE_TRADING env var -- the same second key every
   live path in this app requires. place_market_order independently no-ops to
   "PAPER_ORDER" if it's off.
3. The bot is RUNNING and trading is allowed (app.platform.trading_allowed) --
   so the existing Kill Switch / Stop button stops new real-money entries.
   Paper entries are unaffected by this gate, exactly as before.
4. Today's realized net P&L on this strategy's LIVE trades is above
   -PlatformSettings.live_daily_loss_limit_rupees. Once breached, new entries
   fall back to PAPER for the rest of the day (the paper track record keeps
   accumulating; no more real money is risked).

When an entry goes live it is always exactly 1 lot, whatever the strategy's
own sizing says (Agentic AI's risk-based sizing can ask for more) -- the
"start at the smallest real size" step agreed before going live.

Fills are confirmed, not assumed (place_and_confirm): the order book is polled
for a few seconds and the broker's real average price becomes the trade's
entry/exit price, so the paper-vs-real slippage question can be measured from
the trades table directly. Three outcomes:

- FILLED: real average price used.
- REJECTED: no position exists. Entry -> no trade opened. Exit -> the close is
  aborted and the trade stays OPEN, so the 30s monitor retries next tick.
- UNCONFIRMED: the order was accepted but no final status within the polling
  window. A real position may exist, so it is recorded (entry) or closed in
  the DB (exit) at the LTP and a loud Telegram alert asks the user to check
  the broker. Never silently dropped: an untracked real position is the worst
  failure mode here, and retrying an exit that may already have filled could
  sell twice.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db_models import StrategyTrade, TradeStatus, TradingMode
from app.models import OptionContract
from app.platform import get_or_create_settings, log_event, trading_allowed
from app.telegram_service import TelegramService
from app.time_utils import to_ist, utc_now

logger = logging.getLogger(__name__)

AGENTIC_ORIGIN = "AGENTIC_AI"
AUTONOMOUS_ORIGIN = "AUTONOMOUS_AI"
# Origins whose LIVE exits go through place_and_confirm in
# MultiStrategyTradeManager.close_trade. Rule-based SIGNAL live exits are
# deliberately left on their existing, unconfirmed path -- those strategies are
# under their own change freeze (see CLAUDE.md's shared-FIXED-branch hazard).
CONFIRMED_LIVE_ORIGINS = frozenset({AGENTIC_ORIGIN, AUTONOMOUS_ORIGIN})

FILLED = "FILLED"
REJECTED = "REJECTED"
UNCONFIRMED = "UNCONFIRMED"
PAPER = "PAPER"  # place_market_order returned PAPER_ORDER: server flag off at call time

_POLL_ATTEMPTS = 6
_POLL_INTERVAL_SECONDS = 1.0
_REJECTED_STATUSES = {"rejected", "cancelled", "canceled"}


@dataclass
class LiveOrderResult:
    status: str
    order_id: Optional[str]
    average_price: Optional[float]
    filled_quantity: Optional[int]
    message: str


def _to_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def place_and_confirm(
    smartapi: Any,
    contract: OptionContract,
    transaction_type: str,
    quantity: int,
    *,
    poll_attempts: int = _POLL_ATTEMPTS,
    poll_interval: float = _POLL_INTERVAL_SECONDS,
    sleep: Optional[Callable[[float], None]] = None,
) -> LiveOrderResult:
    """Places a real MARKET order and polls the order book for its final
    status. Never raises: a placement failure is reported as REJECTED (no
    order reached the exchange), so callers handle every outcome explicitly."""
    sleep = sleep or time.sleep
    try:
        order_id = smartapi.place_market_order(contract, transaction_type, quantity)
    except Exception as exc:
        return LiveOrderResult(REJECTED, None, None, None, f"order placement failed: {exc}")
    if order_id == "PAPER_ORDER":
        return LiveOrderResult(PAPER, order_id, None, None, "server live-trading flag is off")
    if not order_id:
        return LiveOrderResult(REJECTED, None, None, None, "broker returned no order id")

    last_status = "unknown"
    filled: Optional[int] = None
    for attempt in range(poll_attempts):
        if attempt:
            sleep(poll_interval)
        try:
            row = smartapi.get_order_status(order_id)
        except Exception as exc:
            last_status = f"order book read failed: {exc}"
            continue
        if row is None:
            last_status = "not yet in order book"
            continue
        status = str(row.get("status") or row.get("orderstatus") or "").strip().lower()
        filled = _to_int(row.get("filledshares"))
        if status == "complete":
            price = _to_float(row.get("averageprice"))
            if price is None:
                last_status = "complete but no average price yet"
                continue
            return LiveOrderResult(FILLED, order_id, price, filled or quantity, "filled")
        if status in _REJECTED_STATUSES:
            reason = row.get("text") or status
            return LiveOrderResult(REJECTED, order_id, None, filled, f"broker {status}: {reason}")
        last_status = status or "no status"
    return LiveOrderResult(
        UNCONFIRMED, order_id, None, filled,
        f"no final status after {poll_attempts} checks (last: {last_status})",
    )


def live_net_pnl_today(db: Session, origin: str) -> float:
    """Realized net P&L today on this origin's LIVE trades only. Same
    30-hour-lookback-then-IST-date filter as every other "today" query here
    (SQLite doesn't round-trip tzinfo)."""
    today = to_ist(utc_now()).date()
    rows = db.scalars(
        select(StrategyTrade).where(
            StrategyTrade.origin == origin,
            StrategyTrade.mode == TradingMode.LIVE,
            StrategyTrade.status == TradeStatus.CLOSED,
            StrategyTrade.exit_time >= utc_now() - timedelta(hours=30),
        )
    )
    return round(
        sum(t.net_pnl or 0.0 for t in rows if t.exit_time is not None and to_ist(t.exit_time).date() == today),
        2,
    )


def _opt_in(settings: Any, origin: str) -> bool:
    if origin == AGENTIC_ORIGIN:
        return bool(getattr(settings, "agentic_live_orders_enabled", False))
    if origin == AUTONOMOUS_ORIGIN:
        return bool(getattr(settings, "autonomous_live_orders_enabled", False))
    return False


def decide_live_mode(db: Session, origin: str, smartapi: Any) -> tuple[str, str]:
    """(mode, reason). PAPER unless every gate in the module docstring holds.
    reason names the first gate that kept it paper, for the logs."""
    settings = get_or_create_settings(db)
    if not _opt_in(settings, origin):
        return TradingMode.PAPER, "strategy live opt-in is off"
    if not bool(getattr(getattr(smartapi, "settings", None), "live_trading", False)):
        return TradingMode.PAPER, "server SMARTAPI_LIVE_TRADING is off"
    allowed, why = trading_allowed(db)
    if not allowed:
        return TradingMode.PAPER, why
    limit = float(getattr(settings, "live_daily_loss_limit_rupees", 0.0) or 0.0)
    if limit > 0:
        pnl = live_net_pnl_today(db, origin)
        if pnl <= -limit:
            return TradingMode.PAPER, f"live daily loss limit hit (today {pnl:.2f} <= -{limit:.2f})"
    return TradingMode.LIVE, "all live gates passed"


def get_live_orders_status(db: Session, smartapi: Any) -> dict[str, Any]:
    """Read-only summary for the Settings page -- every gate's current state,
    so the admin can see exactly why a strategy is or isn't trading live."""
    settings = get_or_create_settings(db)
    allowed, why = trading_allowed(db)
    return {
        "server_flag_on": bool(getattr(getattr(smartapi, "settings", None), "live_trading", False)),
        "bot_trading_allowed": allowed,
        "bot_reason": why,
        "limit": float(getattr(settings, "live_daily_loss_limit_rupees", 0.0) or 0.0),
        "agentic_pnl_today": live_net_pnl_today(db, AGENTIC_ORIGIN),
        "autonomous_pnl_today": live_net_pnl_today(db, AUTONOMOUS_ORIGIN),
        "agentic_mode": decide_live_mode(db, AGENTIC_ORIGIN, smartapi),
        "autonomous_mode": decide_live_mode(db, AUTONOMOUS_ORIGIN, smartapi),
    }


@dataclass
class EntryExecution:
    mode: str
    entry_price: float
    quantity: Optional[int]  # None = keep the strategy's own paper sizing
    order_id: Optional[str]
    fill_status: Optional[str]
    quote: Optional[float]
    note: str


def execute_entry(
    db: Session,
    origin: str,
    smartapi: Any,
    contract: OptionContract,
    quoted_price: float,
    strategy_name: str,
    *,
    sleep: Optional[Callable[[float], None]] = None,
) -> Optional[EntryExecution]:
    """Decides paper vs live for a new entry and, if live, places and
    confirms a real 1-lot BUY. Returns None only when a live order was
    REJECTED (no position exists, so no trade must be opened)."""
    mode, reason = decide_live_mode(db, origin, smartapi)
    if mode != TradingMode.LIVE:
        return EntryExecution(TradingMode.PAPER, quoted_price, None, None, None, None, reason)

    quantity = contract.lot_size  # always exactly 1 lot live -- see module docstring
    result = place_and_confirm(smartapi, contract, "BUY", quantity, sleep=sleep)
    if result.status == PAPER:
        return EntryExecution(TradingMode.PAPER, quoted_price, None, None, None, None, result.message)
    if result.status == REJECTED:
        message = f"[{strategy_name}] LIVE entry rejected ({contract.tradingsymbol}): {result.message}"
        log_event(db, "LIVE_ORDER", message, "WARNING", {"order_id": result.order_id, "origin": origin})
        logger.warning(message)
        TelegramService().send(db, f"LIVE entry rejected\n[{strategy_name}] {contract.tradingsymbol}\n{result.message}")
        return None
    if result.status == FILLED:
        log_event(
            db, "LIVE_ORDER",
            f"[{strategy_name}] LIVE BUY filled {contract.tradingsymbol} @ {result.average_price} (quote {quoted_price})",
            payload={"order_id": result.order_id, "origin": origin, "quantity": quantity},
        )
        return EntryExecution(
            TradingMode.LIVE, float(result.average_price), quantity, result.order_id, FILLED, quoted_price, "filled",
        )
    message = (
        f"[{strategy_name}] LIVE BUY {contract.tradingsymbol} order {result.order_id} UNCONFIRMED: "
        f"{result.message}. Recorded at quote {quoted_price} -- check the broker."
    )
    log_event(db, "LIVE_ORDER", message, "ERROR", {"order_id": result.order_id, "origin": origin})
    logger.error(message)
    TelegramService().send(db, f"CHECK BROKER: LIVE entry unconfirmed\n{message}")
    return EntryExecution(
        TradingMode.LIVE, quoted_price, quantity, result.order_id, UNCONFIRMED, quoted_price, result.message,
    )


def execute_exit(
    db: Session,
    trade: StrategyTrade,
    smartapi: Any,
    quoted_price: float,
    *,
    sleep: Optional[Callable[[float], None]] = None,
) -> float:
    """Places and confirms the real SELL for an open LIVE trade of a
    CONFIRMED_LIVE_ORIGINS origin. Returns the price to close the DB row at.
    Raises on REJECTED so close_trade aborts and the trade stays OPEN (the
    monitor retries); UNCONFIRMED closes at the quote with an alert rather
    than retrying, since a retry could sell a position that already sold."""
    contract = OptionContract(
        exchange=trade.exchange,
        tradingsymbol=trade.tradingsymbol,
        symboltoken=trade.symboltoken,
        strike=trade.strike,
        expiry=trade.expiry,
        option_type=trade.option_type,
        lot_size=max(trade.quantity, 1),
    )
    result = place_and_confirm(smartapi, contract, "SELL", trade.quantity, sleep=sleep)
    trade.live_exit_quote = round(quoted_price, 2)
    if result.status == PAPER:
        # Server flag turned off while a live position is open. The real
        # position still exists and was NOT sold -- refuse to close it in the DB.
        message = (
            f"[{trade.strategy_name}] LIVE exit for {trade.tradingsymbol} not sent: SMARTAPI_LIVE_TRADING is off. "
            "The real position is still open -- close it at the broker or turn the flag back on."
        )
        log_event(db, "LIVE_ORDER", message, "ERROR", {"trade_id": trade.trade_id})
        TelegramService().send(db, f"CHECK BROKER: {message}")
        raise RuntimeError(message)
    if result.status == REJECTED:
        message = f"[{trade.strategy_name}] LIVE exit rejected ({trade.tradingsymbol}): {result.message}; will retry"
        log_event(db, "LIVE_ORDER", message, "ERROR", {"trade_id": trade.trade_id, "order_id": result.order_id})
        TelegramService().send(db, f"LIVE exit rejected -- retrying\n{message}")
        raise RuntimeError(message)
    trade.exit_order_id = result.order_id
    if result.status == FILLED:
        log_event(
            db, "LIVE_ORDER",
            f"[{trade.strategy_name}] LIVE SELL filled {trade.tradingsymbol} @ {result.average_price} (quote {quoted_price})",
            payload={"trade_id": trade.trade_id, "order_id": result.order_id},
        )
        return float(result.average_price)
    trade.live_fill_status = UNCONFIRMED
    message = (
        f"[{trade.strategy_name}] LIVE SELL {trade.tradingsymbol} order {result.order_id} UNCONFIRMED: "
        f"{result.message}. Closed in the app at quote {quoted_price} -- check the broker."
    )
    log_event(db, "LIVE_ORDER", message, "ERROR", {"trade_id": trade.trade_id, "order_id": result.order_id})
    TelegramService().send(db, f"CHECK BROKER: LIVE exit unconfirmed\n{message}")
    return quoted_price
