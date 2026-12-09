#!/usr/bin/env python3
"""GSB1109-PERSONAL-62400 交付入口。

收件站用 pypeln 把原件送过几道检验：独立工单结清、每事件顺序与真实来源保留、
B 到齐即出件、A 撤回与已确认回条/撤回后旧回条状态分离、128 活跃窗口、
历史增长不抬高峰值内存、来源拖延/用户断开不影响其它工单办结。

用法：
    python solve.py                 # 运行 A/B/C 规范场景，报告写到 receiving_station_report/
    python solve.py --growth       # 运行 10x 历史增长内存探针
    python -m pytest tests/test_receiving_station.py -q
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from receiving_station.growth import run_growth_probe  # noqa: E402
from receiving_station.scenario import DEFAULT_REPORT_DIR, run_canonical_demo  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--growth":
        evidence = run_growth_probe(out_dir="receiving_station_growth")
        print("growth probe:", evidence["active_window"], "ratio=",
              round(evidence["traced_current_growth_ratio"], 3))
        return 0
    out_dir = argv[0] if argv and not argv[0].startswith("-") else DEFAULT_REPORT_DIR
    report = run_canonical_demo(out_dir)
    print("success:", report["success"])
    for oid, fact in report["orders"].items():
        print(f"  order {oid}: status={fact['status']} delivery={bool(fact['delivery'])}")
    if report["violations"]:
        print("violations:", report["violations"])
        return 1
    print(f"report: {pathlib.Path(out_dir) / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
