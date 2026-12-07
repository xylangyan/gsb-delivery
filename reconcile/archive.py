"""Range-registered long archive access.

For a long archive each business key's old receipts and per-device microsecond
sheets are registered by byte ranges in JSONL files (plus optional concatenated
BSON UTCdatetime documents).  Reconciliation only ever loads the ranges of one
(key, shift) scope; unrelated shifts and devices are never pulled into the same
enumeration, and calibration combinations of independent scopes are never
cross-joined.

The on-disk shapes contain only ordinary mappings/scalars and ISO timezone
dates, except the legacy ``*.bson`` stream whose date column is BSON
UTCdatetime decoded by the vendored ``bson`` library.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .model import CaseBundle, Device, Point, Receipt
from .timebase import bson_utc_ms, iter_bson_stream, parse_iso


@dataclass(frozen=True)
class ByteRange:
    offset: int
    length: int

    @classmethod
    def from_plain(cls, obj: dict[str, Any]) -> "ByteRange":
        return cls(offset=int(obj["offset"]), length=int(obj["length"]))


class LongArchive:
    """Read a ``data/long_archive`` style directory described by ``index.json``."""

    INDEX_NAME = "index.json"

    def __init__(self, root: str | Path, index: dict[str, Any]):
        self.root = Path(root)
        self.index = index

    @classmethod
    def load(cls, root: str | Path) -> "LongArchive":
        root = Path(root)
        index = json.loads((root / cls.INDEX_NAME).read_text(encoding="utf-8"))
        if index.get("format") != "gsb-reconcile-long-archive/1":
            raise ValueError(f"{root / cls.INDEX_NAME}: unsupported archive format")
        return cls(root=root, index=index)

    @property
    def files(self) -> dict[str, str]:
        return dict(self.index.get("files", {}))

    def scopes(self) -> list[tuple[str, str]]:
        result = []
        for business_key, key_doc in self.index.get("keys", {}).items():
            for shift_id in key_doc.get("shifts", {}):
                result.append((business_key, shift_id))
        return result

    def scope_spec(self, business_key: str, shift_id: str) -> dict[str, Any]:
        try:
            return self.index["keys"][business_key]["shifts"][shift_id]
        except KeyError as exc:
            raise KeyError(
                f"no registered scope {business_key}/{shift_id}; "
                f"available: {self.scopes()}") from exc

    def _read_range_bytes(self, file_key: str, rng: ByteRange) -> bytes:
        filename = self.files[file_key]
        path = self.root / filename
        with path.open("rb") as handle:
            handle.seek(rng.offset)
            chunk = handle.read(rng.length)
        if len(chunk) != rng.length:
            raise ValueError(f"short read at {path} range {rng}")
        return chunk

    def read_range_record(self, range_obj: dict[str, Any]) -> dict[str, Any]:
        rng = ByteRange.from_plain(range_obj)
        chunk = self._read_range_bytes(range_obj.get("file", "receipts"), rng)
        return json.loads(chunk.decode("utf-8"))

    def iter_ranged_records(self, range_objs: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        for range_obj in range_objs:
            yield self.read_range_record(range_obj)

    def load_receipts(self, business_key: str, shift_id: str,
                      from_bson: bool = False) -> tuple[Receipt, ...]:
        spec = self.scope_spec(business_key, shift_id)
        if from_bson:
            return self._load_bson_receipts(business_key, shift_id, spec)
        receipts = []
        for range_obj in spec.get("receipt_ranges", []):
            record = self.read_range_record(range_obj)
            receipts.append(Receipt.from_plain(
                record, business_key=business_key, shift_id=shift_id,
            ))
        return tuple(sorted(receipts, key=lambda r: r.order))

    def _load_bson_receipts(self, business_key: str, shift_id: str,
                            spec: dict[str, Any]) -> tuple[Receipt, ...]:
        bson_key = spec.get("bson_file", "bson")
        bson_ranges = spec.get("bson_ranges", [])
        if not bson_ranges:
            raise ValueError(f"scope {business_key}/{shift_id} has no BSON receipt ranges")
        receipts = []
        for range_obj in bson_ranges:
            chunk = self._read_range_bytes(range_obj.get("file", bson_key),
                                           ByteRange.from_plain(range_obj))
            docs = list(iter_bson_stream(chunk))
            if len(docs) != 1:
                raise ValueError("each BSON range must contain exactly one document")
            _offset, _length, doc = docs[0]
            archived = doc["archived_at"]
            ms = bson_utc_ms(archived)
            receipts.append(Receipt(
                rid=str(doc["receipt_no"]),
                order=int(doc.get("seq", 0)),
                bson_ms=ms,
                business_key=business_key,
                shift_id=shift_id,
                archived_at_iso=archived.isoformat(),
                source=f"bson:{self.files.get(range_obj.get('file', bson_key), '?')}#{doc['receipt_no']}",
            ))
        return tuple(sorted(receipts, key=lambda r: r.order))

    def load_devices(self, business_key: str, shift_id: str) -> tuple[Device, ...]:
        spec = self.scope_spec(business_key, shift_id)
        point_records: list[dict[str, Any]] = []
        for range_obj in spec.get("point_ranges", []):
            point_records.append(self.read_range_record(range_obj))
        devices = []
        for device_spec in spec.get("devices", []):
            did = str(device_spec["did"])
            points = []
            for record in point_records:
                if str(record.get("shift_id", shift_id)) != shift_id:
                    continue
                if str(record["device"]) != did:
                    continue
                points.append(Point(
                    pid=str(record["pid"]),
                    raw_us=int(record["raw_us"]),
                    seq=int(record.get("seq", len(points))),
                    label=record.get("label"),
                ))
            points.sort(key=lambda p: p.seq)
            devices.append(Device(
                did=did,
                label=str(device_spec.get("label", did)),
                points=tuple(points),
                permits=tuple(int(v) for v in device_spec["permits"]),
            ))
        return tuple(devices)

    def load_bundle(self, business_key: str, shift_id: str,
                    from_bson_receipts: bool = False) -> CaseBundle:
        spec = self.scope_spec(business_key, shift_id)
        return CaseBundle(
            business_key=business_key,
            shift_id=shift_id,
            receipts=self.load_receipts(business_key, shift_id, from_bson=from_bson_receipts),
            devices=self.load_devices(business_key, shift_id),
            base_iso=str(spec.get("base_iso", "1970-01-01T00:00:00+00:00")),
            source=f"long-archive:{self.root}",
        )

    def describe(self) -> list[dict[str, Any]]:
        out = []
        for key, shift in self.scopes():
            spec = self.scope_spec(key, shift)
            out.append({
                "business_key": key,
                "shift_id": shift,
                "receipt_ranges": len(spec.get("receipt_ranges", [])),
                "point_ranges": len(spec.get("point_ranges", [])),
                "bson_ranges": len(spec.get("bson_ranges", [])),
                "devices": [d["did"] for d in spec.get("devices", [])],
            })
        return out


def load_case_file(path: str | Path) -> CaseBundle:
    """Load a standalone plain-JSON case bundle (``CaseBundle.to_plain`` shape)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return CaseBundle.from_plain(data, source=str(path))


def load_evidence_file(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "tickets" in data:
        return list(data["tickets"])
    if isinstance(data, list):
        return list(data)
    raise ValueError(f"evidence file {path} must contain a list or {{'tickets': [...]}}")
