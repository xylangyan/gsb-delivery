"""Approved query scopes, signatures and the single-change dedup rule.

A package may contain several approved queries whose byte ranges overlap or
abut and which all point at the same original BER slice.  The comparison must
admit that physical change exactly once, while retaining every approval
provenance for audit.

A late signature only extends/corrects the comparison scope it explicitly
approves; earlier report artifacts remain in place.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class Interval:
    start: int
    end: int  # half-open

    def contains(self, start: int, end: int) -> bool:
        return self.start <= start and end <= self.end

    def overlaps(self, other: "Interval") -> bool:
        return self.start < other.end and other.start < self.end

    def touches(self, other: "Interval") -> bool:
        return self.start <= other.end and other.start <= self.end


def parse_interval(value: Any) -> Optional[Interval]:
    if isinstance(value, Interval):
        return value
    if isinstance(value, (list, tuple)) and len(value) == 2:
        start, end = value
        return Interval(int(start), int(end))
    if isinstance(value, dict):
        if "start" in value and "end" in value:
            start, end = int(value["start"]), int(value["end"])
            if value.get("inclusive") or value.get("closed"):
                end += 1
            return Interval(start, end)
        for key in ("range", "byte_range", "interval", "bytes"):
            if key in value:
                return parse_interval(value[key])
    if isinstance(value, str):
        text = value.strip().replace("0x", "")
        if ".." in text:
            left, right = text.split("..", 1)
            return Interval(int(left, 16 if left.startswith("0") else 10),
                            int(right, 16 if right.startswith("0") else 10))
    return None


def coalesce_intervals(intervals: list[Interval]) -> list[Interval]:
    """Union overlapping and abutting (range-adjacent) intervals."""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda item: (item.start, item.end))
    merged: list[Interval] = [ordered[0]]
    for interval in ordered[1:]:
        current = merged[-1]
        if interval.start <= current.end:
            merged[-1] = Interval(current.start, max(current.end, interval.end))
        else:
            merged.append(interval)
    return merged


@dataclass
class QueryScope:
    query_id: str
    source_file: str
    status: str = "approved"
    signer: Optional[str] = None
    signed_at: Optional[str] = None
    volume_scopes: dict[str, list[Interval]] = field(default_factory=dict)
    path_scopes: dict[str, list[str]] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    is_late: bool = False
    corrects: Optional[str] = None
    note: Optional[str] = None

    def all_intervals(self) -> list[Interval]:
        result: list[Interval] = []
        for intervals in self.volume_scopes.values():
            result.extend(intervals)
        return result


@dataclass
class ApprovalSet:
    queries: list[QueryScope] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def approved_queries(self, include_late: bool = True) -> list[QueryScope]:
        return [q for q in self.queries if include_late or not q.is_late]

    def coalesced_for_volume(self, volume_key: str, include_late: bool = True) -> list[Interval]:
        intervals: list[Interval] = []
        for query in self.approved_queries(include_late):
            intervals.extend(query.volume_scopes.get(volume_key, []))
        return coalesce_intervals(intervals)

    def path_scopes_for_volume(self, volume_key: str, include_late: bool = True) -> list[str]:
        paths: list[str] = []
        for query in self.approved_queries(include_late):
            paths.extend(query.path_scopes.get(volume_key, []))
        return paths

    def covering_queries(self, volume_key: str, unit: Interval, include_late: bool = True) -> list[QueryScope]:
        covering = []
        for query in self.approved_queries(include_late):
            for interval in query.volume_scopes.get(volume_key, []):
                if interval.contains(unit.start, unit.end) or interval.overlaps(unit):
                    covering.append(query)
                    break
        return covering

    def as_dict(self) -> dict:
        return {
            "queries": [
                {
                    "query_id": q.query_id,
                    "source_file": q.source_file,
                    "status": q.status,
                    "signer": q.signer,
                    "signed_at": q.signed_at,
                    "is_late": q.is_late,
                    "corrects": q.corrects,
                    "note": q.note,
                    "volume_scopes": {k: [[i.start, i.end] for i in v] for k, v in q.volume_scopes.items()},
                    "path_scopes": q.path_scopes,
                }
                for q in self.queries
            ],
            "errors": self.errors,
        }


def _extract_scopes(doc: dict, source_file: str, is_late: bool) -> list[QueryScope]:
    documents: list[dict] = []
    if isinstance(doc, list):
        documents = [d for d in doc if isinstance(d, dict)]
    elif isinstance(doc, dict):
        for key in ("queries", "approvals", "tickets", "requests", "items", "signatures"):
            if isinstance(doc.get(key), list):
                documents.extend(d for d in doc[key] if isinstance(d, dict))
        if not documents:
            documents = [doc]

    scopes: list[QueryScope] = []
    for index, item in enumerate(documents):
        status = str(item.get("status") or item.get("state") or ("approved" if item.get("approved") is True else "approved"))
        status_lower = status.lower()
        approved = status_lower in ("approved", "accepted", "granted", "signed", "ok", "pass", "passed") or item.get("approved") is True
        late = is_late or bool(item.get("late") or item.get("is_late") or item.get("timing") == "late" or item.get("kind") == "late_signature")
        scope_doc = item.get("scope") if isinstance(item.get("scope"), dict) else item
        volume_scopes: dict[str, list[Interval]] = {}
        path_scopes: dict[str, list[str]] = {}

        raw_ranges = scope_doc.get("slices") or scope_doc.get("ranges") or scope_doc.get("byte_ranges") or scope_doc.get("intervals")
        if raw_ranges is None and ("start" in scope_doc or "range" in scope_doc):
            raw_ranges = [scope_doc]
        if isinstance(raw_ranges, list):
            for volume_key, bucket in _group_ranges(scope_doc, raw_ranges).items():
                intervals = [iv for iv in (parse_interval(r) for r in bucket) if iv is not None]
                if intervals:
                    volume_scopes.setdefault(volume_key, []).extend(intervals)

        raw_paths = scope_doc.get("paths") or scope_doc.get("tag_paths") or scope_doc.get("containers") or scope_doc.get("container_paths")
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        if isinstance(raw_paths, list):
            for path in raw_paths:
                if isinstance(path, str):
                    key = str(scope_doc.get("volume") or scope_doc.get("edition") or "B")
                    path_scopes.setdefault(key, []).append(path)
                elif isinstance(path, dict):
                    key = str(path.get("volume") or path.get("edition") or scope_doc.get("volume") or "B")
                    target = path.get("path") or path.get("container_path") or path.get("tag_path")
                    if target:
                        path_scopes.setdefault(key, []).append(str(target))
                    interval = parse_interval(path)
                    if interval:
                        volume_scopes.setdefault(key, []).append(interval)

        for signature in item.get("signatures", []) if isinstance(item.get("signatures"), list) else []:
            if isinstance(signature, dict) and isinstance(signature.get("scope"), dict):
                sub = _extract_scopes(signature.get("scope"), source_file, late)
                for sub_scope in sub:
                    sub_scope.query_id = str(signature.get("query_id") or item.get("query_id") or item.get("id") or f"{os.path.basename(source_file)}#{index}")
                    sub_scope.signer = signature.get("signer") or signature.get("signer_name")
                    sub_scope.signed_at = signature.get("signed_at") or signature.get("signed_time")
                    sub_scope.is_late = late or bool(signature.get("late"))
                    scopes.append(sub_scope)

        query_id = str(item.get("query_id") or item.get("id") or item.get("ticket_id") or item.get("work_order_id") or f"{os.path.basename(source_file)}#{index}")
        signer = item.get("signer") or item.get("approver") or item.get("approved_by")
        signed_at = item.get("signed_at") or item.get("approved_at") or item.get("signature_time")
        corrects = item.get("corrects") or item.get("corrects_query") or item.get("amends")
        note = item.get("note") or item.get("reason")

        for extra_scope in item.get("additional_scopes", []) if isinstance(item.get("additional_scopes"), list) else []:
            if not isinstance(extra_scope, dict):
                continue
            extra_volume = str(extra_scope.get("volume") or extra_scope.get("edition") or "B")
            for raw_range in extra_scope.get("slices") or extra_scope.get("ranges") or []:
                interval = parse_interval(raw_range)
                if interval:
                    volume_scopes.setdefault(extra_volume, []).append(interval)
            for extra_path in extra_scope.get("paths") or extra_scope.get("tag_paths") or []:
                if isinstance(extra_path, str):
                    path_scopes.setdefault(extra_volume, []).append(extra_path)

        scopes.append(QueryScope(
            query_id=query_id,
            source_file=source_file,
            status=status if approved else f"not_approved:{status}",
            signer=str(signer) if signer else None,
            signed_at=str(signed_at) if signed_at else None,
            volume_scopes={k: coalesce_intervals(v) for k, v in volume_scopes.items()},
            path_scopes=path_scopes,
            raw=item,
            is_late=late,
            corrects=str(corrects) if corrects else None,
            note=str(note) if note else None,
        ))
    return scopes


def _group_ranges(scope_doc: dict, raw_ranges: list[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {}
    explicit_volume = scope_doc.get("volume") or scope_doc.get("edition") or scope_doc.get("target")
    for entry in raw_ranges:
        if isinstance(entry, dict) and ("ranges" in entry or "slices" in entry):
            key = str(entry.get("volume") or entry.get("edition") or explicit_volume or "B")
            grouped.setdefault(key, []).extend(entry.get("ranges") or entry.get("slices") or [])
        elif isinstance(entry, dict) and ("start" in entry or "range" in entry or "byte_range" in entry):
            key = str(entry.get("volume") or entry.get("edition") or explicit_volume or "B")
            grouped.setdefault(key, []).append(entry)
        else:
            key = str(explicit_volume or "B")
            grouped.setdefault(key, []).append(entry)
    return grouped


def load_approval_set(files: list[str], late_files: Optional[list[str]] = None) -> ApprovalSet:
    approval = ApprovalSet()
    late_files = set(late_files or [])
    for path in files:
        approval.source_files.append(path)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
            scopes = _extract_scopes(doc, path, is_late=path in late_files or "late" in os.path.basename(path).lower() or "correction" in os.path.basename(path).lower())
            approval.queries.extend(scopes)
        except Exception as exc:  # noqa: BLE001
            approval.errors.append(f"{path}: {exc}")
    for path in late_files or []:
        if path in approval.source_files:
            continue
        approval.source_files.append(path)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
            approval.queries.extend(_extract_scopes(doc, path, is_late=True))
        except Exception as exc:  # noqa: BLE001
            approval.errors.append(f"{path}: {exc}")
    return approval


def dedup_slice_changes(records: list[Any]) -> tuple[list[Any], list[dict]]:
    """Collapse records that anchor to the same physical original slice.

    ``records`` are :class:`~berdiff.diff.SegmentRecord`-like objects with
    ``slice_key`` and ``classification``.  Returns (admitted_records,
    dedup_events).  The first (most specific) record for a slice key survives;
    the others are recorded as duplicates rather than counted as changes.
    """
    seen: dict[str, Any] = {}
    kept: list[Any] = []
    events: list[dict] = []

    def key_of(record: Any) -> Optional[str]:
        if isinstance(record, dict):
            return record.get("slice_key")
        return getattr(record, "slice_key", None)

    def id_of(record: Any) -> Any:
        if isinstance(record, dict):
            return record.get("record_id")
        return getattr(record, "record_id", None)

    for record in records:
        key = key_of(record)
        if key is None:
            kept.append(record)
            continue
        if key not in seen:
            seen[key] = record
            kept.append(record)
        else:
            winner = seen[key]
            events.append({
                "slice_key": key,
                "dropped_record_id": id_of(record),
                "kept_record_id": id_of(winner),
                "reason": "multiple approved queries/records point at the same original slice; one actual change admitted",
            })
    return kept, events
