"""Diagnostic-bench short-window VCD calibration engine.

The diagnostic bench views two (or more) VCD captures side by side.  This
module turns a request for a *common-time* half-open interval ``[left, right)``
into a reopenable short-window product that reports:

* source raw timestamps (``tick`` / 源时标) together with the calibrated
  common time (公共时刻);
* the effective value events (有效事件) in the window, in original file order;
* every clock-calibration segment (校时票段 / 时钟段) that owns the window;
* the window-head state (窗首记录) evaluated **after** all calibrated events
  at the inclusive left endpoint;
* calibration-pending events outside the tickets (票外事件 / 校时待核);
* preserved concurrent edges for conflicting sources of one physical wire;
* distinct positions for real unknown (``x``), high-impedance (``z``) and
  undetermined lines that stopped acquisition without recovery credentials
  (停采无恢复 / 未定).

Identity rules
---------------
A VCD identifier code (``id_code``) is only unique *within one file*.  The
same literal in two files may name different physical wires.  Physical wires
are joined across sources only through registered true aliases in the master
registry (主档 / 交接凭据).  Every other same-named literal stays an
independent wire and values are never cross-assigned.

Calibration rules
-----------------
A calibration segment maps raw ticks to common time by an affine rule::

    common(tick) = common_start + (tick - tick_start) * tick_duration

Segments own the half-open raw interval ``[tick_start, tick_end)``.  A raw
tick equal to a segment's right endpoint belongs to the next segment; a tick
covered by no segment is calibration-pending.  Supplemental tickets (补票) add
higher-revision segments; resolution prefers the highest-revision segment
covering a tick, so a supplement only changes events whose ticks actually
intersect the new segment.

The engine streams VCD tokens with :func:`vcd.reader.tokenize` and retains
only window events, per-wire window-head records and the calibration index.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from vcd.reader import TokenKind, tokenize

SCHEMA_BUNDLE = "gsb1109-vcd-bench-bundle/v1"
SCHEMA_ALIASES = "gsb1109-vcd-master-aliases/v1"
SCHEMA_TICKETS = "gsb1109-vcd-calibration-tickets/v1"
SCHEMA_LIFECYCLE = "gsb1109-vcd-line-lifecycle/v1"
SCHEMA_PRODUCT = "gsb1109-vcd-window-product/v1"
SCHEMA_ARCHIVE_MANIFEST = "gsb1109-vcd-product-manifest/v1"
SCHEMA_DIFF = "gsb1109-vcd-product-diff/v1"

STATE_KNOWN = "known"
STATE_UNKNOWN = "unknown"
STATE_HIGHZ = "highz"
STATE_UNDETERMINED = "undetermined"
STATE_OTHER = "other"

CALIBRATED = "calibrated"
PENDING = "pending_calibration"

RECOVERY_STOP_REASON = "acquisition_stopped_without_recovery"
DUMPOFF_STOP_REASON = "vcd_dumpoff_without_dumpon"

__all__ = [
    "SCHEMA_BUNDLE",
    "SCHEMA_ALIASES",
    "SCHEMA_TICKETS",
    "SCHEMA_LIFECYCLE",
    "SCHEMA_PRODUCT",
    "SCHEMA_ARCHIVE_MANIFEST",
    "SCHEMA_DIFF",
    "STATE_KNOWN",
    "STATE_UNKNOWN",
    "STATE_HIGHZ",
    "STATE_UNDETERMINED",
    "STATE_OTHER",
    "CALIBRATED",
    "PENDING",
    "as_time",
    "time_to_json",
    "classify_value",
    "LiteralRef",
    "AliasRecord",
    "ClockSegment",
    "WindowRequest",
    "StopSpec",
    "SourceSpec",
    "Position",
    "CalibrationIndex",
    "IdentityRegistry",
    "VCDScan",
    "WindowProduct",
    "ProductArchive",
    "DiagnosticBench",
    "build_window",
    "open_product",
    "diff_products",
    "render_product_markdown",
    "load_json_file",
    "build_parser",
    "main",
]


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def as_time(value: Any) -> Fraction | None:
    """Coerce an integer, float or time string to an exact :class:`Fraction`."""
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        try:
            return Fraction(float(text))
        except ValueError as exc:
            raise ValueError(f"Invalid common time: {value!r}") from exc


def time_to_json(value: Fraction | int | None) -> int | float | None:
    """Serialize an exact time as a JSON number (integral values stay ints)."""
    if value is None:
        return None
    fraction = value if isinstance(value, Fraction) else Fraction(value)
    if fraction.denominator == 1:
        return fraction.numerator
    return float(fraction)


def require_time(value: Any) -> Fraction:
    """Coerce a required common-time argument, raising on missing/invalid input."""
    result = as_time(value)
    if result is None:
        raise ValueError(f"Expected a common time, got {value!r}")
    return result


def json_dumps(payload: Any, *, indent: int = 2) -> str:
    return (
        json.dumps(payload, indent=indent, ensure_ascii=False, sort_keys=False) + "\n"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_") or "item"


# ---------------------------------------------------------------------------
# Value classification
# ---------------------------------------------------------------------------


def classify_value(value: Any) -> str:
    """Classify a VCD value into the distinct diagnostic state positions.

    ``0``/``1`` and pure binary/real values are :data:`STATE_KNOWN`; the real
    unknown states (``x``/``X``/``u``/``U`` and vectors containing them) are
    :data:`STATE_UNKNOWN`; high-impedance (``z``/``Z``) is
    :data:`STATE_HIGHZ`.  The derived :data:`STATE_UNDETERMINED` position is
    never produced from a value token; it is assigned by the lifecycle rules.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return STATE_KNOWN
    text = str(value)
    if not text:
        return STATE_OTHER
    upper = text.upper()
    if len(text) == 1:
        if upper in ("X", "U"):
            return STATE_UNKNOWN
        if upper == "Z":
            return STATE_HIGHZ
        if upper in ("0", "1"):
            return STATE_KNOWN
        return STATE_OTHER
    if all(char in "01" for char in upper):
        return STATE_KNOWN
    if any(char in "XU" for char in upper):
        return STATE_UNKNOWN
    if "Z" in upper:
        return STATE_HIGHZ
    return STATE_OTHER


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiteralRef:
    """A VCD identifier code within one source file."""

    source: str
    id_code: str
    reference: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.id_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "id_code": self.id_code,
            "reference": self.reference,
        }


@dataclass(frozen=True)
class AliasRecord:
    """A registered true alias (主档真别名) joining two literals physically."""

    alias_id: str
    endpoints: tuple[LiteralRef, LiteralRef]
    status: str = "registered"
    ticket_id: str | None = None
    note: str | None = None

    @property
    def wire_id(self) -> str:
        return f"wire:alias:{self.alias_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias_id": self.alias_id,
            "status": self.status,
            "ticket_id": self.ticket_id,
            "note": self.note,
            "wire_id": self.wire_id,
            "endpoints": [endpoint.to_dict() for endpoint in self.endpoints],
        }


@dataclass(frozen=True)
class ClockSegment:
    """One calibrated clock segment (校时票段).

    Raw ticks are the VCD file's own ticks; ``common_start`` is the common
    time at ``tick_start`` and ``tick_duration`` is the common-time length of
    one raw tick.  Ownership is half-open ``[tick_start, tick_end)``.
    """

    source: str
    tick_start: int
    tick_end: int
    common_start: Fraction
    tick_duration: Fraction
    segment_id: str = ""
    ticket_id: str | None = None
    revision: int = 0
    order: int = 0
    status: str = "approved"

    def __post_init__(self) -> None:
        if self.tick_end < self.tick_start:
            raise ValueError(
                f"Segment {self.segment_id or '?'} has tick_end {self.tick_end} "
                f"< tick_start {self.tick_start}"
            )
        if self.tick_duration <= 0:
            raise ValueError(
                f"Segment {self.segment_id or '?'} has non-positive tick_duration "
                f"{self.tick_duration!r}"
            )

    def owns(self, tick: int) -> bool:
        return self.tick_start <= tick < self.tick_end

    def common_at(self, tick: int) -> Fraction:
        return self.common_start + (tick - self.tick_start) * self.tick_duration

    @property
    def common_end_boundary(self) -> Fraction:
        """Common time reached at the exclusive right raw endpoint."""
        return self.common_at(self.tick_end)

    def common_span(self) -> tuple[Fraction, Fraction]:
        return (self.common_start, self.common_end_boundary)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "ticket_id": self.ticket_id,
            "source": self.source,
            "tick_start": self.tick_start,
            "tick_end": self.tick_end,
            "common_start": time_to_json(self.common_start),
            "tick_duration": time_to_json(self.tick_duration),
            "revision": self.revision,
            "order": self.order,
            "status": self.status,
            "common_start_exact": str(self.common_start),
            "tick_duration_exact": str(self.tick_duration),
        }


@dataclass(frozen=True)
class WindowRequest:
    """Common-time half-open request ``[common_start, common_end)``."""

    common_start: Fraction
    common_end: Fraction
    window_id: str = "W1"
    title: str | None = None

    def __post_init__(self) -> None:
        if self.common_end < self.common_start:
            raise ValueError(
                f"Window end {self.common_end} is before start {self.common_start}"
            )

    @classmethod
    def parse(
        cls, text: str, window_id: str = "W1", title: str | None = None
    ) -> WindowRequest:
        cleaned = (
            text.strip()
            .replace("[", "")
            .replace("]", "")
            .replace("(", "")
            .replace(")", "")
        )
        parts = re.split(r"[:,\s]+", cleaned)
        parts = [part for part in parts if part]
        if len(parts) != 2:
            raise ValueError(f"Expected a 'left:right' window, got {text!r}")
        start = as_time(parts[0])
        end = as_time(parts[1])
        assert start is not None and end is not None
        return cls(start, end, window_id=window_id, title=title)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "title": self.title,
            "common_start": time_to_json(self.common_start),
            "common_end": time_to_json(self.common_end),
            "interval": f"[{time_to_json(self.common_start)}, {time_to_json(self.common_end)})",
            "left_inclusive": True,
            "right_exclusive": True,
            "head_policy": "after_all_calibrated_events_equal_to_left",
        }


@dataclass
class StopSpec:
    """A per-line acquisition-stop boundary (停采凭据)."""

    source: str
    id_code: str
    at_tick: int
    reason: str = RECOVERY_STOP_REASON
    stop_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stop_id": self.stop_id,
            "source": self.source,
            "id_code": self.id_code,
            "at_tick": self.at_tick,
            "reason": self.reason,
        }


@dataclass
class SourceSpec:
    """A named VCD source: ``id`` is the stable id used by tickets."""

    source_id: str
    input: Any
    label: str | None = None
    file_display: str | None = None


# ---------------------------------------------------------------------------
# Flexible coercion of JSON documents
# ---------------------------------------------------------------------------


def _first(mapping: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def coerce_literal_ref(value: Any, source_hint: str | None = None) -> LiteralRef:
    if isinstance(value, LiteralRef):
        return value
    if isinstance(value, dict):
        source = _first(
            value, ("source", "source_id", "source_file", "file", "origin"), source_hint
        )
        id_code = _first(value, ("id_code", "id", "code", "literal", "identifier"))
        reference = _first(value, ("reference", "name", "signal", "path"))
        if source is None or id_code is None:
            raise ValueError(f"Literal endpoint needs source and id_code: {value!r}")
        return LiteralRef(
            str(source), str(id_code), str(reference) if reference is not None else None
        )
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return LiteralRef(
            str(value[0]), str(value[1]), str(value[2]) if len(value) > 2 else None
        )
    if isinstance(value, str):
        if ":" in value:
            source, id_code = value.split(":", 1)
            return LiteralRef(source.strip(), id_code.strip())
        if source_hint is not None:
            return LiteralRef(source_hint, value)
    raise ValueError(f"Cannot coerce literal reference: {value!r}")


def _normalize_alias_docs(aliases: Any) -> list[Any]:
    """Accept alias records, a master registry document or a JSON path."""
    if aliases is None:
        return []
    if isinstance(aliases, AliasRecord):
        return [aliases]
    if isinstance(aliases, (str, Path)) and Path(aliases).is_file():
        aliases = load_json_file(aliases)
    if isinstance(aliases, Mapping):
        if isinstance(aliases.get("aliases"), Sequence) and not isinstance(
            aliases.get("aliases"), (str, bytes)
        ):
            return list(aliases["aliases"])
        return [aliases]
    if isinstance(aliases, Sequence) and not isinstance(aliases, (str, bytes)):
        result: list[Any] = []
        for item in aliases:
            result.extend(_normalize_alias_docs(item))
        return result
    return [aliases]


def coerce_alias(doc: Any) -> AliasRecord:
    if isinstance(doc, AliasRecord):
        return doc
    if not isinstance(doc, dict):
        raise ValueError(f"Alias record must be an object, got {type(doc).__name__}")
    alias_id = str(_first(doc, ("alias_id", "id", "alias"), "ALIAS"))
    status = str(_first(doc, ("status", "state"), "registered"))
    ticket_id = _first(doc, ("ticket_id", "handoff_ticket", "handoff"))
    note = _first(doc, ("note", "description"))
    endpoints_raw = doc.get("endpoints")
    if endpoints_raw is None:
        endpoints_raw = [
            doc.get("left", doc.get("a", doc.get("endpoint_a"))),
            doc.get("right", doc.get("b", doc.get("endpoint_b"))),
        ]
    endpoints_raw = [endpoint for endpoint in endpoints_raw if endpoint is not None]
    if len(endpoints_raw) != 2:
        raise ValueError(f"Alias {alias_id} must have exactly two endpoints: {doc!r}")
    endpoints = (
        coerce_literal_ref(endpoints_raw[0]),
        coerce_literal_ref(endpoints_raw[1]),
    )
    return AliasRecord(
        alias_id=alias_id,
        endpoints=endpoints,
        status=status,
        ticket_id=str(ticket_id) if ticket_id is not None else None,
        note=str(note) if note is not None else None,
    )


def coerce_segment(
    doc: Any,
    *,
    source_canonical: Mapping[str, str] | None = None,
    revision: int = 0,
    order: int = 0,
    ticket_id: str | None = None,
    source_default: str | None = None,
) -> ClockSegment:
    if isinstance(doc, ClockSegment):
        return doc
    if not isinstance(doc, dict):
        raise ValueError(f"Clock segment must be an object, got {type(doc).__name__}")
    source = str(
        _first(doc, ("source", "source_id", "source_file", "file"), source_default)
    )
    if source_canonical is not None:
        source = source_canonical.get(
            source, source_canonical.get(Path(source).name, source)
        )
    tick_start = int(
        _first(doc, ("tick_start", "start_tick", "start", "tick_begin"), 0)
    )
    tick_end = int(
        _first(doc, ("tick_end", "end_tick", "end", "tick_endpoint"), tick_start)
    )
    common_start = as_time(
        _first(
            doc,
            (
                "common_start",
                "common_time_start",
                "origin_common",
                "common_origin",
                "start_common",
            ),
            0,
        )
    )
    duration = as_time(
        _first(
            doc,
            (
                "tick_duration",
                "duration_per_tick",
                "duration",
                "tick_scale",
                "scale",
                "per_tick",
            ),
            1,
        )
    )
    segment_id = str(_first(doc, ("segment_id", "id", "seg_id"), f"SEG-{order + 1}"))
    seg_ticket = _first(doc, ("ticket_id", "ticket"))
    return ClockSegment(
        source=source,
        tick_start=tick_start,
        tick_end=tick_end,
        common_start=common_start if common_start is not None else Fraction(0),
        tick_duration=duration if duration is not None else Fraction(1),
        segment_id=segment_id,
        ticket_id=str(seg_ticket) if seg_ticket is not None else ticket_id,
        revision=int(_first(doc, ("revision", "version"), revision)),
        order=order,
        status=str(_first(doc, ("status", "state"), "approved")),
    )


def iter_segment_docs(
    doc: Any,
    *,
    source_canonical: Mapping[str, str] | None = None,
    revision_offset: int = 0,
) -> Iterator[ClockSegment]:
    """Yield segments from a segment list, ticket document or ticket bundle."""
    if isinstance(doc, ClockSegment):
        yield doc
        return
    if isinstance(doc, (str, Path)):
        yield from load_segments_file(
            doc, source_canonical=source_canonical, revision_offset=revision_offset
        )
        return
    if isinstance(doc, Sequence) and not isinstance(doc, (str, bytes)):
        for index, item in enumerate(doc):
            yield from iter_segment_docs(
                item,
                source_canonical=source_canonical,
                revision_offset=revision_offset + index,
            )
        return
    if not isinstance(doc, dict):
        raise ValueError(f"Unsupported ticket document: {doc!r}")
    if isinstance(doc.get("segments"), list):
        ticket_id = doc.get("ticket_id") or doc.get("id")
        ticket_source = _first(doc, ("source", "source_id", "source_file", "file"))
        for index, segment_doc in enumerate(doc["segments"]):
            segment = coerce_segment(
                segment_doc,
                source_canonical=source_canonical,
                revision=revision_offset + int(doc.get("revision", 0) or 0),
                order=index,
                ticket_id=str(ticket_id) if ticket_id is not None else None,
                source_default=str(ticket_source)
                if ticket_source is not None
                else None,
            )
            yield segment
        return
    if isinstance(doc.get("tickets"), list):
        for index, ticket_doc in enumerate(doc["tickets"]):
            yield from iter_segment_docs(
                ticket_doc,
                source_canonical=source_canonical,
                revision_offset=revision_offset + index,
            )
        return
    if any(
        key in doc
        for key in ("tick_start", "start_tick", "start", "tick_end", "end_tick")
    ):
        yield coerce_segment(
            doc, source_canonical=source_canonical, revision=revision_offset, order=0
        )
        return
    raise ValueError(f"Ticket document contains no segments: {doc!r}")


def load_json_file(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_segments_file(
    path: str | Path,
    *,
    source_canonical: Mapping[str, str] | None = None,
    revision_offset: int = 0,
) -> list[ClockSegment]:
    return list(
        iter_segment_docs(
            load_json_file(path),
            source_canonical=source_canonical,
            revision_offset=revision_offset,
        )
    )


def coerce_stops(doc: Any) -> list[StopSpec]:
    if doc is None:
        return []
    if isinstance(doc, (str, Path)):
        doc = load_json_file(doc)
    if isinstance(doc, dict):
        raw_stops: Any = doc.get("stops", doc.get("acquisition_stops", []))
    elif isinstance(doc, Sequence) and not isinstance(doc, (str, bytes)):
        raw_stops = doc
    else:
        raise ValueError(f"Cannot coerce lifecycle document: {doc!r}")
    if raw_stops is None:
        raw_stops = []
    stops: list[StopSpec] = []
    for index, item in enumerate(raw_stops):
        if isinstance(item, StopSpec):
            stops.append(item)
        elif isinstance(item, dict):
            source = str(_first(item, ("source", "source_id", "source_file", "file")))
            id_code = str(_first(item, ("id_code", "id", "literal", "code")))
            at_tick = int(
                _first(item, ("at_tick", "tick", "stop_tick", "until_tick", "tick_end"))
            )
            reason = str(_first(item, ("reason", "kind"), RECOVERY_STOP_REASON))
            stop_id = str(_first(item, ("stop_id", "id"), f"STOP-{index + 1}"))
            stops.append(
                StopSpec(
                    source=source,
                    id_code=id_code,
                    at_tick=at_tick,
                    reason=reason,
                    stop_id=stop_id,
                )
            )
        else:
            raise ValueError(f"Invalid stop specification: {item!r}")
    return stops


# ---------------------------------------------------------------------------
# Calibration index and identity registry
# ---------------------------------------------------------------------------


class CalibrationIndex:
    """Half-open raw-tick -> common-time resolution for every source."""

    def __init__(self, segments: Sequence[ClockSegment] = ()) -> None:
        self.segments: tuple[ClockSegment, ...] = tuple(segments)
        self._by_source: dict[str, list[ClockSegment]] = {}
        for segment in self.segments:
            self._by_source.setdefault(segment.source, []).append(segment)
        for segments_for_source in self._by_source.values():
            segments_for_source.sort(
                key=lambda seg: (seg.tick_start, seg.revision, seg.order)
            )

    def sources(self) -> list[str]:
        return sorted(self._by_source)

    def for_source(self, source: str) -> list[ClockSegment]:
        return list(self._by_source.get(source, ()))

    def resolve(self, source: str, tick: int) -> tuple[ClockSegment, Fraction] | None:
        """Resolve a raw tick.

        Returns the owning segment and calibrated common time, or ``None`` for
        a ticket-outside event (校时待核).  At a segment's right endpoint the
        half-open rule selects the next segment starting at that tick.  When a
        supplemental segment overlaps an older one, the highest revision
        (later supplement) owns the intersecting ticks.
        """
        candidates = [
            segment for segment in self._by_source.get(source, ()) if segment.owns(tick)
        ]
        if not candidates:
            return None
        segment = max(
            candidates, key=lambda item: (item.revision, item.order, item.tick_end)
        )
        return segment, segment.common_at(tick)

    def segments_intersecting_window(
        self, source: str, left: Fraction, right: Fraction
    ) -> list[ClockSegment]:
        """Segments whose mapped common span overlaps ``[left, right)``."""
        result = [
            segment
            for segment in self._by_source.get(source, ())
            if segment.common_start < right and segment.common_end_boundary > left
        ]
        result.sort(key=lambda seg: (seg.tick_start, seg.revision, seg.order))
        return result

    def ticket_set_hash(self) -> str:
        canonical = [
            {
                "source": seg.source,
                "tick_start": seg.tick_start,
                "tick_end": seg.tick_end,
                "common_start": str(seg.common_start),
                "tick_duration": str(seg.tick_duration),
                "segment_id": seg.segment_id,
                "ticket_id": seg.ticket_id,
                "revision": seg.revision,
                "order": seg.order,
            }
            for seg in sorted(
                self.segments, key=lambda s: (s.source, s.tick_start, s.order)
            )
        ]
        return sha256_bytes(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        )


class IdentityRegistry:
    """Map each source literal to its physical wire id."""

    def __init__(self, aliases: Sequence[AliasRecord] = ()) -> None:
        self.aliases: tuple[AliasRecord, ...] = tuple(aliases)
        self._wire_by_literal: dict[tuple[str, str], str] = {}
        self._alias_by_literal: dict[tuple[str, str], AliasRecord] = {}
        self._alias_by_wire: dict[str, AliasRecord] = {}
        for alias in self.aliases:
            if alias.status != "registered":
                continue
            self._alias_by_wire[alias.wire_id] = alias
            for endpoint in alias.endpoints:
                self._wire_by_literal[endpoint.key] = alias.wire_id
                self._alias_by_literal[endpoint.key] = alias

    def wire_id(self, source: str, id_code: str) -> str:
        return self._wire_by_literal.get((source, id_code), f"wire:{source}:{id_code}")

    def alias_for_literal(self, source: str, id_code: str) -> AliasRecord | None:
        return self._alias_by_literal.get((source, id_code))

    def alias_for_wire(self, wire_id: str) -> AliasRecord | None:
        return self._alias_by_wire.get(wire_id)

    def physical_identity(self, source: str, id_code: str) -> dict[str, Any]:
        alias = self.alias_for_literal(source, id_code)
        wire_id = self.wire_id(source, id_code)
        if alias is None:
            return {
                "wire_id": wire_id,
                "identity_kind": "independent_literal",
                "alias_id": None,
                "joined_sources": [source],
            }
        return {
            "wire_id": wire_id,
            "identity_kind": "registered_true_alias",
            "alias_id": alias.alias_id,
            "handoff_ticket_id": alias.ticket_id,
            "joined_sources": [endpoint.source for endpoint in alias.endpoints],
        }


# ---------------------------------------------------------------------------
# Streaming VCD scan
# ---------------------------------------------------------------------------


@dataclass
class VarInfo:
    id_code: str
    type_: str
    size: int
    reference: str
    name_path: str
    bit_index: Any = None


@dataclass
class RawEvent:
    source: str
    seq: int
    tick: int
    id_code: str
    value: Any
    value_text: str
    state_class: str
    section: str
    line: int
    order_in_tick: int
    reference: str | None
    name_path: str | None


class _HashingReader:
    """Wrap a binary stream so :meth:`readinto` updates a SHA-256."""

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self.digest = hashlib.sha256()

    def readinto(self, buffer: bytearray) -> int:
        count = self._raw.readinto(buffer)  # type: ignore[attr-defined]
        if count:
            self.digest.update(bytes(buffer[:count]))
        return count

    def read(self, size: int = -1) -> bytes:
        return self._raw.read(size)


class VCDScan:
    """Incremental VCD token consumer yielding :class:`RawEvent` records."""

    def __init__(self, source_id: str) -> None:
        self.source_id = source_id
        self.declarations: dict[str, VarInfo] = {}
        self.scope_stack: list[str] = []
        self.current_tick = 0
        self.section = "normal"
        self.dumping_enabled = True
        self.dumpoff_tick: int | None = None
        self.last_tick = 0
        self.change_count = 0
        self._seq = 0
        self._tick_ordinal: dict[int, int] = {}

    def events(self, stream: Any) -> Iterator[RawEvent]:
        for token in tokenize(stream):
            kind = token.kind
            if kind is TokenKind.SCOPE:
                scope = token.scope
                self.scope_stack.append(scope.ident or scope.type_.value)
            elif kind is TokenKind.UPSCOPE:
                if self.scope_stack:
                    self.scope_stack.pop()
            elif kind is TokenKind.VAR:
                var = token.var
                name_path = ".".join([*self.scope_stack, var.ref_str])
                self.declarations[var.id_code] = VarInfo(
                    id_code=var.id_code,
                    type_=var.type_.value,
                    size=var.size,
                    reference=var.reference,
                    name_path=name_path,
                    bit_index=var.bit_index,
                )
            elif kind is TokenKind.CHANGE_TIME:
                self.current_tick = token.time_change
                self.last_tick = self.current_tick
            elif kind in (TokenKind.DUMPVARS, TokenKind.DUMPALL):
                self.section = "dumpvars" if kind is TokenKind.DUMPVARS else "dumpall"
                self.dumping_enabled = True
            elif kind is TokenKind.DUMPOFF:
                self.section = "dumpoff"
                self.dumping_enabled = False
                self.dumpoff_tick = self.current_tick
            elif kind is TokenKind.DUMPON:
                self.section = "dumpon"
                self.dumping_enabled = True
            elif kind is TokenKind.END:
                if self.section in ("dumpvars", "dumpoff", "dumpon", "dumpall"):
                    self.section = "normal"
            elif kind is TokenKind.CHANGE_SCALAR:
                scalar_change = token.scalar_change
                yield self._make_event(
                    scalar_change.id_code,
                    scalar_change.value,
                    scalar_change.value,
                    token.span.start.line,
                )
            elif kind is TokenKind.CHANGE_VECTOR:
                vector_change = token.vector_change
                yield self._make_vector_event(
                    vector_change.id_code,
                    vector_change.value,
                    token.span.start.line,
                )
            elif kind is TokenKind.CHANGE_REAL:
                real_change = token.real_change
                yield self._make_event(
                    real_change.id_code,
                    real_change.value,
                    repr(real_change.value),
                    token.span.start.line,
                )
            elif kind is TokenKind.CHANGE_STRING:
                string_change = token.string_change
                yield self._make_event(
                    string_change.id_code,
                    string_change.value,
                    string_change.value,
                    token.span.start.line,
                )

    def _ordinal(self) -> int:
        ordinal = self._tick_ordinal.get(self.current_tick, 0) + 1
        self._tick_ordinal[self.current_tick] = ordinal
        return ordinal

    def _make_event(
        self, id_code: str, value: Any, value_text: str, line: int
    ) -> RawEvent:
        self._seq += 1
        self.change_count += 1
        info = self.declarations.get(id_code)
        return RawEvent(
            source=self.source_id,
            seq=self._seq,
            tick=self.current_tick,
            id_code=id_code,
            value=value,
            value_text=value_text,
            state_class=classify_value(value),
            section=self.section,
            line=line,
            order_in_tick=self._ordinal(),
            reference=info.reference if info else None,
            name_path=info.name_path if info else None,
        )

    def _make_vector_event(self, id_code: str, value: int | str, line: int) -> RawEvent:
        info = self.declarations.get(id_code)
        if isinstance(value, int):
            width = info.size if info and info.size > 0 else None
            value_text = format(value, f"0{width}b") if width else str(value)
        else:
            value_text = str(value)
        return self._make_event(id_code, value, value_text, line)


# ---------------------------------------------------------------------------
# Window product
# ---------------------------------------------------------------------------


@dataclass
class WindowProduct:
    """The reopenable short-window finished product (短窗成品)."""

    schema: str
    product_id: str
    case_id: str | None
    version: str
    created_at: str
    request: dict[str, Any]
    ticket_set_hash: str
    sources: list[dict[str, Any]]
    aliases: list[dict[str, Any]]
    literals: list[dict[str, Any]]
    clock_segments: list[dict[str, Any]]
    head: dict[str, dict[str, Any]]
    events: list[dict[str, Any]]
    pending_events: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    undetermined: list[dict[str, Any]]
    stats: dict[str, Any]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "product_id": self.product_id,
            "case_id": self.case_id,
            "version": self.version,
            "created_at": self.created_at,
            "request": self.request,
            "ticket_set_hash": self.ticket_set_hash,
            "sources": self.sources,
            "aliases": self.aliases,
            "literals": self.literals,
            "clock_segments": self.clock_segments,
            "head": self.head,
            "events": self.events,
            "pending_events": self.pending_events,
            "conflicts": self.conflicts,
            "undetermined": self.undetermined,
            "stats": self.stats,
            "notes": self.notes,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json_dumps(self.to_dict(), indent=indent)

    def write(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> WindowProduct:
        known = {field.name for field in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{key: value for key, value in payload.items() if key in known})

    @classmethod
    def load(cls, path: str | Path) -> WindowProduct:
        return cls.from_dict(load_json_file(path))

    def to_markdown(self) -> str:
        return render_product_markdown(self)

    def summary(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "version": self.version,
            "window": self.request.get("interval"),
            "events": len(self.events),
            "pending_events": len(self.pending_events),
            "conflicts": len(self.conflicts),
            "undetermined": len(self.undetermined),
            "head_wires": len(self.head),
            "clock_segments": len(self.clock_segments),
        }


def render_product_markdown(product: WindowProduct) -> str:
    request = product.request
    lines: list[str] = []
    lines.append(f"# 短窗波形成品 {product.product_id}")
    lines.append("")
    lines.append(f"- Schema: `{product.schema}`")
    lines.append(f"- 公共时刻区间: `{request.get('interval')}` (左含右不含)")
    lines.append(f"- 版本: `{product.version}`  生成时间: {product.created_at}")
    lines.append(f"- 校时索引哈希: `{product.ticket_set_hash[:16]}`")
    lines.append("")

    lines.append("## 来源与物理线")
    lines.append("")
    lines.append("| 来源 | 文件 | 标签 | sha256 |")
    lines.append("| --- | --- | --- | --- |")
    for source in product.sources:
        digest = (source.get("sha256") or "")[:16]
        lines.append(
            f"| `{source['source']}` | `{source.get('file') or ''}` | "
            f"{source.get('label') or ''} | `{digest}` |"
        )
    lines.append("")
    if product.aliases:
        lines.append("### 已登记真别名（主档交接）")
        lines.append("")
        for alias in product.aliases:
            endpoints = " ↔ ".join(
                f"`{ep['source']}:{ep['id_code']}`({ep.get('reference') or '?'})"
                for ep in alias["endpoints"]
            )
            lines.append(
                f"- `{alias['alias_id']}` [{alias['status']}] {endpoints} → `{alias['wire_id']}`"
                + (f"，交接票 `{alias['ticket_id']}`" if alias.get("ticket_id") else "")
            )
        lines.append("")

    lines.append("## 时钟段（校时票）")
    lines.append("")
    lines.append("| 段 | 票 | 源 | 原 tick [起,止) | 段首公共时刻 | 每 tick 时长 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for segment in product.clock_segments:
        lines.append(
            f"| `{segment['segment_id']}` | `{segment.get('ticket_id') or ''}` | "
            f"`{segment['source']}` | `{segment['tick_start']}..{segment['tick_end']}` | "
            f"`{segment['common_start']}` | `{segment['tick_duration']}` |"
        )
    lines.append("")

    lines.append("## 窗首状态（处理完等于左端的事件之后）")
    lines.append("")
    for wire_id, head in product.head.items():
        identity = head.get("identity", {})
        kind = identity.get("identity_kind", "independent_literal")
        lines.append(f"### `{wire_id}` ({kind})")
        if head.get("conflict"):
            lines.append(
                f"- ⚠️ 左端并发冲突，已同时保留各边沿：`{head['conflict']['conflict_id']}`"
            )
        for source_id, position in head.get("source_positions", {}).items():
            if position is None:
                lines.append(f"- 来源 `{source_id}`: 无窗首证据")
                continue
            state = position["state_class"]
            value = position.get("value")
            if state == STATE_UNDETERMINED:
                lines.append(
                    f"- 来源 `{source_id}` `{position.get('id_code')}`: **未定(undetermined)** — "
                    f"{position.get('reason')}；最后可信值 `{position.get('last_credible', {}).get('value') if position.get('last_credible') else None}`"
                )
            else:
                lines.append(
                    f"- 来源 `{source_id}` `{position.get('id_code')}`: `{state}` = "
                    f"`{value}` @原tick {position.get('tick')} / 公共 {position.get('common_time')}"
                )
        lines.append("")

    lines.append(f"## 有效事件（{len(product.events)}）")
    lines.append("")
    lines.append(
        "| # | 公共时刻 | 源 | 源时标tick | 字面 | 物理线 | 值 | 状态 | 时钟段 | 序 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for event in product.events:
        lines.append(
            f"| {event['window_index']} | `{event['common_time']}` | `{event['source']}` | "
            f"`{event['tick']}` | `{event['id_code']}` | `{event['wire_id']}` | "
            f"`{event.get('value_text', event.get('value'))}` | `{event['state_class']}` | "
            f"`{event.get('segment_id') or ''}` | {event['seq']} |"
        )
    lines.append("")

    if product.pending_events:
        lines.append(f"## 票外事件 · 校时待核（{len(product.pending_events)}）")
        lines.append("")
        lines.append("| 源 | 原 tick | 字面 | 值 | 位置 | 文件行 | 事件 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for event in product.pending_events:
            lines.append(
                f"| `{event['source']}` | `{event['tick']}` | `{event['id_code']}` | "
                f"`{event.get('value_text', event.get('value'))}` | `{event['state_class']}` | "
                f"{event['line']} | `{event['event_id']}` |"
            )
        lines.append("")

    if product.conflicts:
        lines.append(f"## 并发冲突 · 各边沿同时保留（{len(product.conflicts)}）")
        lines.append("")
        for conflict in product.conflicts:
            edges = ", ".join(
                f"`{edge['event_id']}`({edge['source']}:{edge['id_code']}="
                f"{edge.get('value_text', edge.get('value'))}[{edge['state_class']}])"
                for edge in conflict["edges"]
            )
            lines.append(
                f"- `{conflict['conflict_id']}` @公共时刻 `{conflict['common_time']}` "
                f"线 `{conflict['wire_id']}` [{conflict['phase']}]: {edges} → "
                f"{conflict['resolution']}"
            )
        lines.append("")

    if product.undetermined:
        lines.append(f"## 停采无恢复 · 未定位置（{len(product.undetermined)}）")
        lines.append("")
        for item in product.undetermined:
            lines.append(
                f"- `{item['wire_id']}` 来源 `{item['source']}:{item['id_code']}`: "
                f"停于原tick `{item['stop_tick']}`"
                f"（公共 `{item.get('stop_common')}`），无恢复凭据；窗口内未定区间 "
                f"`[{item.get('effective_start')}, {item.get('effective_end')})`；"
                f"最后可信值 `{item.get('last_credible_value')}`"
            )
        lines.append("")

    lines.append("## 统计")
    lines.append("")
    for key, value in product.stats.items():
        lines.append(f"- `{key}`: {value}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Bench
# ---------------------------------------------------------------------------


class DiagnosticBench:
    """Build reopenable short-window products from VCD sources and tickets."""

    def __init__(
        self,
        sources: Mapping[str, Any],
        *,
        aliases: Sequence[Any] = (),
        tickets: Sequence[Any] = (),
        lifecycle: Any = None,
        case_id: str | None = None,
        version: str = "v1",
    ) -> None:
        self.case_id = case_id
        self.version = version
        self.source_specs: dict[str, SourceSpec] = {}
        for source_id, spec in sources.items():
            self.source_specs[str(source_id)] = self._normalize_source(
                str(source_id), spec
            )
        self._source_name_map = self._build_source_name_map()
        alias_records = [coerce_alias(doc) for doc in _normalize_alias_docs(aliases)]
        self.identity = IdentityRegistry(alias_records)
        segments: list[ClockSegment] = []
        for document in tickets:
            segments.extend(
                iter_segment_docs(document, source_canonical=self._source_name_map)
            )
        self.index = CalibrationIndex(segments)
        self.stops = coerce_stops(lifecycle)
        self._validate_stop_sources()
        self.bundle_dir: Path | None = None
        self.requests: list[WindowRequest] = []

    @staticmethod
    def _normalize_source(source_id: str, spec: Any) -> SourceSpec:
        if isinstance(spec, SourceSpec):
            return spec
        if isinstance(spec, (str, Path)):
            path = Path(spec)
            return SourceSpec(
                source_id=source_id,
                input=path,
                file_display=str(path) if str(path) != source_id else source_id,
            )
        if isinstance(spec, (bytes, bytearray)):
            return SourceSpec(
                source_id=source_id, input=bytes(spec), label="inline-bytes"
            )
        if isinstance(spec, BinaryIO) or hasattr(spec, "read"):
            return SourceSpec(source_id=source_id, input=spec, label="inline-stream")
        if isinstance(spec, Mapping):
            path_ref = (
                spec.get("file")
                or spec.get("path")
                or spec.get("vcd")
                or spec.get("source")
            )
            data = spec.get("data") or spec.get("bytes")
            stream = spec.get("stream") or spec.get("handle")
            label = spec.get("label")
            if stream is not None:
                return SourceSpec(
                    source_id,
                    stream,
                    label=label,
                    file_display=str(path_ref) if path_ref else None,
                )
            if data is not None:
                if isinstance(data, str):
                    data = data.encode("utf-8")
                return SourceSpec(
                    source_id,
                    bytes(data),
                    label=label,
                    file_display=str(path_ref) if path_ref else None,
                )
            if path_ref is not None:
                return SourceSpec(
                    source_id, Path(path_ref), label=label, file_display=str(path_ref)
                )
        raise ValueError(
            f"Unsupported source specification for {source_id!r}: {spec!r}"
        )

    def _build_source_name_map(self) -> dict[str, str]:
        name_map: dict[str, str] = {}
        for source_id, spec in self.source_specs.items():
            name_map[source_id] = source_id
            display = spec.file_display
            if display:
                path = Path(display)
                name_map[display] = source_id
                name_map[str(path)] = source_id
                name_map[path.name] = source_id
                name_map[path.stem] = source_id
        return name_map

    def _canonical_source(self, raw_source: str) -> str:
        if raw_source in self.source_specs:
            return raw_source
        if raw_source in self._source_name_map:
            return self._source_name_map[raw_source]
        path = Path(raw_source)
        for candidate in (path.name, path.stem):
            if candidate in self._source_name_map:
                return self._source_name_map[candidate]
        raise ValueError(
            f"Calibration segment references unknown source {raw_source!r}; "
            f"known sources: {sorted(self.source_specs)}"
        )

    def _validate_stop_sources(self) -> None:
        for stop in self.stops:
            stop.source = self._canonical_source(stop.source)  # type: ignore[misc]

    @classmethod
    def from_bundle(cls, bundle_dir: str | Path) -> DiagnosticBench:
        """Load a bench bundle directory following the GSB1109 conventions."""
        root = Path(bundle_dir)
        manifest_path = root / "bundle.json"
        if not manifest_path.exists():
            for candidate in ("bench-bundle.json", "package.json", "manifest.json"):
                if (root / candidate).exists():
                    manifest_path = root / candidate
                    break
        manifest = load_json_file(manifest_path) if manifest_path.exists() else {}
        if not isinstance(manifest, dict):
            raise ValueError(f"Bundle manifest must be an object: {manifest_path}")

        raw_sources = manifest.get("sources")
        sources: dict[str, Any] = {}
        if isinstance(raw_sources, Mapping):
            for source_id, spec in raw_sources.items():
                if isinstance(spec, Mapping):
                    entry = dict(spec)
                    if entry.get("file"):
                        entry["file"] = str((root / entry["file"]).resolve())
                    elif entry.get("path"):
                        entry["path"] = str((root / entry["path"]).resolve())
                    sources[str(source_id)] = entry
                else:
                    sources[str(source_id)] = spec
        else:
            for vcd_path in (
                sorted((root / "sources").glob("*.vcd"))
                if (root / "sources").is_dir()
                else sorted(root.glob("*.vcd"))
            ):
                sources[vcd_path.stem] = {"file": str(vcd_path.resolve())}

        aliases_doc = manifest.get("aliases")
        aliases: list[Any] = []
        if isinstance(aliases_doc, str):
            aliases = [load_json_file(root / aliases_doc)]
        elif isinstance(aliases_doc, Mapping):
            aliases = [aliases_doc]
        elif isinstance(aliases_doc, Sequence) and not isinstance(
            aliases_doc, (str, bytes)
        ):
            aliases = list(aliases_doc)
        else:
            for conventional in ("master-aliases.json", "aliases.json"):
                if (root / conventional).exists():
                    aliases = [load_json_file(root / conventional)]
                    break

        ticket_paths: list[Path] = []
        seen_ticket_paths: set[Path] = set()

        def add_ticket_ref(ref: Any) -> None:
            ticket_path = Path(str(ref))
            if not ticket_path.is_absolute():
                ticket_path = root / ticket_path
            resolved = ticket_path.resolve()
            if resolved not in seen_ticket_paths and resolved.is_file():
                seen_ticket_paths.add(resolved)
                ticket_paths.append(ticket_path)

        raw_tickets = manifest.get("tickets")
        if isinstance(raw_tickets, Sequence) and not isinstance(
            raw_tickets, (str, bytes)
        ):
            for ticket_ref in raw_tickets:
                add_ticket_ref(ticket_ref)
        if not ticket_paths:
            for conventional in ("calibration-tickets.json", "tickets.json"):
                if (root / conventional).exists():
                    add_ticket_ref(root / conventional)
                    break
        tickets_dir = root / "tickets"
        if tickets_dir.is_dir():
            for ticket_path in sorted(tickets_dir.glob("*.json")):
                add_ticket_ref(ticket_path)
        supplements = manifest.get("supplements")
        if isinstance(supplements, Sequence) and not isinstance(
            supplements, (str, bytes)
        ):
            for supplement_ref in supplements:
                add_ticket_ref(supplement_ref)
        supplement_dir = root / "supplements"
        if supplement_dir.is_dir():
            for ticket_path in sorted(supplement_dir.glob("*.json")):
                add_ticket_ref(ticket_path)
        tickets = [load_json_file(ticket_path) for ticket_path in ticket_paths]

        lifecycle_doc: Any = manifest.get("lifecycle")
        if isinstance(lifecycle_doc, str):
            lifecycle_doc = load_json_file(root / lifecycle_doc)
        if lifecycle_doc is None:
            for conventional in (
                "line-lifecycle.json",
                "acquisition.json",
                "lifecycle.json",
            ):
                if (root / conventional).exists():
                    lifecycle_doc = load_json_file(root / conventional)
                    break

        requests: list[WindowRequest] = []
        raw_requests = manifest.get("requests")
        requests_path = root / "requests.json"
        if isinstance(raw_requests, str):
            request_ref = Path(raw_requests)
            if not request_ref.is_absolute():
                request_ref = root / request_ref
            raw_requests = load_json_file(request_ref)
        if raw_requests is None and requests_path.exists():
            raw_requests = load_json_file(requests_path)
        if isinstance(raw_requests, Sequence):
            for index, request_doc in enumerate(raw_requests):
                if isinstance(request_doc, WindowRequest):
                    requests.append(request_doc)
                elif isinstance(request_doc, Mapping):
                    requests.append(
                        WindowRequest(
                            require_time(
                                request_doc.get(
                                    "common_start", request_doc.get("start")
                                )
                            ),
                            require_time(
                                request_doc.get("common_end", request_doc.get("end"))
                            ),
                            window_id=str(
                                request_doc.get("window_id", f"W{index + 1}")
                            ),
                            title=request_doc.get("title"),
                        )
                    )

        bench = cls(
            sources,
            aliases=aliases,
            tickets=tickets,
            lifecycle=lifecycle_doc,
            case_id=manifest.get("case_id"),
            version=str(manifest.get("version", "v1")),
        )
        bench.bundle_dir = root
        bench.requests = requests
        return bench

    def with_supplement(
        self, ticket: Any, *, version: str | None = None
    ) -> DiagnosticBench:
        """Return a new bench carrying one higher-revision supplemental ticket."""
        current_segments = list(self.index.segments)
        max_revision = max(
            (segment.revision for segment in current_segments), default=-1
        )
        new_segments = list(
            iter_segment_docs(
                ticket,
                source_canonical=self._source_name_map,
                revision_offset=max_revision + 1,
            )
        )
        combined = [*current_segments, *new_segments]
        bench = DiagnosticBench(
            {source_id: spec for source_id, spec in self.source_specs.items()},
            aliases=list(self.identity.aliases),
            tickets=[combined],
            lifecycle=self.stops,
            case_id=self.case_id,
            version=version or self.version,
        )
        bench.bundle_dir = self.bundle_dir
        bench.requests = list(self.requests)
        return bench

    # -- core window build --------------------------------------------------

    def window(
        self,
        request: WindowRequest,
        *,
        include_all_pending: bool = True,
        version: str | None = None,
    ) -> WindowProduct:
        left = request.common_start
        source_order = {
            source_id: index for index, source_id in enumerate(self.source_specs)
        }

        source_reports: dict[str, _SourceReport] = {}
        all_event_records: list[dict[str, Any]] = []
        all_pending: list[dict[str, Any]] = []
        total_scanned = 0
        total_pending = 0
        source_dicts: list[dict[str, Any]] = []
        literal_catalog: list[dict[str, Any]] = []

        stop_map = self._stop_map()
        recovery_seen: set[str] = set()

        for source_id, spec in self.source_specs.items():
            report = self._process_source(
                source_id, spec, request, stop_map, recovery_seen, include_all_pending
            )
            source_reports[source_id] = report
            total_scanned += report.change_count
            total_pending += report.pending_total
            all_event_records.extend(report.window_events)
            all_pending.extend(report.pending_events)
            source_dicts.append(
                {
                    "source": source_id,
                    "file": spec.file_display,
                    "label": spec.label,
                    "sha256": report.sha256,
                    "change_events": report.change_count,
                    "last_raw_tick": report.last_tick,
                    "dumping_enabled_at_eof": report.dumping_enabled,
                    "dumpoff_tick": report.dumpoff_tick,
                }
            )
            for info in report.declarations.values():
                identity = self.identity.physical_identity(source_id, info.id_code)
                literal_catalog.append(
                    {
                        "source": source_id,
                        "id_code": info.id_code,
                        "reference": info.reference,
                        "name_path": info.name_path,
                        "var_type": info.type_,
                        "size": info.size,
                        **identity,
                    }
                )

        events = sorted(
            all_event_records,
            key=lambda event: (
                event["common_time_exact"],
                source_order.get(event["source"], 999),
                event["seq"],
            ),
        )
        for index, event in enumerate(events):
            event["window_index"] = index

        pending_events = all_pending if include_all_pending else []
        pending_events.sort(
            key=lambda event: (
                source_order.get(event["source"], 999),
                event["tick"],
                event["seq"],
            )
        )

        conflicts = self._build_conflicts(events, left)
        undetermined = self._build_undetermined(
            request, source_reports, stop_map, recovery_seen
        )
        head = self._build_head(request, source_reports, conflicts, undetermined)

        for event in events:
            event.pop("common_time_exact", None)
        clock_segments = self._collect_clock_segments(request, events, head)

        product = WindowProduct(
            schema=SCHEMA_PRODUCT,
            product_id=f"{request.window_id}-{version or self.version}",
            case_id=self.case_id,
            version=version or self.version,
            created_at=utc_now_iso(),
            request=request.to_dict(),
            ticket_set_hash=self.index.ticket_set_hash(),
            sources=source_dicts,
            aliases=[alias.to_dict() for alias in self.identity.aliases],
            literals=literal_catalog,
            clock_segments=[segment.to_dict() for segment in clock_segments],
            head=head,
            events=events,
            pending_events=pending_events,
            conflicts=conflicts,
            undetermined=undetermined,
            stats={
                "sources": len(self.source_specs),
                "change_events_scanned": total_scanned,
                "calibrated_window_events": len(events),
                "pending_events_scanned": total_pending,
                "pending_events_reported": len(pending_events),
                "head_wires": len(head),
                "conflict_groups": len(conflicts),
                "undetermined_lines": len(undetermined),
                "clock_segments_in_window": len(clock_segments),
                "literal_declarations": len(literal_catalog),
                "retained_records": len(events)
                + len(pending_events)
                + sum(len(item.get("source_positions", {})) for item in head.values()),
            },
            notes=[
                "Window interval is [common_start, common_end); head is the state after "
                "all calibrated events at common_start in original file order.",
                "Same literal in different sources is an independent physical wire unless "
                "a registered alias joins it.",
            ],
        )
        return product

    def build_window(
        self,
        common_start: Any,
        common_end: Any,
        *,
        window_id: str = "W1",
        title: str | None = None,
        include_all_pending: bool = True,
        version: str | None = None,
    ) -> WindowProduct:
        request = WindowRequest(
            require_time(common_start),
            require_time(common_end),
            window_id=window_id,
            title=title,
        )
        return self.window(
            request, include_all_pending=include_all_pending, version=version
        )

    # -- per-source streaming processing -----------------------------------

    def _stop_map(self) -> dict[tuple[str, str], list[StopSpec]]:
        mapping: dict[tuple[str, str], list[StopSpec]] = {}
        for stop in self.stops:
            mapping.setdefault((stop.source, stop.id_code), []).append(stop)
        for stops in mapping.values():
            stops.sort(key=lambda stop: stop.at_tick)
        return mapping

    def _open_stream(self, spec: SourceSpec) -> tuple[Any, bool, _HashingReader | None]:
        source_input = spec.input
        if isinstance(source_input, Path):
            handle = source_input.open("rb")
            return handle, True, None
        if isinstance(source_input, str):
            handle = Path(source_input).open("rb")
            return handle, True, None
        if isinstance(source_input, bytes):
            return io.BytesIO(source_input), True, None
        if hasattr(source_input, "readinto"):
            hashing = _HashingReader(source_input)  # type: ignore[arg-type]
            return hashing, False, hashing
        data = source_input.read()
        if isinstance(data, str):
            data = data.encode("utf-8")
        return io.BytesIO(data), True, None

    def _process_source(
        self,
        source_id: str,
        spec: SourceSpec,
        request: WindowRequest,
        stop_map: dict[tuple[str, str], list[StopSpec]],
        recovery_seen: set[str],
        include_all_pending: bool,
    ) -> _SourceReport:
        scanner = VCDScan(source_id)
        stream, owns_stream, hashing = self._open_stream(spec)
        report = _SourceReport(source_id=source_id)
        head_positions: dict[tuple[str, str], Position] = {}
        latest_raw: dict[tuple[str, str], RawEvent] = {}
        try:
            for event in scanner.events(stream):
                report.change_count += 1
                key = (source_id, event.id_code)
                latest_raw[key] = event
                resolution = self.index.resolve(source_id, event.tick)
                for stop in stop_map.get(key, ()):
                    if event.tick > stop.at_tick and stop.stop_id not in recovery_seen:
                        recovery_seen.add(stop.stop_id)
                        segment, common = (
                            resolution if resolution is not None else (None, None)
                        )
                        report.recovery_events[stop.stop_id] = self._event_record(
                            event, segment, common, request, source_id
                        )
                if resolution is None:
                    report.pending_total += 1
                    record = self._event_record(event, None, None, request, source_id)
                    report.pending_events.append(record)
                    continue
                segment, common = resolution
                record = self._event_record(event, segment, common, request, source_id)
                if common <= request.common_start:
                    head_positions[key] = Position.from_event(event, segment, common)
                if request.common_start <= common < request.common_end:
                    report.window_events.append(record)
        finally:
            if owns_stream:
                stream.close()
        report.declarations = scanner.declarations
        report.head_positions = head_positions
        report.latest_raw = latest_raw
        report.last_tick = scanner.last_tick
        report.dumping_enabled = scanner.dumping_enabled
        report.dumpoff_tick = scanner.dumpoff_tick
        if hashing is not None:
            report.sha256 = hashing.digest.hexdigest()
        elif isinstance(spec.input, (Path, str)):
            report.sha256 = sha256_file(Path(spec.input))
        elif isinstance(spec.input, bytes):
            report.sha256 = sha256_bytes(spec.input)
        else:
            report.sha256 = None
        return report

    def _event_record(
        self,
        event: RawEvent,
        segment: ClockSegment | None,
        common: Fraction | None,
        request: WindowRequest,
        source_id: str,
    ) -> dict[str, Any]:
        identity = self.identity.physical_identity(source_id, event.id_code)
        record: dict[str, Any] = {
            "event_id": f"{source_id}#{event.seq}",
            "source": source_id,
            "source_file": self.source_specs[source_id].file_display,
            "seq": event.seq,
            "line": event.line,
            "order_in_tick": event.order_in_tick,
            "tick": event.tick,
            "id_code": event.id_code,
            "reference": event.reference,
            "name_path": event.name_path,
            "wire_id": identity["wire_id"],
            "identity_kind": identity["identity_kind"],
            "alias_id": identity["alias_id"],
            "value": event.value,
            "value_text": event.value_text,
            "state_class": event.state_class,
            "section": event.section,
            "calibration_status": CALIBRATED if segment is not None else PENDING,
            "common_time": time_to_json(common) if common is not None else None,
            "common_time_exact": common,
            "segment_id": segment.segment_id if segment else None,
            "ticket_id": segment.ticket_id if segment else None,
            "window_id": request.window_id,
        }
        return record

    # -- conflicts, head and undetermined ----------------------------------

    def _build_conflicts(
        self, events: list[dict[str, Any]], left: Fraction
    ) -> list[dict[str, Any]]:
        groups: dict[tuple[str, Any], list[dict[str, Any]]] = {}
        for event in events:
            if (
                event["calibration_status"] != CALIBRATED
                or event["common_time_exact"] is None
            ):
                continue
            key = (event["wire_id"], event["common_time_exact"])
            groups.setdefault(key, []).append(event)
        conflicts: list[dict[str, Any]] = []
        for (wire_id, common_exact), group in sorted(
            groups.items(), key=lambda item: (str(item[0][1]), item[0][0])
        ):
            sources = {event["source"] for event in group}
            if len(sources) < 2:
                continue
            positions = {
                (event["state_class"], self._comparable_value(event)) for event in group
            }
            if len(positions) < 2:
                continue
            phase = "left_head" if common_exact == left else "window"
            conflict_id = f"CF-{slugify(wire_id)}-{len(conflicts) + 1:03d}"
            conflicts.append(
                {
                    "conflict_id": conflict_id,
                    "wire_id": wire_id,
                    "common_time": time_to_json(common_exact),
                    "common_time_exact": common_exact,
                    "phase": phase,
                    "resolution": "preserve_all_edges",
                    "edges": [
                        {
                            "event_id": event["event_id"],
                            "source": event["source"],
                            "id_code": event["id_code"],
                            "tick": event["tick"],
                            "value": event["value"],
                            "value_text": event["value_text"],
                            "state_class": event["state_class"],
                            "segment_id": event["segment_id"],
                            "seq": event["seq"],
                        }
                        for event in sorted(
                            group, key=lambda e: (e["source"], e["seq"])
                        )
                    ],
                }
            )
        for conflict in conflicts:
            conflict.pop("common_time_exact", None)
        return conflicts

    @staticmethod
    def _comparable_value(event: dict[str, Any]) -> Any:
        value = event["value"]
        if isinstance(value, (int, float)):
            return ("num", float(value))
        return ("text", str(value).upper())

    def _synthetic_dumpoff_stops(
        self, reports: Mapping[str, _SourceReport]
    ) -> list[StopSpec]:
        synthetic: list[StopSpec] = []
        for source_id, report in reports.items():
            if report.dumping_enabled or report.dumpoff_tick is None:
                continue
            id_codes = set(report.declarations) | {key[1] for key in report.latest_raw}
            for id_code in sorted(id_codes):
                synthetic.append(
                    StopSpec(
                        source=source_id,
                        id_code=id_code,
                        at_tick=report.dumpoff_tick,
                        reason=DUMPOFF_STOP_REASON,
                        stop_id=f"DUMPOFF-{source_id}-{slugify(id_code)}",
                    )
                )
        return synthetic

    def _build_undetermined(
        self,
        request: WindowRequest,
        reports: Mapping[str, _SourceReport],
        stop_map: dict[tuple[str, str], list[StopSpec]],
        recovery_seen: set[str],
    ) -> list[dict[str, Any]]:
        all_stops = list(self.stops) + self._synthetic_dumpoff_stops(reports)
        entries: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, int]] = set()
        for stop in all_stops:
            key_tuple = (stop.source, stop.id_code, stop.at_tick)
            if key_tuple in seen_keys:
                continue
            seen_keys.add(key_tuple)
            report = reports.get(stop.source)
            resolution = self.index.resolve(stop.source, stop.at_tick)
            stop_common = resolution[1] if resolution is not None else None
            latest = (
                report.latest_raw.get((stop.source, stop.id_code)) if report else None
            )
            recovered = stop.stop_id in recovery_seen
            recovery_common: Fraction | None = None
            recovery_tick: int | None = None
            recovery_event_id: str | None = None
            if not recovered and latest is not None and latest.tick > stop.at_tick:
                latest_res = self.index.resolve(stop.source, latest.tick)
                if latest_res is not None:
                    recovered = True
                    recovery_common = latest_res[1]
                    recovery_tick = latest.tick
                    recovery_event_id = f"{stop.source}#{latest.seq}"
            if recovered:
                recovery_record = (
                    report.recovery_events.get(stop.stop_id) if report else None
                )
                if recovery_record is not None:
                    recovery_tick = recovery_record["tick"]
                    recovery_common = (
                        as_time(recovery_record["common_time"])
                        if recovery_record["common_time"] is not None
                        else None
                    )
                    recovery_event_id = recovery_record["event_id"]
            if stop_common is not None and stop_common >= request.common_end:
                continue
            if (
                recovered
                and recovery_common is not None
                and recovery_common <= request.common_start
            ):
                continue
            last_credible: dict[str, Any] | None = None
            if report is not None:
                head_position = report.head_positions.get((stop.source, stop.id_code))
                if head_position is not None and head_position.tick <= stop.at_tick:
                    last_credible = head_position.to_dict()
                elif latest is not None and latest.tick <= stop.at_tick:
                    last_credible = {
                        "source": stop.source,
                        "id_code": stop.id_code,
                        "tick": latest.tick,
                        "value": latest.value,
                        "value_text": latest.value_text,
                        "state_class": latest.state_class,
                        "event_seq": latest.seq,
                    }
            effective_start = (
                max(request.common_start, stop_common)
                if stop_common is not None
                else request.common_start
            )
            effective_end = (
                min(request.common_end, recovery_common)
                if recovery_common is not None
                else request.common_end
            )
            identity = self.identity.physical_identity(stop.source, stop.id_code)
            entries.append(
                {
                    "wire_id": identity["wire_id"],
                    "identity_kind": identity["identity_kind"],
                    "alias_id": identity["alias_id"],
                    "source": stop.source,
                    "id_code": stop.id_code,
                    "reference": self._reference_for(report, stop.id_code),
                    "stop_id": stop.stop_id,
                    "reason": stop.reason,
                    "stop_tick": stop.at_tick,
                    "stop_common": time_to_json(stop_common),
                    "recovered": recovered,
                    "recovery_tick": recovery_tick,
                    "recovery_common": time_to_json(recovery_common),
                    "recovery_event_id": recovery_event_id,
                    "effective_start": time_to_json(effective_start),
                    "effective_end": time_to_json(effective_end),
                    "last_credible": last_credible,
                    "last_credible_value": (
                        last_credible.get("value_text") or last_credible.get("value")
                        if last_credible
                        else None
                    ),
                    "state_position": STATE_UNDETERMINED,
                }
            )
        entries.sort(
            key=lambda item: (item["source"], item["id_code"], item["stop_tick"])
        )
        return entries

    @staticmethod
    def _reference_for(report: _SourceReport | None, id_code: str) -> str | None:
        if report is None:
            return None
        info = report.declarations.get(id_code)
        return info.reference if info else None

    def _build_head(
        self,
        request: WindowRequest,
        reports: Mapping[str, _SourceReport],
        conflicts: Sequence[dict[str, Any]],
        undetermined: Sequence[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        left = request.common_start
        head: dict[str, dict[str, Any]] = {}
        wire_sources: dict[str, dict[str, Position | None]] = {}
        wire_alias: dict[str, AliasRecord | None] = {}

        undetermined_by_key: dict[tuple[str, str], dict[str, Any]] = {
            (item["source"], item["id_code"]): item for item in undetermined
        }

        for source_id, report in reports.items():
            for key, position in report.head_positions.items():
                wire_id = self.identity.wire_id(key[0], key[1])
                wire_sources.setdefault(wire_id, {})[source_id] = position
                wire_alias[wire_id] = self.identity.alias_for_wire(wire_id)

        for alias in self.identity.aliases:
            if alias.status != "registered":
                continue
            wire_sources.setdefault(alias.wire_id, {})
            wire_alias[alias.wire_id] = alias
            for endpoint in alias.endpoints:
                wire_sources[alias.wire_id].setdefault(endpoint.source, None)

        left_conflicts_by_wire: dict[str, dict[str, Any]] = {}
        for conflict in conflicts:
            if conflict["phase"] == "left_head":
                left_conflicts_by_wire[conflict["wire_id"]] = conflict

        source_ids = list(self.source_specs)
        for wire_id, positions_by_source in wire_sources.items():
            wire_alias_record = wire_alias.get(wire_id)
            source_positions: dict[str, dict[str, Any] | None] = {}
            for source_id in source_ids:
                head_position = positions_by_source.get(source_id)
                if head_position is None:
                    source_positions[source_id] = None
                    continue
                undetermined_item = undetermined_by_key.get(
                    (source_id, head_position.id_code)
                )
                stop_common = (
                    as_time(undetermined_item["stop_common"])
                    if undetermined_item is not None
                    else None
                )
                if (
                    undetermined_item is not None
                    and not undetermined_item["recovered"]
                    and stop_common is not None
                    and stop_common <= left
                    and head_position.tick <= undetermined_item["stop_tick"]
                ):
                    source_positions[source_id] = Position(
                        state_class=STATE_UNDETERMINED,
                        value=None,
                        source=source_id,
                        id_code=head_position.id_code,
                        reference=head_position.reference,
                        tick=undetermined_item["stop_tick"],
                        common_time=stop_common,
                        segment_id=None,
                        ticket_id=None,
                        event_seq=head_position.event_seq,
                        line=head_position.line,
                        reason=undetermined_item["reason"],
                        last_credible=head_position.to_dict(),
                    ).to_dict()
                else:
                    source_positions[source_id] = head_position.to_dict()

            active = {
                source_id: position_dict
                for source_id, position_dict in source_positions.items()
                if position_dict is not None
            }
            merged_position: dict[str, Any] | None = None
            divergent = False
            if active:
                signatures = {
                    (item["state_class"], self._json_comparable(item.get("value")))
                    for item in active.values()
                }
                if len(signatures) == 1:
                    chosen = next(iter(active.values()))
                    merged_position = dict(chosen)
                    merged_position["sources"] = sorted(active)
                else:
                    divergent = True

            if wire_alias_record is not None:
                identity_dict: dict[str, Any] = {
                    "wire_id": wire_id,
                    "identity_kind": "registered_true_alias",
                    "alias_id": wire_alias_record.alias_id,
                    "handoff_ticket_id": wire_alias_record.ticket_id,
                    "joined_sources": [
                        endpoint.source for endpoint in wire_alias_record.endpoints
                    ],
                }
                endpoints = [
                    endpoint.to_dict() for endpoint in wire_alias_record.endpoints
                ]
                alias_dict = wire_alias_record.to_dict()
            else:
                first_source = next(iter(active), source_ids[0] if source_ids else "")
                first_position = active.get(first_source)
                first_id = first_position["id_code"] if first_position else ""
                identity_dict = self.identity.physical_identity(first_source, first_id)
                endpoints = None
                alias_dict = None

            head[wire_id] = {
                "wire_id": wire_id,
                "identity": identity_dict,
                "alias": alias_dict,
                "endpoints": endpoints,
                "position": merged_position,
                "divergent": divergent,
                "source_positions": source_positions,
                "conflict": left_conflicts_by_wire.get(wire_id),
                "left_common_time": time_to_json(left),
            }
        return head

    def _collect_clock_segments(
        self,
        request: WindowRequest,
        events: Sequence[dict[str, Any]],
        head: Mapping[str, dict[str, Any]],
    ) -> list[ClockSegment]:
        chosen: dict[tuple[str, str, int, int], ClockSegment] = {}

        def remember(segment: ClockSegment | None) -> None:
            if segment is None:
                return
            chosen[
                (segment.source, segment.segment_id, segment.revision, segment.order)
            ] = segment

        for source_id in self.source_specs:
            for segment in self.index.segments_intersecting_window(
                source_id, request.common_start, request.common_end
            ):
                remember(segment)

        referenced_ids: set[str] = set()
        for event in events:
            segment_id = event.get("segment_id")
            if segment_id:
                referenced_ids.add(str(segment_id))
        for head_entry in head.values():
            for position in head_entry.get("source_positions", {}).values():
                if not position:
                    continue
                if position.get("segment_id"):
                    referenced_ids.add(str(position["segment_id"]))
                last_credible = position.get("last_credible") or {}
                if last_credible.get("segment_id"):
                    referenced_ids.add(str(last_credible["segment_id"]))

        for segment in self.index.segments:
            if segment.segment_id in referenced_ids:
                remember(segment)

        source_order = {
            source_id: index for index, source_id in enumerate(self.source_specs)
        }
        result = sorted(
            chosen.values(),
            key=lambda seg: (
                source_order.get(seg.source, 999),
                seg.tick_start,
                seg.revision,
                seg.order,
            ),
        )
        return result

    @staticmethod
    def _json_comparable(value: Any) -> Any:
        if isinstance(value, (int, float)):
            return ("num", float(value))
        return ("text", str(value).upper())


@dataclass
class Position:
    state_class: str
    value: Any
    source: str
    id_code: str
    reference: str | None
    tick: int
    common_time: Fraction | None
    segment_id: str | None
    ticket_id: str | None
    event_seq: int
    line: int | None = None
    value_text: str | None = None
    reason: str | None = None
    last_credible: dict[str, Any] | None = None

    @classmethod
    def from_event(
        cls, event: RawEvent, segment: ClockSegment, common: Fraction
    ) -> Position:
        return cls(
            state_class=event.state_class,
            value=event.value,
            source=event.source,
            id_code=event.id_code,
            reference=event.reference,
            tick=event.tick,
            common_time=common,
            segment_id=segment.segment_id,
            ticket_id=segment.ticket_id,
            event_seq=event.seq,
            line=event.line,
            value_text=event.value_text,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "state_class": self.state_class,
            "value": self.value,
            "value_text": self.value_text,
            "source": self.source,
            "id_code": self.id_code,
            "reference": self.reference,
            "tick": self.tick,
            "common_time": time_to_json(self.common_time),
            "segment_id": self.segment_id,
            "ticket_id": self.ticket_id,
            "event_seq": self.event_seq,
            "line": self.line,
            "reason": self.reason,
            "last_credible": self.last_credible,
        }


@dataclass
class _SourceReport:
    source_id: str
    change_count: int = 0
    pending_total: int = 0
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    window_events: list[dict[str, Any]] = field(default_factory=list)
    declarations: dict[str, VarInfo] = field(default_factory=dict)
    head_positions: dict[tuple[str, str], Position] = field(default_factory=dict)
    latest_raw: dict[tuple[str, str], RawEvent] = field(default_factory=dict)
    recovery_events: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_tick: int = 0
    dumping_enabled: bool = True
    dumpoff_tick: int | None = None
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Product archive (versioned, reopenable history)
# ---------------------------------------------------------------------------


class ProductArchive:
    """Versioned on-disk store of reopenable window products.

    Layout::

        <root>/products/<window_id>/v001/window.json
        <root>/products/<window_id>/v001/manifest.json
        <root>/products/<window_id>/v002/...

    Existing version directories are never modified, so historical products
    stay reopenable after supplemental tickets create new versions.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.products_dir = self.root / "products"

    def _stream_dir(self, window_id: str) -> Path:
        return self.products_dir / slugify(window_id)

    def versions(self, window_id: str) -> list[dict[str, Any]]:
        stream_dir = self._stream_dir(window_id)
        if not stream_dir.exists():
            return []
        records = []
        for version_dir in sorted(stream_dir.iterdir()):
            manifest_path = version_dir / "manifest.json"
            if manifest_path.exists():
                records.append(load_json_file(manifest_path))
        records.sort(key=lambda item: item.get("sequence", 0))
        return records

    def next_version_label(self, window_id: str) -> str:
        existing = self.versions(window_id)
        sequence = len(existing) + 1
        return f"v{sequence:03d}"

    def save(
        self,
        product: WindowProduct,
        *,
        version: str | None = None,
        parent: str | None = None,
    ) -> Path:
        window_id = product.request["window_id"]
        version_label = version or self.next_version_label(window_id)
        version_dir = self._stream_dir(window_id) / slugify(version_label)
        if version_dir.exists():
            raise FileExistsError(
                f"Product version already exists and is immutable: {version_dir}"
            )
        version_dir.mkdir(parents=True, exist_ok=True)
        window_path = product.write(version_dir / "window.json")
        window_bytes = window_path.read_bytes()
        manifest = {
            "schema": SCHEMA_ARCHIVE_MANIFEST,
            "product_id": product.product_id,
            "window_id": window_id,
            "version": version_label,
            "sequence": len(self.versions(window_id)) + 1,
            "parent_version": parent
            or (
                self.versions(window_id)[-1]["version"]
                if self.versions(window_id)
                else None
            ),
            "created_at": product.created_at,
            "window_sha256": sha256_bytes(window_bytes),
            "ticket_set_hash": product.ticket_set_hash,
            "window": product.request.get("interval"),
            "counts": product.summary(),
            "window_file": "window.json",
        }
        (version_dir / "manifest.json").write_text(
            json_dumps(manifest), encoding="utf-8"
        )
        return version_dir

    def load(self, window_id: str, version: str | None = None) -> WindowProduct:
        records = self.versions(window_id)
        if not records:
            raise KeyError(f"No products archived for window {window_id!r}")
        manifest = next(
            (record for record in records if record["version"] == version), records[-1]
        )
        return WindowProduct.load(
            self._stream_dir(window_id) / manifest["version"] / "window.json"
        )

    def load_path(self, window_json: str | Path) -> WindowProduct:
        return WindowProduct.load(window_json)


def _event_universe(product: WindowProduct) -> dict[str, tuple[str, dict[str, Any]]]:
    universe: dict[str, tuple[str, dict[str, Any]]] = {}
    for event in product.events:
        universe[event["event_id"]] = ("window_event", event)
    for event in product.pending_events:
        universe[event["event_id"]] = ("pending_calibration", event)
    return universe


def diff_products(
    old: WindowProduct, new: WindowProduct, *, affected_segment_ids: Sequence[str] = ()
) -> dict[str, Any]:
    """Compare two versions; a supplement should only touch intersecting events.

    Events are matched by their stable source sequence id (``source#seq``),
    including moves between the pending list and the calibrated event list,
    which is exactly what filling a ticket gap changes.
    """
    old_universe = _event_universe(old)
    new_universe = _event_universe(new)
    calibration_fields = (
        "common_time",
        "segment_id",
        "ticket_id",
        "calibration_status",
        "state_class",
        "value",
        "value_text",
        "tick",
        "source",
        "id_code",
    )
    changed: list[dict[str, Any]] = []
    unchanged = 0
    for event_id in sorted(set(old_universe) | set(new_universe)):
        old_entry = old_universe.get(event_id)
        new_entry = new_universe.get(event_id)
        if old_entry is None or new_entry is None:
            continue
        old_location, old_event = old_entry
        new_location, new_event = new_entry
        before = {key: old_event.get(key) for key in calibration_fields}
        after = {key: new_event.get(key) for key in calibration_fields}
        if before != after or old_location != new_location:
            changed.append(
                {
                    "event_id": event_id,
                    "source": new_event["source"],
                    "tick": new_event["tick"],
                    "wire_id": new_event.get("wire_id"),
                    "location_before": old_location,
                    "location_after": new_location,
                    "segment_id_before": old_event.get("segment_id"),
                    "segment_id_after": new_event.get("segment_id"),
                    "common_time_before": old_event.get("common_time"),
                    "common_time_after": new_event.get("common_time"),
                    "status_before": old_event.get(
                        "calibration_status",
                        PENDING
                        if old_location == "pending_calibration"
                        else CALIBRATED,
                    ),
                    "status_after": new_event.get(
                        "calibration_status",
                        PENDING
                        if new_location == "pending_calibration"
                        else CALIBRATED,
                    ),
                }
            )
        else:
            unchanged += 1
    added = sorted(set(new_universe) - set(old_universe))
    removed = sorted(set(old_universe) - set(new_universe))

    old_segments = {segment["segment_id"]: segment for segment in old.clock_segments}
    new_segments = {segment["segment_id"]: segment for segment in new.clock_segments}
    segments_added = sorted(set(new_segments) - set(old_segments))
    segments_removed = sorted(set(old_segments) - set(new_segments))
    segment_anchor_changes = []
    for segment_id in sorted(set(old_segments) & set(new_segments)):
        old_segment = old_segments[segment_id]
        new_segment = new_segments[segment_id]
        anchor_fields = ("tick_start", "tick_end", "common_start", "tick_duration")
        if any(old_segment.get(key) != new_segment.get(key) for key in anchor_fields):
            segment_anchor_changes.append(
                {
                    "segment_id": segment_id,
                    "before": {key: old_segment.get(key) for key in anchor_fields},
                    "after": {key: new_segment.get(key) for key in anchor_fields},
                }
            )

    head_changes: list[dict[str, Any]] = []
    for wire_id in sorted(set(old.head) | set(new.head)):
        old_head = old.head.get(wire_id, {})
        new_head = new.head.get(wire_id, {})
        old_positions = json.dumps(
            old_head.get("source_positions"), sort_keys=True, default=str
        )
        new_positions = json.dumps(
            new_head.get("source_positions"), sort_keys=True, default=str
        )
        if old_positions != new_positions:
            head_changes.append({"wire_id": wire_id})

    affected = set(affected_segment_ids) | set(segments_added)
    outside_supplement = [
        change["event_id"]
        for change in changed
        if affected
        and change["segment_id_after"] not in affected
        and change["segment_id_before"] not in affected
        and change["location_before"] == change["location_after"]
    ]
    return {
        "schema": SCHEMA_DIFF,
        "old_product": old.product_id,
        "new_product": new.product_id,
        "old_version": old.version,
        "new_version": new.version,
        "affected_segment_ids": sorted(affected),
        "changed_event_count": len(changed),
        "unchanged_event_count": unchanged,
        "added_event_ids": added,
        "removed_event_ids": removed,
        "changed_events": changed,
        "segments_added": segments_added,
        "segments_removed": segments_removed,
        "segment_anchor_changes": segment_anchor_changes,
        "head_changes": head_changes,
        "changes_outside_supplement": outside_supplement,
        "only_intersecting_waveforms_changed": not outside_supplement,
        "history_reopenable": True,
    }


# ---------------------------------------------------------------------------
# Convenience functional API
# ---------------------------------------------------------------------------


def build_window(
    sources: Mapping[str, Any],
    common_start: Any,
    common_end: Any,
    *,
    tickets: Sequence[Any] = (),
    aliases: Sequence[Any] = (),
    lifecycle: Any = None,
    window_id: str = "W1",
    case_id: str | None = None,
    version: str = "v1",
    include_all_pending: bool = True,
) -> WindowProduct:
    """Build one :class:`WindowProduct` from in-memory or path inputs."""
    bench = DiagnosticBench(
        sources,
        aliases=aliases,
        tickets=tickets,
        lifecycle=lifecycle,
        case_id=case_id,
        version=version,
    )
    return bench.build_window(
        common_start,
        common_end,
        window_id=window_id,
        include_all_pending=include_all_pending,
    )


def open_product(path: str | Path) -> WindowProduct:
    """Reopen a previously written ``window.json`` product."""
    return WindowProduct.load(path)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _cmd_build(args: argparse.Namespace) -> int:
    bench = DiagnosticBench.from_bundle(args.bundle)
    archive = ProductArchive(args.out or bench.bundle_dir or args.bundle)
    requests: list[WindowRequest]
    if args.window:
        requests = [WindowRequest.parse(args.window, window_id=args.window_id or "W1")]
    elif bench.requests:
        requests = bench.requests
    else:
        raise SystemExit("Provide --window L:R or a requests.json in the bundle")
    for request in requests:
        version_label = args.version or archive.next_version_label(request.window_id)
        product = bench.window(
            request, include_all_pending=not args.no_all_pending, version=version_label
        )
        version_dir = archive.save(product, version=version_label)
        print(
            json_dumps(
                {
                    "command": "build",
                    "product_dir": str(version_dir),
                    "window_json": str(version_dir / "window.json"),
                    **product.summary(),
                }
            ).rstrip()
        )
        if args.markdown:
            markdown_path = Path(args.markdown)
            if len(requests) > 1:
                markdown_path = markdown_path.with_name(
                    f"{markdown_path.stem}-{request.window_id}.md"
                )
            markdown_path.write_text(product.to_markdown(), encoding="utf-8")
    return 0


def _cmd_reopen(args: argparse.Namespace) -> int:
    product = WindowProduct.load(args.product)
    if args.json:
        print(product.to_json(), end="")
    else:
        print(product.to_markdown())
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    product = WindowProduct.load(args.product)
    Path(args.out).write_text(product.to_markdown(), encoding="utf-8")
    print(str(Path(args.out).resolve()))
    return 0


def _cmd_supplement(args: argparse.Namespace) -> int:
    bundle_dir = Path(args.bundle)
    bench = DiagnosticBench.from_bundle(bundle_dir)
    ticket_doc = load_json_file(args.ticket)
    affected_ids = [
        segment.segment_id
        for segment in iter_segment_docs(
            ticket_doc, source_canonical=bench._source_name_map
        )
    ]
    new_bench = bench.with_supplement(ticket_doc)

    if args.register:
        supplements_dir = bundle_dir / "supplements"
        supplements_dir.mkdir(parents=True, exist_ok=True)
        ticket_id = None
        if isinstance(ticket_doc, dict):
            ticket_id = ticket_doc.get("ticket_id") or ticket_doc.get("id")
            if (
                ticket_id is None
                and isinstance(ticket_doc.get("tickets"), list)
                and ticket_doc["tickets"]
            ):
                first_ticket = ticket_doc["tickets"][0]
                if isinstance(first_ticket, dict):
                    ticket_id = first_ticket.get("ticket_id") or first_ticket.get("id")
        target_name = f"{slugify(str(ticket_id or Path(args.ticket).stem))}.json"
        registered_path = supplements_dir / target_name
        if not registered_path.exists():
            registered_path.write_text(json_dumps(ticket_doc), encoding="utf-8")
        manifest_path = bundle_dir / "bundle.json"
        if manifest_path.exists():
            manifest = load_json_file(manifest_path)
            supplements = manifest.setdefault("supplements", [])
            rel = f"supplements/{target_name}"
            if rel not in supplements:
                supplements.append(rel)
            manifest_path.write_text(json_dumps(manifest), encoding="utf-8")

    if args.window:
        requests = [WindowRequest.parse(args.window, window_id=args.window_id or "W1")]
    elif bench.requests:
        requests = bench.requests
    else:
        raise SystemExit("Provide --window L:R or a requests.json in the bundle")

    archive = ProductArchive(args.out or bundle_dir)
    for request in requests:
        previous_records = archive.versions(request.window_id)
        old_product = archive.load(request.window_id) if previous_records else None
        version_label = archive.next_version_label(request.window_id)
        product = new_bench.window(request, version=version_label)
        version_dir = archive.save(product, version=version_label)
        diff_path = version_dir / "diff.json"
        if old_product is not None:
            diff = diff_products(
                old_product, product, affected_segment_ids=affected_ids
            )
            diff_path.write_text(json_dumps(diff), encoding="utf-8")
        else:
            diff = None
            diff_path.write_text(
                json_dumps(
                    {
                        "schema": SCHEMA_DIFF,
                        "only_intersecting_waveforms_changed": True,
                        "note": "First archived version for this window; no previous version.",
                    }
                ),
                encoding="utf-8",
            )
        print(
            json_dumps(
                {
                    "command": "supplement",
                    "product_dir": str(version_dir),
                    "diff": str(diff_path),
                    "affected_segment_ids": affected_ids,
                    "changed_events": diff["changed_event_count"] if diff else 0,
                    "only_intersecting": diff["only_intersecting_waveforms_changed"]
                    if diff
                    else None,
                    **product.summary(),
                }
            ).rstrip()
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vcd.diagnostic",
        description="GSB1109 diagnostic bench: calibrated short-window VCD products.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="Build a window product from a bundle")
    build.add_argument(
        "--bundle", required=True, help="Bundle directory with bundle.json"
    )
    build.add_argument(
        "--window", help="Common-time interval L:R (left inclusive, right exclusive)"
    )
    build.add_argument("--window-id", help="Window id (default W1)")
    build.add_argument("--out", help="Archive root (default: bundle directory)")
    build.add_argument("--version", help="Explicit version label (default auto v001)")
    build.add_argument("--markdown", help="Write a Markdown report to this path")
    build.add_argument(
        "--no-all-pending",
        action="store_true",
        help="Do not list ticket-outside events in the product",
    )
    build.set_defaults(func=_cmd_build)

    reopen = subparsers.add_parser("reopen", help="Reopen a window.json product")
    reopen.add_argument("product", help="Path to window.json")
    reopen.add_argument("--json", action="store_true", help="Print raw product JSON")
    reopen.set_defaults(func=_cmd_reopen)

    report = subparsers.add_parser("report", help="Render a product to Markdown")
    report.add_argument("product", help="Path to window.json")
    report.add_argument("--out", required=True, help="Output Markdown path")
    report.set_defaults(func=_cmd_report)

    supplement = subparsers.add_parser(
        "supplement", help="Add a supplemental calibration ticket"
    )
    supplement.add_argument("--bundle", required=True)
    supplement.add_argument("--ticket", required=True, help="Supplemental ticket JSON")
    supplement.add_argument("--window", help="Common-time interval L:R")
    supplement.add_argument("--window-id")
    supplement.add_argument("--out")
    supplement.add_argument(
        "--register",
        action="store_true",
        help="Copy ticket into bundle supplements/ and update bundle.json",
    )
    supplement.set_defaults(func=_cmd_supplement)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
