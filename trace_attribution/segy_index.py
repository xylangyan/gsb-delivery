"""Sequential physical-trace scan built on the frozen Segpy package.

The scan walks the volume in ordinary physical trace order (zero-based
ordinals) using Segpy's own reel-header/trace-header packers and the same
stride rule as ``segpy.toolkit.catalog_traces``.  Only the 240 byte trace
headers are unpacked; sample bodies are never read here.  The resulting
:class:`VolumeIndex` carries the original trace-header start offset and the
derived actual sample byte range for every trace, which is what the
attribution manifest hands back for review.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any, Iterable

from segpy.binary_reel_header import BinaryReelHeader
from segpy.datatypes import (DATA_SAMPLE_FORMAT_TO_SEG_Y_TYPE,
                             SEG_Y_TYPE_TO_CTYPE,
                             SEG_Y_TYPE_DESCRIPTION)
from segpy.encoding import ASCII
from segpy.packer import make_header_packer
from segpy.toolkit import (TRACE_HEADER_NUM_BYTES,
                            TEXTUAL_HEADER_NUM_BYTES,
                            bytes_per_sample,
                            guess_textual_header_encoding,
                            read_binary_reel_header,
                            read_extended_textual_headers,
                            read_textual_reel_header)
from segpy.trace_header import TraceHeaderRev1

from .model import ConditionKey, Receipt, TraceInfo, VolumeIndex


class SegyScanError(ValueError):
    """Raised when a SEG-Y volume cannot be scanned for attribution."""


def _extract_key_value(header: Any, raw_header: bytes, key: ConditionKey,
                       endian: str) -> int:
    if key.field_name is not None:
        value = getattr(header, key.field_name)
        if value is None:
            return 0
        return int(value)
    start = key.byte_start
    end = key.byte_end
    width = end - start
    signed = width in (1, 2, 4, 8)
    fmt_char = {1: "b" if signed else "B",
                2: "h" if signed else "H",
                4: "i" if signed else "I",
                8: "q" if signed else "Q"}[width]
    return struct.unpack(endian + fmt_char, raw_header[start:end])[0]


def _required_keys(receipt: Receipt | None,
                   extra_keys: Iterable[ConditionKey] = ()) -> tuple[ConditionKey, ...]:
    keys: list[ConditionKey] = list(extra_keys)
    seen = {key.label for key in keys}
    if receipt is not None:
        for station in receipt.stations_flat:
            for key, _values in station.conditions:
                if key.label not in seen:
                    keys.append(key)
                    seen.add(key.label)
    return tuple(keys)


def scan_volume(path: str | Path,
                receipt: Receipt | None = None,
                endian: str = ">",
                extra_keys: Iterable[ConditionKey] = ()) -> VolumeIndex:
    """Scan ``path`` in physical order and build the compact header index.

    Args:
        path: Path to the SEG-Y file.
        receipt: Optional receipt whose condition keys are extracted per
            trace and indexed by value.
        endian: ``'>'`` for standard big-endian SEG-Y (default) or ``'<'``.
        extra_keys: Additional :class:`ConditionKey` values to extract.
    """
    if endian not in (">", "<"):
        raise SegyScanError("endian must be '>' or '<', got {!r}".format(endian))

    file_path = Path(path)
    file_size = file_path.stat().st_size if file_path.exists() else -1
    keys = _required_keys(receipt, extra_keys)
    need_raw_bytes = any(key.is_byte_slice for key in keys)

    try:
        with file_path.open("rb") as fh:
            encoding = guess_textual_header_encoding(fh) or ASCII
            read_textual_reel_header(fh, encoding)
            binary_header = read_binary_reel_header(fh, BinaryReelHeader, endian=endian)
            read_extended_textual_headers(fh, binary_header, encoding)

            try:
                bps = bytes_per_sample(binary_header)
                format_code = int(binary_header.data_sample_format)
                seg_y_type = DATA_SAMPLE_FORMAT_TO_SEG_Y_TYPE[format_code]
                ctype = SEG_Y_TYPE_TO_CTYPE[seg_y_type]
                sample_type = SEG_Y_TYPE_DESCRIPTION.get(seg_y_type, str(seg_y_type))
            except (KeyError, TypeError, ValueError) as exc:
                raise SegyScanError(
                    "unsupported data sample format {!r} in {}".format(
                        getattr(binary_header, "data_sample_format", None), file_path)) from exc

            header_packer = make_header_packer(TraceHeaderRev1, endian)
            first_trace_offset = fh.tell()
            if first_trace_offset < TEXTUAL_HEADER_NUM_BYTES + 400:
                raise SegyScanError(
                    "file {} too short to contain the reel header".format(file_path))

            traces: list[TraceInfo] = []
            key_ordinals: dict[tuple[str, Any], list[int]] = {}
            index_by_key: dict[str, dict[Any, list[int]]] = {key.label: {} for key in keys}

            position = first_trace_offset
            ordinal = 0
            while True:
                fh.seek(position)
                raw_header = fh.read(TRACE_HEADER_NUM_BYTES)
                if len(raw_header) < TRACE_HEADER_NUM_BYTES:
                    break
                try:
                    trace_header = header_packer.unpack(raw_header)
                except (ValueError, struct.error) as exc:
                    raise SegyScanError(
                        "cannot unpack trace header at byte offset {} in {}".format(
                            position, file_path)) from exc

                sample_count = int(trace_header.num_samples)
                sample_byte_length = sample_count * bps
                samples_offset = position + TRACE_HEADER_NUM_BYTES

                key_values: dict[str, Any] = {}
                for key in keys:
                    if key.is_byte_slice:
                        value = _extract_key_value(trace_header, raw_header, key, endian)
                    else:
                        value = _extract_key_value(trace_header, raw_header, key, endian)
                    key_values[key.label] = value
                    index_by_key[key.label].setdefault(value, []).append(ordinal)

                traces.append(TraceInfo(
                    ordinal=ordinal,
                    header_offset=position,
                    sample_count=sample_count,
                    samples_offset=samples_offset,
                    sample_byte_length=sample_byte_length,
                    key_values=key_values,
                ))

                position = samples_offset + sample_byte_length
                ordinal += 1

            scan_end = position
            trailing = max(0, file_size - scan_end) if file_size >= 0 else 0

    except OSError as exc:
        raise SegyScanError("cannot read SEG-Y {}: {}".format(file_path, exc)) from exc

    for key in keys:
        for value, ordinals in index_by_key[key.label].items():
            key_ordinals[(key.label, value)] = ordinals

    return VolumeIndex(
        path=str(file_path),
        file_size=file_size,
        num_traces=len(traces),
        endian=endian,
        revision_raw=int(getattr(binary_header, "format_revision_num", 0) or 0),
        sample_format_code=format_code,
        sample_type=sample_type,
        bytes_per_sample=bps,
        scan_end_offset=scan_end,
        trailing_bytes=trailing,
        traces=traces,
        key_ordinals=key_ordinals,
    )


def trace_byte_ranges(volume: VolumeIndex, ordinal: int) -> dict[str, int]:
    """Return the recorded header/sample byte ranges for one physical trace."""
    trace = volume.traces[ordinal]
    return {
        "trace_header_offset": trace.header_offset,
        "trace_header_byte_length": TRACE_HEADER_NUM_BYTES,
        "sample_byte_offset_start": trace.samples_offset,
        "sample_byte_offset_end": trace.samples_offset + trace.sample_byte_length,
        "sample_byte_length": trace.sample_byte_length,
    }


def read_raw_trace_bytes(path: str | Path, offset: int, length: int) -> bytes:
    """Read an exact byte range from a SEG-Y file (used by reconciliation)."""
    with Path(path).open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(length)
    if len(chunk) != length:
        raise SegyScanError(
            "short read at offset {} length {} (got {})".format(offset, length, len(chunk)))
    return chunk
