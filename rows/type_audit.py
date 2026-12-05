# coding: utf-8

# Copyright 2014-2025 Álvaro Justen <https://github.com/turicas/>
#    This program is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
#    Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
#    any later version.
#    This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
#    warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public License for more
#    details.
#    You should have received a copy of the GNU Lesser General Public License along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

"""Audit why each column type is detected differently by the two ``TypeDetector`` exits.

``rows.fields.TypeDetector`` feeds the same table through two exits:

- ``process_row`` consumes one row at a time and tests every value against each candidate type.
- ``feed`` consumes the whole table in fixed-size batches and keeps only the distinct (``==``)
  non-null values of each batch before testing them.

Because ``feed`` collapses equal values inside a batch, the exits can keep different candidate
types: ``True`` (``bool``) and ``1`` (``int``) compare equal, so which one survives a batch depends
on which appears first. This module replays both exits over the *real* source rows and records, for
every candidate type of every column, the first source row (row exit) or batch representative
(batch exit) that eliminates it.

Only real Python ``None``, ``bool``, ``int`` and ``str`` values and the frozen
``BoolField``/``IntegerField``/``TextField`` types are handled; anything else raises ``TypeError``.

Large, repetitive tables are described as runs (a value + a repetition count + the physical shard
ids), so the first real elimination point is found without reading or materializing every repeated
row. Transport shards and feed batch boundaries are independent: batch membership is recomputed from
the global source row number and the archive's ``batch_size``.
"""

from __future__ import unicode_literals

from collections import OrderedDict, namedtuple

from rows.compat import ORDERED_DICT, TEXT_TYPE
from rows.fields import (
    BoolField,
    IntegerField,
    TextField,
    cached_type_deserialize,
    is_null,
    make_header,
    _deserialization_error,
)

SUPPORTED_FIELD_TYPES = (BoolField, IntegerField, TextField)
SUPPORTED_VALUE_TYPES = (type(None), bool, int, TEXT_TYPE)
ROW_EXIT = "row"
BATCH_EXIT = "batch"

Elimination = namedtuple("Elimination", ["exit", "row_number", "batch_number", "value", "rejected_by"])
TypeEvidence = namedtuple("TypeEvidence", ["field_type", "survives", "first_elimination", "first_kept"])
ColumnAudit = namedtuple("ColumnAudit", ["field_name", "possible_types", "row_selected", "batch_selected", "evidence"])
SourceRow = namedtuple("SourceRow", ["row_number", "shards", "value"])
ShardTemplate = namedtuple("ShardTemplate", ["value", "count", "shards"])
Run = namedtuple("Run", ["value", "count", "shards"])


def ensure_supported(value):
    """Return ``value`` when it is a real supported Python value, raise ``TypeError`` otherwise."""

    if not isinstance(value, SUPPORTED_VALUE_TYPES):
        raise TypeError(
            "Unsupported value {} ({}): only None, bool, int and {} are handled".format(
                repr(value), type(value).__name__, TEXT_TYPE.__name__
            )
        )
    return value


def ensure_supported_field_type(field_type):
    """Return ``field_type`` when it is one of the frozen supported field classes."""

    if field_type not in SUPPORTED_FIELD_TYPES:
        raise TypeError(
            "Unsupported field type {}: only BoolField, IntegerField and TextField are handled".format(
                getattr(field_type, "__name__", repr(field_type))
            )
        )
    return field_type


def normalize_field_types(field_types):
    """Resolve the candidate type priority order, defaulting to the supported frozen order."""

    if field_types is None:
        return list(SUPPORTED_FIELD_TYPES)
    field_types = list(field_types)
    for field_type in field_types:
        ensure_supported_field_type(field_type)
    return field_types


def expand_shards(shards):
    """Expand :class:`ShardTemplate`/``(template, count)`` shards into ordered :class:`SourceRow` objects.

    Every repeated row is emitted with its global source row number and the physical shard ids it
    came from, so an audit can point back at the real location even for highly repetitive columns.
    """

    result = []
    row_number = 0
    for shard_number, shard in enumerate(shards):
        if isinstance(shard, ShardTemplate):
            value, count, shard_ids = shard.value, shard.count, shard.shards
        else:
            value, count = shard
            shard_ids = (shard_number,)
        ensure_supported(value)
        for _ in range(int(count)):
            result.append(SourceRow(row_number=row_number, shards=tuple(shard_ids), value=value))
            row_number += 1
    return result


def runs_from_values(values, shards=None):
    """Collapse a column's values into adjacent runs keyed by exact ``(type, value)`` identity.

    Equal-but-differently-typed neighbours (``True`` then ``1``) stay in separate runs because the
    row exit must still test both real source rows. ``shards`` overrides the run description when
    the column is supplied as :class:`ShardTemplate` objects instead of materialized values.
    """

    if shards is not None:
        runs = []
        for shard_number, shard in enumerate(shards):
            if isinstance(shard, ShardTemplate):
                value, count, shard_ids = shard.value, shard.count, shard.shards
            else:
                value, count = shard
                shard_ids = (shard_number,)
            ensure_supported(value)
            runs.append(Run(value=value, count=int(count), shards=tuple(shard_ids)))
        return runs

    runs = []
    for row_number, value in enumerate(values):
        ensure_supported(value)
        if runs and type(runs[-1].value) is type(value) and runs[-1].value == value:
            previous = runs[-1]
            runs[-1] = Run(value=previous.value, count=previous.count + 1, shards=previous.shards + (row_number,))
        else:
            runs.append(Run(value=value, count=1, shards=(row_number,)))
    return runs


def _first_non_null_row(runs):
    offset = 0
    for run in runs:
        if not is_null(run.value):
            return offset
        offset += run.count
    return None


def audit_row_exit(runs, field_types):
    """Replay ``TypeDetector.process_row`` over runs, recording each type's first kept/rejecting row."""

    candidates = list(field_types)
    eliminations = {}
    kept = {}
    row_number = 0
    for run in runs:
        for field_type in list(candidates):
            if cached_type_deserialize(field_type, run.value, true_behavior=False) is _deserialization_error:
                eliminations[field_type] = Elimination(
                    exit=ROW_EXIT,
                    row_number=row_number,
                    batch_number=None,
                    value=run.value,
                    rejected_by=run.value,
                )
                candidates.remove(field_type)
            elif field_type not in kept:
                kept[field_type] = Elimination(
                    exit=ROW_EXIT,
                    row_number=row_number,
                    batch_number=None,
                    value=run.value,
                    rejected_by=run.value,
                )
        row_number += run.count
    return candidates, eliminations, kept


def audit_batch_exit(runs, field_types, batch_size):
    """Replay ``TypeDetector.feed`` over runs, recording each type's first rejecting batch row.

    Runs are mapped onto feed batches arithmetically; inside a batch the distinct values are kept
    with equality semantics (mirroring ``_unique_list_values``), so ``True`` hides a later ``1`` in
    the same batch and the surviving representative is the first real source row of that value.

    A value can only eliminate a candidate once. Each run is therefore visited O(1): it registers
    its representative in the first batch it touches and, when it spans several batches, jumps over
    the fully homogeneous interior batches straight to its final boundary batch (carrying the value
    as that batch's representative). Cost is independent of repetition count and ``batch_size``.
    """

    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")

    candidates = list(field_types)
    eliminations = {}
    kept = {}
    position = 0
    current_batch = None
    representatives = OrderedDict()

    def test_representative(source_row, batch_number):
        for field_type in list(candidates):
            if (
                cached_type_deserialize(field_type, source_row.value, true_behavior=False)
                is _deserialization_error
            ):
                eliminations[field_type] = Elimination(
                    exit=BATCH_EXIT,
                    row_number=source_row.row_number,
                    batch_number=batch_number,
                    value=source_row.value,
                    rejected_by=source_row.value,
                )
                candidates.remove(field_type)
            elif field_type not in kept:
                kept[field_type] = Elimination(
                    exit=BATCH_EXIT,
                    row_number=source_row.row_number,
                    batch_number=batch_number,
                    value=source_row.value,
                    rejected_by=source_row.value,
                )

    for run in runs:
        start = position
        end = position + run.count
        if is_null(run.value):
            position = end  # Nulls add no representative; the next run resets on a batch change.
            continue

        batch_number = start // batch_size
        if batch_number != current_batch:
            current_batch = batch_number
            representatives = OrderedDict()

        tested = False
        if run.value not in representatives:
            # First occurrence of this (equal) value in the batch: it is a real representative.
            representative = SourceRow(row_number=start, shards=run.shards, value=run.value)
            representatives[run.value] = representative
            test_representative(representative, batch_number)
            tested = True

        last_batch = (end - 1) // batch_size
        if last_batch > current_batch:
            # The run crosses a batch boundary. At the next batch it occupies the first rows, so its
            # value is guaranteed to be that batch's first representative (no earlier run reaches it).
            boundary = (current_batch + 1) * batch_size
            current_batch += 1
            representative = SourceRow(row_number=boundary, shards=run.shards, value=run.value)
            representatives = OrderedDict([(run.value, representative)])
            if not tested:  # Was hidden by an equal value in the previous batch: test it now.
                test_representative(representative, current_batch)
            if last_batch > current_batch:
                # Remaining batches are homogeneous for this value; carry it to the run's last batch.
                current_batch = last_batch
                representatives = OrderedDict(
                    [(run.value, SourceRow(row_number=last_batch * batch_size, shards=run.shards, value=run.value))]
                )
        position = end
    return candidates, eliminations, kept


def _select(field_types, survivors, is_empty, fallback_type):
    if is_empty:
        return fallback_type
    for field_type in field_types:
        if field_type in survivors:
            return field_type
    return fallback_type


def _empty_audit(field_name, field_types, fallback_type):
    evidence = OrderedDict()
    for candidate in field_types:
        evidence[candidate] = OrderedDict(
            [
                (ROW_EXIT, TypeEvidence(candidate, True, None, None)),
                (BATCH_EXIT, TypeEvidence(candidate, True, None, None)),
            ]
        )
    return ColumnAudit(
        field_name=field_name,
        possible_types=list(field_types),
        row_selected=fallback_type,
        batch_selected=fallback_type,
        evidence=evidence,
    )


def audit_column(values, field_name, field_types=None, batch_size=512, fallback_type=TextField, shards=None):
    """Audit one column (a sequence of real values or :class:`ShardTemplate` shards).

    An all-null column still runs both exits so the evidence mirrors them exactly: the row exit
    tests each null (every candidate stays alive at that row) while the batch exit filters nulls out
    and tests nothing. Selection still follows the original fallback rule for empty columns.
    """

    field_types = normalize_field_types(field_types)
    ensure_supported_field_type(fallback_type)
    runs = runs_from_values(values, shards=shards)
    is_empty = not runs or _first_non_null_row(runs) is None

    row_survivors, row_eliminations, row_kept = audit_row_exit(runs, field_types)
    batch_survivors, batch_eliminations, batch_kept = audit_batch_exit(runs, field_types, batch_size)

    evidence = OrderedDict()
    for candidate in field_types:
        evidence[candidate] = OrderedDict(
            [
                (
                    ROW_EXIT,
                    TypeEvidence(
                        candidate,
                        candidate in row_survivors,
                        row_eliminations.get(candidate),
                        row_kept.get(candidate),
                    ),
                ),
                (
                    BATCH_EXIT,
                    TypeEvidence(
                        candidate,
                        candidate in batch_survivors,
                        batch_eliminations.get(candidate),
                        batch_kept.get(candidate),
                    ),
                ),
            ]
        )

    return ColumnAudit(
        field_name=field_name,
        possible_types=list(field_types),
        row_selected=_select(field_types, row_survivors, is_empty, fallback_type),
        batch_selected=_select(field_types, batch_survivors, is_empty, fallback_type),
        evidence=evidence,
    )


def audit_independent_shards(shards, field_name, field_types=None, batch_size=512, fallback_type=TextField):
    """Feed each physical shard through its own batch exit and merge the surviving types.

    This reproduces the legacy per-shard ingestion: each shard is a separate :class:`ShardTemplate`
    whose rows are batched independently (batch index restarts at zero per shard), then the surviving
    candidate types of every shard are intersected, in priority order. It deliberately differs from a
    single :func:`audit_column` feed over the merged column, whose batch boundaries cut across shards.

    The returned :class:`ColumnAudit` keeps the uniform two-exit shape: its batch exit is the
    per-shard merge while its row exit is the ordinary row-by-row audit of the merged source rows.
    """

    field_types = normalize_field_types(field_types)
    ensure_supported_field_type(fallback_type)

    merged_runs = runs_from_values([], shards=shards)
    is_empty = _first_non_null_row(merged_runs) is None
    row_survivors, row_eliminations, row_kept = audit_row_exit(merged_runs, field_types)

    merged_survivors = list(field_types)
    merged_eliminations = {}
    merged_kept = {}
    for shard in shards:
        shard_runs = runs_from_values([], shards=[shard])
        survivors, eliminations, kept = audit_batch_exit(shard_runs, field_types, batch_size)
        merged_survivors = [field_type for field_type in merged_survivors if field_type in survivors]
        for field_type, elimination in eliminations.items():
            merged_eliminations.setdefault(field_type, elimination)
        for field_type, kept_point in kept.items():
            merged_kept.setdefault(field_type, kept_point)

    evidence = OrderedDict()
    for candidate in field_types:
        evidence[candidate] = OrderedDict(
            [
                (
                    ROW_EXIT,
                    TypeEvidence(
                        candidate,
                        candidate in row_survivors,
                        row_eliminations.get(candidate),
                        row_kept.get(candidate),
                    ),
                ),
                (
                    BATCH_EXIT,
                    TypeEvidence(
                        candidate,
                        candidate in merged_survivors,
                        merged_eliminations.get(candidate),
                        merged_kept.get(candidate),
                    ),
                ),
            ]
        )

    return ColumnAudit(
        field_name=field_name,
        possible_types=list(field_types),
        row_selected=_select(field_types, row_survivors, is_empty, fallback_type),
        batch_selected=_select(field_types, merged_survivors, is_empty, fallback_type),
        evidence=evidence,
    )


def compare_type_detection(
    field_names,
    data,
    field_types=None,
    batch_size=512,
    fallback_type=TextField,
    shards=None,
):
    """Compare the native row-by-row and batch type-detection exits over the same real rows.

    ``data`` is an iterable of source rows (list/tuple rows, or single values for one column).
    ``shards`` optionally describes a single repetitive column as :class:`ShardTemplate` objects and
    must expand to the same row count as ``data``. Returns an :class:`OrderedDict` mapping each
    field name to its :class:`ColumnAudit`.
    """

    field_types = normalize_field_types(field_types)
    ensure_supported_field_type(fallback_type)
    materialized = [list(row) if isinstance(row, (list, tuple)) else [row] for row in data]
    header = make_header(list(field_names))

    if not materialized:
        return ORDERED_DICT([(name, _empty_audit(name, field_types, fallback_type)) for name in header])

    if len(header) < len(materialized[0]):
        header = make_header(list(field_names) + list(range(len(field_names), len(materialized[0]))))
    width = len(header)

    if shards is not None:
        expanded = expand_shards(shards)
        if len(expanded) != len(materialized):
            raise ValueError(
                "shards expand to {} rows but data has {}".format(len(expanded), len(materialized))
            )
        if width != 1:
            raise ValueError("shards describe a single column but {} columns were given".format(width))

    audits = OrderedDict()
    for field_index, field_name in enumerate(header):
        if shards is not None:
            column_shards = shards
            column_values = [source_row.value for source_row in expanded]
        else:
            column_shards = None
            column_values = [row[field_index] if len(row) > field_index else None for row in materialized]
        audits[field_name] = audit_column(
            column_values,
            field_name,
            field_types=field_types,
            batch_size=batch_size,
            fallback_type=fallback_type,
            shards=column_shards,
        )
    return audits


def differing_columns(audits):
    """Yield the :class:`ColumnAudit` entries where the two exits select different types."""

    for audit in audits.values():
        if audit.row_selected is not audit.batch_selected:
            yield audit


def first_elimination_point(audit, field_type, exit=BATCH_EXIT):
    """Return the first :class:`Elimination` of ``field_type`` on an exit, or ``None`` if it survives."""

    ensure_supported_field_type(field_type)
    type_evidence = audit.evidence.get(field_type)
    if type_evidence is None:
        return None
    return type_evidence[exit].first_elimination


def first_kept_point(audit, field_type, exit=BATCH_EXIT):
    """Return the first row/batch representative that kept ``field_type`` alive, or ``None``."""

    ensure_supported_field_type(field_type)
    type_evidence = audit.evidence.get(field_type)
    if type_evidence is None:
        return None
    return type_evidence[exit].first_kept
