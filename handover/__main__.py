"""
End-to-end demo of the handover reconstruction: python -m handover
"""

from __future__ import annotations

import tempfile

from .model import BlockRef, CandidateBlock, MirrorSheet, Receipt, block_markers_ok
from .scenario import (
    block_span_template,
    handover_template,
    mirror_sheets,
    receipt_right_90,
)
from .solver import Warehouse, build_ledger, solve
from .witness import deliver_witnesses


def _fmt_cells(result, period):
    options = result.cell_options()
    out = []
    for (p, cell), states in sorted(options.items()):
        if p != period:
            continue
        label = "left" if cell == 0 else "right"
        if len(states) == 1:
            state = next(iter(states))
            text = f"active={state.active} value={state.value}"
        else:
            text = "pending: " + " | ".join(
                f"active={s.active} value={s.value}" for s in sorted(
                    states, key=lambda s: (not s.active, s.value or 0.0)
                )
            )
        out.append(f"    cell {label}: {text}")
    return "\n".join(out)


def main() -> None:
    template = handover_template()
    sheets = mirror_sheets(template)
    print(f"original factual fingerprint: {template.factual_fingerprint()[:16]}...")

    print("\n== stage 1: no receipts yet ==")
    result = solve(template, sheets)
    print(f"legal completions: {sorted(sorted(c.sheets) for c in result.legal)}")
    print("period 1 (pressure 70, position undetermined):")
    print(_fmt_cells(result, 0))
    with tempfile.TemporaryDirectory() as directory:
        witnesses = deliver_witnesses(template, result, directory)
        for witness in witnesses:
            print(
                f"  witness {witness.path.name}: sheets={sorted(witness.sheets)},"
                " rechecked segment-by-segment with standard resfo"
            )

    print("\n== stage 2: receipt 'period 2, right cell = 90' warehoused ==")
    warehouse = Warehouse(template, sheets)
    result = warehouse.warehouse_receipt(receipt_right_90())
    print(f"legal completions: {sorted(sorted(c.sheets) for c in result.legal)}")
    print("period 1 (original bytes unchanged):")
    print(_fmt_cells(result, 0))
    print("period 2:")
    print(_fmt_cells(result, 1))
    print(f"periods re-judged on warehousing: {sorted(warehouse.last_recomputed)}")

    print("\n== source ledger (MESS vs zero-length REAL stay distinct) ==")
    for entry in build_ledger(template, sheets):
        print(
            f"  rec {entry.record} {entry.keyword!r} type={entry.type_str!r}"
            f" len={entry.length} source={entry.source}"
        )

    print("\n== counterexample: same-size block from another period ==")
    span_template, lost_block = block_span_template()
    donor = span_template.records[3].blocks[1]
    print(
        f"  donor markers ok: {block_markers_ok(donor)},"
        f" size matches hole: {len(donor) == span_template.holes()[BlockRef(1, 1)].size}"
    )
    wild = MirrorSheet("WILD", (CandidateBlock(BlockRef(3, 1), donor),))
    rejected = solve(span_template, [wild])
    print(f"  wild graft accepted? {rejected.solvable} (uncovered: {rejected.uncovered_holes})")
    fix = MirrorSheet("FIX", (CandidateBlock(BlockRef(1, 1), lost_block),))
    print(f"  genuine same-segment cover accepted? {solve(span_template, [fix]).solvable}")

    print("\n== unsolvable case: conflicting supply sheets and receipts ==")
    receipts = [
        Receipt(1, 1, "value", 90.0),
        Receipt(1, 0, "value", 90.0),
    ]
    conflicted = solve(template, sheets, receipts)
    report = conflicted.conflict
    print(f"  conflicting sheets: {list(report.sheets)}")
    print(f"  receipts returned:  {list(report.receipts)}")


if __name__ == "__main__":
    main()
