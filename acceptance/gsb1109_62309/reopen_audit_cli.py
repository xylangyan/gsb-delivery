#!/usr/bin/env python3
"""Fresh-process reopen auditor for the GSB1109-PERSONAL-62309 handover.

Runs ``ezdxf.readfile`` on a delivered DXF (a true re-parse from disk),
runs the ezdxf audit and checks every archived page manifest against the
reopened document: entity ownership, group member order, forward 340
pointers and reactor back links. Prints a JSON report and exits nonzero
when any check fails.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ezdxf.assembly import audit_handover_file  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: reopen_audit_cli.py <dxf> [--archive DIR]", file=sys.stderr)
        return 2
    dxf_path = args[0]
    archive_dir = None
    if "--archive" in args:
        archive_dir = args[args.index("--archive") + 1]
    report = audit_handover_file(dxf_path, archive_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
