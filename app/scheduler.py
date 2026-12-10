from __future__ import annotations

from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from zoneinfo import ZoneInfo

from app import reports
from app.ai import agentic, agentic_review, premarket
from app.monitor import TradeMonitor
from app.signal_validation import trading_day_reason
from app.time_utils import to_ist, utc_now

IST = ZoneInfo("Asia/Kolkata")


def _run_pre_market_health_if_trading_day(health_manager: object) -> None:
    """CronTrigger's day_of_week="mon-fri" doesn't know about NSE holidays,
    so the scheduled job fired (and made a real broker health-check call) on
    every holiday that lands on a weekday. Wrapped rather than gating
    HealthManager.run() itself -- the "Run Health Check" button on the
    SmartAPI Health page also calls run() directly, and a holiday is exactly
    a day an admin might legitimately want to run it manually (e.g. checking
    credentials ahead of the next trading day). Module-level (not a closure
    inside create_scheduler) so it's directly testable without spinning up a
    real scheduler."""
    if trading_day_reason(to_ist(utc_now())) is not None:
        return
    health_manager.run()


def create_scheduler(
    monitor: TradeMonitor,
    health_manager: object | None = None,
    originator_job: Callable[[], None] | None = None,
    option_chain_job: Callable[[], None] | None = None,
    option_chain_interval_minutes: int = 5,
    closing_auction_job: Callable[[], None] | None = None,
    autonomous_job: Callable[[], None] | None = None,
    agentic_entry_exit_job: Callable[[], None] | None = None,
    quick_scalp_job: Callable[[], None] | None = None,
    validated_signal_entry_job: Callable[[], None] | None = None,
    validated_signal_exit_job: Callable[[], None] | None = None,
    index_tick_recorder_job: Callable[[], None] | None = None,
) -> BackgroundScheduler:
    # job_defaults: the library default misfire_grace_time is 1 second --
    # far tighter than this app can guarantee under real load (a scheduler
    # thread queued behind the shared SmartAPI quote throttle, or waiting on
    # a DB connection-pool slot, can easily slip a job's fire time by more
    # than 1 second). A too-tight grace time doesn't delay the job, it
    # SILENTLY SKIPS it -- exactly the wrong failure mode for an exit-poll
    # job during the busy periods this default was most likely to bite.
    # 30s here is the default for the fast IntervalTrigger jobs (5s/25s/30s
    # cadence -- trade-monitor, quick-scalp-exit-check, validated-signal-
    # exit-check, index-tick-recorder), real headroom without letting a
    # backlog span multiple firing periods. Every CronTrigger-based job
    # below (5-minute-or-slower cadence) sets its own explicit
    # misfire_grace_time=60 instead -- a coarser cadence can tolerate a
    # longer delay before a missed firing actually matters, and 60s still
    # comfortably covers the kind of contention this investigation found
    # without risking two firings' worth of work colliding. coalesce=True
    # (already set on every job) collapses any backlog to a single catch-up
    # run rather than a burst, on both tiers.
    scheduler = BackgroundScheduler(timezone=IST, job_defaults={"misfire_grace_time": 30})
    scheduler.add_job(
        monitor.tick,
        trigger=IntervalTrigger(seconds=30),
        id="trade-monitor",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    if originator_job is not None:
        # 18 Aug 2026: was IntervalTrigger(minutes=5), firing 24/7 by
        # construction (IntervalTrigger has no day/time-of-day option) --
        # every firing outside 09:15-15:30 IST was a guaranteed no-op via the
        # in-job check_market_hours() gate, but still real scheduler overhead
        # and a log line every 5 minutes all night and every weekend. Narrowed
        # to weekdays + roughly session hours here, same pattern
        # option-chain-collect already uses below: the cron is a coarse first
        # gate, the job's own check_market_hours() call remains the real one
        # (covers the 09:00-09:15/15:30-15:55 slop this range leaves and NSE
        # holidays, which CronTrigger has no calendar for) -- a holiday now
        # costs a handful of cheap no-op firings within this window rather
        # than 288 of them across a full day.
        scheduler.add_job(
            originator_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*/5", timezone=IST),
            id="ai-origination-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    if autonomous_job is not None:
        # Same coarse-cron-plus-in-job-market-hours-gate shape as
        # ai-origination-check directly above -- app.ai.autonomous.
        # run_autonomous_checks calls check_market_hours() itself as its
        # first real gate, this cron is only here to stop the job waking up
        # 24/7 the way ai-origination-check used to before 18 Aug 2026.
        #
        # 25 Nov 2026: offset +1 minute off ai-origination-check's own */5,
        # not the same minute="*/5" anymore. Real production logs
        # ([DB_POOL] connection checkouts up to 27s, [THROTTLE] waits past
        # 6s) showed ai-origination-check, autonomous-ai-check,
        # agentic-ai-check and validated-signal-entry-check all waking up
        # and opening a DB session -- each held across its own real LLM
        # API call(s) and candle refresh, the exact "named residual" this
        # file's own 9 Sep 2026 history flagged as deferred -- at the
        # identical wall-clock second, every 5 minutes, all day. Four
        # sessions queuing for the pool at once is what produced the
        # measured spikes, not a RAM shortage. Same reasoning
        # agentic-daily-log already used against ai-daily-summary (25 Oct
        # 2026, "so the two independent report jobs don't open DB sessions
        # / make LLM calls at the exact same instant") -- applied here to
        # the four 5-minute AI cycles instead of the two daily reports.
        # Spreading them a minute apart costs nothing (each cycle's own
        # LLM round-trip is seconds, not a full minute) and needs no change
        # to any job's own logic, cadence, or market-hours gate.
        scheduler.add_job(
            autonomous_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour="9-15", minute="1-56/5", timezone=IST),
            id="autonomous-ai-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    if agentic_entry_exit_job is not None:
        # Same coarse-cron-plus-in-job-market-hours-gate shape as
        # autonomous-ai-check directly above -- app.ai.agentic.
        # run_agentic_entry_exit_checks calls check_market_hours() itself as
        # its first real gate. Offset +2 minutes off ai-origination-check's
        # own */5 -- see autonomous-ai-check's comment just above for why;
        # this is the heaviest of the four (News Agent once, Technical Agent
        # and the Orchestrator once per enabled index -- up to 5 real LLM
        # calls in one cycle), so it gets its own clear minute rather than
        # sharing one with anything else.
        scheduler.add_job(
            agentic_entry_exit_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour="9-15", minute="2-57/5", timezone=IST),
            id="agentic-ai-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    if quick_scalp_job is not None:
        # 8 Sep 2026 rebuild: entries moved OFF the scheduler entirely onto
        # app.quick_scalp_feed.QuickScalpFeed's own bar-close callback (real
        # WS tick aggregation, started in app/main.py's lifespan) -- this job
        # is now exit-management + square-off only, so it's sped up to a
        # 5-second IntervalTrigger to match app.validated_signal's own
        # already-established exit-poll precedent (same reasoning: no
        # day/time-of-day option on IntervalTrigger, so the job's own
        # trading_day_reason() gate handles weekday/holiday and deliberately
        # has no hour-of-day component -- must keep running through the
        # whole trading day to catch a position right up to and past the
        # square-off cutoff). Returns immediately with zero SmartAPI calls
        # when nothing is open, so the fast cadence costs nothing idle.
        scheduler.add_job(
            quick_scalp_job,
            trigger=IntervalTrigger(seconds=5),
            id="quick-scalp-exit-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    if validated_signal_entry_job is not None:
        # 5-minute cron, matching the spec's own 5-minute spot-candle
        # cadence for setup/trigger evaluation -- see app.validated_signal's
        # module docstring for why this is its own job rather than hooked
        # into ai-origination-check's cycle the way the superseded build
        # was: the Single Active Position Rule needs to see BOTH indices at
        # once per cycle to resolve a concurrent-signal tie-break. Same
        # coarse-cron-plus-in-job-check_market_hours-gate shape as every
        # other AI-adjacent job in this file. Offset +3 minutes off
        # ai-origination-check's own */5 -- see autonomous-ai-check's
        # comment above for why (25 Nov 2026 DB-pool-contention fix).
        scheduler.add_job(
            validated_signal_entry_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour="9-15", minute="3-58/5", timezone=IST),
            id="validated-signal-entry-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    if validated_signal_exit_job is not None:
        # 5 seconds -- the spec's own explicit exit-poll cadence (Section 5),
        # the fastest job in this codebase. No day_of_week here (IntervalTrigger
        # has no such option, same limitation trade-monitor above has) -- the
        # job's own trading_day_reason() gate handles weekday/holiday, and
        # deliberately has NO hour-of-day component either, same reasoning as
        # trade-monitor: this must keep running through the whole trading day
        # to catch a position right up to and past either hard-exit time.
        # Returns immediately with zero SmartAPI calls when nothing is open,
        # so the 5-second cadence costs nothing in the (overwhelmingly common)
        # idle case.
        scheduler.add_job(
            validated_signal_exit_job,
            trigger=IntervalTrigger(seconds=5),
            id="validated-signal-exit-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    if index_tick_recorder_job is not None:
        # 9 Sep 2026: replaces the IndexPriceTick write that used to happen
        # inline inside app.platform.get_index_live_figures on every
        # dashboard poll -- see CLAUDE.md, the "portal unresponsive during
        # market hours" investigation, Phase 2c. Runs on a fixed cadence
        # matching app.platform's own _INDEX_TICK_THROTTLE_SECONDS (25s)
        # regardless of whether any browser tab is open, so tick density no
        # longer depends on dashboard traffic. No coarse cron gate needed --
        # the job itself calls check_market_hours() before touching the DB
        # or SmartAPI at all, so an off-hours firing is a single cheap
        # early-return, the same shape trade-monitor's own empty-open-trades
        # early return already established for its own 24/7 IntervalTrigger.
        scheduler.add_job(
            index_tick_recorder_job,
            trigger=IntervalTrigger(seconds=25),
            id="index-tick-recorder",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    if option_chain_job is not None:
        # Archival only -- nothing live reads what this writes. Restricted to
        # weekdays and roughly session hours by cron as a first gate; the job
        # itself re-checks market hours, so a holiday costs one no-op call
        # rather than a wasted sweep.
        #
        # coalesce + max_instances=1 matter more here than elsewhere: if the
        # process is paused or the broker is slow, a backlog of chain sweeps
        # firing at once is exactly the burst that would contend with live
        # trading's rate-limit budget.
        scheduler.add_job(
            option_chain_job,
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute=f"*/{max(option_chain_interval_minutes, 1)}",
                timezone=IST,
            ),
            id="option-chain-collect",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    scheduler.add_job(
        monitor.square_off,
        # day_of_week added 17 Aug 2026 -- every other cron job in this file
        # already has it; this one didn't, so it technically fired at 15:15 on
        # Saturday/Sunday too. Harmless in practice (square_off_all's own
        # empty-open-trades early return makes a weekend firing a no-op), but
        # a real SmartAPI-touching call with no reason to happen outside a
        # trading day. Flagged but deliberately not fixed on 14 Aug since that
        # task was scoped elsewhere; fixed now while touching this file for
        # the same class of gap (see app/live_feed.py's market-hours gate,
        # same date).
        trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=15, timezone=IST),
        id="daily-square-off",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
            misfire_grace_time=60,
    )
    if closing_auction_job is not None:
        # 15:45, after the auction concludes (~15:35) and after derivatives
        # stop at 15:40. Deliberately NOT at 15:35 -- the closing bar has to be
        # published and served by the historical API before it can be fetched,
        # and this job runs once a day, so ten minutes of slack costs nothing
        # while being early costs the whole point of the job.
        scheduler.add_job(
            closing_auction_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=45, timezone=IST),
            id="closing-auction-capture",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    # 28 Nov 2026: app.ai.premarket's once-a-day briefing (support/resistance
    # levels + a genuine overnight global-markets headline read) -- run once,
    # before the session opens, same low-cadence class as pre-market-health
    # directly below. Deliberately at a different minute from that job (08:50
    # vs 09:00) purely to avoid two unrelated jobs opening DB sessions at the
    # exact same instant, same precedent as agentic-daily-log's own offset
    # from ai-daily-summary. Its own in-job trading_day_reason() check is the
    # real holiday/weekend gate, same as every other job here -- the cron's
    # day_of_week="mon-fri" is only a coarse first filter.
    scheduler.add_job(
        premarket.run_premarket_briefing_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=8, minute=50, timezone=IST),
        id="pre-market-briefing",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    if health_manager is not None:
        scheduler.add_job(
            lambda: _run_pre_market_health_if_trading_day(health_manager),
            trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=0, timezone=IST),
            id="pre-market-health",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    scheduler.add_job(
        reports.run_daily_summary_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=16, minute=0, timezone=IST),
        id="ai-daily-summary",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
            misfire_grace_time=60,
    )
    # 25 Oct 2026: app.ai.agentic's logging agent -- a few minutes after the
    # existing ai-daily-summary job above, not at the same minute, purely to
    # avoid two independent report jobs opening DB sessions and (potentially)
    # making LLM calls in the same instant; no real resource contention risk
    # otherwise, this job makes no SmartAPI calls at all.
    scheduler.add_job(
        agentic.run_daily_log_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=16, minute=5, timezone=IST),
        id="agentic-daily-log",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    # 10 Dec 2026: app.ai.agentic_review's post-close trade review -- after
    # closing-auction-capture (15:45) has stored the day's final candles and
    # five minutes after agentic-daily-log, so the two report jobs never
    # open DB sessions / call the QA model at the same instant.
    scheduler.add_job(
        agentic_review.run_trade_review_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=16, minute=10, timezone=IST),
        id="agentic-trade-review",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    scheduler.add_job(
        reports.run_weekly_report_job,
        trigger=CronTrigger(day_of_week="fri", hour=17, minute=0, timezone=IST),
        id="ai-weekly-report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
            misfire_grace_time=60,
    )
    scheduler.add_job(
        reports.run_monthly_report_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone=IST),
        id="ai-monthly-report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
            misfire_grace_time=60,
    )
    return scheduler
