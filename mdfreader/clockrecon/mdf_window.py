"""Bounded-memory windowed reader for MDF4 volumes.

The routine inspection task only re-checks a few windows per hundreds-of-MB
volume.  Loading whole channels (the default :class:`mdfreader.Mdf` behaviour)
would blow the 96 MiB extra-memory budget and re-read far more than needed.

This module parses only the block metadata through :class:`mdfreader.mdfinfo4.Info4`
and then fetches exactly the record ranges of interest with ``os.pread`` into
bounded buffers.  It supports the layouts written by this mdfreader snapshot
(standard row-interleaved ``##DT`` records with inline invalidation bytes and
column/per-channel ``##DV``/``##LD``+``##DI`` layouts) plus chained data lists.
Compressed (``##DZ``) or otherwise unsupported layouts raise
:class:`UnsupportedLayout` so callers can fall back to the full mdfreader path.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from typing import Any, Iterator

import numpy as np

from mdfreader.mdfinfo4 import Info4

_HEADER = struct.Struct("<4sI2Q")
_U64 = struct.Struct("<Q")


class UnsupportedLayout(RuntimeError):
    """Raised when a group uses a layout the windowed pread reader cannot serve."""


def _unit_text(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("Comment") or "")
    return str(raw or "")


@dataclass(frozen=True)
class ChannelLayout:
    name: str
    cn_ptr: int
    cn_type: int
    sync_type: int
    data_type: int
    byte_offset: int
    bit_offset: int
    bit_count: int
    flags: int
    invalid_bit_pos: int
    unit: str = ""

    @property
    def byte_width(self) -> int:
        return max(1, (int(self.bit_count) + 7) // 8)

    @property
    def is_bit_packed(self) -> bool:
        return int(self.bit_offset) != 0 or (int(self.bit_count) % 8) != 0


@dataclass
class DataChunk:
    block_ptr: int
    data_start: int
    byte_length: int
    kind: str  # 'data' or 'invalid'
    magic: bytes = b"##DT"

    @property
    def end(self) -> int:
        return self.data_start + self.byte_length


@dataclass
class GroupLayout:
    path: str
    volume_id: str
    dg: int
    cg: int
    batch_id: str | None
    record_count: int
    data_bytes_per_record: int
    invalid_bytes_per_record: int
    record_id_size: int
    channels: dict[str, ChannelLayout] = field(default_factory=dict)
    data_chunks: list[DataChunk] = field(default_factory=list)
    invalid_chunks: list[DataChunk] = field(default_factory=list)
    inline_invalid: bool = False
    read_path: str = "windowed-pread"

    @property
    def physical_stride(self) -> int:
        """Bytes occupied by one record in an interleaved data stream."""
        return (
            int(self.record_id_size)
            + int(self.data_bytes_per_record)
            + (int(self.invalid_bytes_per_record) if self.inline_invalid else 0)
        )

    @property
    def data_stride(self) -> int:
        """Bytes per record in a column/separate-invalidation stream."""
        return int(self.data_bytes_per_record) or self.physical_stride

    def channel(self, name: str) -> ChannelLayout:
        if name not in self.channels:
            raise KeyError(
                f"channel {name!r} not found in group dg={self.dg} cg={self.cg} "
                f"of {self.path}; available: {sorted(self.channels)}"
            )
        return self.channels[name]

    def provenance(self, record_start: int | None, record_end: int | None) -> dict[str, Any]:
        ref: dict[str, Any] = {
            "file": self.path,
            "volume_id": self.volume_id,
            "dg": self.dg,
            "cg": self.cg,
        }
        if self.batch_id is not None:
            ref["batch_id"] = self.batch_id
        if record_start is not None:
            ref["record_start"] = int(record_start)
        if record_end is not None:
            ref["record_end"] = int(record_end)
        span = self.record_file_span(record_start, record_end)
        if span is not None:
            ref["byte_start"], ref["byte_end"] = span
        return ref

    def record_file_span(self, i0: int | None, i1: int | None) -> tuple[int, int] | None:
        """Absolute file byte span covering records [i0, i1)."""
        if i0 is None or i1 is None or i1 <= i0 or not self.data_chunks:
            return None
        stride = self.physical_stride if self.inline_invalid else self.data_stride
        if stride <= 0:
            return None
        start_byte = end_byte = None
        cursor = 0
        for chunk in self.data_chunks:
            capacity = chunk.byte_length // stride
            c_start, c_end = cursor, cursor + capacity
            if i0 < c_end and i1 > c_start:
                local0 = max(i0, c_start) - c_start
                local1 = min(i1, c_end) - c_start
                abs0 = chunk.data_start + local0 * stride
                abs1 = chunk.data_start + local1 * stride
                start_byte = abs0 if start_byte is None else min(start_byte, abs0)
                end_byte = abs1 if end_byte is None else max(end_byte, abs1)
            cursor = c_end
        if start_byte is None:
            return None
        return int(start_byte), int(end_byte)


def _read_header(fd: int, ptr: int) -> tuple[bytes, int, int, int]:
    raw = os.pread(fd, _HEADER.size, ptr)
    if len(raw) < _HEADER.size:
        raise UnsupportedLayout(f"short block header at {ptr}")
    magic, reserved, length, link_count = _HEADER.unpack(raw)
    return magic, int(reserved), int(length), int(link_count)


def _resolve_chunks(fd: int, data_ptr: int) -> tuple[list[DataChunk], list[DataChunk]]:
    """Resolve the DG data pointer into ordered data/invalidation chunks."""
    magic, _reserved, length, link_count = _read_header(fd, data_ptr)
    if magic in (b"##DT", b"##DV"):
        return [DataChunk(data_ptr, data_ptr + _HEADER.size, length - _HEADER.size, "data", magic)], []
    if magic == b"##DI":
        return [], [DataChunk(data_ptr, data_ptr + _HEADER.size, length - _HEADER.size, "invalid", magic)]
    if magic == b"##LD":
        body = data_ptr + _HEADER.size
        next_ptr = _U64.unpack(os.pread(fd, 8, body))[0]  # noqa: F841 (LD next link)
        n_links = max(0, link_count - 1)
        links_raw = os.pread(fd, 8 * n_links, body + 8)
        links = list(struct.unpack(f"<{n_links}Q", links_raw)) if n_links else []
        flags, _count = struct.unpack("<2I", os.pread(fd, 8, body + 8 + 8 * n_links))
        data_links = links
        invalid_links: list[int] = []
        if flags & (1 << 31) and links:
            half = len(links) // 2
            data_links = links[:half]
            invalid_links = links[half:]
        data_chunks: list[DataChunk] = []
        invalid_chunks: list[DataChunk] = []
        for link in data_links:
            if not link:
                continue
            child_magic, _r, child_len, _lc = _read_header(fd, link)
            if child_magic in (b"##DT", b"##DV"):
                data_chunks.append(
                    DataChunk(link, link + _HEADER.size, child_len - _HEADER.size, "data", child_magic)
                )
            elif child_magic == b"##DZ":
                raise UnsupportedLayout(
                    f"compressed data block ##DZ at {link}; use the mdfreader fallback path"
                )
            elif child_magic == b"##DL":
                raise UnsupportedLayout(f"nested data list ##DL at {link} is not windowed")
        for link in invalid_links:
            if not link:
                continue
            child_magic, _r, child_len, _lc = _read_header(fd, link)
            if child_magic == b"##DI":
                invalid_chunks.append(
                    DataChunk(link, link + _HEADER.size, child_len - _HEADER.size, "invalid", child_magic)
                )
        return data_chunks, invalid_chunks
    if magic == b"##DL":
        raise UnsupportedLayout(f"data list block ##DL at {data_ptr} is not windowed")
    raise UnsupportedLayout(f"unsupported data block magic {magic!r} at {data_ptr}")


class WindowedMDF:
    """Read MDF4 channel slices with seek+pread and bounded buffers."""

    def __init__(self, path: str, volume_id: str | None = None, batch_id: str | None = None):
        self.path = os.path.abspath(path)
        self.volume_id = volume_id or os.path.splitext(os.path.basename(self.path))[0]
        self.batch_id = batch_id
        self._fd = os.open(self.path, os.O_RDONLY)
        self._info = Info4(self.path)
        self._groups: list[GroupLayout] | None = None

    def close(self) -> None:
        if getattr(self, "_fd", None) is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "WindowedMDF":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:  # pragma: no cover - defensive
        try:
            self.close()
        except Exception:
            pass

    @property
    def info(self) -> Info4:
        return self._info

    def groups(self) -> list[GroupLayout]:
        if self._groups is not None:
            return self._groups
        groups: list[GroupLayout] = []
        info = self._info
        for dg_ptr, dg in info["DG"].items():
            data_chunks, invalid_chunks = _resolve_chunks(self._fd, int(dg["dg_data"]))
            for cg_ptr, cg in info["CG"][dg_ptr].items():
                channels: dict[str, ChannelLayout] = {}
                for cn_ptr, cn in info["CN"][dg_ptr][cg_ptr].items():
                    name = cn.get("name")
                    if not name:
                        continue
                    channels[str(name)] = ChannelLayout(
                        name=str(name),
                        cn_ptr=int(cn_ptr),
                        cn_type=int(cn.get("cn_type", 0) or 0),
                        sync_type=int(cn.get("cn_sync_type", 0) or 0),
                        data_type=int(cn.get("cn_data_type", 0) or 0),
                        byte_offset=int(cn.get("cn_byte_offset", 0) or 0),
                        bit_offset=int(cn.get("cn_bit_offset", 0) or 0),
                        bit_count=int(cn.get("cn_bit_count", 0) or 0),
                        flags=int(cn.get("cn_flags", 0) or 0),
                        invalid_bit_pos=int(cn.get("cn_invalid_bit_pos", 0) or 0),
                        unit=_unit_text(cn.get("unit")),
                    )
                inline_invalid = bool(int(cg.get("cg_invalid_bytes", 0) or 0)) and not invalid_chunks
                groups.append(
                    GroupLayout(
                        path=self.path,
                        volume_id=self.volume_id,
                        dg=int(dg_ptr),
                        cg=int(cg_ptr),
                        batch_id=self.batch_id,
                        record_count=int(cg.get("cg_cycle_count", 0) or 0),
                        data_bytes_per_record=int(cg.get("cg_data_bytes", 0) or 0),
                        invalid_bytes_per_record=int(cg.get("cg_invalid_bytes", 0) or 0),
                        record_id_size=int(dg.get("dg_rec_id_size", 0) or 0),
                        channels=channels,
                        data_chunks=data_chunks,
                        invalid_chunks=invalid_chunks,
                        inline_invalid=inline_invalid,
                    )
                )
        self._groups = groups
        return groups

    def find_group(self, channel_name: str, dg: int | None = None, cg: int | None = None) -> GroupLayout:
        matches = [
            g
            for g in self.groups()
            if channel_name in g.channels and (dg is None or g.dg == dg) and (cg is None or g.cg == cg)
        ]
        if not matches:
            raise KeyError(f"channel {channel_name!r} not found in {self.path}")
        if len(matches) > 1 and dg is None and cg is None:
            raise KeyError(
                f"channel {channel_name!r} appears in multiple groups of {self.path}; "
                "specify dg/cg"
            )
        return matches[0]

    def _gather_records(self, group: GroupLayout, i0: int, i1: int, stride: int,
                        chunks: list[DataChunk]) -> bytearray:
        """Gather logical records [i0,i1) from ordered chunks into one buffer."""
        n_records = i1 - i0
        buf = bytearray(n_records * stride)
        if stride <= 0 or not chunks:
            return buf
        cursor = 0
        for chunk in chunks:
            capacity = chunk.byte_length // stride
            c_start, c_end = cursor, cursor + capacity
            if i0 < c_end and i1 > c_start:
                local0 = max(i0, c_start) - c_start
                local1 = min(i1, c_end) - c_start
                read_bytes = (local1 - local0) * stride
                dest_offset = (max(i0, c_start) - i0) * stride
                if read_bytes > 0:
                    raw = os.pread(
                        self._fd,
                        read_bytes,
                        chunk.data_start + local0 * stride,
                    )
                    buf[dest_offset:dest_offset + len(raw)] = raw
            cursor = c_end
        return buf

    @staticmethod
    def _decode_numeric(raw: np.ndarray, data_type: int, bit_count: int) -> np.ndarray:
        width = max(1, (int(bit_count) + 7) // 8)
        if data_type == 4:  # float little-endian
            return np.ascontiguousarray(raw).view(f"<f{width}").reshape(-1)
        if data_type == 5:  # float big-endian
            return np.ascontiguousarray(raw).view(f">f{width}").reshape(-1)
        if data_type == 0:  # unsigned little-endian
            return np.ascontiguousarray(raw).view(f"<u{width}").reshape(-1)
        if data_type == 1:  # unsigned big-endian
            return np.ascontiguousarray(raw).view(f">u{width}").reshape(-1)
        if data_type == 2:  # signed little-endian
            return np.ascontiguousarray(raw).view(f"<i{width}").reshape(-1)
        if data_type == 3:  # signed big-endian
            return np.ascontiguousarray(raw).view(f">i{width}").reshape(-1)
        # Unknown fixed-width numeric: return the raw bytes as uint8 rows.
        return raw.copy().reshape(-1, width)

    def _decode_bitpacked(self, record_bytes: np.ndarray, channel: ChannelLayout, n: int) -> np.ndarray:
        """Scalar fallback for non-byte-aligned channels (small windows only)."""
        values = np.empty(n, dtype=np.float64)
        bit_total = int(channel.bit_count)
        for row in range(n):
            word = int.from_bytes(record_bytes[row].tobytes(), byteorder="little")
            bits = (word >> int(channel.bit_offset)) & ((1 << bit_total) - 1)
            if channel.data_type in (2, 3) and bit_total < 64:
                if bits & (1 << (bit_total - 1)):
                    bits -= 1 << bit_total
            values[row] = float(bits)
        return values

    def _invalid_mask(
        self, group: GroupLayout, channel: ChannelLayout, i0: int, i1: int
    ) -> np.ndarray | None:
        n = i1 - i0
        if channel.flags & 0x01:  # CN flag bit0: ALL_INVALID
            return np.ones(n, dtype=bool)
        inv_bytes_per_record = int(group.invalid_bytes_per_record)
        if inv_bytes_per_record <= 0:
            return None
        if group.inline_invalid:
            stride = group.physical_stride
            record_buf = self._gather_records(group, i0, i1, stride, group.data_chunks)
            flat = np.frombuffer(record_buf, dtype=np.uint8).reshape(n, stride)
            inv_offset = int(group.record_id_size) + int(group.data_bytes_per_record)
            inv_view = np.ascontiguousarray(
                flat[:, inv_offset:inv_offset + inv_bytes_per_record]
            )
        elif group.invalid_chunks:
            inv_buf = self._gather_records(
                group, i0, i1, inv_bytes_per_record, group.invalid_chunks
            )
            inv_view = np.frombuffer(inv_buf, dtype=np.uint8).reshape(n, inv_bytes_per_record)
        else:
            return None
        bit_pos = int(channel.invalid_bit_pos)
        byte_index = min(bit_pos // 8, inv_bytes_per_record - 1)
        bit_in_byte = bit_pos % 8
        return ((inv_view[:, byte_index] >> bit_in_byte) & 1).astype(bool)

    def read_channel_slice(
        self,
        group: GroupLayout,
        channel_name: str,
        i0: int,
        i1: int,
    ) -> tuple[np.ndarray, np.ndarray | None]:
        """Read records ``[i0, i1)`` of one channel.

        Returns ``(values, invalid_mask)`` where ``invalid_mask`` is ``None``
        when the group carries no invalidation information for the channel.
        """
        channel = group.channel(channel_name)
        total = int(group.record_count)
        i0 = max(0, min(int(i0), total))
        i1 = max(i0, min(int(i1), total))
        n = i1 - i0
        if n == 0:
            return np.empty(0, dtype=np.float64), None
        if group.inline_invalid:
            stride = group.physical_stride
            record_buf = self._gather_records(group, i0, i1, stride, group.data_chunks)
            flat = np.frombuffer(record_buf, dtype=np.uint8).reshape(n, stride)
            raw = np.ascontiguousarray(
                flat[:, channel.byte_offset:channel.byte_offset + channel.byte_width]
            )
        else:
            stride = group.data_stride
            record_buf = self._gather_records(group, i0, i1, stride, group.data_chunks)
            flat = np.frombuffer(record_buf, dtype=np.uint8).reshape(n, stride)
            raw = np.ascontiguousarray(
                flat[:, channel.byte_offset:channel.byte_offset + channel.byte_width]
            )
        if channel.is_bit_packed and channel.byte_offset == 0 and channel.bit_count % 8:
            values = self._decode_bitpacked(
                flat[:, channel.byte_offset:channel.byte_offset + channel.byte_width],
                channel,
                n,
            )
        else:
            values = self._decode_numeric(raw, channel.data_type, channel.bit_count).astype(
                np.float64, copy=False
            )
        mask = self._invalid_mask(group, channel, i0, i1)
        return values, mask

    def iter_channel_chunks(
        self,
        group: GroupLayout,
        channel_name: str,
        chunk_records: int = 65536,
    ) -> Iterator[tuple[int, int, np.ndarray, np.ndarray | None]]:
        """Yield ``(i0, i1, values, mask)`` in bounded record chunks."""
        total = int(group.record_count)
        for i0 in range(0, total, chunk_records):
            i1 = min(total, i0 + chunk_records)
            values, mask = self.read_channel_slice(group, channel_name, i0, i1)
            yield i0, i1, values, mask

    def find_reset_indices(
        self,
        group: GroupLayout,
        channel_name: str,
        *,
        decrease_eps_s: float = 1e-6,
        chunk_records: int = 65536,
    ) -> list[dict[str, Any]]:
        """Detect clock restarts as backward jumps of a time/master channel.

        A restart is a record whose local timestamp is materially smaller than
        the previous record's (the clock reopened at zero).  Returns ordered
        reset events with the record index and the values on both sides.
        """
        resets: list[dict[str, Any]] = []
        previous_value: float | None = None
        previous_index = -1
        for i0, _i1, values, _mask in self.iter_channel_chunks(
            group, channel_name, chunk_records
        ):
            for offset, value in enumerate(values):
                index = i0 + offset
                value_f = float(value)
                if previous_value is not None and np.isfinite(value_f) and np.isfinite(previous_value):
                    if value_f + decrease_eps_s < previous_value:
                        resets.append(
                            {
                                "at_record": index,
                                "from_value_s": previous_value,
                                "to_value_s": value_f,
                                "jump_s": value_f - previous_value,
                                "previous_record": previous_index,
                            }
                        )
                previous_value = value_f
                previous_index = index
        return resets

    def legs_from_resets(
        self,
        group: GroupLayout,
        channel_name: str,
        resets: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Split a master channel into monotonic legs at restart points."""
        if resets is None:
            resets = self.find_reset_indices(group, channel_name)
        boundaries = [0] + [int(r["at_record"]) for r in resets] + [int(group.record_count)]
        legs: list[dict[str, Any]] = []
        for leg_index, (start, end) in enumerate(zip(boundaries[:-1], boundaries[1:])):
            if end <= start:
                continue
            first, _ = self.read_channel_slice(group, channel_name, start, start + 1)
            last, _ = self.read_channel_slice(group, channel_name, end - 1, end)
            legs.append(
                {
                    "leg_index": leg_index,
                    "record_start": start,
                    "record_end": end,
                    "local_start_s": float(first[0]) if len(first) else None,
                    "local_end_s": float(last[0]) if len(last) else None,
                    "reset_at_end": any(int(r["at_record"]) == end for r in resets),
                }
            )
        return legs


def read_channel_via_mdfreader(
    path: str, channel_name: str
) -> tuple[np.ndarray, np.ndarray | None]:
    """Full-read fallback for layouts the windowed reader cannot serve.

    Correctness over memory: used only for compressed/VLSD/complex files.
    Returns ``(values float64, invalid bool mask or None)``.
    """
    import mdfreader

    mdf = mdfreader.Mdf(path, channel_list=[channel_name], convert_after_read=False, metadata=2)
    data = mdf.get_channel_data(channel_name)
    mask: np.ndarray | None = None
    if isinstance(data, np.ma.MaskedArray):
        mask = np.asarray(data.mask, dtype=bool)
        values = np.asarray(data.filled(0.0), dtype=np.float64)
    else:
        values = np.asarray(data, dtype=np.float64)
    return values, mask
