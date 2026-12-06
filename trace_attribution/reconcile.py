"""Reconciliation re-reading selected traces through frozen Segpy.

The attribution scan is header-only.  For short volumes (or a deterministic
subset of a long one) this module re-opens the SEG-Y with the frozen Segpy
``create_reader`` high-level path, walks the ordinary physical trace indexes,
re-reads the trace headers and sample bodies of the attributed traces, and
compares the result against the manifest's recorded offsets, key values and
sample ranges.  Raw header/sample byte ranges are fingerprinted so the
reviewer can prove the references point at the exact bytes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from segpy.reader import create_reader

from .model import RECONCILIATION_SCHEMA
from .segy_index import read_raw_trace_bytes


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def select_reconcile_traces(manifest: dict[str, Any],
                            traces: Optional[list[int]] = None,
                            max_traces: Optional[int] = None) -> list[int]:
    """Choose physical ordinals to re-read.

    Default is every signed trace in the manifest (for the short worked
    volumes this covers all claims).  ``traces`` forces an explicit list;
    ``max_traces`` deterministically thins the selection by even stride.
    """
    if traces is not None:
        selected = sorted(set(int(t) for t in traces))
    else:
        selected = sorted({
            row["trace_number"] for row in manifest["stations"]
            if row.get("status") == "signed" and row.get("trace_number") is not None
        })
    if max_traces is not None and len(selected) > max_traces:
        if max_traces <= 1:
            selected = [selected[0]]
        else:
            stride = len(selected) / max_traces
            selected = [selected[int(i * stride)] for i in range(max_traces)]
            selected = sorted(set(selected))
    return selected


def reconcile_manifest(segy_path: str | Path,
                       manifest: dict[str, Any],
                       traces: Optional[list[int]] = None,
                       max_traces: Optional[int] = None) -> dict[str, Any]:
    """Re-read selected traces with Segpy and verify every manifest reference."""
    segy_path = Path(segy_path)
    selected = select_reconcile_traces(manifest, traces=traces, max_traces=max_traces)

    rows_by_trace: dict[int, dict[str, Any]] = {}
    for row in manifest["stations"]:
        if row.get("trace_number") is not None:
            rows_by_trace.setdefault(int(row["trace_number"]), row)

    checks: list[dict[str, Any]] = []
    all_passed = True

    with segy_path.open("rb") as fh:
        reader = create_reader(fh, cache_directory=None)
        offset_catalog = reader._trace_offset_catalog  # noqa: SLF001 - frozen Segpy scan catalog
        length_catalog = reader._trace_length_catalog  # noqa: SLF001

        for ordinal in selected:
            trace_checks: list[dict[str, Any]] = []
            row = rows_by_trace.get(ordinal)

            segpy_header_offset = int(offset_catalog[ordinal])
            manifest_offset = (row or {}).get("trace_header_offset")
            offset_ok = manifest_offset is None or segpy_header_offset == manifest_offset
            trace_checks.append({
                "check": "trace_header_offset",
                "expected_from_manifest": manifest_offset,
                "observed_by_segpy": segpy_header_offset,
                "passed": offset_ok,
            })
            all_passed &= offset_ok

            segpy_sample_count = int(length_catalog[ordinal])
            manifest_sample_count = ((row or {}).get("sample_range") or {}).get("sample_count")
            count_ok = manifest_sample_count is None or segpy_sample_count == manifest_sample_count
            trace_checks.append({
                "check": "sample_count",
                "expected_from_manifest": manifest_sample_count,
                "observed_by_segpy": segpy_sample_count,
                "passed": count_ok,
            })
            all_passed &= count_ok

            header = reader.trace_header(ordinal)
            if row is not None:
                for key_label, evidence in (row.get("matched_conditions") or {}).items():
                    if key_label.startswith("bytes["):
                        continue
                    observed = int(getattr(header, key_label))
                    expected = evidence.get("actual")
                    key_ok = observed == expected
                    trace_checks.append({
                        "check": "header_key:" + key_label,
                        "expected_from_manifest": expected,
                        "observed_by_segpy": observed,
                        "passed": key_ok,
                    })
                    all_passed &= key_ok

            samples = reader.trace_samples(ordinal)
            decoded = list(samples)
            sample_sum = sum(decoded) if all(isinstance(v, int) for v in decoded) else None
            sample_first = decoded[0] if decoded else None
            sample_last = decoded[-1] if decoded else None

            header_raw = read_raw_trace_bytes(segy_path, segpy_header_offset, 240)
            sample_start = segpy_header_offset + 240
            sample_bytes = read_raw_trace_bytes(
                segy_path, sample_start, segpy_sample_count * reader.bytes_per_sample)

            range_ok = True
            if row is not None and row.get("sample_range"):
                recorded_start = row["sample_range"]["sample_byte_offset_start"]
                recorded_end = row["sample_range"]["sample_byte_offset_end"]
                range_ok = (recorded_start == sample_start
                            and recorded_end == sample_start + len(sample_bytes))
            trace_checks.append({
                "check": "sample_byte_range",
                "observed": [sample_start, sample_start + len(sample_bytes)],
                "passed": range_ok,
            })
            all_passed &= range_ok

            trace_report = {
                "trace_number": ordinal,
                "segpy_trace_index_in_physical_order": ordinal,
                "trace_header_offset": segpy_header_offset,
                "header_bytes_sha256": _sha256(header_raw),
                "sample_range": [sample_start, sample_start + len(sample_bytes)],
                "sample_count": segpy_sample_count,
                "sample_bytes_sha256": _sha256(sample_bytes),
                "decoded_sample_first": sample_first,
                "decoded_sample_last": sample_last,
                "decoded_sample_sum": sample_sum,
                "checks": trace_checks,
                "passed": all(check["passed"] for check in trace_checks),
            }
            checks.append(trace_report)
            all_passed &= trace_report["passed"]

    return {
        "reconciliation_schema": RECONCILIATION_SCHEMA,
        "segy_path": str(segy_path),
        "manifest_status": manifest.get("status"),
        "selected_trace_numbers": selected,
        "selection": {
            "explicit": traces is not None,
            "max_traces": max_traces,
            "rule": "all signed traces" if traces is None else "explicit list",
        },
        "segpy_reader": "segpy.reader.create_reader(cache_directory=None)",
        "all_checks_passed": all_passed,
        "traces": checks,
    }


def write_reconciliation_report(report: dict[str, Any], out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    return out


def load_manifest(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))
