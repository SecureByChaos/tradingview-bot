"""Current vs rewritten Agentic AI prompts, side by side. Read-only.

Run on the server once the shadow has been on for a while:

    python -m scripts.agentic_shadow_report --db data/trading.db
    python -m scripts.agentic_shadow_report --db data/trading.db --input-price 1.25 --output-price 10 --usd-inr 85

WHAT IT COMPARES (24 Dec 2026)
------------------------------
CURRENT = closed real AGENTIC_AI trades (strategy_trades) opened on or after
--since. NEW = closed paper-only shadow trades from the rewritten prompts
(agentic_shadow_trades, app.ai.agentic_shadow) over the same window.
--since defaults to the first shadow trade's day, so both sides cover the
same days.

For each: trades, win rate (net > 0), gross, costs, net after costs, dead
trades entered (peak gain under +1%, the population that lost Rs 81,187 over
the first 258 trades), their net, and dead trades exited inside 15 minutes
(before the scratch rule would have). Then the per-day net difference
(NEW - CURRENT) with a 90% bootstrap CI over days and both chronological
halves. Same bar as every other check here: call NEW better only if the CI
is above zero AND both halves are positive -- and with only a few weeks of
days, expect "not yet enough evidence".

MODEL COST (needs prompt logging on): calls and tokens per day by variant
(CURRENT/SHADOW) and role from agentic_ai_prompt_logs. Pass --input-price and
--output-price (USD per 1M tokens for the configured live model) to turn the
tokens into rupees per day; the script never guesses a price.

LIMITS: shadow exits are simulated from 1-minute option candles (stop before
target within a bar), real exits from 30-second ticks; the shadow skips the
real daily-loss risk gate; and the two sides can hold different positions at
the same time, so this compares strategies, not individual trades.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

IST_OFFSET = timedelta(hours=5, minutes=30)
DEAD_MFE_PERCENT = 1.0
SCRATCH_MINUTES = 15.0
CHECK_NAMES = ("move_not_spent", "fresh_trigger", "not_choppy", "no_recent_win_reentry", "technical_supports")


def to_ist(value: Optional[str]) -> Optional[datetime]:
    """DB text is UTC (no offset) for every trade timestamp in this app."""
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed + IST_OFFSET


@dataclass
class Row:
    day: date
    entry: datetime
    exit: Optional[datetime]
    entry_price: float
    highest: float
    gross: float
    cost: float
    net: float
    exit_reason: str

    @property
    def mfe_percent(self) -> float:
        return (self.highest - self.entry_price) / self.entry_price * 100 if self.entry_price else 0.0

    @property
    def minutes_held(self) -> Optional[float]:
        return (self.exit - self.entry).total_seconds() / 60 if self.exit else None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def load_current(conn: sqlite3.Connection, since: date) -> list[Row]:
    rows = conn.execute(
        """SELECT entry_time, exit_time, entry_price, highest_price, profit_loss, estimated_cost, net_pnl, exit_reason
           FROM strategy_trades WHERE origin = 'AGENTIC_AI' AND status = 'CLOSED'"""
    ).fetchall()
    out = []
    for entry_time, exit_time, entry_price, highest, gross, cost, net, reason in rows:
        entry = to_ist(entry_time)
        if entry is None or entry.date() < since:
            continue
        out.append(Row(entry.date(), entry, to_ist(exit_time), float(entry_price or 0), float(highest or entry_price or 0),
                       float(gross or 0), float(cost or 0), float(net or 0), str(reason or "")))
    return out


def load_shadow(conn: sqlite3.Connection, since: Optional[date]) -> tuple[list[Row], int]:
    if not _table_exists(conn, "agentic_shadow_trades"):
        return [], 0
    rows = conn.execute(
        """SELECT entry_time, exit_time, entry_price, highest_price, profit_loss, estimated_cost, net_pnl, exit_reason, status
           FROM agentic_shadow_trades"""
    ).fetchall()
    out, open_count = [], 0
    for entry_time, exit_time, entry_price, highest, gross, cost, net, reason, status in rows:
        entry = to_ist(entry_time)
        if entry is None or (since is not None and entry.date() < since):
            continue
        if status != "CLOSED":
            open_count += 1
            continue
        out.append(Row(entry.date(), entry, to_ist(exit_time), float(entry_price or 0), float(highest or entry_price or 0),
                       float(gross or 0), float(cost or 0), float(net or 0), str(reason or "")))
    return out, open_count


def summarize(rows: list[Row]) -> dict:
    dead = [r for r in rows if r.mfe_percent < DEAD_MFE_PERCENT]
    dead_early = [r for r in dead if r.minutes_held is not None and r.minutes_held < SCRATCH_MINUTES]
    wins = sum(1 for r in rows if r.net > 0)
    by_reason: dict[str, int] = defaultdict(int)
    for r in rows:
        by_reason[r.exit_reason] += 1
    return {
        "trades": len(rows),
        "wins": wins,
        "win_rate": wins / len(rows) * 100 if rows else 0.0,
        "gross": sum(r.gross for r in rows),
        "cost": sum(r.cost for r in rows),
        "net": sum(r.net for r in rows),
        "dead": len(dead),
        "dead_net": sum(r.net for r in dead),
        "dead_exited_early": len(dead_early),
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
    }


def daily_net(rows: list[Row]) -> dict[date, float]:
    out: dict[date, float] = defaultdict(float)
    for r in rows:
        out[r.day] += r.net
    return out


def day_bootstrap(diffs: list[float], n: int = 4000, seed: int = 13) -> Optional[tuple[float, float]]:
    if len(diffs) < 2:
        return None
    rng = random.Random(seed)
    totals = sorted(sum(rng.choice(diffs) for _ in diffs) for _ in range(n))
    return totals[int(0.05 * n)], totals[int(0.95 * n) - 1]


def compare_days(current: list[Row], shadow: list[Row], days: list[date]) -> dict:
    cur, new = daily_net(current), daily_net(shadow)
    diffs = [new.get(d, 0.0) - cur.get(d, 0.0) for d in days]
    half = len(days) // 2
    first, second = sum(diffs[:half]), sum(diffs[half:])
    ci = day_bootstrap(diffs)
    if ci is None or not days:
        verdict = "not enough days"
    elif ci[0] > 0 and first > 0 and second > 0:
        verdict = "NEW RELIABLY BETTER"
    elif ci[1] < 0 and first < 0 and second < 0:
        verdict = "NEW RELIABLY WORSE"
    else:
        verdict = "no reliable difference yet"
    return {"days": len(days), "total": sum(diffs), "ci": ci, "first_half": first, "second_half": second,
            "verdict": verdict, "per_day": [(d, cur.get(d, 0.0), new.get(d, 0.0)) for d in days]}


def prompt_costs(conn: sqlite3.Connection, since: date, input_price: Optional[float], output_price: Optional[float],
                 usd_inr: float) -> Optional[dict]:
    if not _table_exists(conn, "agentic_ai_prompt_logs"):
        return None
    rows = conn.execute(
        "SELECT timestamp, variant, role, prompt_tokens, completion_tokens, response_text, error FROM agentic_ai_prompt_logs"
    ).fetchall()
    per_day: dict[date, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    shadow_entries = {"BUY": 0, "NONE": 0, "overridden": 0, "errors": 0}
    false_checks: dict[str, int] = defaultdict(int)
    for ts, variant, role, p_tok, c_tok, response_text, error in rows:
        when = to_ist(ts)
        if when is None or when.date() < since:
            continue
        bucket = per_day[when.date()][variant]
        bucket["calls"] += 1
        bucket["prompt_tokens"] += p_tok or 0
        bucket["completion_tokens"] += c_tok or 0
        if variant == "SHADOW" and role == "ORCHESTRATOR":
            if error or not response_text:
                shadow_entries["errors"] += 1
                continue
            try:
                data = json.loads(response_text[response_text.index("{"): response_text.rindex("}") + 1])
            except (ValueError, json.JSONDecodeError):
                shadow_entries["errors"] += 1
                continue
            decision = str(data.get("decision") or "").upper()
            checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
            for name in CHECK_NAMES:
                if checks.get(name) is not True:
                    false_checks[name] += 1
            if decision in {"BUY_CE", "BUY_PE"}:
                if all(checks.get(name) is True for name in CHECK_NAMES):
                    shadow_entries["BUY"] += 1
                else:
                    shadow_entries["overridden"] += 1
            else:
                shadow_entries["NONE"] += 1
    if not per_day:
        return None

    def rupees(p: float, c: float) -> Optional[float]:
        if input_price is None or output_price is None:
            return None
        return (p * input_price + c * output_price) / 1_000_000 * usd_inr

    days = sorted(per_day)
    averages: dict[str, dict[str, float]] = {}
    for variant in ("CURRENT", "SHADOW"):
        totals = defaultdict(float)
        for d in days:
            for key, value in per_day[d].get(variant, {}).items():
                totals[key] += value
        n = len(days)
        averages[variant] = {
            "calls": totals["calls"] / n,
            "prompt_tokens": totals["prompt_tokens"] / n,
            "completion_tokens": totals["completion_tokens"] / n,
            "rupees": rupees(totals["prompt_tokens"] / n, totals["completion_tokens"] / n),
        }
    return {"days": len(days), "averages": averages, "shadow_entries": shadow_entries, "false_checks": dict(false_checks)}


def _money(value: float) -> str:
    return f"{value:+,.0f}"


def print_report(current: list[Row], shadow: list[Row], open_shadow: int, since: date, costs: Optional[dict]) -> None:
    print(f"Agentic AI: current vs rewritten prompts, trades opened on or after {since}")
    print("=" * 78)
    a, b = summarize(current), summarize(shadow)
    print(f"{'':32}{'CURRENT (real)':>20}{'NEW (shadow)':>20}")
    lines = [
        ("Closed trades", f"{a['trades']}", f"{b['trades']}"),
        ("Win rate (net > 0)", f"{a['win_rate']:.1f}%", f"{b['win_rate']:.1f}%"),
        ("Gross P&L (Rs)", _money(a["gross"]), _money(b["gross"])),
        ("Costs (Rs)", f"{a['cost']:,.0f}", f"{b['cost']:,.0f}"),
        ("Net after costs (Rs)", _money(a["net"]), _money(b["net"])),
        ("Dead trades entered (peak < +1%)", f"{a['dead']}", f"{b['dead']}"),
        ("  their net (Rs)", _money(a["dead_net"]), _money(b["dead_net"])),
        ("  exited inside 15 min", f"{a['dead_exited_early']}", f"{b['dead_exited_early']}"),
    ]
    for label, x, y in lines:
        print(f"{label:32}{x:>20}{y:>20}")
    if open_shadow:
        print(f"(plus {open_shadow} shadow position(s) still open, not counted)")
    print("\nExit reasons -- current:", a["by_reason"] or "none")
    print("Exit reasons -- new:    ", b["by_reason"] or "none")

    days = sorted({r.day for r in current} | {r.day for r in shadow})
    cmp = compare_days(current, shadow, days)
    print("\nPer-day net (Rs): day, current, new, new - current")
    for d, cur, new in cmp["per_day"]:
        print(f"  {d}  {_money(cur):>9}  {_money(new):>9}  {_money(new - cur):>9}")
    ci = cmp["ci"]
    ci_text = f"[{_money(ci[0])}, {_money(ci[1])}]" if ci else "n/a"
    print(
        f"\nNew minus current over {cmp['days']} day(s): {_money(cmp['total'])}; 90% day-bootstrap CI {ci_text}; "
        f"first half {_money(cmp['first_half'])}, second half {_money(cmp['second_half'])} -> {cmp['verdict']}"
    )

    print("\nModel calls and cost per day (from agentic_ai_prompt_logs)")
    print("-" * 78)
    if costs is None:
        print("No prompt logs yet -- tick 'Save every Agentic AI prompt and reply' on Agentic AI > Settings.")
        return
    for variant in ("CURRENT", "SHADOW"):
        avg = costs["averages"][variant]
        cost_text = f", about Rs {avg['rupees']:,.0f}/day" if avg["rupees"] is not None else ""
        print(
            f"  {variant:8} {avg['calls']:.0f} calls/day, {avg['prompt_tokens']:,.0f} input + "
            f"{avg['completion_tokens']:,.0f} output tokens/day{cost_text}"
        )
    if costs["averages"]["CURRENT"]["rupees"] is None:
        print("  (pass --input-price and --output-price, USD per 1M tokens, to see rupees)")
    entries = costs["shadow_entries"]
    print(
        f"\nShadow entry answers over {costs['days']} day(s): {entries['BUY']} BUY, {entries['NONE']} NONE, "
        f"{entries['overridden']} BUY with a false check (treated as NONE), {entries['errors']} unreadable"
    )
    if costs["false_checks"]:
        print("Checks answered false or missing:", ", ".join(f"{k} {v}" for k, v in sorted(costs["false_checks"].items(), key=lambda kv: -kv[1])))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/trading.db")
    parser.add_argument("--since", help="YYYY-MM-DD; default: the first shadow trade's day")
    parser.add_argument("--input-price", type=float, help="USD per 1M input tokens for the live model")
    parser.add_argument("--output-price", type=float, help="USD per 1M output tokens for the live model")
    parser.add_argument("--usd-inr", type=float, default=85.0)
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db)
    try:
        if args.since:
            since = date.fromisoformat(args.since)
        else:
            first = conn.execute("SELECT MIN(entry_time) FROM agentic_shadow_trades").fetchone() if _table_exists(conn, "agentic_shadow_trades") else None
            first_ist = to_ist(first[0]) if first and first[0] else None
            if first_ist is None:
                print("No shadow trades yet -- tick 'Run the rewritten prompts as a paper-only shadow' on Agentic AI > Settings.")
                costs = prompt_costs(conn, date.today() - timedelta(days=30), args.input_price, args.output_price, args.usd_inr)
                if costs:
                    print_report([], [], 0, date.today() - timedelta(days=30), costs)
                return 0
            since = first_ist.date()
        current = load_current(conn, since)
        shadow, open_shadow = load_shadow(conn, since)
        costs = prompt_costs(conn, since, args.input_price, args.output_price, args.usd_inr)
        print_report(current, shadow, open_shadow, since, costs)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
