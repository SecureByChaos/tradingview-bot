from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from typing import Optional

from app.database import Base


class BotStatus:
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    RISK_LOCKED = "RISK_LOCKED"


class TradingMode:
    PAPER = "PAPER"
    LIVE = "LIVE"


class TradeStatus:
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"


class TradeResult:
    OPEN = "OPEN"
    WIN = "WIN"
    LOSS = "LOSS"
    BREAKEVEN = "BREAKEVEN"


class SLMode:
    FIXED = "FIXED"
    TRAILING = "TRAILING"


class IndexSymbol:
    BANKNIFTY = "BANKNIFTY"
    NIFTY = "NIFTY"
    SENSEX = "SENSEX"


class BotState(Base):
    __tablename__ = "bot_status"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    status: Mapped[str] = mapped_column(String(32), default=BotStatus.STOPPED, nullable=False)
    trading_allowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    risk_locked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PlatformSettings(Base):
    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    square_off_time: Mapped[str] = mapped_column(String(8), default="15:15", nullable=False)
    # 19 Aug 2026: square_off_time was editable here but not actually read by
    # either the rule-based TIME_EXIT check (app/multi_strategy.py hardcoded
    # 15:15) or AI Origination's end gate (app/ai/originator.py's own hardcoded
    # _TRADING_END_HOUR/_MINUTE) -- both now read this column instead. Default
    # "09:45" matches AI Origination's previous hardcoded _TRADING_START_HOUR/
    # _MINUTE, so deploying this column changes nothing until an admin edits
    # it. See handle_signal's and monitor_open_trades' trading-window checks.
    trading_start_time: Mapped[str] = mapped_column(String(8), default="09:45", nullable=False)
    telegram_bot_token: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    telegram_chat_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    # 3 Sep 2026: temporary 2-week live trial of the proportional giveback-
    # ratio stop (scripts/giveback_ratio_backtest.py) -- the one (floor=12%,
    # ratio=30%) cell that cleared the bootstrap CI against 227 real AI
    # Origination trades. Off by default; deploying this column changes
    # nothing until an admin opts in from Settings > General. Scoped in
    # monitor_open_trades to VALIDATED_SIGNAL/QUICK_SCALP/AUTONOMOUS_AI only
    # -- see the constants and comment there for why AI Origination and
    # SIGNAL are excluded. Meant to be reviewed and either embedded
    # permanently or discarded after the trial window, not left toggled on
    # indefinitely.
    giveback_ratio_stop_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 18 Nov 2026: real per-strategy kill switch for Quick Scalp, the gap
    # CLAUDE.md's own "Quick Scalp -- a deterministic, no-AI, paper-only
    # scalping strategy" entry (31 Aug 2026) already named -- "the only way
    # to stop it is a code deploy or disabling the relevant index." Direct
    # instruction ("Stop quick scalp") after the 17 Nov export showed it at
    # 1/6 win rate and net -Rs 1,320.97 for the day, one leg a 2.5%-stop
    # Nifty trade that closed at -8.68% (a real, as-yet-unexplained stop-
    # overshoot, separate from the win-rate question). Checked only by the
    # live bar-close entry callback (app.quick_scalp._on_scalp_bar_closed)
    # -- gates NEW entries only; any already-open Quick Scalp position keeps
    # being managed by check_quick_scalp_exits/run_quick_scalp_exit_checks
    # exactly as before, same "pause stops new entries, not open trades"
    # convention as AI Origination's own pause toggle (7 Sep 2026).
    #
    # Deliberately DOES NOT follow this table's usual "default preserves
    # current behaviour" rule -- both this column's own default AND the
    # literal ALTER TABLE default in _ensure_columns() are False on purpose,
    # so the migration itself turns Quick Scalp off the moment this deploys,
    # on the existing single settings row, with no separate admin click
    # needed to make the explicit request take effect.
    quick_scalp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 18 Nov 2026: AGENTIC_AI only -- fills the mid-range MFE gap GIVEBACK_STOP
    # above deliberately leaves open (that one only arms once MFE clears 12%).
    # Two real 18 Nov trades show the gap directly: Nifty BUY_PE (MFE 4.55%,
    # closed -6.87%) and Bank Nifty BUY_PE (MFE 2.57%, closed -20.71%), neither
    # ever close to 12%.
    #
    # A SEPARATE mechanism from GIVEBACK_STOP, not just a lower GIVEBACK_STOP_
    # FLOOR_PERCENT for everyone -- the 15 Nov 2026 full-history analysis
    # already tested an analogous low-floor cap for Agentic AI (the
    # AUTONOMOUS_NEVER_CONFIRMED_STOP shape, at a 5% floor) and found it NET
    # NEGATIVE for this origin specifically: several of its real winners dip
    # below that floor before recovering to a bigger win, so an early hard
    # cut there would be exactly the "cuts profit unnecessarily" failure this
    # exists to avoid, not repeat. Uses the SAME proportional, ratchets-up-
    # with-each-new-peak trail shape GIVEBACK_STOP already uses (never fires
    # while the trade keeps moving favourably -- only on an actual reversal
    # past the trailing floor, and that floor only ever rises with a new
    # peak) rather than a flat early exit, specifically so a trade that keeps
    # growing past this floor is never touched by it.
    #
    # floor_percent/ratio default to 2.0/0.60 -- deliberately LOOSER than
    # GIVEBACK_STOP's validated 12%/0.30 (protects only 40% of the gain once
    # armed, vs. 70%), since a mid-range move has proportionally less room to
    # give a tight trail before noise alone would trigger it. A reasoned
    # starting point, NOT backtested. Off by default -- deploying these
    # columns changes nothing. Validate with scripts/giveback_ratio_backtest.py
    # --origin-like AGENTIC_AI --floors 1,2,3,4,5,6,8,10,12 --giveback-ratios
    # 0.3,0.4,0.5,0.6,0.7 (the script's existing --floors/--giveback-ratios/
    # --origin-like flags already support exactly this sweep, no script
    # change needed) before enabling on Settings > General.
    agentic_midrange_giveback_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    agentic_midrange_giveback_floor_percent: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)
    agentic_midrange_giveback_ratio: Mapped[float] = mapped_column(Float, default=0.60, nullable=False)
    # 2 Dec 2026: the same mid-range (floor%-12% MFE) giveback gap as Agentic
    # AI's own mechanism directly above, now for AUTONOMOUS_AI. Found via the
    # 30 Nov cumulative loss-pattern report (scripts/loss_pattern_report.py),
    # which flagged AI_DISCRETION_EXIT as Autonomous AI's single largest,
    # statistically reliable loss driver (65% of closed trades, 30.4% win
    # rate, mean -2.23%, 90% CI [-8.91%, -4.49%] -- excludes zero). The very
    # next trading day (2 Dec) produced two concrete instances: a Nifty
    # BUY_PE that peaked at +9.97% MFE and closed -5.61%, and a Bank Nifty
    # BUY_PE that peaked at +6.63% MFE and closed -0.31%, both via
    # AI_DISCRETION_EXIT, neither close to GIVEBACK_STOP's existing 12%
    # floor. See models.ExitReason.AUTONOMOUS_MIDRANGE_GIVEBACK_STOP for the
    # full rationale -- same proportional, ratchets-up-with-each-new-peak
    # shape as GIVEBACK_STOP, not a flat early exit, so a trade that keeps
    # making new highs is never touched by this.
    #
    # Deliberately a SEPARATE mechanism from AUTONOMOUS_NEVER_CONFIRMED_STOP
    # (which already exists for AUTONOMOUS_AI, 17 Nov 2026) -- that one fires
    # on a trade whose MFE never cleared 1% at all; this fires on a trade
    # that cleared a real floor and then reversed. The two are not
    # redundant: a trade can be caught by at most one, depending on whether
    # it ever showed a real favourable move.
    #
    # floor_percent/ratio default to 2.0/0.60, matching Agentic AI's own
    # defaults exactly -- a reasoned starting point, NOT backtested. Off by
    # default -- deploying these columns changes nothing. Validate with
    # scripts/giveback_ratio_backtest.py --origin-like AUTONOMOUS_AI --floors
    # 1,2,3,4,5,6,8,10,12 --giveback-ratios 0.3,0.4,0.5,0.6,0.7 (same script,
    # same flags, no script change needed) before enabling on Settings >
    # General.
    autonomous_midrange_giveback_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    autonomous_midrange_giveback_floor_percent: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)
    autonomous_midrange_giveback_ratio: Mapped[float] = mapped_column(Float, default=0.60, nullable=False)
    # 9 Dec 2026: minimum hold before Autonomous AI's own model may close a
    # trade at its discretion (AI_DISCRETION_EXIT). scripts/quick_exit_replay.py
    # found the 57 AI_DISCRETION_EXIT closes within 10 min of entry (1 Sep-8
    # Dec, -Rs 33,237) would have done reliably better held to 20 min on the
    # ESTIMATE section (n=57, +2.20%/trade, 90% CI [+0.87, +3.56], +Rs 20,561)
    # -- but the EXACT section (real archived option premium) covered only 3
    # trades, so this is NOT validated on real premium yet. Off by default --
    # deploying this changes nothing. Only the model's discretionary EXIT is
    # held back; every deterministic exit (stop/target/never-confirmed cap on
    # the 30s monitor, session cutoff, trail, breakeven, stall, structural)
    # still fires inside the hold window exactly as before.
    autonomous_min_hold_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    autonomous_min_hold_minutes: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    # 12 Dec 2026: real-money orders for Autonomous AI / Agentic AI (see
    # app.live_orders). Both OFF by default -- deploying this changes nothing.
    # Even when on, an entry goes live only if SMARTAPI_LIVE_TRADING is also on,
    # the bot is RUNNING, and today's LIVE net P&L for that strategy is above
    # -live_daily_loss_limit_rupees (after which it falls back to paper).
    agentic_live_orders_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    autonomous_live_orders_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    live_daily_loss_limit_rupees: Mapped[float] = mapped_column(Float, default=2000.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AISettings(Base):
    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="SHADOW", nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="dummy", nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    api_key: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    # Replaces the old `temperature` float (6 Oct 2026) -- newer OpenAI model
    # families (e.g. gpt-6-luna) reject any non-default temperature outright
    # ("Unsupported value: 'temperature' does not support 0.2 with this
    # model"), the same class of hard rejection Claude's newer families
    # already forced onto claude.py (see that module's own comment).
    # temperature was OpenAI-specific anyway -- Claude has never been sent it
    # -- so this is a rename to the parameter OpenAI's reasoning-model API
    # actually accepts, not a new cross-provider field.
    reasoning_effort: Mapped[str] = mapped_column(String(16), default="medium", nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    confidence_threshold: Mapped[int] = mapped_column(Integer, default=90, nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    secondary_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    secondary_provider: Mapped[str] = mapped_column(String(32), default="claude", nullable=False)
    secondary_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    secondary_api_key: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    secondary_base_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    # AI Origination-only manual risk knobs (17 Aug 2026) -- both default to the
    # values the code previously hardcoded (app/ai/originator.py's
    # _MAX_SL_TARGET_PERCENT / _DEFAULT_MAX_SAME_DIRECTION_LOSSES), so deploying
    # this column changes nothing until an admin actually edits it.
    #
    # ai_origination_max_sl_percent caps only the AI's proposed STOP -- the
    # target keeps its own separate hardcoded 50% ceiling. A trade whose
    # sl_percent or target_percent falls outside its respective band is not
    # substituted with a fixed number; it falls back to trailing-stop
    # methodology instead (see _open_trade's _stop_is_sane/_target_is_sane).
    ai_origination_max_sl_percent: Mapped[float] = mapped_column(Float, default=50.0, nullable=False)
    # Not an entry-count gate -- a CONSECUTIVE-LOSS gate. Blocks a new
    # same-direction (index+action) AI Origination entry only once the most
    # recent N same-direction trades today were losses IN A ROW; a single win
    # anywhere in that window resets the streak to 0. Replaces the original
    # 11 Aug pure-count gate (_MAX_SAME_DIRECTION_ENTRIES_BEFORE_BLOCK), which
    # blocked a 3rd same-direction entry regardless of whether the first two
    # had won -- see app/ai/originator.py's _same_direction_consecutive_losses.
    ai_origination_max_same_direction_losses: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    # 25 Aug 2026: was a hardcoded nominal (_TRAIL_ACTIVATION_NOMINAL = 8.0) in
    # app/ai/originator.py -- made admin-configurable after a real trade's
    # trailing stop never armed (MFE 9.12%, needed 11.59% once the CE/PE
    # rescale widened this same 8.0 nominal for a put). Default 8.0 matches
    # the old hardcoded value, so deploying this column changes nothing until
    # an admin edits it. The CE/PE rescale (symmetric_premium_percent) still
    # applies on top of whatever nominal is configured here -- this changes
    # the INPUT to that rescale, not whether the rescale itself happens.
    ai_origination_trail_activate_percent: Mapped[float] = mapped_column(Float, default=8.0, nullable=False)
    # 27 Aug 2026: an admin-opt-in risk control, NOT a validated finding --
    # scripts/chop_gate_backtest.py was built the same day chop_efficiency_
    # ratio started being logged, so there is no real closed-trade history
    # yet to backtest a floor against. Defaults to disabled so deploying
    # this column changes no live behavior; an admin who wants it enforced
    # before that backtest returns a result is opting into that risk
    # knowingly, not something this project is asserting is correct.
    # min_efficiency_ratio's default (0.3) matches the existing CHOPPY
    # threshold already shown on the dashboard and in the model's own
    # prompt (_efficiency_ratio_text), not a separately-chosen number.
    ai_origination_chop_gate_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_origination_chop_gate_min_efficiency_ratio: Mapped[float] = mapped_column(Float, default=0.3, nullable=False)
    # 7 Sep 2026: requested as a way to pause AI Origination specifically for
    # a few days -- `enabled`/`mode` above are NOT specific to AI Origination,
    # app.ai.autonomous.run_autonomous_checks reads that exact same pair of
    # fields to decide whether Autonomous AI runs, so turning those off would
    # have paused both strategies at once, not just the one asked about. This
    # is a second, independent gate checked ONLY by run_origination_checks --
    # Autonomous AI, Quick Scalp, and Validated Signal are all unaffected by
    # it either way. Defaults to True so deploying this column changes
    # nothing on its own; an admin unchecks "AI Origination Enabled" on
    # Settings > AI to actually pause it, and re-checks it to resume -- no
    # further deploy needed either way.
    ai_origination_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class AgenticAISettings(Base):
    """25 Oct 2026: config for the new AGENTIC_AI strategy (app.ai.agentic) --
    deliberately a separate table from AISettings, not a reuse of it. AI
    Origination and Autonomous AI both read the one shared AISettings row,
    which is exactly why a mid-session provider/model/reasoning_effort swap
    on one (the gpt-6-luna episode) silently changed the other's behaviour
    too. This strategy gets its own independent credentials and models so
    tuning it can never leak into AI Origination/Autonomous AI, or vice
    versa. OpenAI-only by explicit choice -- no provider field, unlike
    AISettings, since there is nothing to select between.

    Two model tiers, not one, matching the different roles the live-trading
    and post-trade/QA agents actually play: live_model/live_reasoning_effort
    is the fast, low-latency model behind entry/exit signalling (not yet
    built -- this PR is scaffolding plus the QA/backtest agent only);
    qa_model/qa_reasoning_effort is the slower, more thorough model behind
    post-trade analysis and the backtest agent, run far less often so a
    heavier (max reasoning effort) model is affordable there.
    """

    __tablename__ = "agentic_ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    api_key: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    live_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    live_reasoning_effort: Mapped[str] = mapped_column(String(16), default="medium", nullable=False)
    qa_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    qa_reasoning_effort: Mapped[str] = mapped_column(String(16), default="max", nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=20, nullable=False)

    # Risk/sizing agent (25 Oct 2026) -- deterministic, no LLM involved. These
    # five fields are the whole configuration surface for both pieces of that
    # agent: compute_position_size() (how many lots a given stop distance
    # justifies) and check_risk_gates() (whether a new entry is allowed at
    # all right now). Defaults are deliberately conservative -- this strategy
    # has no entry agent yet, so nothing reads these for real trading
    # decisions today, but a future entry agent landing with permissive
    # defaults already in the DB would be the wrong failure direction.
    account_capital_rupees: Mapped[float] = mapped_column(Float, default=100000.0, nullable=False)
    max_risk_percent_per_trade: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    max_daily_loss_percent: Mapped[float] = mapped_column(Float, default=3.0, nullable=False)
    max_concurrent_positions: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    max_capital_deployed_percent: Mapped[float] = mapped_column(Float, default=20.0, nullable=False)

    # Entry/exit agent (25 Oct 2026) -- the two stop/target nominal percents
    # the deterministic side owns. The live_model only ever decides direction
    # (BUY_CE/BUY_PE/NONE, EXIT/HOLD); it never proposes a stop, target, or
    # quantity -- those stay entirely in Python, via these two fields plus
    # the five risk/sizing fields above. Defaults mirror app.ai.autonomous's
    # own backstop nominal values (15%/30%), a reasoned starting point this
    # project has already used for a comparable fully-AI-driven strategy.
    nominal_stop_percent: Mapped[float] = mapped_column(Float, default=15.0, nullable=False)
    nominal_target_percent: Mapped[float] = mapped_column(Float, default=30.0, nullable=False)

    # 22 Nov 2026: Flow Confirmation Gate -- admin opt-in, OFF by default so
    # deploying this changes nothing until explicitly enabled. Built from a
    # real 3-month finding (Agentic AI's BUY_CE on Nifty specifically, not
    # Nifty broadly, reliably underperforms the same signal on Bank Nifty --
    # bootstrap 90% CI excluding zero, n=22 vs n=64) and real-trader practice
    # (option-chain OI/VWAP confirmation before trusting a breakout, rather
    # than rising premium alone) -- see app.ai.agentic._flow_gate_blocks's
    # own comment for the full reasoning. NOT YET BACKTESTED: the OI/PCR
    # archive (app.option_chain_store) has run intermittently and its real
    # production coverage is unknown from this pass. Before enabling,
    # confirm data/option_chain.db actually has enough recent history for
    # both indices (python -m scripts.collect_option_chain --status), then
    # read a few weeks of real "[AGENTIC_AI] ... blocked by Flow
    # Confirmation Gate" log lines against what those trades would have
    # done unblocked before trusting this live.
    flow_confirmation_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # 10 Dec 2026: show the Orchestrator lessons from the last few post-close
    # trade reviews (app.ai.agentic_review). Admin opt-in, OFF by default --
    # the reviews themselves are generated and visible either way; this only
    # controls whether they reach the live decision prompt. Prompt context
    # only, never a gate.
    learning_feedback_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # 17 Dec 2026: two admin-opt-in entry gates, OFF by default, from the
    # "entered after the move completed" review. post_win_cooldown blocks a
    # same index + same direction re-entry for N minutes after a WINNING
    # exit (since 8 Dec those re-entries won 1 of 12 for -Rs 10,453; all-
    # time 61 trades, -Rs 7,305, CI not yet excluding zero). Re-entry after
    # a LOSS is deliberately not blocked -- historically one of the most
    # profitable buckets. chop_gate blocks any entry while the trap
    # registry's CHOP_WEAK_TREND reads true (ADX < 25 AND last-hour
    # efficiency < 0.3). Neither is backtested against agentic_ai_logs yet
    # -- see scripts/agentic_chop_gate_check.py.
    post_win_cooldown_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    post_win_cooldown_minutes: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    chop_gate_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 19 Dec 2026: admin switch to stop NEW Agentic AI entries on Nifty only.
    # Phrased as "paused" (default False) rather than "enabled" (default
    # True) so a form or caller that omits the field can never silently
    # turn Nifty off. From the 6-month export: Agentic AI on Nifty lost in
    # all three months it traded (CE 30 trades -Rs 10,048, PE 39 trades
    # -Rs 7,796); Bank Nifty was positive, mostly from November calls. Open
    # Nifty positions are still managed to exit; Autonomous AI and every
    # other strategy are unaffected.
    nifty_entries_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # 24 Dec 2026, both DEFAULT 0 so deploying changes nothing. prompt_
    # logging_enabled saves every live-model prompt and reply this strategy
    # sends (AgenticAIPromptLog); shadow_prompts_enabled runs the rewritten
    # entry/exit prompts beside the current ones as a paper-only shadow
    # (app.ai.agentic_shadow, AgenticShadowTrade). The shadow never places an
    # order and never changes what the current prompts decide.
    prompt_logging_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    shadow_prompts_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class AITradeReview(Base):
    __tablename__ = "ai_trade_reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    strategy: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    signal: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(16), nullable=False)
    context_version: Mapped[str] = mapped_column(String(16), nullable=False)
    framework_version: Mapped[str] = mapped_column(String(16), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    entry_quality: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    market_type: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    risk: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    reason_to_buy: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    reason_not_to_buy: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    actual_result: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    actual_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AIExitCall(Base):
    """Independent, read-only AI exit-call tracking for the AI Exit Calls page.
    Never written to or read by the real trading logic -- app/ai/exit_shadow.py
    is the only writer, and it never touches StrategyTrade/risk/stats/telegram.
    Each row is one periodic check; a trade stops being re-checked once a row
    with decision == 'EXIT' exists for it (see exit_shadow.py)."""

    __tablename__ = "ai_exit_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    strategy_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning: Mapped[str] = mapped_column(Text, default="", nullable=False)
    premium_at_check: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl_percent_at_check: Mapped[float | None] = mapped_column(Float, nullable=True)
    holding_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AIContextLog(Base):
    __tablename__ = "ai_context_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    strategy: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    signal: Mapped[str] = mapped_column(String(16), nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    paper_live: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    trade_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    trade_number: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    session: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    context_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    request_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    payload_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    context_version: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    completeness_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    missing_fields: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    decision: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason_to_buy: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    reason_not_to_buy: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SystemHealthLog(Base):
    __tablename__ = "system_health_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    overall_status: Mapped[str] = mapped_column(String(16), nullable=False)
    health_score: Mapped[float] = mapped_column(Float, nullable=False)
    broker_status: Mapped[str] = mapped_column(String(16), nullable=False)
    database_status: Mapped[str] = mapped_column(String(16), nullable=False)
    webhook_status: Mapped[str] = mapped_column(String(16), nullable=False)
    trading_status: Mapped[str] = mapped_column(String(16), nullable=False)
    ai_status: Mapped[str] = mapped_column(String(16), nullable=False)
    server_status: Mapped[str] = mapped_column(String(16), nullable=False)
    ltp_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    cpu_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    ram_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    disk_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class IndexConfig(Base):
    __tablename__ = "index_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    exchange_segment: Mapped[str] = mapped_column(String(8), default="NFO", nullable=False)
    instrument_name: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    spot_exchange: Mapped[str] = mapped_column(String(8), default="NSE", nullable=False)
    spot_symbol: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    spot_token: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    strike_interval: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Separate opt-in from StrategyConfig.live_trade -- AI Origination has no
    # StrategyConfig row of its own (synthetic strategy_name), so its live/paper
    # choice is made per index here instead. Defaults to False (paper) on every
    # index; even when True, app/smartapi_client.py's place_market_order() still
    # only fires a real order if the server-side SMARTAPI_LIVE_TRADING env var
    # (Settings.live_trading) is also on -- this is the per-index half of that
    # same two-key safety pattern every other live-capable strategy already uses.
    ai_origination_live_trade: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StrategyConfig(Base):
    __tablename__ = "strategy_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default=TradingMode.PAPER, nullable=False)
    index_symbol: Mapped[str] = mapped_column(String(32), default=IndexSymbol.BANKNIFTY, nullable=False)
    expiry_itm_strikes: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    tp_percent: Mapped[float] = mapped_column(Float, default=20.0, nullable=False)
    sl_percent: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    sl_mode: Mapped[str] = mapped_column(String(16), default=SLMode.FIXED, nullable=False)
    trailing_activation_percent: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    trailing_offset_percent: Mapped[float] = mapped_column(Float, default=5.0, nullable=False)
    max_active_trades: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    max_trades_per_day: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    daily_max_loss_percent: Mapped[float] = mapped_column(Float, default=-20.0, nullable=False)
    lots_per_trade: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # Deprecated/unused: retained only so inserts satisfy the legacy NOT NULL column still
    # present in older production databases from before position sizing switched to lots.
    capital_per_trade: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    paper_trade: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    live_trade: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StrategyDailyStats(Base):
    __tablename__ = "strategy_daily_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    wins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pnl_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("strategy_name", "trade_date", name="uq_strategy_daily_stats_name_date"),)


class StrategyStats(Base):
    __tablename__ = "strategy_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_name: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    consecutive_losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    risk_locked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StrategyTrade(Base):
    __tablename__ = "strategy_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    strategy_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    signal: Mapped[str] = mapped_column(String(16), nullable=False)
    index_symbol: Mapped[str] = mapped_column(String(32), default=IndexSymbol.BANKNIFTY, nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), default="NFO", nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(128), nullable=False)
    symboltoken: Mapped[str] = mapped_column(String(64), nullable=False)
    strike: Mapped[int] = mapped_column(Integer, nullable=False)
    expiry: Mapped[str] = mapped_column(String(32), nullable=False)
    option_type: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    # Actual capital committed at entry -- entry_price * quantity, i.e. total
    # premium paid for the whole position (quantity is already lots *
    # lot_size, not a lot count). Stored rather than computed on read so it's
    # available directly in exports/CSV and stays correct even if entry_price
    # display rounding ever changes; set once at trade-open time across every
    # strategy path (SIGNAL, AI_ALT_*, AI_ORIGIN_*).
    investment_amount: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    current_premium: Mapped[float | None] = mapped_column(Float, nullable=True)
    stoploss: Mapped[float] = mapped_column(Float, nullable=False)
    target: Mapped[float] = mapped_column(Float, nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # GROSS profit/loss -- (exit - entry) * quantity, no costs deducted. Left
    # deliberately unchanged so every historical row stays comparable to the
    # analysis already run against it. Costs are recorded separately below.
    profit_loss: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    pnl_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Estimated round-trip cost (brokerage, STT, exchange txn, SEBI, stamp
    # duty, GST, plus configurable slippage) and profit_loss net of it. See
    # app/trade_costs.py. Set at close time; 0.0 on open trades and on rows
    # that closed before these columns existed.
    estimated_cost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    net_pnl: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    result: Mapped[str] = mapped_column(String(16), default=TradeResult.OPEN, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=TradeStatus.OPEN, index=True, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default=TradingMode.PAPER, nullable=False)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    entry_order_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    exit_order_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # 12 Dec 2026, app.live_orders (Autonomous AI / Agentic AI LIVE trades
    # only; NULL on paper and on every other origin). The *_quote columns are
    # the LTP the bot saw when it decided, kept next to the broker's real fill
    # (entry_price/exit_price) so live slippage is measurable per trade.
    # live_fill_status is FILLED or UNCONFIRMED (entry, then overwritten by the
    # exit's outcome if that one is UNCONFIRMED) -- UNCONFIRMED rows are the
    # ones to reconcile against the broker's order book by hand.
    live_entry_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    live_exit_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    live_fill_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    highest_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    lowest_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    trailing_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    trailing_stop: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Per-trade SL-mode override. Null for almost every trade -- sl_mode is
    # normally a strategy-level setting (StrategyConfig.sl_mode), looked up by
    # strategy_name in monitor_open_trades. AI Origin trades have no matching
    # StrategyConfig row (synthetic strategy_name) and need this decided per
    # trade instead: when the AI's own sl_percent/target_percent proposal is
    # invalid or unreasonably wide, that specific trade falls back to trailing
    # instead of a number we picked -- see app/ai/originator.py.
    sl_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Diagnostic snapshot of what the AI actually saw at entry. Null for every
    # non-AI_ORIGIN_* trade and for AI_ORIGIN_* trades opened before these
    # columns existed -- none of it is reconstructable after the fact, which is
    # exactly why it's stored now:
    #   spot_at_entry     -- index spot at the moment of the decision. Lets a
    #                        premium move be converted to index points, to test
    #                        whether stops fire inside normal intraday noise.
    #   day_ohlc_present  -- whether the "Today's session range" line made it
    #                        into the prompt. It's best-effort (Angel One often
    #                        returns zeroed OHLC for index instruments) and is
    #                        the only thing anchoring the 45-min window to the
    #                        broader session, so its absence is a real variable.
    #   tick_sample_count -- how many price samples the 45-min window actually
    #                        contained. Varies ~3 to 100+ depending on whether
    #                        a dashboard tab was open driving tick recording,
    #                        so it's a confound under every cross-trade and
    #                        cross-provider comparison.
    spot_at_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    day_ohlc_present: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    tick_sample_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Full structural market context at entry (JSON: regime, CPR, ADX, levels,
    # active setups). Phase 1 computes and stores this WITHOUT feeding it to
    # the prompt -- so that when Phase 2 does start prompting with it, there is
    # already a body of paired "what the market looked like" / "what the model
    # decided blind" / "what happened" data to evaluate against. Null for every
    # trade before Phase 1 and for all non-AI_ORIGIN_* trades.
    market_context_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Stop and target expressed in units that are comparable across option
    # types. A "12% stop" is 2.02 ATR on a Nifty call and 1.27 ATR on a put,
    # because ATM puts are 1.28-1.53x more index-sensitive -- so the premium
    # percent is a label that hides what is actually being risked. Computed at
    # entry from the fitted per-bucket coefficients (app/premium_model.py) and
    # the contract's own spot/ATR. Null when no fitted coefficient covers the
    # contract, or when ATR was unavailable -- never guessed.
    stop_index_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_atr_multiple: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_index_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_atr_multiple: Mapped[float | None] = mapped_column(Float, nullable=True)
    # True when the coefficient used came from outside the fitted DTE range
    # (e.g. Bank Nifty's ~27 DTE monthly against a 0-10 DTE archive). Callers
    # must surface this rather than treating the numbers as measured.
    risk_units_extrapolated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Whether a fitted premium coefficient covered this contract's
    # (index, option_type, dte, moneyness) bucket. False means the CE/PE
    # symmetry rescale could NOT be applied and the trade fell back to raw
    # premium-percent behaviour -- so its stop is not comparable to a matched
    # trade's. Must be surfaced, not silently absorbed.
    calibration_bucket_matched: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Trailing activation and width, per trade rather than the shared
    # StrategyConfig defaults, because they carry the same CE/PE asymmetry as
    # the stop and need the same rescale.
    trail_activate_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    trail_width_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    # True when this trade's market_context_json was built after the live
    # candle refresh call itself failed (rate limit, network, auth) this
    # cycle -- i.e. from whatever was already stored rather than a fresh
    # pull. Added after the Friday incident where a SmartAPI rate-limit
    # episode caused a silent fallback with no record of which trades, if
    # any, were affected. Null for every trade before this column existed;
    # False (not just absence of True) once it does, so "not stale" is an
    # observed fact rather than an assumed default. See
    # app/ai/originator.py's _load_market_context.
    data_stale: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # True when the OTHER provider already opened the same strike and side
    # within a short window -- i.e. Claude and OpenAI independently reached the
    # same conclusion and the account now holds two full-size positions on one
    # idea. Observation only: nothing reads this to change sizing or block an
    # entry. It exists so the frequency and outcome of agreement can be
    # measured before anyone decides whether the doubled exposure is worth the
    # head-to-head comparison it buys. Null for trades predating the column.
    concurrent_correlated_entry: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # trade_id of the other provider's trade, when the above is True. Kept so a
    # correlated pair can be reconstructed and scored together rather than
    # only counted.
    correlated_with_trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # origin distinguishes the original TradingView signal ("SIGNAL") from a paper
    # trade opened because an AI reviewer proposed an alternative call after
    # rejecting the original signal ("AI_ALT_OPENAI", "AI_ALT_CLAUDE", etc). Lets
    # the evaluation phase compare outcomes side by side without touching the
    # normal signal-trading path. source_trade_id links an AI_ALT_* trade back to
    # the original trade it was proposed alongside.
    origin: Mapped[str] = mapped_column(String(32), default="SIGNAL", nullable=False)
    source_trade_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    # Structured record of the AI's rationale for an AI_ALT_* trade (null for
    # normal SIGNAL trades) so it can be displayed directly instead of only
    # existing inside a LogEvent JSON payload.
    ai_action: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    ai_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ai_reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # 26 Aug 2026: four 0-100 sub-scores recorded alongside ai_confidence for
    # future calibration research (see CLAUDE.md). Pure instrumentation --
    # nothing reads these to gate, size, or shape a trade; null on any trade
    # opened before this column existed or whose provider omitted them.
    ai_setup_quality: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ai_entry_quality: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ai_risk_quality: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ai_market_alignment: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # 4 Sep 2026, app.quick_scalp's VWAP 2-sigma mean-reversion rebuild: the
    # underlying INDEX price level that invalidates the thesis structurally
    # (C0.low - 1pt for a CE, C0.high + 1pt for a PE, capped at 14 points
    # from the trigger price) -- a genuinely different concept from
    # stoploss/target above, which are OPTION PREMIUM levels. Checked each
    # cycle against the live index spot, independent of and in addition to
    # the premium-based stop. Null for every trade before this column
    # existed and for every non-QUICK_SCALP origin.
    structural_stop_level: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # 5 Sep 2026, app.validated_signal's full Morning/Afternoon breakout
    # rebuild: the counterpart SPOT INDEX target level (structural_stop_
    # level's sibling) -- both are index price levels checked by that
    # module's own 5-second exit poll, never the shared 30s premium monitor.
    # Reused rather than a third Quick-Scalp-only concept: same "a stop/
    # target measured on the underlying, not the premium" idea, just also
    # used for the target side here since Validated Signal's whole risk
    # construction (per its external spec) lives on the index, not the
    # option. Null for every trade before this column existed and for every
    # non-VALIDATED_SIGNAL origin.
    structural_target_level: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    @property
    def mfe_percent(self) -> float | None:
        """Running Maximum Favorable Excursion, as a percent of entry premium.

        Every trade in this app is long (only BUY_CE/BUY_PE ever opens a
        position -- see CLAUDE.md's "Exit paths" table), so the best price
        ever seen is highest_price, tracked unconditionally on every 30s
        monitor tick by app.multi_strategy.monitor_open_trades (and the
        equivalent per-strategy monitors for AUTONOMOUS_AI/AGENTIC_AI). This
        is a live, read-only view of that column -- 30 Nov 2026, "I want live
        highest mfe to display for every trade" -- not a new tracking
        mechanism. None on a trade with no highest_price yet (hasn't ticked
        once since open) rather than a fabricated 0.0, same "null means not
        recorded" convention as every other derived field in this model.
        """
        if self.highest_price is None or not self.entry_price:
            return None
        return round((self.highest_price - self.entry_price) / self.entry_price * 100, 2)


class StrategyTradeTick(Base):
    """Periodic premium samples for an open StrategyTrade, recorded on the
    existing 30s monitor tick. Powers the live per-trade sparkline on the
    owner/client live dashboards -- without this there is no real history to
    chart, only the single current_premium point."""

    __tablename__ = "strategy_trade_ticks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    premium: Mapped[float] = mapped_column(Float, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)


class IndexPriceTick(Base):
    """Periodic spot-price samples per index, recorded (throttled) whenever
    the live dashboard polls for fresh figures. Used to compute today's
    change and day range without assuming the broker API exposes a reliable
    previous-close field."""

    __tablename__ = "index_price_ticks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    index_symbol: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)


class Candle(Base):
    """Exchange OHLCV candles per index, from SmartAPI getCandleData.

    Exists to replace IndexPriceTick as the AI's market-data input. Ticks were
    sampled by whatever happened to call the recorder, so their density varied
    with whether a browser tab was open -- a confound underneath every
    comparison. Candles come from the exchange and don't vary with anything.

    Storage policy: 1-minute rows are the source of truth for the live path,
    with 5/15/60-minute derived by resampling, so the timeframes cannot drift
    out of agreement with each other. 5-minute rows are ALSO stored directly
    for historical backfill, because SmartAPI only serves ~30 days of 1-minute
    but ~100 days per request of 5-minute -- a multi-year backtest is only
    possible at 5-minute. See scripts/backfill_candles.py, which checks the two
    agree on their overlapping window before any fitted parameter is trusted.

    volume is stored but is always 0 for index instruments -- the index itself
    isn't traded. Real volume/VWAP needs the FUTIDX contract, which
    scripts/backfill_futures.py stores in this same table under
    "<INDEX_SYMBOL>_FUT" as index_symbol (e.g. "BANKNIFTY_FUT") -- a distinct
    key, not a new table, so existing load_bars/resample tooling needs no
    changes to read futures candles instead of spot ones.
    """

    __tablename__ = "candles"

    index_symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    interval: Mapped[str] = mapped_column(String(16), primary_key=True)
    # IST-naive minute timestamp. SmartAPI returns IST-offset strings; storing
    # the naive local minute keeps the primary key stable and comparisons cheap
    # without re-introducing the tzinfo round-trip problem SQLite has.
    ts_ist: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)


class AIOriginationLog(Base):
    """One row per AI Origination decision, including the ones that never trade.

    WHY THIS EXISTS
    ---------------
    AI Origination's most common output is NONE, and until now NONE left no
    queryable trace -- only a `logger.info` line that journalctl eventually
    rotates away. Every other strategy path writes to ai_context_logs; this one
    did not, so "why did it decline" was answerable only for as long as the
    journal happened to retain it.

    That gap became concrete on 6 Aug: Bank Nifty held a genuine TREND regime
    from 14:54 to 15:09 with four setups active, and Claude returned NONE every
    cycle. The plausible explanation is the trend-age caution shipped days
    earlier doing its job -- but the trend-age values at those moments were
    never stored, so it cannot be confirmed or refuted. That specific question
    is permanently unanswerable; this table exists so the next one is not.

    It matters most right now because the two-week observation window on the
    trend-age fix has just started, and the whole question is whether behaviour
    changed. Judging that from trades alone would sample only the decisions that
    said yes.

    PURE INSTRUMENTATION. Nothing reads this to make a decision.
    """

    __tablename__ = "ai_origination_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    index_name: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_role: Mapped[str] = mapped_column(String(16), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 26 Aug 2026: four 0-100 sub-scores, same instrumentation-only status and
    # null-on-omission convention as confidence itself -- see StrategyTrade's
    # matching ai_setup_quality/etc. columns and CLAUDE.md.
    setup_quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_alignment: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Null unless the decision actually opened a trade -- which is correct, not
    # a gap: NONE and ERROR have no trade to point at.
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    regime: Mapped[str] = mapped_column(String(16), nullable=False)
    adx: Mapped[float | None] = mapped_column(Float, nullable=True)
    cpr: Mapped[str | None] = mapped_column(String(16), nullable=True)
    setups: Mapped[str] = mapped_column(Text, nullable=False)

    trend_duration_bars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trend_duration_pct_of_session: Mapped[float | None] = mapped_column(Float, nullable=True)
    move_extent_atr: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 27 Aug 2026: Kaufman's Efficiency Ratio over the last ~hour of 5-min
    # bars -- see app/market_context.py's compute_efficiency_ratio. Same
    # descriptive-only, not-backtested status as the trend-age fields above.
    chop_efficiency_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    # SPLIT BY SIDE rather than the single integer the spec asked for. At
    # decision time the direction is not yet known -- the decision is what
    # determines it -- so a single "same direction" count is undefined for
    # exactly the NONE rows this table was built to capture. Both are stored so
    # a declined cycle can still be read against how many entries the prevailing
    # direction had already taken.
    same_direction_entries_ce: Mapped[int | None] = mapped_column(Integer, nullable=True)
    same_direction_entries_pe: Mapped[int | None] = mapped_column(Integer, nullable=True)

    concurrent_correlated_entry: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    correlated_with_trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    context_json: Mapped[str] = mapped_column(Text, nullable=False)
    # The PARSED decision, not the raw HTTP body. Retaining full bodies for
    # every cycle of every provider would grow without bound for data that is
    # only diagnostic on failure -- and on failure the raw payload is already
    # preserved in error_detail, which carries a bounded excerpt of it.
    model_response_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)

    data_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    risk_units_extrapolated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("idx_ai_origination_logs_index_provider", "index_name", "provider", "timestamp"),
    )


class AutonomousAILog(Base):
    """One row per Autonomous AI entry-decision cycle, including NONE, a
    deterministic pre-call block, or a post-decision override -- see
    CLAUDE.md's "Autonomous AI CE/PE bias investigation" entry (17 Sep 2026).

    WHY THIS EXISTS
    ---------------
    Autonomous AI's own dominant output is NONE (325 of 402 raw decisions
    across a real 30-day window sampled 17 Sep 2026), and until now a NONE
    decision left no queryable trace at all -- only a bare
    `logger.info("... -> NONE")` line with no reasoning attached, eventually
    rotated away by journald. AI Origination already solved exactly this gap
    for itself on 26 Aug 2026 (see AIOriginationLog above); this table gives
    Autonomous AI the same capability.

    The concrete question this exists to answer: that same 30-day sample
    found Autonomous AI's raw decisions skewed 10:1 toward BUY_PE (70) over
    BUY_CE (7), against a real but comparatively modest -2.5% to -3.5% market
    move over the same window on both indices -- a lean that looked
    disproportionate to the move, but could not be checked further because
    the model's own stated reasoning for its 325 NONE decisions was never
    captured anywhere. This table exists so that question, and the next one
    like it, is answerable from stored data.

    PURE INSTRUMENTATION. Nothing here influences a decision, a trade, or a
    gate.
    """

    __tablename__ = "autonomous_ai_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    index_name: Mapped[str] = mapped_column(String(32), nullable=False)

    # The model's own raw, intended action -- BUY_CE / BUY_PE / NONE / ERROR
    # -- never the post-override outcome, so a query for "what did the model
    # actually want to do" is never contaminated by what a downstream gate
    # did about it afterward. A deterministic pre-call block that never
    # reached the model is recorded as NONE here (no decision was ever made
    # to have an opinion about), with block_reason naming why.
    raw_decision: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Non-null only when a deterministic mechanism changed what would
    # otherwise have happened: SESSION_PHASE / ADX_FLOOR (a pre-call gate
    # that never reached the model), EMA_REGIME_OVERRIDE (a post-decision
    # veto back to NONE), or EXECUTION_FAILED (the model's own BUY_CE/BUY_PE
    # survived the override but couldn't resolve a contract/LTP). Null means
    # raw_decision above is exactly what happened.
    block_reason: Mapped[str | None] = mapped_column(String(24), nullable=True)

    # Null unless this decision actually opened a trade.
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Feature snapshot -- see app.ai.autonomous._Features, the module's own
    # deterministic feature set, computed fresh each cycle for this index.
    spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    vwap: Mapped[float | None] = mapped_column(Float, nullable=True)
    vwap_relation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fast_ema: Mapped[float | None] = mapped_column(Float, nullable=True)
    slow_ema: Mapped[float | None] = mapped_column(Float, nullable=True)
    trend_regime: Mapped[str | None] = mapped_column(String(16), nullable=True)
    adx: Mapped[float | None] = mapped_column(Float, nullable=True)
    dist_to_pdh: Mapped[float | None] = mapped_column(Float, nullable=True)
    dist_to_pdl: Mapped[float | None] = mapped_column(Float, nullable=True)
    session_phase: Mapped[str | None] = mapped_column(String(24), nullable=True)
    chop_efficiency_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    recent_price_change_percent: Mapped[float | None] = mapped_column(Float, nullable=True)

    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("idx_autonomous_ai_logs_index_timestamp", "index_name", "timestamp"),
    )


class AgenticAILog(Base):
    """One row per Agentic AI entry-decision cycle (the Orchestrator's own
    decision) -- mirrors AutonomousAILog's shape and reason for existing
    directly above. PURE INSTRUMENTATION: nothing here influences a
    decision, a trade, or a gate.

    Built 7 Dec 2026 alongside app.ai.trap_registry specifically so a
    known-trap check (CHOP_WEAK_TREND, TREND_ALREADY_MATURE,
    SAME_DIRECTION_REPEAT_LOSS -- see that module) can eventually be
    properly backtested for this origin the way AI Origination's and
    Autonomous AI's own gates already were, something this origin had no
    way to do before this table existed. Only decisions where a real
    directional lean was reached are logged (a genuine model NONE, a
    provider/parse error, a Flow-Confirmation-Gate block, or an opened
    trade) -- same "no direction was ever considered" exclusion
    AutonomousAILog already applies to its own position-already-open and
    insufficient-data skips.
    """

    __tablename__ = "agentic_ai_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    index_name: Mapped[str] = mapped_column(String(32), nullable=False)

    # The Orchestrator's own raw decision -- BUY_CE / BUY_PE / NONE / ERROR
    # -- never a post-gate outcome, so "what did the model actually want
    # to do" is never contaminated by what the Flow Confirmation Gate did
    # about it afterward. block_reason records that separately.
    raw_decision: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ORCHESTRATOR_ERROR / PARSE_ERROR / FLOW_GATE, or null when raw_
    # decision above is exactly what happened.
    block_reason: Mapped[str | None] = mapped_column(String(24), nullable=True)

    # Null unless this decision actually opened a trade.
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # The two sub-agents' own leans this cycle (app.ai.agentic._AgentVerdict).
    technical_lean: Mapped[str | None] = mapped_column(String(16), nullable=True)
    news_lean: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # Feature snapshot -- app.ai.agentic._TechnicalFeatures, computed fresh
    # each cycle for this index.
    adx: Mapped[float | None] = mapped_column(Float, nullable=True)
    chop_efficiency_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    trend_regime: Mapped[str | None] = mapped_column(String(16), nullable=True)
    vwap_relation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    trend_duration_pct_of_session: Mapped[float | None] = mapped_column(Float, nullable=True)
    move_extent_atr: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Today's own same-direction consecutive-loss streak for EACH
    # direction on this index, regardless of which one (if any) this
    # decision ultimately picked -- kept as two explicit numbers rather
    # than folded into the generic trap text below, since they're worth
    # a direct query on their own.
    same_direction_ce_losses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    same_direction_pe_losses: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Comma-joined names of every app.ai.trap_registry check that fired
    # this cycle (e.g. "CHOP_WEAK_TREND,SAME_DIRECTION_REPEAT_LOSS");
    # null means none did. traps_detail carries every check's own detail
    # string, triggered or not, for audit -- a new trap added to the
    # registry needs no schema change here, since both columns are plain
    # text.
    traps_triggered: Mapped[str | None] = mapped_column(String(255), nullable=True)
    traps_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("idx_agentic_ai_logs_index_timestamp", "index_name", "timestamp"),
    )


class AgenticAIPromptLog(Base):
    """One row per Agentic AI live-model call (24 Dec 2026): the exact user
    prompt sent, the raw reply, token usage and latency. Written only while
    AgenticAISettings.prompt_logging_enabled is on. PURE INSTRUMENTATION --
    nothing reads this to make a decision.

    variant is CURRENT for the prompts that actually trade and SHADOW for the
    rewritten prompts run beside them (app.ai.agentic_shadow). System prompts
    are module constants, so only their name and a short hash are stored, not
    the full text on every row. cycle_id groups every call made in one
    5-minute agentic-ai-check run. trade_id links an exit call to its real
    trade, or an Orchestrator call to the trade it opened; shadow_trade_id
    does the same for the shadow."""

    __tablename__ = "agentic_ai_prompt_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    cycle_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    variant: Mapped[str] = mapped_column(String(16), nullable=False)  # CURRENT / SHADOW
    role: Mapped[str] = mapped_column(String(24), nullable=False)  # NEWS / TECHNICAL / ORCHESTRATOR / EXIT
    index_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    trade_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    shadow_trade_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    system_prompt_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    system_prompt_sha: Mapped[str | None] = mapped_column(String(16), nullable=True)
    user_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    response_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)


class AgenticShadowTrade(Base):
    """A paper-only position opened by the REWRITTEN Agentic AI prompts
    (app.ai.agentic_shadow), 24 Dec 2026. Never a StrategyTrade, never an
    order, never seen by the 30s monitor, risk locks, stats or Telegram. Its
    exits are simulated from the contract's own 1-minute candles with the
    same mechanical rules the real trades get (stop, target, 15-minute
    scratch, giveback trails, square-off), plus the rewritten exit prompt.
    profit_loss is gross; estimated_cost/net_pnl come from app.trade_costs."""

    __tablename__ = "agentic_shadow_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shadow_trade_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    index_symbol: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    signal: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    symboltoken: Mapped[str] = mapped_column(String(32), nullable=False)
    strike: Mapped[float | None] = mapped_column(Float, nullable=True)
    expiry: Mapped[str | None] = mapped_column(String(32), nullable=True)
    option_type: Mapped[str] = mapped_column(String(4), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    spot_at_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    stoploss: Mapped[float] = mapped_column(Float, nullable=False)
    target: Mapped[float] = mapped_column(Float, nullable=False)
    highest_price: Mapped[float] = mapped_column(Float, nullable=False)
    lowest_price: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="OPEN", nullable=False)  # OPEN / CLOSED
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    profit_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    entry_trigger: Mapped[str | None] = mapped_column(Text, nullable=True)
    exit_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TradeRecord(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    signal: Mapped[str] = mapped_column(String(16), nullable=False)
    strike: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    exit_price: Mapped[float] = mapped_column(Float, nullable=False)
    stoploss: Mapped[float] = mapped_column(Float, nullable=False)
    target: Mapped[float] = mapped_column(Float, nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    pnl_percent: Mapped[float] = mapped_column(Float, nullable=False)
    trading_mode: Mapped[str] = mapped_column(String(16), default=TradingMode.PAPER, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DailyStats(Base):
    __tablename__ = "daily_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date, unique=True, index=True, nullable=False)
    pnl_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    pnl_amount: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    wins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    consecutive_losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    risk_locked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LogEvent(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    level: Mapped[str] = mapped_column(String(16), default="INFO", nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class ReportType:
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    PATTERN = "PATTERN"
    ORIGINATION = "ORIGINATION"
    # 25 Oct 2026: app.ai.agentic's backtest/QA agent -- reuses AIReport
    # wholesale (same table, same _save_report shape) rather than a new
    # report table, same precedent as ORIGINATION above (15 Aug 2026).
    AGENTIC_QA = "AGENTIC_QA"
    # 25 Oct 2026, same day: app.ai.agentic's logging agent -- a daily
    # cross-strategy digest (AI Origination, Autonomous AI, Quick Scalp,
    # Validated Signal, and this strategy's own AGENTIC_AI bucket) replacing
    # the manual "upload today's export" chat routine. Same AIReport reuse.
    AGENTIC_DAILY_LOG = "AGENTIC_DAILY_LOG"
    # 10 Dec 2026: app.ai.agentic_review's post-close review -- every Agentic
    # AI trade compared with the real index chart, plus lessons. Same reuse.
    AGENTIC_TRADE_REVIEW = "AGENTIC_TRADE_REVIEW"
    # 28 Nov 2026: app.ai.premarket's once-a-day briefing (support/resistance
    # levels + a genuine overnight global-markets headline read), persisted
    # here rather than a new table so Agentic AI's News Agent can read it
    # back with a single cheap query -- same AIReport-reuse precedent as
    # every entry above, kept short to stay well within this column's width.
    PRE_MARKET = "PRE_MARKET"


class AIReport(Base):
    __tablename__ = "ai_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    period_start: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    stats_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)
