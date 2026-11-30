#!/usr/bin/env python3
"""Versioned prefix dictionary for quote approvals.

Demonstrates why approvals must persist the dictionary version together with
the matched prefix and internal id, and how old audits stay reviewable after
the MARISA dictionary is rebuilt.

Run with:

    python examples/versioned_prefix_catalog.py
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from marisa_catalog import (
    AuditService,
    VersionedPrefixCatalog,
    REASON_RANGE_PAUSED,
)


def main() -> None:
    workdir = Path(tempfile.mkdtemp(prefix="prefix-catalog-"))
    catalog = VersionedPrefixCatalog(workdir / "dict")
    audit = AuditService(catalog, workdir / "approvals.jsonl")

    # First dictionary: P, PA, PA7 with stable, caller-owned business numbers.
    catalog.publish(
        "dict-v1",
        [("P", 1001), ("PA", 2002), ("PA7", 7007)],
    )
    old_window = catalog.open_window("dict-v1")
    approval = audit.record_approval("PA72", window=old_window, approval_id="OLD-1")
    print("approved under dict-v1:", approval["prefix"], approval["business_no"])

    # Rebuilt dictionary: PA7 removed, PB added, and an earlier key inserted so
    # the surviving prefixes' internal ids change.
    catalog.publish(
        "dict-v2",
        [("P", 1001), ("P0", 9009), ("PA", 2002), ("PB", 8008)],
    )

    # The in-flight batch keeps its original mapping through its own window.
    in_flight = old_window.resolve("PA72")
    print("in-flight old batch:  ", in_flight.prefix, in_flight.business_no)
    old_window.close()

    # New orders follow the new effective rules (longest prefix is now PA).
    current = catalog.resolve("PA72")
    print("new order under dict-v2:", current.prefix, current.business_no)

    # The historical audit still explains it originally matched PA7.
    reviewed = audit.review("OLD-1")
    print("re-audited OLD-1:      ", reviewed.version, reviewed.prefix, reviewed.business_no)

    # A version that pauses the whole PA range: P stays active but cannot be
    # used as a bottom-level fallback for PA details.
    catalog.publish(
        "dict-v3",
        [("P", 1001), ("PA", 2002), ("PB", 8008)],
        paused=["PA"],
    )
    blocked = catalog.resolve("PA72")
    print("paused PA detail:      ", blocked.reason, "via", blocked.prefix)
    assert blocked.reason == REASON_RANGE_PAUSED
    print("still-active P detail: ", catalog.resolve("P999").prefix)


if __name__ == "__main__":
    main()
