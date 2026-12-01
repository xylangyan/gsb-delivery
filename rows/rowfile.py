# coding: utf-8

# Copyright 2014-2025 Álvaro Justen <https://github.com/turicas/rows/>
#    This program is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
#    Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
#    any later version.
#    This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
#    warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public License for
#    more details.
#    You should have received a copy of the GNU Lesser General Public License along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

"""Import and re-attribute procurement-style tables with two-row headers.

The procurement system has a class of tables whose header spans two rows: the first row names the
material category and the second row names the measure (quantity, weight, ...). Two fields may look
the same after this combination, and old samples merge the category cell across columns. This module
imports such tables with `rows`, keeps the provenance of every cell (explicitly filled, empty
string, not filled or filled by a default value) and re-attributes fields when the header changes:

- `combine_header_rows` expands merged header cells (reading from the previous column) or keeps the
  real names written on the header, then builds unique field names;
- `map_field`/`map_fields` tell whether a known field can be directly attributed to the new
  structure, needs the rename correspondence given by the input, or has no single legal mapping;
- `unify_field_types` never promotes a quantity like `15` and a ratio like `15%` sitting on the
  same column into one shared float field - it raises `TypeConflictError` instead;
- `RowFile` exports the two target tables (necessary columns to the database as SQL, a plain CSV
  for the shift team) preserving the missing/empty-string/default distinction, and both outputs can
  be re-read by the original exporters;
- `AmbiguityReport` records the actual header, the original row and the applied default behavior
  when no common field interpretation exists, listing the remaining legal mappings;
- `SignedContentCache` avoids re-reading already-signed content when only a small header patch is
  supplied.
"""

from __future__ import unicode_literals

import hashlib
from collections import namedtuple

from rows.compat import ORDERED_DICT, TEXT_TYPE
from rows.fields import (
    BinaryField,
    BoolField,
    DateField,
    DatetimeField,
    DecimalField,
    EmailField,
    FloatField,
    IntegerField,
    JSONField,
    PercentField,
    TextField,
    UUIDField,
    detect_types,
    make_header,
    make_unique_name,
    slug,
)

__all__ = [
    "AmbiguityRecord",
    "AmbiguityReport",
    "Cell",
    "CellState",
    "FieldMapping",
    "MappingStatus",
    "RowFile",
    "SignedContentCache",
    "TypeConflictError",
    "apply_header_patch",
    "combine_header_rows",
    "expand_merged_row",
    "map_field",
    "map_fields",
    "merge_rowfiles",
    "unify_field_types",
]

HEADER_MERGED_FILL = "fill"
HEADER_MERGED_LITERAL = "literal"
HEADER_MERGED_MODES = (HEADER_MERGED_FILL, HEADER_MERGED_LITERAL)

_NO_DEFAULT = object()


class CellState(object):
    """How the value of a cell was obtained."""

    FILLED = "filled"  # explicitly filled with a value
    EMPTY = "empty"  # explicitly filled with an empty string
    MISSING = "missing"  # not filled at all
    DEFAULT = "default"  # not filled, a default value was used

    ALL = (FILLED, EMPTY, MISSING, DEFAULT)


class Cell(namedtuple("Cell", ["value", "state"])):
    """A cell value plus its provenance state (see `CellState`)."""

    __slots__ = ()

    def __new__(cls, value, state=None):
        if state is None:
            if value is None:
                state = CellState.MISSING
            elif value == "":
                state = CellState.EMPTY
            else:
                state = CellState.FILLED
        if state not in CellState.ALL:
            raise ValueError("Invalid cell state: {}".format(repr(state)))
        return super(Cell, cls).__new__(cls, value, state)


def expand_merged_row(row, mode=HEADER_MERGED_FILL):
    """Expand a header row where merged cells appear as a value followed by empty placeholders.

    `mode="fill"` propagates the last seen value over the following empty cells - the value is read
    from the previous column, as happened with collapsed header segments in old samples.
    `mode="literal"` keeps the header exactly as written: the real name on the header is used and
    collapsed cells stay empty.
    """
    if mode not in HEADER_MERGED_MODES:
        raise ValueError("Unknown merged-header mode: {}".format(repr(mode)))
    result, last = [], None
    for value in row:
        empty = value is None or value == ""
        if mode == HEADER_MERGED_FILL:
            if not empty:
                last = value
            result.append(last)
        else:
            result.append(None if empty else value)
    return result


def combine_header_rows(header_rows, merged=HEADER_MERGED_FILL, separator=" "):
    """Combine a multi-row header (category over measure) into unique, slugged field names.

    >>> combine_header_rows([["steel", None, "alloy"], ["qty", "weight", "qty"]])
    ['steel_qty', 'steel_weight', 'alloy_qty']
    >>> combine_header_rows([["steel", None], ["qty", "qty"]], merged="literal")
    ['steel_qty', 'qty']
    """
    expanded = [expand_merged_row(row, mode=merged) for row in header_rows]
    width = max([len(row) for row in expanded] or [0])
    names = []
    for index in range(width):
        parts = []
        for row in expanded:
            if index < len(row) and row[index] not in (None, ""):
                parts.append(TEXT_TYPE(row[index]))
        names.append(separator.join(parts) if parts else None)
    return make_header(names)


class MappingStatus(object):
    """How a known field can be attributed to a new header structure."""

    DIRECT = "direct"  # same real name present on the new header
    RENAMED = "renamed"  # attributed through the rename correspondence given by the input
    AMBIGUOUS = "ambiguous"  # more than one legal mapping
    MISSING = "missing"  # no legal mapping found

    ALL = (DIRECT, RENAMED, AMBIGUOUS, MISSING)


class FieldMapping(namedtuple("FieldMapping", ["known_name", "status", "target", "candidates"])):
    """Attribution result for one known field. See `map_field`."""

    __slots__ = ()


def map_field(known_name, new_fields, rename_map=None):
    """Decide whether a known field can be directly attributed to the new structure.

    The existing (signed) attribution is always kept first: an exact name match wins over the
    rename correspondence given by the input (`rename_map`), which in turn wins over normalized
    (slugged) candidates. Returns a `FieldMapping`.
    """
    new_fields = list(new_fields)
    if known_name in new_fields:
        return FieldMapping(known_name, MappingStatus.DIRECT, known_name, (known_name,))
    renamed = (rename_map or {}).get(known_name)
    if renamed is not None and renamed in new_fields:
        return FieldMapping(known_name, MappingStatus.RENAMED, renamed, (renamed,))
    key = slug(known_name)
    candidates = tuple(field_name for field_name in new_fields if slug(field_name) == key)
    if len(candidates) == 1:
        return FieldMapping(known_name, MappingStatus.DIRECT, candidates[0], candidates)
    elif len(candidates) > 1:
        return FieldMapping(known_name, MappingStatus.AMBIGUOUS, None, candidates)
    return FieldMapping(known_name, MappingStatus.MISSING, None, ())


def map_fields(known_fields, new_fields, rename_map=None):
    """Map every known field onto the new structure. See `map_field`."""
    return ORDERED_DICT(
        (known_name, map_field(known_name, new_fields, rename_map=rename_map)) for known_name in known_fields
    )


class TypeConflictError(ValueError):
    """Raised when columns cannot be unified into a single field type."""


_NUMERIC_PROMOTION = (IntegerField, FloatField, DecimalField)


def unify_field_types(field_types):
    """Unify a sequence of field types into a single field type.

    Plain numeric types are promoted (integer -> float -> decimal), but a percent column is never
    promoted together with plain numeric columns into a shared float field: `15` written on a
    received-quantity column and `15%` written on a rework-ratio column with the same name are
    different measures, even when they sit on the same position - a `TypeConflictError` is raised
    instead of losing that distinction.

    >>> unify_field_types([IntegerField, IntegerField]) is IntegerField
    True
    >>> unify_field_types([IntegerField, FloatField]) is FloatField
    True
    >>> unify_field_types([IntegerField, DecimalField]) is DecimalField
    True
    >>> unify_field_types([PercentField, PercentField]) is PercentField
    True
    """
    types = []
    for field_type in field_types:
        if field_type is None:
            continue
        if field_type not in types:
            types.append(field_type)
    if not types:
        return TextField
    if len(types) == 1:
        return types[0]
    if PercentField in types and any(field_type in _NUMERIC_PROMOTION for field_type in types):
        raise TypeConflictError(
            "Cannot unify percent and plain numeric columns into a shared float field: {}".format(
                ", ".join(field_type.__name__ for field_type in types)
            )
        )
    if all(field_type in _NUMERIC_PROMOTION for field_type in types):
        for field_type in reversed(_NUMERIC_PROMOTION):
            if field_type in types:
                return field_type
    return TextField


def _csv_escape(value):
    if any(char in value for char in (",", '"', "\n", "\r")):
        return '"{}"'.format(value.replace('"', '""'))
    return value


def _csv_quote(value):
    return '"{}"'.format(value.replace('"', '""'))


def _parse_csv_line(line):
    """Parse one CSV line into a list of `(quoted, value)` tuples."""
    cells = []
    position, length = 0, len(line)
    while position <= length:
        if position < length and line[position] == '"':
            position += 1
            buffer = []
            while position < length:
                char = line[position]
                if char == '"':
                    if position + 1 < length and line[position + 1] == '"':
                        buffer.append('"')
                        position += 2
                    else:
                        position += 1
                        break
                else:
                    buffer.append(char)
                    position += 1
            cells.append((True, "".join(buffer)))
        else:
            end = line.find(",", position)
            if end == -1:
                cells.append((False, line[position:]))
                position = length + 1
            else:
                cells.append((False, line[position:end]))
                position = end
        if position < length and line[position] == ",":
            position += 1
            if position == length:
                cells.append((False, ""))
                break
        else:
            break
    return cells


class RowFile(object):
    """A table imported from a two-row-header source, keeping the provenance state of every cell.

    `fields` is an ordered mapping of field name to `rows.fields` field class. `defaults` (a
    mapping of field name to value, or a sequence aligned with the fields) is used when a cell is
    not filled: the default value is applied and the cell is marked as `CellState.DEFAULT`.
    """

    def __init__(self, fields, rows=None, defaults=None, header_rows=None, meta=None):
        self.fields = ORDERED_DICT(fields)
        if defaults is None:
            self.defaults = ORDERED_DICT()
        elif isinstance(defaults, dict):
            self.defaults = ORDERED_DICT(defaults)
        else:
            self.defaults = ORDERED_DICT(zip(self.fields.keys(), defaults))
        self.header_rows = [list(row) for row in header_rows] if header_rows is not None else None
        self.meta = dict(meta) if meta is not None else {}
        self._rows = []
        for row in rows or []:
            self.append(row)

    @property
    def field_names(self):
        return list(self.fields.keys())

    def __len__(self):
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __getitem__(self, index):
        return self._rows[index]

    def _make_cell(self, field_name, field_type, value):
        if isinstance(value, Cell):
            return value
        if value is None:
            default = self.defaults.get(field_name, _NO_DEFAULT)
            if default is not _NO_DEFAULT:
                return Cell(default, CellState.DEFAULT)
            return Cell(None, CellState.MISSING)
        if value == "":
            return Cell("", CellState.EMPTY)
        return Cell(field_type.deserialize(value), CellState.FILLED)

    def append(self, row):
        values = list(row)
        if len(values) != len(self.fields):
            raise ValueError("Row has {} values, expected {}".format(len(values), len(self.fields)))
        self._rows.append(
            tuple(
                self._make_cell(field_name, field_type, value)
                for (field_name, field_type), value in zip(self.fields.items(), values)
            )
        )

    def value_rows(self):
        """Iterate over rows of plain values (states dropped)."""
        for row in self._rows:
            yield tuple(cell.value for cell in row)

    @classmethod
    def from_rows(
        cls,
        header_rows,
        data_rows,
        merged=HEADER_MERGED_FILL,
        defaults=None,
        field_types=None,
        cache=None,
        meta=None,
    ):
        """Import a table with a multi-row header.

        `header_rows` are combined with `combine_header_rows` (`merged` selects how collapsed
        header segments are read). Types are detected with `rows.fields.detect_types` unless
        `field_types` (a sequence aligned with the resulting fields) is given. If `cache` (a
        `SignedContentCache`) is provided, already-signed content is not re-read: when only the
        header was patched, the processed cells are reused.
        """
        field_names = combine_header_rows(header_rows, merged=merged)
        width = len(field_names)
        normalized_rows = []
        for row in data_rows:
            row = list(row)
            if len(row) > width:
                raise ValueError("Data row has {} values, but the header has {} columns".format(len(row), width))
            normalized_rows.append(row + [None] * (width - len(row)))
        processed = None
        if cache is not None:
            processed = cache.get(SignedContentCache.make_key(normalized_rows, defaults))
        if processed is None:
            if field_types is None:
                detected = detect_types(field_names, normalized_rows)
                detected_types = [detected[field_name] for field_name in field_names]
            else:
                detected_types = list(field_types)
                if len(detected_types) != width:
                    raise ValueError(
                        "Received {} field types, but the header has {} columns".format(len(detected_types), width)
                    )
            rowfile = cls(
                ORDERED_DICT(zip(field_names, detected_types)),
                defaults=defaults,
                header_rows=header_rows,
                meta=meta,
            )
            for row in normalized_rows:
                rowfile.append(row)
            if cache is not None:
                cache.set(SignedContentCache.make_key(normalized_rows, defaults), (detected_types, list(rowfile._rows)))
            return rowfile
        # Cache hit: the signed content was not re-read, only the header is applied again.
        detected_types, processed_rows = processed
        rowfile = cls(
            ORDERED_DICT(zip(field_names, detected_types)),
            defaults=defaults,
            header_rows=header_rows,
            meta=meta,
        )
        rowfile._rows = [tuple(row) for row in processed_rows]
        return rowfile

    def to_table(self):
        """Return a flattened `rows.Table` (the current reading: cell states are dropped)."""
        from rows.table import Table

        table = Table(fields=ORDERED_DICT(self.fields), meta=dict(self.meta))
        for row in self._rows:
            table.append(dict(zip(self.fields.keys(), [cell.value for cell in row])))
        return table

    def _encode_csv_cell(self, field_type, cell):
        if cell.state == CellState.MISSING:
            return ""
        elif cell.state == CellState.EMPTY:
            return '""'
        serialized = field_type.serialize(cell.value)
        if "\n" in serialized or "\r" in serialized:
            raise ValueError("Cannot export values containing newlines to a state CSV")
        if cell.state == CellState.DEFAULT:
            return _csv_quote(serialized)
        return _csv_escape(serialized)

    def export_csv(self, filename_or_fobj=None, encoding="utf-8"):
        """Export to a plain CSV file, preserving the missing/empty-string/default distinction.

        The result is an ordinary CSV (any reader parses it) with a quoting convention:
        not-filled cells are empty fields, empty strings are quoted empty fields (`""`), cells
        filled by a default value are quoted and explicitly filled cells use standard minimal
        quoting. It can be re-read flattened by `rows.import_from_csv` or with full states by
        `RowFile.import_state_csv`.
        """
        from rows.fileio import cfopen

        lines = [",".join(self.field_names)]
        for row in self._rows:
            lines.append(
                ",".join(
                    self._encode_csv_cell(field_type, cell) for field_type, cell in zip(self.fields.values(), row)
                )
            )
        content = "\n".join(lines) + "\n"
        if filename_or_fobj is None:
            return content
        if hasattr(filename_or_fobj, "write"):
            filename_or_fobj.write(content)
            return None
        with cfopen(filename_or_fobj, "w", encoding=encoding) as fobj:
            fobj.write(content)
        return None

    @classmethod
    def import_state_csv(cls, filename_or_fobj, defaults=None, encoding="utf-8", meta=None):
        """Re-read a CSV written by `RowFile.export_csv`, recovering every cell state.

        `defaults` must be the same mapping used on the original import so cells filled by a
        default value are recognized; without it they come back as regularly filled cells.
        """
        from rows.fileio import cfopen

        if hasattr(filename_or_fobj, "read"):
            content = filename_or_fobj.read()
        else:
            with cfopen(filename_or_fobj, "r", encoding=encoding) as fobj:
                content = fobj.read()
        lines = content.splitlines()
        if not lines:
            raise ValueError("Empty CSV content")
        field_names = lines[0].split(",")
        parsed_rows = [_parse_csv_line(line) for line in lines[1:] if line != ""]
        detected = detect_types(field_names, [[value for _, value in row] for row in parsed_rows])
        field_types = [detected[field_name] for field_name in field_names]
        rowfile = cls(ORDERED_DICT(zip(field_names, field_types)), defaults=defaults, meta=meta)
        for parsed in parsed_rows:
            if len(parsed) != len(field_names):
                raise ValueError(
                    "CSV row has {} values, but the header has {} columns".format(len(parsed), len(field_names))
                )
            cells = []
            for (quoted, raw), field_name, field_type in zip(parsed, field_names, field_types):
                default = rowfile.defaults.get(field_name, _NO_DEFAULT)
                if not quoted and raw == "":
                    cells.append(Cell(None, CellState.MISSING))
                elif quoted and raw == "":
                    cells.append(Cell("", CellState.EMPTY))
                elif quoted and default is not _NO_DEFAULT and raw == field_type.serialize(default):
                    cells.append(Cell(default, CellState.DEFAULT))
                else:
                    cells.append(Cell(field_type.deserialize(raw), CellState.FILLED))
            rowfile._rows.append(tuple(cells))
        return rowfile

    def export_postgres_sql(self, table_name, fields=None):
        """Generate the SQL (DDL + INSERTs) for the database side of this table.

        `fields` restricts the export to the necessary columns. The distinction between not filled
        (`NULL`), empty string (`''`) and default value used (the default literal) is preserved.
        """
        selected = list(fields) if fields is not None else self.field_names
        unknown = set(selected) - set(self.field_names)
        if unknown:
            raise ValueError("Unknown fields: {}".format(sorted(unknown)))
        indexes = [self.field_names.index(field_name) for field_name in selected]
        column_definitions = []
        for field_name in selected:
            column_type = _postgres_type(self.fields[field_name])
            default = self.defaults.get(field_name, _NO_DEFAULT)
            default_clause = ""
            if default is not _NO_DEFAULT:
                default_clause = " DEFAULT {}".format(_sql_literal(self.fields[field_name], Cell(default)))
            column_definitions.append('    "{}" {}{}'.format(field_name, column_type, default_clause))
        lines = [
            'CREATE TABLE IF NOT EXISTS "{}" ('.format(table_name),
            ",\n".join(column_definitions),
            ");",
        ]
        if self._rows:
            columns = ", ".join('"{}"'.format(field_name) for field_name in selected)
            lines.append('INSERT INTO "{}" ({}) VALUES'.format(table_name, columns))
            value_rows = []
            for row in self._rows:
                literals = []
                for field_name, index in zip(selected, indexes):
                    literals.append(_sql_literal(self.fields[field_name], row[index]))
                value_rows.append("({})".format(", ".join(literals)))
            lines.append(",\n".join(value_rows) + ";")
        return "\n".join(lines) + "\n"


_POSTGRES_TYPE_MAP = (
    (BoolField, "BOOLEAN"),
    (IntegerField, "INTEGER"),
    (FloatField, "FLOAT"),
    (PercentField, "NUMERIC"),
    (DecimalField, "NUMERIC"),
    (DatetimeField, "TIMESTAMP"),
    (DateField, "DATE"),
    (UUIDField, "UUID"),
    (JSONField, "JSONB"),
    (BinaryField, "BYTEA"),
    (EmailField, "TEXT"),
    (TextField, "TEXT"),
)


def _postgres_type(field_type):
    for base, sql_type in _POSTGRES_TYPE_MAP:
        if issubclass(field_type, base):
            return sql_type
    return "TEXT"


def _serialize_row(rowfile, row):
    """Serialize a row back to its textual form (as read on the original header)."""
    return [field_type.serialize(cell.value) for field_type, cell in zip(rowfile.fields.values(), row)]


def _sql_literal(field_type, cell):
    if cell.state == CellState.MISSING:
        return "NULL"
    elif cell.state == CellState.EMPTY:
        return "''"
    value = cell.value
    if issubclass(field_type, BoolField):
        return "TRUE" if value else "FALSE"
    elif issubclass(field_type, IntegerField):
        return TEXT_TYPE(value)
    elif issubclass(field_type, FloatField):
        return repr(value)
    elif issubclass(field_type, DecimalField):  # includes PercentField
        return TEXT_TYPE(value)
    elif issubclass(field_type, (DateField, DatetimeField)):
        return "'{}'".format(value.isoformat())
    return "'{}'".format(TEXT_TYPE(value).replace("'", "''"))


class AmbiguityRecord(
    namedtuple("AmbiguityRecord", ["header", "row", "default_behavior", "legal_mappings"])
):
    """One recorded ambiguity: the actual header, the original row, the applied default behavior
    and the different legal mappings that remain."""

    __slots__ = ()


class AmbiguityReport(object):
    """Collects `AmbiguityRecord`s for content that has no single common field interpretation."""

    def __init__(self):
        self.records = []

    def add(self, header, row, default_behavior, legal_mappings):
        record = AmbiguityRecord(
            header=tuple(tuple(row_) for row_ in header) if header is not None else None,
            row=tuple(row) if row is not None else None,
            default_behavior=TEXT_TYPE(default_behavior),
            legal_mappings=tuple(TEXT_TYPE(mapping) for mapping in legal_mappings),
        )
        self.records.append(record)
        return record

    def __len__(self):
        return len(self.records)

    def __bool__(self):
        return bool(self.records)

    __nonzero__ = __bool__

    def render(self):
        if not self.records:
            return "No ambiguities."
        lines = ["Ambiguity report ({} record(s)):".format(len(self.records))]
        for index, record in enumerate(self.records, start=1):
            lines.append("")
            lines.append("Record {}:".format(index))
            lines.append("  actual header: {}".format([list(row) for row in record.header]))
            lines.append("  original row: {}".format(list(record.row) if record.row is not None else None))
            lines.append("  default behavior: {}".format(record.default_behavior))
            lines.append("  legal mappings:")
            for mapping in record.legal_mappings:
                lines.append("    - {}".format(mapping))
        return "\n".join(lines)


class SignedContentCache(object):
    """Cache of already-processed signed content, keyed by content hash.

    When the factory supplies only a small header patch, the unchanged signed rows hash to the
    same key and are reused instead of re-read (`hits`/`misses` count what happened).
    """

    def __init__(self):
        self._entries = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def make_key(data_rows, defaults=None):
        hasher = hashlib.sha256()
        hasher.update(repr(defaults).encode("utf-8"))
        hasher.update(b"\x1e")
        for row in data_rows:
            hasher.update(repr(tuple(row)).encode("utf-8"))
            hasher.update(b"\x1e")
        return hasher.hexdigest()

    def get(self, key):
        if key in self._entries:
            self.hits += 1
            return self._entries[key]
        self.misses += 1
        return None

    def set(self, key, value):
        self._entries[key] = value


def apply_header_patch(rowfile, new_header_rows, rename_map=None, merged=HEADER_MERGED_LITERAL):
    """Re-attribute an existing `RowFile` to a patched header without re-reading signed content.

    Only the header mapping is recomputed; the already-imported cells are reused as-is. Returns
    `(new_rowfile, mappings, report)` where `mappings` is the result of `map_fields` and `report`
    is an `AmbiguityReport` with one record per field that could not be attributed.
    """
    new_names = combine_header_rows(new_header_rows, merged=merged)
    if len(new_names) != len(rowfile.fields):
        raise ValueError(
            "Patched header has {} columns, but the signed content has {}".format(len(new_names), len(rowfile.fields))
        )
    mappings = map_fields(rowfile.field_names, new_names, rename_map=rename_map)
    report = AmbiguityReport()
    new_fields = ORDERED_DICT()
    for (old_name, field_type), mapping in zip(rowfile.fields.items(), mappings.values()):
        if mapping.status in (MappingStatus.DIRECT, MappingStatus.RENAMED):
            new_fields[mapping.target] = field_type
        else:
            new_fields[old_name] = field_type
            legal_mappings = ["rename it through the input-given correspondence (rename_map)"]
            if mapping.status == MappingStatus.AMBIGUOUS:
                legal_mappings.insert(0, "pick one of the candidates: {}".format(", ".join(mapping.candidates)))
            report.add(
                header=new_header_rows,
                row=_serialize_row(rowfile, rowfile[0]) if len(rowfile) else None,
                default_behavior="field '{}' kept under its signed name".format(old_name),
                legal_mappings=legal_mappings,
            )
    new_rowfile = RowFile(
        new_fields,
        rows=list(rowfile),
        defaults=rowfile.defaults,
        header_rows=new_header_rows,
        meta=dict(rowfile.meta),
    )
    return new_rowfile, mappings, report


def merge_rowfiles(rowfiles, rename_map=None, report=None):
    """Merge deliveries sharing the same positional layout into one `RowFile`.

    Columns are aligned by position and named after the first delivery (the other end may use the
    rename correspondence given by the input through `rename_map`). Types are unified with
    `unify_field_types`; when a column cannot be unified (like a quantity `15` and a ratio `15%`
    under the same header) it is NOT promoted into a shared float field: the first delivery keeps
    the existing field attribution, each other conflicting type gets its own suffixed field, and a
    record is added to `report` with the actual header, the original row, the applied default
    behavior and the remaining legal mappings.
    """
    rowfiles = list(rowfiles)
    if not rowfiles:
        raise ValueError("Need at least one RowFile to merge")
    rename_map = rename_map or {}
    report = report if report is not None else AmbiguityReport()
    first = rowfiles[0]
    width = len(first.fields)
    for rowfile in rowfiles[1:]:
        if len(rowfile.fields) != width:
            raise ValueError(
                "Cannot merge deliveries with different widths: {} != {}".format(len(rowfile.fields), width)
            )
    renamed_names = []
    for rowfile in rowfiles:
        renamed_names.append([rename_map.get(name, name) for name in rowfile.field_names])
    out_fields = ORDERED_DICT()
    column_plan = []  # per output field: list of (rowfile index, source column index)
    for column_index, name in enumerate(renamed_names[0]):
        types = []
        for rowfile, names in zip(rowfiles, renamed_names):
            original_name = rowfile.field_names[column_index]
            types.append(rowfile.fields[original_name])
        try:
            unified = unify_field_types(types)
        except TypeConflictError:
            grouped = ORDERED_DICT()
            for delivery_index, field_type in enumerate(types):
                grouped.setdefault(field_type, []).append(delivery_index)
            split_names = []
            for type_index, (field_type, delivery_indexes) in enumerate(grouped.items()):
                if type_index == 0:
                    new_name = make_unique_name(name, list(out_fields.keys()))
                else:
                    suffix = field_type.__name__.replace("Field", "").lower()
                    new_name = make_unique_name("{}_{}".format(name, suffix), list(out_fields.keys()))
                out_fields[new_name] = field_type
                column_plan.append([(delivery_index, column_index) for delivery_index in delivery_indexes])
                split_names.append(new_name)
            conflict_index = next(index for index, field_type in enumerate(types) if field_type is not types[0])
            conflicting = rowfiles[conflict_index]
            report.add(
                header=conflicting.header_rows if conflicting.header_rows is not None else [conflicting.field_names],
                row=_serialize_row(conflicting, conflicting[0]) if len(conflicting) else None,
                default_behavior="column '{}' kept as separate fields: {}".format(name, ", ".join(split_names)),
                legal_mappings=[
                    "keep one field per conflicting type (applied): {}".format(", ".join(split_names)),
                    "read the column as text in every delivery",
                    "attribute the column to an existing field through the input-given correspondence (rename_map)",
                ],
            )
        else:
            out_fields[name] = unified
            column_plan.append([(delivery_index, column_index) for delivery_index in range(len(rowfiles))])
    merged = RowFile(out_fields, header_rows=first.header_rows, meta=dict(first.meta))
    for delivery_index, rowfile in enumerate(rowfiles):
        for row in rowfile:
            new_row = []
            for plan in column_plan:
                sources = dict(plan)
                if delivery_index in sources:
                    new_row.append(row[sources[delivery_index]])
                else:
                    new_row.append(Cell(None, CellState.MISSING))
            merged.append(new_row)
    return merged
