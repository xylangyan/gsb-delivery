#!/usr/bin/env python3
# encoding: utf-8
"""
One-command verification for the GSB1109-PERSONAL-62336 inspection
signature-chain deliverable.

Run with the project virtualenv::

    .venv/bin/python verify_inspection.py

Options::

    .venv/bin/python verify_inspection.py --output output/gsb_verify
    .venv/bin/python verify_inspection.py --skip-native   # fast functional check

The script builds the deterministic 102,842-edge / 5,000-observation world,
runs 20 incremental signature-correction rounds (including the tail-sign
merge-source change and the two-gate same-observation competition), checks
per-signature feasibility, verifies the hash-chained receipt ledger and
replays the final path from the persisted receipts/world.  It enforces the
"< 5 full native rematches" time budget and the 128 MiB extra-peak memory
budget and exits non-zero if any acceptance check fails.
"""
from leuvenmapmatching.inspection.verify import main


if __name__ == "__main__":
    raise SystemExit(main())
