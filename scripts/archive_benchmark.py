#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-62357 120,000-row correction experiment.

Builds the deterministic two-Define-XML-contract case, runs the full
as-received review, the three-batch incremental correction and a fresh
full corrected review, then prints measured equivalence and resource
evidence as JSON. Exit code 0 means every prompt guard holds:

* incremental output is byte-identical to the full corrected case;
* incremental new read volume is below one fifth of a full review;
* traced peak new allocation is at most 64 MiB.

Usage:
    python scripts/archive_benchmark.py [--rows 120000] [--work DIR] [--save FILE]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from odmlib.archive.incremental import run_correction_experiment


def main() -> int:
    parser = argparse.ArgumentParser(description="GSB1109-62357 archive correction benchmark")
    parser.add_argument("--rows", type=int, default=120_000)
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--work", default=os.path.join(os.getcwd(), ".archive_scratch", "bench-120k"))
    parser.add_argument("--save", default="", help="optional path to write the JSON result")
    args = parser.parse_args()

    result = run_correction_experiment(args.work, total_rows=args.rows, batch_size=args.batch_size)
    payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    print(payload)
    if args.save:
        os.makedirs(os.path.dirname(os.path.abspath(args.save)), exist_ok=True)
        with open(args.save, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
    return 0 if result["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
