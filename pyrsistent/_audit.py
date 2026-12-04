"""
Audited transformations for inventory pages built from PMaps and PVectors.

This module is an additive layer on top of :py:func:`pyrsistent.transform`.
The work order is still expressed with the same path/command pairs (raw keys
or indexes, unary key predicates, binary key/value predicates, literal values,
side effect free callable commands and :py:data:`pyrsistent.discard`) and
every operation is applied to the result of the previous one. In addition the
whole batch is recorded so that a reviewer can:

* take a finished product row and find its original registration (including
  duplicate rows that carried equal content) and every operation that touched
  it in this batch, and
* take a deleted original registration number and find the slot where it used
  to live and the operation that removed it.

Only finite persistent mappings and vectors are traversed and predicates are
called read only with the key/value (or index/value) visible at that point in
the batch. The current work order never creates new rows: writing through a
selector that matches nothing is an error instead of expanding the page.
Rows whose content is unchanged keep sharing their original object.
"""

from collections.abc import Mapping

from pyrsistent._checked_types import CheckedType
from pyrsistent._field_common import field
from pyrsistent._pclass import PClass
from pyrsistent._pmap import pmap
from pyrsistent._pvector import PVector, pvector
from pyrsistent._transformations import (
    _EMPTY_SENTINEL,
    _get,
    _get_arity,
    _items,
    discard,
    transform as _native_transform,
)


# ---------------------------------------------------------------------------
# Read only result records
# ---------------------------------------------------------------------------

class Change(PClass):
    """One accepted write against a registered row.

    ``changed`` is ``False`` when the command wrote back an equal value. The
    write is still recorded together with its operation number, as required.
    ``path_text`` renders the work order path without holding the possibly
    unpicklable predicate callables.
    """
    seq = field(type=int, mandatory=True)
    origin = field(mandatory=True)
    path_text = field(type=str, mandatory=True)
    key = field(mandatory=True)
    before = field(mandatory=True)
    after = field(mandatory=True)
    changed = field(type=bool, mandatory=True)


class Deletion(PClass):
    """Evidence that one registered row was removed."""
    seq = field(type=int, mandatory=True)
    origin = field(mandatory=True)
    path_text = field(type=str, mandatory=True)
    key = field(mandatory=True)
    value = field(mandatory=True)


class OperationRecord(PClass):
    """The readable outcome of a single work order operation."""
    seq = field(type=int, mandatory=True)
    path_text = field(type=str, mandatory=True)
    command = field(mandatory=True)
    selector = field(type=str, mandatory=True)
    changes = field(mandatory=True)
    deletions = field(mandatory=True)


class RowHistory(PClass):
    """Full trace of one original registration through the batch."""
    origin = field(mandatory=True)
    initial_index = field(type=int, mandatory=True)
    status = field(type=str, mandatory=True)
    final_index = field(mandatory=True)
    changes = field(mandatory=True)
    deletion = field(mandatory=True)

    @property
    def changed_by(self):
        """Operation numbers that wrote to this row, in order."""
        return pvector(change.seq for change in self.changes)


class RevisionReport(PClass):
    """The readable revision result handed to the reviewer."""
    original = field(mandatory=True)
    revised = field(mandatory=True)
    row_key = field(mandatory=True)
    rows_path = field(mandatory=True)
    operations = field(mandatory=True)
    rows = field(mandatory=True)
    deleted_rows = field(mandatory=True)
    by_origin = field(mandatory=True)
    by_final_index = field(mandatory=True)
    by_initial_index = field(mandatory=True)

    def row(self, origin):
        """Return the history of one original registration number."""
        return self.by_origin[origin]

    def row_at(self, index):
        """Return the history of the row currently at ``index``."""
        return self.by_final_index[index]

    def rows_from(self, initial_index):
        """Return all histories registered at one original index.

        Duplicate content at the same index produces one history per
        registration.
        """
        return self.by_initial_index[initial_index]

    def deletion_of(self, origin):
        """Return the deletion evidence for an origin, or ``None``."""
        return self.by_origin[origin].deletion

    def operation(self, seq):
        """Return the record of operation number ``seq`` (one based)."""
        return self.operations[seq - 1]

    def describe(self):
        """Render a human readable summary of the whole revision."""
        lines = [
            "Revision of {0} registered row(s) at {1}:".format(
                len(self.by_origin), _format_path(self.rows_path)
            )
        ]
        for operation in self.operations:
            lines.append(
                "  Operation {0}: path={1} selector={2} command={3}".format(
                    operation.seq,
                    operation.path_text,
                    operation.selector,
                    _describe_command(operation.command),
                )
            )
            for change in operation.changes:
                verdict = "changed" if change.changed else "unchanged"
                lines.append(
                    "    write origin={0} at {1} ({2})".format(
                        change.origin, change.key, verdict
                    )
                )
            for deletion in operation.deletions:
                lines.append(
                    "    delete origin={0} at {1}".format(
                        deletion.origin, deletion.key
                    )
                )
        lines.append("  Current rows:")
        for history in self.rows:
            lines.append(
                "    index {0}: origin={1} initial_index={2} changed_by={3}".format(
                    history.final_index,
                    history.origin,
                    history.initial_index,
                    list(history.changed_by),
                )
            )
        for history in self.deleted_rows:
            lines.append(
                "    deleted: origin={0} initial_index={1} by operation {2}".format(
                    history.origin,
                    history.initial_index,
                    history.deletion.seq,
                )
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_map(structure):
    return isinstance(structure, Mapping)


def _is_vector(structure):
    return isinstance(structure, PVector)


def _check_container(structure):
    if not (_is_map(structure) or _is_vector(structure)):
        raise TypeError(
            "audited transformations only support PMap and PVector containers, "
            "freeze plain dicts and lists first"
        )


def _selector_kind(key_spec, container):
    if callable(key_spec):
        arity = _get_arity(key_spec)
        if arity not in (1, 2):
            raise ValueError(
                "callable in transform path must take 1 or 2 arguments"
            )
        return "key predicate" if arity == 1 else "key/value predicate"
    return "index" if _is_vector(container) else "key"


def _select(container, key_spec):
    if callable(key_spec):
        arity = _get_arity(key_spec)
        if arity == 1:
            return [(key, value) for key, value in _items(container)
                    if key_spec(key)]
        if arity == 2:
            return [(key, value) for key, value in _items(container)
                    if key_spec(key, value)]
        raise ValueError(
            "callable in transform path must take 1 or 2 arguments"
        )
    return [(key_spec, _get(container, key_spec, _EMPTY_SENTINEL))]


def _apply_command(value, subpath, command):
    if not subpath:
        return command(value) if callable(command) else command
    return _native_transform(value, [tuple(subpath), command])


def _format_path(path):
    if not path:
        return "/"
    rendered = []
    for part in path:
        if callable(part):
            try:
                arity = _get_arity(part)
            except (TypeError, ValueError):
                arity = None
            rendered.append(
                "<predicate(key)>" if arity == 1
                else "<predicate(key, value)>" if arity == 2
                else repr(part)
            )
        else:
            rendered.append(repr(part))
    return "/" + "/".join(rendered)


def _describe_command(command):
    if command is discard:
        return "discard"
    if callable(command):
        return getattr(command, "__name__", repr(command))
    return repr(command)


def _rebuild_map(original, items):
    if isinstance(original, CheckedType):
        return type(original)(dict(items))
    return pmap(items)


def _rebuild_vector(original, elements):
    if isinstance(original, CheckedType):
        return type(original)(elements)
    return pvector(elements)


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class _AuditEngine(object):
    def __init__(self, original, row_key):
        _check_container(original)
        self._original = original
        self._row_key = row_key
        self._operations = []
        self._deletion_by_origin = {}
        self._changes_by_origin = {}
        self._slots_dirty = False
        self._static_dirty = False

        if _is_map(original):
            if row_key not in original:
                raise KeyError(
                    "row container {0!r} is missing from the original page".format(row_key)
                )
            self._rows_path = (row_key,)
            rows = original[row_key]
            self._static = original.discard(row_key)
        else:
            self._rows_path = ()
            rows = original
            self._static = None

        _check_container(rows)
        self._original_rows = rows
        self._rows_are_maps = _is_map(rows)
        self._initial_index = {}
        if self._rows_are_maps:
            # The original registration number is the original row key.
            self._slots = {}
            for index, (key, row) in enumerate(rows.items()):
                self._initial_index[key] = index
                self._slots[key] = (key, row)
            self._next_origin = 0
        else:
            # The original registration number is the original index. Equal
            # rows at different indexes keep distinct registrations.
            self._slots = []
            for index, row in enumerate(rows):
                self._initial_index[index] = index
                self._slots.append((index, row))
            self._next_origin = len(rows)

    def _snapshot(self):
        if not self._slots_dirty and not self._static_dirty:
            # Keep sharing the original page so work orders that only record
            # no-op writes never make unrelated copies.
            return self._original
        if not self._rows_path:
            return _rebuild_vector(
                self._original, (row for _, row in self._slots)
            )
        if self._static_dirty:
            static = self._static
        else:
            static = self._original.discard(self._row_key)
        if self._slots_dirty:
            if self._rows_are_maps:
                rows = _rebuild_map(
                    self._original_rows,
                    ((key, pair[1]) for key, pair in self._slots.items()),
                )
            else:
                rows = _rebuild_vector(
                    self._original_rows,
                    (row for _, row in self._slots),
                )
        else:
            rows = self._original[self._row_key]
        return static.set(self._row_key, rows)

    # -- operation entry -----------------------------------------------------

    def apply(self, seq, path, command):
        path = tuple(path)
        if not path:
            raise ValueError(
                "audited transformations must target the row container or a "
                "field below it, empty paths are not supported"
            )
        if self._rows_path and path == self._rows_path:
            raise ValueError(
                "the row container {0!r} cannot be replaced or discarded, "
                "address its rows or their fields instead".format(self._row_key)
            )

        changes = []
        deletions = []

        if self._targets_rows(path):
            snapshot = self._snapshot()
            rows = snapshot[self._row_key] if self._rows_path else snapshot
            selector_spec = path[len(self._rows_path)]
            selector = _selector_kind(selector_spec, rows)
            self._apply_row_operation(
                seq, path, command, selector_spec, rows, changes, deletions
            )
        else:
            snapshot = self._snapshot()
            selector = self._generic_selector(snapshot, path)
            result = _native_transform(snapshot, [path, command])
            self._sync_rows(snapshot, result)
            if self._rows_path and result is not snapshot:
                self._static = result.discard(self._row_key)
                self._static_dirty = True
            snapshot = result

        self._operations.append(OperationRecord(
            seq=seq,
            path_text=_format_path(path),
            command=command,
            selector=selector,
            changes=pvector(changes),
            deletions=pvector(deletions),
        ))
        return self._snapshot()

    def _targets_rows(self, path):
        if len(path) <= len(self._rows_path):
            return False
        return path[:len(self._rows_path)] == self._rows_path

    def _generic_selector(self, snapshot, path):
        container = snapshot
        for part in path[:-1]:
            _check_container(container)
            container = _get(container, part, _EMPTY_SENTINEL)
            if container is _EMPTY_SENTINEL:
                # Native transform would expand this branch; the readable
                # record can only report the selector shape, not its slot.
                return "key predicate" if callable(path[-1]) else "key"
        _check_container(container)
        return _selector_kind(path[-1], container)

    # -- row level operations ------------------------------------------------

    def _apply_row_operation(self, seq, path, command, selector_spec,
                             rows, changes, deletions):
        subpath = path[len(self._rows_path) + 1:]
        matches = _select(rows, selector_spec)

        if not subpath and command is discard:
            self._discard_rows(seq, path, matches, deletions)
            return

        for key, row in matches:
            if row is _EMPTY_SENTINEL:
                raise TypeError(
                    "no row at {0!r}, audited transformations never create "
                    "new rows".format(key)
                )
            origin = self._slots[key][0]
            new_row = _apply_command(row, subpath, command)
            change = Change(
                seq=seq,
                origin=origin,
                path_text=_format_path(path),
                key=key,
                before=row,
                after=new_row,
                changed=new_row != row,
            )
            changes.append(change)
            self._changes_by_origin.setdefault(origin, []).append(change)
            if new_row != row:
                self._slots[key] = (origin, new_row)
                self._slots_dirty = True

    def _discard_rows(self, seq, path, matches, deletions):
        existing = [(key, row) for key, row in matches
                    if row is not _EMPTY_SENTINEL]
        if not existing:
            return
        self._slots_dirty = True
        if self._rows_are_maps:
            for key, row in existing:
                origin = self._slots[key][0]
                deletion = Deletion(
                    seq=seq, origin=origin, path_text=_format_path(path),
                    key=key, value=row
                )
                deletions.append(deletion)
                self._deletion_by_origin[origin] = deletion
                del self._slots[key]
            return

        # Reverse deletion keeps vector indexes valid, mirroring transform().
        for index, row in reversed(existing):
            origin = self._slots[index][0]
            deletion = Deletion(
                seq=seq, origin=origin, path_text=_format_path(path),
                key=index, value=row
            )
            deletions.append(deletion)
            self._deletion_by_origin[origin] = deletion
            del self._slots[index]

    # -- bookkeeping for operations outside the rows -------------------------

    def _sync_rows(self, old_snapshot, new_snapshot):
        old_rows = old_snapshot[self._row_key] if self._rows_path else old_snapshot
        new_rows = new_snapshot[self._row_key] if self._rows_path else new_snapshot
        if new_rows is old_rows:
            return

        _check_container(new_rows)
        identity_to_origin = {}
        for origin, row in self._slots:
            identity_to_origin.setdefault(id(row), []).append(origin)
        if self._rows_are_maps:
            synced = {}
            for key, row in new_rows.items():
                candidates = identity_to_origin.get(id(row))
                origin = candidates.pop(0) if candidates else self._fresh_origin()
                if origin not in self._initial_index:
                    self._initial_index[origin] = len(synced)
                synced[key] = (origin, row)
        else:
            synced = []
            for index, row in enumerate(new_rows):
                candidates = identity_to_origin.get(id(row))
                origin = candidates.pop(0) if candidates else self._fresh_origin()
                if origin not in self._initial_index:
                    self._initial_index[origin] = index
                synced.append((origin, row))
        self._slots = synced

    def _fresh_origin(self):
        origin = self._next_origin
        self._next_origin += 1
        return origin

    # -- final report --------------------------------------------------------

    def report(self):
        revised = self._snapshot()
        by_origin = {}
        by_final_index = {}
        by_initial_index = {}
        current_histories = []

        if self._rows_are_maps:
            current = (
                (final_index, pair[0])
                for final_index, pair in enumerate(self._slots.values())
            )
        else:
            current = (
                (final_index, origin)
                for final_index, (origin, _row) in enumerate(self._slots)
            )

        for final_index, origin in current:
            history = RowHistory(
                origin=origin,
                initial_index=self._initial_index[origin],
                status="current",
                final_index=final_index,
                changes=pvector(self._changes_by_origin.get(origin, [])),
                deletion=None,
            )
            current_histories.append(history)
            by_origin[origin] = history
            by_final_index[final_index] = history
            by_initial_index.setdefault(history.initial_index, []).append(history)

        deleted_histories = []
        for origin, deletion in self._deletion_by_origin.items():
            history = RowHistory(
                origin=origin,
                initial_index=self._initial_index[origin],
                status="deleted",
                final_index=None,
                changes=pvector(self._changes_by_origin.get(origin, [])),
                deletion=deletion,
            )
            deleted_histories.append(history)
            by_origin[origin] = history
            by_initial_index.setdefault(history.initial_index, []).append(history)

        return RevisionReport(
            original=self._original,
            revised=revised,
            row_key=self._row_key,
            rows_path=tuple(self._rows_path),
            operations=pvector(self._operations),
            rows=pvector(current_histories),
            deleted_rows=pvector(
                sorted(
                    deleted_histories,
                    key=lambda item: (item.deletion.seq, item.initial_index),
                )
            ),
            by_origin=pmap(by_origin),
            by_final_index=pmap(by_final_index),
            by_initial_index=pmap(
                (key, pvector(value))
                for key, value in by_initial_index.items()
            ),
        )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def audit_transform(original, operations, row_key="rows"):
    """Apply a work order and return a readable :class:`RevisionReport`.

    ``operations`` is an iterable of ``(path, command)`` pairs applied from
    top to bottom, exactly like the flat pairs handed to
    :py:meth:`PMap.transform`. Paths may contain raw keys/indexes or fixed
    predicates taking one argument (key/index) or two arguments (key/value).
    Commands are literal values, side effect free callables or
    :py:data:`pyrsistent.discard`.

    ``row_key`` names the rows container when ``original`` is a page mapping.
    When ``original`` is itself the rows vector it is ignored.
    """
    engine = _AuditEngine(original, row_key)
    for seq, (path, command) in enumerate(operations, start=1):
        engine.apply(seq, path, command)
    return engine.report()
