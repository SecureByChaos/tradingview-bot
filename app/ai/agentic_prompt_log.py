"""Save every Agentic AI live-model prompt and reply (24 Dec 2026).

INSTRUMENTATION ONLY. Nothing here influences a decision, a trade or a gate,
and a failed write is logged and swallowed -- a logging table must never be
able to stop a trading cycle (same rule as app.ai.agentic_log).

How it attaches without touching every caller's signature: the scheduler
entry point (app.ai.agentic.run_agentic_entry_exit_checks) opens a
`prompt_log_cycle(...)` for the cycle -- the DB session, a fresh cycle id, and
whether logging is on -- and each call site wraps its model call in
`call_label(role, ...)`. app.ai.agentic._call_openai_live then calls
`record_call(...)`, which writes a row only when both are present. Outside a
cycle (tests, the QA/report paths) nothing is written.
"""

from __future__ import annotations

import hashlib
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Optional
from uuid import uuid4

from sqlalchemy.orm import Session

from app.db_models import AgenticAIPromptLog
from app.time_utils import utc_now

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CycleContext:
    db: Session
    cycle_id: str
    enabled: bool


@dataclass(frozen=True)
class _CallLabel:
    role: str
    variant: str
    index_symbol: Optional[str]
    trade_id: Optional[str]
    shadow_trade_id: Optional[str]
    system_prompt_name: Optional[str]


_cycle: ContextVar[Optional[_CycleContext]] = ContextVar("agentic_prompt_log_cycle", default=None)
_label: ContextVar[Optional[_CallLabel]] = ContextVar("agentic_prompt_log_label", default=None)


@contextmanager
def prompt_log_cycle(db: Session, enabled: bool) -> Iterator[str]:
    """Scope one agentic-ai-check run. Yields the cycle id."""
    cycle_id = uuid4().hex
    token = _cycle.set(_CycleContext(db=db, cycle_id=cycle_id, enabled=bool(enabled)))
    try:
        yield cycle_id
    finally:
        _cycle.reset(token)


@contextmanager
def call_label(
    role: str,
    *,
    variant: str = "CURRENT",
    index_symbol: Optional[str] = None,
    trade_id: Optional[str] = None,
    shadow_trade_id: Optional[str] = None,
    system_prompt_name: Optional[str] = None,
) -> Iterator[None]:
    token = _label.set(_CallLabel(role, variant, index_symbol, trade_id, shadow_trade_id, system_prompt_name))
    try:
        yield
    finally:
        _label.reset(token)


def current_cycle_id() -> Optional[str]:
    ctx = _cycle.get()
    return ctx.cycle_id if ctx else None


def _short_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _usage(body: Any) -> tuple[Optional[int], Optional[int]]:
    if not isinstance(body, dict):
        return None, None
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None, None

    def _int(value: Any) -> Optional[int]:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return _int(usage.get("prompt_tokens")), _int(usage.get("completion_tokens"))


def record_call(
    *,
    model: Optional[str],
    system_prompt: str,
    user_prompt: str,
    response_text: Optional[str],
    error: Optional[str],
    response_body: Any = None,
    latency_ms: Optional[float] = None,
    system_prompt_name: Optional[str] = None,
) -> Optional[int]:
    """Write one row if a cycle with logging on is open and the call is
    labelled. Returns the new row id (so a caller can later attach the trade
    it opened), or None. Never raises."""
    ctx = _cycle.get()
    label = _label.get()
    if ctx is None or not ctx.enabled or label is None:
        return None
    try:
        prompt_tokens, completion_tokens = _usage(response_body)
        row = AgenticAIPromptLog(
            timestamp=utc_now(),
            cycle_id=ctx.cycle_id,
            variant=label.variant,
            role=label.role,
            index_symbol=label.index_symbol,
            trade_id=label.trade_id,
            shadow_trade_id=label.shadow_trade_id,
            model=model or None,
            system_prompt_name=label.system_prompt_name or system_prompt_name,
            system_prompt_sha=_short_sha(system_prompt or ""),
            user_prompt=user_prompt or "",
            response_text=response_text,
            error=error,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )
        ctx.db.add(row)
        ctx.db.commit()
        return row.id
    except Exception:
        try:
            ctx.db.rollback()
        except Exception:
            pass
        logger.exception("[AGENTIC_AI] Failed to persist prompt log (cycle continues)")
        return None


def attach_trade(log_id: Optional[int], *, trade_id: Optional[str] = None, shadow_trade_id: Optional[str] = None) -> None:
    """Link an already-written Orchestrator row to the trade it opened. Never raises."""
    ctx = _cycle.get()
    if ctx is None or not ctx.enabled or log_id is None:
        return
    try:
        row = ctx.db.get(AgenticAIPromptLog, log_id)
        if row is None:
            return
        if trade_id is not None:
            row.trade_id = trade_id
        if shadow_trade_id is not None:
            row.shadow_trade_id = shadow_trade_id
        ctx.db.commit()
    except Exception:
        try:
            ctx.db.rollback()
        except Exception:
            pass
        logger.exception("[AGENTIC_AI] Failed to link prompt log to trade (cycle continues)")
