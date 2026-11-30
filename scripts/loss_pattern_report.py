"""Cumulative loss-pattern report over a Trade History CSV export.

WHAT THIS IS
------------
Answers "when we lose, what's the pattern across many trades" -- never from
one trade. Reads the same CSV `/history/export` already produces (Strategy,
Origin, Signal, Result, P&L %, Exit Reason, AI Confidence, MFE %, Entry Time
(IST), etc. -- see app/dashboard_routes.py's history_export) and buckets
every CLOSED trade (not just losses -- a bucket's mean P&L needs the wins in
it too to mean anything) along the dimensions this project has repeatedly
found worth checking by hand: exit reason, index, direction (CE/PE), time of
day, and AI confidence. A separate section repeats the giveback-vs-never-
confirmed split `strategy_review.py` already established, straight off the
export's own MFE % column (no tick-table access needed here -- the export
already computed it).

This is the CSV-shaped sibling of `scripts/strategy_review.py`: that one
reads `data/trading.db` directly (for someone with server access);
this one reads the Trade History page's own CSV export (for anyone, admin
browser or a scheduled pull alike). Same questions, same discipline, two
different access paths.

STATISTICAL DISCIPLINE -- same as every backtest script in this project
-------------------------------------------------------------------------
A bucket only gets a bootstrap 90% CI against "everything else in this
origin's population" once both sides have at least MIN_BUCKET_LIVE (20)
trades. Below that, the bucket is reported with its raw numbers and flagged
`[THIN]` -- never silently promoted to a finding. A CI that excludes zero is
what counts as "reliably different"; a CI that crosses zero, or a bucket
below the trust minimum, is "not yet enough evidence" -- exactly as
reportable an outcome as finding a real pattern, per this project's own
standing discipline (CLAUDE.md: "do not present a four-day result as
established").

Nothing in this script changes `app/`. It only reports; any change it
surfaces as supported still ships as an admin-opt-in toggle with the real
numbers in its own tooltip, same as every gate this project has shipped
from a backtest before it.

Usage:
    python -m scripts.loss_pattern_report --csv trade_history_full.csv
    python -m scripts.loss_pattern_report --csv trade_history_full.csv --origin AGENTIC_AI
"""

from __future__ import annotations

import argparse
import csv
import logging
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("loss_pattern_report")

MIN_BUCKET_LIVE = 20
BOOTSTRAP_RESAMPLES = 2000
CI_LOWER_PCT = 5
CI_UPPER_PCT = 95
BOOTSTRAP_SEED = 1234567  # fixed so a re-run of the same data is reviewable, not noisy

DEFAULT_ORIGIN_PREFIXES = ("AUTONOMOUS_AI", "AGENTIC_AI")

# Reasoned starting points matching this project's own already-established
# bands (Autonomous AI's never-confirmed floor is 1%; the giveback-stop
# family arms at 5-12% depending on mechanism) -- not re-validated here,
# just reused as the dividing lines for this report's own giveback section.
NEVER_CONFIRMED_MFE_CEILING = 1.0
GIVEBACK_MFE_FLOOR = 5.0

TIME_WINDOWS: list[tuple[str, "object"]] = [
    ("pre-10:30", lambda h, m: (h, m) < (10, 30)),
    ("10:30-13:30", lambda h, m: (10, 30) <= (h, m) < (13, 30)),
    ("13:30-14:30", lambda h, m: (13, 30) <= (h, m) < (14, 30)),
    ("post-14:30", lambda h, m: (h, m) >= (14, 30)),
]

CONFIDENCE_BANDS: list[tuple[str, "object"]] = [
    ("<0.60", lambda c: c < 0.60),
    ("0.60-0.75", lambda c: 0.60 <= c < 0.75),
    ("0.75-0.85", lambda c: 0.75 <= c < 0.85),
    (">=0.85", lambda c: c >= 0.85),
]


@dataclass
class Row:
    origin: str
    strategy: str
    index: str
    direction: str  # CE / PE / UNKNOWN
    exit_reason: str
    result: str
    pnl_percent: float
    mfe_percent: float | None
    confidence: float | None
    time_window: str


def _parse_float(value: str | None) -> float | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _parse_entry_hm(value: str | None) -> tuple[int, int] | None:
    """Entry Time (IST) is already IST (format_ist's own output) -- parse
    the clock time directly, no further timezone conversion needed."""
    value = (value or "").strip()
    if not value:
        return None
    cleaned = value.replace(" IST", "")
    try:
        dt = datetime.strptime(cleaned, "%d-%b-%Y %I:%M %p")
    except ValueError:
        return None
    return (dt.hour, dt.minute)


def _time_window(hm: tuple[int, int] | None) -> str:
    if hm is None:
        return "UNKNOWN"
    for name, test in TIME_WINDOWS:
        if test(*hm):
            return name
    return "UNKNOWN"


def _index_from_strategy(strategy: str) -> str:
    """strategy_name for these origins is 'Autonomous AI - Bank Nifty' /
    'Agentic AI - Nifty 50' (see app/ai/autonomous.py, app/ai/agentic.py) --
    the index is the part after the dash."""
    if " - " in strategy:
        return strategy.split(" - ", 1)[1].strip()
    return "UNKNOWN"


def load_rows(csv_path: str, origin_prefixes: tuple[str, ...]) -> list[Row]:
    rows: list[Row] = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            origin = (raw.get("Origin") or "").strip()
            if origin_prefixes and not any(
                origin == prefix or origin.startswith(prefix) for prefix in origin_prefixes
            ):
                continue
            if (raw.get("Status") or "").strip() != "CLOSED":
                continue
            signal = (raw.get("Signal") or "").strip()
            direction = "CE" if signal.endswith("_CE") else "PE" if signal.endswith("_PE") else "UNKNOWN"
            pnl_percent = _parse_float(raw.get("P&L %"))
            if pnl_percent is None:
                continue  # can't bucket a trade with no real P&L recorded
            strategy = raw.get("Strategy") or ""
            rows.append(
                Row(
                    origin=origin,
                    strategy=strategy,
                    index=_index_from_strategy(strategy),
                    direction=direction,
                    exit_reason=(raw.get("Exit Reason") or "").strip() or "UNKNOWN",
                    result=(raw.get("Result") or "UNKNOWN").strip(),
                    pnl_percent=pnl_percent,
                    mfe_percent=_parse_float(raw.get("MFE %")),
                    confidence=_parse_float(raw.get("AI Confidence")),
                    time_window=_time_window(_parse_entry_hm(raw.get("Entry Time (IST)"))),
                )
            )
    return rows


def bootstrap_ci_mean_diff(
    bucket_pnls: list[float], rest_pnls: list[float], resamples: int = BOOTSTRAP_RESAMPLES
) -> tuple[float, float] | None:
    """90% CI on mean(bucket) - mean(rest), by resampling each side with
    replacement at its own real size. Deterministic seed so a re-run against
    the same data reproduces the same interval."""
    if not bucket_pnls or not rest_pnls:
        return None
    rng = random.Random(BOOTSTRAP_SEED)
    n_b, n_r = len(bucket_pnls), len(rest_pnls)
    diffs = []
    for _ in range(resamples):
        b_mean = sum(bucket_pnls[rng.randrange(n_b)] for _ in range(n_b)) / n_b
        r_mean = sum(rest_pnls[rng.randrange(n_r)] for _ in range(n_r)) / n_r
        diffs.append(b_mean - r_mean)
    diffs.sort()
    lo_idx = int(len(diffs) * CI_LOWER_PCT / 100)
    hi_idx = min(int(len(diffs) * CI_UPPER_PCT / 100), len(diffs) - 1)
    return diffs[lo_idx], diffs[hi_idx]


@dataclass
class BucketResult:
    label: str
    n: int
    win_rate: float
    mean_pnl: float
    ci: tuple[float, float] | None
    trust_minimum_met: bool


def _bucket_result(label: str, bucket_rows: list[Row], rest_rows: list[Row]) -> BucketResult:
    n = len(bucket_rows)
    wins = sum(1 for r in bucket_rows if r.result == "WIN")
    win_rate = wins / n * 100.0 if n else 0.0
    mean_pnl = sum(r.pnl_percent for r in bucket_rows) / n if n else 0.0
    ci = None
    trust_minimum_met = n >= MIN_BUCKET_LIVE and len(rest_rows) >= MIN_BUCKET_LIVE
    if trust_minimum_met:
        ci = bootstrap_ci_mean_diff(
            [r.pnl_percent for r in bucket_rows], [r.pnl_percent for r in rest_rows]
        )
    return BucketResult(label=label, n=n, win_rate=win_rate, mean_pnl=mean_pnl, ci=ci, trust_minimum_met=trust_minimum_met)


def analyze_dimension(dimension_name: str, rows: list[Row], key_fn) -> list[BucketResult]:
    """Partitions `rows` by key_fn into buckets, and tests each bucket
    against every OTHER row in the same population (not against itself) --
    a true partition by the same predicate, never a value-equality lookup
    that could silently misclassify two rows that happen to match on every
    other field."""
    labels: dict[str, None] = {}
    for r in rows:
        labels[key_fn(r)] = None
    results = []
    for label in labels:
        bucket_rows = [r for r in rows if key_fn(r) == label]
        rest_rows = [r for r in rows if key_fn(r) != label]
        results.append(_bucket_result(f"{dimension_name}={label}", bucket_rows, rest_rows))
    return results


@dataclass
class GivebackSummary:
    losses: int
    losses_with_mfe: int
    never_confirmed: int
    confirmed_but_lost: int
    gave_back_real_move: int
    mean_mfe_on_giveback: float


def giveback_summary(rows: list[Row]) -> GivebackSummary:
    losses = [r for r in rows if r.result == "LOSS"]
    with_mfe = [r for r in losses if r.mfe_percent is not None]
    never_confirmed = sum(1 for r in with_mfe if r.mfe_percent <= NEVER_CONFIRMED_MFE_CEILING)
    gave_back = [r for r in with_mfe if r.mfe_percent >= GIVEBACK_MFE_FLOOR]
    mean_mfe_on_giveback = sum(r.mfe_percent for r in gave_back) / len(gave_back) if gave_back else 0.0
    confirmed_but_lost = len(with_mfe) - never_confirmed - len(gave_back)
    return GivebackSummary(
        losses=len(losses),
        losses_with_mfe=len(with_mfe),
        never_confirmed=never_confirmed,
        confirmed_but_lost=max(confirmed_but_lost, 0),
        gave_back_real_move=len(gave_back),
        mean_mfe_on_giveback=mean_mfe_on_giveback,
    )


def _report_dimension(title: str, results: list[BucketResult]) -> None:
    logger.info("-" * 100)
    logger.info("%s", title)
    for r in sorted(results, key=lambda r: -r.n):
        ci_text = ""
        if r.ci is not None:
            lo, hi = r.ci
            reliable = (lo > 0 or hi < 0)
            ci_text = f"  90% CI vs rest: [{lo:+.2f}, {hi:+.2f}]{'  ** RELIABLE **' if reliable else ''}"
        elif not r.trust_minimum_met:
            ci_text = "  [THIN -- below trust minimum, not tested]"
        logger.info(
            "  %-32s n=%-4d win=%5.1f%%  mean_pnl=%+6.2f%%%s",
            r.label, r.n, r.win_rate, r.mean_pnl, ci_text,
        )


def run_report(rows: list[Row]) -> None:
    by_origin: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_origin[r.origin].append(r)

    for origin, origin_rows in sorted(by_origin.items()):
        logger.info("=" * 100)
        logger.info("ORIGIN: %s  (%d closed trades)", origin, len(origin_rows))

        _report_dimension(
            "By exit reason", analyze_dimension("exit_reason", origin_rows, lambda r: r.exit_reason)
        )
        _report_dimension("By index", analyze_dimension("index", origin_rows, lambda r: r.index))
        _report_dimension("By direction", analyze_dimension("direction", origin_rows, lambda r: r.direction))
        # Index x direction together, not just each alone -- this project's own
        # real precedent (Agentic AI's BUY_CE specifically on Nifty, not Nifty
        # broadly and not BUY_CE broadly) is exactly an interaction that two
        # separate univariate dimensions can wash out, as the smoke test for
        # this script demonstrated directly.
        _report_dimension(
            "By index x direction",
            analyze_dimension("index_direction", origin_rows, lambda r: f"{r.index}/{r.direction}"),
        )
        _report_dimension("By time of day", analyze_dimension("time_window", origin_rows, lambda r: r.time_window))

        confidence_rows = [r for r in origin_rows if r.confidence is not None]
        if confidence_rows:
            def _band(r: Row) -> str:
                for name, test in CONFIDENCE_BANDS:
                    if test(r.confidence):
                        return name
                return "UNKNOWN"
            _report_dimension("By AI confidence", analyze_dimension("confidence", confidence_rows, _band))

        gb = giveback_summary(origin_rows)
        logger.info("-" * 100)
        logger.info("Giveback vs never-confirmed, among %d losses (%d with a recorded MFE):", gb.losses, gb.losses_with_mfe)
        if gb.losses_with_mfe:
            logger.info(
                "  Never confirmed (MFE <= %.0f%%):      %d (%.0f%%)",
                NEVER_CONFIRMED_MFE_CEILING, gb.never_confirmed, gb.never_confirmed / gb.losses_with_mfe * 100,
            )
            logger.info(
                "  Gave back a real move (MFE >= %.0f%%): %d (%.0f%%), mean peak %.2f%% before the loss",
                GIVEBACK_MFE_FLOOR, gb.gave_back_real_move, gb.gave_back_real_move / gb.losses_with_mfe * 100,
                gb.mean_mfe_on_giveback,
            )
            logger.info("  In between (confirmed but still lost): %d", gb.confirmed_but_lost)

    logger.info("=" * 100)
    logger.info(
        "Read the '** RELIABLE **' CIs as the real findings -- everything else (thin buckets, CIs "
        "crossing zero) is 'not yet enough evidence', not a negative result. Any change proposed from "
        "a reliable finding ships as an admin-opt-in toggle with these exact numbers in its tooltip, "
        "never auto-enabled."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", required=True, help="Path to a Trade History CSV export (/history/export)")
    parser.add_argument(
        "--origin", action="append",
        help="Origin prefix to include (repeatable). Defaults to AUTONOMOUS_AI and AGENTIC_AI.",
    )
    args = parser.parse_args()
    origin_prefixes = tuple(args.origin) if args.origin else DEFAULT_ORIGIN_PREFIXES

    rows = load_rows(args.csv, origin_prefixes)
    if not rows:
        logger.error("No closed trades found for origin prefixes %s in %s.", origin_prefixes, args.csv)
        return 1

    run_report(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
