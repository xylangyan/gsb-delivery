"""Single-pass, byte-budgeted sharing of a nested DAP sequence.

A DAP sequence is read *once*. Each parent package carries a nested child
sequence whose bytes may be consumed a single time. Two acceptance views read
that one pass and take the two different results they need, each with its own
parent condition, child condition, projected fields and post-selection slice.

The design keeps two promises:

* A parent condition may depend on fields that are *not* projected into the
  result, and on the child events themselves (for example "this package is
  acceptable only if an event ``b`` occurs in its nested stream").
* Only fields the caller explicitly allows and the live source-byte budget
  permit may be retained. Re-decidable bits and the original physical indices
  are always cheap to keep; unauthorised payload bytes are cleared as soon as
  they have been read and must never be spilled to a temporary file.

The machinery is deliberately local and side-effect free: it wraps an ordinary
iterable in :class:`~pydap.handlers.lib.IterData`-compatible records so the
behaviour can be replayed against an in-memory equivalent of an ``IterData``
source.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydap.handlers.lib import IterData
from pydap.model import BaseType, DatasetType, SequenceType

__all__ = [
    "BudgetExceeded",
    "HeldRecord",
    "ParentSpec",
    "RetainedField",
    "StreamLedger",
    "ViewSpec",
    "byte_size",
    "build_nested_template",
    "make_streaming_source",
    "run_review",
]

CHILD_KEY = "child"


class BudgetExceeded(RuntimeError):
    """Raised when the live source-byte budget cannot be honoured.

    The exception carries the original event evidence explaining why the
    offending packages could not be published before the capacity was reached,
    even though both readers were looking at the very same source bytes but
    required the held package at a different next slice position.
    """

    def __init__(self, message, held, evidence):
        super().__init__(message)
        self.held = list(held)
        self.evidence = list(evidence)


def byte_size(value):
    """Best-effort live byte cost of a retained value.

    Numpy scalars/arrays report their item/byte count; strings and bytes are
    measured directly; everything else falls back to a small constant so a
    budget is still enforced for opaque objects rather than ignored.
    """
    if value is None:
        return 0
    if hasattr(value, "nbytes"):
        return int(value.nbytes)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (list, tuple)):
        return sum(byte_size(item) for item in value)
    return 8


@dataclass(frozen=True)
class RetainedField:
    """A field the caller authorises for temporary retention.

    ``path`` addresses a parent column by name or a nested child column as
    ``"child.column"``. ``max_len`` bounds the retained payload in the same
    units as :func:`byte_size`; payload beyond it is never retained.
    """

    path: str
    max_len: int = 1 << 30

    @property
    def parts(self):
        return tuple(self.path.split("."))


@dataclass
class ViewSpec:
    """One acceptance view over the shared single pass.

    Conditions are plain predicates over a *fully populated* parent record
    (all parent fields plus the list of nested child rows), so views may test
    unprojected parent fields and child events alike.

    ``fields`` are the only payload columns copied into the result, given as
    dotted paths (plain names for parent columns, ``"child.col"`` for nested
    columns). ``slice_`` is applied to the qualifying parent packages in their
    own post-condition order; ``child_slice`` is applied, after the child
    condition, to the child events in their physical order.
    """

    name: str
    parent_predicate: object
    child_predicate: object = None
    fields: tuple = ()
    slice_: slice = field(default_factory=lambda: slice(None))
    child_slice: slice = field(default_factory=lambda: slice(None))
    require_child: bool = False

    def qualifies_parent(self, record):
        return bool(self.parent_predicate(record))

    def qualifies_child(self, child_row):
        if self.child_predicate is None:
            return True
        return bool(self.child_predicate(child_row))

    @property
    def parent_fields(self):
        return tuple(name for name in self.fields if "." not in name)

    @property
    def child_fields(self):
        return tuple(name.split(".", 1)[1] for name in self.fields if "." in name)


@dataclass
class ParentSpec:
    """Structural description of the nested source.

    ``parent_columns`` and ``child_columns`` name the physical columns in
    arrival order; the nested child sequence is expected in the last slot of
    every parent row.
    """

    name: str
    parent_columns: tuple
    child_columns: tuple
    retained: tuple = ()
    byte_budget: int = 1 << 40

    def __post_init__(self):
        self.retained = tuple(self.retained)
        self.parent_columns = tuple(self.parent_columns)
        self.child_columns = tuple(self.child_columns)


@dataclass
class HeldRecord:
    """A parent package held in the staging area.

    Only the *authorised* projected values are retained as payload. The
    original physical indices are always kept (they cost no source bytes to
    remember) alongside the re-decidable conditions.
    """

    parent_index: int
    child: list
    full_parent: dict
    projected: dict
    retained_bytes: int
    view_states: dict


def build_nested_template(spec):
    """Build the ``SequenceType`` template matching a nested source stream.

    The outer sequence holds one ``BaseType`` per parent column plus a nested
    ``SequenceType`` for the child events, mirroring the ``nested_object``
    fixture used to exercise :class:`~pydap.handlers.lib.IterData`.
    """
    dataset = DatasetType(spec.name)
    sequence = dataset[spec.name] = SequenceType(spec.name)
    for column in spec.parent_columns:
        sequence[column] = BaseType(column)
    nested = sequence[CHILD_KEY] = SequenceType(CHILD_KEY)
    for column in spec.child_columns:
        nested[column] = BaseType(column)
    return sequence


def make_streaming_source(rows, spec):
    """Wrap raw nested rows in an :class:`IterData` equivalent local source.

    Each row is ``(*parent_values, [child_rows])`` with child rows in physical
    order. The returned object is lazy and single-shot: iterating it consumes
    the underlying iterable and a second iteration yields nothing.
    """
    template = build_nested_template(spec)
    return IterData(iter(rows), template)


class StreamLedger:
    """Coordinate the single pass, the staging area and the byte budget.

    The ledger never spills to disk. Payload retention is limited to the
    fields named in the :class:`ParentSpec` and to the live ``byte_budget``;
    original physical indices and predicate outcomes are retained regardless
    because they are not source payload.
    """

    def __init__(self, spec, views):
        self.spec = spec
        self.views = list(views)
        self._retained = {ret.parts: ret for ret in spec.retained}
        self._retained_parent = {
            parts[0] for parts in self._retained if len(parts) == 1
        }
        self._retained_child = {
            parts[-1] for parts in self._retained if len(parts) > 1
        }
        self._held = {}
        self._live_bytes = 0
        self._consumed = False
        self.global_event_counter = 0

    # -- retention ---------------------------------------------------------

    def _retain_value(self, parts, value):
        rule = self._retained.get(parts)
        if rule is None or value is None:
            return None, 0
        cost = byte_size(value)
        if cost > rule.max_len:
            return None, 0
        return value, cost

    def _build_projection(self, parent_map, child_rows):
        projected = {}
        total = 0
        for parts in self._retained:
            if len(parts) == 1:
                value, cost = self._retain_value(parts, parent_map.get(parts[0]))
                if value is not None:
                    projected[parts[0]] = value
                    total += cost
            else:
                column = parts[-1]
                kept = []
                for child_row in child_rows:
                    value, cost = self._retain_value(parts, child_row.get(column))
                    if value is not None:
                        kept.append(value)
                        total += cost
                if kept:
                    projected.setdefault(CHILD_KEY, {})[column] = kept
        # A field staged once is one byte even when both views share it.
        return projected, total

    # -- the single pass ---------------------------------------------------

    def ingest(self, stream):
        """Consume the source once, fanning each package out to every view."""
        if self._consumed:
            raise RuntimeError("the nested source stream can only be consumed once")
        self._consumed = True

        for parent_index, raw_row in enumerate(stream):
            row = tuple(raw_row)
            child_rows = []
            for event in row[-1]:
                child_row = dict(zip(self.spec.child_columns, event))
                child_row["_global_event"] = self.global_event_counter
                self.global_event_counter += 1
                child_rows.append(child_row)
            parent_map = dict(zip(self.spec.parent_columns, row[:-1]))
            full_record = dict(parent_map)
            full_record[CHILD_KEY] = child_rows

            projected, retained_bytes = self._build_projection(parent_map, child_rows)
            held = HeldRecord(
                parent_index=parent_index,
                child=child_rows,
                full_parent=full_record,
                projected=projected,
                retained_bytes=retained_bytes,
                view_states={},
            )
            # Predicates run against the fully populated record, so unprojected
            # parent fields and child events may still decide qualification...
            for view in self.views:
                self._evaluate_view(view, held)
            # ...then every payload byte the caller did not authorise is cleared
            # before the package enters staging. Nothing is spilled to disk.
            self._prune(held)
            self._admit(held)

        return self.results()

    def _prune(self, held):
        held.full_parent = {
            key: value
            for key, value in held.full_parent.items()
            if key == CHILD_KEY or key in self._retained_parent
        }
        for child_row in held.child:
            for key in [key for key in child_row if not key.startswith("_")]:
                if key not in self._retained_child:
                    del child_row[key]

    def _admit(self, held):
        if self._live_bytes + held.retained_bytes > self.spec.byte_budget:
            self._raise_budget(held)
        self._held[held.parent_index] = held
        self._live_bytes += held.retained_bytes

    def _raise_budget(self, incoming):
        held = sorted(self._held.values(), key=lambda item: item.parent_index)
        evidence = []
        for held_record in held:
            waiting = {}
            for view in self.views:
                state = held_record.view_states.get(view.name, {})
                waiting[view.name] = {
                    "matches": state.get("matches", False),
                    "match_order": state.get("match_order"),
                    "awaited_slice_position": self._awaited_position(view, held_record),
                }
            for event_index, child_row in enumerate(held_record.child):
                evidence.append(
                    {
                        "parent_index": held_record.parent_index,
                        "event_index": event_index,
                        "global_event": child_row["_global_event"],
                        "waiting": waiting,
                        "row": {
                            key: value
                            for key, value in child_row.items()
                            if not key.startswith("_")
                        },
                    }
                )
        raise BudgetExceeded(
            "live source-byte budget of {0} exceeded; {1} bytes already held and "
            "the next package needs {2}".format(
                self.spec.byte_budget, self._live_bytes, incoming.retained_bytes
            ),
            held,
            evidence,
        )

    def _awaited_position(self, view, held_record):
        """Slice position at which a view still needs this package, if any."""
        state = held_record.view_states.get(view.name)
        if state is None or not state.get("matches"):
            return None
        ordered = [
            candidate.parent_index
            for candidate in sorted(
                self._held.values(), key=lambda item: item.parent_index
            )
            if candidate.view_states[view.name]["matches"]
        ]
        if held_record.parent_index not in ordered:
            return None
        position = ordered.index(held_record.parent_index)
        selected = list(range(*view.slice_.indices(len(ordered))))
        return position if position in selected else None

    # -- per-view, single consumption of the child stream ------------------

    def _evaluate_view(self, view, held):
        state = {
            "matches": False,
            "match_order": None,
            "child_matches": [],
            "first_child": None,
            "child_seen": 0,
            "released": False,
            "release_slice_position": None,
        }
        held.view_states[view.name] = state

        if not view.qualifies_parent(held.full_parent):
            return
        state["matches"] = True
        state["match_order"] = sum(
            1
            for candidate in self._held.values()
            if candidate is not held
            and candidate.view_states[view.name]["matches"]
        )

        # The child sequence is read in physical order, exactly once, and each
        # view applies its own child condition to that single read.
        for child_index, child_row in enumerate(held.child):
            state["child_seen"] += 1
            if state["first_child"] is None:
                state["first_child"] = (child_index, child_row)
            if view.qualifies_child(child_row):
                state["child_matches"].append((child_index, child_row))

        if view.require_child and not state["child_matches"]:
            # An empty nested sequence leaves the parent in staging, but a view
            # that demands an existing child drops it under its own condition.
            state["matches"] = False

    # -- release, confirmed by each side using real sequence positions ------

    def release(self, view_name):
        """Publish one view's results and release its claim on held bytes.

        A byte is shared only while both views still need it; each side
        confirms release independently using its own post-selection slice
        position. A held record is reclaimed once every view has released it.
        """
        view = self._find_view(view_name)
        selected, selected_indices = self._select(view)

        lines = [
            self._line_item(
                view, held, held.view_states[view.name], slice_position
            )
            for slice_position, held in enumerate(selected)
        ]
        for held in selected:
            state = held.view_states[view.name]
            state["released"] = True
            state["release_slice_position"] = lines[
                selected_indices.index(held.parent_index)
            ]["slice_position"]

        # The view no longer needs any staged package, selected or not.
        for held in self._held.values():
            held.view_states[view.name]["released"] = True
        self._reclaim_orphans()
        return lines

    def _select(self, view):
        ordered = [
            held
            for held in sorted(self._held.values(), key=lambda item: item.parent_index)
            if held.view_states[view.name]["matches"]
        ]
        chosen = ordered[view.slice_]
        if not isinstance(chosen, list):
            chosen = [chosen]
        return chosen, [held.parent_index for held in chosen]

    def _line_item(self, view, held, state, slice_position):
        chosen_children = state["child_matches"][view.child_slice]
        if not isinstance(chosen_children, list):
            chosen_children = [chosen_children]
        child_lines = [
            {
                "parent_index": held.parent_index,
                "child_index": child_index,
                "global_event": child_row["_global_event"],
                "slice_position": slice_position,
                "content": self._project_child(view, child_row),
            }
            for child_index, child_row in chosen_children
        ]
        return {
            "view": view.name,
            "parent_index": held.parent_index,
            "match_order": state["match_order"],
            "slice_position": slice_position,
            "fields": self._project_parent(view, held),
            "child": child_lines,
            "empty_child_sequence": state["child_seen"] == 0,
        }

    def _project_parent(self, view, held):
        return {
            name: held.full_parent[name]
            for name in view.parent_fields
            if name in held.full_parent
        }

    def _project_child(self, view, child_row):
        if not view.child_fields:
            return {
                key: value
                for key, value in child_row.items()
                if not key.startswith("_")
            }
        # A field that was not authorised for retention has been pruned, so it
        # cannot be projected and is silently omitted rather than raising.
        return {
            name: child_row[name] for name in view.child_fields if name in child_row
        }

    def _reclaim_orphans(self):
        for parent_index in [
            index
            for index, held in self._held.items()
            if all(held.view_states[view.name]["released"] for view in self.views)
        ]:
            self._live_bytes -= self._held[parent_index].retained_bytes
            del self._held[parent_index]

    def results(self):
        """Return matched package indices per view without releasing bytes."""
        return {
            view.name: [
                held.parent_index
                for held in sorted(
                    self._held.values(), key=lambda item: item.parent_index
                )
                if held.view_states[view.name]["matches"]
            ]
            for view in self.views
        }

    def _find_view(self, view_name):
        for view in self.views:
            if view.name == view_name:
                return view
        raise KeyError("unknown view {0!r}".format(view_name))

    @property
    def live_bytes(self):
        return self._live_bytes


def run_review(rows, spec, views):
    """Build the local source, ingest once and return the ready ledger.

    Each caller then :meth:`~StreamLedger.release`-es its own view
    independently; the underlying source is consumed only by this one pass.
    """
    source = make_streaming_source(rows, spec)
    ledger = StreamLedger(spec, views)
    ledger.ingest(source)
    return ledger
