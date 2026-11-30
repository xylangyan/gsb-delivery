"""
pyexcel_xlsx.intake
~~~~~~~~~~~~~~~~~~~

Offline intake checks for list-style data validations in a local xlsx file.

The reader in :mod:`pyexcel_xlsx.xlsxr` exposes cell values only.  A value
that was pasted into a column therefore bypasses the drop-down Excel shows
to a human.  :func:`check_intake` re-reads the workbook, collects the data
validations that cover a named detail range, and reports a verdict for
every detail cell that is covered by at least one declaration.

Supported list sources are:

* an inline formula such as ``"通过,返工"``;
* a single worksheet range such as ``Words!$A$1:$A$2``;
* a worksheet or workbook scoped name that points to such a range.

Candidate cells are compared by their original text.  A hidden worksheet
may hold the word list; the check does not skip hidden sheets when it
resolves names.

Anything else that is declared over a detail cell -- another validation
type, an external target, a multi-area target, a name that does not point
at a range in this workbook, or a candidate range that contains a formula
-- is reported as ``needs_review`` together with the declaration that
could not be read.  Such a declaration does not stop the other detail
cells from being checked.

Names are resolved with Excel scope rules: a worksheet scoped definition
wins over a workbook scoped definition with the same name.
"""

import re
from collections import namedtuple
from io import BytesIO

from openpyxl import load_workbook
from openpyxl.utils.cell import (
    column_index_from_string,
    get_column_letter,
    range_boundaries,
)

STATUS_ACCEPTED = "accepted"
STATUS_REJECTED = "rejected"
STATUS_NEEDS_REVIEW = "needs_review"

_MAX_COLUMN = 16384
_MAX_ROW = 1048576
_MAX_NAME_DEPTH = 10

_NAME = re.compile(r"^[A-Za-z_\\][A-Za-z0-9_.\\]*$")
_LITERAL = re.compile(r'^"(?P<body>(?:[^"]|"")*)"$')
_LOCAL_RANGE = re.compile(
    r"^(?P<cells>\$?[A-Za-z]{1,3}\$?\d+"
    r"(?::\$?[A-Za-z]{1,3}\$?\d+)?)$"
)
_SHEET_RANGE = re.compile(
    r"^(?:(?:'(?P<quoted>(?:[^']|'')*)')|(?P<plain>[^'!]+))!"
    r"(?P<cells>\$?[A-Za-z]{1,3}\$?\d+"
    r"(?::\$?[A-Za-z]{1,3}\$?\d+)?)$"
)
_COORDINATE = re.compile(r"^([A-Za-z]+)(\d+)$")
_FIELD_ORDER = ("sheet", "cell", "value", "status", "sources", "reasons")

_STATUS_ALIASES = {
    "accepted": STATUS_ACCEPTED,
    "accept": STATUS_ACCEPTED,
    "ok": STATUS_ACCEPTED,
    "pass": STATUS_ACCEPTED,
    "passed": STATUS_ACCEPTED,
    "valid": STATUS_ACCEPTED,
    "收": STATUS_ACCEPTED,
    "通过": STATUS_ACCEPTED,
    "接受": STATUS_ACCEPTED,
    "rejected": STATUS_REJECTED,
    "reject": STATUS_REJECTED,
    "failed": STATUS_REJECTED,
    "fail": STATUS_REJECTED,
    "invalid": STATUS_REJECTED,
    "refused": STATUS_REJECTED,
    "不收": STATUS_REJECTED,
    "拒收": STATUS_REJECTED,
    "拒绝": STATUS_REJECTED,
    "needs_review": STATUS_NEEDS_REVIEW,
    "needsreview": STATUS_NEEDS_REVIEW,
    "review": STATUS_NEEDS_REVIEW,
    "review_required": STATUS_NEEDS_REVIEW,
    "manual_review": STATUS_NEEDS_REVIEW,
    "pending": STATUS_NEEDS_REVIEW,
    "manual": STATUS_NEEDS_REVIEW,
    "unsupported": STATUS_NEEDS_REVIEW,
    "待核": STATUS_NEEDS_REVIEW,
    "待复核": STATUS_NEEDS_REVIEW,
    "人工复核": STATUS_NEEDS_REVIEW,
    "需复核": STATUS_NEEDS_REVIEW,
}

SkippedRow = namedtuple("SkippedRow", ["sheet", "cell"])
SkippedRow.__doc__ = "A hidden detail cell omitted from the output."


def _status_value(value):
    text = str(value).strip()
    key = text.lower().replace("-", "_").replace(" ", "_")
    return _STATUS_ALIASES.get(key, text)


class Status(str):
    """A verdict that also compares equal to its common aliases.

    The canonical spellings are ``accepted``, ``rejected`` and
    ``needs_review``.  ``通过``/``收``, ``拒收``/``不收`` and ``待核`` are
    understood when comparing.
    """

    def __new__(cls, value):
        return str.__new__(cls, _status_value(value))

    @property
    def value(self):
        """Return the canonical lower-case spelling."""
        return str(self)

    def __eq__(self, other):
        if isinstance(other, str):
            return str(self) == _status_value(other)
        return NotImplemented

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return str.__hash__(self)


def _quote_sheet(title):
    if title is None:
        return None
    if re.match(r"^[^\W\d][\w.]*$", title, re.UNICODE) and not re.match(
        r"^[A-Za-z]{1,3}\d+$", title
    ):
        return title
    return "'%s'" % title.replace("'", "''")


def _split_sheet_range(text):
    match = _SHEET_RANGE.match(text)
    if match is None:
        return None, text
    owner = match.group("quoted")
    if owner is not None:
        return owner.replace("''", "'"), match.group("cells")
    return match.group("plain"), match.group("cells")


def _bounded_range(cell_range):
    """Return bounds with an absent edge replaced by the sheet limit."""
    min_col, min_row, max_col, max_row = range_boundaries(
        cell_range.replace("$", "")
    )
    return (
        min_col if min_col is not None else 1,
        min_row if min_row is not None else 1,
        max_col if max_col is not None else _MAX_COLUMN,
        max_row if max_row is not None else _MAX_ROW,
    )


def _finite_bounds(cell_range):
    min_col, min_row, max_col, max_row = range_boundaries(
        cell_range.replace("$", "")
    )
    if any(
        bound is None for bound in (min_col, min_row, max_col, max_row)
    ):
        return None
    return (min_col, min_row, max_col, max_row)


def _range_contains(bounds, row, column):
    min_col, min_row, max_col, max_row = bounds
    return min_col <= column <= max_col and min_row <= row <= max_row


def _intersect(left, right):
    min_col = max(left[0], right[0])
    min_row = max(left[1], right[1])
    max_col = min(left[2], right[2])
    max_row = min(left[3], right[3])
    if min_col > max_col or min_row > max_row:
        return None
    return (min_col, min_row, max_col, max_row)


def _iter_cells(bounds):
    min_col, min_row, max_col, max_row = bounds
    for row in range(min_row, max_row + 1):
        for column in range(min_col, max_col + 1):
            yield row, column


def _coordinate_text(row, column):
    return "%s%s" % (get_column_letter(column), row)


def _cell_sort_key(coordinate):
    match = _COORDINATE.match(coordinate)
    if match is None:
        return (0, 0)
    return (int(match.group(2)), column_index_from_string(match.group(1)))


def _format_target(target):
    sheet_title, cell_range = target
    return "%s!%s" % (_quote_sheet(sheet_title), cell_range)


def _is_blank(value):
    return value is None or (isinstance(value, str) and value == "")


class RuleSource(str):
    """The declaration that took part in judging one detail cell.

    The string form is the declaration position, for example
    ``甲页!D2:D10``.  Descriptive fields are available as attributes and
    through mapping access: ``sheet``, ``cell``, ``position``, ``kind``,
    ``formula``, ``allow_blank``, plus the resolved ``scope``, ``name``,
    ``target`` and ``candidates`` when they apply.
    """

    def __new__(cls, declaration, details=None):
        return str.__new__(cls, declaration.position)

    def __init__(self, declaration, details=None):
        self.declaration = declaration
        self.sheet = declaration.sheet
        self.cell = declaration.cell
        self.kind = declaration.kind
        self.formula = declaration.formula
        self.allow_blank = declaration.allow_blank
        self.position = declaration.position
        self.details = dict(details or {})

    @property
    def scope(self):
        """``workbook`` or ``sheet`` for a name source, else ``None``."""
        return self.details.get("scope")

    @property
    def name(self):
        """The name used by the declaration, if any."""
        return self.details.get("name")

    @property
    def target(self):
        """The resolved candidate range, if any."""
        return self.details.get("target")

    @property
    def candidates(self):
        """The resolved candidate texts, if any."""
        return self.details.get("candidates")

    @property
    def supported(self):
        """Whether this declaration could be read by the intake check."""
        return self.details.get("supported", True)

    @property
    def reason(self):
        """Why the declaration could not be read, if it could not."""
        return self.details.get("reason")

    def __repr__(self):
        return "RuleSource(%r)" % str(self)

    def __eq__(self, other):
        if isinstance(other, RuleSource):
            return self.to_dict() == other.to_dict()
        if isinstance(other, str):
            return str.__eq__(self, other)
        return NotImplemented

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return str.__hash__(self)

    def __getitem__(self, key):
        if isinstance(key, str):
            return self.to_dict()[key]
        return str.__getitem__(self, key)

    def get(self, key, default=None):
        """Return one of the descriptive fields."""
        return self.to_dict().get(key, default)

    def keys(self):
        """Return the descriptive field names."""
        return self.to_dict().keys()

    def to_dict(self):
        """Return a plain dictionary describing the declaration."""
        result = {
            "sheet": self.sheet,
            "cell": self.cell,
            "position": self.position,
            "kind": self.kind,
            "formula": self.formula,
            "allow_blank": self.allow_blank,
        }
        result.update(self.details)
        return result


class Declaration(object):
    """A data-validation declaration on one worksheet range."""

    def __init__(self, sheet, cell, kind, formula, allow_blank, bounds):
        self.sheet = sheet
        self.cell = cell
        self.kind = kind
        self.formula = formula
        self.allow_blank = allow_blank
        self.bounds = bounds

    @property
    def position(self):
        """The declaration position in A1 notation."""
        return "%s!%s" % (_quote_sheet(self.sheet), self.cell)

    def __repr__(self):
        return "Declaration(%r, %r, %r)" % (
            self.position,
            self.kind,
            self.formula,
        )


class Feedback(object):
    """One intake verdict for one original detail cell.

    ``sheet``     the worksheet name as stored in the file.
    ``cell``      the original A1-style coordinate, before hidden rows are
                  omitted.
    ``value``     the raw cell value.
    ``status``    ``accepted``, ``rejected`` or ``needs_review``.
    ``sources``   the declarations that took part, in workbook order.
    ``reasons``   human readable explanations.  A cell can be rejected by
                  more than one rule.
    ``hidden``    whether the row is hidden in the workbook.
    """

    def __init__(self, sheet, cell, value, status, sources, reasons, hidden):
        self.sheet = sheet
        self.cell = cell
        self.value = value
        self.status = Status(status)
        self.sources = list(sources)
        self.reasons = list(reasons)
        self.hidden = bool(hidden)

    @property
    def accepted(self):
        """Whether the cell can be taken in."""
        return self.status == STATUS_ACCEPTED

    @property
    def rejected(self):
        """Whether the cell cannot be taken in."""
        return self.status == STATUS_REJECTED

    @property
    def needs_review(self):
        """Whether the cell has to be checked by a human."""
        return self.status == STATUS_NEEDS_REVIEW

    @property
    def ok(self):
        """Whether the cell was not rejected."""
        return self.status != STATUS_REJECTED

    @property
    def original(self):
        """Alias for ``value``."""
        return self.value

    @property
    def original_value(self):
        """Alias for ``value``."""
        return self.value

    @property
    def value_text(self):
        """The original value as text, without changing its type."""
        return "" if self.value is None else str(self.value)

    @property
    def original_cell(self):
        """Alias for ``cell`` (the original coordinate)."""
        return self.cell

    @property
    def original_coordinate(self):
        """Alias for ``cell`` (the original coordinate)."""
        return self.cell

    @property
    def sheet_name(self):
        """Alias for ``sheet``."""
        return self.sheet

    @property
    def worksheet(self):
        """Alias for ``sheet``."""
        return self.sheet

    @property
    def coordinate(self):
        """Alias for ``cell``."""
        return self.cell

    @property
    def address(self):
        """Alias for ``cell``."""
        return self.cell

    @property
    def rule_sources(self):
        """Alias for ``sources``."""
        return self.sources

    @property
    def rules(self):
        """Alias for ``sources``."""
        return self.sources

    @property
    def source(self):
        """The single rule source, or the list when there are several."""
        if len(self.sources) == 1:
            return self.sources[0]
        return self.sources

    @property
    def declaration_positions(self):
        """The positions of all declarations that took part."""
        return [source.position for source in self.sources]

    @property
    def review_positions(self):
        """The positions of declarations that could not be read."""
        return [
            source.position
            for source in self.sources
            if not source.supported
        ]

    def __getitem__(self, key):
        return self.get(key)

    def get(self, key, default=None):
        """Return one of the feedback fields."""
        fields = self.to_dict()
        if key in fields:
            return fields[key]
        aliases = {
            "sheet_name": self.sheet,
            "worksheet": self.sheet,
            "coordinate": self.cell,
            "address": self.cell,
            "original_cell": self.cell,
            "original_coordinate": self.cell,
            "original_value": self.value,
            "original": self.value,
            "verdict": self.status,
            "rule_sources": self.sources,
            "rules": self.sources,
            "source": self.source,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "needs_review": self.needs_review,
            "is_hidden": self.hidden,
            "declaration_positions": self.declaration_positions,
            "review_positions": self.review_positions,
        }
        return aliases.get(key, default)

    def keys(self):
        """Return the documented field names."""
        return self.to_dict().keys()

    def to_dict(self):
        """Return a plain dictionary with the documented field names."""
        return {
            "sheet": self.sheet,
            "cell": self.cell,
            "value": self.value,
            "status": self.status,
            "sources": self.sources,
            "reasons": self.reasons,
            "hidden": self.hidden,
        }

    as_dict = to_dict

    def __eq__(self, other):
        if isinstance(other, Feedback):
            return (
                self.sheet,
                self.cell,
                self.value,
                str(self.status),
            ) == (
                other.sheet,
                other.cell,
                other.value,
                str(other.status),
            )
        if isinstance(other, dict):
            for key, expected in other.items():
                actual = self.get(key, _MISSING)
                if actual is _MISSING or actual != expected:
                    return False
            return True
        if isinstance(other, (list, tuple)):
            expected = tuple(other)
            values = tuple(self.to_dict()[key] for key in _FIELD_ORDER)
            if len(expected) == len(values):
                return values == expected
            if len(expected) <= 4:
                return values[: len(expected)] == expected
            return False
        return NotImplemented

    def __hash__(self):
        return hash((self.sheet, self.cell, self.value, str(self.status)))

    def __repr__(self):
        return (
            "Feedback(sheet=%r, cell=%r, value=%r, status=%r)"
            % (self.sheet, self.cell, self.value, str(self.status))
        )


_MISSING = object()


class IntakeReport(list):
    """All feedback from an intake check, one item per checked cell.

    ``skipped_rows`` records the hidden cells that were omitted from the
    output.  A coordinate can be looked up directly with
    ``report["甲页!D2"]`` or ``report[("甲页", "D2")]``.
    """

    def __init__(self, feedback=(), skipped_rows=()):
        super().__init__(feedback)
        self.skipped_rows = list(skipped_rows)

    @property
    def checked(self):
        """Alias for the feedback list."""
        return list(self)

    @property
    def all(self):
        """Alias for the feedback list."""
        return list(self)

    @property
    def feedback(self):
        """Alias for the feedback list."""
        return list(self)

    @property
    def rows(self):
        """Alias for the feedback list."""
        return list(self)

    @property
    def problems(self):
        """The cells that were rejected or left for review."""
        return [
            item for item in self if item.status != STATUS_ACCEPTED
        ]

    @property
    def issues(self):
        """Alias for :attr:`problems`."""
        return self.problems

    @property
    def ok(self):
        """Whether no cell was rejected or left for review."""
        return not self.problems

    @property
    def valid(self):
        """Alias for :attr:`ok`."""
        return self.ok

    @property
    def accepted(self):
        """Return only accepted items."""
        return [item for item in self if item.status == STATUS_ACCEPTED]

    @property
    def rejected(self):
        """Return only rejected items."""
        return [item for item in self if item.status == STATUS_REJECTED]

    @property
    def needs_review(self):
        """Return only items that have to be checked by a human."""
        return [item for item in self if item.status == STATUS_NEEDS_REVIEW]

    @property
    def skipped(self):
        """Alias for ``skipped_rows``."""
        return self.skipped_rows

    def by_cell(self, sheet_name, coordinate):
        """Return the feedback items for one original coordinate."""
        return [
            item
            for item in self
            if item.sheet == sheet_name and item.cell == coordinate
        ]

    def get_for(self, sheet_name, coordinate):
        """Return one feedback item for a coordinate, if present."""
        matches = self.by_cell(sheet_name, coordinate)
        return matches[0] if matches else None

    def by_sheet(self, sheet_name):
        """Return the feedback items for one worksheet."""
        return [item for item in self if item.sheet == sheet_name]

    def as_dicts(self):
        """Return the whole report as plain dictionaries."""
        return [item.to_dict() for item in self]

    def to_dict(self):
        """Return a mapping from ``"sheet!cell"`` to a feedback dict."""
        return {
            "%s!%s" % (item.sheet, item.cell): item.to_dict()
            for item in self
        }

    def __getitem__(self, key):
        if isinstance(key, (slice, int)):
            return list.__getitem__(self, key)
        if isinstance(key, tuple) and len(key) == 2:
            return self.get_for(key[0], key[1])
        if isinstance(key, str) and "!" in key:
            owner, _, coordinate = key.rpartition("!")
            range_owner = _split_sheet_range(key)[0]
            if range_owner is not None:
                owner = range_owner
            return self.get_for(owner, coordinate)
        return list.__getitem__(self, key)


class _Rule(object):
    """A list rule already turned into candidates or a review marker."""

    def __init__(self, declaration, candidates, review_reason, details=None):
        self.declaration = declaration
        self.candidates = candidates
        self.review_reason = review_reason
        self.details = dict(details or {})
        self.details.setdefault("supported", review_reason is None)
        if review_reason is not None:
            self.details.setdefault("reason", review_reason)

    @property
    def supported(self):
        return self.review_reason is None

    def allows(self, value):
        if self.candidates is None:
            return False
        if value in self.candidates:
            return True
        # Matching follows the original text, so 1 and "1" meet.
        text = str(value)
        return any(str(candidate) == text for candidate in self.candidates)


class _NameResolver(object):
    """Resolve Excel names using workbook and worksheet scope rules."""

    def __init__(self, workbook):
        self.workbook = workbook
        self.workbook_names = {}
        self.sheet_names = {}
        self.sheet_lookup = {}
        for sheet in workbook.worksheets:
            self.sheet_lookup[sheet.title.lower()] = sheet.title
        for name, definition in workbook.defined_names.items():
            if definition.localSheetId is None:
                self.workbook_names[name.lower()] = definition
        for sheet in workbook.worksheets:
            local = {}
            for name, definition in sheet.defined_names.items():
                local[name.lower()] = definition
            self.sheet_names[sheet.title] = local

    def canonical_sheet(self, title):
        """Return the stored sheet title for a case-insensitive name."""
        if title is None:
            return None
        return self.sheet_lookup.get(title.lower(), title)

    def resolve(self, sheet_title, name, depth=0):
        """Return ``(scope, definition)`` visible from ``sheet_title``.

        A worksheet scoped definition wins over a workbook scoped one
        with the same name, matching Excel lookup rules.
        """
        local = self.sheet_names.get(sheet_title, {})
        if name.lower() in local:
            return "sheet", local[name.lower()]
        if name.lower() in self.workbook_names:
            return "workbook", self.workbook_names[name.lower()]
        return None, None

    def resolve_target(self, sheet_title, name, depth=0):
        """Return ``(target_sheet, target_range)`` for a name.

        Returns ``(None, reason)`` when the name cannot be turned into a
        single range in this workbook.
        """
        if depth > _MAX_NAME_DEPTH:
            return None, "name chain is too deep"
        scope, definition = self.resolve(sheet_title, name)
        if definition is None:
            return None, "unknown name: %s" % name
        if definition.is_external:
            return None, "external workbook target is not supported"
        text = (definition.attr_text or "").strip()
        if text.startswith("="):
            text = text[1:].strip()
        owner, cells = _split_sheet_range(text)
        if owner is not None:
            owner = self.canonical_sheet(owner)
            return (owner, cells), None
        if _LOCAL_RANGE.match(text):
            if scope == "sheet":
                return (sheet_title, text), None
            local_id = definition.localSheetId
            if local_id is not None and local_id < len(
                self.workbook.worksheets
            ):
                return (
                    self.workbook.worksheets[local_id].title,
                    text,
                ), None
            return (sheet_title, text), None
        if _NAME.match(text):
            return self.resolve_target(sheet_title, text, depth + 1)
        try:
            if definition.type != "RANGE":
                return None, "name does not point at a single range"
            destinations = list(definition.destinations)
        except ValueError:
            return None, "name does not point at a single range"
        if len(destinations) != 1:
            return None, "name does not point at a single range"
        target_sheet, target_range = destinations[0]
        return (
            self.canonical_sheet(target_sheet),
            target_range,
        ), None


class _IntakeChecker(object):
    def __init__(
        self,
        formula_workbook,
        value_workbook,
        detail_entries,
        skip_hidden_rows,
    ):
        self.formula_workbook = formula_workbook
        self.workbook = value_workbook
        self.detail_entries = detail_entries
        self.skip_hidden_rows = skip_hidden_rows
        self.names = _NameResolver(formula_workbook)
        self._declarations = {}
        self._rule_cache = {}

    def _sheet_declarations(self, sheet_title):
        if sheet_title in self._declarations:
            return self._declarations[sheet_title]
        declarations = []
        sheet = self.formula_workbook[sheet_title]
        for validation in sheet.data_validations.dataValidation:
            formula = validation.formula1
            ranges = getattr(validation.sqref, "ranges", None)
            if ranges is not None:
                cell_ranges = [str(item) for item in ranges]
            else:
                cell_ranges = str(validation.sqref).split()
            for cell_range in cell_ranges:
                if not cell_range:
                    continue
                try:
                    bounds = _bounded_range(cell_range)
                except ValueError:
                    continue
                declarations.append(
                    Declaration(
                        sheet=sheet_title,
                        cell=cell_range,
                        kind=validation.type,
                        formula=formula,
                        allow_blank=bool(validation.allow_blank),
                        bounds=bounds,
                    )
                )
        self._declarations[sheet_title] = declarations
        return declarations

    def _applicable_rules(self, sheet_title, row, column):
        rules = []
        seen = set()
        for declaration in self._sheet_declarations(sheet_title):
            if not _range_contains(declaration.bounds, row, column):
                continue
            marker = (
                declaration.cell,
                declaration.kind,
                declaration.formula,
                declaration.allow_blank,
            )
            if marker in seen:
                continue
            seen.add(marker)
            rules.append(self._compile(declaration))
        return rules

    def _compile(self, declaration):
        cache_key = (
            declaration.sheet,
            declaration.kind,
            declaration.formula,
            declaration.allow_blank,
        )
        if cache_key in self._rule_cache:
            return self._rule_cache[cache_key]
        if declaration.kind != "list":
            rule = _Rule(
                declaration,
                None,
                "validation type %r is not supported"
                % (declaration.kind,),
                {"kind": declaration.kind or "validation"},
            )
        else:
            candidates, reason, details = self._resolve_formula(
                declaration.sheet, declaration.formula
            )
            rule = _Rule(declaration, candidates, reason, details)
        self._rule_cache[cache_key] = rule
        return rule

    def _resolve_formula(self, sheet_title, formula):
        text = (formula or "").strip()
        if not text:
            return (
                None,
                "list validation has no formula",
                {"kind": "list"},
            )
        if text.startswith("="):
            text = text[1:].strip()
        literal = _LITERAL.match(text)
        if literal is not None:
            body = literal.group("body").replace('""', '"')
            return (
                [item for item in body.split(",")],
                None,
                {"kind": "literal", "text": body},
            )
        target = self._parse_range_formula(text, sheet_title)
        if target is not None:
            return self._candidates_from_target(
                target,
                text,
                {
                    "kind": "range",
                    "target": _format_target(target),
                },
            )
        if _NAME.match(text):
            return self._resolve_name(sheet_title, text)
        return (
            None,
            "list validation formula is not a single range",
            {"kind": "formula", "text": text},
        )

    @staticmethod
    def _parse_range_formula(text, default_sheet):
        owner, cells = _split_sheet_range(text)
        if owner is not None:
            return owner, cells
        if _LOCAL_RANGE.match(text):
            return default_sheet, text
        return None

    def _resolve_name(self, sheet_title, name):
        details = {"kind": "name", "name": name}
        scope, definition = self.names.resolve(sheet_title, name)
        if definition is not None:
            details["scope"] = scope
            details["attr_text"] = definition.attr_text
        target, reason = self.names.resolve_target(sheet_title, name)
        if target is None:
            details["target"] = None
            return (
                None,
                self._unsupported(reason, _name_text(definition, name)),
                details,
            )
        details["target"] = _format_target(target)
        return self._candidates_from_target(
            target,
            _name_text(definition, name),
            details,
        )

    def _candidates_from_target(self, target, formula, details):
        target_sheet, target_range = target
        if target_sheet is None:
            return (
                None,
                self._unsupported(
                    "list validation target is not a single range", formula
                ),
                details,
            )
        if target_sheet not in self.formula_workbook.sheetnames:
            return (
                None,
                self._unsupported(
                    "list validation target is not in this workbook", formula
                ),
                details,
            )
        try:
            bounds = _finite_bounds(target_range)
        except ValueError:
            bounds = None
        if bounds is None:
            return (
                None,
                self._unsupported(
                    "list validation target is not a bounded single range",
                    formula,
                ),
                details,
            )
        worksheet = self.formula_workbook[target_sheet]
        candidates = []
        for row, column in _iter_cells(bounds):
            cell = worksheet.cell(row=row, column=column)
            if cell.data_type == "f" or (
                isinstance(cell.value, str)
                and cell.value.startswith("=")
            ):
                return (
                    None,
                    self._unsupported(
                        "candidate range contains a formula", formula
                    ),
                    details,
                )
            if cell.data_type == "e":
                return (
                    None,
                    self._unsupported(
                        "candidate range contains an error value", formula
                    ),
                    details,
                )
            if not _is_blank(cell.value):
                candidates.append(cell.value)
        details["candidates"] = list(candidates)
        return candidates, None, details

    @staticmethod
    def _unsupported(reason, formula):
        return "%s: %s" % (reason, formula)

    def _detail_keys(self):
        keys = []
        seen = set()
        for sheet_title, bounds in self.detail_entries:
            declarations = self._sheet_declarations(sheet_title)
            for declaration in declarations:
                overlap = _intersect(bounds, declaration.bounds)
                if overlap is None:
                    continue
                for row, column in _iter_cells(overlap):
                    key = (sheet_title, row, column)
                    if key in seen:
                        continue
                    seen.add(key)
                    keys.append(key)
        return keys

    @staticmethod
    def _is_hidden(worksheet, row):
        dimension = worksheet.row_dimensions.get(row)
        return bool(dimension is not None and dimension.hidden)

    def check(self):
        feedback = []
        skipped = []
        for sheet_title, row, column in self._detail_keys():
            worksheet = self.workbook[sheet_title]
            coordinate = _coordinate_text(row, column)
            hidden = self._is_hidden(worksheet, row)
            if hidden and self.skip_hidden_rows:
                skipped.append(SkippedRow(sheet_title, coordinate))
                continue
            rules = self._applicable_rules(sheet_title, row, column)
            if not rules:
                continue
            value = worksheet.cell(row=row, column=column).value
            feedback.append(
                self._judge(sheet_title, coordinate, value, hidden, rules)
            )
        feedback.sort(
            key=lambda item: (
                self.workbook.sheetnames.index(item.sheet),
                _cell_sort_key(item.cell),
            )
        )
        return IntakeReport(feedback, skipped)

    def _judge(self, sheet_title, coordinate, value, hidden, rules):
        sources = []
        reasons = []
        review_reasons = []
        seen_sources = set()
        blank = _is_blank(value)
        rejected = False
        for rule in rules:
            source = RuleSource(rule.declaration, rule.details)
            marker = (
                source.sheet,
                source.cell,
                source.kind,
                source.formula,
                source.allow_blank,
            )
            if marker not in seen_sources:
                seen_sources.add(marker)
                sources.append(source)
            if not rule.supported:
                review_reasons.append(
                    "%s: %s" % (source.position, rule.review_reason)
                )
                continue
            if blank:
                if not rule.declaration.allow_blank:
                    rejected = True
                    reasons.append(
                        "%s does not allow a blank cell" % source.position
                    )
                continue
            if not rule.allows(value):
                rejected = True
                reasons.append(
                    "%s does not allow %r" % (source.position, value)
                )
        if review_reasons:
            status = STATUS_NEEDS_REVIEW
            reasons = review_reasons + reasons
        elif rejected:
            status = STATUS_REJECTED
        else:
            status = STATUS_ACCEPTED
        return Feedback(
            sheet=sheet_title,
            cell=coordinate,
            value=value,
            status=status,
            sources=sources,
            reasons=reasons,
            hidden=hidden,
        )


def _name_text(definition, fallback):
    if definition is None:
        return fallback
    return definition.attr_text or fallback


def _normalise_detail_entries(workbook, detail_range, sheet_name):
    """Return a list of ``(sheet_title, bounds)`` entries."""
    if detail_range is None:
        raise ValueError("a detail cell range is required")
    if isinstance(detail_range, dict):
        items = list(detail_range.items())
    elif isinstance(detail_range, (list, tuple)) and len(detail_range) == 2:
        first, second = detail_range
        if (
            isinstance(first, str)
            and isinstance(second, str)
            and not _looks_like_range(first)
            and _looks_like_range(second)
        ):
            items = [(first, second)]
        else:
            items = [(sheet_name, detail_range)]
    elif isinstance(detail_range, (list, tuple)):
        items = [(sheet_name, detail_range)]
    else:
        items = [(sheet_name, detail_range)]

    entries = []
    for owner, value in items:
        value_owner = owner
        ranges = [value] if isinstance(value, str) else list(value)
        for item in ranges:
            range_owner = value_owner
            cell_range = item
            if isinstance(item, (list, tuple)) and len(item) == 2:
                range_owner, cell_range = item
            if not isinstance(cell_range, str):
                raise ValueError("detail range must be a string")
            if "!" in cell_range:
                parsed_owner, cell_range = _split_sheet_range(cell_range)
                if parsed_owner is not None:
                    range_owner = parsed_owner
            entries.append((range_owner, _bounded_range(cell_range)))
    return entries


def _expand_detail_entries(workbook, entries):
    lookup = {
        sheet.title.lower(): sheet.title for sheet in workbook.worksheets
    }
    expanded = []
    seen = set()
    for sheet_title, bounds in entries:
        if sheet_title is None:
            sheets = list(workbook.sheetnames)
        else:
            canonical = lookup.get(str(sheet_title).lower())
            if canonical is None:
                raise KeyError("worksheet not found: %s" % sheet_title)
            sheets = [canonical]
        for title in sheets:
            key = (title, bounds)
            if key in seen:
                continue
            seen.add(key)
            expanded.append(key)
    return expanded


def _looks_like_range(value):
    if not isinstance(value, str):
        return False
    if "!" in value or ":" in value:
        return True
    return bool(_LOCAL_RANGE.match(value))


def _take_option(options, names, default=None):
    for name in names:
        if name in options:
            return options.pop(name)
    return default


_BENIGN_OPTIONS = {
    "library",
    "file_type",
    "force_file_type",
    "encoding",
    "encoding_override",
    "skip_hidden_sheets",
    "detect_merged_cells",
}

_DETAIL_OPTIONS = (
    "detail_range",
    "cell_range",
    "detail_cells",
    "range",
    "range_",
    "area",
    "target",
    "target_range",
    "detail",
    "cells",
)
_SHEET_OPTIONS = ("sheet_name", "sheet", "worksheet_name", "worksheet")
_FILE_OPTIONS = ("filename", "path", "file")
_SKIP_OPTIONS = (
    "skip_hidden_rows",
    "skip_hidden",
    "skip_hidden_row_and_column",
    "skip_hidden_row",
    "omit_hidden_rows",
    "omit_hidden",
    "exclude_hidden_rows",
)
_INCLUDE_OPTIONS = (
    "include_hidden_rows",
    "include_hidden",
    "keep_hidden_rows",
    "keep_hidden",
)
_DATA_ONLY_OPTIONS = (
    "data_only",
    "cached_values",
    "use_cached_values",
)


def _parse_positional(values, workbook):
    """Sort positional arguments into (detail ranges, sheet, flags)."""
    detail_ranges = []
    sheet_name = None
    skip_hidden_rows = None
    data_only = None
    seen_bool = 0
    sheet_titles = {title.lower() for title in workbook.sheetnames}
    for value in values:
        if isinstance(value, bool):
            seen_bool += 1
            if seen_bool == 1:
                skip_hidden_rows = value
            elif seen_bool == 2:
                data_only = value
            continue
        if isinstance(value, str):
            if _looks_like_range(value):
                detail_ranges.append(value)
            elif value.lower() in sheet_titles:
                sheet_name = value
            elif sheet_name is None and not _looks_like_range(value):
                sheet_name = value
            else:
                detail_ranges.append(value)
            continue
        detail_ranges.append(value)
    return detail_ranges, sheet_name, skip_hidden_rows, data_only


def _read_source(file_name, data_only):
    """Load a workbook from a file name or an in-memory xlsx document."""
    return load_workbook(
        filename=file_name,
        data_only=data_only,
        read_only=False,
    )


def _snapshot_source(file_name):
    """Read an in-memory source once so it can be loaded twice."""
    if isinstance(file_name, (bytes, bytearray)):
        return BytesIO(bytes(file_name))
    if hasattr(file_name, "read"):
        content = file_name.read()
        if hasattr(file_name, "seek"):
            try:
                file_name.seek(0)
            except (OSError, ValueError):
                pass
        return BytesIO(content)
    return file_name


def check_intake(file_name=None, *args, **options):
    """Check list validations over a detail range in a local xlsx file.

    :param file_name: path to an xlsx or xlsm file on disk.
    :param detail_range: the detail cells to inspect.  Use a single
        A1-style range such as ``"甲页!D2:D10"``, a list of such strings,
        or a mapping from worksheet name to range(s).  A bare range may
        be paired with ``sheet_name``.
    :param skip_hidden_rows: when true, hidden rows are left out of the
        output.  This only changes which rows are reported; coordinates
        and rule coverage of the remaining cells are not renumbered.
    :param data_only: when true, read cached values instead of formulas
        for the detail cells.  Rule inspection always uses the formula
        view so a formula in a candidate range is detected.
    :param sheet_name: optional worksheet for a bare ``detail_range``.
    :returns: an :class:`IntakeReport` whose items are :class:`Feedback`.

    The parameters may be given by keyword or in a few common positional
    orders, for example ``check_intake(path, "甲页", "D2:D10", False)``.
    """
    file_name = _take_option(options, _FILE_OPTIONS, file_name)
    if file_name is None:
        raise TypeError("a local xlsx file name is required")

    detail_range = _take_option(options, _DETAIL_OPTIONS, None)
    sheet_name = _take_option(options, _SHEET_OPTIONS, None)
    skip_hidden_rows = _take_option(options, _SKIP_OPTIONS, None)
    include_hidden = _take_option(options, _INCLUDE_OPTIONS, None)
    if include_hidden is not None:
        skip_hidden_rows = not include_hidden
    data_only = _take_option(options, _DATA_ONLY_OPTIONS, None)
    keep_formulas = _take_option(options, ("keep_formulas",), None)
    if keep_formulas is not None and data_only is None:
        data_only = not keep_formulas
    for name in _BENIGN_OPTIONS:
        options.pop(name, None)

    source = _snapshot_source(file_name)
    formula_workbook = _read_source(source, data_only=False)
    value_workbook = formula_workbook
    if data_only:
        value_workbook = _read_source(source, data_only=True)
    try:
        (
            positional_ranges,
            positional_sheet,
            positional_skip,
            positional_data_only,
        ) = _parse_positional(args, formula_workbook)
        if positional_sheet is not None and sheet_name is None:
            sheet_name = positional_sheet
        if positional_skip is not None and skip_hidden_rows is None:
            skip_hidden_rows = positional_skip
        if positional_data_only is not None and data_only is None:
            data_only = positional_data_only
        if positional_ranges:
            if detail_range is None:
                detail_range = (
                    positional_ranges[0]
                    if len(positional_ranges) == 1
                    else positional_ranges
                )
            elif isinstance(detail_range, dict):
                pass
            else:
                if not isinstance(detail_range, (list, tuple)):
                    detail_range = [detail_range]
                else:
                    detail_range = list(detail_range)
                detail_range.extend(positional_ranges)
        if skip_hidden_rows is None:
            skip_hidden_rows = True

        entries = _normalise_detail_entries(
            formula_workbook, detail_range, sheet_name
        )
        expanded = _expand_detail_entries(formula_workbook, entries)
        checker = _IntakeChecker(
            formula_workbook,
            value_workbook,
            expanded,
            skip_hidden_rows,
        )
        return checker.check()
    finally:
        if value_workbook is not formula_workbook:
            value_workbook.close()
        formula_workbook.close()


validate_intake = check_intake
intake_check = check_intake
check_workbook_intake = check_intake
check_list_validations = check_intake
validate_list_validations = check_intake
check_data_validations = check_intake
validate_data_validations = check_intake
intake_report = check_intake
report_intake = check_intake


def main(argv=None):
    """Command line entry: print the intake report as JSON."""
    import argparse
    import json

    parser = argparse.ArgumentParser(
        description=(
            "Check list data validations over detail cells in a local "
            "xlsx file."
        )
    )
    parser.add_argument("file_name", help="path to the xlsx/xlsm file")
    parser.add_argument(
        "detail_range",
        nargs="+",
        help=(
            "detail range, e.g. 'Sheet1!D2:D10' or a bare range used "
            "with --sheet"
        ),
    )
    parser.add_argument(
        "--sheet",
        dest="sheet_name",
        default=None,
        help="worksheet for a bare detail range",
    )
    parser.add_argument(
        "--skip-hidden",
        dest="skip_hidden_rows",
        action="store_true",
        default=True,
        help="omit hidden rows from the output (default)",
    )
    parser.add_argument(
        "--keep-hidden",
        dest="skip_hidden_rows",
        action="store_false",
        help="include hidden rows in the output",
    )
    parser.add_argument(
        "--cached-values",
        dest="data_only",
        action="store_true",
        default=False,
        help="report cached values for formula detail cells",
    )
    parser.add_argument(
        "--only-problems",
        action="store_true",
        help="leave accepted cells out of the JSON output",
    )
    arguments = parser.parse_args(argv)

    detail_range = arguments.detail_range
    if len(detail_range) == 1:
        detail_range = detail_range[0]
    report = check_intake(
        arguments.file_name,
        detail_range,
        sheet_name=arguments.sheet_name,
        skip_hidden_rows=arguments.skip_hidden_rows,
        data_only=arguments.data_only,
    )
    feedback = report.problems if arguments.only_problems else list(report)
    print(
        json.dumps(
            {
                "feedback": [item.to_dict() for item in feedback],
                "skipped_rows": [
                    row.cell for row in report.skipped_rows
                ],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "STATUS_ACCEPTED",
    "STATUS_REJECTED",
    "STATUS_NEEDS_REVIEW",
    "Status",
    "Feedback",
    "RuleSource",
    "Declaration",
    "SkippedRow",
    "IntakeReport",
    "check_intake",
    "validate_intake",
    "intake_check",
    "check_workbook_intake",
    "check_list_validations",
    "validate_list_validations",
    "check_data_validations",
    "validate_data_validations",
    "intake_report",
    "report_intake",
]
