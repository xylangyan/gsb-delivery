"""Terminal entry point for the historical backtest.

Usage (from the repository root):

    .venv/bin/python -m backtest.run_backtest run
    .venv/bin/python -m backtest.run_backtest perf

`run` backtests the same 512 signals and simulated fills against
the published sheet (v1) and the corrected sheet (v2), then applies
the lunch erratum (v2e) and reopens the old published sheet as-is.
It writes per-version fill attribution, per-trading-day cumulative
results, a reconciliation, an independent full-session verification
and a report under ``backtest/results/``.

`perf` measures cumulative query time and peak memory of the fast
engine against per-window independent queries over 5, 10 and 20
year calendars in separate processes.
"""

import argparse
import json
import resource
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

from backtest.calendars import CALENDAR_END, get_calendar
from backtest.engine import ONE_MINUTE_NS, BaselineEngine, FastEngine
from backtest.signals import N_SIGNALS, SEED, generate_signals
from backtest.verify import verify_version

RESULTS_DIR = Path(__file__).parent / "results"
VERSIONS = ("v1", "v2", "v2e")
NY = "America/New_York"


def _ny(ns: int | None) -> str | None:
    if ns is None:
        return None
    return pd.Timestamp(ns, tz="UTC").tz_convert(NY).isoformat()


def run_version(
    version: str, signals: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    """Backtest all signals and fills against one sheet version.

    Returns
    -------
    tuple
        (fills, daily, query_seconds): per-fill attribution,
        per-trading-day cumulative fill counts, and the cumulative
        time the fast engine spent answering window queries.
    """
    cal = get_calendar(version)
    engine = FastEngine(cal)
    rows = []
    query_seconds = 0.0
    for signal in signals.itertuples():
        start_ns = signal.window_start.value
        end_incl_ns = start_ns + ONE_MINUTE_NS
        t0 = time.perf_counter()
        minutes = engine.window_minutes(start_ns, end_incl_ns)
        query_seconds += time.perf_counter() - t0

        effective = engine.first_trading_minute(signal.signal_ts.value)
        if effective is None:
            signal_status, effective_ns = "unreachable", None
        else:
            effective_ns = effective[0]
            on_time = effective_ns == signal.signal_ts.value
            signal_status = "on-time" if on_time else "delayed"

        booking = engine.book_fill(signal.fill_ts.value)
        rows.append(
            {
                "fill_id": "F" + signal.signal_id[1:],
                "signal_id": signal.signal_id,
                "edge_case": signal.edge_case,
                "signal_ts": signal.signal_ts.isoformat(),
                "window_trading_minutes": len(minutes),
                "signal_status": signal_status,
                "effective_signal_minute": _ny(effective_ns),
                "fill_ts": signal.fill_ts.isoformat(),
                "fill_status": booking.status,
                "session": booking.session,
                "bar_start": _ny(booking.bar_start_ns),
                "bar_end": _ny(booking.bar_end_ns),
                "error": booking.error,
            }
        )
    fills = pd.DataFrame(rows)
    booked = fills[fills["fill_status"] == "booked"]
    daily = (
        booked.groupby("session").size().rename("fills").reset_index()
    )
    daily["cumulative_fills"] = daily["fills"].cumsum()
    return fills, daily, query_seconds


def reconcile(
    signals: pd.DataFrame, fills_by_version: dict[str, pd.DataFrame]
) -> pd.DataFrame:
    """Align per-fill attribution across sheet versions."""
    merged = signals[["signal_id", "edge_case", "fill_ts"]].copy()
    merged["fill_ts"] = merged["fill_ts"].astype(str)
    for version, fills in fills_by_version.items():
        cols = fills[["signal_id", "fill_status", "session", "bar_start"]]
        cols = cols.rename(
            columns={
                "fill_status": f"status_{version}",
                "session": f"session_{version}",
                "bar_start": f"bar_{version}",
            }
        )
        merged = merged.merge(cols, on="signal_id")
    for left, right, flag in (
        ("v1", "v2", "differs_v1_v2"),
        ("v2", "v2e", "differs_v2_v2e"),
    ):
        merged[flag] = (
            (merged[f"status_{left}"] != merged[f"status_{right}"])
            | (merged[f"session_{left}"] != merged[f"session_{right}"])
            | (merged[f"bar_{left}"] != merged[f"bar_{right}"])
        )
    return merged


def measure_window_queries(
    cal, engine_name: str, signals: pd.DataFrame
) -> tuple[float, int]:
    """Cumulative seconds to resolve all signal windows.

    Returns
    -------
    tuple
        (cumulative_query_seconds, windows_with_trading_minutes).
        For the fast engine the schedule-view construction is
        included. For the baseline the first `minutes_in_range`
        call materializes the minute bars of the whole calendar.
    """
    windows = [
        (s.window_start, s.window_start + pd.Timedelta(minutes=1))
        for s in signals.itertuples()
    ]
    cumulative = 0.0
    nonempty = 0
    if engine_name == "fast":
        t0 = time.perf_counter()
        engine = FastEngine(cal)
        cumulative += time.perf_counter() - t0
        for start, end_incl in windows:
            t0 = time.perf_counter()
            result = engine.window_minutes(start.value, end_incl.value)
            cumulative += time.perf_counter() - t0
            nonempty += bool(result)
    else:
        engine = BaselineEngine(cal)
        for start, end_incl in windows:
            t0 = time.perf_counter()
            try:
                result = engine.window_minutes(start, end_incl)
            except Exception:
                result = []
            cumulative += time.perf_counter() - t0
            nonempty += bool(result)
    return cumulative, nonempty


def _measure(args: argparse.Namespace) -> int:
    end = pd.Timestamp(CALENDAR_END)
    start = (end - pd.DateOffset(years=args.years)).date().isoformat()
    cal = get_calendar("v2", start=start, end=CALENDAR_END)
    signals = generate_signals()
    seconds, nonempty = measure_window_queries(cal, args.engine, signals)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != "darwin":
        peak *= 1024  # Linux reports KiB, macOS reports bytes
    print(
        json.dumps(
            {
                "engine": args.engine,
                "years": args.years,
                "query_seconds": seconds,
                "windows_with_minutes": nonempty,
                "peak_rss_bytes": peak,
            }
        )
    )
    return 0


def cmd_perf(_args: argparse.Namespace) -> int:
    """Measure query time and peak memory across calendar spans."""
    rows = []
    for years in (5, 10, 20):
        for engine in ("baseline", "fast"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "backtest.run_backtest",
                    "_measure",
                    "--engine",
                    engine,
                    "--years",
                    str(years),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rows.append(json.loads(proc.stdout.strip()))
    frame = pd.DataFrame(rows)
    frame["peak_rss_mb"] = frame["peak_rss_bytes"] / 2**20
    RESULTS_DIR.mkdir(exist_ok=True)
    frame.to_csv(RESULTS_DIR / "performance.csv", index=False)

    pivot_t = frame.pivot(index="years", columns="engine", values="query_seconds")
    pivot_m = frame.pivot(index="years", columns="engine", values="peak_rss_mb")
    print("Cumulative query seconds for 512 two-minute windows:")
    print(pivot_t.round(4).to_string())
    print("\nPeak RSS (MB) of the query process:")
    print(pivot_m.round(1).to_string())

    ratio = pivot_t.loc[20, "fast"] / pivot_t.loc[20, "baseline"]
    print(f"\n20y fast/baseline query-time ratio: {ratio:.3f}")
    if ratio >= 0.5:
        print("FAIL: fast engine is not below half of the baseline.")
        return 1
    fast_growth = pivot_m.loc[20, "fast"] - pivot_m.loc[5, "fast"]
    base_growth = pivot_m.loc[20, "baseline"] - pivot_m.loc[5, "baseline"]
    print(f"Peak RSS growth 5y -> 20y: fast {fast_growth:+.1f} MB, "
          f"baseline {base_growth:+.1f} MB")
    if fast_growth > 16:
        print("FAIL: fast-engine peak memory grows with unused bars.")
        return 1
    print("OK: fast engine is below half the baseline query time and "
          "its peak memory does not grow with unused period bars.")
    return 0


def _fmt_counts(fills: pd.DataFrame) -> dict[str, int]:
    return {
        "booked": int((fills["fill_status"] == "booked").sum()),
        "error": int((fills["fill_status"] == "error").sum()),
        "delayed": int((fills["signal_status"] == "delayed").sum()),
        "on_time": int((fills["signal_status"] == "on-time").sum()),
        "unreachable": int((fills["signal_status"] == "unreachable").sum()),
    }


def cmd_run(_args: argparse.Namespace) -> int:
    """Run both phases, verify, and write all results."""
    RESULTS_DIR.mkdir(exist_ok=True)
    signals = generate_signals()
    signals.to_csv(RESULTS_DIR / "signals.csv", index=False)

    fills_by_version: dict[str, pd.DataFrame] = {}
    daily_by_version: dict[str, pd.DataFrame] = {}
    query_seconds: dict[str, float] = {}

    # Phase 1: backtest the two published sheets.
    for version in ("v1", "v2"):
        fills, daily, seconds = run_version(version, signals)
        fills_by_version[version] = fills
        daily_by_version[version] = daily
        query_seconds[version] = seconds

    # Phase 2: apply the lunch erratum; reopen the old sheet as-is.
    fills, daily, seconds = run_version("v2e", signals)
    fills_by_version["v2e"] = fills
    daily_by_version["v2e"] = daily
    query_seconds["v2e"] = seconds
    rerun_fills, rerun_daily, _ = run_version("v1", signals)
    pd.testing.assert_frame_equal(fills_by_version["v1"], rerun_fills)
    pd.testing.assert_frame_equal(daily_by_version["v1"], rerun_daily)
    rerun_identical = True

    for version, fills in fills_by_version.items():
        fills.to_csv(RESULTS_DIR / f"fills_{version}.csv", index=False)
        daily_by_version[version].to_csv(
            RESULTS_DIR / f"daily_{version}.csv", index=False
        )
    rerun_fills.to_csv(RESULTS_DIR / "fills_v1_rerun.csv", index=False)

    recon = reconcile(signals, fills_by_version)
    recon.to_csv(RESULTS_DIR / "reconciliation.csv", index=False)

    # Independent verification with full sessions.
    verification = []
    for version in VERSIONS:
        frame = verify_version(get_calendar(version), signals)
        frame.insert(0, "version", version)
        verification.append(frame)
    verification = pd.concat(verification, ignore_index=True)
    verification["match"] = (
        verification["window_match"] & verification["fill_match"]
    )
    verification.to_csv(RESULTS_DIR / "verification.csv", index=False)
    n_verified = int(verification["match"].sum())

    # Query-time comparison on the 20-year corrected sheet.
    cal = get_calendar("v2")
    baseline_seconds, _ = measure_window_queries(cal, "baseline", signals)
    fast_seconds, _ = measure_window_queries(cal, "fast", signals)
    ratio = fast_seconds / baseline_seconds

    report = _build_report(
        signals,
        fills_by_version,
        daily_by_version,
        recon,
        verification,
        n_verified,
        rerun_identical,
        query_seconds,
        baseline_seconds,
        fast_seconds,
    )
    (RESULTS_DIR / "report.md").write_text(report, encoding="utf-8")
    print(report)

    ok = n_verified == len(verification) and ratio < 0.5
    print(
        f"\nverification: {n_verified}/{len(verification)} windows+fills "
        f"match the independent full-session check; "
        f"query-time ratio fast/baseline: {ratio:.3f}"
    )
    if not ok:
        print("FAIL")
        return 1
    print("OK")
    return 0


def _edge_case_lines(recon: pd.DataFrame) -> list[str]:
    lines = []
    for row in recon[recon["edge_case"] != "random"].itertuples():
        lines.append(
            f"| {row.signal_id} | {row.edge_case} | {row.fill_ts} "
            f"| {row.status_v1}:{row.session_v1}@{row.bar_v1} "
            f"| {row.status_v2}:{row.session_v2}@{row.bar_v2} "
            f"| {row.status_v2e}:{row.session_v2e}@{row.bar_v2e} |"
        )
    return lines


def _build_report(
    signals: pd.DataFrame,
    fills_by_version: dict[str, pd.DataFrame],
    daily_by_version: dict[str, pd.DataFrame],
    recon: pd.DataFrame,
    verification: pd.DataFrame,
    n_verified: int,
    rerun_identical: bool,
    query_seconds: dict[str, float],
    baseline_seconds: float,
    fast_seconds: float,
) -> str:
    lines = [
        "# 历史回测复盘报告",
        "",
        f"- 信号: {len(signals)} 个两分钟信号窗 (seed={SEED})，"
        "20 年日历 (2006-01-02 至 2025-12-31, America/New_York，"
        "跨 2007 年夏令时起点变更)",
        "- 版本: v1=当时发布的交易时刻 (09:30-16:00 连续)；"
        "v2=更正版 (午休 12:00-13:00 + 40 个 14:00 提前收盘)；"
        "v2e=更正版+午间勘误 (2016-07-01 起午休 11:30 开始)",
        "- 流程: 先回测 v1/v2 两版，再补午间勘误回测 v2e，"
        "旧发布单 v1 照原样重开",
        "",
        "## 各版入账结果",
        "",
        "| 版本 | 可走到的成交 | 入账失败 | 延后的信号 | 准时信号 | 查询累计耗时(s) |",
        "|---|---|---|---|---|---|",
    ]
    for version in VERSIONS:
        counts = _fmt_counts(fills_by_version[version])
        lines.append(
            f"| {version} | {counts['booked']} | {counts['error']} "
            f"| {counts['delayed']} | {counts['on_time']} "
            f"| {query_seconds[version]:.4f} |"
        )
    lines += [
        "",
        "按交易日的累计结果见 `daily_v1.csv` / `daily_v2.csv` / "
        "`daily_v2e.csv` (session, fills, cumulative_fills)。",
        "",
        "## 两版入账差异",
        "",
        f"- v1 与 v2 归属不同的成交: {int(recon['differs_v1_v2'].sum())} 笔",
        f"- v2 与 v2e 归属不同的成交 (午间勘误影响): "
        f"{int(recon['differs_v2_v2e'].sum())} 笔",
        "",
        "边界案例明细 (每格为 状态:交易日@栏起点):",
        "",
        "| 信号 | 案例 | 成交时刻 | v1 | v2 | v2e |",
        "|---|---|---|---|---|---|",
        *_edge_case_lines(recon),
        "",
        "说明:",
        "- lunch-fill: 成交落在午休内，v1 记到午间普通栏，"
        "v2/v2e 记到休市后的第一栏 (13:00 栏)。",
        "- early-close-cross: 成交落在提前收盘之后，v1 留在上一交易日，"
        "v2/v2e 跨入下一会话 (09:30 栏)。",
        "- calendar-end: 成交越过日历最后交易分钟，三版均报"
        "周期间隔越界错误。",
        "",
        "## 勘误与重开",
        "",
        f"- 午间勘误 (v2 -> v2e) 改变归属的成交: "
        f"{int(recon['differs_v2_v2e'].sum())} 笔",
        f"- 旧发布单照原样重开，结果与首次回测完全一致: {rerun_identical}",
        "",
        "## 独立核验 (相同版本、完整会话)",
        "",
        f"- {n_verified}/{len(verification)} 个信号窗+成交与完整会话"
        "独立核验一致 (session_minutes 全会话分钟 + trading_index "
        "两分钟周期栏 + minutes_window 越界报错逐字比对)",
        "",
        "## 性能",
        "",
        f"- 逐窗独立查询 (minutes_in_range, 首次调用物化整个档期"
        f"周期栏): {baseline_seconds:.4f}s",
        f"- 新版回测查询 (仅读日程表): {fast_seconds:.4f}s",
        f"- 比值: {fast_seconds / baseline_seconds:.3f} (< 0.5 要求)",
        "- 峰值内存不随没用到的周期栏数增长: 见 `performance.csv` "
        "(`python -m backtest.run_backtest perf`)",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    """Dispatch the backtest commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run both phases and write results")
    sub.add_parser("perf", help="measure query time and peak memory")
    measure = sub.add_parser("_measure", help=argparse.SUPPRESS)
    measure.add_argument("--engine", choices=["fast", "baseline"], required=True)
    measure.add_argument("--years", type=int, required=True)
    args = parser.parse_args()
    if args.command == "run":
        return cmd_run(args)
    if args.command == "perf":
        return cmd_perf(args)
    return _measure(args)


if __name__ == "__main__":
    sys.exit(main())
