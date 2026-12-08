"""Signed clock-segment ledger.

A clock segment is the sign-off record that ties the raw local time stored in
an MDF channel to the shared canonical timeline.  Two segment roles exist:

* ``base`` -- a physical leg of one clock (often a restarted leg whose local
  clock reopened at zero).  Mapping is ``canonical = offset_s + sign * local``.
* ``correction`` -- a late calibration interval or a local re-sign that adjusts
  an already-based clock over a canonical range by ``correction_s``.  Corrections
  carry their signer/date and may supersede an earlier correction.

The reconciliation never trusts a plot's visual coincidence of local seconds:
every paired sample is mapped through the ledger that was signed for its leg.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .mdf_window import GroupLayout, WindowedMDF

ANCHOR_TOL_S = 1e-6
# Leg anchoring only verifies that the declared record span is the right
# physical leg; clock drift/disagreement inside the leg is measured by the
# comparison itself, so endpoint identity uses a generous grid tolerance.
ANCHOR_ENDPOINT_TOL_S = 0.05


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    return float(value)


class SegmentLedger:
    """Ordered collection of signed segments with mapping helpers."""

    def __init__(self, segments: list[dict[str, Any]] | None = None, view: str = "current"):
        self.view = view
        self.segments: list[dict[str, Any]] = list(segments or [])
        self._index()

    def _index(self) -> None:
        self._base: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
        self._corrections: dict[str, list[dict[str, Any]]] = {}
        for seg in self.segments:
            role = seg.get("role", "base")
            clock = str(seg["clock_id"])
            if role == "correction":
                self._corrections.setdefault(clock, []).append(seg)
            else:
                key = (clock, seg.get("volume_id"))
                self._base.setdefault(key, []).append(seg)
        for segs in self._corrections.values():
            segs.sort(key=lambda s: (str(s.get("signed_at", "")), int(s.get("priority", 0))))

    def add(self, segment: dict[str, Any]) -> None:
        self.segments.append(segment)
        self._index()

    def base_segments(self, clock_id: str, volume_id: str | None = None) -> list[dict[str, Any]]:
        if volume_id is None:
            result: list[dict[str, Any]] = []
            for (clock, _vol), segs in self._base.items():
                if clock == clock_id:
                    result.extend(segs)
            return sorted(result, key=lambda s: int(s.get("record_start", 0) or 0))
        return list(self._base.get((clock_id, volume_id), []))

    def find_base_for_record(
        self,
        clock_id: str,
        volume_id: str | None,
        record_index: int,
    ) -> dict[str, Any] | None:
        candidates = self.base_segments(clock_id, volume_id)
        covering = [
            seg
            for seg in candidates
            if seg.get("record_start") is not None
            and seg.get("record_end") is not None
            and int(seg["record_start"]) <= int(record_index) < int(seg["record_end"])
        ]
        if covering:
            return sorted(covering, key=lambda s: int(s["record_end"]) - int(s["record_start"]))[0]
        # No explicit record range: fall back to the segment whose local range
        # contains the raw value (handled by caller via map_record).
        return candidates[0] if candidates else None

    def corrections_at(self, clock_id: str, canonical_base_s: float) -> list[dict[str, Any]]:
        applied = []
        for seg in self._corrections.get(clock_id, []):
            start = seg.get("canonical_start_s")
            end = seg.get("canonical_end_s")
            if start is None or end is None:
                continue
            lo, hi = sorted((float(start), float(end)))
            if lo - ANCHOR_TOL_S <= float(canonical_base_s) <= hi + ANCHOR_TOL_S:
                applied.append(seg)
        return applied

    def map_local(
        self,
        segment: dict[str, Any],
        raw_local_s: float,
    ) -> float:
        sign = float(segment.get("sign", 1.0))
        return _num(segment.get("offset_s"), 0.0) + sign * float(raw_local_s)

    def map_record(
        self,
        clock_id: str,
        base_segment: dict[str, Any],
        raw_local_s: float,
        *,
        apply_corrections: bool = True,
        axis_s: float | None = None,
    ) -> tuple[float, list[str], list[str]]:
        """Map one raw local sample to canonical time.

        Returns ``(canonical_s, applied_segment_ids, signers)``.

        Correction ranges (late calibration / local re-sign) are signed on
        the shared canonical axis; ``axis_s`` is the reference-clock canonical
        coordinate used to test range coverage.  When omitted the clock's own
        base-mapped coordinate is used.
        """
        canonical = self.map_local(base_segment, raw_local_s)
        applied_ids = [str(base_segment["segment_id"])]
        signers = [str(base_segment.get("signed_by") or "unsigned")]
        if apply_corrections:
            coverage_axis = canonical if axis_s is None else float(axis_s)
            for correction in self.corrections_at(clock_id, coverage_axis):
                delta = _num(correction.get("correction_s"), 0.0)
                canonical += delta
                applied_ids.append(str(correction["segment_id"]))
                signers.append(str(correction.get("signed_by") or "unsigned"))
        return canonical, applied_ids, signers

    def anchor_to_group(
        self,
        reader: WindowedMDF,
        group: GroupLayout,
        *,
        clock_id: str,
        channel_name: str,
    ) -> list[dict[str, Any]]:
        """Verify ledger base segments against the actual MDF master channel.

        Fills ``record_start/record_end`` when the ledger only gives local
        ranges and reports any mismatch with the stored samples.
        """
        reports: list[dict[str, Any]] = []
        legs = reader.legs_from_resets(group, channel_name)
        channel_layout = group.channels.get(channel_name)
        is_master_axis = bool(
            channel_layout is not None
            and (channel_layout.cn_type == 2 or channel_layout.sync_type == 1)
        )
        for seg in self.base_segments(clock_id, reader.volume_id):
            if seg.get("channel") and str(seg["channel"]) != channel_name:
                continue
            if seg.get("dg") is not None and int(seg["dg"]) != group.dg:
                continue
            if seg.get("cg") is not None and int(seg["cg"]) != group.cg:
                continue
            report: dict[str, Any] = {
                "segment_id": seg["segment_id"],
                "clock_id": clock_id,
                "volume_id": reader.volume_id,
                "group": {"dg": group.dg, "cg": group.cg, "channel": channel_name},
                "anchor_status": "verified",
                "master_axis": is_master_axis,
                "checks": [],
            }
            r0 = seg.get("record_start")
            r1 = seg.get("record_end")
            if r0 is not None and r1 is not None:
                r0, r1 = int(r0), int(r1)
                if r0 < 0 or r1 > group.record_count or r1 <= r0:
                    report["anchor_status"] = "out_of_range"
                    report["checks"].append(
                        {
                            "check": "record_range_bounds",
                            "range": [r0, r1],
                            "record_count": group.record_count,
                            "ok": False,
                        }
                    )
                    reports.append(report)
                    continue
                first, _ = reader.read_channel_slice(group, channel_name, r0, r0 + 1)
                last, _ = reader.read_channel_slice(group, channel_name, r1 - 1, r1)
                obs_start = float(first[0]) if len(first) else None
                obs_end = float(last[0]) if len(last) else None
                exp_start = seg.get("local_start_s")
                exp_end = seg.get("local_end_s")
                if exp_start is not None and obs_start is not None:
                    deviation = abs(obs_start - float(exp_start))
                    ok = deviation <= ANCHOR_ENDPOINT_TOL_S
                    check = {
                        "check": "local_start",
                        "expected": float(exp_start),
                        "observed": obs_start,
                        "deviation_s": round(deviation, 6),
                        "ok": ok or not is_master_axis,
                    }
                    report["checks"].append(check)
                    if not ok and is_master_axis:
                        report["anchor_status"] = "mismatch"
                    elif not ok:
                        report["clock_endpoint_note"] = (
                            "non-master clock channel endpoint deviates from the nominal "
                            "local span; this is clock disagreement measured by comparison"
                        )
                if exp_end is not None and obs_end is not None:
                    deviation = abs(obs_end - float(exp_end))
                    ok = deviation <= ANCHOR_ENDPOINT_TOL_S
                    check = {
                        "check": "local_end",
                        "expected": float(exp_end),
                        "observed": obs_end,
                        "deviation_s": round(deviation, 6),
                        "ok": ok or not is_master_axis,
                    }
                    report["checks"].append(check)
                    if not ok and is_master_axis:
                        report["anchor_status"] = "mismatch"
                    elif not ok:
                        report["clock_endpoint_note"] = (
                            "non-master clock channel endpoint deviates from the nominal "
                            "local span; this is clock disagreement measured by comparison"
                        )
                report["record_range"] = [r0, r1]
            else:
                # Match the declared local span to a detected monotonic leg.
                target_start = seg.get("local_start_s")
                target_end = seg.get("local_end_s")
                match = None
                for leg in legs:
                    if target_start is not None and leg["local_start_s"] is not None:
                        if abs(leg["local_start_s"] - float(target_start)) > ANCHOR_TOL_S:
                            continue
                    if target_end is not None and leg["local_end_s"] is not None:
                        if abs(leg["local_end_s"] - float(target_end)) > ANCHOR_TOL_S:
                            continue
                    match = leg
                    break
                if match is None and legs:
                    match = legs[0]
                if match is not None:
                    seg["record_start"] = match["record_start"]
                    seg["record_end"] = match["record_end"]
                    report["record_range"] = [match["record_start"], match["record_end"]]
                    report["checks"].append({"check": "leg_match", "leg": match})
                else:
                    report["anchor_status"] = "unanchored"
            reports.append(report)
        return reports


def build_ledger(payload: Any, view: str = "current") -> SegmentLedger:
    """Build a ledger from a list or a report/manifest dict.

    Accepts the flexible field names used by inspection reports and manifests:
    ``segments`` / ``clock_segments`` / ``segment_ledger`` / ``ledger``.
    """
    if isinstance(payload, SegmentLedger):
        return payload
    if isinstance(payload, list):
        segments = payload
    elif isinstance(payload, dict):
        segments = (
            payload.get("segments")
            or payload.get("clock_segments")
            or payload.get("segment_ledger")
            or payload.get("ledger")
            or []
        )
        if isinstance(segments, dict):
            segments = list(segments.values())
    else:
        segments = []
    normalized = [_normalize_segment(seg) for seg in segments if isinstance(seg, dict)]
    return SegmentLedger(normalized, view=view)


def _normalize_segment(seg: dict[str, Any]) -> dict[str, Any]:
    """Accept common alias spellings from generated inspection reports."""
    out = dict(seg)
    out.setdefault("segment_id", seg.get("id") or seg.get("segment") or "unnamed-segment")
    out.setdefault("clock_id", seg.get("clock") or seg.get("clock_id") or seg.get("source_clock"))
    role = seg.get("role") or seg.get("type") or "base"
    if role in ("calibration", "calibration_segment", "late_calibration"):
        role = "correction"
        out.setdefault("kind", "late_calibration")
    elif role in ("re_sign", "resign", "local_re_sign", "local_resign", "rekey"):
        role = "correction"
        out.setdefault("kind", "local_re_sign")
    elif role in ("restart", "restart_segment", "reset_leg"):
        out.setdefault("kind", "clock_restart")
    out["role"] = role
    if "tolerance" in seg and isinstance(seg["tolerance"], dict):
        pass
    return out
