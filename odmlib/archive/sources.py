"""Streaming row sources, read metering and a byte-offset batch index.

The 120,000-row archive table is never materialized. The full review streams
JSONL/CSV line by line and records a contiguous byte range per batch in
:class:`BatchIndex`. A corrected-signature run seeks only the ranges of
the affected batches, which makes the measured new-read volume a small
fraction of a full re-review and keeps peak memory bounded.
"""

from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional


@dataclass
class ReadMeter:
    """Counts archive-source bytes/rows actually fetched by the pipeline."""

    bytes_read: int = 0
    row_bytes_read: int = 0
    contract_bytes_read: int = 0
    ledger_bytes_read: int = 0
    cache_bytes_read: int = 0
    rows_read: int = 0
    reads: int = 0
    files: list[str] = field(default_factory=list)

    def add_bytes(self, count: int, *, category: str = "row") -> None:
        self.bytes_read += count
        if category == "row":
            self.row_bytes_read += count
        elif category == "contract":
            self.contract_bytes_read += count
        elif category == "ledger":
            self.ledger_bytes_read += count
        elif category == "cache":
            self.cache_bytes_read += count

    def add_row(self) -> None:
        self.rows_read += 1

    def note_file(self, path: str) -> None:
        if path not in self.files:
            self.files.append(path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bytes_read": self.bytes_read,
            "row_bytes_read": self.row_bytes_read,
            "contract_bytes_read": self.contract_bytes_read,
            "ledger_bytes_read": self.ledger_bytes_read,
            "cache_bytes_read": self.cache_bytes_read,
            "rows_read": self.rows_read,
            "reads": self.reads,
            "files": list(self.files),
        }


@dataclass
class ByteRange:
    start: int
    end: int
    count: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end, "count": self.count}

    @classmethod
    def from_dict(cls, data: dict[str, int]) -> "ByteRange":
        return cls(start=int(data["start"]), end=int(data["end"]), count=int(data.get("count", 0)))


@dataclass
class BatchIndex:
    """batch_id -> ordered contiguous byte ranges in the JSONL source."""

    source_path: str
    batch_order: list[str] = field(default_factory=list)
    ranges: dict[str, list[ByteRange]] = field(default_factory=dict)
    total_rows: int = 0

    def ranges_for(self, batch_id: str) -> list[ByteRange]:
        return self.ranges.get(batch_id, [])

    def batch_ids(self) -> list[str]:
        return list(self.batch_order)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "batch_order": self.batch_order,
            "total_rows": self.total_rows,
            "ranges": {
                batch_id: [item.to_dict() for item in ranges]
                for batch_id, ranges in self.ranges.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BatchIndex":
        index = cls(
            source_path=str(data.get("source_path", "")),
            batch_order=list(data.get("batch_order", [])),
            total_rows=int(data.get("total_rows", 0)),
        )
        for batch_id, ranges in (data.get("ranges") or {}).items():
            index.ranges[batch_id] = [ByteRange.from_dict(item) for item in ranges]
        return index

    def write_json(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=True)

    @classmethod
    def read_json(cls, path: str) -> "BatchIndex":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))


def _decode_line(raw_line: bytes) -> str:
    return raw_line.decode("utf-8", errors="replace")


def iter_jsonl_rows(
    path: str,
    meter: Optional[ReadMeter] = None,
    *,
    build_index: Optional[BatchIndex] = None,
    batch_key: str = "batch_id",
) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield ``(1-based line number, row dict)`` from a JSONL file.

    When ``build_index`` is supplied, byte ranges per batch are recorded
    during the streaming pass.
    """
    if meter is not None:
        meter.note_file(path)
    with open(path, "rb") as handle:
        line_number = 0
        while True:
            start = handle.tell()
            raw_line = handle.readline()
            if not raw_line:
                break
            end = handle.tell()
            line_number += 1
            if meter is not None:
                meter.add_bytes(len(raw_line), category="row")
                meter.reads += 1
            stripped = raw_line.strip()
            if not stripped:
                continue
            row = json.loads(_decode_line(stripped))
            if meter is not None:
                meter.add_row()
            if build_index is not None:
                batch_id = str(row.get(batch_key) or "")
                if batch_id:
                    ranges = build_index.ranges.setdefault(batch_id, [])
                    if ranges and ranges[-1].end == start:
                        ranges[-1].end = end
                        ranges[-1].count += 1
                    else:
                        ranges.append(ByteRange(start=start, end=end, count=1))
                    if batch_id not in build_index.batch_order:
                        build_index.batch_order.append(batch_id)
                    build_index.total_rows += 1
            yield line_number, row


def read_batch_ranges_jsonl(
    path: str,
    index: BatchIndex,
    batch_ids: list[str],
    meter: Optional[ReadMeter] = None,
) -> list[tuple[str, int, dict[str, Any]]]:
    """Read only the indexed byte ranges of the requested batches.

    Returns ``(batch_id, line_number_within_batch, row)`` in source order.
    """
    if meter is not None:
        meter.note_file(path)
    results: list[tuple[str, int, dict[str, Any]]] = []
    with open(path, "rb") as handle:
        for batch_id in batch_ids:
            ordinal = 0
            for byte_range in index.ranges_for(batch_id):
                handle.seek(byte_range.start)
                payload = handle.read(byte_range.end - byte_range.start)
                if meter is not None:
                    meter.add_bytes(len(payload), category="row")
                    meter.reads += 1
                for raw_line in payload.splitlines():
                    if not raw_line.strip():
                        continue
                    ordinal += 1
                    row = json.loads(_decode_line(raw_line.strip()))
                    if meter is not None:
                        meter.add_row()
                    results.append((batch_id, ordinal, row))
    return results


class CountingTextReader:
    """Text file wrapper that counts UTF-8 bytes consumed via readline."""

    def __init__(self, path: str, meter: Optional[ReadMeter] = None, category: str = "row"):
        self._handle = open(path, "r", encoding="utf-8", newline="")
        self._meter = meter
        self._category = category
        if meter is not None:
            meter.note_file(path)

    def readline(self) -> str:
        line = self._handle.readline()
        if self._meter is not None and line:
            self._meter.add_bytes(len(line.encode("utf-8")), category=self._category)
            self._meter.reads += 1
        return line

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> "CountingTextReader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def iter_csv_rows(path: str, meter: Optional[ReadMeter] = None) -> Iterator[dict[str, Any]]:
    """Stream a CSV file as row dicts (single-line records in the case layout)."""
    with CountingTextReader(path, meter) as reader:
        dict_reader = csv.DictReader(reader)
        for row in dict_reader:
            if meter is not None:
                meter.add_row()
            yield dict(row)


def iter_table_rows(path: str, meter: Optional[ReadMeter] = None) -> Iterator[dict[str, Any]]:
    """Dispatch on extension: ``.jsonl``/``.ndjson``, ``.json`` list or ``.csv``."""
    lower = path.lower()
    if lower.endswith(".csv"):
        yield from iter_csv_rows(path, meter)
        return
    if lower.endswith(".json"):
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if meter is not None:
            meter.add_bytes(os.path.getsize(path), category="row")
        if isinstance(payload, list):
            for row in payload:
                if meter is not None:
                    meter.add_row()
                yield dict(row)
        elif isinstance(payload, dict) and "rows" in payload:
            for row in payload["rows"]:
                if meter is not None:
                    meter.add_row()
                yield dict(row)
        return
    for _line_number, row in iter_jsonl_rows(path, meter):
        yield row


def load_json_records(path: str, meter: Optional[ReadMeter] = None) -> list[dict[str, Any]]:
    """Load a small JSONL/JSON/CSV ledger (signatures, corrections)."""
    records = list(iter_table_rows(path, meter))
    return records


def canonical_json_bytes(payload: Any) -> bytes:
    """Deterministic canonical JSON encoding used for signature digests."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def digest_rows(rows: list[dict[str, Any]], alg: str = "sha256") -> str:
    """Digest the canonical concatenation of covered row records."""
    import hashlib

    hasher = hashlib.new(alg)
    hasher.update(b"gsb-archive-batch-signature-v1\n")
    for row in rows:
        hasher.update(canonical_json_bytes(row))
        hasher.update(b"\n")
    return hasher.hexdigest()
