"""Provenance companion records for :func:`apischema.serialize`.

``tracked_serialize`` runs the very same configuration-driven serialization as
``apischema.serialize``: it builds the usual compiled serialization method
tree (through the same cached factory) and only wraps object/collection
nodes to observe output writes.  The returned :class:`TrackedDump` contains
the ordinary dictionary together with a :class:`ProvenanceRecord` which, for
every output column, reports:

* the source field or serialized method that really wrote the final value,
  located by its complete path (including list indices and flatten
  boundaries);
* the earlier candidate that wrote the same column first and was later
  superseded by another writer;
* the registered candidates that never emitted because their value was
  omitted by the effective configuration (for example a ``None`` returned by
  a serialized method under ``exclude_none=True``).

Candidate ordering and omission rules are inherited from the serialization
configuration actually passed to the call.  The serialization is executed
once: no method or field accessor is called again for tracing, so countable
serialized methods are invoked exactly as many times as by plain
``serialize``.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import wraps
from typing import Any, Iterator, Mapping, Optional, Sequence, Tuple, Union

from apischema.serialization import serialization_method_factory
from apischema.serialization.methods import (
    AnyMethod,
    BaseField,
    CheckedTupleMethod,
    CollectionCheckOnlyMethod,
    CollectionMethod,
    ComplexField,
    ConversionMethod,
    IdentityField,
    MappingCheckOnlyMethod,
    MappingMethod,
    ObjectAdditionalMethod,
    ObjectMethod,
    OptionalMethod,
    RecMethod,
    SerializationMethod,
    SerializedField,
    SimpleObjectMethod,
    TupleCheckOnlyMethod,
    TupleMethod,
    TypeCheckMethod,
    UnionMethod,
)
from apischema.settings import settings
from apischema.types import AnyType, Undefined
from apischema.utils import opt_or

__all__ = [
    "ColumnProvenance",
    "ProvenanceRecord",
    "ProvenanceTracker",
    "SourceRef",
    "TrackedDump",
    "WriteTrace",
    "parse_output_path",
    "render_output_path",
    "serialize_with_provenance",
    "tracked_serialize",
]

PathSegment = Union[str, int]
OutputPath = Tuple[PathSegment, ...]

_NO_SEGMENT = object()
_NO_VALUE = object()
_NO_OBJECT = object()

_PATH_PART_RE = re.compile(r"[^.\[\]]+|\[\d+\]")

WRITTEN = "written"
SKIPPED = "skipped"

FIELD_KIND = "field"
METHOD_KIND = "serialized_method"


def render_output_path(path: Sequence[PathSegment]) -> str:
    """Render a path such as ``("orders", 0, "stamp")`` as ``orders[0].stamp``."""
    rendered = ""
    for segment in path:
        if isinstance(segment, int):
            rendered += f"[{segment}]"
        elif rendered:
            rendered += f".{segment}"
        else:
            rendered = str(segment)
    return rendered


def parse_output_path(value: Union[str, Sequence[PathSegment]]) -> OutputPath:
    """Parse ``orders[0].stamp`` back into ``("orders", 0, "stamp")``."""
    if isinstance(value, str):
        segments: list[PathSegment] = []
        for token in _PATH_PART_RE.findall(value):
            if token.startswith("["):
                segments.append(int(token[1:-1]))
            else:
                segments.append(token)
        return tuple(segments)
    return tuple(value)


@dataclass(frozen=True)
class SourceRef:
    """Location of the source member that wrote an output column.

    ``path`` is the complete path of the owning instance from the serialized
    root (list indices included); ``member`` is the field name or the
    serialized method name on that owner.
    """

    path: OutputPath
    member: str
    kind: str
    owner: Optional[str] = None
    alias: Optional[str] = None
    via_flatten: bool = False

    @property
    def location(self) -> str:
        base = render_output_path(self.path)
        if self.kind == METHOD_KIND:
            suffix = f"{self.member}()"
        else:
            suffix = self.member
        return f"{base}.{suffix}" if base else suffix

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": list(self.path),
            "location": self.location,
            "owner": self.owner,
            "member": self.member,
            "kind": self.kind,
            "alias": self.alias,
            "via_flatten": self.via_flatten,
        }


@dataclass
class WriteTrace:
    """One registered candidate's attempt to write an output column."""

    seq: int
    output_path: OutputPath
    source: SourceRef
    status: str
    reason: Optional[str] = None
    value: Any = None
    has_value: bool = False
    order: int = 0
    replaces: Optional["WriteTrace"] = None
    superseded_by: Optional["WriteTrace"] = None

    @property
    def written(self) -> bool:
        return self.status == WRITTEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "order": self.order,
            "output_path": list(self.output_path),
            "source": self.source.to_dict(),
            "status": self.status,
            "reason": self.reason,
            "value": self.value if self.has_value else None,
            "replaces": self.replaces.source.location
            if self.replaces is not None
            else None,
            "superseded_by": (
                self.superseded_by.source.location
                if self.superseded_by is not None
                else None
            ),
        }


@dataclass
class ColumnProvenance:
    """Provenance of a single output column, in configured candidate order."""

    output_path: OutputPath
    writes: list[WriteTrace] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.writes is None:
            self.writes = []

    @property
    def key(self) -> str:
        return render_output_path(self.output_path)

    @property
    def winner(self) -> Optional[WriteTrace]:
        """The last candidate that actually wrote the column."""
        written = [write for write in self.writes if write.written]
        return written[-1] if written else None

    @property
    def final_source(self) -> Optional[SourceRef]:
        winner = self.winner
        return winner.source if winner is not None else None

    @property
    def overwritten(self) -> list[WriteTrace]:
        """Written candidates that were later replaced by another writer."""
        return [write for write in self.writes if write.written and write.superseded_by]

    @property
    def omitted(self) -> list[WriteTrace]:
        """Registered candidates that never emitted a value."""
        return [write for write in self.writes if not write.written]

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": list(self.output_path),
            "key": self.key,
            "winner": self.winner.to_dict() if self.winner is not None else None,
            "final_source": self.final_source.to_dict() if self.final_source else None,
            "writes": [write.to_dict() for write in self.writes],
            "overwritten": [write.seq for write in self.overwritten],
            "omitted": [write.seq for write in self.omitted],
        }


@dataclass
class ProvenanceRecord:
    """Companion record produced by one tracked serialization call."""

    root_type: Optional[str]
    options: Mapping[str, Any]
    columns: dict[OutputPath, ColumnProvenance]
    error: Optional[BaseException] = None

    def column(self, *segments: PathSegment) -> ColumnProvenance:
        return self.columns[tuple(segments)]

    def get_column(
        self, path: Union[str, Sequence[PathSegment]]
    ) -> Optional[ColumnProvenance]:
        return self.columns.get(parse_output_path(path))

    def __getitem__(self, key: Union[str, Sequence[PathSegment]]) -> ColumnProvenance:
        return self.columns[parse_output_path(key)]

    def get(
        self, key: Union[str, Sequence[PathSegment]], default: Any = None
    ) -> Optional[ColumnProvenance]:
        return self.columns.get(parse_output_path(key), default)

    def __contains__(self, key: Union[str, Sequence[PathSegment]]) -> bool:
        return parse_output_path(key) in self.columns

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_type": self.root_type,
            "options": dict(self.options),
            "error": repr(self.error) if self.error is not None else None,
            "columns": {
                render_output_path(path): column.to_dict()
                for path, column in self.columns.items()
            },
        }


@dataclass
class TrackedDump:
    """The serialized dictionary and its companion provenance record."""

    data: Any
    provenance: ProvenanceRecord

    @property
    def record(self) -> ProvenanceRecord:
        return self.provenance


@dataclass
class _Frame:
    source: PathSegment
    output: Any = _NO_SEGMENT
    flatten: bool = False


class _SyntheticField:
    """Minimal field-like descriptor for mapping/additional-property writes."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.alias = name


class _Candidate:
    """One field/method candidate while a single object occurrence is serialized."""

    def __init__(
        self,
        field: Any,
        owner_name: str,
        base_source: OutputPath,
        base_output: OutputPath,
        order: int,
        tracker: "ProvenanceTracker",
    ) -> None:
        self.field = field
        self.owner_name = owner_name
        self.base_source = base_source
        self.base_output = base_output
        self.order = order
        self.tracker = tracker
        self.wrote = False
        self.raw_value: Any = _NO_VALUE

    def source_ref(self) -> SourceRef:
        is_method = isinstance(self.field, SerializedField)
        alias = getattr(self.field, "alias", None)
        return SourceRef(
            path=self.base_source,
            member=self.field.name,
            kind=METHOD_KIND if is_method else FIELD_KIND,
            owner=self.owner_name,
            alias=alias if isinstance(alias, str) else None,
            via_flatten=self.tracker.via_flatten,
        )


class ProvenanceTracker:
    """Accumulates provenance for exactly one tracked serialization call.

    A fresh tracker is created for every ``tracked_serialize`` call unless one
    is supplied explicitly, so a failed run can never reuse a previous run's
    columns.
    """

    def __init__(
        self,
        *,
        root_type: Optional[str] = None,
        options: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.root_type = root_type
        self.options: dict[str, Any] = dict(options or {})
        self.columns: dict[OutputPath, ColumnProvenance] = {}
        self.error: Optional[BaseException] = None
        self.active: Optional[_Candidate] = None
        self._frames: list[_Frame] = []
        self._seq = 0

    @property
    def source_path(self) -> OutputPath:
        return tuple(frame.source for frame in self._frames)

    @property
    def output_path(self) -> OutputPath:
        return tuple(
            frame.output for frame in self._frames if frame.output is not _NO_SEGMENT
        )

    @property
    def via_flatten(self) -> bool:
        return any(frame.flatten for frame in self._frames)

    @contextmanager
    def frame(
        self,
        source: PathSegment,
        output: Any = _NO_SEGMENT,
        flatten: bool = False,
    ) -> Iterator[None]:
        self._frames.append(_Frame(source, output, flatten))
        try:
            yield
        finally:
            self._frames.pop()

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def column_for(self, path: OutputPath) -> ColumnProvenance:
        column = self.columns.get(path)
        if column is None:
            column = ColumnProvenance(output_path=path)
            self.columns[path] = column
        return column

    def record_write(
        self,
        candidate: _Candidate,
        key: str,
        value: Any,
        base_output: OutputPath,
    ) -> None:
        path = tuple(base_output) + (key,)
        column = self.column_for(path)
        event = WriteTrace(
            seq=self.next_seq(),
            output_path=path,
            source=candidate.source_ref(),
            status=WRITTEN,
            value=value,
            has_value=True,
            order=candidate.order,
        )
        previous = column.winner
        if previous is not None:
            previous.superseded_by = event
            event.replaces = previous
        column.writes.append(event)
        candidate.wrote = True

    def record_skipped(
        self,
        candidate: _Candidate,
        reason: Optional[str],
        raw_value: Any = _NO_VALUE,
    ) -> None:
        alias = getattr(candidate.field, "alias", None)
        key = alias if isinstance(alias, str) else candidate.field.name
        path = tuple(candidate.base_output) + (key,)
        column = self.column_for(path)
        event = WriteTrace(
            seq=self.next_seq(),
            output_path=path,
            source=candidate.source_ref(),
            status=SKIPPED,
            reason=reason,
            value=raw_value if raw_value is not _NO_VALUE else None,
            has_value=raw_value is not _NO_VALUE,
            order=candidate.order,
        )
        column.writes.append(event)

    def build_record(self) -> ProvenanceRecord:
        return ProvenanceRecord(
            root_type=self.root_type,
            options=dict(self.options),
            columns=dict(self.columns),
            error=self.error,
        )


class _RecordingDict(dict):
    """Output mapping that reports each write to the active candidate."""

    def __init__(self, tracker: ProvenanceTracker, base_output: OutputPath) -> None:
        super().__init__()
        self._tracker = tracker
        self._base_output = base_output

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, value)
        candidate = self._tracker.active
        if candidate is None:
            return
        field_alias = getattr(candidate.field, "alias", None)
        if field_alias is None and not isinstance(candidate.field, _SyntheticField):
            # A flatten aggregate merges its child object's mapping; the
            # child object already recorded every leaf column with its full
            # path, so the bulk ``update`` must not duplicate them.  The
            # aggregate candidate itself did emit output through the merge.
            candidate.wrote = True
            return
        self._tracker.record_write(candidate, key, value, self._base_output)

    def update(self, other: Any = (), **kwargs: Any) -> None:  # type: ignore[override]
        items = other.items() if isinstance(other, Mapping) else other
        for key, value in items:
            self[key] = value
        for key, value in kwargs.items():
            self[key] = value


class TrackedObjectMethod(SerializationMethod):
    """Object serialization with per-candidate provenance observation."""

    def __init__(self, original: ObjectMethod, tracker: ProvenanceTracker) -> None:
        self.original = original
        self.tracker = tracker
        self.fields = tuple(_adapt_field(field, tracker) for field in original.fields)

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> dict:
        tracker = self.tracker
        base_source = tracker.source_path
        base_output = tracker.output_path
        owner_name = type(obj).__name__
        sink = _RecordingDict(tracker, base_output)
        previous_active = tracker.active
        try:
            for order, field in enumerate(self.fields):
                candidate = _Candidate(
                    field, owner_name, base_source, base_output, order, tracker
                )
                tracker.active = candidate
                output_segment = (
                    field.alias if isinstance(field.alias, str) else _NO_SEGMENT
                )
                with tracker.frame(
                    field.name, output_segment, flatten=field.alias is None
                ):
                    field.update_result(obj, sink)
                if not candidate.wrote:
                    reason, raw_value = _classify_skip(field, obj, candidate)
                    tracker.record_skipped(candidate, reason, raw_value)
        finally:
            tracker.active = previous_active
        return dict(sink)


class TrackedObjectAdditionalMethod(TrackedObjectMethod):
    """Tracked object method for ``TypedDict`` with additional properties."""

    def __init__(
        self, original: ObjectAdditionalMethod, tracker: ProvenanceTracker
    ) -> None:
        super().__init__(original, tracker)
        self.additional_original = original
        self.additional_method = track_method(original.any_method, tracker)

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> dict:
        data = super().serialize(obj, path)
        original = self.additional_original
        tracker = self.tracker
        previous_active = tracker.active
        try:
            for key, value in obj.items():
                if (
                    isinstance(key, str)
                    and key not in original.field_names
                    and key not in data
                ):
                    synthetic = _SyntheticField(key)
                    candidate = _Candidate(
                        synthetic,
                        type(obj).__name__,
                        tracker.source_path,
                        tracker.output_path,
                        len(self.fields),
                        tracker,
                    )
                    tracker.active = candidate
                    with tracker.frame(key, key):
                        serialized = self.additional_method.serialize(value, key)
                    data[key] = serialized
                    tracker.record_write(
                        candidate, key, serialized, candidate.base_output
                    )
        finally:
            tracker.active = previous_active
        return data


class TrackedSimpleObjectMethod(SerializationMethod):
    """Tracking counterpart of :class:`SimpleObjectMethod` (identity fields)."""

    def __init__(
        self, original: SimpleObjectMethod, tracker: ProvenanceTracker
    ) -> None:
        self.original = original
        self.tracker = tracker

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> dict:
        tracker = self.tracker
        base_source = tracker.source_path
        base_output = tracker.output_path
        sink = _RecordingDict(tracker, base_output)
        previous_active = tracker.active
        try:
            for order, name in enumerate(self.original.fields):
                field = IdentityField(name, name)
                candidate = _Candidate(
                    field, type(obj).__name__, base_source, base_output, order, tracker
                )
                tracker.active = candidate
                with tracker.frame(name, name):
                    field.update_result(obj, sink)
        finally:
            tracker.active = previous_active
        return dict(sink)


class TrackedCollectionMethod(SerializationMethod):
    def __init__(
        self,
        original: CollectionMethod,
        tracker: ProvenanceTracker,
        value_method: SerializationMethod,
    ) -> None:
        self.original = original
        self.tracker = tracker
        self.value_method = value_method

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> list:
        result = []
        for index, element in enumerate(obj):
            with self.tracker.frame(index, index):
                result.append(self.value_method.serialize(element, index))
        return result


class TrackedCollectionCheckOnlyMethod(SerializationMethod):
    def __init__(
        self,
        original: CollectionCheckOnlyMethod,
        tracker: ProvenanceTracker,
        value_method: SerializationMethod,
    ) -> None:
        self.original = original
        self.tracker = tracker
        self.value_method = value_method

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> Any:
        for index, element in enumerate(obj):
            with self.tracker.frame(index, index):
                self.value_method.serialize(element, index)
        return obj


class TrackedTupleMethod(SerializationMethod):
    def __init__(
        self,
        original: TupleMethod,
        tracker: ProvenanceTracker,
        elt_methods: tuple[SerializationMethod, ...],
    ) -> None:
        self.original = original
        self.tracker = tracker
        self.elt_methods = elt_methods

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> list:
        result: list[Any] = [None] * len(self.elt_methods)
        for index, (element, method) in enumerate(zip(obj, self.elt_methods)):
            with self.tracker.frame(index, index):
                result[index] = method.serialize(element, index)
        return result


class TrackedTupleCheckOnlyMethod(SerializationMethod):
    def __init__(
        self,
        original: TupleCheckOnlyMethod,
        tracker: ProvenanceTracker,
        elt_methods: tuple[SerializationMethod, ...],
    ) -> None:
        self.original = original
        self.tracker = tracker
        self.elt_methods = elt_methods

    def serialize(self, obj: tuple, path: Union[int, str, None] = None) -> Any:
        for index, (element, method) in enumerate(zip(obj, self.elt_methods)):
            with self.tracker.frame(index, index):
                method.serialize(element, index)
        return obj


class TrackedRecMethod(SerializationMethod):
    def __init__(self, original: RecMethod, tracker: ProvenanceTracker) -> None:
        self.original = original
        self.tracker = tracker
        self.method: Optional[SerializationMethod] = None

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> Any:
        if self.method is None:
            self.method = track_method(self.original.lazy(), self.tracker)
        return self.method.serialize(obj, path)


class TrackedAnyMethod(SerializationMethod):
    """Tracking counterpart of :class:`AnyMethod` (runtime-type dispatch)."""

    def __init__(self, original: AnyMethod, tracker: ProvenanceTracker) -> None:
        self.original = original
        self.tracker = tracker
        self._wrapped: dict[type, SerializationMethod] = {}

    def serialize(self, obj: Any, path: Union[int, str, None] = None) -> Any:
        owner_class = type(obj)
        tracked = self._wrapped.get(owner_class)
        if tracked is None:
            tracked = track_method(self.original.factory(owner_class), self.tracker)
            self._wrapped[owner_class] = tracked
        return tracked.serialize(obj, path)


def _adapt_field(field: BaseField, tracker: ProvenanceTracker) -> BaseField:
    """Return a field copy whose child serialization tree is tracked."""
    changes: dict[str, Any] = {}
    child_method = getattr(field, "method", None)
    if isinstance(child_method, SerializationMethod):
        changes["method"] = track_method(child_method, tracker)
    if isinstance(field, SerializedField):
        original_func = field.func

        @wraps(original_func)
        def observing_func(instance: Any) -> Any:
            value = original_func(instance)
            if tracker.active is not None:
                tracker.active.raw_value = value
            return value

        changes["func"] = observing_func
    if not changes:
        return field
    return replace(field, **changes)


def _classify_skip(
    field: BaseField, obj: Any, candidate: _Candidate
) -> tuple[Optional[str], Any]:
    """Best-effort reason for a candidate that wrote nothing.

    The actual skip decision was already made by the unmodified
    ``update_result``; this only labels it for the record.  No user callable
    (e.g. ``serialization_if``) is invoked here, to keep access counts intact.
    """
    if isinstance(field, SerializedField):
        raw_value = candidate.raw_value
        if field.undefined and raw_value is Undefined:
            return "undefined", raw_value
        if field.skip_none and raw_value is None:
            return "exclude_none", raw_value
        return "omitted", raw_value
    if isinstance(field, ComplexField):
        value: Any = _NO_VALUE
        member_present = True
        if field.typed_dict:
            member_present = field.required or field.name in obj
            if member_present:
                value = obj[field.name]
        else:
            from apischema.fields import FIELDS_SET_ATTR

            fields_set: Any = getattr(obj, FIELDS_SET_ATTR, set())
            member_present = not field.exclude_unset or field.name in fields_set
            if member_present:
                value = getattr(obj, field.name)
        if not member_present:
            return "exclude_unset", _NO_VALUE
        if field.skip_if is not None:
            return "serialization_if", value
        if field.undefined and value is Undefined:
            return "undefined", value
        if field.skip_none and value is None:
            return "exclude_none", value
        if field.skip_default and value == field.default_value:
            return "exclude_defaults", value
    return "omitted", _NO_VALUE


def track_method(
    method: SerializationMethod, tracker: ProvenanceTracker
) -> SerializationMethod:
    """Wrap a compiled serialization tree so its writes are observed."""
    if isinstance(method, TrackedObjectMethod):
        return method
    if isinstance(method, ObjectAdditionalMethod):
        return TrackedObjectAdditionalMethod(method, tracker)
    if isinstance(method, ObjectMethod):
        return TrackedObjectMethod(method, tracker)
    if isinstance(method, SimpleObjectMethod):
        return TrackedSimpleObjectMethod(method, tracker)
    if isinstance(method, CollectionMethod):
        return TrackedCollectionMethod(
            method, tracker, track_method(method.value_method, tracker)
        )
    if isinstance(method, CollectionCheckOnlyMethod):
        return TrackedCollectionCheckOnlyMethod(
            method, tracker, track_method(method.value_method, tracker)
        )
    if isinstance(method, TupleMethod):
        return TrackedTupleMethod(
            method,
            tracker,
            tuple(track_method(elt, tracker) for elt in method.elt_methods),
        )
    if isinstance(method, TupleCheckOnlyMethod):
        return TrackedTupleCheckOnlyMethod(
            method,
            tracker,
            tuple(track_method(elt, tracker) for elt in method.elt_methods),
        )
    if isinstance(method, CheckedTupleMethod):
        return replace(method, method=track_method(method.method, tracker))
    if isinstance(method, OptionalMethod):
        return replace(method, value_method=track_method(method.value_method, tracker))
    if isinstance(method, TypeCheckMethod):
        return replace(method, method=track_method(method.method, tracker))
    if isinstance(method, ConversionMethod):
        return replace(method, method=track_method(method.method, tracker))
    if isinstance(method, UnionMethod):
        return replace(
            method,
            alternatives=tuple(
                replace(alternative, method=track_method(alternative.method, tracker))
                for alternative in method.alternatives
            ),
        )
    if isinstance(method, MappingMethod):
        return replace(
            method,
            key_method=track_method(method.key_method, tracker),
            value_method=track_method(method.value_method, tracker),
        )
    if isinstance(method, MappingCheckOnlyMethod):
        return replace(
            method,
            key_method=track_method(method.key_method, tracker),
            value_method=track_method(method.value_method, tracker),
        )
    if isinstance(method, RecMethod):
        return TrackedRecMethod(method, tracker)
    if isinstance(method, AnyMethod):
        return TrackedAnyMethod(method, tracker)
    return method


_CONFIG_KEYS = (
    "additional_properties",
    "check_type",
    "exclude_defaults",
    "exclude_none",
    "exclude_unset",
    "fall_back_on_any",
    "no_copy",
)


def _resolve_options(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "additional_properties": opt_or(
            kwargs.get("additional_properties"), settings.additional_properties
        ),
        "aliaser": opt_or(kwargs.get("aliaser"), settings.aliaser),
        "check_type": opt_or(
            kwargs.get("check_type"), settings.serialization.check_type
        ),
        "conversion": kwargs.get("conversion"),
        "default_conversion": opt_or(
            kwargs.get("default_conversion"),
            settings.serialization.default_conversion,
        ),
        "exclude_defaults": opt_or(
            kwargs.get("exclude_defaults"), settings.serialization.exclude_defaults
        ),
        "exclude_none": opt_or(
            kwargs.get("exclude_none"), settings.serialization.exclude_none
        ),
        "exclude_unset": opt_or(
            kwargs.get("exclude_unset"), settings.serialization.exclude_unset
        ),
        "fall_back_on_any": opt_or(
            kwargs.get("fall_back_on_any"), settings.serialization.fall_back_on_any
        ),
        "no_copy": opt_or(kwargs.get("no_copy"), settings.serialization.no_copy),
        "pass_through": opt_or(
            kwargs.get("pass_through"), settings.serialization.pass_through
        ),
    }


def _config_summary(options: Mapping[str, Any]) -> dict[str, Any]:
    summary = {key: options[key] for key in _CONFIG_KEYS}
    aliaser = options["aliaser"]
    summary["aliaser"] = getattr(aliaser, "__name__", repr(aliaser))
    return summary


def _type_label(tp: AnyType) -> Optional[str]:
    return tp.__name__ if isinstance(tp, type) else str(tp)


def tracked_serialize(
    type: AnyType = Any,  # type: ignore[assignment]
    obj: Any = _NO_OBJECT,
    *,
    tracker: Optional[ProvenanceTracker] = None,
    **options: Any,
) -> TrackedDump:
    """Serialize like :func:`apischema.serialize` and attach provenance.

    The dictionary and the companion record are produced by the same single
    serialization pass.  All keyword options are the ones accepted by
    :func:`apischema.serialize` (``exclude_none``, ``exclude_defaults``,
    ``aliaser``, ...).
    """
    if obj is _NO_OBJECT:
        type, obj = Any, type
        if options.get("fall_back_on_any") is None:
            options["fall_back_on_any"] = True
    resolved = _resolve_options(options)
    method = serialization_method_factory(**resolved)(type)
    if tracker is None:
        tracker = ProvenanceTracker(
            root_type=_type_label(type), options=_config_summary(resolved)
        )
    else:
        tracker.root_type = tracker.root_type or _type_label(type)
        tracker.options.update(_config_summary(resolved))
    tracked_root = track_method(method, tracker)
    try:
        data = tracked_root.serialize(obj)
    except Exception as error:
        tracker.error = error
        raise
    return TrackedDump(data=data, provenance=tracker.build_record())


def serialize_with_provenance(
    type: AnyType = Any,  # type: ignore[assignment]
    obj: Any = _NO_OBJECT,
    *,
    tracker: Optional[ProvenanceTracker] = None,
    **options: Any,
) -> tuple[Any, ProvenanceRecord]:
    """Return ``(serialized_dict, provenance_record)`` in one serialization."""
    dump = tracked_serialize(type, obj, tracker=tracker, **options)
    return dump.data, dump.provenance
