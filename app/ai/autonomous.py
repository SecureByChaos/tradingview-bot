"""Autonomous AI -- a fourth AI subsystem, deliberately independent of the
other three (see CLAUDE.md's "Three AI subsystems, deliberately independent"
section), built for one explicit request: "AI will take its own decision
regardless of any adx or signal. Just it take trades and exit on its own."

3 SEP 2026 -- REBUILT PER AN EXTERNAL DESIGN DOCUMENT, IMPLEMENTED AS
SPECIFIED RATHER THAN ADAPTED
------------------------------------------------------------------------
The module previously here (shipped the same day, PR #81) deliberately
ADAPTED a pasted external redesign proposal: it kept the one genuinely new,
well-grounded idea (a stagnation exit) and declined four other mechanisms
(a VWAP/ADX pre-filter, a mid-session hard entry block, a fixed-width
trailing stop, an ADX gate) with specific, evidence-based reasons -- VWAP had
no real data source, the ADX gate had already been tested and rejected, the
mid-session block contradicted this project's one Bonferroni-significant
finding, and the fixed-width trail was the same shape a 31 Jul holdout had
already found clips winners early. That reasoning is preserved below where
it still applies, but the user's follow-up instruction was explicit and
unambiguous: "Do whatever said in md file i shared without any judgement" --
a deliberate override of the earlier adapted decision, made with the full
tradeoff breakdown already in hand. This rebuild implements the document as
written, including the four previously-declined mechanisms, because the
person who owns this money asked for exactly that after being told what it
would cost. Two things make that override lower-risk than it would be for
almost any other module in this app: this strategy is structurally
paper-only (see below -- no live order path exists to gate, not just one
that's off by default), and the previously-rejected findings were about
OTHER modules' entries (AI Origination's mechanical drift rule, rule-based
strategies' shared exit branch) -- Autonomous AI's own real track record
(6 closed trades as of 3 Sep) has never been large enough to confirm or
refute any of this on its own terms.

WHAT MAKES THIS DIFFERENT FROM AI ORIGINATION
------------------------------------------------
AI Origination (app.ai.originator) already opens trades entirely on its own
judgment, with no TradingView signal involved. What still makes this module
distinct: the model is re-asked, every cycle, whether to HOLD or EXIT an
open position, and an EXIT answer actually closes the trade immediately --
AI Origination's exit is mechanical (a stop/target proposed once at entry).
This is real, ongoing LLM cost per open position per cycle that AI
Origination does not have -- flagged directly to the user before this module
was first built, who chose it anyway over the cheaper fixed-stop/target
alternative.

Unlike the original build, this module's ENTRY decision is no longer made
on price/range alone. It now runs the same class of deterministic feature
engine AI Origination's own market_context already provides (ADX, EMA9/21,
PDH/PDL, via app.market_context.build_market_context, reused rather than
reimplemented) plus one genuinely new feature this project has never had
before: a real intraday VWAP, computed from a FUTURES contract's actual
volume rather than the index instrument's own candles, which report volume
as zero (see CLAUDE.md -- the same wall BNV5.1/BNV6's VWAP gate hits, and
the reason VWAP could not be backtested for those strategies either). The
model is still the final gate before a trade opens -- SYSTEM_PROMPT_ENTRY
below defaults to NONE and states its own criteria explicitly -- but Python
now blocks the clearly-bad cases (session phase, ADX floor) before spending
an API call on them, per the design document's own "Hard Gating Rules in
Python" stage.

A KNOWN, NAMED RISK -- NOT SWEPT UNDER THE RUG
--------------------------------------------------
This project's own 30 Jul 2026 two-year backtest ("AI Origination's entry
signal does not work", CLAUDE.md) found ZERO positive directional edge in a
45-minute price-drift rule on either index. That finding was about a signal
built from price action ALONE, with no ADX/EMA/VWAP structure behind it --
the same class of input the ORIGINAL version of this module used. This
rebuild's entry gate is structurally different (ADX-gated, VWAP-gated,
session-phase-gated), so the 30 Jul finding does not describe it directly --
but the ADX gate specifically has ALSO already been tested for AI
Origination and found NOT SUPPORTED at any floor, on both real trade history
and the full 2-year index archive (scripts/adx_gate_backtest.py). That
result was for a different population (AI Origination's own decisions, not
this module's), so it does not mechanically transfer either -- but it means
"ADX-gated" is not itself a proven improvement in this codebase's own
history. This module's own real results, on its own real population, remain
the only way to actually answer whether this specific construction works --
read them with the same "not yet enough evidence" discipline as everything
else in this project.

PAPER BY DEFAULT (live path added 12 Dec 2026)
-------------------------
Until 12 Dec 2026 this was structurally paper-only. An entry can now go LIVE,
but only through app.live_orders.execute_entry: admin opt-in (off by
default) + SMARTAPI_LIVE_TRADING + bot RUNNING + a daily live loss limit,
always exactly 1 lot, real fill confirmed. This module still never calls
smartapi.place_market_order itself. The paragraph below describes the
original paper-only reasoning -- of every experimental strategy in this project, this remains the
least validated and the most expensive to run wrong, so it gets the
strictest treatment. This is also the main reason implementing the document
"without judgement" is a reasonable choice: the blast radius of a wrong
design decision here is paper P&L and API spend, not real capital.

FEATURE ENGINE -- WHAT'S DETERMINISTIC, WHAT'S STILL THE MODEL'S CALL
----------------------------------------------------------------------------
Computed fresh in Python every cycle, for every enabled index, before either
the entry or exit prompt is built (see _compute_features):

  - Intraday VWAP and the spot's relation to it (ABOVE_VWAP / BELOW_VWAP /
    AT_VWAP, the last one meaning within 0.1% of VWAP per the design doc).
    Computed from a FUTIDX futures contract's real 1-minute volume (see
    OptionFinder.find_current_futures_contract and _compute_futures_vwap) --
    index instruments cannot support this at all. Fails closed to
    vwap=None / vwap_relation="UNKNOWN" if the futures contract can't be
    resolved or has no volume yet today; this does not fail the rest of the
    feature set, since it is one input among several, not a precondition
    for computing ADX/EMA/PDH-PDL.
  - Fast/slow EMA (9/21, on 5-min bars) and the resulting trend regime
    (BULLISH / BEARISH / NEUTRAL) -- both already computed by
    build_market_context, reused rather than recomputed.
  - ADX(14) on 5-min bars -- same source.
  - Distance to the previous day's high/low (PDH/PDL) -- same source
    (app.market_context.Levels).
  - Session phase, on the design document's own boundaries: OPENING_
    VOLATILITY (<09:30), MORNING_MOMENTUM (09:30-11:15), CHOP_ZONE
    (11:15-13:30), AFTERNOON_TREND (13:30-15:00), SQUARE_OFF_ZONE (>=15:00).

Three deterministic hard gates block a fresh entry before any LLM call, two
per the document's own AutonomousOptionsAgent.evaluate_entry sample code
specifically (not every criterion the prompt text lists -- see
_ENTRY_BLOCKED_SESSION_PHASES and _ADX_HARD_FLOOR), plus a third added
later from this module's own real history (_ENTRY_WINDOW_START/_END, see
the dated entry below):
  - session_phase in {OPENING_VOLATILITY, SQUARE_OFF_ZONE} (CHOP_ZONE was
    removed from this set 18 Sep 2026 -- see the dated entry below)
  - ADX < 18
  - outside 10:30-13:30 IST (17 Nov 2026 -- the one window this module's own
    trade history is reliably profitable in; see the dated entry below)

VWAP relation, ADX >= 20, and PDH/PDL proximity remain the model's own
judgment call, stated as explicit criteria in SYSTEM_PROMPT_ENTRY -- the
document's own design keeps these as LLM criteria rather than Python hard
gates, and this rebuild preserves that split rather than tightening it
further.

A deterministic POST-decision check was added 4 Sep 2026, after the
document's own design: EMA-regime/action alignment (_regime_matches_action).
This one is necessarily a post-decision check, not a pre-call gate like the
three above -- it depends on which direction the model actually chose. Real production
data (Autonomous AI's first two live trades under this rebuild, both real
losses' companion trade included) showed the model deciding BUY_PE while
its own returned reasoning explicitly named the EMA regime as bullish/
contradictory, i.e. failing to self-enforce a criterion SYSTEM_PROMPT_ENTRY
itself states as required ("ALL must be true", "Contradictory signals
exist... Mandatory Reject NONE"). A decision whose direction disagrees with
the EMA regime it was shown is now overridden to NONE in Python rather than
trusted from the model's own self-report -- see check_autonomous_entry.

A NON-GATING addition, 9 Sep 2026: SAME-DAY TRADE HISTORY IN THE ENTRY PROMPT
------------------------------------------------------------------------------
Triggered by a real trading day (9 Sep 2026) where this module opened
BUY_PE seven times across both indices with nearly identical reasoning each
time, six of them losing -- the model had no way to know it was repeating
the same thesis, because the entry prompt built by _build_entry_prompt never
included anything about this module's own prior trades. Explicitly asked
NOT to fix this with a hard same-direction gate (the shape
app.ai.originator's own _same_direction_consecutive_losses uses): a real
trade the same day (Nifty PE, third same-direction attempt after two
losses) won cleanly, which a fixed-threshold block would also have
refused. Instead, _recent_history_text now renders each index's own
closed-AUTONOMOUS_AI-trade record for today, broken down by direction (win/
loss count, mean P&L, and a losing-streak counter once it reaches 2), into
the entry prompt as a new section -- and SYSTEM_PROMPT_ENTRY now explicitly
asks the model to weigh that history itself and explain what's different
about a repeat attempt, rather than restate the checklist as if nothing had
happened. This is instrumentation/persuasion, not enforcement: nothing is
blocked here, and it is a genuinely open question whether an LLM given its
own recent same-day outcomes actually changes behavior in response, or just
produces better-justified repeats of the same decision -- read the next
few days of `ai_reasoning` on any repeated same-direction entry to see
which one this turns out to be.

A second NON-GATING addition, same day: MARKET EFFICIENCY (CHOP) AWARENESS
------------------------------------------------------------------------------
Triggered by the very next real trading day (10 Sep 2026): both indices
trended net-bearish all session (every trade that day was BUY_PE), but the
day's worst loss (-13.88%, Nifty) opened right as a bounce began inside that
larger downtrend. At entry, ADX read 23.1 -- above this module's floor,
logged as "confirming trend strength" -- because ADX is deliberately a
lagging, session-cumulative signal (see app/indicators.py's own docstring);
it had no way to reflect that the immediately preceding stretch had already
started reversing. Chart review confirmed a clear counter-trend leg sat
right under that entry.

Fixed by reusing app.market_context.compute_efficiency_ratio -- Kaufman's
Efficiency Ratio over the trailing ~1 hour of 5-min closes, already computed
inside build_market_context for AI Origination's own chop gate (27 Aug
2026) and now read off the same MarketContext object here at zero extra
cost (context.chop_efficiency_ratio, no new SmartAPI call). Below 0.3 =
CHOPPY, 0.3-0.5 = MIXED, >=0.5 = CLEAN -- identical bands to
app.ai.originator's own _efficiency_ratio_text.

Deliberately prompt-only on both sides, not a Python gate, per explicit
instruction: SYSTEM_PROMPT_ENTRY now lists a CHOPPY reading as its own
Mandatory Reject condition (independent of ADX, so a "trending" ADX cannot
override it), and SYSTEM_PROMPT_EXIT gained a new Chop Protection section
telling the model not to hold a losing or breakeven position through a
CHOPPY session hoping it resolves -- prefer EXIT unless it can name something
concrete that makes this position different from ordinary chop noise. This
is a softer choice than AI Origination's own chop gate, which is a hard
Python block (and even that required tightening to chop-AND-weak-ADX after
chop alone was found to falsely block a genuinely trending market) --
whether a prompt-only instruction actually stops entries like the 10 Sep
trigger trade, or just adds another caveat the model states and trades past
anyway (the same open question the same-day-history feature above already
raised), is unverified until real decisions accumulate against it.

A third NON-GATING addition, next real trading day: RECENT (~15 MIN) PRICE
ACTION, ALONGSIDE THE HOURLY CHOP READING
------------------------------------------------------------------------------
The Market Efficiency addition above shipped, then on the very next real
trading day (11 Sep 2026) missed the exact failure it was built for. Two
Autonomous AI entries the same session -- a BankNifty BUY_PE with Market
Efficiency reading MIXED, a Nifty BUY_PE with Market Efficiency reading
CLEAN -- both opened directly into a 2-3-candle bounce that was plainly
visible on the live 5-minute chart at entry time. Reading
compute_efficiency_ratio's own math explains why: it is a ~1 HOUR window: net
displacement over total path length across that whole hour. A move that ran
cleanly in one direction for most of the hour and only reversed in the last
couple of bars can still read CLEAN or MIXED, because the reversal has not
yet consumed enough of the hour's total path to move the ratio. This is not a
bug in the ratio -- it is answering a genuinely different question ("has the
last hour been clean overall") from "which way has price actually moved in
just the last few candles", and nothing in this module previously answered
the second question at all.

Fixed by adding app.market_context.compute_recent_price_change_percent -- a
signed % change in close over the most recent ~15 minutes (3 five-minute
bars), read off the same MarketContext object already built this cycle
(context.recent_price_change_percent, zero new SmartAPI cost). Labelled
RISING / FALLING / FLAT / UNKNOWN by _recent_momentum_label, shown in both
prompts alongside (not instead of) the hourly Market Efficiency reading.

Deliberately prompt-only again, same posture as the chop addition and for
the same reason -- this is a second, narrower signal added on top of an
already-soft mechanism, and escalating straight to a Python gate before
either has been watched against real decisions would make it impossible to
tell which one is actually doing the work if a future trade still gets
through. SYSTEM_PROMPT_ENTRY's Mandatory Reject list gained a new condition:
Recent Price Action moving opposite to the direction being evaluated is its
own independent reject, regardless of how clean the hourly reading is.
SYSTEM_PROMPT_EXIT's Structural Invalidation section gained a matching
"Recent Reversal" rule treating an adverse ~15-minute move against an open
position as an early signal of the same failure Adverse Momentum (the
existing VWAP-contradiction rule) already protects against -- worth weighing
before a full VWAP contradiction has had time to form. The HOLD criteria
list was extended to match, so the reject and hold conditions cannot quietly
disagree with each other, the same discipline already applied when Market
Efficiency was added.

Whether a second soft caution actually closes this gap, or the model cites
both readings and trades through anyway (the same open question raised
twice already, for the same-day-history feature and for Market Efficiency
itself), remains to be seen -- read the next several days of `ai_reasoning`
on any entry or HOLD decision made while Recent Price Action disagrees with
the position/direction in question.

CHOP_ZONE downgraded from a hard Python block to a model-weighed caution
(18 Sep 2026)
------------------------------------------------------------------------------
Trigger: a real Nifty rally (~50 points, roughly 11:00 AM-1:00 PM IST) went
completely untraded by this module on 17 Sep 2026 -- confirmed via
journalctl (the CHOP_ZONE-gate-backtest table hadn't deployed yet):
10:45-11:11 AM blocked by the ADX floor (the move hadn't built strength
yet), then EVERY cycle from 11:15 AM through 1:27 PM blocked by this exact
CHOP_ZONE hard gate. The model was never once asked about a real, visible
move. This was a previously-named tension, not a new discovery: when the
CHOP_ZONE block first shipped (3 Sep 2026), this project's own notes
already flagged that its window sits almost entirely inside the ONE
Bonferroni-significant finding this project's entire two-year backtest
history has produced -- EMA_STACK/ST_ALIGNED/ORB_BREAK/PDH_PDL_BREAK setups
carry a real, replicated forward edge specifically in 11:00-14:00 IST (31
Jul 2026 walk-forward). `scripts/chop_zone_gate_backtest.py` was built the
same day to test whether the block was over-broad, per this project's own
standing discipline of backtesting before touching a gate -- but the
explicit instruction that followed ("allow autonomous ai to trade in chop
zone time but with caution") settles the *shape* of the fix directly,
independent of that backtest's still-pending result: not remove the
caution, replace the hard Python block with a model-weighed one.

CHOP_ZONE is removed from _ENTRY_BLOCKED_SESSION_PHASES -- the model is now
asked during this window exactly as it is during MORNING_MOMENTUM/
AFTERNOON_TREND, since features.session_phase was already shown to it in
_build_entry_prompt regardless of whether Python blocked the call. What
changed is SYSTEM_PROMPT_ENTRY: the old "Current session is CHOP_ZONE" bare
Mandatory Reject bullet is gone, replaced by a new numbered "CHOP_ZONE
Caution" section that does not reject on session phase alone, but requires
a materially stricter bar during this window specifically -- ADX
comfortably above (not merely at) the 20 floor, Market Efficiency reading
CLEAN rather than merely non-CHOPPY, and Recent Price Action agreeing with
the direction rather than just failing to disagree -- and requires the
model's own reasoning to name which of those three justified trading
through the window, so a marginal pass cannot hide behind a vague
justification. OPENING_VOLATILITY and SQUARE_OFF_ZONE remain hard-blocked
in Python, unchanged -- neither was in question here, and both describe
conditions (pre-open illiquidity, imminent square-off) with no equivalent
"but there might be real edge here" tension to weigh.

This is the same escalation pattern this module already uses in the
opposite direction elsewhere (chop efficiency and recent-price-action are
both soft, prompt-only cautions layered onto entry decisions rather than
hard gates) -- here a hard gate is being loosened into a soft one, on
direct instruction, rather than a soft one being tightened. Whether the
model actually applies the stricter CHOP_ZONE bar in practice, or trades
through it citing the readings without them being genuinely clean, is the
same open question this project has repeatedly flagged for every other
soft caution in this module (the same-day-history feature, Market
Efficiency, Recent Price Action) -- unverified until real CHOP_ZONE
decisions accumulate. `scripts/chop_zone_gate_backtest.py`'s real-data run
is still worth doing once available: it answers a related but different
question (does CHOP_ZONE show worse forward edge than the rest of the day
at all), which is useful context for judging this prompt's real effect
even though it no longer gates whether the model gets asked in the first
place.

A THIRD pre-call hard gate: entries restricted to the one window this
module's own history is reliably profitable in (17 Nov 2026)
------------------------------------------------------------------------------
Requested directly ("fix the autonomous ai trading time"), following a
full-history analysis of the real trade export (789 closed trades, 3 Jul-13
Nov 2026 -- CLAUDE.md's 15 Nov 2026 entry) that bucketed this module's own
entries by clock hour and found a pattern consistent across every month
observed (Sep, Oct, Nov alike):

  entries before 10:30 IST : 69 trades, -Rs 21,682 net, negative every month
  entries 10:30-13:30 IST  : 94 trades, +Rs 14,387 net, positive every month
  entries 13:30-14:30 IST  : 63 trades, -Rs 15,421 net, negative every month

A bootstrap 90% CI on the pre-10:30 window's own net% versus the 10:30-13:30
window excludes zero ([-6.36, -1.28]) -- reliable on its own terms. The
13:30-14:30 comparison's own CI does NOT quite exclude zero ([-5.30,
+0.38]) -- weaker evidence on that half alone, stated plainly rather than
rounded up to match the stronger half. Restricted anyway, on the strength
of reading negative in all three observed months regardless of the single
CI: this project's own established standard elsewhere treats consistency
across partitions as real evidence independent of whether any one CI
clears (setup_significance.py's own docstring makes the same argument for
setup significance), and the downside of being wrong here is a missed
paper trade, not a real loss.

New _ENTRY_WINDOW_START/_ENTRY_WINDOW_END (10:30/13:30 IST) gate a fresh
entry in check_autonomous_entry, checked first among the three pre-call
gates since it is the cheapest and most certain of the three. Deliberately
NOT the same boundaries as session_phase (CHOP_ZONE is 11:15-13:30 IST, a
question about chop within a session regardless of clock time, not about
which clock hours this module's own entries actually make money in) and NOT
a change to _DEFAULT_TRADING_START/_TRADING_END (09:45/15:00), which still
bound the whole cycle and are shared with the session-close/square-off
logic -- this is a narrower, independent restriction layered inside that
existing window, with its own block_reason="ENTRY_WINDOW" so it is
distinguishable from SESSION_PHASE/ADX_FLOOR in any future query.

Exits are explicitly NOT gated by this window -- an already-open position
keeps being re-asked HOLD/EXIT on the normal cycle (check_autonomous_exits)
regardless of what time it is, same convention as every other time-of-day
restriction already in this codebase (e.g. Quick Scalp's own entry cutoff,
which leaves its own exit check running unconditionally). Blocking a
position from managing itself just because its entry window has since
closed would be a materially different, much riskier change than
restricting new entries, and was not asked for.

Not validated by a dedicated backtest script the way the trend-age hard
gate (11 Aug 2026) or the same-direction consecutive-loss gate (17 Aug
2026) eventually were -- this is a direct application of the full-history
analysis's own numbers, the same evidentiary standard those two gates
shipped on before either had a dedicated script. Watch real decisions after
this deploys: if `block_reason='ENTRY_WINDOW'` rows in `autonomous_ai_logs`
keep showing the model wanting to open the same losing-direction trades it
was blocked from just outside the window (i.e. the restriction isn't
actually removing the population it was built from), that is the signal
this needs a real backtest or a different boundary, not that it should be
left as a one-time, unverified fix.

EXIT MATRIX -- DETERMINISTIC RULES CHECKED BEFORE THE MODEL, IN ORDER
--------------------------------------------------------------------------
check_autonomous_exits checks these in sequence, each one closing the trade
immediately and skipping the LLM call entirely if it fires (matching the
document's own "hard code these so network/model downtime never blows up
your account" instruction). Only if NONE of them fire does the model get
asked at all:

  1. The existing unconditional 15:00 IST cutoff (_TRADING_END, unchanged
     from the original build -- see that constant's own comment).
  2. Session-close warning: minutes_to_square_off <= 15 (from 14:45 IST).
     New. ExitReason.AUTONOMOUS_SESSION_CLOSE.
  3. Peak-giveback (fixed-width): peak_pnl_pct >= 20% and a drop of >= 8%
     from that peak. New -- previously declined as "the same shape the 31
     Jul holdout already found clips winners early"; implemented now per
     the explicit override. ExitReason.AUTONOMOUS_TRAIL_EXIT. Deliberately
     distinct from the already-shipped, PROPORTIONAL giveback-ratio stop
     (app/multi_strategy.py, floor=12%/ratio=30% of the peak-to-entry
     distance, validated against 227 real AI Origination trades) -- both
     can fire on the same trade population; keeping them as separate exit
     reasons is what makes either one's real effect measurable on its own.
  4. Break-even violation: peak_pnl_pct >= 15% and current_pnl_pct <= 1%.
     New. ExitReason.AUTONOMOUS_BREAKEVEN_EXIT.
  5. Stagnation: holding_time_mins >= 25 and current_pnl_pct within +-5%.
     Reuses the mechanism the original build already shipped
     (ExitReason.AUTONOMOUS_STALL_EXIT), window shortened from 60 to 25
     minutes per the document's own number -- the original build's 60-
     minute choice was explicitly a reuse of AI Origination's own STALL_
     EXIT window "rather than inventing a new number"; the override
     instruction supersedes that choice with the document's own value.
  6. Structural invalidation: the position's own option_type contradicts
     the underlying's current spot-vs-VWAP relation (holding CE while spot
     is BELOW_VWAP, or PE while ABOVE_VWAP). New. Requires this cycle's
     computed features; skipped (never fires, falls through to the model)
     when features are unavailable rather than guessing.
     ExitReason.AUTONOMOUS_STRUCTURAL_EXIT.

Two of the document's checkpoints needed NO new code, because they already
fall out of existing infrastructure once the backstop's own nominal
percentages were tightened:
  - "Max Loss per Trade -15% to -18%" and "Profit Target" are already
    enforced by app.multi_strategy's shared FIXED-branch monitor (every 30
    seconds, faster than this module's own ~5-minute cycle) via the trade's
    own trade.stoploss/trade.target -- see _BACKSTOP_STOP_PERCENT_NOMINAL /
    _BACKSTOP_TARGET_PERCENT_NOMINAL below, now 15.0/30.0 (was 35.0/50.0),
    matching the document's own PositionTracker defaults exactly.

A cycle where the exit call errors or is skipped for any reason leaves the
position open (fails to a no-op, not a forced exit) -- the deterministic
matrix above and the shared 15%/30% backstop are what protect it, not a
retry.

ISOLATION
----------
origin="AUTONOMOUS_AI" -- its own population, matched with ==, never counted
in any AI Origination or Validated Signal report/backtest/dashboard filter.
One open position at a time per index. Single-provider only (whichever
AISettings.provider is configured).

WHERE THIS RUNS
-----------------
Its own scheduler job (app.scheduler's "autonomous-ai-check", same 5-minute
cron/market-hours-gate shape as "ai-origination-check"), NOT hooked into
run_origination_checks. External signature (smartapi, option_finder,
trade_manager, feed_store, db) is unchanged by this rebuild -- app.main and
app.scheduler needed no changes.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import AIClient
from app.ai.json_utils import extract_json_object
from app.ai.repository import get_settings
from app.database import SessionLocal
from app.db_models import AISettings, IndexConfig, SLMode, StrategyTrade, TradeResult, TradeStatus, TradingMode
from app.market_context import TrendContext, build_market_context, compute_trend_context, format_trend_context
from app.market_data import (
    BAR_FRESHNESS_SECONDS,
    FIFTEEN_MINUTE,
    FIVE_MINUTE,
    FUTURES_CANDLE_SUFFIX,
    ONE_MINUTE,
    latest_bar_age_seconds,
    load_bars,
    parse_smartapi_row,
    resample,
    store_bars,
)
from app.ai.autonomous_log import record_entry_decision
from app.models import ExitReason, Signal
from app.live_orders import execute_entry
from app.option_finder import OptionFinder
from app.platform import get_index_live_figures, get_or_create_settings, list_index_configs, log_event
from app.premium_model import days_to_expiry, symmetric_premium_percent
from app.signal_validation import check_market_hours
from app.smartapi_client import SmartAPIClient
from app.telegram_service import TelegramService
from app.time_utils import parse_hhmm, to_ist, utc_now

logger = logging.getLogger(__name__)

ORIGIN = "AUTONOMOUS_AI"

# Same reasoning as _MIN_DTE_TO_TRADE everywhere else in this project: a
# fixed-percentage stop is a wider, more noise-resistant index distance at
# longer DTE. Contract survivability, not a trading signal.
_MIN_DTE_TO_TRADE = 5

# Tightened 3 Sep 2026 from 35.0/50.0 to match the design document's own
# PositionTracker(stop_loss_pct=15.0, target_pnl_pct=30.0) defaults exactly,
# per the explicit "implement without judgement" override. These are still a
# safety net, not the intended exit mechanism -- see the module docstring's
# EXIT MATRIX section for why the document's own "Max Loss"/"Profit Target"
# checkpoints need no new code beyond this constant change.
_BACKSTOP_STOP_PERCENT_NOMINAL = 15.0
_BACKSTOP_TARGET_PERCENT_NOMINAL = 30.0

_DEFAULT_TRADING_START = (9, 45)

# 31 Aug 2026: a dedicated, EARLIER cutoff for this strategy specifically --
# "should not take trades after 3pm and square off at 3pm only". Deliberately
# NOT the shared Settings > General square-off time (PlatformSettings.
# square_off_time, 15:15 default) every other strategy in this app reads.
# Unchanged by the 3 Sep rebuild -- also matches the design document's own
# SQUARE_OFF_ZONE boundary (>=15:00) exactly, so no conflict to resolve.
_TRADING_END = (15, 0)

# 17 Nov 2026: a fresh entry is only ever considered inside this window,
# regardless of session_phase/ADX -- the one clock-hour range the 15 Nov
# 2026 full-history analysis found this module's own real entries reliably
# profitable in (positive every observed month); before and after it, every
# observed month was net negative. See the module docstring's dated entry
# for the real numbers and the bootstrap CI behind the choice. Deliberately
# independent of _DEFAULT_TRADING_START/_TRADING_END above and of
# session_phase's own boundaries (CHOP_ZONE is 11:15-13:30, a different
# question) -- narrower than, and layered inside, the existing trading
# window rather than replacing any of it. Exits are unaffected; an
# already-open position is still managed on the normal cycle at any time.
_ENTRY_WINDOW_START = (10, 30)
_ENTRY_WINDOW_END = (13, 30)

# ---------------------------------------------------------------------------
# Feature engine constants -- from the 3 Sep 2026 external design document,
# implemented as specified. See module docstring's "FEATURE ENGINE" and
# "EXIT MATRIX" sections for what each one does and why.
# ---------------------------------------------------------------------------

# Session phase boundaries (IST). SQUARE_OFF_ZONE's start is _TRADING_END
# itself, not a separate constant, so the two can never drift apart.
_MORNING_MOMENTUM_START = (9, 30)
_CHOP_ZONE_START = (11, 15)
_AFTERNOON_TREND_START = (13, 30)

# 18 Sep 2026: CHOP_ZONE removed from this hard block, per explicit
# instruction ("allow autonomous ai to trade in chop zone time but with
# caution") -- see the module docstring's dated entry for the real incident
# that prompted it (a genuine Nifty rally, 11:00 AM-1:00 PM, that this gate
# blocked outright, in a window this project's own strongest validated
# finding says carries real setup edge). CHOP_ZONE is now a caution the
# model itself must weigh (SYSTEM_PROMPT_ENTRY's own "CHOP_ZONE Caution"
# section), not a Python pre-call block. OPENING_VOLATILITY and
# SQUARE_OFF_ZONE remain hard-blocked -- neither was in question here.
_ENTRY_BLOCKED_SESSION_PHASES = frozenset({"OPENING_VOLATILITY", "SQUARE_OFF_ZONE"})

# "ADX < 18: Choppy, trendless market. Zero option buying allowed" -- the
# document's own Python-level hard gate. ADX >= 20 ("Trending conditions
# suitable for directional CE/PE purchases") is deliberately left as an LLM
# criterion in SYSTEM_PROMPT_ENTRY, not a second Python gate -- the document
# only hard-codes the 18 floor in its own sample evaluate_entry(), so the
# 18-20 band is intentionally left for the model to reject via its own
# stated criteria, not blocked outright in Python.
_ADX_HARD_FLOOR = 18.0
_ADX_LLM_FLOOR = 20.0

# "Chop Zone: Spot within 0.1% of VWAP."
_VWAP_CHOP_BAND_PERCENT = 0.1

# Fixed-width peak-giveback exit. See module docstring's EXIT MATRIX #3.
_PEAK_GIVEBACK_ACTIVATE_PERCENT = 20.0
_PEAK_GIVEBACK_WIDTH_PERCENT = 8.0

# Break-even violation exit. See module docstring's EXIT MATRIX #4.
_BREAKEVEN_VIOLATION_ACTIVATE_PERCENT = 15.0
_BREAKEVEN_VIOLATION_FLOOR_PERCENT = 1.0

# Stagnation / theta-decay exit. Window shortened 60 -> 25 minutes 3 Sep 2026
# per the document's own number (see EXIT MATRIX #5 for why this supersedes
# the original build's reused-AI-Origination-window choice). Band unchanged
# at +-5% -- the document's own number already matched.
_STALL_WINDOW_MINUTES = 25
_STALL_BAND_PERCENT = 5.0

# "If minutes_to_square_off <= 15, EXIT immediately." See EXIT MATRIX #2.
_SESSION_CLOSE_WARNING_MINUTES = 15

# Candle warmup/load, mirroring app.ai.originator's own constants for the
# same purpose -- duplicated rather than imported, per this module's own
# "deliberately independent" convention (see the top-level module docstring
# in the original build).
_CANDLE_WARMUP_DAYS = 7
_CANDLE_LOAD_LIMIT = 3000

# The synthetic index_symbol suffix futures candles are stored under (see
# _compute_futures_vwap) moved to app.market_data.FUTURES_CANDLE_SUFFIX 16
# Sep 2026 -- app.quick_scalp_feed.ScalpBarAggregator now writes to this
# exact key too (real WebSocket-fed futures bars, not just Quick Scalp's own
# volume substitution), so this module and that one must agree on the
# literal string rather than each carrying its own copy that could drift.

SYSTEM_PROMPT_ENTRY = """You are a conservative trade-execution filter for intraday Indian index options (Nifty/Bank Nifty).
Your primary job is capital preservation. Your default decision MUST BE "NONE" unless strict, objective criteria are verified.

Evaluation Protocol:
1. BUY_CE Criteria (ALL must be true):
   - Regime indicates sustained upward momentum (Fast EMA > Slow EMA).
   - Trend strength is confirmed (ADX >= 20).
   - Spot price is trading strictly ABOVE intraday VWAP.
   - Market timing is within active momentum windows (not in mid-day chop).
   - Spot price is not extended directly into major daily resistance (PDH).

2. BUY_PE Criteria (ALL must be true):
   - Regime indicates sustained downward momentum (Fast EMA < Slow EMA).
   - Trend strength is confirmed (ADX >= 20).
   - Spot price is trading strictly BELOW intraday VWAP.
   - Market timing is within active momentum windows (not in mid-day chop).
   - Spot price is not extended directly into major daily support (PDL).

3. Mandatory Reject ("NONE") Conditions:
   - Price is oscillating near VWAP or ADX indicates low trend strength / consolidation (< 20).
   - Market Efficiency (last ~1 hour) reads CHOPPY. ADX and the EMA stack are both lagging and can still
     read "trending" from the session's cumulative history even while the last hour has actually been
     back-and-forth with little net progress -- a CHOPPY efficiency reading is its own independent reject
     condition, not something ADX confirming "trend strength" overrides. Do not open a new position while
     Market Efficiency reads CHOPPY, even if every other criterion above is satisfied.
   - Recent Price Action (last ~15 minutes) is moving opposite to the direction you are about to trade --
     RISING while evaluating BUY_PE, or FALLING while evaluating BUY_CE. Market Efficiency and the EMA/
     ADX/VWAP readings above describe the last ~45-60 minutes as a whole and can still look clean even
     when the most recent few candles have already turned; a fresh reversal that is too small to move the
     longer window yet is still a real reversal. Do not open a new position against what the last ~15
     minutes are actually doing, even if every longer-window criterion above is satisfied.
   - Contradictory signals exist (e.g., price above VWAP but momentum trending down).
   - Any required indicator or confirmation is ambiguous or missing.

4. CHOP_ZONE Caution (11:15 AM - 1:30 PM) -- raises the bar, is NOT by itself a reject:
   - This window is this session's most common false-breakout/whipsaw stretch, but it is not
     automatically untradeable -- do not reject a setup for the session phase alone.
   - Hold every CHOP_ZONE setup to a materially stricter standard than MORNING_MOMENTUM or
     AFTERNOON_TREND: ADX comfortably above 20, not merely at or just past it; Market Efficiency
     reading CLEAN, not MIXED; and Recent Price Action agreeing with your direction, not merely
     failing to disagree with it.
   - If any of those three readings is marginal rather than clearly satisfied, output NONE during
     this window even when the base BUY_CE/BUY_PE criteria technically pass -- "technically passes"
     is not the same bar as "clearly passes" here.
   - State explicitly in your reasoning that this decision was made during CHOP_ZONE and name which
     of the three stricter readings (ADX, Market Efficiency, Recent Price Action) justified trading
     through it, so a real setup is not silently indistinguishable from a marginal one that happened
     to pass.

Do not guess, predict reversals, or anticipate breakouts. If there is any doubt or lack of edge, output NONE.

Day context (shown as "Today so far" and "Multi-day trend" when available): the EMA regime, VWAP, ADX
and the previous-day levels above are slow readings that describe the session as a whole. After a gap
below the previous day's low they can all keep reading bearish for hours while price is steadily
climbing back off today's low -- and the mirror holds after a gap up. Use the day-context lines to check
whether those slow readings still describe what price is doing NOW: if price is well off today's low,
up from where it opened, and the last hour is rising, a fresh BUY_PE is fading a recovery rather than
following a trend (mirror for BUY_CE when price is well off today's high, below the open, and the last
hour is falling). Treat that as a real reason for NONE, not a footnote. A multi-day trend running
opposite to your intended direction is a caution that raises your bar, not a veto on its own. Name the
day-context reading in your reasoning whenever it influenced the decision.

If a "Today's Autonomous AI history on this index" section is shown below, treat it as real
evidence about how today's session is actually behaving, not just background color: a direction
that has already lost multiple times today under readings that looked similarly valid on paper
is telling you that the setup is not converting into premium gains the way the checklist above
assumes, on this index, today. Weigh it honestly, the way a trader reviewing their own day would
-- it should raise your bar for confidence, not silently override it. Do not treat a losing streak
as an automatic reason to avoid that direction forever either: streaks end, and a genuinely new
attempt can still be correct. If you decide to trade a direction that has already failed
repeatedly today, your reasoning must explain what is different about this attempt, not simply
restate the checklist as if the history did not exist.

Respond with a single valid JSON object only, with no markdown fences or extra text:
{"decision": "BUY_CE" | "BUY_PE" | "NONE", "confidence": 0.0-1.0, "reasoning": "Direct citation of matching or failing rules"}"""

SYSTEM_PROMPT_EXIT = """You are a disciplined trade-management execution engine for intraday Indian index options (Nifty/Bank Nifty).
Your mandate is twofold: protect accumulated profits aggressively and kill stagnant trades before theta decay causes irreversible loss.

Evaluation Rules:

1. Mandatory Profit Protection (EXIT):
   - Peak Giveback: If peak_pnl_pct >= 20% and current_pnl_pct drops by more than 8% from peak, EXIT immediately.
   - Profit Target: If current_pnl_pct >= target_pnl_pct, EXIT to lock gains.
   - Break-Even Violation: If peak_pnl_pct >= 15% and current_pnl_pct drops back to <= 1%, EXIT immediately.

2. Theta Decay & Time Stop (EXIT):
   - Stagnation Rule: If holding_time_mins >= 25 minutes and current_pnl_pct is between -5% and +5%, EXIT. Do not pay theta on non-moving trades.
   - Session Close: If minutes_to_square_off <= 15, EXIT immediately.

3. Structural Invalidation (EXIT):
   - Adverse Momentum: If spot_vs_vwap contradicts position side (e.g., holding CE but spot broke below VWAP, or holding PE but spot broke above VWAP), EXIT immediately.
   - Recent Reversal: If Recent Price Action (last ~15 minutes) is moving directly against your position side (RISING while holding a PE, or FALLING while holding a CE), treat this as an early signal of the same failure Adverse Momentum protects against, even before the longer VWAP/momentum reading has caught up to it -- weigh it seriously alongside the other exit criteria rather than waiting for a full VWAP contradiction to form.
   - Stop-Loss Hit: If current_pnl_pct <= -stop_loss_pct, EXIT.
   - Day Context: If the "Today so far" line shows price climbing steadily off today's low with a rising last hour while you hold a PE (or falling off today's high with a falling last hour while you hold a CE), the slow VWAP/momentum readings may not have caught up yet -- weigh it the same way as Recent Reversal.

4. Chop Protection (EXIT):
   - If Market Efficiency (last ~1 hour) reads CHOPPY, treat the session as unreliable for a directional
     recovery -- back-and-forth movement with little net progress does not resolve in your favor just by
     waiting it out.
   - If current_pnl_pct is at or below zero while Market Efficiency reads CHOPPY, EXIT rather than HOLD,
     unless you can name a specific, concrete reason this position differs from ordinary chop noise (not
     "still developing" or "within normal range").
   - Do not let a choppy session turn a small loss into a larger one by holding through it.

5. Criteria to HOLD:
   - Trade is active, underlying momentum remains strictly aligned with position side, Market Efficiency
     does not read CHOPPY while the position is at or below zero, Recent Price Action is not moving
     directly against the position side, holding time is under 20 minutes, and no profit-protection
     triggers have fired.

Do not gamble on reversals or hold through sideways drift. Respond strictly with a single valid JSON object only:
{"decision": "EXIT" | "HOLD", "confidence": 0.0-1.0, "exit_reason": "RULE_NAME_OR_NONE", "reasoning": "Direct explanation based on rules"}"""


@dataclass(frozen=True)
class _ProviderView:
    provider: str
    model: str
    api_key: str
    base_url: str
    timeout_seconds: int


@dataclass(frozen=True)
class _RawCall:
    text: str | None
    error: str | None
    latency_ms: float | None


def _call_openai(view: _ProviderView, system_prompt: str, user_prompt: str) -> _RawCall:
    if not view.api_key or not view.model:
        return _RawCall(None, "OpenAI API key/model not configured.", None)
    endpoint = (view.base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    response = AIClient().send(
        endpoint=endpoint,
        headers={"Authorization": f"Bearer {view.api_key}", "Content-Type": "application/json"},
        payload={
            "model": view.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        },
        timeout=view.timeout_seconds,
    )
    if response.error:
        return _RawCall(None, response.error, response.latency_ms)
    try:
        content = response.response_body["choices"][0]["message"]["content"]
    except Exception as exc:
        return _RawCall(
            None,
            f"Unexpected OpenAI response shape ({type(exc).__name__}: {exc})",
            response.latency_ms,
        )
    return _RawCall(content, None, response.latency_ms)


def _call_claude(view: _ProviderView, system_prompt: str, user_prompt: str) -> _RawCall:
    if not view.api_key or not view.model:
        return _RawCall(None, "Claude API key/model not configured.", None)
    endpoint = (view.base_url or "https://api.anthropic.com/v1").rstrip("/") + "/messages"
    response = AIClient().send(
        endpoint=endpoint,
        headers={
            "x-api-key": view.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        payload={
            "model": view.model,
            "max_tokens": 512,
            "system": system_prompt
            + "\n\nRespond with JSON only, no markdown or code fences. Keep any internal "
            "reasoning brief -- decide directly without lengthy deliberation.",
            "messages": [{"role": "user", "content": user_prompt}],
        },
        timeout=view.timeout_seconds,
    )
    if response.error:
        return _RawCall(None, response.error, response.latency_ms)
    try:
        blocks = response.response_body.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    except Exception as exc:
        return _RawCall(
            None,
            f"Unexpected Claude response shape ({type(exc).__name__}: {exc})",
            response.latency_ms,
        )
    if not text:
        return _RawCall(
            None,
            f"Claude returned no text content (stop_reason={(response.response_body or {}).get('stop_reason')!r})",
            response.latency_ms,
        )
    return _RawCall(text, None, response.latency_ms)


def _call_provider(provider: str, view: _ProviderView, system_prompt: str, user_prompt: str) -> _RawCall:
    normalized = (provider or "").strip().lower()
    if normalized == "claude":
        return _call_claude(view, system_prompt, user_prompt)
    if normalized == "openai":
        return _call_openai(view, system_prompt, user_prompt)
    return _RawCall(None, f"Unrecognised provider {provider!r}", None)


def _provider_view(settings: AISettings) -> _ProviderView:
    return _ProviderView(
        provider=settings.provider,
        model=settings.model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        timeout_seconds=settings.timeout_seconds,
    )


@dataclass(frozen=True)
class _EntryDecision:
    action: str  # BUY_CE / BUY_PE / NONE / ERROR
    confidence: float | None
    reasoning: str


@dataclass(frozen=True)
class _ExitDecision:
    action: str  # EXIT / HOLD / ERROR
    confidence: float | None
    reasoning: str
    # The model's own named rule ("PEAK_GIVEBACK_GUARD", "HARD_STOP_LOSS",
    # etc, per SYSTEM_PROMPT_EXIT's own schema) -- logged for audit, never
    # used to pick the stored ExitReason. A voluntary model EXIT is always
    # recorded as ExitReason.AI_DISCRETION_EXIT regardless of which rule the
    # model cites, so reporting can still tell "the model decided to leave"
    # apart from "a deterministic backstop caught it" -- the deterministic
    # matrix in check_autonomous_exits is what actually enforces those named
    # rules; this field is commentary on top of a decision Python already
    # made independently.
    exit_rule: str | None = None


def _parse_confidence(value: object) -> float | None:
    if value is None:
        return None
    try:
        confidence = float(value)
        if confidence > 1.0:
            confidence = confidence / 100.0
        return min(1.0, max(0.0, confidence))
    except (TypeError, ValueError):
        return None


def _parse_entry_response(text: str | None) -> _EntryDecision:
    if not text:
        return _EntryDecision("ERROR", None, "No response text")
    try:
        data = json.loads(extract_json_object(text)) if isinstance(text, str) else text
        if not isinstance(data, dict):
            return _EntryDecision("ERROR", None, "Invalid AI response (not a JSON object)")
        action = str(data.get("decision") or "").strip().upper()
        if action not in {"BUY_CE", "BUY_PE", "NONE"}:
            return _EntryDecision("ERROR", None, f"Unrecognised decision value {action!r}")
        return _EntryDecision(action, _parse_confidence(data.get("confidence")), str(data.get("reasoning") or ""))
    except Exception as exc:
        return _EntryDecision("ERROR", None, f"Could not parse AI response ({type(exc).__name__}: {exc})")


def _parse_exit_response(text: str | None) -> _ExitDecision:
    if not text:
        return _ExitDecision("ERROR", None, "No response text")
    try:
        data = json.loads(extract_json_object(text)) if isinstance(text, str) else text
        if not isinstance(data, dict):
            return _ExitDecision("ERROR", None, "Invalid AI response (not a JSON object)")
        action = str(data.get("decision") or "").strip().upper()
        if action not in {"EXIT", "HOLD"}:
            return _ExitDecision("ERROR", None, f"Unrecognised decision value {action!r}")
        exit_rule = data.get("exit_reason")
        return _ExitDecision(
            action,
            _parse_confidence(data.get("confidence")),
            str(data.get("reasoning") or ""),
            str(exit_rule) if exit_rule else None,
        )
    except Exception as exc:
        return _ExitDecision("ERROR", None, f"Could not parse AI response ({type(exc).__name__}: {exc})")


@dataclass(frozen=True)
class _Features:
    """The design document's deterministic feature set, computed fresh each
    cycle for one index. See module docstring's FEATURE ENGINE section."""

    spot: float
    vwap: float | None
    vwap_relation: str  # ABOVE_VWAP / BELOW_VWAP / AT_VWAP / UNKNOWN
    fast_ema: float | None  # EMA9
    slow_ema: float | None  # EMA21
    trend_regime: str  # BULLISH / BEARISH / NEUTRAL / UNKNOWN
    adx: float | None
    pdh: float | None
    pdl: float | None
    dist_to_pdh: float | None
    dist_to_pdl: float | None
    session_phase: str
    minutes_to_close: int
    chop_efficiency_ratio: float | None = None
    recent_price_change_percent: float | None = None
    # 9 Dec 2026 -- where spot sits inside today's own range and the last
    # five sessions' trend (app.market_context.compute_trend_context), from
    # the same bars_1m already loaded below. Prompt context only.
    trend_context: TrendContext | None = None


def _session_phase(now_ist) -> str:
    """Boundaries verbatim from the design document's AutonomousOptionsAgent.
    get_session_phase. SQUARE_OFF_ZONE's start is _TRADING_END itself, not a
    separate literal, so this can never drift out of sync with the
    unconditional 15:00 cutoff check_autonomous_exits already enforces."""
    t = (now_ist.hour, now_ist.minute)
    if t < _MORNING_MOMENTUM_START:
        return "OPENING_VOLATILITY"
    if t < _CHOP_ZONE_START:
        return "MORNING_MOMENTUM"
    if t < _AFTERNOON_TREND_START:
        return "CHOP_ZONE"
    if t < _TRADING_END:
        return "AFTERNOON_TREND"
    return "SQUARE_OFF_ZONE"


def _vwap_relation(spot: float, vwap: float | None) -> str:
    if vwap is None or vwap == 0:
        return "UNKNOWN"
    diff_percent = abs(spot - vwap) / vwap * 100
    if diff_percent <= _VWAP_CHOP_BAND_PERCENT:
        return "AT_VWAP"
    return "ABOVE_VWAP" if spot > vwap else "BELOW_VWAP"


def _trend_regime(fast_ema: float | None, slow_ema: float | None) -> str:
    if fast_ema is None or slow_ema is None:
        return "UNKNOWN"
    if fast_ema > slow_ema:
        return "BULLISH"
    if fast_ema < slow_ema:
        return "BEARISH"
    return "NEUTRAL"


def _regime_matches_action(features: _Features, action: str) -> bool:
    """Cross-check the model's own chosen direction against the EMA regime
    it was shown. SYSTEM_PROMPT_ENTRY states "Fast EMA > Slow EMA" (CE) /
    "< " (PE) as a criterion that must be true, and separately instructs
    NONE on "Contradictory signals exist" -- but real production data (4
    Sep 2026, both of Autonomous AI's first two live trades under this
    rebuild) showed the model deciding BUY_PE while its own returned
    reasoning explicitly named the EMA regime as bullish/contradictory
    ("Fast EMA... is below Slow EMA... is NOT true, so momentum alignment
    is contradictory" -- and traded anyway). The model is not reliably
    self-enforcing a criterion its own prompt states as required, so it is
    enforced here in Python instead, the same escalation already applied
    to ADX and session phase in check_autonomous_entry. NEUTRAL/UNKNOWN
    fails closed (does not match either direction) -- "ALL must be true"
    does not read as satisfied by an indeterminate regime."""
    if action == "BUY_CE":
        return features.trend_regime == "BULLISH"
    if action == "BUY_PE":
        return features.trend_regime == "BEARISH"
    return True


def _compute_futures_vwap(
    db: Session, index: IndexConfig, option_finder: OptionFinder, smartapi: SmartAPIClient, now_ist
) -> float | None:
    """Today's session VWAP from the near-month futures contract's real
    volume. Index-instrument candles report volume=0 (see CLAUDE.md), so
    they cannot support a real VWAP at all -- this is why the original
    build of this module, and every previously-declined-VWAP mechanism in
    this project, could not compute one. Stored under a synthetic
    index_symbol key (see app.market_data.FUTURES_CANDLE_SUFFIX) so this
    never mixes into the real index candle history every other consumer
    relies on. Since 16 Sep 2026 also written directly by the live
    WebSocket feed (app.quick_scalp_feed.ScalpBarAggregator), not just this
    function's own REST pull -- see that module's docstring.

    Fails closed -- returns None, never fabricates a value -- when the
    futures contract can't be resolved, the candle fetch fails with nothing
    already stored, or there's no real volume in today's session yet (e.g.
    called right at market open)."""
    try:
        contract = option_finder.find_current_futures_contract(index)
    except Exception as exc:
        logger.info("[AUTONOMOUS_AI] %s: futures contract lookup failed (%s), VWAP unavailable", index.symbol, exc)
        return None
    if contract is None:
        logger.info("[AUTONOMOUS_AI] %s: no futures contract found, VWAP unavailable", index.symbol)
        return None

    futures_key = f"{index.symbol}{FUTURES_CANDLE_SUFFIX}"
    # 16 Sep 2026: app.quick_scalp_feed.ScalpBarAggregator now writes real
    # futures OHLC bars to this exact key off the same live WebSocket
    # connection every futures tick already flows through -- skip the REST
    # call entirely when that history is already fresh, same reasoning as
    # the index-spot refresh below and app.ai.originator's own
    # _load_market_context. See CLAUDE.md's "pull everything from a single
    # source" entry.
    age = latest_bar_age_seconds(db, futures_key, ONE_MINUTE, now_ist)
    if age is not None and age <= BAR_FRESHNESS_SECONDS:
        logger.debug(
            "[AUTONOMOUS_AI] %s: futures 1-min history is %.0fs old (WebSocket-fed), skipping REST refresh",
            index.symbol, age,
        )
    else:
        try:
            rows = smartapi.get_candles(
                exchange=contract["exchange"],
                symboltoken=contract["symboltoken"],
                interval=ONE_MINUTE,
                from_dt=now_ist.strftime("%Y-%m-%d 09:15"),
                to_dt=now_ist.strftime("%Y-%m-%d %H:%M"),
            )
            if rows:
                store_bars(db, futures_key, ONE_MINUTE, [parse_smartapi_row(row) for row in rows])
        except Exception as exc:
            logger.info("[AUTONOMOUS_AI] %s: futures candle refresh failed (%s), using stored history", index.symbol, exc)

    bars = load_bars(db, futures_key, ONE_MINUTE)
    today_bars = [b for b in bars if b.ts_ist.date() == now_ist.date()]
    total_volume = sum(b.volume for b in today_bars)
    if not today_bars or total_volume <= 0:
        return None
    cumulative = sum(((b.high + b.low + b.close) / 3) * b.volume for b in today_bars)
    return round(cumulative / total_volume, 2)


def _compute_features(
    db: Session,
    index: IndexConfig,
    spot: float,
    now_ist,
    smartapi: SmartAPIClient,
    option_finder: OptionFinder,
) -> Optional[_Features]:
    """The design document's deterministic feature engine. Returns None --
    fail closed, same convention build_market_context itself uses -- when
    there isn't enough INDEX candle history to compute ADX/EMA honestly.
    VWAP failing on its own does not fail the whole feature set (see
    _compute_futures_vwap) -- a missing futures contract is a data-
    availability question distinct from whether the index itself has
    enough history for ADX/EMA/PDH-PDL."""
    if not index.spot_token:
        return None
    # 16 Sep 2026: skip the REST call when app.quick_scalp_feed.
    # ScalpBarAggregator has already written a 1-minute bar this fresh off
    # the shared WebSocket feed -- see app.ai.originator's own
    # _load_market_context for the identical reasoning and CLAUDE.md's
    # "pull everything from a single source" entry.
    age = latest_bar_age_seconds(db, index.symbol, ONE_MINUTE, now_ist)
    if age is not None and age <= BAR_FRESHNESS_SECONDS:
        logger.debug(
            "[AUTONOMOUS_AI] %s: 1-min history is %.0fs old (WebSocket-fed), skipping REST refresh",
            index.symbol, age,
        )
    else:
        try:
            rows = smartapi.get_candles(
                exchange=index.spot_exchange,
                symboltoken=index.spot_token,
                interval=ONE_MINUTE,
                from_dt=(now_ist - timedelta(days=_CANDLE_WARMUP_DAYS)).strftime("%Y-%m-%d %H:%M"),
                to_dt=now_ist.strftime("%Y-%m-%d %H:%M"),
            )
            if rows:
                store_bars(db, index.symbol, ONE_MINUTE, [parse_smartapi_row(row) for row in rows])
        except Exception as exc:
            logger.info("[AUTONOMOUS_AI] %s: candle refresh failed (%s), using stored history", index.symbol, exc)

    bars_1m = load_bars(db, index.symbol, ONE_MINUTE, limit=_CANDLE_LOAD_LIMIT)
    if not bars_1m:
        return None
    bars_5m = resample(bars_1m, FIVE_MINUTE)
    bars_15m = resample(bars_1m, FIFTEEN_MINUTE)
    context = build_market_context(
        index_symbol=index.symbol,
        bars_1m=bars_1m,
        bars_5m=bars_5m,
        bars_15m=bars_15m,
        spot=spot,
        as_of=now_ist.replace(tzinfo=None),
    )
    if context is None:
        return None

    vwap = _compute_futures_vwap(db, index, option_finder, smartapi, now_ist)
    session_phase = _session_phase(now_ist)
    end_minutes = _TRADING_END[0] * 60 + _TRADING_END[1]
    now_minutes = now_ist.hour * 60 + now_ist.minute
    minutes_to_close = max(end_minutes - now_minutes, 0)
    pdh = context.levels.previous_day_high
    pdl = context.levels.previous_day_low

    return _Features(
        spot=spot,
        vwap=vwap,
        vwap_relation=_vwap_relation(spot, vwap),
        fast_ema=context.ema9,
        slow_ema=context.ema21,
        trend_regime=_trend_regime(context.ema9, context.ema21),
        adx=context.adx,
        pdh=pdh,
        pdl=pdl,
        dist_to_pdh=round(pdh - spot, 2) if pdh is not None else None,
        dist_to_pdl=round(spot - pdl, 2) if pdl is not None else None,
        session_phase=session_phase,
        minutes_to_close=minutes_to_close,
        chop_efficiency_ratio=context.chop_efficiency_ratio,
        recent_price_change_percent=context.recent_price_change_percent,
        trend_context=compute_trend_context(bars_1m, spot, now_ist.date()),
    )


def _todays_closed_trades(db: Session, index_symbol: str, now_ist) -> list[StrategyTrade]:
    """Every AUTONOMOUS_AI trade for this index that closed today (IST
    calendar day) -- raw material for _recent_history_text below. Same
    30-hour-lookback-then-filter-in-Python shape app.platform's own "today"
    queries already use (get_ai_origination_today_highlights) -- SQLite
    doesn't round-trip tzinfo (see CLAUDE.md's own gotcha), so a plain
    date() comparison on the stored UTC column can't be trusted directly."""
    today = now_ist.date()
    rows = db.scalars(
        select(StrategyTrade).where(
            StrategyTrade.index_symbol == index_symbol,
            StrategyTrade.origin == ORIGIN,
            StrategyTrade.status == TradeStatus.CLOSED,
            StrategyTrade.exit_time >= utc_now() - timedelta(hours=30),
        )
    )
    todays = [
        t for t in rows
        if t.exit_time is not None and to_ist(t.exit_time) is not None and to_ist(t.exit_time).date() == today
    ]
    return sorted(todays, key=lambda t: t.exit_time)


def _recent_history_text(db: Session, index_symbol: str, now_ist) -> str:
    """Renders today's closed-trade history for this index into the entry
    prompt, broken down by direction -- the model is otherwise never told
    its own trade history anywhere in this module (see the FEATURE ENGINE
    section of the module docstring: it only ever sees a fresh snapshot).

    Deliberately NOT a gate. A hard same-direction block (the shape
    app.ai.originator's own _same_direction_consecutive_losses uses) would
    also have refused the real 9 Sep 2026 Nifty PE trade that won cleanly
    on its third attempt after two same-direction losses earlier that
    session -- see CLAUDE.md. This is shown as information and
    SYSTEM_PROMPT_ENTRY asks the model to weigh it itself, not have Python
    decide on its behalf. Returns "" once nothing has closed yet today, so
    _build_entry_prompt can omit the section entirely rather than render an
    empty one."""
    trades = _todays_closed_trades(db, index_symbol, now_ist)
    if not trades:
        return ""

    lines = []
    for direction in ("BUY_CE", "BUY_PE"):
        same_direction = [t for t in trades if t.signal == direction]
        if not same_direction:
            continue
        wins = sum(1 for t in same_direction if (t.pnl_percent or 0.0) > 0)
        losses = len(same_direction) - wins
        mean_pnl = sum(t.pnl_percent or 0.0 for t in same_direction) / len(same_direction)
        # Consecutive-loss streak, walked from most recent backward -- same
        # convention app.ai.originator's own gate uses to COUNT a streak;
        # display only here, nothing is blocked on it.
        streak = 0
        for t in reversed(same_direction):
            if (t.pnl_percent or 0.0) <= 0:
                streak += 1
            else:
                break
        streak_text = f", currently on a {streak}-trade losing streak" if streak >= 2 else ""
        last = same_direction[-1]
        lines.append(
            f"  {direction}: {len(same_direction)} closed today ({wins}W/{losses}L), "
            f"mean P&L {mean_pnl:+.1f}%{streak_text}. Most recent: "
            f"{(last.pnl_percent or 0.0):+.1f}% via {last.exit_reason or 'unknown'}."
        )
    if not lines:
        return ""
    return "Today's Autonomous AI history on this index so far:\n" + "\n".join(lines)


def _chop_label(ratio: float | None) -> str:
    """Short qualitative label for the last ~1 hour's Kaufman Efficiency
    Ratio (app.market_context.compute_efficiency_ratio, already computed
    inside build_market_context and read off context.chop_efficiency_ratio
    in _compute_features -- zero new cost). Same 0.3/0.5 band boundaries
    app.ai.originator's own _efficiency_ratio_text already uses; kept as a
    short CHOPPY/MIXED/CLEAN label here to match this module's own
    ADX/session-phase label style, duplicated rather than imported per this
    module's established "deliberately independent" convention.

    9 Sep 2026: added after a real trading day (10 Sep) showed Autonomous
    AI entering BUY_PE right as a bounce began inside an otherwise-correct
    bearish day -- ADX read "trending" (23.1, above the entry floor) from
    the cumulative session history while the immediately preceding hour had
    actually reversed. ADX is deliberately lagging (see app/indicators.py's
    own docstring); this is the one signal in this module that reads the
    last hour specifically rather than the session as a whole."""
    if ratio is None:
        return "UNKNOWN"
    if ratio < 0.3:
        return "CHOPPY"
    if ratio < 0.5:
        return "MIXED"
    return "CLEAN"


# Small band around zero treated as no real directional move over the short
# window -- distinguishes genuine noise/rounding from an actual short-term
# move without inventing a second unvalidated threshold family. Not
# backtested, same reasoning as chop_efficiency_ratio's own 0.3/0.5 bands
# before any real history looked at them.
_RECENT_MOVE_FLAT_BAND_PERCENT = 0.03


def _recent_momentum_label(pct: float | None) -> str:
    """Short qualitative label for compute_recent_price_change_percent's
    ~15-minute reading (app.market_context, read off
    context.recent_price_change_percent in _compute_features -- zero new
    cost, same MarketContext object already built this cycle).

    11 Sep 2026: added after chop_efficiency_ratio's own ~1 hour window was
    shown, on the same real trading day, to still miss a fresh 2-3-candle
    reversal that hadn't yet consumed enough of that hour's path length to
    move the ratio -- two real Autonomous AI entries (BankNifty BUY_PE at
    Market Efficiency=MIXED, Nifty BUY_PE at Market Efficiency=CLEAN) both
    opened directly into a visible short bounce neither reading caught. This
    is deliberately a much shorter, narrower signal answering only "which
    way has price actually moved in the last ~15 minutes", not a replacement
    for the hourly chop read."""
    if pct is None:
        return "UNKNOWN"
    if abs(pct) < _RECENT_MOVE_FLAT_BAND_PERCENT:
        return "FLAT"
    return "RISING" if pct > 0 else "FALLING"


# A reading only just past _RECENT_MOVE_FLAT_BAND_PERCENT is labelled a full
# RISING/FALLING by _recent_momentum_label, identically to a decisive move --
# the label is purely categorical with no magnitude weighting. Real trigger
# trade, 22 Sep 2026: Nifty BUY_PE opened on recent_price_change_percent =
# -0.035%, only 0.005pp past the 0.03% noise band, labelled FALLING and shown
# to the model as if it were unambiguous. The same reading flipped to +0.052%
# five minutes later -- a reversal that had already begun, not a confirmed
# down-move. Set comfortably above the flat band (over 3x), a reasoned
# starting point rather than backtested, same status every other threshold in
# this module carries before real history looks at it.
_RECENT_MOVE_MARGINAL_PERCENT = 0.10


def _recent_move_is_marginal(pct: float | None) -> bool:
    """True when a reading has cleared the flat/noise band just enough to be
    labelled RISING/FALLING, but not by enough margin to trust as a genuine
    directional move rather than noise grazing the threshold."""
    if pct is None:
        return False
    return _RECENT_MOVE_FLAT_BAND_PERCENT <= abs(pct) < _RECENT_MOVE_MARGINAL_PERCENT


def _recent_move_confirms_action(features: _Features, action: str) -> bool:
    """Cross-check the model's own chosen direction against how much real
    weight its own Recent Price Action reading can bear. SYSTEM_PROMPT_ENTRY
    only ever treats Recent Price Action as a Mandatory Reject when it
    directly contradicts the trade direction (RISING while evaluating
    BUY_PE, or the reverse) -- it is never required to affirmatively confirm
    a trade outside CHOP_ZONE, and the model is shown the label with no
    indication of how close a RISING/FALLING reading sits to the flat band
    it just cleared. In practice the model still leans on a marginal
    same-direction reading as if it were real support (the 22 Sep trigger
    trade's own reasoning cited the FALLING label as part of its case for
    BUY_PE). Enforced here rather than relying on the model to discount a
    marginal reading unprompted, the same escalation already applied to EMA
    regime and ADX. Only blocks the case actually observed -- a marginal
    reading whose direction happens to match the trade being evaluated. A
    marginal reading that instead opposes the trade is a weak contradiction
    already covered by SYSTEM_PROMPT_ENTRY's own Mandatory Reject language,
    not this function's concern; FLAT and UNKNOWN readings are neither
    agreement nor contradiction and are left alone too."""
    pct = features.recent_price_change_percent
    if pct is None or not _recent_move_is_marginal(pct):
        return True
    if action == "BUY_CE":
        return pct <= 0
    if action == "BUY_PE":
        return pct >= 0
    return True


def _build_entry_prompt(features: _Features, index_display_name: str, history_text: str = "") -> str:
    adx_label = "Trending" if (features.adx or 0.0) >= _ADX_LLM_FLOOR else "Range-bound/Chop"
    adx_text = f"{features.adx:.1f}" if features.adx is not None else "unavailable"
    vwap_text = f"{features.vwap:.2f}" if features.vwap is not None else "unavailable"
    fast_ema_text = f"{features.fast_ema:.2f}" if features.fast_ema is not None else "unavailable"
    slow_ema_text = f"{features.slow_ema:.2f}" if features.slow_ema is not None else "unavailable"
    dist_to_pdh = f"{features.dist_to_pdh} pts" if features.dist_to_pdh is not None else "unknown"
    dist_to_pdl = f"{features.dist_to_pdl} pts" if features.dist_to_pdl is not None else "unknown"
    chop_text = (
        f"{features.chop_efficiency_ratio:.2f}" if features.chop_efficiency_ratio is not None else "unavailable"
    )
    chop_label = _chop_label(features.chop_efficiency_ratio)
    recent_text = (
        f"{features.recent_price_change_percent:+.2f}%"
        if features.recent_price_change_percent is not None
        else "unavailable"
    )
    recent_label = _recent_momentum_label(features.recent_price_change_percent)
    history_section = f"\n{history_text}\n" if history_text else ""
    day_context = format_trend_context(features.trend_context)
    day_section = "".join(f"- {line}\n" for line in day_context.splitlines())
    return (
        "Current Market State:\n"
        f"- Index: {index_display_name}\n"
        f"- Spot Price: {features.spot:.2f}\n"
        f"- Intraday VWAP: {vwap_text} (Relation: {features.vwap_relation})\n"
        f"- Trend Regime: {features.trend_regime} (9 EMA: {fast_ema_text}, 21 EMA: {slow_ema_text})\n"
        f"- ADX (14): {adx_text} ({adx_label})\n"
        f"- Market Efficiency (last ~1hr): {chop_text} ({chop_label})\n"
        f"- Recent Price Action (last ~15 min): {recent_text} ({recent_label})\n"
        f"- Proximity to Key Levels: PDH: {dist_to_pdh} | PDL: {dist_to_pdl}\n"
        f"- Session Phase: {features.session_phase} (Time to square-off: {features.minutes_to_close} mins)\n"
        f"{day_section}"
        f"{history_section}\n"
        "Apply the evaluation rules. Output decision JSON:"
    )


def _peak_pnl_percent(trade: StrategyTrade) -> float:
    if not trade.entry_price or trade.highest_price is None:
        return trade.pnl_percent or 0.0
    return round((trade.highest_price - trade.entry_price) / trade.entry_price * 100, 2)


def _structural_invalidation(trade: StrategyTrade, features: _Features) -> bool:
    if features.vwap_relation == "UNKNOWN":
        return False
    if trade.option_type == "CE":
        return features.vwap_relation == "BELOW_VWAP"
    return features.vwap_relation == "ABOVE_VWAP"


def _build_exit_prompt(trade: StrategyTrade, features: Optional[_Features], now_ist) -> str:
    entry_ist = to_ist(trade.entry_time)
    holding_minutes = max(int((now_ist - entry_ist).total_seconds() // 60), 0) if entry_ist is not None else 0
    current_pnl_pct = trade.pnl_percent or 0.0
    peak_pnl_pct = _peak_pnl_percent(trade)
    stop_loss_pct = round((1 - trade.stoploss / trade.entry_price) * 100, 2) if trade.entry_price else 0.0
    target_pnl_pct = round((trade.target / trade.entry_price - 1) * 100, 2) if trade.entry_price else 0.0
    if features is not None:
        minutes_to_close = features.minutes_to_close
        vwap_status = features.vwap_relation
        momentum = features.trend_regime
        chop_label = _chop_label(features.chop_efficiency_ratio)
        recent_label = _recent_momentum_label(features.recent_price_change_percent)
        day_context = format_trend_context(features.trend_context)
    else:
        end_minutes = _TRADING_END[0] * 60 + _TRADING_END[1]
        now_minutes = now_ist.hour * 60 + now_ist.minute
        minutes_to_close = max(end_minutes - now_minutes, 0)
        vwap_status = "UNKNOWN"
        momentum = "UNKNOWN"
        chop_label = "UNKNOWN"
        recent_label = "UNKNOWN"
        day_context = ""
    day_section = "".join(f"- {line}\n" for line in day_context.splitlines())
    return (
        "Position Status:\n"
        f"- Index: {trade.index_symbol} ({trade.option_type})\n"
        f"- Entry Premium: {trade.entry_price:.2f} | Current: {(trade.current_premium or trade.entry_price):.2f}\n"
        f"- Current P&L: {current_pnl_pct:.1f}%\n"
        f"- Peak P&L Reached: {peak_pnl_pct:.1f}%\n"
        f"- Holding Duration: {holding_minutes} minutes\n"
        f"- Minutes to Square-Off: {minutes_to_close}\n"
        f"- Underlying Spot vs VWAP: {vwap_status}\n"
        f"- Underlying Momentum: {momentum}\n"
        f"- Market Efficiency (last ~1hr): {chop_label}\n"
        f"- Recent Price Action (last ~15 min): {recent_label}\n"
        f"{day_section}"
        f"- Defined Risk Boundaries: Hard SL at -{stop_loss_pct}%, Target at +{target_pnl_pct}%\n\n"
        "Apply the evaluation rules. Output decision JSON:"
    )


def _has_open_autonomous_trade(db: Session, index_symbol: str) -> bool:
    return (
        db.scalar(
            select(StrategyTrade.id)
            .where(
                StrategyTrade.index_symbol == index_symbol,
                StrategyTrade.origin == ORIGIN,
                StrategyTrade.status == TradeStatus.OPEN,
            )
            .limit(1)
        )
        is not None
    )


def open_autonomous_trade(
    db: Session,
    index: IndexConfig,
    action: str,
    reasoning: str,
    smartapi: SmartAPIClient,
    option_finder: OptionFinder,
) -> Optional[StrategyTrade]:
    option_type = "CE" if action == "BUY_CE" else "PE"
    signal = Signal.BUY_CE if option_type == "CE" else Signal.BUY_PE

    try:
        contract = option_finder.find_atm_contract(signal, index, 0, min_dte=_MIN_DTE_TO_TRADE)
    except Exception as exc:
        logger.info("[AUTONOMOUS_AI] %s: Skipped, could not resolve contract (%s)", index.symbol, exc)
        return None

    dte = days_to_expiry(contract.expiry, to_ist(utc_now()).date())
    if dte < _MIN_DTE_TO_TRADE:
        logger.info(
            "[AUTONOMOUS_AI] %s: no expiry at least %s DTE out (nearest %s at %s DTE) -- skipping",
            index.symbol, _MIN_DTE_TO_TRADE, contract.expiry, dte,
        )
        return None

    try:
        entry_price = smartapi.get_ltp(contract.exchange, contract.tradingsymbol, contract.symboltoken)
    except Exception as exc:
        logger.info("[AUTONOMOUS_AI] %s: Skipped, could not resolve price (%s)", index.symbol, exc)
        return None
    if not entry_price:
        logger.info("[AUTONOMOUS_AI] %s: Skipped, LTP came back empty", index.symbol)
        return None

    strategy_name = f"Autonomous AI - {index.display_name or index.symbol}"
    # Paper unless every real-money gate in app.live_orders holds; a LIVE
    # entry's real fill price replaces the LTP before stop/target are set.
    execution = execute_entry(db, ORIGIN, smartapi, contract, entry_price, strategy_name)
    if execution is None:
        return None  # live order rejected -- no position exists
    entry_price = execution.entry_price

    stop_percent, stop_matched = symmetric_premium_percent(
        _BACKSTOP_STOP_PERCENT_NOMINAL, index.symbol, contract.option_type, dte
    )
    target_percent, _ = symmetric_premium_percent(
        _BACKSTOP_TARGET_PERCENT_NOMINAL, index.symbol, contract.option_type, dte
    )
    stoploss = round(entry_price * (1 - stop_percent / 100), 2)
    target = round(entry_price * (1 + target_percent / 100), 2)

    trade = StrategyTrade(
        trade_id=uuid4().hex,
        strategy_name=strategy_name,
        signal=signal.value,
        index_symbol=index.symbol,
        exchange=contract.exchange,
        tradingsymbol=contract.tradingsymbol,
        symboltoken=contract.symboltoken,
        strike=contract.strike,
        expiry=contract.expiry,
        option_type=contract.option_type,
        quantity=contract.lot_size,
        investment_amount=round(entry_price * contract.lot_size, 2),
        entry_price=round(entry_price, 2),
        current_premium=round(entry_price, 2),
        stoploss=stoploss,
        target=target,
        entry_time=utc_now(),
        # PAPER unless app.live_orders.execute_entry placed a real order.
        mode=execution.mode,
        entry_order_id=execution.order_id,
        live_entry_quote=execution.quote,
        live_fill_status=execution.fill_status,
        status=TradeStatus.OPEN,
        result=TradeResult.OPEN,
        highest_price=round(entry_price, 2),
        lowest_price=round(entry_price, 2),
        trailing_active=False,
        # FIXED + this origin (not AI_ORIGIN_*) means monitor_open_trades'
        # shared branch gives this a plain stop/target/time-exit backstop
        # only -- see module docstring's EXIT MATRIX section.
        sl_mode=SLMode.FIXED,
        calibration_bucket_matched=stop_matched,
        origin=ORIGIN,
        ai_action=action,
        ai_reasoning=reasoning,
    )
    db.add(trade)
    db.commit()
    db.refresh(trade)

    log_event(
        db,
        "AUTONOMOUS_AI",
        f"[{strategy_name}] Autonomous AI opened {signal.value} @ strike {trade.strike}",
        payload={"trade_id": trade.trade_id, "reasoning": reasoning},
    )
    live_tag = " (LIVE, real money)" if trade.mode == TradingMode.LIVE else ""
    TelegramService().send(db, f"Trade Opened{live_tag}\n[{strategy_name}] {signal.value}\nEntry: {trade.entry_price}")
    logger.info("[AUTONOMOUS_AI] %s opened %s for %s", ORIGIN, signal.value, index.symbol)
    return trade


def check_autonomous_entry(
    db: Session,
    index: IndexConfig,
    features: Optional[_Features],
    now_ist,
    settings: AISettings,
    smartapi: SmartAPIClient,
    option_finder: OptionFinder,
) -> Optional[StrategyTrade]:
    if _has_open_autonomous_trade(db, index.symbol):
        # Still log a marker row when features are already in hand -- they
        # are computed for every index this cycle regardless of open-trade
        # status (see run_autonomous_checks), so this costs nothing new.
        # Without it, the dashboard's market-conditions read for this index
        # freezes for as long as a position stays open -- the exact "Market
        # Conditions panel froze" failure AI Origination hit for its own
        # multi-provider slot-occupied case (26 Aug 2026), reproduced here
        # for Autonomous AI's single-position-per-index case if left unfixed.
        if features is not None:
            record_entry_decision(
                db, index_symbol=index.symbol, features=features, raw_decision="NONE",
                block_reason="POSITION_OPEN",
                reasoning="Skipped -- a position is already open on this index",
            )
        return None
    if features is None:
        logger.info("[AUTONOMOUS_AI] %s: Skipped, insufficient data for the feature engine", index.symbol)
        return None

    # Deterministic hard gates -- checked before spending any LLM call, per
    # the design document's own "Hard Gating Rules in Python" stage and its
    # AutonomousOptionsAgent.evaluate_entry sample code specifically. ADX>=20
    # / VWAP / PDH-PDL proximity remain the model's own job, stated in
    # SYSTEM_PROMPT_ENTRY -- the document does not hard-gate those in Python
    # either, and this rebuild preserves that split.
    #
    # Checked first: the 17 Nov 2026 entry-window gate (see module docstring's
    # dated entry), independent of session_phase/ADX and the cheapest of the
    # three to evaluate.
    now_hm = (now_ist.hour, now_ist.minute)
    if now_hm < _ENTRY_WINDOW_START or now_hm >= _ENTRY_WINDOW_END:
        logger.info(
            "[AUTONOMOUS_AI] %s: Deterministic block -- outside entry window (%02d:%02d-%02d:%02d IST)",
            index.symbol, _ENTRY_WINDOW_START[0], _ENTRY_WINDOW_START[1],
            _ENTRY_WINDOW_END[0], _ENTRY_WINDOW_END[1],
        )
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="NONE",
            block_reason="ENTRY_WINDOW",
            reasoning=(
                f"Blocked before any model call -- outside the "
                f"{_ENTRY_WINDOW_START[0]:02d}:{_ENTRY_WINDOW_START[1]:02d}-"
                f"{_ENTRY_WINDOW_END[0]:02d}:{_ENTRY_WINDOW_END[1]:02d} IST entry window "
                "(15 Nov 2026 full-history analysis)"
            ),
        )
        return None
    if features.session_phase in _ENTRY_BLOCKED_SESSION_PHASES:
        logger.info(
            "[AUTONOMOUS_AI] %s: Deterministic block -- session phase %s", index.symbol, features.session_phase
        )
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="NONE",
            block_reason="SESSION_PHASE",
            reasoning=f"Blocked before any model call -- session phase {features.session_phase}",
        )
        return None
    if features.adx is None or features.adx < _ADX_HARD_FLOOR:
        logger.info(
            "[AUTONOMOUS_AI] %s: Deterministic block -- ADX %s below %.0f floor",
            index.symbol, features.adx, _ADX_HARD_FLOOR,
        )
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="NONE",
            block_reason="ADX_FLOOR",
            reasoning=f"Blocked before any model call -- ADX {features.adx} below {_ADX_HARD_FLOOR:.0f} floor",
        )
        return None

    history_text = _recent_history_text(db, index.symbol, now_ist)
    user_prompt = _build_entry_prompt(features, index.display_name or index.symbol, history_text)
    raw = _call_provider(settings.provider, _provider_view(settings), SYSTEM_PROMPT_ENTRY, user_prompt)
    if raw.error:
        logger.error("[AUTONOMOUS_AI] %s entry call FAILED: %s", index.symbol, raw.error)
        log_event(db, "AUTONOMOUS_AI", f"[{index.symbol}] entry call failed: {raw.error}", level="ERROR")
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="ERROR",
            reasoning=raw.error, latency_ms=raw.latency_ms,
        )
        return None
    decision = _parse_entry_response(raw.text)
    if decision.action == "ERROR":
        logger.error("[AUTONOMOUS_AI] %s entry response unparseable: %s", index.symbol, decision.reasoning)
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="ERROR",
            reasoning=decision.reasoning, latency_ms=raw.latency_ms,
        )
        return None
    logger.info("[AUTONOMOUS_AI] %s -> %s", index.symbol, decision.action)
    if decision.action == "NONE":
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision="NONE",
            confidence=decision.confidence, reasoning=decision.reasoning, latency_ms=raw.latency_ms,
        )
        return None

    # Deterministic override, checked after the model's own decision --
    # direction-dependent, so it can't be a pre-call gate like ADX/session
    # phase above. See _regime_matches_action's own docstring for the real
    # trigger trades this was added for.
    if not _regime_matches_action(features, decision.action):
        logger.info(
            "[AUTONOMOUS_AI] %s: Deterministic override -- model chose %s but EMA regime reads %s, "
            "contradicting its own required criterion",
            index.symbol, decision.action, features.trend_regime,
        )
        log_event(
            db, "AUTONOMOUS_AI",
            f"[{index.symbol}] overridden to NONE -- {decision.action} contradicts EMA regime "
            f"({features.trend_regime}); model reasoning: {decision.reasoning}",
            level="WARNING",
        )
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision=decision.action,
            block_reason="EMA_REGIME_OVERRIDE", confidence=decision.confidence,
            reasoning=decision.reasoning, latency_ms=raw.latency_ms,
        )
        return None

    # Second deterministic override, same post-decision shape as the EMA
    # regime check above -- see _recent_move_confirms_action's own docstring
    # for the real 22 Sep 2026 trigger trade.
    if not _recent_move_confirms_action(features, decision.action):
        logger.info(
            "[AUTONOMOUS_AI] %s: Deterministic override -- model chose %s on a marginal "
            "Recent Price Action reading (%.3f%%, within %.2f%% of the flat band), too close "
            "to noise to trust as real confirmation",
            index.symbol, decision.action, features.recent_price_change_percent or 0.0,
            _RECENT_MOVE_MARGINAL_PERCENT,
        )
        log_event(
            db, "AUTONOMOUS_AI",
            f"[{index.symbol}] overridden to NONE -- {decision.action} relies on a marginal "
            f"Recent Price Action reading ({features.recent_price_change_percent}%, within "
            f"{_RECENT_MOVE_MARGINAL_PERCENT}% of the flat band); model reasoning: {decision.reasoning}",
            level="WARNING",
        )
        record_entry_decision(
            db, index_symbol=index.symbol, features=features, raw_decision=decision.action,
            block_reason="RECENT_MOVE_MARGINAL", confidence=decision.confidence,
            reasoning=decision.reasoning, latency_ms=raw.latency_ms,
        )
        return None

    trade = open_autonomous_trade(db, index, decision.action, decision.reasoning, smartapi, option_finder)
    record_entry_decision(
        db, index_symbol=index.symbol, features=features, raw_decision=decision.action,
        block_reason=None if trade else "EXECUTION_FAILED", confidence=decision.confidence,
        reasoning=decision.reasoning, trade=trade, latency_ms=raw.latency_ms,
    )
    return trade


def check_autonomous_exits(
    db: Session,
    trade_manager,
    settings: AISettings,
    end_hm: tuple[int, int],
    features_by_index: Optional[dict[str, Optional[_Features]]] = None,
) -> None:
    """Re-asks the model, for every currently open AUTONOMOUS_AI trade whose
    deterministic exit matrix did not already fire, whether to HOLD or EXIT
    -- and actually closes the trade on EXIT via trade_manager.close_trade
    (the same helper monitor_open_trades' own backstop uses), so every exit
    path records a close identically. See module docstring's EXIT MATRIX
    section for the full deterministic sequence and why each rule is a
    distinct, separately-measurable ExitReason.

    features_by_index carries this cycle's already-computed feature set per
    index symbol (see run_autonomous_checks), reused here rather than
    recomputed, so the feature engine runs once per index per cycle
    regardless of how many of its consumers (entry evaluation, exit
    structural-invalidation check) need it. A missing or None entry means
    the structural-invalidation check is skipped for that trade this cycle
    (falls through to the model) rather than guessing."""
    trades = list(
        db.scalars(
            select(StrategyTrade).where(
                StrategyTrade.status == TradeStatus.OPEN,
                StrategyTrade.origin == ORIGIN,
            )
        )
    )
    now_ist = to_ist(utc_now())
    past_cutoff = (now_ist.hour, now_ist.minute) >= end_hm
    end_minutes = end_hm[0] * 60 + end_hm[1]
    now_minutes = now_ist.hour * 60 + now_ist.minute
    minutes_to_close = max(end_minutes - now_minutes, 0)
    features_by_index = features_by_index or {}
    platform_settings = get_or_create_settings(db) if trades else None
    min_hold_minutes: Optional[int] = (
        int(platform_settings.autonomous_min_hold_minutes)
        if platform_settings is not None and platform_settings.autonomous_min_hold_enabled
        else None
    )

    for trade in trades:
        try:
            if trade.current_premium is None:
                continue

            if past_cutoff:
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.TIME_EXIT)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] squared off at {end_hm[0]:02d}:{end_hm[1]:02d} IST cutoff",
                    payload={"trade_id": trade.trade_id, "pnl_percent": trade.pnl_percent},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s squared off at %02d:%02d IST cutoff (%.2f%%)",
                    trade.trade_id, end_hm[0], end_hm[1], trade.pnl_percent or 0.0,
                )
                continue

            if minutes_to_close <= _SESSION_CLOSE_WARNING_MINUTES:
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AUTONOMOUS_SESSION_CLOSE)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] session-close warning -- {minutes_to_close} min to square-off",
                    payload={"trade_id": trade.trade_id, "pnl_percent": trade.pnl_percent, "minutes_to_close": minutes_to_close},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s closed AUTONOMOUS_SESSION_CLOSE at %d min to square-off (%.2f%%)",
                    trade.trade_id, minutes_to_close, trade.pnl_percent or 0.0,
                )
                continue

            current_pnl_pct = trade.pnl_percent or 0.0
            peak_pnl_pct = _peak_pnl_percent(trade)

            if peak_pnl_pct >= _PEAK_GIVEBACK_ACTIVATE_PERCENT and (peak_pnl_pct - current_pnl_pct) >= _PEAK_GIVEBACK_WIDTH_PERCENT:
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AUTONOMOUS_TRAIL_EXIT)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] peak-giveback -- peak {peak_pnl_pct:.2f}%, now {current_pnl_pct:.2f}%",
                    payload={"trade_id": trade.trade_id, "peak_pnl_percent": peak_pnl_pct, "pnl_percent": current_pnl_pct},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s closed AUTONOMOUS_TRAIL_EXIT (peak %.2f%%, now %.2f%%)",
                    trade.trade_id, peak_pnl_pct, current_pnl_pct,
                )
                continue

            if peak_pnl_pct >= _BREAKEVEN_VIOLATION_ACTIVATE_PERCENT and current_pnl_pct <= _BREAKEVEN_VIOLATION_FLOOR_PERCENT:
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AUTONOMOUS_BREAKEVEN_EXIT)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] break-even violation -- peak {peak_pnl_pct:.2f}%, now {current_pnl_pct:.2f}%",
                    payload={"trade_id": trade.trade_id, "peak_pnl_percent": peak_pnl_pct, "pnl_percent": current_pnl_pct},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s closed AUTONOMOUS_BREAKEVEN_EXIT (peak %.2f%%, now %.2f%%)",
                    trade.trade_id, peak_pnl_pct, current_pnl_pct,
                )
                continue

            entry_time_ist = to_ist(trade.entry_time) if trade.entry_time is not None else None
            elapsed_minutes = (now_ist - entry_time_ist).total_seconds() / 60 if entry_time_ist else 0
            if elapsed_minutes >= _STALL_WINDOW_MINUTES and abs(current_pnl_pct) <= _STALL_BAND_PERCENT:
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AUTONOMOUS_STALL_EXIT)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] stalled -- {elapsed_minutes:.0f} min, {current_pnl_pct:.2f}%",
                    payload={"trade_id": trade.trade_id, "pnl_percent": current_pnl_pct, "elapsed_minutes": elapsed_minutes},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s closed AUTONOMOUS_STALL_EXIT after %.0f min at %.2f%%",
                    trade.trade_id, elapsed_minutes, current_pnl_pct,
                )
                continue

            features = features_by_index.get(trade.index_symbol)
            if features is not None and _structural_invalidation(trade, features):
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AUTONOMOUS_STRUCTURAL_EXIT)
                log_event(
                    db, "AUTONOMOUS_AI",
                    f"[{trade.strategy_name}] structural invalidation -- spot {features.vwap_relation} contradicts {trade.option_type}",
                    payload={"trade_id": trade.trade_id, "pnl_percent": current_pnl_pct, "vwap_relation": features.vwap_relation},
                )
                logger.info(
                    "[AUTONOMOUS_AI] %s closed AUTONOMOUS_STRUCTURAL_EXIT (%s vs %s)",
                    trade.trade_id, features.vwap_relation, trade.option_type,
                )
                continue

            # Minimum hold (9 Dec 2026, admin opt-in, off by default -- see
            # PlatformSettings.autonomous_min_hold_enabled). Placed after every
            # deterministic exit above and before the model call, so it only
            # ever holds back the model's own discretionary EXIT -- and skips
            # the API call too, since its answer couldn't be acted on anyway.
            if min_hold_minutes is not None and elapsed_minutes < min_hold_minutes:
                logger.info(
                    "[AUTONOMOUS_AI] %s inside %d-min minimum hold (%.1f min elapsed) -- model exit check skipped",
                    trade.trade_id, min_hold_minutes, elapsed_minutes,
                )
                continue

            user_prompt = _build_exit_prompt(trade, features, now_ist)
            raw = _call_provider(settings.provider, _provider_view(settings), SYSTEM_PROMPT_EXIT, user_prompt)
            if raw.error:
                logger.error("[AUTONOMOUS_AI] %s exit call FAILED: %s", trade.trade_id, raw.error)
                continue
            decision = _parse_exit_response(raw.text)
            if decision.action == "ERROR":
                logger.error("[AUTONOMOUS_AI] %s exit response unparseable: %s", trade.trade_id, decision.reasoning)
                continue
            log_event(
                db, "AUTONOMOUS_AI",
                f"[{trade.strategy_name}] exit check: {decision.action}"
                + (f" ({decision.exit_rule})" if decision.exit_rule else ""),
                payload={
                    "trade_id": trade.trade_id, "reasoning": decision.reasoning,
                    "exit_rule": decision.exit_rule, "pnl_percent": trade.pnl_percent,
                },
            )
            if decision.action == "EXIT":
                trade_manager.close_trade(db, trade, trade.current_premium, ExitReason.AI_DISCRETION_EXIT)
                logger.info(
                    "[AUTONOMOUS_AI] %s closed at model's own discretion (%.2f%%)",
                    trade.trade_id, trade.pnl_percent or 0.0,
                )
        except Exception:
            logger.exception("[AUTONOMOUS_AI] exit check failed for trade %s", trade.trade_id)


def run_autonomous_checks(
    smartapi: Optional[SmartAPIClient] = None,
    option_finder: Optional[OptionFinder] = None,
    trade_manager=None,
    feed_store: object | None = None,
    db: Session | None = None,
) -> None:
    """Scheduler entry point (see app.scheduler's "autonomous-ai-check" job).
    Owns its own DB session when called from the scheduler; accepts an
    existing session in tests."""
    if smartapi is None or option_finder is None or trade_manager is None:
        logger.info("[AUTONOMOUS_AI] Skipped: no smartapi/option_finder/trade_manager available in this context")
        return
    closed_reason = check_market_hours(utc_now())
    if closed_reason is not None:
        logger.info("[AUTONOMOUS_AI] Cycle skipped -- %s", closed_reason.replace("Signal received ", "", 1))
        return
    owns_session = db is None
    session = db or SessionLocal()
    try:
        settings: AISettings | None = get_settings(session)
        if settings is None or not settings.enabled or settings.mode == "DISABLED":
            logger.info("[AUTONOMOUS_AI] Skipped: AI disabled")
            return
        if (settings.provider or "").strip().lower() not in {"openai", "claude"}:
            logger.info("[AUTONOMOUS_AI] Skipped: no real provider configured (provider=%s)", settings.provider)
            return

        now_ist = to_ist(utc_now())
        indexes = [index for index in list_index_configs(session) if index.enabled]
        figures = {row["symbol"]: row for row in get_index_live_figures(session, smartapi, feed_store)}

        # Feature engine runs once per enabled index per cycle -- shared
        # between exit management (structural-invalidation check) and entry
        # evaluation below, rather than computed twice. See module
        # docstring's FEATURE ENGINE section.
        features_by_index: dict[str, Optional[_Features]] = {}
        for index in indexes:
            spot = (figures.get(index.symbol) or {}).get("price")
            if spot is None:
                features_by_index[index.symbol] = None
                continue
            try:
                features_by_index[index.symbol] = _compute_features(
                    session, index, spot, now_ist, smartapi, option_finder
                )
            except Exception:
                logger.exception("[AUTONOMOUS_AI] feature computation failed for %s", index.symbol)
                features_by_index[index.symbol] = None

        # Exits first: closing a stale position before considering a fresh
        # entry means a freed-up index slot can be re-entered the same cycle
        # rather than waiting a full 5 minutes.
        check_autonomous_exits(session, trade_manager, settings, _TRADING_END, features_by_index)

        platform_settings = get_or_create_settings(session)
        start_hm = parse_hhmm(platform_settings.trading_start_time, _DEFAULT_TRADING_START)
        if (now_ist.hour, now_ist.minute) < start_hm or (now_ist.hour, now_ist.minute) >= _TRADING_END:
            return

        for index in indexes:
            try:
                check_autonomous_entry(
                    session, index, features_by_index.get(index.symbol), now_ist, settings, smartapi, option_finder,
                )
            except Exception:
                logger.exception("[AUTONOMOUS_AI] entry check failed for %s", index.symbol)
    finally:
        if owns_session:
            session.close()
