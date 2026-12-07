"""Rewrite V8-serialized data while preserving audited spans and references.

V8 serialization assigns each object an id in the order it is first read.
Later occurrences may be written as `kObjectReference` records holding that id.
Replacing a value can therefore change how many objects are registered, shifting
the ids of everything after it. Any surviving back-reference would then point at
the wrong object, and a signed byte range could move to the wrong absolute
position.

This module applies an :class:`ApprovalSheet` to existing serialized data. A
sheet names replaceable value slots and, for each slot, the approved replacement
forms. The planner chooses the complete plan that changes the fewest bytes,
breaking ties by the order the forms are listed in the sheet.

The rewrite is a byte splice: only named slots are rewritten. Public objects
that are not named keep their exact bytes and therefore their identity, even if
another object decodes to the same fields and values. Existing back-references
keep their bytes; a plan that would shift a referenced object's id is rejected
rather than silently re-pointed.

Examples
--------
Replace the first and third cells of a dense array, leaving the fourth
back-reference untouched:

>>> data = bytes.fromhex("ff0f41046f530170307b016f7b00305e02240004")
>>> from v8serialize.rewrite import (
...     ApprovalSheet, ByteSpan, FreshArray, OneByteText, Slot, rewrite,
... )
>>> sheet = ApprovalSheet(
...     slots=[
...         Slot((4, 11), [FreshArray([]), OneByteText("x")]),
...         Slot((14, 15), [FreshArray([]), OneByteText("x")]),
...     ],
...     signed_spans=[ByteSpan(15, 17)],
... )
>>> result = rewrite(data, sheet)
>>> type(result).__name__
'RewriteResult'
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from v8serialize._errors import V8SerializeError
from v8serialize._references import SerializedId, SerializedObjectLog
from v8serialize.constants import SerializationTag
from v8serialize.decode import (
    DecodeContext,
    DefaultDecodeContext,
    ReadableTagStream,
    TagReader,
)
from v8serialize.encode import (
    DefaultEncodeContext,
    TagWriter,
    serialize_object_references,
)
from v8serialize.jstypes import JSArray, JSObject

if TYPE_CHECKING:
    from typing_extensions import TypeAlias


ReadableBinaryLike: TypeAlias = "bytes | bytearray | memoryview"


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer in the V8 serialization varint format."""
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        uint7 = value & 0x7F
        value >>= 7
        if value == 0:
            out.append(uint7)
            return bytes(out)
        out.append(uint7 | 0x80)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise RewriteError("truncated varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte & 0x80 == 0:
            return value, pos
        shift += 7


@dataclass(frozen=True, order=True)
class ByteSpan:
    """A half-open byte range ``[start, end)`` in serialized data."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0:
            raise ValueError("start cannot be negative")
        if self.end < self.start:
            raise ValueError("end must be greater than or equal to start")

    @property
    def length(self) -> int:
        return self.end - self.start

    def __contains__(self, other: object) -> bool:
        if isinstance(other, int):
            return self.start <= other < self.end
        if isinstance(other, ByteSpan):
            return self.start <= other.start and other.end <= self.end
        return NotImplemented

    def overlaps(self, other: ByteSpan) -> bool:
        return self.start < other.end and other.start < self.end

    def extract(self, data: ReadableBinaryLike) -> bytes:
        return bytes(data[self.start : self.end])


# ---------------------------------------------------------------------------
# Approved replacement forms
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BackReference:
    """An approved form that writes a reference to an original public object.

    ``target`` may be the original :class:`SerializedId` (or plain integer id),
    a :class:`Registration`, or a :class:`ValueSpan`. The object must already be
    registered earlier in the output; a forward reference is never produced.
    """

    target: SerializedId | int | Registration | ValueSpan

    @property
    def target_id(self) -> SerializedId:
        target = self.target
        if isinstance(target, int):
            return SerializedId(int(target))
        serialized_id = getattr(target, "serialized_id", None)
        if serialized_id is None:
            raise ValueError(
                f"back-reference target {target!r} does not identify a registered "
                "object"
            )
        return SerializedId(int(serialized_id))


@dataclass(frozen=True)
class Fresh:
    """An approved form that writes a new value instead of an original one."""

    value: object


@dataclass(frozen=True)
class FreshObject(Fresh):
    """An approved form that writes a new plain object.

    The new object is an independent public object even when its fields and
    values match an existing object. It is never silently identified with one.
    """

    def __init__(self, value: object = None, /, **properties: object) -> None:
        if value is None:
            value = properties
        elif properties:
            raise TypeError("pass either a mapping or keyword properties, not both")
        if not isinstance(value, (Mapping, JSObject)):
            raise TypeError("FreshObject value must be a mapping or JSObject")
        object.__setattr__(self, "value", value)


@dataclass(frozen=True)
class FreshArray(Fresh):
    """An approved form that writes a new array.

    ``value`` may be a sequence, a mapping of indexes/properties, or a
    :class:`JSArray`. An empty sequence produces an empty dense array.
    """

    def __init__(self, value: Iterable[object] | Mapping[object, object] = ()) -> None:
        object.__setattr__(self, "value", value)


@dataclass(frozen=True)
class OneByteText(Fresh):
    """An approved form that writes a one-byte (latin1) string."""

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("OneByteText value must be a string")
        try:
            value.encode("latin1")
        except UnicodeEncodeError as e:
            raise ValueError("OneByteText value must be latin1 encodable") from e
        object.__setattr__(self, "value", value)


@dataclass(frozen=True)
class Scalar(Fresh):
    """An approved form that writes a scalar value (or a nested fresh value)."""


@dataclass(frozen=True)
class KeepOriginal:
    """An approved form that leaves the original slot bytes untouched."""


ReplacementForm: TypeAlias = (
    "BackReference | FreshObject | FreshArray | OneByteText | Scalar | KeepOriginal"
)


# ---------------------------------------------------------------------------
# Slots and approval sheet
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    """A replaceable value slot and the forms approved for it."""

    span: ByteSpan
    forms: tuple[ReplacementForm, ...]
    name: str | None = None
    signed_spans: tuple[ByteSpan, ...] = ()

    def __init__(
        self,
        span: ByteSpan | tuple[int, int] | int | None = None,
        forms: Iterable[ReplacementForm] | ReplacementForm = (),
        *,
        start: int | None = None,
        end: int | None = None,
        name: str | None = None,
        signed_spans: Iterable[ByteSpan | tuple[int, int]] = (),
    ) -> None:
        if span is None:
            if start is None or end is None:
                raise ValueError("span or both start and end are required")
            span = (start, end)
        elif start is not None:
            raise TypeError("pass span or start/end, not both")
        if isinstance(span, int):
            if end is None:
                raise ValueError("end is required when span is a start offset")
            start, stop = span, end
        elif isinstance(span, tuple):
            start, stop = span
        else:
            start, stop = span.start, span.end
        if isinstance(forms, (BackReference, Fresh, KeepOriginal)):
            forms = (forms,)
        forms = tuple(forms)
        if not forms:
            raise ValueError("a slot must have at least one approved form")
        signed = tuple(
            ByteSpan(*s) if isinstance(s, tuple) else s for s in signed_spans
        )
        object.__setattr__(self, "span", ByteSpan(start, stop))
        object.__setattr__(self, "forms", forms)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "signed_spans", signed)

    def __repr__(self) -> str:
        name = "" if self.name is None else f"{self.name!r}, "
        return f"Slot({name}{self.span!r}, {len(self.forms)} forms)"


@dataclass(frozen=True)
class ApprovalSheet:
    """The approved slots and signed spans for a rewrite."""

    slots: tuple[Slot, ...]
    signed_spans: tuple[ByteSpan, ...] = ()

    def __init__(
        self,
        slots: Iterable[Slot],
        signed_spans: Iterable[ByteSpan | tuple[int, int]] = (),
    ) -> None:
        slots = tuple(slots)
        signed = tuple(
            ByteSpan(*s) if isinstance(s, tuple) else s for s in signed_spans
        )
        object.__setattr__(self, "slots", slots)
        object.__setattr__(self, "signed_spans", signed)

        spans = sorted({s.span for s in slots})
        for a, b in zip(spans, spans[1:], strict=False):
            if a.overlaps(b):
                raise ValueError(f"slot spans overlap: {a!r} and {b!r}")

        # Slots may overlap signed spans only when the selected form preserves
        # the signed bytes at their original absolute positions. The planner
        # checks that per candidate and reports the actual failing span.


# ---------------------------------------------------------------------------
# Parsed document
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValueSpan:
    """One decoded value and the byte span it occupies."""

    span: ByteSpan
    tag: SerializationTag
    value: object
    serialized_id: SerializedId | None = None
    depth: int = 0
    index: tuple[int, ...] = ()

    @property
    def start(self) -> int:
        return self.span.start

    @property
    def end(self) -> int:
        return self.span.end


@dataclass(frozen=True)
class Registration:
    """An entry in the original data's reference table."""

    serialized_id: SerializedId
    span: ByteSpan
    value: object


@dataclass(frozen=True)
class ReferenceUse:
    """An existing back-reference occurrence."""

    span: ByteSpan
    target_id: SerializedId
    target: object
    target_registration: Registration


@dataclass(frozen=True)
class V8Document:
    """The result of parsing serialized data once."""

    data: bytes
    header: ByteSpan
    root: ValueSpan
    values: tuple[ValueSpan, ...]
    references: tuple[ReferenceUse, ...]
    registrations: tuple[Registration, ...]

    def value_at(self, span: ByteSpan) -> ValueSpan | None:
        for value in self.values:
            if value.span == span:
                return value
        return None

    def registration_of(self, serialized_id: SerializedId) -> Registration | None:
        for registration in self.registrations:
            if registration.serialized_id == serialized_id:
                return registration
        return None


class RewriteError(V8SerializeError):
    """The input data or approval sheet is not well formed."""


class RewriteViolation:
    """One concrete way a plan would fail an audit constraint."""

    def __init__(
        self,
        message: str,
        *,
        kind: Literal["reference", "signed_span", "slot", "target"] = "slot",
        position: int | None = None,
        slot: Slot | None = None,
        form: ReplacementForm | None = None,
    ) -> None:
        self.message = message
        self.kind = kind
        self.position = position
        self.slot = slot
        self.form = form

    def __repr__(self) -> str:
        where = "" if self.position is None else f", position={self.position}"
        return f"RewriteViolation({self.message!r}, kind={self.kind!r}{where})"

    def __str__(self) -> str:
        return self.message


class RewriteNoPlanError(V8SerializeError):
    """No complete plan satisfies the sheet's signed spans and references."""

    def __init__(self, violations: Sequence[RewriteViolation]) -> None:
        # Keep only the first failure per distinct explanation; a large sheet
        # can produce the same violation at many slots.
        seen: set[tuple[str, int | None]] = set()
        unique: list[RewriteViolation] = []
        for v in violations:
            key = (v.message, v.position)
            if key in seen:
                continue
            seen.add(key)
            unique.append(v)
        self.violations = tuple(unique)
        detail = "; ".join(str(v) for v in self.violations[:3])
        if not detail:
            detail = "no complete plan"
        super().__init__(f"No complete rewrite plan: {detail}")


@dataclass(frozen=True)
class RewriteResult:
    """A successful rewrite."""

    data: bytes
    choices: tuple[ReplacementForm, ...]
    slots: tuple[Slot, ...]
    signed_spans: tuple[ByteSpan, ...]
    changed_bytes: int

    def decode(self) -> object:
        """Decode the rewritten data with the default reader."""
        from v8serialize.decode import loads

        return loads(self.data)

    def verify_signed_spans(self, original: ReadableBinaryLike) -> None:
        """Assert every signed span kept its original bytes at its position."""
        for span in self.signed_spans:
            if self.data[span.start : span.end] != bytes(
                original[span.start : span.end]
            ):
                raise AssertionError(f"signed span {span!r} changed")


class _TraceLog(SerializedObjectLog):
    def __init__(self, frames: list[_Frame]) -> None:
        super().__init__()
        self._frames = frames
        self.registrations: list[tuple[SerializedId, object, int]] = []

    def record_reference(self, obj: object) -> SerializedId:
        sid = super().record_reference(obj)
        frame = self._frames[-1] if self._frames else None
        position = frame.start if frame is not None else 0
        if frame is not None:
            frame.serialized_id = sid
        self.registrations.append((sid, obj, position))
        return sid


@dataclass
class _Frame:
    tag: SerializationTag
    start: int
    end: int = -1
    value: object = None
    serialized_id: SerializedId | None = None
    children: list[_Frame] = field(default_factory=list)
    depth: int = 0
    index: tuple[int, ...] = ()

    def add(self, child: _Frame) -> None:
        child.depth = self.depth + 1
        child.index = (*self.index, len(self.children))
        self.children.append(child)


class _TraceStep:
    def __init__(self) -> None:
        self.frames: list[_Frame] = []
        self.roots: list[_Frame] = []

    def __call__(
        self, tag: SerializationTag, /, ctx: DecodeContext, next: Any
    ) -> object:
        start = ctx.stream.pos - 1
        frame = _Frame(tag=tag, start=start)
        if self.frames:
            self.frames[-1].add(frame)
        self.frames.append(frame)
        try:
            value = next(tag)
        finally:
            frame.end = ctx.stream.pos
            frame.value = value  # type: ignore[possibly-undefined]
            self.frames.pop()
        if not self.frames:
            self.roots.append(frame)
        return value


class _TracedStream(ReadableTagStream):
    pass


def _header_length(data: bytes) -> int:
    if data[0] != SerializationTag.kVersion:
        raise RewriteError("serialized data does not start with a kVersion tag")
    _, pos = _read_varint(data, 1)
    return pos


def parse_document(data: ReadableBinaryLike) -> V8Document:
    """Parse serialized data once into value, registration and reference spans."""
    raw = bytes(data)
    if not raw:
        raise RewriteError("serialized data is empty")
    trace = _TraceStep()
    stream = _TracedStream(raw)
    trace_log = _TraceLog(trace.frames)
    stream.objects = trace_log
    ctx = DefaultDecodeContext(stream=stream, decode_steps=[trace, TagReader()])

    stream.read_header()
    header = ByteSpan(0, stream.pos)
    ctx.decode_object()
    if not stream.eof:
        raise RewriteError(
            f"{len(raw) - stream.pos} trailing bytes after the first value"
        )
    if len(trace.roots) != 1:
        raise AssertionError("expected exactly one root value")

    values: list[ValueSpan] = []

    def collect(frame: _Frame) -> None:
        values.append(
            ValueSpan(
                span=ByteSpan(frame.start, frame.end),
                tag=frame.tag,
                value=frame.value,
                serialized_id=frame.serialized_id,
                depth=frame.depth,
                index=frame.index,
            )
        )
        for child in frame.children:
            collect(child)

    collect(trace.roots[0])

    registrations: list[Registration] = []
    for sid, obj, position in trace_log.registrations:
        span = next(
            (v.span for v in values if v.serialized_id == sid),
            ByteSpan(position, position),
        )
        registrations.append(Registration(serialized_id=sid, span=span, value=obj))

    registry = {reg.serialized_id: reg for reg in registrations}
    references: list[ReferenceUse] = []
    for value in values:
        if value.tag is not SerializationTag.kObjectReference:
            continue
        target_id = SerializedId(_read_varint(raw, value.start + 1)[0])
        registration = registry.get(target_id)
        if registration is None:
            raise RewriteError(
                f"back-reference at {value.span!r} targets unregistered id "
                f"{int(target_id)}"
            )
        references.append(
            ReferenceUse(
                span=value.span,
                target_id=target_id,
                target=registration.value,
                target_registration=registration,
            )
        )

    return V8Document(
        data=raw,
        header=header,
        root=values[0],
        values=tuple(values),
        references=tuple(references),
        registrations=tuple(registrations),
    )


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    slot: Slot
    form: ReplacementForm
    data: bytes
    removed_registrations: int
    added_registrations: int
    references: tuple[int, ...]
    changed: int

    @property
    def delta(self) -> int:
        return self.added_registrations - self.removed_registrations


def _changed_bytes(original: bytes, replacement: bytes) -> int:
    """Count byte positions that differ after a minimal prefix/suffix splice."""
    if original == replacement:
        return 0
    prefix = 0
    limit = min(len(original), len(replacement))
    while prefix < limit and original[prefix] == replacement[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < limit - prefix
        and original[len(original) - 1 - suffix]
        == replacement[len(replacement) - 1 - suffix]
    ):
        suffix += 1
    return max(
        len(original) - prefix - suffix,
        len(replacement) - prefix - suffix,
    )


class _SeedLog(SerializedObjectLog):
    def __init__(self, existing: int) -> None:
        super().__init__()
        self._existing = existing
        self._object_by_serialized_id = [None] * existing  # type: ignore[list-item]

    @property
    def added(self) -> int:
        return len(self) - self._existing


class _ScanStream(ReadableTagStream):
    def __init__(self, data: bytes, existing: int) -> None:
        super().__init__(data)
        self.objects = _SeedLog(existing)
        self.found: list[tuple[int, int]] = []

    def read_object_reference(
        self, *, tag: bool = False
    ) -> tuple[SerializedId, object]:
        start = self.pos - 1 if tag else self.pos
        sid, obj = super().read_object_reference(tag=tag)
        self.found.append((start, int(sid)))
        return sid, obj


def _scan_stream(data: bytes, existing: int = 0) -> _ScanStream:
    stream = _ScanStream(data, existing)
    ctx = DefaultDecodeContext(stream=stream, decode_steps=[TagReader()])
    ctx.decode_object()
    if not stream.eof:
        raise RewriteError("replacement contains trailing bytes")
    return stream


def _scan_snippet_references(data: bytes, existing: int) -> list[int]:
    return [sid for _, sid in _scan_stream(data, existing).found]


def _fresh_value(form: Fresh) -> object:
    """Convert an approval form into the JavaScript value it stands for."""
    if isinstance(form, FreshObject) and isinstance(form.value, Mapping):
        return JSObject(form.value)
    if isinstance(form, FreshArray) and isinstance(form.value, Mapping):
        return JSArray(form.value)
    if isinstance(form, FreshArray) and not isinstance(form.value, JSArray):
        return JSArray(form.value)
    return form.value


def _build_candidate(doc: V8Document, slot: Slot, form: ReplacementForm) -> _Candidate:
    original = bytes(doc.data[slot.span.start : slot.span.end])
    removed = sum(
        1
        for reg in doc.registrations
        if slot.span.start <= reg.span.start < slot.span.end
    )

    if isinstance(form, KeepOriginal):
        return _Candidate(slot, form, original, 0, 0, (), 0)

    if isinstance(form, BackReference):
        target = doc.registration_of(form.target_id)
        if target is None:
            raise RewriteError(
                f"approved back-reference in {slot!r} targets unregistered id "
                f"{int(form.target_id)}"
            )
        if target.span.start >= slot.span.start:
            raise RewriteError(
                f"approved back-reference in {slot!r} targets id "
                f"{int(form.target_id)} which is not registered before the "
                f"slot ({target.span!r}); a forward reference cannot be read"
            )
        data = bytes([SerializationTag.kObjectReference]) + encode_varint(
            int(form.target_id)
        )
        return _Candidate(
            slot,
            form,
            data,
            removed,
            0,
            (int(form.target_id),),
            _changed_bytes(original, data),
        )

    if isinstance(form, Fresh):
        value = _fresh_value(form)
        seed = SerializedObjectLog()
        for reg in doc.registrations:
            seed.record_reference(reg.value)
        ctx = DefaultEncodeContext(
            encode_steps=[serialize_object_references, TagWriter()]
        )
        ctx.stream.objects = seed
        ctx.encode_object(value)
        data = bytes(ctx.stream.data)
        added = len(seed) - len(doc.registrations)
        refs = _scan_snippet_references(data, len(doc.registrations))
        for sid in refs:
            if sid >= len(doc.registrations):
                raise RewriteError(
                    f"{form!r} contains a reference to a newly-created object; "
                    "such fresh cycles are not supported"
                )
        return _Candidate(
            slot,
            form,
            data,
            removed,
            added,
            tuple(refs),
            _changed_bytes(original, data),
        )

    raise TypeError(f"unknown replacement form: {form!r}")


@dataclass(frozen=True)
class _Constraint:
    boundary: int
    """Number of slots before the constrained position."""
    delta: int
    kind: Literal["registrations", "length"]
    reason: str
    position: int | None = None


@dataclass(frozen=True)
class _State:
    registrations_delta: int
    length_delta: int
    changed: int
    choices: tuple[int, ...]


class _Planner:
    def __init__(self, doc: V8Document, sheet: ApprovalSheet) -> None:
        self.doc = doc
        self.sheet = sheet
        self.slots = tuple(sorted(sheet.slots, key=lambda s: s.span.start))
        self.violations: list[RewriteViolation] = []
        self.candidates: tuple[tuple[_Candidate | None, ...], ...] = tuple(
            tuple(self._safe_candidate(slot, form) for form in slot.forms)
            for slot in self.slots
        )
        self._orig_regs_before = tuple(
            sum(1 for reg in doc.registrations if reg.span.start < slot.span.start)
            for slot in self.slots
        )
        self._removed_in = tuple(
            sum(
                1
                for reg in doc.registrations
                if slot.span.start <= reg.span.start < slot.span.end
            )
            for slot in self.slots
        )
        self._scan_cache: dict[bytes, list[tuple[int, int]]] = {}
        self._required_keep: set[int] = set()
        self._constraints = self._build_constraints()

    # -- constraints --------------------------------------------------------

    def _safe_candidate(self, slot: Slot, form: ReplacementForm) -> _Candidate | None:
        try:
            return _build_candidate(self.doc, slot, form)
        except RewriteError as e:
            self.violations.append(
                RewriteViolation(
                    str(e),
                    kind="target" if isinstance(form, BackReference) else "slot",
                    position=slot.span.start,
                    slot=slot,
                    form=form,
                )
            )
            return None

    def _slot_index_containing(self, span: ByteSpan) -> int | None:
        for i, slot in enumerate(self.slots):
            if slot.span.start <= span.start < slot.span.end:
                return i
        return None

    def _is_keep_slot(self, slot_index: int) -> bool:
        return any(
            c is not None and isinstance(c.form, KeepOriginal)
            for c in self.candidates[slot_index]
        )

    def _build_constraints(self) -> tuple[_Constraint, ...]:
        constraints: list[_Constraint] = []
        # Existing references that survive unchanged.
        for ref in self.doc.references:
            slot_index = self._slot_index_containing(ref.span)
            if slot_index is not None and not self._is_keep_slot(slot_index):
                continue
            constraints.extend(self._reference_constraints(ref.target_id, ref.span))
        # References introduced by approved forms.
        for i, (slot, candidates) in enumerate(
            zip(self.slots, self.candidates, strict=True)
        ):
            for cand in candidates:
                if cand is None:
                    continue
                for sid in cand.references:
                    target = self.doc.registration_of(SerializedId(sid))
                    if target is None:
                        self.violations.append(
                            RewriteViolation(
                                f"{cand.form!r} in {slot!r} references "
                                f"unregistered id {sid}",
                                kind="reference",
                                position=slot.span.start,
                                slot=slot,
                                form=cand.form,
                            )
                        )
                        continue
                    constraints.extend(
                        self._reference_constraints(
                            SerializedId(sid), slot.span, slot_index=i
                        )
                    )
        # Signed spans keep their absolute start.
        for signed in self.sheet.signed_spans:
            boundary = sum(1 for s in self.slots if s.span.start < signed.start)
            constraints.append(
                _Constraint(
                    boundary,
                    0,
                    "length",
                    f"signed span {signed!r} must not move or change",
                    position=signed.start,
                )
            )
            for i, slot in enumerate(self.slots):
                if slot.span.overlaps(signed):
                    for cand in self.candidates[i]:
                        if cand is None:
                            continue
                        if cand.data == bytes(
                            self.doc.data[slot.span.start : slot.span.end]
                        ):
                            continue
                        # Only allowed if the replacement preserves every byte
                        # of the signed span at the same offset.
                        overlap_start = (
                            max(signed.start, slot.span.start) - slot.span.start
                        )
                        overlap_end = min(signed.end, slot.span.end) - slot.span.start
                        replacement_overlap = cand.data[overlap_start:overlap_end]
                        original_overlap = self.doc.data[
                            max(signed.start, slot.span.start) : min(
                                signed.end, slot.span.end
                            )
                        ]
                        if replacement_overlap != original_overlap:
                            self.violations.append(
                                RewriteViolation(
                                    f"{cand.form!r} in {slot!r} changes signed "
                                    f"span {signed!r}",
                                    kind="signed_span",
                                    position=signed.start,
                                    slot=slot,
                                    form=cand.form,
                                )
                            )
        return tuple(constraints)

    def _reference_constraints(
        self,
        target_id: SerializedId,
        use_span: ByteSpan,
        *,
        slot_index: int | None = None,
    ) -> list[_Constraint]:
        target = self.doc.registration_of(target_id)
        if target is None:
            return []
        target_slot = self._slot_index_containing(target.span)
        constraints: list[_Constraint] = []
        if target_slot is not None and not self._is_keep_slot(target_slot):
            # The slot can still choose KeepOriginal; force that choice because
            # a surviving reference pins this registration.
            self._required_keep.add(target_slot)
        boundary = sum(1 for s in self.slots if s.span.start < target.span.start)
        constraints.append(
            _Constraint(
                boundary,
                0,
                "registrations",
                f"reference to id {int(target_id)} at {use_span!r} must keep that id",
                position=use_span.start,
            )
        )
        return constraints

    # -- search -------------------------------------------------------------

    def plan(self) -> RewriteResult:
        slots = self.slots
        if self.violations:
            raise RewriteNoPlanError(self.violations)
        if not slots:
            return self._result((), change=0)

        by_boundary: dict[int, list[_Constraint]] = {}
        for c in self._constraints:
            by_boundary.setdefault(c.boundary, []).append(c)

        def violations_at(boundary: int, state: _State) -> list[RewriteViolation]:
            out: list[RewriteViolation] = []
            for c in by_boundary.get(boundary, ()):
                actual = (
                    state.registrations_delta
                    if c.kind == "registrations"
                    else state.length_delta
                )
                if actual != c.delta:
                    out.append(
                        RewriteViolation(
                            f"{c.reason} requires {c.kind} delta {c.delta} at "
                            f"boundary {boundary}, got {actual}",
                            kind=(
                                "reference"
                                if c.kind == "registrations"
                                else "signed_span"
                            ),
                            position=c.position,
                        )
                    )
            return out

        start_state = _State(0, 0, 0, ())
        bad = violations_at(0, start_state)
        if bad:
            raise RewriteNoPlanError(bad)

        states: dict[tuple[int, int], _State] = {(0, 0): start_state}
        for i, slot in enumerate(slots):
            next_states: dict[tuple[int, int], _State] = {}
            for state in states.values():
                for form_index, cand in enumerate(self.candidates[i]):
                    if cand is None:
                        continue
                    if i in self._required_keep and not isinstance(
                        cand.form, KeepOriginal
                    ):
                        self.violations.append(
                            RewriteViolation(
                                f"{slot!r} must keep its original value because "
                                "a surviving back-reference targets it",
                                kind="reference",
                                position=slot.span.start,
                                slot=slot,
                                form=cand.form,
                            )
                        )
                        continue
                    new_state = _State(
                        registrations_delta=state.registrations_delta + cand.delta,
                        length_delta=(
                            state.length_delta + len(cand.data) - slot.span.length
                        ),
                        changed=state.changed + cand.changed,
                        choices=state.choices + (form_index,),
                    )
                    bad = violations_at(i + 1, new_state)
                    if bad:
                        self.violations.extend(bad)
                        continue
                    key = (new_state.registrations_delta, new_state.length_delta)
                    current = next_states.get(key)
                    if current is None or self._better(new_state, current):
                        next_states[key] = new_state
            states = next_states
            if not states:
                raise RewriteNoPlanError(
                    self.violations
                    or [
                        RewriteViolation(
                            f"no approved arrangement reaches slot {i + 1}",
                            kind="slot",
                            position=slot.span.start,
                        )
                    ]
                )

        best = min(states.values(), key=lambda s: (s.changed, s.choices))
        return self._result(best.choices, change=best.changed)

    @staticmethod
    def _better(a: _State, b: _State) -> bool:
        return (a.changed, a.choices) < (b.changed, b.choices)

    # -- result -------------------------------------------------------------

    def _result(self, choices: tuple[int, ...], change: int) -> RewriteResult:
        pieces: list[bytes] = []
        cursor = 0
        forms: list[ReplacementForm] = []
        for i, (slot, choice) in enumerate(zip(self.slots, choices, strict=True)):
            cand = self.candidates[i][choice]
            if cand is None:
                raise AssertionError("a chosen candidate cannot be invalid")
            pieces.append(self.doc.data[cursor : slot.span.start])
            pieces.append(cand.data)
            cursor = slot.span.end
            forms.append(cand.form)
        pieces.append(self.doc.data[cursor:])
        output = b"".join(pieces)

        result = RewriteResult(
            data=output,
            choices=tuple(forms),
            slots=self.slots,
            signed_spans=self.sheet.signed_spans,
            changed_bytes=change,
        )
        try:
            self._verify(result, choices)
        except RewriteNoPlanError:
            raise
        except V8SerializeError as e:
            raise RewriteNoPlanError(
                [
                    RewriteViolation(
                        f"rewritten data is not readable: {e}",
                        kind="reference",
                        position=getattr(e, "position", None),
                    )
                ]
            ) from e
        return result

    def _verify(self, result: RewriteResult, choices: tuple[int, ...]) -> None:
        from v8serialize.decode import loads

        try:
            loads(result.data)
        except V8SerializeError as e:
            raise RewriteNoPlanError(
                [
                    RewriteViolation(
                        f"rewritten data is not readable: {e}",
                        kind="reference",
                        position=getattr(e, "position", None),
                    )
                ]
            ) from e

        # Signed spans must be byte-identical at their original absolute position.
        for signed in self.sheet.signed_spans:
            if (
                result.data[signed.start : signed.end]
                != self.doc.data[signed.start : signed.end]
            ):
                raise RewriteNoPlanError(
                    [
                        RewriteViolation(
                            f"signed span {signed!r} changed",
                            kind="signed_span",
                            position=signed.start,
                        )
                    ]
                )

        # Simulate the output reference table exactly, then resolve every
        # reference in the result to an original object.
        table = self._output_table(choices)
        for use_start, target_id in self._output_reference_records(choices):
            target_reg = self.doc.registration_of(SerializedId(target_id))
            if target_reg is None:
                raise RewriteNoPlanError(
                    [
                        RewriteViolation(
                            f"reference at output offset {use_start} targets "
                            f"unknown id {target_id}",
                            kind="reference",
                            position=use_start,
                        )
                    ]
                )
            if target_id >= len(table):
                raise RewriteNoPlanError(
                    [
                        RewriteViolation(
                            f"reference at output offset {use_start} is out of range",
                            kind="reference",
                            position=use_start,
                        )
                    ]
                )
            entry = table[target_id]
            if isinstance(entry, _FreshObject):
                # The old object was replaced by a new one. This reference now
                # names the wrong object; an id-preserving replacement (such as
                # KeepOriginal or a replacement with zero delta at a later
                # registration) must be chosen instead.
                raise RewriteNoPlanError(
                    [
                        RewriteViolation(
                            f"reference at output offset {use_start} resolves to a "
                            "freshly-created object, not its original target",
                            kind="reference",
                            position=use_start,
                        )
                    ]
                )
            if entry is not target_reg.value:
                raise RewriteNoPlanError(
                    [
                        RewriteViolation(
                            f"reference at output offset {use_start} resolves to a "
                            "different object",
                            kind="reference",
                            position=use_start,
                        )
                    ]
                )

    def _output_reference_records(
        self, choices: tuple[int, ...]
    ) -> list[tuple[int, int]]:
        """Return (output_position, raw target id) for references in output."""
        records: list[tuple[int, int]] = []
        shift = 0
        for i, (slot, choice) in enumerate(zip(self.slots, choices, strict=True)):
            cand = self.candidates[i][choice]
            if cand is None:
                raise AssertionError("a chosen candidate cannot be invalid")
            if isinstance(cand.form, KeepOriginal):
                for ref in self.doc.references:
                    if slot.span.start <= ref.span.start < slot.span.end:
                        records.append((ref.span.start + shift, int(ref.target_id)))
            elif isinstance(cand.form, BackReference):
                records.append((slot.span.start + shift, int(cand.form.target_id)))
            else:
                for data_pos, target_id in self._snippet_references(cand.data):
                    records.append((slot.span.start + shift + data_pos, target_id))
            shift += len(cand.data) - slot.span.length
        for ref in self.doc.references:
            if self._slot_index_containing(ref.span) is None:
                shift_at = sum(
                    len(self.candidates[i][choices[i]].data)  # type: ignore[union-attr]
                    - slot.span.length
                    for i, slot in enumerate(self.slots)
                    if slot.span.start < ref.span.start
                )
                records.append((ref.span.start + shift_at, int(ref.target_id)))
        return records

    def _snippet_references(self, data: bytes) -> list[tuple[int, int]]:
        try:
            return self._scan_cache[data]
        except KeyError:
            pass
        records = _trace_snippet_references(data)
        self._scan_cache[data] = records
        return records

    def _output_table(self, choices: tuple[int, ...]) -> list[object]:
        """Predict each output reference id's object identity.

        The output order is the original definition order, with each slot's
        replacement registrations inserted where that slot starts. Surviving
        original registrations keep their value, shifted by the prefix deltas.
        """
        table: list[object] = []
        groups: list[tuple[int, object]] = []
        for i, slot in enumerate(self.slots):
            cand = self.candidates[i][choices[i]]
            if cand is None:
                raise AssertionError("a chosen candidate cannot be invalid")
            groups.append((slot.span.start, ("slot", i, cand)))
        for reg in self.doc.registrations:
            groups.append((reg.span.start, ("reg", reg)))  # type: ignore[arg-type]
        groups.sort(key=lambda item: item[0])

        emitted_slots: set[int] = set()
        removed: set[int] = {
            i
            for i, slot in enumerate(self.slots)
            if not isinstance(self.candidates[i][choices[i]].form, KeepOriginal)
        }

        def in_removed(reg: Registration) -> bool:
            return any(
                self.slots[i].span.start <= reg.span.start < self.slots[i].span.end
                for i in removed
            )

        for _position, item in groups:
            if item[0] == "slot":
                _, i, cand = item
                if i in emitted_slots:
                    continue
                emitted_slots.add(i)
                if isinstance(cand.form, Fresh):
                    table.extend(
                        _FreshObject(i, n) for n in range(cand.added_registrations)
                    )
                elif isinstance(cand.form, KeepOriginal):
                    # The original registrations in this slot are emitted in
                    # their own group entries below; nothing to add here.
                    pass
                continue
            reg = item[1]
            if in_removed(reg):
                continue
            table.append(reg.value)
        return table


@dataclass(frozen=True)
class _FreshObject:
    slot_index: int
    index: int


def _trace_snippet_references(data: bytes) -> list[tuple[int, int]]:
    return _scan_stream(data).found


def find_value(doc: V8Document, path: Sequence[int | str]) -> ValueSpan:
    """Find a decoded value by a path of array indexes / object keys."""
    current = doc.root
    for key in path:
        if isinstance(key, int) and isinstance(current.value, JSArray):
            current = _child_by_index(doc, current, key)
        elif isinstance(current.value, JSObject):
            current = _child_by_key(doc, current, key)
        else:
            raise KeyError(f"value at {current.span!r} has no child {key!r}")
    return current


def _child_by_index(doc: V8Document, parent: ValueSpan, index: int) -> ValueSpan:
    # Dense array children follow the begin tag directly (properties follow
    # elements, so index order matches source order for dense arrays).
    for child in doc.values:
        if child.depth == parent.depth + 1 and child.index[:1] == (index,):
            return child
    raise KeyError(f"index {index} not found under {parent.span!r}")


def _child_by_key(doc: V8Document, parent: ValueSpan, key: str) -> ValueSpan:
    for child in doc.values:
        if (
            child.depth == parent.depth + 1
            and child.tag in _KEY_TAGS
            and getattr(child.value, "value", child.value) == key
        ):
            return child
    raise KeyError(f"key {key!r} not found under {parent.span!r}")


_KEY_TAGS = {
    SerializationTag.kUtf8String,
    SerializationTag.kOneByteString,
    SerializationTag.kTwoByteString,
}


def plan_rewrite(data: ReadableBinaryLike, sheet: ApprovalSheet) -> RewriteResult:
    """Choose the minimum-change rewrite for serialized data."""
    return _Planner(parse_document(data), sheet).plan()


def rewrite(data: ReadableBinaryLike, sheet: ApprovalSheet) -> RewriteResult:
    """Rewrite V8-serialized data according to an approval sheet."""
    return plan_rewrite(data, sheet)
