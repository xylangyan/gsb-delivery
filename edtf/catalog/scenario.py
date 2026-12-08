"""Deterministic end-to-end scenario for the catalog planner."""

from __future__ import annotations

import json
from pathlib import Path

from edtf.catalog.store import CatalogStore


def build_scenario() -> dict:
    """A compact scenario covering the prompt's named edge cases."""

    signatures = [
        {"id": "S1", "edtf": "1500"},
        {"id": "S2", "edtf": "1501"},
        {"id": "S3", "edtf": "1500-02-29"},
        {"id": "S4", "edtf": "1502"},
        {"id": "S5", "edtf": "1502-02-29"},
        {"id": "S6", "edtf": "1503"},
    ]
    labels = [
        {
            "id": "L1",
            "signature": "S1",
            "edtf": "1500",
            "approvals": {"A": 1, "B": 2},
        },
        {
            "id": "L2",
            "signature": "S2",
            "edtf": "1501",
            "approvals": {"A": 2, "B": 1},
        },
        {
            "id": "L3",
            "signature": "S3",
            "edtf": "1500-02-29",
            "approvals": {"A": 3},
        },
        {
            "id": "L4",
            "signature": "S4",
            "edtf": "1502",
            "approvals": {"A": 4, "B": 3},
        },
        {
            "id": "L5",
            "signature": "S5",
            "edtf": "1502-02-29",
            "approvals": {"B": 4},
        },
        {
            "id": "L6",
            "signature": "S6",
            "edtf": "1503",
            "approvals": {"A": 5, "B": 5},
        },
    ]
    recipients = [
        {"id": "A", "scope": "1500-01-01/1503-12-31"},
        {"id": "B", "scope": "1500-01-01/1503-12-31"},
    ]
    return {
        "archive": {"start": "1500-01-01", "end": "1503-12-31"},
        "signatures": signatures,
        "labels": labels,
        "recipients": recipients,
    }


def _correction_id(index: int) -> int:
    return index + 1


def run_scenario(root: str | Path) -> dict:
    """Run the scenario and return the plans, history, and re-read products."""

    store = CatalogStore(root)
    store.init(build_scenario())
    initial = store.plan()

    # A late-arriving leap-day signature is outside the signed scope; the
    # planner must report the gap rather than silently claiming 1500-02-29.
    store.apply(
        {
            "id": _correction_id(0),
            "operations": [
                {
                    "op": "add_signature",
                    "signature": {"id": "S7", "edtf": "1504-02-29"},
                },
                {
                    "op": "add_label",
                    "label": {
                        "id": "L7",
                        "signature": "S7",
                        "edtf": "1504-02-29",
                        "approvals": {"A": 6},
                    },
                },
            ],
        }
    )

    # A revoked label for one recipient leaves a verifiable gap for that
    # recipient only; the other recipient still has a complete product.
    store.apply(
        {
            "id": _correction_id(1),
            "operations": [{"op": "revoke_label", "label": "L4", "recipients": ["B"]}],
        }
    )

    # The same original signature is valid for both recipients with different
    # label approval orders; verify the issued rows still round-trip.
    final = store.plan()
    output = store.read_output()
    return {
        "initial": initial,
        "final": final,
        "history": store.history(),
        "output": output,
    }


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    root = args[0] if args else "catalog-store"
    result = run_scenario(root)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
