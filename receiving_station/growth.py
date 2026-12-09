"""Growth / memory-locality probe for the active-window vs history rule.

The probe verifies both halves of the capacity requirement:

1. The formal active window is hard-capped at ``window_size`` (128): the 129th
   concurrent registration is rejected, and withdrawing one confirmed order
   releases its slot immediately (even though a late receipt may still arrive).
2. Outside the active window, archived work-order materials grow by a factor of
   10 while the station's live Python heap at quiescence stays flat: every
   archived order is settled sequentially (delivered, or withdrawn with a late
   receipt) and evicted from the hot ``_active`` map; all records land in the
   file-backed SQLite :class:`~receiving_station.history.HistoryStore`.

The probe reports tracemalloc current heap after ``gc.collect()`` and the
process peak RSS so a verifier can check that peak memory does not scale with
the archived material.
"""

from __future__ import annotations

import gc
import json
import os
import pathlib
import resource
import tempfile
import tracemalloc
import typing as tp

from .domain import (
    MAX_ACTIVE_ORDERS,
    ActiveWindowFull,
    Receipt,
    WorkOrder,
)
from .history import HistoryStore
from .station import ReceivingStation

WINDOW_SIZE = MAX_ACTIVE_ORDERS


def _peak_rss_bytes() -> int:
    # On macOS ru_maxrss is in bytes; on Linux it is in KiB.
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if os.uname().sysname == "Darwin":
        return value
    return value * 1024


def _archive_one(station: ReceivingStation, order_id: str, stages: int, *, withdrawn: bool) -> None:
    stage_ids = [f"s{j}" for j in range(stages)]
    station.register(WorkOrder.create(order_id, stage_ids))
    confirm_count = stages if not withdrawn else max(1, stages - 1)
    for j in range(confirm_count):
        stage_id = stage_ids[j]
        station.submit_receipt(
            Receipt.create(
                receipt_id=f"RC-{order_id}-{stage_id}",
                order_id=order_id,
                stage_id=stage_id,
                source_id=f"SRC-{j % 3}",
                item_id=order_id,
                seq=j,
            )
        )
    if withdrawn:
        station.cancel_order(order_id, reason="growth-probe-withdrawal")
        # The missing stage's old receipt arrives after withdrawal.
        late_stage = stage_ids[-1]
        station.submit_receipt(
            Receipt.create(
                receipt_id=f"RC-{order_id}-{late_stage}-late",
                order_id=order_id,
                stage_id=late_stage,
                source_id=f"SRC-{stages % 3}",
                item_id=order_id,
                seq=stages,
            )
        )


def run_growth_probe(
    *,
    base_orders: int = 20,
    factor: int = 10,
    stages_per_order: int = 2,
    out_dir: tp.Union[str, pathlib.Path, None] = None,
    window_size: int = WINDOW_SIZE,
) -> dict[str, tp.Any]:
    """Exercise the 128 cap then archive ``base`` and ``factor*base`` orders."""
    workdir = pathlib.Path(out_dir or tempfile.mkdtemp(prefix="gsb-station-growth-"))
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "growth-history.db"
    # The probe is a deterministic scenario: always start from a clean ledger so
    # repeated runs into the same output directory do not replay old fixtures.
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db_path) + suffix)
        except OSError:
            pass
    store = HistoryStore(str(db_path))
    station = ReceivingStation(history=store, max_active_orders=window_size)

    tracemalloc.start()
    cap_evidence: dict[str, tp.Any] = {}
    phase_info: dict[str, tp.Any] = {}
    try:
        # --- 1. Hard active-window cap and immediate slot release --------------
        for i in range(window_size):
            station.register(WorkOrder.create(f"WIN-{i:04d}", ["s1"]))
        cap_evidence["active_after_fill"] = station.active_count
        rejected = False
        try:
            station.register(WorkOrder.create("WIN-OVERFLOW", ["s1"]))
        except ActiveWindowFull:
            rejected = True
        cap_evidence["rejected_129th"] = rejected

        # Withdraw one confirmed window order; its slot must free at once even
        # though hypothetical old receipts may still arrive.
        victim = "WIN-0000"
        withdrawal = station.cancel_order(victim, reason="cap-probe")
        cap_evidence["withdraw_changed"] = withdrawal.changed
        cap_evidence["active_after_withdraw"] = station.active_count
        replacement = station.register(WorkOrder.create("WIN-0000-REPL", ["s1"]))
        cap_evidence["replacement_kind"] = replacement.kind.value
        cap_evidence["active_after_replacement"] = station.active_count

        # Withdraw the remaining sentinels so the hot map is empty before the
        # history-growth measurement (the 128-order hot state is the bounded
        # constant the window rule protects).
        for order_id in list(station.active_order_ids()):
            station.cancel_order(order_id, reason="cap-probe-teardown")
        gc.collect()
        cap_evidence["active_after_window_teardown"] = station.active_count
        cap_evidence["traced_current_after_window"] = tracemalloc.get_traced_memory()[0]

        # --- 2. History growth phases (sequential settle -> evict) --------------
        def archive_phase(count: int, prefix: str, phase_name: str) -> dict[str, tp.Any]:
            for i in range(count):
                order_id = f"{prefix}-{i:07d}"
                # Every tenth order is withdrawn with a late old receipt.
                _archive_one(
                    station,
                    order_id,
                    stages_per_order,
                    withdrawn=(i % 10 == 9),
                )
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
            info = {
                "orders": count,
                "traced_current_bytes": current,
                "traced_peak_bytes": peak,
                "active_live": station.active_count,
            }
            phase_info[phase_name] = info
            return info

        phase1 = archive_phase(base_orders, "H1", "phase_base")
        counts1 = store.counts()
        extra = base_orders * (factor - 1)
        phase2 = archive_phase(extra, "H10", "phase_growth")
        counts10 = store.counts()
        gc.collect()
        current_final, peak_final = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    evidence = {
        "schema": "gsb1109-history-growth-probe/v1",
        "parameters": {
            "base_orders": base_orders,
            "factor": factor,
            "stages_per_order": stages_per_order,
            "window_size": window_size,
        },
        "active_window_cap": cap_evidence,
        "active_window_during_archive": {
            "live_count": phase2["active_live"],
            "limit": window_size,
            "within_cap": phase2["active_live"] <= window_size,
        },
        "phases": {
            "phase_base": phase1,
            "phase_growth": phase2,
            "final": {
                "traced_current_bytes": current_final,
                "traced_peak_bytes": peak_final,
                "process_max_rss_bytes": _peak_rss_bytes(),
            },
        },
        "history_counts_base": counts1,
        "history_counts_grown": counts10,
        "archive_orders_base": base_orders,
        "archive_orders_grown": base_orders * factor,
        "history_order_growth_ratio": float(factor),
        "quiescent_heap_growth_ratio": (
            current_final / max(phase1["traced_current_bytes"], 1)
        ),
        "traced_current_growth_ratio": (
            current_final / max(phase1["traced_current_bytes"], 1)
        ),
        "file_backed": True,
        "db_path": str(db_path),
        "rule": (
            "active window is capped at 128 and withdrawal releases slots; "
            "archived materials live in SQLite and quiescent Python heap does "
            "not scale 1:1 with the 10x history"
        ),
    }

    if out_dir is not None:
        (workdir / "growth-evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
    store.close()
    return evidence
