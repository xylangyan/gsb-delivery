"""Segmented clock comparison and interval reconciliation.

The engine is deliberately streaming: a window is processed in bounded record
chunks and only merged runs plus statistics are retained, so a few windows on
a hundreds-of-MB volume stay well inside the memory budget.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from .caseio import CaseBundle, VolumeRef
from .ledger import SegmentLedger, build_ledger
from .mdf_window import WindowedMDF, read_channel_via_mdfreader
from .model import (
    CLASS_INCOMPARABLE,
    CLASS_MATCH,
    CLASS_MISMATCH,
    REASON_BATCH_SWITCH,
    REASON_BOUNDARY,
    REASON_INCOMPARABLE_INVALID,
    REASON_INCOMPARABLE_MISSING,
    REASON_INCOMPARABLE_UNANCHORED,
    REASON_MATCH,
    REASON_MISMATCH,
    REASON_RESET_COLLISION,
    REASON_SEGMENT_CROSSING,
    REASON_WITHDRAWN,
    Tolerance,
    interval_dict,
    provenance_ref,
    to_jsonable,
)

CHUNK_RECORDS = 4096


# ---------------------------------------------------------------------------
# Run aggregation
# ---------------------------------------------------------------------------


class _RunAccumulator:
    """Merges consecutive sample points with the same class/reason into runs."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None
        self.crossings: list[dict[str, Any]] = []
        self.boundary_hits: list[dict[str, Any]] = []

    def _open_run(self, point: dict[str, Any]) -> dict[str, Any]:
        run = {
            "kind": point["class"],
            "reason": point["reason"],
            "start_s": point["c_ref"],
            "end_s": point["c_ref"],
            "start_record": point["record"],
            "end_record": point["record"],
            "sample_count": 0,
            "delta_min_s": point["delta"],
            "delta_max_s": point["delta"],
            "delta_sum_s": 0.0 if point["delta"] is not None else None,
            "delta_count": 0 if point["delta"] is None else 1,
            "boundary_count": 0,
            "segment_ids": [],
            "signed_by": [],
            "provenance": point["provenance"],
        }
        self.runs.append(run)
        return run

    def add(self, point: dict[str, Any]) -> None:
        key = (point["class"], point["reason"])
        current = self._current
        if current is None or (current["kind"], current["reason"]) != key:
            self._current = self._open_run(point)
            current = self._current
        current["end_s"] = point["c_ref"]
        current["end_record"] = point["record"]
        current["sample_count"] += 1
        delta = point["delta"]
        if delta is not None:
            current["delta_min_s"] = (
                delta if current["delta_min_s"] is None else min(current["delta_min_s"], delta)
            )
            current["delta_max_s"] = (
                delta if current["delta_max_s"] is None else max(current["delta_max_s"], delta)
            )
            current["delta_sum_s"] = (current["delta_sum_s"] or 0.0) + delta
            current["delta_count"] += 1
        for seg_id in point["segment_ids"]:
            if seg_id not in current["segment_ids"]:
                current["segment_ids"].append(seg_id)
        for signer in point["signers"]:
            if signer not in current["signed_by"]:
                current["signed_by"].append(signer)
        if point.get("at_boundary"):
            current["boundary_count"] += 1
            self.boundary_hits.append(
                {
                    "record": point["record"],
                    "canonical_s": round(point["c_ref"], 9),
                    "delta_s": round(point["delta"], 12),
                    "segment_ids": point["segment_ids"],
                }
            )

    def add_crossing(self, crossing: dict[str, Any]) -> None:
        self.crossings.append(crossing)

    def add_gap(
        self,
        *,
        start_s: float,
        end_s: float,
        start_record: int,
        end_record: int,
        provenance: dict[str, Any],
    ) -> None:
        """Record a raster hole between two valid neighbouring samples."""
        gap_run = {
            "kind": CLASS_INCOMPARABLE,
            "reason": REASON_INCOMPARABLE_MISSING,
            "start_s": round(float(start_s), 9),
            "end_s": round(float(end_s), 9),
            "start_record": int(start_record),
            "end_record": int(end_record),
            "sample_count": 0,
            "delta_min_s": None,
            "delta_max_s": None,
            "delta_mean_s": None,
            "delta_sum_s": None,
            "delta_count": 0,
            "boundary_count": 0,
            "boundary": False,
            "segment_ids": [],
            "signed_by": [],
            "provenance": provenance,
            "raster_gap": True,
        }
        self.runs.append(gap_run)
        self._current = None

    def finalize(self) -> list[dict[str, Any]]:
        finalized = []
        for run in self.runs:
            if run["delta_count"]:
                run["delta_mean_s"] = run["delta_sum_s"] / run["delta_count"]
                run["delta_min_s"] = round(float(run["delta_min_s"]), 9)
                run["delta_max_s"] = round(float(run["delta_max_s"]), 9)
                run["delta_mean_s"] = round(float(run["delta_mean_s"]), 9)
            else:
                run["delta_mean_s"] = None
                run["delta_min_s"] = None
                run["delta_max_s"] = None
            run.pop("delta_sum_s", None)
            run.pop("delta_count", None)
            run["start_s"] = round(float(run["start_s"]), 9)
            run["end_s"] = round(float(run["end_s"]), 9)
            run["boundary"] = run["boundary_count"] > 0
            finalized.append(run)
        return finalized


# ---------------------------------------------------------------------------
# Withdrawal / validity indexing
# ---------------------------------------------------------------------------


def _withdrawal_covers(
    withdrawals: list[dict[str, Any]],
    volume_id: str | None,
    canonical_s: float,
    record_index: int,
) -> dict[str, Any] | None:
    for item in withdrawals:
        if item.get("volume_id") and volume_id and item["volume_id"] != volume_id:
            continue
        rs = item.get("record_start")
        re_ = item.get("record_end")
        if rs is not None and re_ is not None:
            if int(rs) <= record_index < int(re_):
                return item
            continue
        start = item.get("start_s")
        end = item.get("end_s")
        if start is not None and end is not None:
            lo, hi = sorted((float(start), float(end)))
            if lo - 1e-9 <= canonical_s <= hi + 1e-9:
                return item
    return None


# ---------------------------------------------------------------------------
# Window -> record range mapping via the signed reference segments
# ---------------------------------------------------------------------------


def _value_at(reader: WindowedMDF, group: Any, channel_name: str, index: int) -> float | None:
    values, _mask = reader.read_channel_slice(group, channel_name, index, index + 1)
    if len(values) == 0 or not np.isfinite(values[0]):
        return None
    return float(values[0])


def _bisect_record(
    reader: WindowedMDF,
    group: Any,
    channel_name: str,
    lo_record: int,
    hi_record: int,
    target: float,
    *,
    find_first_ge: bool,
) -> int:
    """Binary search a monotonic channel slice for the target value."""
    lo, hi = lo_record, hi_record
    while lo < hi:
        mid = (lo + hi) // 2
        value = _value_at(reader, group, channel_name, mid)
        if value is None:
            # Missing sample: treat as below target for lower-bound searches.
            value = -np.inf if find_first_ge else np.inf
        if find_first_ge:
            if value < target:
                lo = mid + 1
            else:
                hi = mid
        else:
            if value <= target:
                lo = mid + 1
            else:
                hi = mid
    return lo


def window_record_ranges(
    reader: WindowedMDF,
    group: Any,
    ledger: SegmentLedger,
    clock_id: str,
    channel_name: str,
    window: dict[str, Any],
) -> list[tuple[dict[str, Any], int, int]]:
    """Map a canonical window to ``(base_segment, record_start, record_end)``."""
    w0, w1 = float(window["start_s"]), float(window["end_s"])
    ranges: list[tuple[dict[str, Any], int, int]] = []
    for seg in ledger.base_segments(clock_id, reader.volume_id):
        if seg.get("channel") and seg["channel"] != channel_name:
            continue
        r0 = seg.get("record_start")
        r1 = seg.get("record_end")
        if r0 is None or r1 is None:
            continue
        r0, r1 = int(r0), int(r1)
        if r1 <= r0:
            continue
        offset = float(seg.get("offset_s", 0.0))
        sign = float(seg.get("sign", 1.0))
        raw_lo = (w0 - offset) / sign
        raw_hi = (w1 - offset) / sign
        target_a, target_b = sorted((raw_lo, raw_hi))
        # Clamp search to the leg's observed monotonic span.
        first_value = _value_at(reader, group, channel_name, r0)
        last_value = _value_at(reader, group, channel_name, r1 - 1)
        if first_value is not None and last_value is not None:
            span_lo, span_hi = sorted((first_value, last_value))
            target_a = max(target_a, span_lo - 1e-9)
            target_b = min(target_b, span_hi + 1e-9)
        if target_b < target_a:
            continue
        ir0 = _bisect_record(reader, group, channel_name, r0, r1, target_a, find_first_ge=True)
        ir1 = _bisect_record(reader, group, channel_name, r0, r1, target_b, find_first_ge=False)
        ir1 = max(ir1, ir0)
        ir0 = max(r0, min(ir0, r1))
        ir1 = min(r1, max(ir1, ir0))
        if ir1 > ir0:
            ranges.append((seg, ir0, ir1))
    return ranges


# ---------------------------------------------------------------------------
# Same-group (same raster) clock comparison
# ---------------------------------------------------------------------------


def _compare_same_group(
    *,
    comparison: dict[str, Any],
    window: dict[str, Any],
    volume: VolumeRef,
    ledger: SegmentLedger,
    withdrawals: list[dict[str, Any]],
    tolerance: Tolerance,
    readers: dict[str, WindowedMDF],
) -> dict[str, Any]:
    reader = readers[volume.path]
    ref_clock = str(comparison["ref_clock"])
    dut_clock = str(comparison["dut_clock"])
    ref_channel = str(comparison.get("ref_channel") or ref_clock)
    dut_channel = str(comparison.get("dut_channel") or dut_clock)
    dg = comparison.get("dg")
    cg = comparison.get("cg")
    group = reader.find_group(ref_channel, dg=int(dg) if dg is not None else None,
                              cg=int(cg) if cg is not None else None)
    if dut_channel not in group.channels:
        # Fall back to the group containing the ref channel; mdfreader groups
        # all channels sharing one master into one CG.
        group = reader.find_group(ref_channel)

    ranges = window_record_ranges(reader, group, ledger, ref_clock, ref_channel, window)
    ranges.sort(key=lambda item: item[1])
    accumulator = _RunAccumulator()
    segment_crossing_seen: set[str] = set()
    total_records = 0
    read_seconds = 0.0
    max_sample_gap_s = comparison.get("max_sample_gap_s")
    prev_canonical_s: float | None = None
    prev_record_index: int | None = None
    prev_ref_seg_id: str | None = None
    prev_dut_seg_id: str | None = None

    for ref_seg, ir0, ir1 in ranges:
        for chunk_start in range(ir0, ir1, CHUNK_RECORDS):
            chunk_end = min(ir1, chunk_start + CHUNK_RECORDS)
            t_start = time.perf_counter()
            ref_values, ref_mask = reader.read_channel_slice(group, ref_channel, chunk_start, chunk_end)
            dut_values, dut_mask = reader.read_channel_slice(group, dut_channel, chunk_start, chunk_end)
            read_seconds += time.perf_counter() - t_start
            n = chunk_end - chunk_start
            for offset in range(n):
                record_index = chunk_start + offset
                ref_raw = float(ref_values[offset])
                dut_raw = float(dut_values[offset])
                ref_base = ref_seg
                dut_base = ledger.find_base_for_record(dut_clock, volume.volume_id, record_index)
                if dut_base is None:
                    dut_base = next(
                        (s for s in ledger.base_segments(dut_clock, volume.volume_id)
                         if s.get("channel") in (None, dut_channel)),
                        None,
                    )
                if dut_base is None:
                    point = {
                        "class": CLASS_INCOMPARABLE,
                        "reason": REASON_INCOMPARABLE_UNANCHORED,
                        "c_ref": record_index,
                        "delta": None,
                        "record": record_index,
                        "at_boundary": False,
                        "segment_ids": [str(ref_seg["segment_id"])],
                        "signers": [str(ref_seg.get("signed_by") or "unsigned")],
                        "provenance": group.provenance(record_index, record_index + 1),
                    }
                    accumulator.add(point)
                    total_records += 1
                    prev_canonical_s = float(record_index)
                    prev_record_index = record_index
                    continue

                c_ref, ref_ids, ref_signers = ledger.map_record(ref_clock, ref_base, ref_raw)
                # Correction ranges are signed on the shared canonical axis
                # (the reference clock frame), so coverage is tested against
                # c_ref rather than the DUT's own base-mapped coordinate.
                c_dut, dut_ids, dut_signers = ledger.map_record(
                    dut_clock, dut_base, dut_raw, axis_s=c_ref
                )
                segment_ids = list(dict.fromkeys(ref_ids + dut_ids))
                signers = list(dict.fromkeys(ref_signers + dut_signers))

                if (
                    max_sample_gap_s is not None
                    and prev_canonical_s is not None
                    and prev_record_index is not None
                    and np.isfinite(c_ref)
                    and c_ref - prev_canonical_s > float(max_sample_gap_s) + 1e-9
                ):
                    gap_provenance = group.provenance(prev_record_index, record_index + 1)
                    gap_provenance["channels"] = [ref_channel, dut_channel]
                    accumulator.add_gap(
                        start_s=prev_canonical_s,
                        end_s=c_ref,
                        start_record=prev_record_index,
                        end_record=record_index,
                        provenance=gap_provenance,
                    )
                prev_canonical_s = c_ref
                prev_record_index = record_index

                ref_seg_id = str(ref_base["segment_id"])
                dut_seg_id = str(dut_base["segment_id"])
                if prev_ref_seg_id is not None and (
                    ref_seg_id != prev_ref_seg_id or dut_seg_id != prev_dut_seg_id
                ):
                    crossing_key = f"{prev_ref_seg_id}->{ref_seg_id}|{prev_dut_seg_id}->{dut_seg_id}"
                    if crossing_key not in segment_crossing_seen:
                        segment_crossing_seen.add(crossing_key)
                        accumulator.add_crossing(
                            {
                                "record": record_index,
                                "canonical_s": round(c_ref, 9),
                                "ref_segment": ref_seg_id,
                                "previous_ref_segment": prev_ref_seg_id,
                                "dut_segment": dut_seg_id,
                                "previous_dut_segment": prev_dut_seg_id,
                                "reason": REASON_SEGMENT_CROSSING,
                                "provenance": group.provenance(record_index, record_index + 1),
                            }
                        )
                prev_ref_seg_id = ref_seg_id
                prev_dut_seg_id = dut_seg_id

                invalid_here = False
                missing_here = False
                if ref_mask is not None and bool(ref_mask[offset]):
                    invalid_here = True
                if dut_mask is not None and bool(dut_mask[offset]):
                    invalid_here = True
                if not (np.isfinite(ref_raw) and np.isfinite(dut_raw)):
                    missing_here = True

                withdrawal = _withdrawal_covers(
                    withdrawals, volume.volume_id, c_ref, record_index
                )

                prov = group.provenance(record_index, record_index + 1)
                prov["channels"] = [ref_channel, dut_channel]
                prov["segment_ids"] = segment_ids
                if withdrawal is not None:
                    prov["withdrawal_source"] = withdrawal.get("source")

                if invalid_here:
                    point_class, reason, delta, at_boundary = (
                        CLASS_INCOMPARABLE,
                        REASON_INCOMPARABLE_INVALID,
                        None,
                        False,
                    )
                elif missing_here:
                    point_class, reason, delta, at_boundary = (
                        CLASS_INCOMPARABLE,
                        REASON_INCOMPARABLE_MISSING,
                        None,
                        False,
                    )
                elif withdrawal is not None:
                    point_class, reason, delta, at_boundary = (
                        CLASS_INCOMPARABLE,
                        REASON_WITHDRAWN,
                        None,
                        False,
                    )
                else:
                    delta = c_dut - c_ref
                    point_class, at_boundary, _margin = tolerance.classify(delta)
                    if point_class == CLASS_MATCH:
                        # A sample exactly on the tolerance boundary is still a
                        # match; the boundary is recorded as a flag/hit.
                        reason = REASON_MATCH
                    else:
                        reason = REASON_MISMATCH
                accumulator.add(
                    {
                        "class": point_class,
                        "reason": reason,
                        "c_ref": c_ref,
                        "delta": delta,
                        "record": record_index,
                        "at_boundary": at_boundary,
                        "segment_ids": segment_ids,
                        "signers": signers,
                        "provenance": prov,
                    }
                )
                total_records += 1

    runs = accumulator.finalize()
    for run in runs:
        span_ref = group.provenance(run["start_record"], run["end_record"] + 1)
        span_ref["channels"] = [ref_channel, dut_channel]
        span_ref["comparison_id"] = comparison.get("comparison_id")
        run["provenance_span"] = span_ref
    match_intervals = [r for r in runs if r["kind"] == CLASS_MATCH]
    mismatch_intervals = [r for r in runs if r["kind"] == CLASS_MISMATCH]
    incomparable_intervals = [r for r in runs if r["kind"] == CLASS_INCOMPARABLE]

    return {
        "comparison_id": comparison.get("comparison_id", f"C-{volume.volume_id}"),
        "window_id": window.get("window_id"),
        "window": {"start_s": float(window["start_s"]), "end_s": float(window["end_s"])},
        "volume_id": volume.volume_id,
        "batch_id": volume.batch_id,
        "file": volume.path,
        "group": {"dg": group.dg, "cg": group.cg},
        "clocks": {"ref": ref_clock, "dut": dut_clock},
        "channels": {"ref": ref_channel, "dut": dut_channel},
        "read_path": group.read_path,
        "records_compared": total_records,
        "windowed_read_seconds": round(read_seconds, 6),
        "tolerance": tolerance.to_dict(),
        "match_intervals": match_intervals,
        "mismatch_intervals": mismatch_intervals,
        "incomparable_intervals": incomparable_intervals,
        "segment_crossings": accumulator.crossings,
        "boundary_hits": accumulator.boundary_hits,
    }


# ---------------------------------------------------------------------------
# Series alignment for overlapping monitoring regions
# ---------------------------------------------------------------------------


def compute_clock_series(
    *,
    volume: VolumeRef,
    ledger: SegmentLedger,
    comparison: dict[str, Any],
    window: dict[str, Any],
    readers: dict[str, WindowedMDF],
) -> dict[str, np.ndarray]:
    """Return canonical ref time / delta / validity arrays for one comparison."""
    reader = readers[volume.path]
    ref_clock = str(comparison["ref_clock"])
    dut_clock = str(comparison["dut_clock"])
    ref_channel = str(comparison.get("ref_channel") or ref_clock)
    dut_channel = str(comparison.get("dut_channel") or dut_clock)
    group = reader.find_group(ref_channel)
    ranges = window_record_ranges(reader, group, ledger, ref_clock, ref_channel, window)
    c_ref_list: list[float] = []
    delta_list: list[float] = []
    valid_list: list[bool] = []
    record_list: list[int] = []
    for ref_seg, ir0, ir1 in ranges:
        ref_values, ref_mask = reader.read_channel_slice(group, ref_channel, ir0, ir1)
        dut_values, dut_mask = reader.read_channel_slice(group, dut_channel, ir0, ir1)
        for offset in range(ir1 - ir0):
            i = ir0 + offset
            c_ref, _ids, _signers = ledger.map_record(ref_clock, ref_seg, float(ref_values[offset]))
            dut_base = ledger.find_base_for_record(dut_clock, volume.volume_id, i)
            if dut_base is None:
                continue
            c_dut, _ids2, _signers2 = ledger.map_record(
                dut_clock, dut_base, float(dut_values[offset]), axis_s=c_ref
            )
            invalid = (ref_mask is not None and bool(ref_mask[offset])) or (
                dut_mask is not None and bool(dut_mask[offset])
            )
            finite = np.isfinite(ref_values[offset]) and np.isfinite(dut_values[offset])
            c_ref_list.append(c_ref)
            delta_list.append(c_dut - c_ref)
            valid_list.append(bool(not invalid and finite))
            record_list.append(i)
    return {
        "c_ref": np.asarray(c_ref_list, dtype=np.float64),
        "delta": np.asarray(delta_list, dtype=np.float64),
        "valid": np.asarray(valid_list, dtype=bool),
        "record": np.asarray(record_list, dtype=np.int64),
    }


def overlap_cross_check(
    *,
    check: dict[str, Any],
    bundle: CaseBundle,
    ledger: SegmentLedger,
    tolerance: Tolerance,
    readers: dict[str, WindowedMDF],
    comparison_results: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Align two monitoring recordings covering the same canonical region."""
    comp_a_id = check["comparison_a"]
    comp_b_id = check["comparison_b"]
    comp_a = _find_comparison_spec(bundle, comp_a_id)
    comp_b = _find_comparison_spec(bundle, comp_b_id)
    if comp_a is None or comp_b is None:
        return {"check_id": check.get("check_id"), "status": "unconfigured", "reason": "comparison not found"}
    win = {
        "start_s": float(check["canonical_range"][0]),
        "end_s": float(check["canonical_range"][1]),
    }
    vol_a = bundle.volume(comp_a.get("volume_id")) or bundle.volumes[0]
    vol_b = bundle.volume(comp_b.get("volume_id")) or bundle.volumes[-1]
    series_a = compute_clock_series(
        volume=vol_a, ledger=ledger, comparison=comp_a, window=win, readers=readers
    )
    series_b = compute_clock_series(
        volume=vol_b, ledger=ledger, comparison=comp_b, window=win, readers=readers
    )
    max_gap = float(check.get("max_gap_s", 1.0))
    a_valid = series_a["valid"]
    b_valid = series_b["valid"]
    times_b = series_b["c_ref"][b_valid]
    values_b = series_b["delta"][b_valid]
    times_a = series_a["c_ref"][a_valid]
    values_a = series_a["delta"][a_valid]
    if len(times_a) == 0 or len(times_b) == 0:
        return {"check_id": check.get("check_id"), "status": "no_valid_samples"}
    order_b = np.argsort(times_b)
    times_b_sorted = times_b[order_b]
    values_b_sorted = values_b[order_b]
    interpolated = np.interp(times_a, times_b_sorted, values_b_sorted, left=np.nan, right=np.nan)
    # A point is gap-limited when the B bracket that interpolation would use
    # spans a hole larger than max_gap (missing raster samples), or when it
    # lies outside B's coverage.
    gap_limited = np.zeros(len(times_a), dtype=bool)
    nearest_gap = np.full(len(times_a), np.inf)
    insertion = np.searchsorted(times_b_sorted, times_a)
    for pos, idx in enumerate(insertion):
        if idx == 0:
            nearest_gap[pos] = abs(times_b_sorted[0] - times_a[pos])
            if times_a[pos] > times_b_sorted[0] + max_gap:
                gap_limited[pos] = True
        elif idx >= len(times_b_sorted):
            nearest_gap[pos] = abs(times_b_sorted[-1] - times_a[pos])
            if times_a[pos] < times_b_sorted[-1] - max_gap:
                gap_limited[pos] = True
        else:
            left_t, right_t = times_b_sorted[idx - 1], times_b_sorted[idx]
            bracket_span = right_t - left_t
            nearest_gap[pos] = min(abs(times_a[pos] - left_t), abs(right_t - times_a[pos]))
            # Only points strictly inside a hole are gap-limited; a point that
            # equals a valid bracket endpoint is a real B sample.
            if (
                bracket_span > max_gap
                and left_t + 1e-9 < times_a[pos] < right_t - 1e-9
            ):
                gap_limited[pos] = True
    aligned = np.isfinite(interpolated) & (~gap_limited)
    diff = np.abs(values_a - interpolated)
    aligned_diff = diff[aligned]
    missing_a = int((~series_a["valid"]).sum())
    missing_b = int((~series_b["valid"]).sum())
    within_tol = aligned_diff <= tolerance.value_s
    return {
        "check_id": check.get("check_id", f"OV-{comp_a_id}-{comp_b_id}"),
        "comparison_a": comp_a_id,
        "comparison_b": comp_b_id,
        "canonical_range": [win["start_s"], win["end_s"]],
        "grids": {
            "a_samples": int(len(series_a["c_ref"])),
            "b_samples": int(len(series_b["c_ref"])),
            "a_invalid_or_missing": missing_a,
            "b_invalid_or_missing": missing_b,
            "aligned_points": int(aligned.sum()),
            "gap_limited_points": int((~aligned).sum()),
        },
        "delta_agreement_max_s": round(float(aligned_diff.max()), 9) if len(aligned_diff) else None,
        "delta_agreement_mean_s": round(float(aligned_diff.mean()), 9) if len(aligned_diff) else None,
        "points_within_tolerance": int(within_tol.sum()),
        "points_beyond_tolerance": int((aligned & (diff > tolerance.value_s)).sum()),
        "status": "consistent" if len(aligned_diff) and bool((aligned_diff <= tolerance.value_s).all()) else "divergent",
        "provenance": [
            provenance_ref(file=vol_a.path, volume_id=vol_a.volume_id),
            provenance_ref(file=vol_b.path, volume_id=vol_b.volume_id),
        ],
    }


def _find_comparison_spec(bundle: CaseBundle, comparison_id: str) -> dict[str, Any] | None:
    for comp in bundle.manifest.get("comparisons", []) or []:
        if str(comp.get("comparison_id")) == str(comparison_id):
            return comp
    for report in (bundle.new_report, bundle.old_report):
        if report and isinstance(report.get("comparisons"), list):
            for comp in report["comparisons"]:
                if str(comp.get("comparison_id")) == str(comparison_id):
                    return comp
    return None


# ---------------------------------------------------------------------------
# Claim evaluation and old-report replay
# ---------------------------------------------------------------------------


def _claims_from_report(report: dict[str, Any]) -> list[dict[str, Any]]:
    claims = report.get("claimed_intervals") or report.get("claims") or []
    normalized = []
    for index, claim in enumerate(claims):
        if isinstance(claim, (list, tuple)) and len(claim) >= 2:
            normalized.append(
                {
                    "claim_id": f"CL{index + 1}",
                    "start_s": float(claim[0]),
                    "end_s": float(claim[1]),
                    "comparison_id": claim[2] if len(claim) > 2 else None,
                }
            )
        elif isinstance(claim, dict):
            start = claim.get("start_s", claim.get("start"))
            end = claim.get("end_s", claim.get("end"))
            if start is None or end is None:
                continue
            normalized.append(
                {
                    "claim_id": str(claim.get("claim_id") or claim.get("id") or f"CL{index + 1}"),
                    "start_s": float(start),
                    "end_s": float(end),
                    "comparison_id": claim.get("comparison_id", claim.get("window_id")),
                    "label": claim.get("label"),
                }
            )
    return normalized


def evaluate_claims(
    report: dict[str, Any],
    comparison_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Check every claimed in-tolerance interval against reconstructed truth."""
    claims = _claims_from_report(report)
    verdicts = []
    for claim in claims:
        cid = claim["comparison_id"]
        candidates = [
            result
            for result in comparison_results
            if cid is None or result["comparison_id"] == cid or result["window_id"] == cid
        ]
        if not candidates:
            candidates = comparison_results
        contradictions: list[dict[str, Any]] = []
        supporting: list[dict[str, Any]] = []
        for result in candidates:
            for interval in result["match_intervals"]:
                overlap = _overlap(claim, interval)
                if overlap and overlap["length_s"] > 0:
                    supporting.append(
                        {
                            "comparison_id": result["comparison_id"],
                            "match_interval": [interval["start_s"], interval["end_s"]],
                            "overlap": [overlap["start_s"], overlap["end_s"]],
                        }
                    )
            for group_key, reason_label in (
                ("mismatch_intervals", REASON_MISMATCH),
                ("incomparable_intervals", None),
            ):
                for interval in result[group_key]:
                    overlap = _overlap(claim, interval)
                    if overlap is not None:
                        contradictions.append(
                            {
                                "comparison_id": result["comparison_id"],
                                "interval_kind": interval["kind"],
                                "reason": interval["reason"],
                                "interval": [interval["start_s"], interval["end_s"]],
                                "overlap": [overlap["start_s"], overlap["end_s"]],
                            }
                        )
        if contradictions:
            verdict = "contradicted"
        elif supporting:
            verdict = "supported"
        else:
            verdict = "no_overlap_with_truth"
        verdicts.append(
            {
                "claim_id": claim["claim_id"],
                "label": claim.get("label"),
                "claimed_range_s": [claim["start_s"], claim["end_s"]],
                "comparison_id": cid,
                "verdict": verdict,
                "supporting_match_overlaps": supporting,
                "contradictions": contradictions,
            }
        )
    return {
        "report_id": report.get("report_id") or report.get("id"),
        "round": report.get("round"),
        "issued_at": report.get("issued_at"),
        "claim_count": len(claims),
        "verdicts": verdicts,
        "supported": sum(1 for v in verdicts if v["verdict"] == "supported"),
        "contradicted": sum(1 for v in verdicts if v["verdict"] == "contradicted"),
    }


def _overlap(claim: dict[str, Any], interval: dict[str, Any]) -> dict[str, float] | None:
    cs, ce = float(claim["start_s"]), float(claim["end_s"])
    is_start = float(interval["start_s"])
    is_end = float(interval["end_s"])
    eps = 1e-9
    if is_start == is_end:
        # Single-sample (zero-duration) interval: overlap when its point lies
        # inside the claim, using inclusive boundaries.
        if cs - eps <= is_start <= ce + eps:
            return {"start_s": max(cs, is_start), "end_s": min(ce, is_start), "length_s": 0.0}
        return None
    start = max(cs, is_start)
    end = min(ce, is_end)
    if end < start - eps:
        return None
    return {"start_s": start, "end_s": end, "length_s": max(0.0, end - start)}


def replay_report(
    report: dict[str, Any],
    bundle: CaseBundle,
    *,
    tolerance: Tolerance | None = None,
) -> dict[str, Any]:
    """Independently recompute an old report from the inputs as seen then.

    Uses only the ledger embedded in the report and ignores later administrative
    withdrawals/late corrections that arrived after the report was signed.
    MDF-native invalidation bits are still honoured because they are part of the
    original sampling file.
    """
    tol = tolerance or _report_tolerance(report, bundle.tolerance)
    ledger = build_ledger(report, view="old-as-signed")
    comparisons = report.get("comparisons") or bundle.manifest.get("comparisons", [])
    windows = report.get("review_windows") or report.get("windows") or bundle.windows
    readers = _open_readers(bundle)
    try:
        results = run_comparisons(
            bundle=bundle,
            ledger=ledger,
            comparisons=comparisons,
            windows=windows,
            withdrawals=[],  # the old view predates the withdrawal manifest
            tolerance=tol,
            readers=readers,
        )
    finally:
        _close_readers(readers)
    recomputed_claims = []
    for result in results:
        for interval in result["match_intervals"]:
            recomputed_claims.append(
                {
                    "comparison_id": result["comparison_id"],
                    "window_id": result["window_id"],
                    "start_s": interval["start_s"],
                    "end_s": interval["end_s"],
                }
            )
    original_claims = _claims_from_report(report)
    diffs = _compare_claim_sets(original_claims, recomputed_claims)
    return {
        "report_id": report.get("report_id") or report.get("id"),
        "round": report.get("round"),
        "issued_at": report.get("issued_at"),
        "ledger_view": "report-embedded-as-signed",
        "withdrawals_applied": 0,
        "comparison_results": results,
        "recomputed_match_claims": recomputed_claims,
        "original_claims": original_claims,
        "identical": diffs["identical"],
        "claim_diffs": diffs["diffs"],
    }


def _report_tolerance(report: dict[str, Any], default: Tolerance) -> Tolerance:
    raw = report.get("tolerance")
    if isinstance(raw, dict):
        value = raw.get("value_s", raw.get("value"))
        if value is not None:
            return Tolerance(value_s=float(value), inclusive=bool(raw.get("inclusive", True)))
    if isinstance(raw, (int, float)):
        return Tolerance(value_s=float(raw))
    if isinstance(report.get("tolerance_s"), (int, float)):
        return Tolerance(value_s=float(report["tolerance_s"]))
    return default


def _compare_claim_sets(
    original: list[dict[str, Any]], recomputed: list[dict[str, Any]]
) -> dict[str, Any]:
    def key(claim: dict[str, Any]) -> tuple[str | None, float, float]:
        return (
            claim.get("comparison_id"),
            round(float(claim["start_s"]), 6),
            round(float(claim["end_s"]), 6),
        )

    original_keys = {key(c) for c in original}
    recomputed_keys = {key(c) for c in recomputed}
    missing = [
        {"comparison_id": k[0], "start_s": k[1], "end_s": k[2]}
        for k in sorted(original_keys - recomputed_keys, key=lambda x: (x[0] or "", x[1]))
    ]
    extra = [
        {"comparison_id": k[0], "start_s": k[1], "end_s": k[2]}
        for k in sorted(recomputed_keys - original_keys, key=lambda x: (x[0] or "", x[1]))
    ]
    return {"identical": not missing and not extra, "diffs": {"missing_in_recompute": missing, "extra_in_recompute": extra}}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _open_readers(bundle: CaseBundle) -> dict[str, WindowedMDF]:
    readers: dict[str, WindowedMDF] = {}
    for volume in bundle.volumes:
        readers[volume.path] = WindowedMDF(
            volume.path, volume_id=volume.volume_id, batch_id=volume.batch_id
        )
    return readers


def _close_readers(readers: dict[str, WindowedMDF]) -> None:
    for reader in readers.values():
        reader.close()


def _window_specs(
    bundle: CaseBundle,
    comparisons: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    override_windows: list[dict[str, Any]] | None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    specs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    window_by_id = {str(w.get("window_id")): w for w in windows}
    if override_windows:
        for comparison in comparisons:
            for window in override_windows:
                specs.append((comparison, window))
        return specs
    for comparison in comparisons:
        comp_windows = comparison.get("windows")
        if comp_windows:
            for window in comp_windows:
                if isinstance(window, dict):
                    specs.append((comparison, window))
                else:
                    specs.append(
                        (
                            comparison,
                            {"window_id": comparison.get("comparison_id"), "start_s": float(window[0]), "end_s": float(window[1])},
                        )
                    )
            continue
        window_id = comparison.get("window_id")
        window = window_by_id.get(str(window_id)) if window_id is not None else None
        if window is None:
            vol = bundle.volume(comparison.get("volume_id"))
            if vol is not None:
                window = {
                    "window_id": comparison.get("comparison_id", f"W-{vol.volume_id}"),
                    "start_s": 0.0,
                    "end_s": float("inf"),
                    "volume_id": vol.volume_id,
                }
        if window is not None:
            specs.append((comparison, window))
    return specs


def run_comparisons(
    *,
    bundle: CaseBundle,
    ledger: SegmentLedger,
    comparisons: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    withdrawals: list[dict[str, Any]],
    tolerance: Tolerance,
    readers: dict[str, WindowedMDF],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for comparison, window in _window_specs(bundle, comparisons, windows, None):
        volume = bundle.volume(comparison.get("volume_id"))
        if volume is None and bundle.volumes:
            volume = bundle.volumes[0]
        if volume is None or volume.path not in readers:
            continue
        results.append(
            _compare_same_group(
                comparison=comparison,
                window=window,
                volume=volume,
                ledger=ledger,
                withdrawals=withdrawals,
                tolerance=tolerance,
                readers=readers,
            )
        )
    return results


def detect_reset_collisions(bundle: CaseBundle, ledger: SegmentLedger) -> list[dict[str, Any]]:
    """Document local-second values that recur across restarted legs."""
    diagnostics = []
    readers = _open_readers(bundle)
    try:
        for volume in bundle.volumes:
            reader = readers[volume.path]
            for clock_id in {seg["clock_id"] for seg in ledger.segments if seg.get("role", "base") == "base"}:
                segs = ledger.base_segments(clock_id, volume.volume_id)
                local_spans = []
                for seg in segs:
                    local_spans.append(
                        {
                            "segment_id": seg["segment_id"],
                            "record_range": [seg.get("record_start"), seg.get("record_end")],
                            "local_range_s": [seg.get("local_start_s"), seg.get("local_end_s")],
                            "canonical_mapping": f"canonical = {seg.get('offset_s', 0)} + {seg.get('sign', 1)} * local",
                            "signed_by": seg.get("signed_by"),
                        }
                    )
                ranges = [
                    (float(s["local_range_s"][0]), float(s["local_range_s"][1]))
                    for s in local_spans
                    if s["local_range_s"][0] is not None and s["local_range_s"][1] is not None
                ]
                collisions = []
                for i in range(len(ranges)):
                    for j in range(i + 1, len(ranges)):
                        lo = max(ranges[i][0], ranges[j][0])
                        hi = min(ranges[i][1], ranges[j][1])
                        if hi >= lo:
                            collisions.append(
                                {
                                    "between": [local_spans[i]["segment_id"], local_spans[j]["segment_id"]],
                                    "coincident_local_seconds": [lo, hi],
                                    "reason": REASON_RESET_COLLISION,
                                    "note": "same local second labels exist on distinct restart legs; "
                                    "plot-level pairing across these legs is not comparable",
                                }
                            )
                if collisions:
                    diagnostics.append(
                        {
                            "volume_id": volume.volume_id,
                            "file": volume.path,
                            "clock_id": clock_id,
                            "legs": local_spans,
                            "collisions": collisions,
                        }
                    )
    finally:
        _close_readers(readers)
    return diagnostics


def reconcile_case(
    bundle: CaseBundle,
    *,
    windows_override: list[dict[str, Any]] | None = None,
    measure: bool = True,
) -> dict[str, Any]:
    """Run the full current-view reconciliation for a loaded case."""
    started = time.perf_counter()
    tolerance = bundle.tolerance
    comparisons = bundle.manifest.get("comparisons", []) or _auto_comparisons(bundle, bundle.current_ledger)
    readers = _open_readers(bundle)
    anchor_reports: list[dict[str, Any]] = []
    try:
        # Anchor each (volume, clock, channel) job once against the real MDF.
        anchor_jobs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for seg in bundle.current_ledger.segments:
            if seg.get("role", "base") != "base" or not seg.get("channel"):
                continue
            job_key = (
                str(seg.get("volume_id") or ""),
                str(seg["clock_id"]),
                str(seg["channel"]),
            )
            anchor_jobs.setdefault(job_key, []).append(seg)
        for volume in bundle.volumes:
            reader = readers[volume.path]
            for (seg_volume, clock_id, channel), job_segments in anchor_jobs.items():
                if seg_volume and seg_volume != volume.volume_id:
                    continue
                try:
                    group = reader.find_group(str(channel))
                except KeyError:
                    for seg in job_segments:
                        anchor_reports.append(
                            {
                                "segment_id": seg["segment_id"],
                                "clock_id": clock_id,
                                "volume_id": volume.volume_id,
                                "anchor_status": "channel_not_found",
                                "channel": channel,
                            }
                        )
                    continue
                anchor_reports.extend(
                    bundle.current_ledger.anchor_to_group(
                        reader, group, clock_id=clock_id, channel_name=str(channel)
                    )
                )

        window_specs = _window_specs(bundle, comparisons, bundle.windows, windows_override)
        results = []
        for comparison, window in window_specs:
            volume = bundle.volume(comparison.get("volume_id")) or (
                bundle.volumes[0] if bundle.volumes else None
            )
            if volume is None or volume.path not in readers:
                continue
            results.append(
                _compare_same_group(
                    comparison=comparison,
                    window=window,
                    volume=volume,
                    ledger=bundle.current_ledger,
                    withdrawals=bundle.withdrawals,
                    tolerance=tolerance,
                    readers=readers,
                )
            )

        overlap_checks = []
        comparison_by_id = {r["comparison_id"]: r for r in results}
        for check in bundle.manifest.get("overlap_checks", []) or []:
            overlap_checks.append(
                overlap_cross_check(
                    check=check,
                    bundle=bundle,
                    ledger=bundle.current_ledger,
                    tolerance=tolerance,
                    readers=readers,
                    comparison_results=comparison_by_id,
                )
            )

        collision_diagnostics = detect_reset_collisions(bundle, bundle.current_ledger)
    finally:
        _close_readers(readers)

    report_replay = None
    if bundle.old_report is not None:
        report_replay = replay_report(bundle.old_report, bundle, tolerance=tolerance)

    new_evaluation = None
    if bundle.new_report is not None:
        new_evaluation = evaluate_claims(bundle.new_report, results)
    old_evaluation = None
    if bundle.old_report is not None:
        old_evaluation = evaluate_claims(bundle.old_report, results)

    elapsed = time.perf_counter() - started
    result = {
        "schema": "clock-reconciliation/v1",
        "case_dir": bundle.case_dir,
        "tolerance": tolerance.to_dict(),
        "case_summary": bundle.to_summary(),
        "anchor_reports": anchor_reports,
        "comparisons": results,
        "overlap_checks": overlap_checks,
        "reset_collision_diagnostics": collision_diagnostics,
        "old_report_replay": report_replay,
        "old_report_evaluation_against_current_truth": old_evaluation,
        "new_report_evaluation": new_evaluation,
        "resource": {"wall_seconds": round(elapsed, 6)},
    }
    return to_jsonable(result)


def _auto_comparisons(bundle: CaseBundle, ledger: SegmentLedger) -> list[dict[str, Any]]:
    """Build one comparison per group that carries two signed clock channels."""
    comparisons: list[dict[str, Any]] = []
    seen_groups: set[tuple[str, int, int]] = set()
    readers = _open_readers(bundle)
    try:
        for volume in bundle.volumes:
            reader = readers[volume.path]
            clock_channels: dict[tuple[int, int], dict[str, str]] = {}
            for seg in ledger.segments:
                if seg.get("role", "base") != "base" or not seg.get("channel"):
                    continue
                try:
                    group = reader.find_group(
                        str(seg["channel"]),
                        dg=int(seg["dg"]) if seg.get("dg") is not None else None,
                        cg=int(seg["cg"]) if seg.get("cg") is not None else None,
                    )
                except KeyError:
                    continue
                key = (volume.volume_id, group.dg, group.cg)
                clock_channels.setdefault((group.dg, group.cg), {})[str(seg["clock_id"])] = str(seg["channel"])
                seen_groups.add(key)
            for (dg, cg), clocks in clock_channels.items():
                clock_ids = list(clocks)
                if len(clock_ids) >= 2:
                    comparisons.append(
                        {
                            "comparison_id": f"AUTO-{volume.volume_id}-{dg}-{cg}",
                            "volume_id": volume.volume_id,
                            "dg": dg,
                            "cg": cg,
                            "ref_clock": clock_ids[0],
                            "dut_clock": clock_ids[1],
                            "ref_channel": clocks[clock_ids[0]],
                            "dut_channel": clocks[clock_ids[1]],
                        }
                    )
    finally:
        _close_readers(readers)
    return comparisons
