"""Targeted signature-correction experiment and its efficiency guards.

The experiment reproduces the task's scale contract end to end:

1. generate a case with ``total_rows`` rows (default 120,000) and three
   defective story batch signatures;
2. run the full as-received review, which builds the byte-offset index and
   per-batch shard cache;
3. apply the three corrected late signatures and run the incremental path,
   which reads only the three affected batch ranges;
4. run a fresh full review with the corrected ledger as the whole-case
   reference;
5. compare the deterministic outputs byte-for-byte and check the two
   resource bounds: incremental new reads below one fifth of a full review
   and traced peak new allocation at or below 64 MiB.
"""

from __future__ import annotations

import os
import resource
import tracemalloc
from dataclasses import asdict
from typing import Any, Optional

from .runner import compare_output_directories, run_streaming
from .scenario import STORY_BATCHES, build_scenario
from .sources import ReadMeter

READ_RATIO_LIMIT = 0.2
PEAK_MEMORY_LIMIT_BYTES = 64 * 1024 * 1024


def _rss_bytes() -> int:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if os.uname().sysname == "Darwin":
        return int(usage)
    return int(usage) * 1024


def run_correction_experiment(
    work_dir: str,
    *,
    total_rows: int = 120_000,
    batch_size: int = 200,
    case_dir: Optional[str] = None,
) -> dict[str, Any]:
    """Run the full A/B/C correction experiment and return measured evidence."""
    os.makedirs(work_dir, exist_ok=True)
    case_path = case_dir or os.path.join(work_dir, "case")
    spec = build_scenario(case_path, total_rows=total_rows, batch_size=batch_size)

    out_as_received = os.path.join(work_dir, "out_as_received")
    state_full = os.path.join(work_dir, "state_full")
    out_incremental = os.path.join(work_dir, "out_incremental")
    state_incremental = state_full
    out_full_corrected = os.path.join(work_dir, "out_full_corrected")
    state_corrected = os.path.join(work_dir, "state_corrected")

    meter_a = ReadMeter()
    result_a = run_streaming(
        case_path,
        out_as_received,
        state_dir=state_full,
        corrections_path=os.devnull,
        meter=meter_a,
    )

    meter_b = ReadMeter()
    tracemalloc.start()
    try:
        result_b = run_streaming(
            case_path,
            out_incremental,
            state_dir=state_incremental,
            targeted_batches=list(STORY_BATCHES),
            meter=meter_b,
        )
        current, peak_traced = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    peak_rss = _rss_bytes()

    meter_c = ReadMeter()
    result_c = run_streaming(
        case_path,
        out_full_corrected,
        state_dir=state_corrected,
        meter=meter_c,
    )

    equivalence = compare_output_directories(out_incremental, out_full_corrected)

    row_ratio = meter_b.row_bytes_read / meter_c.row_bytes_read if meter_c.row_bytes_read else 0.0
    total_ratio = meter_b.bytes_read / meter_c.bytes_read if meter_c.bytes_read else 0.0
    memory_ok = peak_traced <= PEAK_MEMORY_LIMIT_BYTES
    read_ok = row_ratio < READ_RATIO_LIMIT and total_ratio < READ_RATIO_LIMIT

    with open(result_c.report_path, "r", encoding="utf-8") as handle:
        import json

        corrected_report = json.load(handle)
    with open(os.path.join(case_path, "case.json"), "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    expected_counts = manifest["expected_status_counts_after_correction"]
    observed_counts = corrected_report["status_counts"]
    counts_match = all(
        observed_counts.get(status) == expected
        for status, expected in expected_counts.items()
    )
    corrected_batches_conformant = all(
        _batch_status(out_full_corrected, batch_id) == "conformant"
        for batch_id in STORY_BATCHES
    )

    checks = {
        "outputs_identical_to_full_case": equivalence["identical"],
        "read_ratio_below_one_fifth": read_ok,
        "peak_memory_within_64MiB": memory_ok,
        "expected_status_counts": counts_match,
        "three_corrected_batches_conformant": corrected_batches_conformant,
    }

    return {
        "question_id": "GSB1109-PERSONAL-62357",
        "scale": {
            "requested_total_rows": total_rows,
            "actual_rows": spec.row_count,
            "batch_size": batch_size,
            "batch_count": spec.batch_count,
            "corrected_batches": list(STORY_BATCHES),
        },
        "checks": checks,
        "all_passed": all(checks.values()),
        "metrics": {
            "full_review": meter_c.to_dict(),
            "as_received_full": meter_a.to_dict(),
            "incremental_correction": meter_b.to_dict(),
            "read_ratio_row_bytes": row_ratio,
            "read_ratio_total_bytes": total_ratio,
            "read_limit": READ_RATIO_LIMIT,
            "peak_tracemalloc_bytes": peak_traced,
            "peak_tracemalloc_mib": round(peak_traced / (1024 * 1024), 3),
            "peak_rss_max_bytes": peak_rss,
            "memory_limit_bytes": PEAK_MEMORY_LIMIT_BYTES,
            "elapsed_incremental_seconds": result_b.stats.elapsed_seconds,
            "elapsed_full_corrected_seconds": result_c.stats.elapsed_seconds,
        },
        "status_counts_corrected": observed_counts,
        "expected_status_counts": expected_counts,
        "batch_status_counts_corrected": corrected_report["batch_status_counts"],
        "equivalence": equivalence,
        "paths": {
            "case": case_path,
            "out_as_received": out_as_received,
            "out_incremental": out_incremental,
            "out_full_corrected": out_full_corrected,
            "state_full": state_full,
        },
    }


def _batch_status(out_dir: str, batch_id: str) -> str:
    import json

    path = os.path.join(out_dir, "batches.jsonl")
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            verdict = json.loads(line)
            if verdict.get("batch_id") == batch_id:
                return verdict.get("status", "")
    return ""
