#!/usr/bin/env python3
"""Run the sea-survey calibration-board selection scenario end to end.

Builds the manifest / cold-store / R-tree directory fixtures under
``scenario_data/<profile>/``, runs the exact lazy sweep for the four narrative
stages, and writes ``output/report.md``, ``output/report.json``,
``output/answers.json`` and ``output/checks.json``.

Exit code 0 means every prompt-derived acceptance check passes.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sea_calib.report import write_outputs  # noqa: E402
from sea_calib.runner import run_all  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT), help="workspace root")
    parser.add_argument("--data-dir", default=None, help="fixture root (default: <root>/scenario_data)")
    parser.add_argument("--out-dir", default=None, help="report output dir (default: <root>/output)")
    parser.add_argument(
        "--backend",
        choices=("auto", "rtree", "pure"),
        default="auto",
        help="directory backend: auto uses the real R-tree when libspatialindex loads",
    )
    args = parser.parse_args(argv)

    root = Path(args.root)
    data_root = Path(args.data_dir) if args.data_dir else root / "scenario_data"
    out_dir = Path(args.out_dir) if args.out_dir else root / "output"

    reports = run_all(root, data_root=data_root, backend=args.backend)
    written = write_outputs(reports, out_dir)
    checks = written["checks"]

    print("== 海测校准板选择：四阶段运行完成 ==")
    for report in reports:
        backend = report.result.backend
        reads = report.result.cold_successful_reads
        print(
            f"- {report.profile}: backend={backend}, "
            f"cold_reads={reads}, transitions={len(report.result.transitions)}, "
            f"undecided={len(report.result.uncertainties)}"
        )

    answers = written["answers"]["profiles"]
    s1 = answers["stage1_baseline"]
    print(
        f"[阶段一] 切换横坐标 {s1['expected_switch_x']} "
        f"(精确 {s1['switch_exact']})；边界点归属 2.6->{s1['boundary_point_holders']['2.6']}, "
        f"7.4->{s1['boundary_point_holders']['7.4']}；诱饵404读取={s1['decoy_was_cold_fetched']}"
    )
    s2 = answers["stage2_locked"]
    print(f"[阶段二] 批准边界过渡点 {s2['transitions_at']}；x=4->{s2['point_holders']['4']}, x=6->{s2['point_holders']['6']}")
    s3 = answers["stage3_renumber_twin"]
    print(
        f"[阶段三] x=5 使用原编号 {s3['point_x5_used_orig_id']} "
        f"(并列 {s3['point_x5_tie_orig_ids']})；邻点 4.99->{s3['holders_around_x5']['4.99']}, "
        f"5.01->{s3['holders_around_x5']['5.01']}"
    )
    final = answers["final_live"]
    print(
        f"[阶段四] 不可读板 {final['unreadable_orig_id']}，可能改变范围 {final['undecided_ranges']}；"
        f"x=9 状态={final['point_x9_status']}，暂定={final['point_x9_provisional_used_orig_id']}"
    )

    failures = [check for check in checks if not check["pass"]]
    passed = sum(check["pass"] for check in checks)
    print(f"核对项 {passed}/{len(checks)} 通过；报告写入 {out_dir / 'report.md'}")
    if failures:
        print("失败核对项：", file=sys.stderr)
        for check in failures:
            print(f"  - {check['check']}: expected={check['expected']!r} actual={check['actual']!r}",
                  file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
