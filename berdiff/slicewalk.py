"""Bounded structural walking for large sealed BER volumes.

Instead of loading a multi-megabyte archive, this walker inspects only TLV
headers along the necessary ancestor chain, skips unrelated value ranges by
offset arithmetic, and reads in full only the matched original slices.  All
reads pass through :class:`~berdiff.sliceio.ByteSource` and are accounted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .ber import parse_tag, parse_length, parse_tlv, TLV
from .manifest import parse_path, SegmentMatcher
from .sliceio import ByteSource, SliceAccounting


@dataclass
class Header:
    tag: object
    start: int
    tag_end: int
    value_start: int
    end: Optional[int]
    length: int
    indefinite: bool


def _read_header(source: ByteSource, pos: int, limit: int) -> Header:
    prefix = source.read_range(pos, min(limit, pos + 32))
    if not prefix:
        raise ValueError(f"no bytes at offset {pos}")
    tag, after_tag = parse_tag(prefix, 0, base=pos)
    length, indefinite, after_len = parse_length(prefix, after_tag, base=pos)
    value_start = pos + after_len
    if indefinite:
        end = None
    else:
        end = value_start + length
        if end > source.size():
            raise ValueError(f"TLV at {pos} overruns file (declared end {end}, size {source.size()})")
    source.accounting.nodes_header_inspected += 1
    return Header(tag=tag, start=pos, tag_end=pos + after_tag, value_start=value_start,
                  end=end, length=length, indefinite=indefinite)


def iter_child_headers(source: ByteSource, value_start: int, end: int) -> list[Header]:
    """List direct child headers of a constructed container value range."""
    headers: list[Header] = []
    pos = value_start
    while pos < end:
        header = _read_header(source, pos, end)
        if header.indefinite:
            # Indefinite children end at an EOC; header walking of this form
            # is not needed for the approved-slice path used by the workbench.
            headers.append(header)
            break
        headers.append(header)
        if header.end is None:
            break
        pos = header.end
    return headers


def _header_matches(header: Header, matcher: SegmentMatcher) -> bool:
    return matcher.matches(header.tag)


def resolve_path_sliced(source: ByteSource, path: str,
                        accounting: Optional[SliceAccounting] = None) -> list[TLV]:
    """Resolve a manifest path with bounded reads and return parsed target units.

    Only ancestor headers and final matched unit bytes are read; sibling values
    are skipped by offset.  Level zero walks the top-level TLV sequence of the
    volume file.
    """
    account = accounting or source.accounting
    matchers = parse_path(path)

    current_headers: list[Header] = iter_child_headers(source, 0, source.size())
    for depth, matcher in enumerate(matchers):
        matched = [header for header in current_headers if _header_matches(header, matcher)]
        if matcher.occurrence == "*":
            selected = matched
        else:
            idx = int(matcher.occurrence)
            selected = [matched[idx]] if idx < len(matched) else []
        if depth == len(matchers) - 1:
            current_headers = selected
            break
        next_headers: list[Header] = []
        for header in selected:
            if header.end is None or not header.tag.constructed:
                continue
            next_headers.extend(iter_child_headers(source, header.value_start, header.end))
        current_headers = next_headers
        if not current_headers:
            break

    nodes: list[TLV] = []
    for header in current_headers:
        if header.end is None:
            continue
        unit_bytes = source.read_range(header.start, header.end)
        account.nodes_full_expanded += 1
        nodes.append(parse_tlv(unit_bytes, 0, base=header.start, parse_children=True))
    return nodes


def extract_intervals(source: ByteSource, intervals: list[tuple[int, int]],
                      accounting: Optional[SliceAccounting] = None) -> list[TLV]:
    """Read approved byte slices and parse the complete BER units inside them."""
    account = accounting or source.accounting
    units: list[TLV] = []
    for start, end in intervals:
        slice_bytes = source.read_range(start, end)
        pos = 0
        while pos < len(slice_bytes):
            try:
                node = parse_tlv(slice_bytes, pos, base=start, parse_children=True)
            except Exception:
                break
            units.append(node)
            if node.end - start <= pos:
                break
            pos = node.end - start
        account.nodes_full_expanded += len(units)
    return units
