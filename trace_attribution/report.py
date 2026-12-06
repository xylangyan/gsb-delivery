"""Manifest construction and serialisation for attribution results."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Optional

import segpy

from .model import (MANIFEST_SCHEMA, RECEIPT_SCHEMA, Receipt, SolveResult,
                    Station, VolumeIndex)
from .segy_index import TRACE_HEADER_NUM_BYTES


def _condition_evidence(station: Station, volume: VolumeIndex,
                         chosen_trace_number: int) -> dict[str, Any]:
    trace = volume.traces[chosen_trace_number]
    evidence: dict[str, Any] = {}
    for key, expected_values in station.conditions:
        actual = trace.key_values.get(key.label)
        evidence[key.label] = {
            "expected_any_of": list(expected_values),
            "actual": actual,
            "matched": actual in expected_values,
        }
    return evidence


def _sample_range_record(trace) -> dict[str, Any]:
    return {
        "sample_index_start": 0,
        "sample_index_end": trace.sample_count,
        "sample_count": trace.sample_count,
        "sample_kind": "zero_based_half_open",
        "bytes_per_sample": trace.sample_byte_length // max(trace.sample_count, 1),
        "data_sample_format_code": None,
        "sample_byte_offset_start": trace.samples_offset,
        "sample_byte_offset_end": trace.samples_offset + trace.sample_byte_length,
        "sample_byte_length": trace.sample_byte_length,
        "file_byte_range": [trace.samples_offset,
                            trace.samples_offset + trace.sample_byte_length],
    }


def build_manifest(*,
                   segy_path: str,
                   receipt_path: Optional[str],
                   receipt: Receipt,
                   volume: VolumeIndex,
                   result: SolveResult,
                   reconciliation: Optional[dict[str, Any]] = None
                   ) -> dict[str, Any]:
    """Build the reviewable attribution manifest document."""
    claim_rows: list[dict[str, Any]] = []
    claims_by_global: dict[int, dict[str, Any]] = {}

    for station in receipt.stations_flat:
        chosen = result.choices.get(station.global_index)
        base = {
            "voyage_id": station.voyage_id,
            "voyage_name": station.voyage_name,
            "station_id": station.station_id,
            "station_name": station.station_name,
            "station_index_within_voyage": station.station_index,
            "receipt_order_index": station.global_index,
            "required": station.required,
            "allow_missing": not station.required,
            "receivable_trace_ranges": [[lo, hi] for lo, hi in station.ranges],
            "conditions": {
                key.label: (list(values) if len(values) > 1 else values[0])
                for key, values in station.conditions
            },
            "candidate_trace_count": len(result.domains[station.global_index]),
        }

        if chosen is None:
            row = dict(base)
            row.update({
                "status": "missing_allowed" if not station.required else "unresolved",
                "trace_number": None,
                "trace_header_offset": None,
                "trace_header_byte_range": None,
                "matched_conditions": {},
                "sample_range": None,
            })
            if station.global_index in result.skipped_reasons:
                row["skip_reason"] = result.skipped_reasons[station.global_index]
            claim_rows.append(row)
            continue

        trace = volume.traces[chosen]
        matched = _condition_evidence(station, volume, chosen)
        sample_range = _sample_range_record(trace)
        sample_range["data_sample_format_code"] = volume.sample_format_code
        row = dict(base)
        row.update({
            "status": "signed",
            "trace_number": chosen,
            "trace_header_offset": trace.header_offset,
            "trace_header_byte_range": [
                trace.header_offset, trace.header_offset + TRACE_HEADER_NUM_BYTES],
            "trace_header_byte_length": TRACE_HEADER_NUM_BYTES,
            "matched_conditions": matched,
            "sample_range": sample_range,
        })
        claim_rows.append(row)
        claims_by_global[station.global_index] = row

    claimed_numbers = [row["trace_number"] for row in claim_rows
                       if row["trace_number"] is not None]
    uniqueness_ok = len(claimed_numbers) == len(set(claimed_numbers))

    voyage_sequences = []
    for voyage in receipt.voyages:
        sequence = []
        for station in voyage.stations:
            chosen = result.choices.get(station.global_index)
            if chosen is not None:
                sequence.append({
                    "station_id": station.station_id,
                    "trace_number": chosen,
                })
        numbers = [item["trace_number"] for item in sequence]
        increasing = all(left < right for left, right in zip(numbers, numbers[1:]))
        voyage_sequences.append({
            "voyage_id": voyage.voyage_id,
            "voyage_name": voyage.voyage_name,
            "matched_sequence": sequence,
            "trace_numbers_in_order": numbers,
            "strictly_increasing": increasing,
        })

    claimed_set = set(claimed_numbers)
    unclaimed = [ordinal for ordinal in range(volume.num_traces)
                 if ordinal not in claimed_set]
    unclaimed_ranges = _compress_ordinal_ranges(unclaimed)

    mandatory_complete = result.mandatory_signed == result.mandatory_total
    if result.feasible and mandatory_complete:
        status = "complete"
    else:
        status = "infeasible"

    manifest: dict[str, Any] = {
        "manifest_schema": MANIFEST_SCHEMA,
        "tool": {
            "package": "trace_attribution",
            "segpy_version": segpy.__version__,
            "read_path": "frozen Segpy physical-order scan (headers only during attribution)",
        },
        "segy": {
            "path": segy_path,
            "file_size_bytes": volume.file_size,
            "num_physical_traces": volume.num_traces,
            "endian": volume.endian,
            "revision_raw": volume.revision_raw,
            "data_sample_format_code": volume.sample_format_code,
            "sample_type": volume.sample_type,
            "bytes_per_sample": volume.bytes_per_sample,
            "trace_header_bytes": TRACE_HEADER_NUM_BYTES,
            "scan_end_offset": volume.scan_end_offset,
            "trailing_bytes_after_scan": volume.trailing_bytes,
        },
        "receipt": {
            "path": receipt_path,
            "schema": receipt.schema,
            "voyage_order": list(receipt.voyage_ids),
        },
        "status": status,
        "objective": {
            "rule": "maximise signed optional stations first; then choose the "
                    "lexicographically earliest sorted set of claimed physical "
                    "trace numbers; receipt voyage/station order enforces "
                    "strictly increasing matched sequences",
            "mandatory_total": result.mandatory_total,
            "mandatory_signed": result.mandatory_signed,
            "optional_total": result.optional_total,
            "optional_signed": result.optional_signed,
        },
        "stations": claim_rows,
        "voyage_sequences": voyage_sequences,
        "trace_claim_check": {
            "claimed_trace_numbers_in_receipt_order": claimed_numbers,
            "one_physical_trace_claimed_once": uniqueness_ok,
            "all_voyage_sequences_increasing": all(
                item["strictly_increasing"] for item in voyage_sequences),
            "mandatory_all_signed": mandatory_complete,
        },
        "unclaimed_trace_numbers": unclaimed,
        "unclaimed_trace_ranges": unclaimed_ranges,
        "independent_early_per_voyage": result.independent_early,
        "diagnostics": {
            "empty_candidate_stations": result.empty_domain_stations,
            "dead_end": _dead_end_to_dict(result.dead_end),
            "skipped_optional": [
                {
                    "receipt_order_index": index,
                    "voyage_id": receipt.stations_flat[index].voyage_id,
                    "station_id": receipt.stations_flat[index].station_id,
                    **result.skipped_reasons.get(index, {}),
                }
                for index in result.skipped_optional
            ],
        },
    }
    if reconciliation is not None:
        manifest["reconciliation"] = reconciliation
    return manifest


def _compress_ordinal_ranges(ordinals: list[int]) -> list[list[int]]:
    """Compress sorted distinct ordinals into inclusive ``[lo, hi]`` runs."""
    if not ordinals:
        return []
    ranges: list[list[int]] = []
    start = previous = ordinals[0]
    for value in ordinals[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append([start, previous])
        start = previous = value
    ranges.append([start, previous])
    return ranges


def _dead_end_to_dict(dead_end) -> Optional[dict[str, Any]]:
    if dead_end is None:
        return None
    return {
        "stuck_voyage_id": dead_end.voyage_id,
        "stuck_voyage_name": dead_end.voyage_name,
        "stuck_station_id": dead_end.station_id,
        "stuck_station_name": dead_end.station_name,
        "stuck_receipt_order_index": dead_end.station_global_index,
        "candidate_count": dead_end.candidate_count,
        "empty_domain": dead_end.empty_domain,
        "prefix_assignments": dead_end.prefix,
        "candidate_evidence": dead_end.candidates,
        "summary": _dead_end_summary(dead_end),
    }


def _dead_end_summary(dead_end) -> str:
    if dead_end.empty_domain:
        return ("station {}/{} has no trace matching its header conditions and "
                "physical ranges".format(dead_end.voyage_id, dead_end.station_id))
    blocked_kinds = sorted({
        blocker["type"]
        for candidate in dead_end.candidates
        for blocker in candidate["blockers"]
    })
    return ("joint signing cannot place mandatory station {}/{}; every candidate is "
            "blocked ({})".format(dead_end.voyage_id, dead_end.station_id,
                                 ", ".join(blocked_kinds) or "unknown"))


def write_manifest_json(manifest: dict[str, Any], out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return out


CSV_COLUMNS = [
    "voyage_id", "voyage_name", "station_id", "station_name",
    "station_index_within_voyage", "receipt_order_index", "required", "status",
    "trace_number", "trace_header_offset", "trace_header_byte_range",
    "sample_index_start", "sample_index_end", "sample_count",
    "sample_byte_offset_start", "sample_byte_offset_end", "sample_byte_length",
    "data_sample_format_code", "candidate_trace_count", "conditions",
    "matched_headers",
]


def write_manifest_csv(manifest: dict[str, Any], out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in manifest["stations"]:
            sample = row.get("sample_range") or {}
            line = {
                key: row.get(key) for key in CSV_COLUMNS
                if key not in ("trace_header_byte_range", "conditions", "matched_headers",
                               "sample_index_start", "sample_index_end", "sample_count",
                               "sample_byte_offset_start", "sample_byte_offset_end",
                               "sample_byte_length", "data_sample_format_code")
            }
            line["trace_header_byte_range"] = (
                json.dumps(row["trace_header_byte_range"])
                if row.get("trace_header_byte_range") is not None else "")
            line["conditions"] = json.dumps(row.get("conditions", {}), ensure_ascii=False)
            line["matched_headers"] = json.dumps(row.get("matched_conditions", {}),
                                                ensure_ascii=False)
            line["sample_index_start"] = sample.get("sample_index_start", "")
            line["sample_index_end"] = sample.get("sample_index_end", "")
            line["sample_count"] = sample.get("sample_count", "")
            line["sample_byte_offset_start"] = sample.get("sample_byte_offset_start", "")
            line["sample_byte_offset_end"] = sample.get("sample_byte_offset_end", "")
            line["sample_byte_length"] = sample.get("sample_byte_length", "")
            line["data_sample_format_code"] = sample.get("data_sample_format_code", "")
            writer.writerow(line)
    return out
