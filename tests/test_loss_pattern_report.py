from __future__ import annotations

import csv
import io

from scripts.loss_pattern_report import (
    MIN_BUCKET_LIVE,
    Row,
    _index_from_strategy,
    _parse_entry_hm,
    _parse_float,
    _time_window,
    analyze_dimension,
    bootstrap_ci_mean_diff,
    giveback_summary,
    load_rows,
)

HEADER = [
    "Strategy", "Origin", "Entry Time (IST)", "Exit Time (IST)", "Duration",
    "Signal", "Strike", "Entry", "Capital Invested (Rs)", "Exit", "P&L %", "P&L (Rs)",
    "Result", "Status", "Mode", "Est. Cost (Rs)", "Net P&L (Rs)",
    "Exit Reason", "SL Mode", "SL %", "Target %",
    "MFE %", "MAE %", "Premium High (stored)", "Premium Low (stored)",
    "AI Confidence", "AI Reasoning",
]


def _row(**overrides) -> dict:
    base = {
        "Strategy": "Autonomous AI - Bank Nifty",
        "Origin": "AUTONOMOUS_AI",
        "Entry Time (IST)": "15-Nov-2026 11:05 AM IST",
        "Exit Time (IST)": "15-Nov-2026 11:35 AM IST",
        "Duration": "30m",
        "Signal": "BUY_CE",
        "Strike": "57800",
        "Entry": "100",
        "Capital Invested (Rs)": "3500",
        "Exit": "95",
        "P&L %": "-5.00",
        "P&L (Rs)": "-175",
        "Result": "LOSS",
        "Status": "CLOSED",
        "Mode": "PAPER",
        "Est. Cost (Rs)": "8",
        "Net P&L (Rs)": "-183",
        "Exit Reason": "STOPLOSS",
        "SL Mode": "FIXED",
        "SL %": "5",
        "Target %": "10",
        "MFE %": "0.50",
        "MAE %": "-5.00",
        "Premium High (stored)": "",
        "Premium Low (stored)": "",
        "AI Confidence": "0.70",
        "AI Reasoning": "",
    }
    base.update(overrides)
    return base


def _write_csv(path, rows: list[dict]) -> None:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=HEADER)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    path.write_text(buffer.getvalue())


def test_load_rows_filters_by_origin_prefix_and_closed_status(tmp_path):
    p = tmp_path / "export.csv"
    _write_csv(p, [
        _row(Origin="AUTONOMOUS_AI", Status="CLOSED"),
        _row(Origin="AGENTIC_AI", Status="CLOSED"),
        _row(Origin="SIGNAL", Status="CLOSED"),
        _row(Origin="AUTONOMOUS_AI", Status="OPEN"),
    ])
    rows = load_rows(str(p), ("AUTONOMOUS_AI", "AGENTIC_AI"))
    assert len(rows) == 2
    assert {r.origin for r in rows} == {"AUTONOMOUS_AI", "AGENTIC_AI"}


def test_load_rows_skips_rows_with_no_pnl_percent(tmp_path):
    p = tmp_path / "export.csv"
    _write_csv(p, [_row(**{"P&L %": ""})])
    rows = load_rows(str(p), ("AUTONOMOUS_AI",))
    assert rows == []


def test_index_from_strategy_splits_on_dash():
    assert _index_from_strategy("Autonomous AI - Bank Nifty") == "Bank Nifty"
    assert _index_from_strategy("Agentic AI - Nifty 50") == "Nifty 50"
    assert _index_from_strategy("No dash here") == "UNKNOWN"


def test_direction_parsed_from_signal(tmp_path):
    p = tmp_path / "export.csv"
    _write_csv(p, [_row(Signal="BUY_CE"), _row(Signal="BUY_PE"), _row(Signal="WEIRD")])
    rows = load_rows(str(p), ("AUTONOMOUS_AI",))
    assert [r.direction for r in rows] == ["CE", "PE", "UNKNOWN"]


def test_parse_entry_hm_and_time_window_boundaries():
    assert _parse_entry_hm("15-Nov-2026 10:29 AM IST") == (10, 29)
    assert _parse_entry_hm("15-Nov-2026 02:15 PM IST") == (14, 15)
    assert _parse_entry_hm("") is None
    assert _parse_entry_hm("garbage") is None

    assert _time_window((10, 29)) == "pre-10:30"
    assert _time_window((10, 30)) == "10:30-13:30"
    assert _time_window((13, 29)) == "10:30-13:30"
    assert _time_window((13, 30)) == "13:30-14:30"
    assert _time_window((14, 29)) == "13:30-14:30"
    assert _time_window((14, 30)) == "post-14:30"
    assert _time_window(None) == "UNKNOWN"


def test_parse_float_handles_blank_and_malformed():
    assert _parse_float("") is None
    assert _parse_float(None) is None
    assert _parse_float("not-a-number") is None
    assert _parse_float("12.5") == 12.5


def test_analyze_dimension_partitions_by_predicate_not_value_equality():
    # Two rows identical in every field except exit_reason -- a value-equality
    # partition would misclassify one of them; a predicate partition can't.
    rows = [
        Row("AUTONOMOUS_AI", "s", "Bank Nifty", "CE", "STOPLOSS", "LOSS", -5.0, 0.5, 0.7, "UNKNOWN"),
        Row("AUTONOMOUS_AI", "s", "Bank Nifty", "CE", "TARGET", "WIN", 10.0, 10.0, 0.7, "UNKNOWN"),
    ]
    results = analyze_dimension("exit_reason", rows, lambda r: r.exit_reason)
    by_label = {r.label: r for r in results}
    assert by_label["exit_reason=STOPLOSS"].n == 1
    assert by_label["exit_reason=TARGET"].n == 1
    assert by_label["exit_reason=STOPLOSS"].mean_pnl == -5.0
    assert by_label["exit_reason=TARGET"].mean_pnl == 10.0


def test_bucket_below_trust_minimum_gets_no_ci():
    rows = [Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -5.0, 0.0, 0.7, "UNKNOWN") for _ in range(5)]
    rows += [Row("A", "s", "idx", "PE", "TARGET", "WIN", 10.0, 10.0, 0.7, "UNKNOWN") for _ in range(5)]
    results = analyze_dimension("direction", rows, lambda r: r.direction)
    for r in results:
        assert r.ci is None
        assert r.trust_minimum_met is False


def test_bucket_at_or_above_trust_minimum_gets_a_ci():
    bucket = [Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -5.0, 0.0, 0.7, "UNKNOWN") for _ in range(MIN_BUCKET_LIVE)]
    rest = [Row("A", "s", "idx", "PE", "TARGET", "WIN", 10.0, 10.0, 0.7, "UNKNOWN") for _ in range(MIN_BUCKET_LIVE)]
    results = analyze_dimension("direction", bucket + rest, lambda r: r.direction)
    for r in results:
        assert r.ci is not None
        assert r.trust_minimum_met is True


def test_bootstrap_ci_detects_a_real_synthetic_gap():
    bucket = [-10.0] * 30
    rest = [5.0] * 30
    ci = bootstrap_ci_mean_diff(bucket, rest)
    assert ci is not None
    lo, hi = ci
    assert hi < 0  # bucket is reliably worse than rest


def test_bootstrap_ci_is_none_on_empty_input():
    assert bootstrap_ci_mean_diff([], [1.0, 2.0]) is None
    assert bootstrap_ci_mean_diff([1.0, 2.0], []) is None


def test_giveback_summary_splits_never_confirmed_vs_real_giveback():
    rows = [
        Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -5.0, 0.5, None, "UNKNOWN"),   # never confirmed
        Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -8.0, 9.0, None, "UNKNOWN"),   # real giveback
        Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -2.0, 3.0, None, "UNKNOWN"),   # in between
        Row("A", "s", "idx", "CE", "TARGET", "WIN", 10.0, 10.0, None, "UNKNOWN"),     # a win, excluded
        Row("A", "s", "idx", "CE", "STOPLOSS", "LOSS", -1.0, None, None, "UNKNOWN"),  # no MFE recorded
    ]
    gb = giveback_summary(rows)
    assert gb.losses == 4
    assert gb.losses_with_mfe == 3
    assert gb.never_confirmed == 1
    assert gb.gave_back_real_move == 1
    assert gb.confirmed_but_lost == 1
    assert gb.mean_mfe_on_giveback == 9.0


def test_giveback_summary_handles_zero_losses():
    rows = [Row("A", "s", "idx", "CE", "TARGET", "WIN", 10.0, 10.0, None, "UNKNOWN")]
    gb = giveback_summary(rows)
    assert gb.losses == 0
    assert gb.losses_with_mfe == 0
    assert gb.never_confirmed == 0
