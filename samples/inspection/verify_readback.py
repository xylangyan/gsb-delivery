#!/usr/bin/env python3
"""Read back the generated sample KMLs and verify every viewport/time case.

This does not regenerate the KML; run ``build_sample.py`` first (or run
``build_sample.py --verify-only`` after generating once).  Exits non-zero when
any check fails, so it can be used as a local acceptance gate.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
for path in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import scenario  # noqa: E402


def main() -> int:
    out_dir = scenario.DEFAULT_OUTPUT_DIR
    args = sys.argv[1:]
    if "--out" in args:
        out_dir = Path(args[args.index("--out") + 1])
    report = scenario.run_readback_checks(out_dir)
    report_path = out_dir / "readback_report.txt"
    report_path.write_text(report.format_text(), encoding="utf-8")
    print(report.format_text())
    print(f"\n报告已写入: {report_path}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
