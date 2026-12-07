"""Shared, strategy-agnostic registry of trading "traps" this project has
already paid real money to learn about -- entering during genuine chop,
repeating a same-direction thesis that has already failed today, or
treating an already-mature move as a fresh breakout. AI Origination and
Autonomous AI each independently discovered and fixed variants of these
over many dated CLAUDE.md entries (the chop+ADX gate, 27 Aug 2026; the
same-direction consecutive-loss gate, 17-19 Aug 2026; the freshness-
resolution prompt fix, 26 Aug 2026); this module is the first attempt at
one shared source of truth instead of a fourth independent rediscovery.

WHY THIS EXISTS NOW (7 Dec 2026)
---------------------------------
Three Agentic AI trades on Bank Nifty, same strike, same direction
(BUY_PE), within a 2-hour window -- two scratched almost immediately
(MFE 0.01%/0.26%, MAE -6.81%/-8.24%) while the live dashboard read ADX
21.1/"Marginal" and efficiency ratio 0.06/"Choppy" for the same index at
the same time. Every one of the three decisions' own reasoning named
"low/weak ADX" and "mixed/limited market efficiency" as a caveat and
traded anyway -- Agentic AI's Technical Agent already treats chop/weak-
regime readings as a soft, persuasive reason to lean NEUTRAL (see
SYSTEM_PROMPT_TECHNICAL in app.ai.agentic), but a soft caution evidently
isn't reliably changing behaviour here, the same thing this project has
already seen twice for Autonomous AI before escalating.

SCOPE AND ENFORCEMENT, BOTH DELIBERATE (discussed with the user before
building, not a unilateral choice)
---------------------------------------------------------------------
- Wired into Agentic AI ONLY for now. AI Origination's and Autonomous
  AI's own existing trap checks are NOT migrated here yet -- each still
  lives in its own module. A future pass may consolidate them; that is a
  separate, lower-urgency refactor against currently-working code.
- Every check below is PROMPT-ONLY plus logging, never a hard Python
  gate -- Agentic AI has no decision-level history to backtest a new
  block against (unlike AI Origination's/Autonomous AI's own gates,
  each validated against real trade history before shipping as a hard
  block). app.ai.agentic_log.AgenticAILog exists specifically to start
  accumulating that history now, so a hard gate can be properly
  evaluated once enough real decisions exist.
- Never applied to the rule-based strategies (BNV5.1/BNV6/BNV7/NV1) --
  they take no free-text reasoning and are under their own change freeze
  (CLAUDE.md's "shared-FIXED-branch hazard").

Every check fails closed on missing data (returns triggered=False), never
defaults to "trap detected" when an input is simply unavailable -- same
convention as every other gate in this project.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

# Reused, not re-derived, from wherever this project already validated or
# at least tried each number -- see each check's own docstring for its
# real precedent. None of these have been backtested AS A SET for Agentic
# AI specifically; that is exactly why enforcement starts as prompt-only
# plus logging, not a hard block.
#
# ADX_CHOP_FLOOR is deliberately app.market_context.ADX_TRENDING (25.0),
# not the stricter ADX_NO_TREND (20.0) AI Origination's own validated chop
# gate uses -- the real 7 Dec 2026 trigger reading was ADX 21.1 ("Marginal"
# on the dashboard's own tradability band, not "No Trend"), so the
# stricter floor would not have caught the trades this check exists to
# flag. Still a reused, already-established project constant, just a
# different one than AI Origination's own gate -- not a new number invented
# for this check.
ADX_CHOP_FLOOR = 25.0  # app.market_context.ADX_TRENDING
CHOP_EFFICIENCY_FLOOR = 0.3  # the CHOPPY band every chop_label()-style helper in this project already uses
SAME_DIRECTION_LOSS_FLOOR = 2  # AI Origination's own validated same-direction consecutive-loss gate
TREND_DURATION_MATURE_PERCENT = 90.0  # Autonomous AI's own CHOP_ZONE-caution-style threshold
MOVE_EXTENT_MATURE_ATR = 5.99  # the real reading on the trade that triggered freshness_resolution_check.py


@dataclass(frozen=True)
class TrapContext:
    """Whatever a strategy module has on hand for one check, one cycle,
    one index (and, for the same-direction check, one candidate
    direction). Every field is optional -- pass None for anything the
    calling strategy doesn't compute; a check must never fire on missing
    data."""

    adx: Optional[float] = None
    chop_efficiency_ratio: Optional[float] = None
    trend_duration_pct_of_session: Optional[float] = None
    move_extent_atr: Optional[float] = None
    same_direction_consecutive_losses: Optional[int] = None


@dataclass(frozen=True)
class TrapSignal:
    """One trap check's result. caution_text is only meaningful when
    triggered is True; callers persist/log the whole signal either way so
    a non-trigger is as queryable as a trigger."""

    name: str
    triggered: bool
    detail: str
    caution_text: str


def check_chop_weak_trend(ctx: TrapContext) -> TrapSignal:
    """The trap behind the 7 Dec 2026 trigger trades: ADX below the
    TRENDING floor (i.e. "Marginal" or weaker on the dashboard's own
    tradability band, not just the stricter "No Trend" reading) AND the
    last-hour efficiency ratio reading CHOPPY at the same time -- not
    either alone, since ADX is deliberately slower/more lagging than the
    efficiency ratio and the two disagreeing is itself informative, not a
    trap on its own. A looser combination than AI Origination's own
    validated chop gate (which uses the stricter no-trend floor,
    CLAUDE.md 27 Aug 2026) -- deliberately, since the real trigger reading
    (ADX 21.1) sat in the Marginal band, not below the no-trend floor, and
    the point of this check is to catch exactly that shape."""
    if ctx.adx is None or ctx.chop_efficiency_ratio is None:
        return TrapSignal("CHOP_WEAK_TREND", False, "ADX or efficiency ratio unavailable", "")
    triggered = ctx.adx < ADX_CHOP_FLOOR and ctx.chop_efficiency_ratio < CHOP_EFFICIENCY_FLOOR
    detail = f"ADX={ctx.adx:.1f}, efficiency_ratio={ctx.chop_efficiency_ratio:.2f}"
    caution = (
        "KNOWN TRAP -- CHOP_WEAK_TREND: ADX reads Marginal or weaker AND the last-hour efficiency ratio "
        "reads CHOPPY at the same time. This exact combination has already produced real, near-identical "
        "repeat losses (three same-strike Bank Nifty BUY_PE entries on 7 Dec 2026, two reversing within "
        "minutes with almost no favorable move first). Treat it as a strong reason to lean NEUTRAL, not "
        "just a caveat to mention while trading anyway."
        if triggered else ""
    )
    return TrapSignal("CHOP_WEAK_TREND", triggered, detail, caution)


def check_trend_already_mature(ctx: TrapContext) -> TrapSignal:
    """"Fresh breakout" framing contradicted by the model's own numbers --
    the trend has already consumed most of the session, or the cumulative
    move is already several ATR. Same thresholds Autonomous AI's own
    freshness-resolution prompt fix and freshness_resolution_check.py use
    (CLAUDE.md, 26 Aug 2026), reused here rather than re-derived."""
    duration_mature = (
        ctx.trend_duration_pct_of_session is not None
        and ctx.trend_duration_pct_of_session >= TREND_DURATION_MATURE_PERCENT
    )
    move_mature = ctx.move_extent_atr is not None and ctx.move_extent_atr >= MOVE_EXTENT_MATURE_ATR
    triggered = duration_mature or move_mature
    parts = []
    if ctx.trend_duration_pct_of_session is not None:
        parts.append(f"trend_duration_pct_of_session={ctx.trend_duration_pct_of_session:.0f}%")
    if ctx.move_extent_atr is not None:
        parts.append(f"move_extent_atr={ctx.move_extent_atr:.2f}")
    detail = ", ".join(parts) if parts else "trend age unavailable"
    caution = (
        "KNOWN TRAP -- TREND_ALREADY_MATURE: this trend has already run most of the session, or the "
        "cumulative move is already several ATR. Don't call a continuation 'fresh' or 'newly confirmed' "
        "when the numbers already show it's mature -- that exact contradiction has directly produced "
        "real losses in this project before."
        if triggered else ""
    )
    return TrapSignal("TREND_ALREADY_MATURE", triggered, detail, caution)


def check_same_direction_repeat_loss(ctx: TrapContext) -> TrapSignal:
    """Repeating the same direction on the same index right after it has
    already lost two or more times in a row today. AI Origination's own
    validated hard gate (CLAUDE.md, 17-19 Aug 2026) at the identical
    floor, reused here as a caution only -- Agentic AI has no decision
    history yet to validate a hard block against."""
    if ctx.same_direction_consecutive_losses is None:
        return TrapSignal("SAME_DIRECTION_REPEAT_LOSS", False, "loss streak unavailable", "")
    triggered = ctx.same_direction_consecutive_losses >= SAME_DIRECTION_LOSS_FLOOR
    detail = f"same_direction_consecutive_losses={ctx.same_direction_consecutive_losses}"
    caution = (
        f"KNOWN TRAP -- SAME_DIRECTION_REPEAT_LOSS: this exact direction on this index has already "
        f"lost {ctx.same_direction_consecutive_losses} times in a row today. A same-direction thesis "
        f"can still work on a later attempt, but repeating it with no concrete reason this attempt "
        f"differs from the ones that already failed is exactly the pattern that has produced correlated "
        f"losses elsewhere in this project."
        if triggered else ""
    )
    return TrapSignal("SAME_DIRECTION_REPEAT_LOSS", triggered, detail, caution)


ALL_CHECKS: tuple[Callable[[TrapContext], TrapSignal], ...] = (
    check_chop_weak_trend,
    check_trend_already_mature,
    check_same_direction_repeat_loss,
)


def evaluate_traps(ctx: TrapContext) -> list[TrapSignal]:
    """Runs every registered check and returns all results, triggered or
    not -- callers should persist the full list for later backtesting,
    not just the ones that fired, so a trap that never triggers is as
    visible in the data as one that does."""
    return [check(ctx) for check in ALL_CHECKS]


def build_trap_caution_block(signals: list[TrapSignal]) -> str:
    """Joins only the triggered signals' caution text into one prompt
    block. Returns "" when nothing triggered -- callers must omit the
    section entirely rather than render an empty header, matching this
    project's omit-don't-fabricate convention."""
    texts = [signal.caution_text for signal in signals if signal.triggered and signal.caution_text]
    if not texts:
        return ""
    return "\n\n".join(texts)
