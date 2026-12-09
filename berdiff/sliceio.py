"""Byte sources with explicit read accounting for bounded-memory slicing.

For a large sealed volume only approved slices, the necessary ancestor headers
and the matched original slices are ever read.  :class:`SliceAccounting` keeps
the evidence of that bound so a report can state actual expansion range and
peak buffer usage instead of assuming the whole volume was loaded.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class SliceAccounting:
    bytes_total: int = 0
    bytes_read: int = 0
    read_calls: int = 0
    nodes_header_inspected: int = 0
    nodes_full_expanded: int = 0
    peak_buffer_bytes: int = 0
    ranges_read: list[tuple[int, int]] = field(default_factory=list)

    def record_read(self, start: int, end: int, buffer_size: Optional[int] = None) -> None:
        size = max(0, end - start)
        self.bytes_read += size
        self.read_calls += 1
        if len(self.ranges_read) < 20000:
            self.ranges_read.append((start, end))
        if buffer_size is not None:
            self.peak_buffer_bytes = max(self.peak_buffer_bytes, buffer_size)
        else:
            self.peak_buffer_bytes = max(self.peak_buffer_bytes, size)

    def as_dict(self) -> dict:
        return {
            "bytes_total": self.bytes_total,
            "bytes_read": self.bytes_read,
            "read_calls": self.read_calls,
            "nodes_header_inspected": self.nodes_header_inspected,
            "nodes_full_expanded": self.nodes_full_expanded,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "ranges_read_count": len(self.ranges_read),
            "ranges_read": self.ranges_read[:200],
            "fraction_of_volume_read": (
                round(self.bytes_read / self.bytes_total, 6) if self.bytes_total else None
            ),
        }


class ByteSource:
    def __init__(self, accounting: Optional[SliceAccounting] = None):
        self.accounting = accounting or SliceAccounting()

    def size(self) -> int:
        raise NotImplementedError

    def read_range(self, start: int, end: int) -> bytes:
        raise NotImplementedError

    def read_all(self) -> bytes:
        return self.read_range(0, self.size())


class MemorySource(ByteSource):
    def __init__(self, data: bytes, accounting: Optional[SliceAccounting] = None, name: str = "<memory>"):
        super().__init__(accounting)
        self.data = data
        self.name = name
        self.accounting.bytes_total = len(data)

    def size(self) -> int:
        return len(self.data)

    def read_range(self, start: int, end: int) -> bytes:
        start = max(0, start)
        end = min(len(self.data), end)
        if end < start:
            return b""
        chunk = self.data[start:end]
        self.accounting.record_read(start, end, len(chunk))
        return chunk


class FileSource(ByteSource):
    """Random-access file source that never buffers the whole file."""

    def __init__(self, path: str, accounting: Optional[SliceAccounting] = None):
        super().__init__(accounting)
        self.path = path
        self._fd = os.open(path, os.O_RDONLY)
        self._size = os.fstat(self._fd).st_size
        self.accounting.bytes_total = self._size

    def size(self) -> int:
        return self._size

    def read_range(self, start: int, end: int) -> bytes:
        start = max(0, start)
        end = min(self._size, end)
        if end <= start:
            return b""
        chunk = os.pread(self._fd, end - start, start)
        self.accounting.record_read(start, end, len(chunk))
        return chunk

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "FileSource":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def read_header_bytes(source: ByteSource, pos: int, max_header: int = 16) -> bytes:
    """Read a small prefix sufficient for tag+length decoding."""
    return source.read_range(pos, min(source.size(), pos + max_header))
