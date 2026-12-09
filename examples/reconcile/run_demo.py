#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-62420 reconciliation scenario demo.

Usage (from the repository root)::

    .venv/bin/python examples/reconcile/run_demo.py [--workdir workdir/gsb62420-demo]

The curated inbox lives next to this script under ``inbox/``.  The runner writes
the full Markdown/JSON report, three reopenable sealed books, the impact closure
and the ten-fold archive locality evidence into the work directory.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from xbrl.reconcile.scenario import run_demo  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="XBRL 收件事实核对场景演示")
    parser.add_argument("--workdir", default=str(REPO_ROOT / "workdir" / "gsb1109-62420-demo"))
    parser.add_argument("--inbox", default=str(Path(__file__).resolve().parent / "inbox"))
    parser.add_argument("--scale-base", type=int, default=2000)
    args = parser.parse_args()

    evidence = run_demo(workdir=args.workdir, inbox=args.inbox, scale_base=args.scale_base)
    print(
        json.dumps(
            {
                "workdir": evidence["workdir"],
                "summary": evidence["summary"],
                "quarantined": [item["ticket_id"] for item in evidence["quarantine"]],
                "conflicts": [
                    {"cell": item["cell_key"], "sources": [source["ticket_id"] for source in item["sources"]]}
                    for item in evidence["conflicts"]
                ],
                "books": [
                    {"book_id": book["book_id"], "sealed": book["sealed_revision"], "verified": book["seal_verified"]}
                    for book in evidence["books"]
                ],
                "locality": [
                    {
                        "unrelated": run["unrelated_records"],
                        "index_total": run["index_total"],
                        "involved": run["involved_records"],
                        "scoped_rows": run["scoped_rows"],
                        "peak_mib": run["peak_memory_mib"],
                        "elapsed_ms": run["elapsed_ms"],
                    }
                    for run in evidence["locality"]["runs"]
                ],
                "artifacts": evidence["artifacts"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
