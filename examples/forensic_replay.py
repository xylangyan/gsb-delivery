#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 GSB1109-PERSONAL-59919
#
# SPDX-License-Identifier: Apache-2.0

"""Narrated offline forensic replay demo for GSB1109-PERSONAL-59919.

Runs the canonical 小样 (Date seconds 100, max-age 10, no ETag; checks at
recorded 105 ``min-fresh=6`` and 112 ``max-age=30``; clock offset in [-3, 3]),
the ``no-cache`` and saved-ETag contrasts, and the three verdict modes.

Usage::

    python examples/forensic_replay.py
    python examples/forensic_replay.py --json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cachecontrol.forensics import (  # noqa: E402
    analyze_check,
    build_sample_package,
    build_showcase_package,
    render_sample_report,
    render_verdict,
)


def main() -> int:
    if "--json" in sys.argv:
        payload = {
            "bare_c2": analyze_check(build_sample_package("bare"), "C2").to_dict(),
            "no_cache_c2": analyze_check(build_sample_package("no-cache"), "C2").to_dict(),
            "etag_c1": analyze_check(build_sample_package("etag"), "C1").to_dict(),
            "determined_c1": analyze_check(build_showcase_package("determined"), "C1").to_dict(),
            "ambiguous_c2": analyze_check(build_showcase_package("ambiguous"), "C2").to_dict(),
            "conflict_c1": analyze_check(build_showcase_package("conflict"), "C1").to_dict(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    for variant in ("bare", "no-cache", "etag"):
        print(render_sample_report(variant))
        print("\n" + "=" * 118 + "\n")

    for case, check in (
        ("determined", "C1"),
        ("ambiguous", "C2"),
        ("conflict", "C1"),
    ):
        verdict = analyze_check(build_showcase_package(case), check)
        print(f"### Verdict showcase: {case} (target {check})\n")
        print(render_verdict(verdict))
        print("\n" + "=" * 118 + "\n")

    print("File-driven workflow:")
    print("  python -m cachecontrol.forensics analyze examples/forensic_sample_bare.json C2")
    print("  python -m cachecontrol.forensics machine examples/forensic_sample_bare.json WORKER-01")
    print("  python -m cachecontrol.forensics entity examples/forensic_sample_bare.json O-SAMPLE-1")
    print("  python -m cachecontrol.forensics diverge examples/forensic_sample_bare.json WORKER-01 -2 -1")
    print("  python -m cachecontrol.forensics crosscheck examples/forensic_sample_bare.json WORKER-01")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
