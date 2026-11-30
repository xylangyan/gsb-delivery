"""
pyexcel_xlsx.long_notes
~~~~~~~~~~~~~~~~~~~~~~~

Opt-in, lossless storage for worksheet text that is longer than one cell.

An xlsx cell holds at most 32767 UTF-16 code units.  When this feature is
enabled explicitly, a text value that does not fit is split on code-point
boundaries.  The detail cell holds a small marker that says how many
continuation chunks are needed; all chunks are stored on a dedicated
continuation sheet.

Each continuation row repeats the identity of the original cell (sheet,
business row and column), its chunk index and count, its UTF-16 length, and
SHA-256 digests for both the chunk and the complete note.  Reassembly groups
by identity, never by physical row order, so reordering continuation rows
has no effect and a chunk can never silently fill another original cell.

The API is deliberately separate from :func:`pyexcel_xlsx.save_data` and
:func:`pyexcel_xlsx.get_data`; existing code and existing workbooks keep
their old behaviour.

:copyright: (c) 2025 by Onni Software Ltd & its contributors
:license: New BSD License
"""

import hashlib
import os
import re
from collections import OrderedDict
from io import BytesIO

MAX_CELL_TEXT = 32767

CONTINUATION_FORMAT = "pyexcel-xlsx-long-note/1"
CONTINUATION_SHEET_BASENAME = "_pyexcel_long_notes"
CONTINUATION_NAME_KEY = "_pyexcel_long_note_sheet"
MARKER_PREFIX = "pyexcel-xlsx-long-note:"
COMPACT_MARKER = "\ue000"
MARKER_PATTERN = re.compile(
    r"^\[\[pyexcel-xlsx-long-note:1:"
    r"([0-9a-f]{24}):(\d+):(\d+):(\d+):(\d+):([0-9a-f]{64})\]\]$"
)

CONTINUATION_HEADER = (
    "format",
    "cell_id",
    "detail_sheet",
    "detail_row",
    "business_row",
    "column_index",
    "column_name",
    "segment_index",
    "segment_count",
    "segment_length",
    "note_length",
    "segment_sha256",
    "note_sha256",
    "segment_text",
)

ISSUE_MISSING = "missing"
ISSUE_DUPLICATE = "duplicate"
ISSUE_MISPLACED = "misplaced"
ISSUE_INTEGRITY = "integrity"


class LongNoteError(ValueError):
    """Base class for long-note problems."""


class LongNoteWriteError(LongNoteError):
    """The supplied data cannot be stored losslessly."""


class LongNoteIntegrityError(LongNoteError):
    """Stored continuation data cannot be parsed or verified."""


class LongNoteBinding(object):
    """Identity of one original note cell.

    ``business_row`` is the stable row number supplied by the caller, not the
    physical worksheet row.  ``column_index`` is a 1-based xlsx column index;
    ``column_name`` is the header stored in the detail sheet.
    """

    __slots__ = ("sheet_name", "business_row", "column_index", "column_name")

    def __init__(
        self, sheet_name, business_row, column_index, column_name=None
    ):
        self.sheet_name = sheet_name
        self.business_row = business_row
        self.column_index = column_index
        self.column_name = column_name

    @property
    def row(self):
        """Alias for ``business_row``."""
        return self.business_row

    @property
    def column(self):
        """Alias for ``column_index``."""
        return self.column_index

    def as_tuple(self):
        return (self.sheet_name, self.business_row, self.column_index)

    def __repr__(self):
        return (
            "LongNoteBinding(sheet_name=%r, business_row=%r, "
            "column_index=%r, column_name=%r)"
            % (
                self.sheet_name,
                self.business_row,
                self.column_index,
                self.column_name,
            )
        )

    def __eq__(self, other):
        return (
            isinstance(other, LongNoteBinding)
            and self.as_tuple() == other.as_tuple()
        )

    def __hash__(self):
        return hash(self.as_tuple())


class LongNoteIssue(object):
    """A diagnostic that names the original cell needing review.

    ``reason`` is one of :data:`ISSUE_MISSING`, :data:`ISSUE_DUPLICATE`,
    :data:`ISSUE_MISPLACED` or :data:`ISSUE_INTEGRITY`.
    """

    __slots__ = (
        "binding",
        "reason",
        "segment_index",
        "segment_count",
        "location",
        "detail",
    )

    def __init__(
        self,
        binding,
        reason,
        segment_index=None,
        segment_count=None,
        location=None,
        detail=None,
    ):
        self.binding = binding
        self.reason = reason
        self.segment_index = segment_index
        self.segment_count = segment_count
        self.location = location
        self.detail = detail

    @property
    def cell(self):
        """The original cell that a reviewer should inspect, if known."""
        return self.binding

    def as_dict(self):
        binding = self.binding
        return {
            "sheet_name": binding.sheet_name if binding else None,
            "business_row": binding.business_row if binding else None,
            "column_index": binding.column_index if binding else None,
            "column_name": binding.column_name if binding else None,
            "reason": self.reason,
            "segment_index": self.segment_index,
            "segment_count": self.segment_count,
            "location": self.location,
            "detail": self.detail,
        }

    def __repr__(self):
        return (
            "LongNoteIssue(binding=%r, reason=%r, segment_index=%r, "
            "location=%r)"
            % (
                self.binding,
                self.reason,
                self.segment_index,
                self.location,
            )
        )


class LongNoteCell(object):
    """Reassembly result and diagnostics for one original long-note cell."""

    __slots__ = (
        "binding",
        "cell_id",
        "value",
        "stored_marker",
        "issues",
        "segment_lengths",
        "partial_value",
        "segments",
    )

    def __init__(
        self,
        binding,
        cell_id,
        value,
        stored_marker,
        issues=None,
        segment_lengths=None,
        partial_value=None,
        segments=None,
    ):
        self.binding = binding
        self.cell_id = cell_id
        self.value = value
        self.stored_marker = stored_marker
        self.issues = issues or []
        self.segment_lengths = segment_lengths or []
        self.partial_value = partial_value
        self.segments = segments or []

    @property
    def ok(self):
        return not self.issues

    @property
    def sheet_name(self):
        return self.binding.sheet_name

    @property
    def business_row(self):
        return self.binding.business_row

    @property
    def column_index(self):
        return self.binding.column_index

    @property
    def column_name(self):
        return self.binding.column_name

    def __repr__(self):
        return "LongNoteCell(binding=%r, ok=%r, issues=%r)" % (
            self.binding,
            self.ok,
            self.issues,
        )


class LongNoteSheet(object):
    """One detail sheet after reading.

    ``rows`` is the detail sheet table with every successfully reassembled
    note already substituted in its original cell.  Failed notes keep their
    marker text, while every other cell is still available.
    """

    def __init__(
        self,
        name,
        header,
        rows,
        notes,
        issues,
        physical_rows,
        business_rows=None,
    ):
        self.name = name
        self.header = header
        self.rows = rows
        self.notes = notes
        self.issues = issues
        self.physical_rows = physical_rows
        self.business_rows = business_rows or []

    def note_at(self, business_row, column):
        """Find a note by business row and column name or 1-based index."""
        column_index = None
        if isinstance(column, str):
            try:
                column_index = self.header.index(column) + 1
            except ValueError:
                return None
        else:
            column_index = column
        for note in self.notes:
            if (
                note.business_row == business_row
                and note.column_index == column_index
            ):
                return note
        return None

    def __len__(self):
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def __getitem__(self, index):
        return self.rows[index]

    def __repr__(self):
        return "LongNoteSheet(%r, rows=%d, notes=%d)" % (
            self.name,
            len(self.rows),
            len(self.notes),
        )


class LongNoteReport(object):
    """Result of :func:`read_long_notes`.

    Behaves as a read-only mapping from detail-sheet name to
    :class:`LongNoteSheet`.  ``results`` is a flat list of
    :class:`LongNoteCell` objects and ``issues`` contains every diagnostic.
    """

    def __init__(self, sheets, results, issues, continuation_sheets):
        self.sheets = sheets
        self.results = results
        self.issues = issues
        self.continuation_sheets = continuation_sheets

    @property
    def ok(self):
        return not self.issues

    @property
    def notes(self):
        """Flat list of successfully decoded cells."""
        return [note for note in self.results if note.ok]

    def __getitem__(self, name):
        return self.sheets[name]

    def __contains__(self, name):
        return name in self.sheets

    def __iter__(self):
        return iter(self.sheets)

    def __len__(self):
        return len(self.sheets)

    def keys(self):
        return self.sheets.keys()

    def items(self):
        return self.sheets.items()

    def values(self):
        return self.sheets.values()

    def get(self, name, default=None):
        return self.sheets.get(name, default)

    def note(self, sheet_name, business_row, column):
        """Look up one note by original sheet, business row and column."""
        sheet = self.sheets.get(sheet_name)
        if sheet is None:
            return None
        return sheet.note_at(business_row, column)

    @property
    def cells(self):
        """Alias for ``results``."""
        return self.results

    def issues_for(self, sheet_name=None, business_row=None, column=None):
        """Select diagnostics by original cell coordinates."""
        selected = []
        for issue in self.issues:
            binding = issue.binding
            if binding is None:
                continue
            if sheet_name is not None and binding.sheet_name != sheet_name:
                continue
            if (
                business_row is not None
                and binding.business_row != business_row
            ):
                continue
            if column is not None:
                if isinstance(column, str):
                    sheet = self.sheets.get(binding.sheet_name)
                    if sheet is None:
                        continue
                    try:
                        index = sheet.header.index(column) + 1
                    except ValueError:
                        continue
                    if binding.column_index != index:
                        continue
                elif binding.column_index != column:
                    continue
            selected.append(issue)
        return selected

    def issue_dicts(self):
        """Plain dictionaries, convenient for reports and logs."""
        return [issue.as_dict() for issue in self.issues]

    def to_dict(self):
        """Return ``{sheet_name: rows}`` in the shape used by pyexcel."""
        return OrderedDict(
            (name, [list(row) for row in sheet.rows])
            for name, sheet in self.sheets.items()
        )

    def __repr__(self):
        return "LongNoteReport(sheets=%r, issues=%d)" % (
            list(self.sheets),
            len(self.issues),
        )


def utf16_length(text):
    """Return the number of UTF-16 code units in ``text``.

    A non-BMP character counts as two units, matching the xlsx limit.
    """
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def split_text(text, cell_limit=MAX_CELL_TEXT):
    """Split text into chunks of at most ``cell_limit`` UTF-16 units.

    Unicode code points, including surrogate pairs, are never split.
    Newlines, leading/trailing whitespace and a leading ``=`` are ordinary
    characters and survive unchanged.
    """
    if not isinstance(text, str):
        raise LongNoteWriteError("long notes must be text, not %r" % (text,))
    if isinstance(cell_limit, bool) or not isinstance(cell_limit, int):
        raise LongNoteWriteError("cell_limit must be an integer")
    if cell_limit < 1:
        raise LongNoteWriteError("cell_limit must be at least 1")
    chunks = []
    start = 0
    units = 0
    for index, character in enumerate(text):
        character_units = 2 if ord(character) > 0xFFFF else 1
        if units + character_units > cell_limit and index > start:
            chunks.append(text[start:index])
            start = index
            units = 0
        units += character_units
    chunks.append(text[start:])
    return chunks


def column_letter(index):
    """Convert a 1-based column index to an xlsx column letter."""
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        raise LongNoteWriteError("column index must be a positive integer")
    letters = []
    while index:
        index, remainder = divmod(index - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "".join(reversed(letters))


def column_index(letter):
    """Convert an xlsx column letter to a 1-based column index."""
    if not isinstance(letter, str) or not letter:
        raise LongNoteIntegrityError(
            "invalid column reference %r" % (letter,)
        )
    index = 0
    for character in letter.upper():
        if character < "A" or character > "Z":
            raise LongNoteIntegrityError(
                "invalid column reference %r" % (letter,)
            )
        index = index * 26 + ord(character) - ord("A") + 1
    return index


def choose_continuation_sheet_name(existing_names):
    """Choose a continuation name that does not shadow a real sheet."""
    return _unique_sheet_name(CONTINUATION_SHEET_BASENAME, existing_names)


def _unique_sheet_name(preferred, existing_names):
    taken = {name.casefold() for name in existing_names}
    if preferred.casefold() not in taken:
        return preferred
    suffix = 2
    while True:
        ending = "_%d" % suffix
        candidate = preferred[: 31 - len(ending)] + ending
        if candidate.casefold() not in taken:
            return candidate
        suffix += 1


def _validate_limit(limit):
    if limit is None:
        return MAX_CELL_TEXT
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise LongNoteWriteError("cell_limit must be an integer")
    if limit < 2 or limit > MAX_CELL_TEXT:
        raise LongNoteWriteError(
            "cell_limit must be between 2 and %d" % MAX_CELL_TEXT
        )
    return limit


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def normalise_newlines(text):
    """Make newlines match the workbook's stored form.

    OOXML normalizes carriage returns to line feeds when a worksheet is
    opened.  Applying the same rule before splitting and before comparing
    keeps a note's stored form equal to the form a real workbook can hold.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalised_text(value):
    return normalise_newlines(_text_value(value))


def _cell_id(sheet_name, business_row, column_index):
    identity = "%s\x00%s\x00%s" % (
        sheet_name,
        business_row,
        column_index,
    )
    return hashlib.sha256(
        identity.encode("utf-8", "surrogatepass")
    ).hexdigest()[:24]


def marker_for(
    sheet_name,
    business_row,
    column_index,
    segment_count,
    note_length,
    note_digest,
    cell_limit=MAX_CELL_TEXT,
):
    """Build the text stored in a detail cell that needs continuation.

    The full marker is self-describing.  If a caller chooses a very small
    acceptance limit, a compact marker that fits is used instead; the
    continuation sheet still carries the complete identity.
    """
    full = "[[%s1:%s:%d:%d:%d:%d:%s]]" % (
        MARKER_PREFIX,
        _cell_id(sheet_name, business_row, column_index),
        business_row,
        column_index,
        segment_count,
        note_length,
        note_digest,
    )
    if utf16_length(full) <= cell_limit:
        return full
    return COMPACT_MARKER


def parse_marker(value, cell_id=None):
    """Return marker fields, or ``None`` if ``value`` is not a marker.

    A compact marker is accepted when ``cell_id`` identifies its original
    cell from the continuation sheet.
    """
    if not isinstance(value, str):
        return None
    if value == COMPACT_MARKER and cell_id is not None:
        return {"compact": True, "cell_id": cell_id}
    match = MARKER_PATTERN.match(value)
    if match is None:
        return None
    return {
        "compact": False,
        "cell_id": match.group(1),
        "business_row": int(match.group(2)),
        "column_index": int(match.group(3)),
        "segment_count": int(match.group(4)),
        "note_length": int(match.group(5)),
        "note_digest": match.group(6),
    }


def is_marker(value):
    """True if ``value`` has the exact full continuation marker shape."""
    parsed = parse_marker(value)
    return parsed is not None and parsed.get("compact") is not True


class LongNoteColumn(object):
    """One output column: its header and the record key that fills it."""

    __slots__ = ("name", "key")

    def __init__(self, name, key=None):
        self.name = name
        self.key = name if key is None else key

    def __repr__(self):
        return "LongNoteColumn(%r, %r)" % (self.name, self.key)


class LongNoteSheetSpec(object):
    """Input description of one detail sheet.

    ``records`` may be any iterable of mappings, including a generator that
    can only be traversed once.  ``columns`` accepts header names, a mapping
    of header to record key, ``(header, key)`` pairs, or
    :class:`LongNoteColumn` objects.
    """

    def __init__(
        self,
        name,
        records,
        text_columns,
        columns=None,
        business_row_key="business_row",
    ):
        if not isinstance(name, str) or not name:
            raise LongNoteWriteError("sheet name must be a non-empty string")
        if len(name) > 31:
            raise LongNoteWriteError("sheet name %r is too long" % name)
        if columns is None:
            raise LongNoteWriteError(
                "columns must be given when records is a generator"
            )
        if isinstance(text_columns, str):
            text_columns = [text_columns]
        self.name = name
        self.records = records
        self.text_columns = list(text_columns)
        self.columns = _normalise_columns(columns)
        self.business_row_key = business_row_key
        names = [column.name for column in self.columns]
        if len(set(names)) != len(names):
            raise LongNoteWriteError(
                "sheet %r has duplicate column names" % name
            )
        for column in self.text_columns:
            if column not in names:
                raise LongNoteWriteError(
                    "text column %r is not in sheet %r" % (column, name)
                )

    def __repr__(self):
        return "LongNoteSheetSpec(%r, columns=%r)" % (
            self.name,
            [column.name for column in self.columns],
        )


def _normalise_columns(columns):
    if isinstance(columns, dict):
        items = list(columns.items())
    else:
        items = columns
    result = []
    for item in items:
        if isinstance(item, LongNoteColumn):
            result.append(item)
        elif isinstance(item, str):
            result.append(LongNoteColumn(item))
        elif isinstance(item, tuple) and len(item) == 2:
            result.append(LongNoteColumn(item[0], item[1]))
        elif isinstance(item, dict):
            result.append(
                LongNoteColumn(
                    item.get("name", item.get("header")),
                    item.get("key"),
                )
            )
        else:
            raise LongNoteWriteError(
                "invalid column description %r" % (item,)
            )
    if not result:
        raise LongNoteWriteError("at least one column is required")
    for column in result:
        if not isinstance(column.name, str) or not column.name:
            raise LongNoteWriteError("column names must be non-empty strings")
    return result


def _peek_columns(records, business_row_key):
    iterator = iter(records)
    try:
        first = next(iterator)
    except StopIteration:
        raise LongNoteWriteError(
            "columns must be given when there are no records"
        )
    if not isinstance(first, dict):
        raise LongNoteWriteError("records must be mappings")
    from itertools import chain

    return chain([first], iterator), list(first.keys())


def _spec_from_arguments(
    sheet_name, records, text_columns, columns, business_row_key
):
    if columns is None:
        records, columns = _peek_columns(records, business_row_key)
    return LongNoteSheetSpec(
        sheet_name,
        records,
        text_columns,
        columns=columns,
        business_row_key=business_row_key,
    )


def _record_business_row(record, key, fallback):
    row = record.get(key, fallback)
    if isinstance(row, bool) or not isinstance(row, int) or row < 1:
        raise LongNoteWriteError(
            "business row must be a positive integer, got %r" % (row,)
        )
    return row


def _record_value(record, column):
    if column.key in record:
        return record[column.key]
    raise LongNoteWriteError(
        "record is missing a value for column %r" % column.name
    )


def _text_cell(value, cell_class, worksheet):
    cell = cell_class(worksheet, value=value)
    # Force the string cell type: '=' must stay a literal first character.
    cell.data_type = "s"
    return cell


def _text_value(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


class LongNoteWriter(object):
    """Explicitly-enabled long-note writer.

    Add one or more detail sheets, then call :meth:`close` or use the writer
    as a context manager.  Each record iterable is traversed exactly once.
    """

    def __init__(
        self,
        destination,
        cell_limit=MAX_CELL_TEXT,
        continuation_sheet_name=None,
        hidden_continuation=True,
        existing_sheet_names=(),
    ):
        self.destination = destination
        self.cell_limit = _validate_limit(cell_limit)
        self.requested_continuation_name = continuation_sheet_name
        self.hidden_continuation = hidden_continuation
        self.existing_sheet_names = list(existing_sheet_names)
        self._specs = []
        self._continuation_name = None
        self._closed = False

    def add_sheet(
        self,
        sheet_name,
        records,
        text_columns,
        columns=None,
        business_row_key="business_row",
    ):
        """Queue one detail sheet; ``records`` is consumed on close."""
        if self._closed:
            raise LongNoteWriteError("writer is already closed")
        spec = _spec_from_arguments(
            sheet_name,
            records,
            text_columns,
            columns,
            business_row_key,
        )
        self._specs.append(spec)
        return self

    write_sheet = add_sheet

    def close(self):
        """Write the workbook and return the continuation sheet name."""
        if self._closed:
            return self._continuation_name
        if not self._specs:
            raise LongNoteWriteError("at least one detail sheet is required")
        self._continuation_name = self._write()
        self._closed = True
        return self._continuation_name

    @property
    def continuation_sheet_name(self):
        """Name chosen for the continuation sheet.

        The name is fixed when the writer is created, so it is available even
        if every note happens to fit in one cell and no continuation tab is
        needed.
        """
        return self._continuation_name

    def __enter__(self):
        return self

    def __exit__(self, exception_type, value, traceback):
        if exception_type is None:
            self.close()

    def __repr__(self):
        return "LongNoteWriter(%r, sheets=%r)" % (
            self.destination,
            [spec.name for spec in self._specs],
        )

    def _plan_names(self):
        detail_names = [spec.name for spec in self._specs]
        if len({name.casefold() for name in detail_names}) != len(
            detail_names
        ):
            raise LongNoteWriteError("duplicate detail sheet name")
        taken = list(detail_names)
        taken.extend(self.existing_sheet_names)
        if self._continuation_name is None:
            if self.requested_continuation_name is None:
                self._continuation_name = choose_continuation_sheet_name(
                    taken
                )
            else:
                self._continuation_name = _unique_sheet_name(
                    self.requested_continuation_name, taken
                )
        return self._continuation_name

    def _write(self):
        import openpyxl
        from openpyxl.cell import WriteOnlyCell

        continuation_name = self._plan_names()

        native_book = openpyxl.Workbook(write_only=True)
        try:
            detail_sheets = [
                (spec, native_book.create_sheet(spec.name))
                for spec in self._specs
            ]
            continuation = None
            seen = set()
            for spec, detail in detail_sheets:
                detail_row = 1
                detail.append(
                    [
                        _text_cell(column.name, WriteOnlyCell, detail)
                        for column in spec.columns
                    ]
                )
                for record_index, record in enumerate(spec.records, 1):
                    if not isinstance(record, dict):
                        raise LongNoteWriteError(
                            "sheet %r records must be mappings" % spec.name
                        )
                    business_row = _record_business_row(
                        record, spec.business_row_key, record_index
                    )
                    detail_row += 1
                    row_values = []
                    for column_index, column in enumerate(spec.columns, 1):
                        value = _record_value(record, column)
                        if column.name not in spec.text_columns:
                            row_values.append(value)
                            continue
                        binding_key = (
                            spec.name.casefold(),
                            business_row,
                            column_index,
                        )
                        if binding_key in seen:
                            raise LongNoteWriteError(
                                "duplicate business row and column in sheet "
                                "%r: row %r column %r"
                                % (spec.name, business_row, column.name)
                            )
                        seen.add(binding_key)
                        text = _normalised_text(value)
                        chunks = split_text(text, self.cell_limit)
                        text = "".join(chunks)
                        if len(chunks) == 1:
                            row_values.append(
                                _text_cell(text, WriteOnlyCell, detail)
                            )
                            continue
                        if continuation is None:
                            continuation = native_book.create_sheet(
                                continuation_name
                            )
                            if self.hidden_continuation:
                                continuation.sheet_state = "hidden"
                            continuation.append(list(CONTINUATION_HEADER))
                        binding = LongNoteBinding(
                            spec.name, business_row, column_index, column.name
                        )
                        cell_id = _cell_id(*binding.as_tuple())
                        note_length = utf16_length(text)
                        note_digest = _sha256(text)
                        row_values.append(
                            _text_cell(
                                marker_for(
                                    spec.name,
                                    business_row,
                                    column_index,
                                    len(chunks),
                                    note_length,
                                    note_digest,
                                    self.cell_limit,
                                ),
                                WriteOnlyCell,
                                detail,
                            )
                        )
                        for segment_index, chunk in enumerate(chunks):
                            continuation.append(
                                [
                                    CONTINUATION_FORMAT,
                                    cell_id,
                                    spec.name,
                                    detail_row,
                                    business_row,
                                    column_index,
                                    column.name,
                                    segment_index,
                                    len(chunks),
                                    utf16_length(chunk),
                                    note_length,
                                    _sha256(chunk),
                                    note_digest,
                                    _text_cell(
                                        chunk, WriteOnlyCell, continuation
                                    ),
                                ]
                            )
                    detail.append(row_values)

            if continuation is not None:
                _record_continuation_metadata(
                    native_book,
                    continuation_name,
                    [spec.name for spec in self._specs],
                )
            try:
                _save_workbook(native_book, self.destination)
            except Exception:
                _discard_workbook(native_book)
                raise
        except Exception:
            _discard_workbook(native_book)
            raise
        return continuation_name


def _record_continuation_metadata(native_book, continuation_name, details):
    """Record discovery hints without relying on a hidden visible tab."""
    try:
        from openpyxl.workbook.defined_name import DefinedName
    except ImportError:
        return
    try:
        if hasattr(native_book, "_defined_names"):
            names = native_book._defined_names
        else:
            names = native_book.defined_names
        names[CONTINUATION_NAME_KEY] = DefinedName(
            CONTINUATION_NAME_KEY, attr_text="'%s'" % continuation_name
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return


def _metadata_continuation_name(book):
    try:
        entry = book.defined_names.get(CONTINUATION_NAME_KEY)
    except AttributeError:
        return None
    if entry is None:
        return None
    try:
        value = entry.attr_text
    except AttributeError:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].replace("''", "'")
    return value or None


def _load_continuation_names(book):
    """All continuation tabs, including ones a user may have unhidden."""
    names, rows, issues = _load_continuation(book)
    hinted = _metadata_continuation_name(book)
    if hinted and hinted in book.sheetnames and hinted not in names:
        sheet = book[hinted]
        try:
            first = next(sheet.iter_rows(values_only=True))
        except StopIteration:
            return names, rows, issues
        if not _is_continuation_header(first):
            return names, rows, issues
        names = names + [hinted]
        for physical_row, values in enumerate(
            sheet.iter_rows(values_only=True), 1
        ):
            if _is_continuation_header(values):
                continue
            if all(value is None or value == "" for value in values):
                continue
            try:
                rows.append(_SegmentRow(values, hinted, physical_row))
            except LongNoteIntegrityError as exception:
                issues.append(
                    LongNoteIssue(
                        _best_effort_binding(values),
                        ISSUE_INTEGRITY,
                        location="continuation sheet %r row %d"
                        % (hinted, physical_row),
                        detail=str(exception),
                    )
                )
    return names, rows, issues


def _save_workbook(native_book, destination):
    if hasattr(destination, "write"):
        native_book.save(destination)
    else:
        native_book.save(filename=os.fspath(destination))


def _discard_workbook(native_book):
    """Close write-only generators without emitting resource warnings."""
    for worksheet in list(getattr(native_book, "worksheets", ())):
        rows = getattr(worksheet, "_rows", None)
        if rows is not None:
            try:
                rows.close()
            except Exception:  # pragma: no cover
                pass
            worksheet._rows = None


def write_long_notes(
    destination,
    sheet_name,
    records,
    text_columns,
    columns=None,
    cell_limit=MAX_CELL_TEXT,
    continuation_sheet_name=None,
    business_row_key="business_row",
    hidden_continuation=True,
    existing_sheet_names=(),
):
    """Write one detail sheet and, if needed, its continuation sheet.

    ``records`` is traversed exactly once.  It may be a list or a generator.
    :class:`LongNoteWriter` is the equivalent for multi-sheet workbooks.
    """
    writer = LongNoteWriter(
        destination,
        cell_limit=cell_limit,
        continuation_sheet_name=continuation_sheet_name,
        hidden_continuation=hidden_continuation,
        existing_sheet_names=existing_sheet_names,
    )
    writer.add_sheet(
        sheet_name,
        records,
        text_columns,
        columns=columns,
        business_row_key=business_row_key,
    )
    return writer.close()


save_long_notes = write_long_notes


def write_long_note_book(
    destination,
    sheets,
    cell_limit=MAX_CELL_TEXT,
    continuation_sheet_name=None,
    hidden_continuation=True,
    existing_sheet_names=(),
):
    """Write several detail sheets described by mappings or specs.

    Each entry may be a :class:`LongNoteSheetSpec` or a mapping with
    ``sheet_name``/``name``, ``records``, ``text_columns``, and optional
    ``columns`` and ``business_row_key``.
    """
    writer = LongNoteWriter(
        destination,
        cell_limit=cell_limit,
        continuation_sheet_name=continuation_sheet_name,
        hidden_continuation=hidden_continuation,
        existing_sheet_names=existing_sheet_names,
    )
    for entry in sheets:
        if isinstance(entry, LongNoteSheetSpec):
            if writer._specs:
                raise LongNoteWriteError(
                    "a pre-built spec must be the only sheet"
                )
            writer._specs.append(entry)
            continue
        name = entry.get("sheet_name", entry.get("name"))
        writer.add_sheet(
            name,
            entry["records"],
            entry["text_columns"],
            columns=entry.get("columns"),
            business_row_key=entry.get(
                "business_row_key", "business_row"
            ),
        )
    return writer.close()


save_long_note_book = write_long_note_book


def write_long_note_stream(
    destination,
    records,
    text_columns,
    columns,
    sheet_key="sheet_name",
    business_row_key="business_row",
    cell_limit=MAX_CELL_TEXT,
    continuation_sheet_name=None,
    hidden_continuation=True,
    existing_sheet_names=(),
):
    """Write directly from one generator spanning several detail sheets.

    Each record names its worksheet in ``sheet_key`` and its stable row in
    ``business_row_key``.  Records for one sheet must be contiguous; sheets
    appear in first-seen order.  The generator is traversed exactly once.
    """
    import openpyxl
    from openpyxl.cell import WriteOnlyCell

    limit = _validate_limit(cell_limit)
    normalised = _normalise_columns(columns)
    names = [column.name for column in normalised]
    if isinstance(text_columns, str):
        text_columns = [text_columns]
    text_columns = set(text_columns)
    for column in text_columns:
        if column not in names:
            raise LongNoteWriteError(
                "text column %r is not in the column list" % column
            )

    iterator = iter(records)
    try:
        first = next(iterator)
    except StopIteration:
        raise LongNoteWriteError("at least one record is required")
    if not isinstance(first, dict):
        raise LongNoteWriteError("records must be mappings")

    from itertools import chain

    source = chain([first], iterator)
    native_book = openpyxl.Workbook(write_only=True)
    try:
        continuation = None
        continuation_name = None
        seen = set()
        detail = None
        current_sheet = None
        finished = set()
        detail_sheet_names = []
        detail_row = 0
        for record in source:
            if not isinstance(record, dict):
                raise LongNoteWriteError("records must be mappings")
            sheet_name = record.get(sheet_key)
            if not isinstance(sheet_name, str) or not sheet_name:
                raise LongNoteWriteError(
                    "every record needs a worksheet name in %r" % sheet_key
                )
            if sheet_name != current_sheet:
                if sheet_name in finished:
                    raise LongNoteWriteError(
                        "records for sheet %r are not contiguous"
                        % sheet_name
                    )
                if continuation_name is not None and (
                    sheet_name.casefold()
                    == continuation_name.casefold()
                ):
                    raise LongNoteWriteError(
                        "detail sheet %r collides with the continuation "
                        "sheet" % sheet_name
                    )
                if current_sheet is not None:
                    finished.add(current_sheet)
                current_sheet = sheet_name
                detail_sheet_names.append(sheet_name)
                detail = native_book.create_sheet(sheet_name)
                detail_row = 1
                detail.append(
                    [
                        _text_cell(column.name, WriteOnlyCell, detail)
                        for column in normalised
                    ]
                )
            business_row = _record_business_row(
                record, business_row_key, None
            )
            detail_row += 1
            row_values = []
            for column_index, column in enumerate(normalised, 1):
                value = _record_value(record, column)
                if column.name not in text_columns:
                    row_values.append(value)
                    continue
                binding_key = (
                    sheet_name.casefold(),
                    business_row,
                    column_index,
                )
                if binding_key in seen:
                    raise LongNoteWriteError(
                        "duplicate business row and column in sheet %r: "
                        "row %r column %r"
                        % (sheet_name, business_row, column.name)
                    )
                seen.add(binding_key)
                text = _normalised_text(value)
                chunks = split_text(text, limit)
                text = "".join(chunks)
                if len(chunks) == 1:
                    row_values.append(_text_cell(text, WriteOnlyCell, detail))
                    continue
                if continuation is None:
                    taken = [sheet_name] + list(existing_sheet_names)
                    if continuation_sheet_name is None:
                        continuation_name = (
                            choose_continuation_sheet_name(taken)
                        )
                    else:
                        continuation_name = _unique_sheet_name(
                            continuation_sheet_name, taken
                        )
                    continuation = native_book.create_sheet(continuation_name)
                    if hidden_continuation:
                        continuation.sheet_state = "hidden"
                    continuation.append(list(CONTINUATION_HEADER))
                cell_id = _cell_id(sheet_name, business_row, column_index)
                note_length = utf16_length(text)
                note_digest = _sha256(text)
                row_values.append(
                    _text_cell(
                        marker_for(
                            sheet_name,
                            business_row,
                            column_index,
                            len(chunks),
                            note_length,
                            note_digest,
                            limit,
                        ),
                        WriteOnlyCell,
                        detail,
                    )
                )
                for segment_index, chunk in enumerate(chunks):
                    continuation.append(
                        [
                            CONTINUATION_FORMAT,
                            cell_id,
                            sheet_name,
                            detail_row,
                            business_row,
                            column_index,
                            column.name,
                            segment_index,
                            len(chunks),
                            utf16_length(chunk),
                            note_length,
                            _sha256(chunk),
                            note_digest,
                            _text_cell(chunk, WriteOnlyCell, continuation),
                        ]
                    )
            detail.append(row_values)

        if current_sheet is None:
            raise LongNoteWriteError("at least one record is required")
        if continuation is not None:
            _record_continuation_metadata(
                native_book, continuation_name, detail_sheet_names
            )
        try:
            _save_workbook(native_book, destination)
        except Exception:
            _discard_workbook(native_book)
            raise
        return continuation_name
    except Exception:
        _discard_workbook(native_book)
        raise


write_long_notes_stream = write_long_note_stream
save_long_note_stream = write_long_note_stream


class _SegmentRow(object):
    __slots__ = (
        "raw",
        "physical_row",
        "sheet",
        "cell_id",
        "detail_sheet",
        "detail_row",
        "business_row",
        "column_index",
        "column_name",
        "segment_index",
        "segment_count",
        "segment_length",
        "note_length",
        "segment_digest",
        "note_digest",
        "text",
        "binding",
    )

    def __init__(self, values, sheet_name, physical_row):
        self.raw = values
        self.physical_row = physical_row
        self.sheet = sheet_name
        if len(values) < len(CONTINUATION_HEADER):
            raise LongNoteIntegrityError("continuation row is too short")
        (
            format_value,
            cell_id,
            detail_sheet,
            detail_row,
            business_row,
            column_index,
            column_name,
            segment_index,
            segment_count,
            segment_length,
            note_length,
            segment_digest,
            note_digest,
            text,
        ) = values[: len(CONTINUATION_HEADER)]
        if format_value != CONTINUATION_FORMAT:
            raise LongNoteIntegrityError(
                "unknown continuation format %r" % (format_value,)
            )
        for value, label in (
            (detail_row, "detail row"),
            (business_row, "business row"),
            (column_index, "column index"),
            (segment_index, "segment index"),
            (segment_count, "segment count"),
            (segment_length, "segment length"),
            (note_length, "note length"),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise LongNoteIntegrityError("invalid %s" % label)
        if business_row < 1 or column_index < 1 or detail_row < 2:
            raise LongNoteIntegrityError("invalid continuation coordinates")
        if segment_count < 2:
            raise LongNoteIntegrityError("segment count must be at least 2")
        if segment_index < 0 or segment_index >= segment_count:
            raise LongNoteIntegrityError("segment index out of range")
        if not isinstance(cell_id, str) or len(cell_id) != 24:
            raise LongNoteIntegrityError("invalid cell id")
        if not isinstance(detail_sheet, str) or not detail_sheet:
            raise LongNoteIntegrityError("missing detail sheet name")
        if not isinstance(column_name, str):
            raise LongNoteIntegrityError("invalid column name")
        if not isinstance(text, str):
            raise LongNoteIntegrityError("segment text is not text")
        expected = _cell_id(detail_sheet, business_row, column_index)
        if cell_id != expected:
            raise LongNoteIntegrityError(
                "cell id does not match its sheet, row and column"
            )
        self.cell_id = cell_id
        self.detail_sheet = detail_sheet
        self.detail_row = detail_row
        self.business_row = business_row
        self.column_index = column_index
        self.column_name = column_name
        self.segment_index = segment_index
        self.segment_count = segment_count
        self.segment_length = segment_length
        self.note_length = note_length
        self.segment_digest = segment_digest
        self.note_digest = note_digest
        self.text = text
        self.binding = LongNoteBinding(
            detail_sheet, business_row, column_index, column_name
        )

    @property
    def location(self):
        return "continuation sheet %r row %d" % (
            self.sheet,
            self.physical_row,
        )


def _best_effort_binding(values):
    try:
        sheet_name = values[2]
        business_row = values[4]
        column_index = values[5]
        column_name = values[6] if len(values) > 6 else None
        if (
            isinstance(sheet_name, str)
            and isinstance(business_row, int)
            and not isinstance(business_row, bool)
            and isinstance(column_index, int)
            and not isinstance(column_index, bool)
        ):
            return LongNoteBinding(
                sheet_name, business_row, column_index, column_name
            )
    except (IndexError, TypeError):
        pass
    return None


def _is_continuation_header(values):
    return tuple(values[: len(CONTINUATION_HEADER)]) == CONTINUATION_HEADER


def _load_continuation(book):
    names = []
    rows = []
    issues = []
    for name in book.sheetnames:
        sheet = book[name]
        row_iterator = sheet.iter_rows(values_only=True)
        try:
            first = next(row_iterator)
        except StopIteration:
            continue
        if not _is_continuation_header(first):
            continue
        names.append(name)
        for physical_row, values in enumerate(row_iterator, 2):
            if _is_continuation_header(values):
                continue
            if all(value is None or value == "" for value in values):
                continue
            try:
                rows.append(_SegmentRow(values, name, physical_row))
            except LongNoteIntegrityError as exception:
                issues.append(
                    LongNoteIssue(
                        _best_effort_binding(values),
                        ISSUE_INTEGRITY,
                        location="continuation sheet %r row %d"
                        % (name, physical_row),
                        detail=str(exception),
                    )
                )
    return names, rows, issues


def _business_row_from_header(header, row, preferred=None):
    """Read the stable business row from a detail-sheet column.

    Returns ``None`` when the sheet has no recognisable row-id column; the
    marker or continuation data then supplies the authoritative value.
    """
    candidates = []
    if preferred is not None:
        candidates.append(preferred)
    candidates.extend(
        ("business_row", "business_row_id", "row_id", "编号", "序号")
    )
    for candidate in candidates:
        if candidate in header:
            position = header.index(candidate)
            if position < len(row):
                value = row[position]
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value > 0
                ):
                    return value
    return None


def _compact_marker_lookup(
    grouped_segments, sheet_name, physical_row, column_index
):
    for segments in grouped_segments.values():
        for segment in segments:
            if (
                segment.detail_sheet == sheet_name
                and segment.detail_row == physical_row
                and segment.column_index == column_index
            ):
                return segment.cell_id, segment
    return None


def _load_detail_sheet(
    sheet, name, grouped_segments, business_row_header=None, strict=True
):
    header = []
    rows = []
    physical_rows = []
    business_rows = []
    notes = []
    issues = []
    marker_cells = OrderedDict()
    seen_markers = set()

    for physical_row, values in enumerate(
        sheet.iter_rows(values_only=True), 1
    ):
        if not header:
            if all(value is None or value == "" for value in values):
                continue
            header = list(values)
            while header and header[-1] is None:
                header.pop()
            continue
        if all(value is None or value == "" for value in values):
            continue
        row = list(values)
        while len(row) < len(header):
            row.append(None)
        rows.append(row)
        physical_rows.append(physical_row)
        business_rows.append(
            _business_row_from_header(
                header, row, business_row_header
            )
        )
        for column_index, value in enumerate(row, 1):
            if value == COMPACT_MARKER and strict:
                found = _compact_marker_lookup(
                    grouped_segments, name, physical_row, column_index
                )
                if found is None:
                    binding = LongNoteBinding(
                        name,
                        business_rows[-1],
                        column_index,
                        _header_at(header, column_index),
                    )
                    issues.append(
                        LongNoteIssue(
                            binding,
                            ISSUE_INTEGRITY,
                            location="detail sheet %r row %d column %s"
                            % (
                                name,
                                physical_row,
                                column_letter(column_index),
                            ),
                            detail="compact marker has no continuation data",
                        )
                    )
                    continue
                cell_id, segment = found
                binding = LongNoteBinding(
                    name,
                    segment.business_row,
                    column_index,
                    _header_at(header, column_index),
                )
                if (
                    business_rows[-1] is not None
                    and business_rows[-1] != segment.business_row
                ):
                    issues.append(
                        LongNoteIssue(
                            binding,
                            ISSUE_MISPLACED,
                            segment_count=segment.segment_count,
                            location="detail sheet %r row %d column %s"
                            % (
                                name,
                                physical_row,
                                column_letter(column_index),
                            ),
                            detail="compact marker is at business row %d, "
                            "not %d"
                            % (segment.business_row, business_rows[-1]),
                        )
                    )
                    continue
                if segment.column_index != column_index:
                    issues.append(
                        LongNoteIssue(
                            binding,
                            ISSUE_MISPLACED,
                            segment_count=segment.segment_count,
                            location="detail sheet %r row %d column %s"
                            % (
                                name,
                                physical_row,
                                column_letter(column_index),
                            ),
                            detail="compact marker is not at its stored "
                            "column",
                        )
                    )
                    continue
                marker = {
                    "compact": True,
                    "cell_id": cell_id,
                    "business_row": segment.business_row,
                    "column_index": segment.column_index,
                    "segment_count": segment.segment_count,
                    "note_length": segment.note_length,
                    "note_digest": segment.note_digest,
                }
                if cell_id in seen_markers:
                    issues.append(
                        LongNoteIssue(
                            binding,
                            ISSUE_DUPLICATE,
                            segment_count=segment.segment_count,
                            location="detail sheet %r row %d column %s"
                            % (
                                name,
                                physical_row,
                                column_letter(column_index),
                            ),
                            detail="marker occurs more than once",
                        )
                    )
                    continue
                seen_markers.add(cell_id)
                marker_cells[cell_id] = (
                    binding,
                    marker,
                    row,
                    column_index,
                    physical_row,
                )
                continue
            if not is_marker(value):
                if (
                    strict
                    and isinstance(value, str)
                    and value.startswith("[[%s" % MARKER_PREFIX)
                ):
                    binding = LongNoteBinding(
                        name,
                        business_rows[-1],
                        column_index,
                        _header_at(header, column_index),
                    )
                    issues.append(
                        LongNoteIssue(
                            binding,
                            ISSUE_INTEGRITY,
                            location="detail sheet %r row %d column %s"
                            % (
                                name,
                                physical_row,
                                column_letter(column_index),
                            ),
                            detail="malformed continuation marker",
                        )
                    )
                continue
            marker = parse_marker(value)
            expected_id = _cell_id(
                name, marker["business_row"], column_index
            )
            binding = LongNoteBinding(
                name,
                marker["business_row"],
                column_index,
                _header_at(header, column_index),
            )
            if marker["cell_id"] != expected_id:
                issues.append(
                    LongNoteIssue(
                        binding,
                        ISSUE_MISPLACED,
                        segment_count=marker["segment_count"],
                        location="detail sheet %r row %d column %s"
                        % (name, physical_row, column_letter(column_index)),
                        detail="marker belongs to another original cell",
                    )
                )
                continue
            if (
                business_rows[-1] is not None
                and business_rows[-1] != marker["business_row"]
            ):
                issues.append(
                    LongNoteIssue(
                        binding,
                        ISSUE_MISPLACED,
                        segment_count=marker["segment_count"],
                        location="detail sheet %r row %d column %s"
                        % (name, physical_row, column_letter(column_index)),
                        detail="marker is not at business row %d"
                        % marker["business_row"],
                    )
                )
                continue
            if marker["cell_id"] in seen_markers:
                issues.append(
                    LongNoteIssue(
                        binding,
                        ISSUE_DUPLICATE,
                        segment_count=marker["segment_count"],
                        location="detail sheet %r row %d column %s"
                        % (name, physical_row, column_letter(column_index)),
                        detail="marker occurs more than once",
                    )
                )
                continue
            seen_markers.add(marker["cell_id"])
            marker_cells[marker["cell_id"]] = (
                binding,
                marker,
                row,
                column_index,
                physical_row,
            )

    for cell_id, (binding, marker, row, column_index, physical_row) in (
        marker_cells.items()
    ):
        note = _reassemble(
            binding,
            marker,
            grouped_segments.get(cell_id, []),
            physical_row,
            name,
        )
        notes.append(note)
        issues.extend(note.issues)
        if note.ok:
            row[column_index - 1] = note.value
    return (
        header,
        rows,
        physical_rows,
        business_rows,
        notes,
        issues,
        marker_cells,
    )


def _header_at(header, column_index):
    if column_index <= len(header):
        return header[column_index - 1]
    return None


def _reassemble(binding, marker, candidates, physical_row, sheet_name):
    count = marker["segment_count"]
    issues = []
    selected = OrderedDict()
    outside = []

    for segment in candidates:
        if segment.segment_count != count:
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_INTEGRITY,
                    segment.segment_index,
                    segment.segment_count,
                    segment.location,
                    "segment count disagrees with detail marker",
                )
            )
            continue
        if segment.note_length != marker["note_length"]:
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_INTEGRITY,
                    segment.segment_index,
                    count,
                    segment.location,
                    "note length disagrees with detail marker",
                )
            )
            continue
        if segment.note_digest != marker["note_digest"]:
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_MISPLACED,
                    segment.segment_index,
                    count,
                    segment.location,
                    "segment belongs to a different original note",
                )
            )
            continue
        if (
            segment.business_row != binding.business_row
            or segment.column_index != binding.column_index
            or segment.detail_sheet != binding.sheet_name
            or segment.column_name != binding.column_name
        ):
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_MISPLACED,
                    segment.segment_index,
                    count,
                    segment.location,
                    "segment coordinates name another original cell",
                )
            )
            continue
        if segment.segment_index in selected:
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_DUPLICATE,
                    segment.segment_index,
                    count,
                    segment.location,
                    "segment appears more than once",
                )
            )
            continue
        if segment.segment_length != utf16_length(segment.text):
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_INTEGRITY,
                    segment.segment_index,
                    count,
                    segment.location,
                    "stored segment length does not match its text",
                )
            )
            continue
        if segment.segment_digest != _sha256(segment.text):
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_INTEGRITY,
                    segment.segment_index,
                    count,
                    segment.location,
                    "segment digest does not match its text",
                )
            )
            continue
        selected[segment.segment_index] = segment

    for segment in candidates:
        if (
            segment.segment_index >= count
            and segment.segment_index not in selected
        ):
            outside.append(segment)
    for segment in outside:
        issues.append(
            LongNoteIssue(
                binding,
                ISSUE_INTEGRITY,
                segment.segment_index,
                count,
                segment.location,
                "segment index is outside the note",
            )
        )

    for segment_index in range(count):
        if segment_index not in selected:
            issues.append(
                LongNoteIssue(
                    binding,
                    ISSUE_MISSING,
                    segment_index,
                    count,
                    "detail sheet %r row %d"
                    % (sheet_name, physical_row),
                    "continuation segment is missing",
                )
            )

    partial = "".join(
        selected[index].text for index in sorted(selected)
    )
    if issues:
        return LongNoteCell(
            binding,
            marker["cell_id"],
            None,
            marker_text(marker),
            issues,
            [selected[index].segment_length for index in sorted(selected)],
            partial,
            [selected[index] for index in sorted(selected)],
        )

    texts = [selected[index].text for index in range(count)]
    value = "".join(texts)
    if any(text == "" for text in texts):
        issues.append(
            LongNoteIssue(
                binding,
                ISSUE_INTEGRITY,
                None,
                count,
                "detail sheet %r row %d" % (sheet_name, physical_row),
                "empty continuation segment",
            )
        )
    elif utf16_length(value) != marker["note_length"]:
        issues.append(
            LongNoteIssue(
                binding,
                ISSUE_MISPLACED,
                None,
                count,
                "detail sheet %r row %d" % (sheet_name, physical_row),
                "reassembled length does not match detail marker; "
                "a segment may belong to another original cell",
            )
        )
    elif _sha256(value) != marker["note_digest"]:
        issues.append(
            LongNoteIssue(
                binding,
                ISSUE_MISPLACED,
                None,
                count,
                "detail sheet %r row %d" % (sheet_name, physical_row),
                "reassembled digest does not match detail marker; "
                "a segment may belong to another original cell",
            )
        )
    if issues:
        return LongNoteCell(
            binding,
            marker["cell_id"],
            None,
            marker_text(marker),
            issues,
            [selected[index].segment_length for index in range(count)],
            value,
            [selected[index] for index in range(count)],
        )
    return LongNoteCell(
        binding,
        marker["cell_id"],
        value,
        marker_text(marker),
        [],
        [selected[index].segment_length for index in range(count)],
        None,
        [selected[index] for index in range(count)],
    )


def marker_text(marker):
    """Render marker fields into their full stored text form."""
    return "[[%s1:%s:%d:%d:%d:%d:%s]]" % (
        MARKER_PREFIX,
        marker["cell_id"],
        marker["business_row"],
        marker["column_index"],
        marker["segment_count"],
        marker["note_length"],
        marker["note_digest"],
    )


def _orphan_issues(grouped_segments, marker_cells):
    issues = []
    for cell_id, segments in grouped_segments.items():
        if cell_id in marker_cells:
            continue
        first = segments[0]
        for segment in segments:
            issues.append(
                LongNoteIssue(
                    first.binding,
                    ISSUE_MISPLACED,
                    segment.segment_index,
                    segment.segment_count,
                    segment.location,
                    "continuation has no matching detail marker",
                )
            )
    return issues


def read_long_notes(
    source, sheet_name=None, business_row_header=None
):
    """Read a saved workbook and reassemble its long notes.

    ``source`` may be a path, a binary stream, raw bytes, or an
    :class:`openpyxl` workbook.  ``sheet_name`` optionally limits reading to
    one detail sheet.  ``business_row_header`` names a detail-sheet column
    holding the stable business row when it is not named ``business_row``.
    The return value is a :class:`LongNoteReport`; one damaged note never
    prevents other cells or sheets from being delivered.
    """
    import openpyxl

    if hasattr(source, "sheetnames"):
        book = source
        owns_book = False
    else:
        if isinstance(source, (bytes, bytearray)):
            source = BytesIO(source)
        elif hasattr(source, "seek"):
            try:
                source.seek(0)
            except (OSError, ValueError):
                pass
        book = openpyxl.load_workbook(source, data_only=False)
        owns_book = True
    try:
        continuation_names, segment_rows, load_issues = (
            _load_continuation_names(book)
        )
        grouped = OrderedDict()
        for segment in segment_rows:
            grouped.setdefault(segment.cell_id, []).append(segment)

        if sheet_name is not None:
            if sheet_name not in book.sheetnames:
                raise LongNoteError("no worksheet named %r" % sheet_name)
            detail_names = [sheet_name]
        else:
            continuation_set = set(continuation_names)
            detail_names = [
                name
                for name in book.sheetnames
                if name not in continuation_set
            ]

        sheets = OrderedDict()
        results = []
        issues = list(load_issues)
        all_marker_cells = {}
        for name in detail_names:
            (
                header,
                rows,
                physical_rows,
                business_rows,
                notes,
                sheet_issues,
                marker_cells,
            ) = _load_detail_sheet(
                book[name],
                name,
                grouped,
                business_row_header,
                strict=bool(grouped),
            )
            sheets[name] = LongNoteSheet(
                name,
                header,
                rows,
                notes,
                sheet_issues,
                physical_rows,
                business_rows,
            )
            results.extend(notes)
            issues.extend(sheet_issues)
            all_marker_cells.update(marker_cells)
        issues.extend(_orphan_issues(grouped, all_marker_cells))
        return LongNoteReport(
            sheets, results, issues, continuation_names
        )
    finally:
        if owns_book:
            book.close()


load_long_notes = read_long_notes


def read_long_note_at(
    source,
    sheet_name,
    business_row,
    column,
    business_row_header=None,
):
    """Convenience helper that returns one original note cell."""
    report = read_long_notes(
        source,
        sheet_name=sheet_name,
        business_row_header=business_row_header,
    )
    return report.note(sheet_name, business_row, column)


def describe_issue(issue):
    """Return a deterministic, human-readable diagnostic."""
    if issue.binding is None:
        where = "unknown original cell"
    else:
        binding = issue.binding
        column = (
            binding.column_name
            if binding.column_name
            else column_letter(binding.column_index)
        )
        where = "%s row %s column %s" % (
            binding.sheet_name,
            binding.business_row,
            column,
        )
    parts = [where, issue.reason]
    if issue.segment_index is not None:
        parts.append(
            "segment %d of %s" % (issue.segment_index, issue.segment_count)
        )
    if issue.location:
        parts.append("at %s" % issue.location)
    if issue.detail:
        parts.append(issue.detail)
    return ": ".join(parts)
