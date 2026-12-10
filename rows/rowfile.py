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

"""Reconcile retained acceptance sheets into confirmed physical records.

A physical item is described by three acceptance sheets: a goods tag, an
appearance sheet and a reweigh sheet.  Historical signed slips permit specific
combinations of original occurrence numbers from those sheets.  Each physical
occurrence can participate in at most one confirmed record, even when several
items share the same batch name, appearance and weight.

The public API accepts pages, rows, signed slips and allow-list entries as
plain mappings, small tuples or the objects defined here.  Results retain the
exact origin (sheet, page, line and original number) of every row used, keep
non-common alternatives as pending work instead of choosing one for the user,
and allow withdrawal only through a genuine historical signed identity.

Typical usage::

    result = reopen(pages, slips, allowlist)
    for record in result.records:
        print(record.entry_key, record.signature, record.origins)

For incremental work use :class:`RowFile`::

    rowfile = RowFile(allowlist)
    rowfile.add_page(page)
    rowfile.reconcile()
    rowfile.withdraw(old_slip)          # only the true old signed identity
"""

from __future__ import unicode_literals

from collections import OrderedDict, defaultdict
from itertools import product


TAG = "tag"
APPEARANCE = "appearance"
REWEIGH = "reweigh"
SHEETS = (TAG, APPEARANCE, REWEIGH)

#: Accepted names for the three sheets (English and Chinese labels).
SHEET_ALIASES = {
    TAG: TAG,
    "tags": TAG,
    "label": TAG,
    "labels": TAG,
    "goods_tag": TAG,
    "goods_label": TAG,
    "tag_sheet": TAG,
    "货签": TAG,
    "货标": TAG,
    APPEARANCE: APPEARANCE,
    "appearances": APPEARANCE,
    "look": APPEARANCE,
    "visual": APPEARANCE,
    "visual_inspection": APPEARANCE,
    "surface": APPEARANCE,
    "外观": APPEARANCE,
    "外观单": APPEARANCE,
    REWEIGH: REWEIGH,
    "reweighing": REWEIGH,
    "weigh": REWEIGH,
    "weight": REWEIGH,
    "reweigh_sheet": REWEIGH,
    "复秤": REWEIGH,
    "复称": REWEIGH,
    "复秤单": REWEIGH,
}

OCCURRENCE_KEYS = (
    "occurrence",
    "occurrence_no",
    "occurrence_number",
    "seq",
    "sequence",
    "line",
    "line_no",
    "row",
    "条号",
    "原条号",
)
PAGE_KEYS = ("page", "page_no", "page_number", "sheet_page", "页", "页码")
NUMBER_KEYS = (
    "number",
    "original",
    "original_number",
    "original_no",
    "origin",
    "orig_no",
    "source_no",
    "ticket",
    "原号",
    "原出现号",
)
ENTRY_KEYS = ("entry_key", "inbound_key", "stock_key", "key", "id", "入库键", "货批")
BATCH_KEYS = ("batch", "batch_name", "lot", "lot_name", "goods_batch", "批", "货批名")
SIGNATURE_KEYS = ("signature", "signed", "sign", "mark", "seal", "签名")
VALUE_KEYS = ("values", "value", "data", "measurements", "payload", "值")

# Convenient sheet-name aliases.
GOODS_TAG = TAG
GOODS_LABEL = TAG
VISUAL = APPEARANCE
WEIGHT = REWEIGH

CONFIRMED = "confirmed"
PENDING = "pending"
UNSATISFIED = "unsatisfied"
CONFLICT = "conflict"
MISSING_NUMBER = "missing_number"


class RowFileError(ValueError):
    pass


def canonical_sheet(name):
    if name is None:
        return None
    text = str(name).strip().lower()
    text = text.replace("-", "_").replace(" ", "_")
    if text in SHEET_ALIASES:
        return SHEET_ALIASES[text]
    compact = text.replace("_", "")
    for alias, sheet in SHEET_ALIASES.items():
        if alias.replace("_", "") == compact:
            return sheet
    raise RowFileError("Unknown acceptance sheet: {!r}".format(name))


def _mapping(value):
    """Return a mapping-like view for plain rows, namedtuple rows or objects."""
    if hasattr(value, "_asdict"):
        return value._asdict()
    if isinstance(value, dict):
        return value
    try:
        return dict(value)
    except (TypeError, ValueError):
        raise RowFileError("Cannot read a row mapping from {!r}".format(value))


def _get(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _clean_values(values):
    if values is None:
        return {}
    if isinstance(values, dict):
        return dict(values)
    return {None: values}


def _sort_text(value):
    return "" if value is None else str(value)


class Origin(object):
    """The physical location of one occurrence.

    ``sheet`` is one of ``tag``, ``appearance`` or ``reweigh``.  ``page`` and
    ``line`` identify the retained page and line, and ``number`` is the original
    occurrence number.  ``row`` optionally keeps the imported row object.
    """

    __slots__ = ("sheet", "page", "line", "number", "row")

    def __init__(self, sheet, page=None, line=None, number=None, row=None):
        self.sheet = canonical_sheet(sheet)
        self.page = page
        self.line = line
        self.number = number
        self.row = row

    @property
    def occurrence(self):
        return self.line

    @classmethod
    def from_value(cls, value):
        if isinstance(value, Origin):
            return value
        if isinstance(value, (tuple, list)):
            values = list(value) + [None] * 5
            return cls(*values[:5])
        mapping = _mapping(value)
        return cls(
            sheet=mapping.get("sheet", mapping.get("table")),
            page=_get(mapping, PAGE_KEYS),
            line=_get(mapping, OCCURRENCE_KEYS),
            number=_get(mapping, NUMBER_KEYS),
            row=mapping.get("row"),
        )

    def _key(self):
        return (self.sheet, self.page, self.line, self.number)

    def physical_key(self):
        return (self.sheet, self.page, self.line)

    def occurrence_keys(self):
        """Keys that identify this physical occurrence.

        The original number is authoritative: a copied page that lays the same
        original line out on another line still refers to the same occurrence.
        """
        keys = {("physical", self.sheet, self.page, self.line)}
        if self.number is not None:
            keys.add(("number", self.sheet, self.number))
        return keys

    def _asdict(self):
        return OrderedDict([("sheet", self.sheet), ("page", self.page), ("line", self.line), ("number", self.number)])

    def as_dict(self):
        return self._asdict()

    def __eq__(self, other):
        return isinstance(other, Origin) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return "Origin(sheet={!r}, page={!r}, line={!r}, number={!r})".format(
            self.sheet, self.page, self.line, self.number
        )


class SourceRow(object):
    """One row read from a real retained page."""

    __slots__ = ("sheet", "page", "line", "number", "entry_key", "batch", "values", "signature", "raw")

    def __init__(
        self,
        sheet,
        page=None,
        line=None,
        number=None,
        entry_key=None,
        batch=None,
        values=None,
        signature=None,
        raw=None,
    ):
        self.sheet = canonical_sheet(sheet)
        self.page = page
        self.line = line
        self.number = number
        self.entry_key = entry_key
        self.batch = batch
        self.values = _clean_values(values)
        self.signature = signature
        self.raw = raw

    @property
    def occurrence(self):
        return self.line

    @classmethod
    def from_value(cls, value):
        if isinstance(value, SourceRow):
            return value
        if isinstance(value, (tuple, list)):
            return cls(*list(value))
        mapping = _mapping(value)
        return cls(
            sheet=mapping.get("sheet", mapping.get("table")),
            page=_get(mapping, PAGE_KEYS),
            line=_get(mapping, OCCURRENCE_KEYS),
            number=_get(mapping, NUMBER_KEYS),
            entry_key=_get(mapping, ENTRY_KEYS),
            batch=_get(mapping, BATCH_KEYS),
            values=_get(mapping, VALUE_KEYS),
            signature=_get(mapping, SIGNATURE_KEYS),
            raw=mapping,
        )

    def origin(self, number=None):
        return Origin(self.sheet, self.page, self.line, self.number if number is None else number, row=self)

    def physical_key(self):
        return (self.sheet, self.page, self.line)

    def occurrence_keys(self):
        keys = {("physical", self.sheet, self.page, self.line)}
        if self.number is not None:
            keys.add(("number", self.sheet, self.number))
        return keys

    def __repr__(self):
        return "SourceRow(sheet={!r}, page={!r}, line={!r}, entry_key={!r})".format(
            self.sheet, self.page, self.line, self.entry_key
        )


class Page(object):
    """A retained signed page (or a fragment of it) and its source rows."""

    __slots__ = ("sheet", "number", "rows", "signature", "meta")

    def __init__(self, sheet, number=None, rows=None, signature=None, meta=None):
        self.sheet = canonical_sheet(sheet) if sheet is not None else None
        self.number = number
        self.rows = []
        self.signature = signature
        self.meta = dict(meta or {})
        self.extend(rows or [])

    @classmethod
    def from_value(cls, value):
        if isinstance(value, Page):
            return value
        mapping = _mapping(value)
        return cls(
            sheet=mapping.get("sheet", mapping.get("table")),
            number=_get(mapping, PAGE_KEYS),
            rows=mapping.get("rows", mapping.get("data", mapping.get("items", []))),
            signature=mapping.get("signature", mapping.get("signed")),
            meta=mapping.get("meta"),
        )

    def add(self, row):
        if not isinstance(row, SourceRow):
            row = SourceRow.from_value(row)
        if row.sheet is None:
            row.sheet = self.sheet
        if row.page is None:
            row.page = self.number
        if row.signature is None:
            row.signature = self.signature
        self.rows.append(row)
        return row

    def extend(self, rows):
        for row in rows:
            self.add(row)
        return self

    def __iter__(self):
        return iter(self.rows)

    def __len__(self):
        return len(self.rows)

    def __repr__(self):
        return "Page(sheet={!r}, number={!r}, rows={})".format(self.sheet, self.number, len(self.rows))


class SignedIdentity(object):
    """One sheet occurrence named by a historical signed slip."""

    __slots__ = ("sheet", "page", "line", "number")

    def __init__(self, sheet, page=None, line=None, number=None):
        self.sheet = canonical_sheet(sheet)
        self.page = page
        self.line = line
        self.number = number

    @classmethod
    def from_value(cls, value):
        if isinstance(value, SignedIdentity):
            return value
        if isinstance(value, (tuple, list)):
            return cls(*list(value))
        mapping = _mapping(value)
        return cls(
            sheet=mapping.get("sheet", mapping.get("table")),
            page=_get(mapping, PAGE_KEYS),
            line=_get(mapping, OCCURRENCE_KEYS),
            number=_get(mapping, NUMBER_KEYS),
        )

    def key(self):
        return (self.sheet, self.page, self.line, self.number)

    def matches(self, row):
        if self.sheet != row.sheet:
            return False
        if self.page is not None and self.page != row.page:
            return False
        if self.line is not None and self.line != row.line:
            return False
        return True

    def __eq__(self, other):
        return isinstance(other, SignedIdentity) and self.key() == other.key()

    def __hash__(self):
        return hash(self.key())

    def __repr__(self):
        return "SignedIdentity(sheet={!r}, page={!r}, line={!r}, number={!r})".format(
            self.sheet, self.page, self.line, self.number
        )


def _flat_identities(mapping):
    """Read signed identities from flat ``tag_number``/``appearance_number``-style columns."""
    identities = []
    for sheet in SHEETS:
        for suffix in ("number", "no", "原号", "原出现号"):
            key = "{}_{}".format(sheet, suffix)
            if key in mapping:
                identities.append(SignedIdentity(sheet, number=mapping[key]))
                break
        else:
            for suffix in ("line", "occurrence", "line_no", "条号"):
                key = "{}_{}".format(sheet, suffix)
                if key in mapping:
                    identities.append(
                        SignedIdentity(
                            sheet,
                            page=mapping.get("{}_{}".format(sheet, "page")),
                            line=mapping[key],
                            number=mapping.get("{}_{}".format(sheet, "number")),
                        )
                    )
                    break
            else:
                value = mapping.get(sheet)
                if value is None:
                    continue
                if isinstance(value, dict):
                    identities.append(SignedIdentity(sheet, **value))
                elif isinstance(value, (tuple, list)):
                    identities.append(SignedIdentity(sheet, *list(value)))
                else:
                    identities.append(SignedIdentity(sheet, number=value))
    return identities


def _parse_slip(value):
    """Parse the common signed-slip forms into a :class:`SignedSlip`."""
    if isinstance(value, SignedSlip):
        return value
    if isinstance(value, (tuple, list)):
        return SignedSlip(*list(value))
    mapping = _mapping(value)
    identities = mapping.get("identities", mapping.get("occurrences", mapping.get("origins")))
    if identities is None:
        numbers = mapping.get("numbers") or mapping.get("原号") or mapping.get("occurrence_numbers")
        if isinstance(numbers, dict):
            identities = []
            for sheet in SHEETS:
                if sheet not in numbers:
                    continue
                item = numbers[sheet]
                if isinstance(item, dict):
                    identities.append(SignedIdentity(sheet, **item))
                elif isinstance(item, (tuple, list)):
                    identities.append(SignedIdentity(sheet, *list(item)))
                else:
                    identities.append(SignedIdentity(sheet, number=item))
        else:
            identities = _flat_identities(mapping)
    if identities is None:
        identities = mapping.get("rows", [])
    return SignedSlip(
        entry_key=_get(mapping, ENTRY_KEYS),
        identities=identities,
        batch=_get(mapping, BATCH_KEYS),
        signature=_get(mapping, SIGNATURE_KEYS),
        identity=mapping.get("identity", mapping.get("slip_identity", mapping.get("slip"))),
        meta=mapping.get("meta"),
    )



def _parse_existing(value):
    if isinstance(value, ExistingRecord):
        return value
    if isinstance(value, ReconciledRecord):
        identities = [
            SignedIdentity(origin.sheet, origin.page, origin.line, origin.number) for origin in value.origins
        ]
        return ExistingRecord(
            entry_key=value.entry_key,
            identities=identities,
            batch=value.batch,
            signature=value.signature,
            identity=value.identity,
            meta={"record": value},
        )
    if isinstance(value, (tuple, list)):
        return ExistingRecord(*list(value))
    mapping = _mapping(value)
    identities = mapping.get("identities", mapping.get("occurrences", mapping.get("origins")))
    if identities is None:
        flat = _flat_identities(mapping)
        identities = flat if flat else mapping.get("rows", [])
    return ExistingRecord(
        entry_key=_get(mapping, ENTRY_KEYS),
        identities=identities,
        batch=_get(mapping, BATCH_KEYS),
        signature=_get(mapping, SIGNATURE_KEYS),
        identity=mapping.get("identity", mapping.get("slip_identity", mapping.get("record_identity"))),
        meta=mapping.get("meta"),
    )


class SignedSlip(object):
    """A historical signed slip permitting one combination of three origins.

    A slip has the existing inbound key and one signed identity per retained
    sheet.  Its ``identity`` is the historical handle accepted by withdrawal.
    """

    __slots__ = ("entry_key", "batch", "identities", "signature", "identity", "meta")

    def __init__(self, entry_key, identities, batch=None, signature=None, identity=None, meta=None):
        self.entry_key = entry_key
        self.batch = batch
        self.identities = [SignedIdentity.from_value(item) for item in identities]
        self.signature = signature
        self.identity = identity
        self.meta = dict(meta or {})

    @classmethod
    def from_value(cls, value):
        return _parse_slip(value)

    def identity_by_sheet(self):
        return {identity.sheet: identity for identity in self.identities}

    def sheets(self):
        return set(identity.sheet for identity in self.identities)

    def cover(self):
        return frozenset(identity.key() for identity in self.identities)

    def __repr__(self):
        return "SignedSlip(entry_key={!r}, sheets={})".format(self.entry_key, sorted(self.sheets()))


class AllowedNumber(object):
    """An allowed original number for a sheet and an inbound key/batch.

    A missing number on a retained row is resolved by looking up these entries.
    The entries are candidates only; more than one candidate remains pending.
    """

    __slots__ = ("sheet", "number", "page", "line", "batch", "entry_key", "meta")

    def __init__(self, sheet, number, page=None, line=None, batch=None, entry_key=None, meta=None):
        self.sheet = canonical_sheet(sheet)
        self.number = number
        self.page = page
        self.line = line
        self.batch = batch
        self.entry_key = entry_key
        self.meta = dict(meta or {})

    @classmethod
    def from_value(cls, value):
        if isinstance(value, AllowedNumber):
            return value
        if isinstance(value, (tuple, list)):
            return cls(*list(value))
        mapping = _mapping(value)
        return cls(
            sheet=mapping.get("sheet", mapping.get("table")),
            number=_get(mapping, NUMBER_KEYS),
            page=_get(mapping, PAGE_KEYS),
            line=_get(mapping, OCCURRENCE_KEYS),
            batch=_get(mapping, BATCH_KEYS),
            entry_key=_get(mapping, ENTRY_KEYS),
            meta=mapping.get("meta"),
        )

    def matches(self, row):
        if self.sheet != row.sheet:
            return False
        if self.batch is not None and row.batch is not None and self.batch != row.batch:
            return False
        if self.entry_key is not None and row.entry_key is not None and self.entry_key != row.entry_key:
            return False
        if self.page is not None and row.page is not None and self.page != row.page:
            return False
        if self.line is not None and row.line is not None and self.line != row.line:
            return False
        return True

    def __repr__(self):
        return "AllowedNumber(sheet={!r}, number={!r}, batch={!r})".format(self.sheet, self.number, self.batch)


class ExistingRecord(object):
    """A previously confirmed record that must be reused, not rebuilt."""

    __slots__ = ("entry_key", "batch", "identities", "signature", "identity", "meta")

    def __init__(self, entry_key, identities, batch=None, signature=None, identity=None, meta=None):
        self.entry_key = entry_key
        self.batch = batch
        self.identities = [SignedIdentity.from_value(item) for item in identities]
        self.signature = signature
        self.identity = identity
        self.meta = dict(meta or {})

    @classmethod
    def from_value(cls, value):
        return _parse_existing(value)

    def identity_by_sheet(self):
        return {identity.sheet: identity for identity in self.identities}

    def cover(self):
        return frozenset(identity.key() for identity in self.identities)

    def __repr__(self):
        return "ExistingRecord(entry_key={!r}, identity={!r})".format(self.entry_key, self.identity)


class ReconciledRecord(object):
    """A confirmed physical record and the exact origin of each sheet row."""

    __slots__ = ("entry_key", "batch", "origins", "values", "signature", "signatures", "source", "identity", "status")

    def __init__(
        self,
        entry_key,
        origins,
        batch=None,
        values=None,
        signature=None,
        signatures=None,
        source=None,
        identity=None,
        status=CONFIRMED,
    ):
        self.entry_key = entry_key
        self.batch = batch
        self.origins = tuple(item if isinstance(item, Origin) else Origin.from_value(item) for item in origins)
        self.values = _clean_values(values)
        self.signature = signature
        self.signatures = dict(signatures or {})
        self.source = source
        self.identity = identity
        self.status = status

    def origin_for(self, sheet):
        sheet = canonical_sheet(sheet)
        for item in self.origins:
            if item.sheet == sheet:
                return item
        return None

    def origin_at(self, sheet, page=None, line=None, number=None):
        """Return the origin that matches every supplied coordinate."""
        for item in self.origins:
            if item.sheet != canonical_sheet(sheet):
                continue
            if page is not None and item.page != page:
                continue
            if line is not None and item.line != line:
                continue
            if number is not None and item.number != number:
                continue
            return item
        return None

    def number_for(self, sheet):
        item = self.origin_for(sheet)
        return item.number if item is not None else None

    def line_for(self, sheet):
        item = self.origin_for(sheet)
        return item.line if item is not None else None

    def physical_keys(self):
        return frozenset(item.physical_key() for item in self.origins)

    def occurrence_keys(self):
        keys = set()
        for item in self.origins:
            keys.update(item.occurrence_keys())
        return frozenset(keys)

    def __repr__(self):
        return "ReconciledRecord(entry_key={!r}, origins={})".format(self.entry_key, self.origins)


class RecordAlternative(object):
    """One complete legal combination that cannot be chosen automatically."""

    __slots__ = ("entry_key", "batch", "origins", "values", "signature", "signatures", "source")

    def __init__(self, entry_key, origins, batch=None, values=None, signature=None, signatures=None, source=None):
        self.entry_key = entry_key
        self.batch = batch
        self.origins = tuple(item if isinstance(item, Origin) else Origin.from_value(item) for item in origins)
        self.values = _clean_values(values)
        self.signature = signature
        self.signatures = dict(signatures or {})
        self.source = source

    def _key(self):
        return (tuple(item._key() for item in self.origins), self.entry_key, self.batch, self.signature)

    def __eq__(self, other):
        return isinstance(other, RecordAlternative) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return "RecordAlternative(entry_key={!r}, origins={})".format(self.entry_key, self.origins)


class PendingCase(object):
    """A retained physical group with several legal alternatives.

    ``common`` contains origins present in every alternative.  The non-common
    part of each alternative is kept separately so a user can review exactly
    what remains undecided; no alternative is confirmed on their behalf.
    """

    __slots__ = ("entry_key", "batch", "signature", "common", "alternatives", "non_common", "source", "reason")

    def __init__(self, entry_key, alternatives, batch=None, signature=None, common=None, source=None, reason=None):
        self.entry_key = entry_key
        self.batch = batch
        self.signature = signature
        self.common = tuple(common or [])
        self.alternatives = list(alternatives or [])
        self.non_common = self._non_common()
        self.source = source
        self.reason = reason

    def _non_common(self):
        common_keys = set(origin._key() for origin in self.common)
        result = []
        for alternative in self.alternatives:
            origins = tuple(origin for origin in alternative.origins if origin._key() not in common_keys)
            if origins:
                result.append(origins)
        return result

    def __repr__(self):
        return "PendingCase(entry_key={!r}, alternatives={}, common={})".format(
            self.entry_key, len(self.alternatives), len(self.common)
        )


class Unsatisfied(object):
    """A batch or signed slip that cannot be satisfied without reusing an occurrence."""

    __slots__ = ("kind", "batch", "entry_key", "origins", "reason", "details")

    def __init__(self, kind, batch=None, entry_key=None, origins=None, reason=None, details=None):
        self.kind = kind
        self.batch = batch
        self.entry_key = entry_key
        self.origins = tuple(item if isinstance(item, Origin) else Origin.from_value(item) for item in origins or [])
        self.reason = reason
        self.details = dict(details or {})

    def __repr__(self):
        return "Unsatisfied(kind={!r}, batch={!r}, entry_key={!r}, reason={!r})".format(
            self.kind, self.batch, self.entry_key, self.reason
        )


class MissingOriginal(object):
    """A retained row whose original number is still absent."""

    __slots__ = ("entry_key", "batch", "sheet", "page", "line", "candidates", "status")

    def __init__(self, entry_key, batch, sheet, page, line, candidates=None, status=MISSING_NUMBER):
        self.entry_key = entry_key
        self.batch = batch
        self.sheet = canonical_sheet(sheet) if sheet is not None else None
        self.page = page
        self.line = line
        self.candidates = tuple(candidates or [])
        self.status = status

    def __repr__(self):
        return "MissingOriginal(entry_key={!r}, sheet={!r}, page={!r}, line={!r}, candidates={!r})".format(
            self.entry_key, self.sheet, self.page, self.line, self.candidates
        )


class ReopenResult(object):
    """The complete outcome of :func:`reopen`."""

    __slots__ = (
        "records",
        "pending",
        "pending_cases",
        "unsatisfied",
        "conflicts",
        "missing_originals",
        "slips",
        "existing",
    )

    def __init__(
        self,
        records=None,
        pending=None,
        pending_cases=None,
        unsatisfied=None,
        conflicts=None,
        missing_originals=None,
        slips=None,
        existing=None,
    ):
        self.records = list(records or [])
        self.pending = list(pending or [])
        self.pending_cases = list(pending_cases or [])
        self.unsatisfied = list(unsatisfied or [])
        self.conflicts = list(conflicts or [])
        self.missing_originals = list(missing_originals or [])
        self.slips = list(slips or [])
        self.existing = list(existing or [])

    @property
    def confirmed(self):
        return self.records

    @property
    def ambiguous(self):
        return self.pending

    @property
    def unresolved(self):
        return self.unsatisfied

    @property
    def missing(self):
        return self.missing_originals

    def summary(self):
        return OrderedDict(
            [
                ("confirmed", len(self.records)),
                ("pending", len(self.pending)),
                ("pending_cases", len(self.pending_cases)),
                ("unsatisfied", len(self.unsatisfied)),
                ("conflicts", len(self.conflicts)),
                ("missing_originals", len(self.missing_originals)),
            ]
        )

    def __repr__(self):
        return "ReopenResult(confirmed={}, pending={}, unsatisfied={})".format(
            len(self.records), len(self.pending), len(self.unsatisfied)
        )


class _Index(object):
    def __init__(self, rows):
        self.rows = list(rows)
        self.by_sheet = defaultdict(list)
        self.by_entry = defaultdict(list)
        for row in self.rows:
            self.by_sheet[row.sheet].append(row)
            self.by_entry[row.entry_key].append(row)
        for values in self.by_sheet.values():
            values.sort(key=lambda row: (_sort_text(row.page), _sort_text(row.line), _sort_text(row.number)))


def _iter_pages(values):
    for value in values or []:
        if isinstance(value, Page):
            yield value
        elif isinstance(value, dict) and any(key in value for key in ("rows", "data", "items")):
            yield Page.from_value(value)
        elif hasattr(value, "fields") and hasattr(value, "field_names"):
            # A rows.Table can stand in for one retained page; its metadata may
            # name the sheet and page when available.
            meta = getattr(value, "meta", {}) or {}
            yield Page(
                sheet=meta.get("sheet"),
                number=meta.get("page"),
                rows=[row._asdict() if hasattr(row, "_asdict") else row for row in value],
            )
        elif isinstance(value, SourceRow) or isinstance(value, dict) or hasattr(value, "_asdict"):
            yield Page(sheet=None, number=None, rows=[value])
        elif isinstance(value, (tuple, list)):
            yield Page(sheet=None, number=None, rows=list(value))


def _collect_rows(pages, rows=None):
    collected = []
    for page in _iter_pages(pages):
        for row in page.rows:
            if not isinstance(row, SourceRow):
                row = SourceRow.from_value(row)
            if row.sheet is None:
                row.sheet = page.sheet
            if row.page is None:
                row.page = page.number
            if row.signature is None:
                row.signature = page.signature
            collected.append(row)
    for value in rows or []:
        collected.append(SourceRow.from_value(value))
    return collected


def _create_allowlist(values):
    return [AllowedNumber.from_value(value) for value in (values or [])]


def _create_slips(values):
    return [SignedSlip.from_value(value) for value in (values or [])]


def _create_existing(values):
    return [ExistingRecord.from_value(value) for value in (values or [])]


def _allowed_numbers(row, allowlist, desired=None):
    """Return original-number candidates for a row, without choosing one."""
    if row.number is not None:
        if desired is not None and desired != row.number:
            return []
        return [row.number]
    numbers = []
    for allowed in allowlist:
        if not allowed.matches(row):
            continue
        if desired is not None and allowed.number != desired:
            continue
        if allowed.number not in numbers:
            numbers.append(allowed.number)
    return numbers


def _row_matches_identity(row, identity, allowlist):
    if not identity.matches(row):
        return False
    if identity.number is None:
        return True
    return identity.number in _allowed_numbers(row, allowlist, desired=identity.number)


def _resolve_identity(identity, index, allowlist):
    """Return every retained row that can satisfy a signed identity.

    The page/line coordinate is used when available.  If it does not match but
    the signed identity carries an original number, that number is still
    authoritative: a copied page may lay the same original line out at a
    different line, and the physical occurrence must not be mistaken for
    another item.
    """
    matches = [
        row
        for row in index.by_sheet.get(identity.sheet, [])
        if _row_matches_identity(row, identity, allowlist)
    ]
    if matches:
        return matches
    if identity.number is not None:
        return [
            row
            for row in index.by_sheet.get(identity.sheet, [])
            if identity.number in _allowed_numbers(row, allowlist, desired=identity.number)
        ]
    return []


def _entry_rows(index, entry_key, sheet, batch=None):
    rows = [row for row in index.by_entry.get(entry_key, []) if row.sheet == sheet]
    if batch is not None:
        rows = [row for row in rows if row.batch is None or row.batch == batch]
    return rows


def _expand_candidates(rows, allowlist, desired=None):
    """Expand rows into ``(row, resolved_number)`` candidates."""
    candidates = []
    for row in rows:
        numbers = _allowed_numbers(row, allowlist, desired=desired)
        if not numbers:
            continue
        for number in numbers:
            candidates.append((row, number))
    return candidates


def _allowed_candidates_for(allowed, slip, identity, rows):
    """Return allow-list numbers applicable to a signed sheet occurrence."""
    if allowed.sheet != identity.sheet:
        return []
    if allowed.number is None:
        return []
    if identity.number is not None and allowed.number != identity.number:
        return []
    if identity.page is not None and allowed.page is not None and allowed.page != identity.page:
        return []
    if identity.line is not None and allowed.line is not None and allowed.line != identity.line:
        return []
    if allowed.entry_key is not None and slip.entry_key is not None and allowed.entry_key != slip.entry_key:
        return []
    if allowed.batch is not None and slip.batch is not None and allowed.batch != slip.batch:
        return []
    same_occurrence = [
        row
        for row in rows
        if allowed.page is None or row.page is None or allowed.page == row.page
    ]
    if not same_occurrence:
        return []
    return [allowed.number]


def _candidate_combos(slip, index, allowlist):
    """Return all complete legal combinations and per-sheet candidates."""
    identities = slip.identity_by_sheet()
    choices = OrderedDict()
    missing = []

    for sheet in SHEETS:
        identity = identities.get(sheet)
        if identity is None:
            # A legal combination is permitted only by numbers that appear on
            # the signed slip.  An unsigned sheet is not filled in silently.
            missing.append(sheet)
            choices[sheet] = []
            continue

        rows = _resolve_identity(identity, index, allowlist)
        if not rows and identity.number is None and identity.page is None and identity.line is None:
            rows = _entry_rows(index, slip.entry_key, sheet, slip.batch)
        expanded = _expand_candidates(rows, allowlist, desired=identity.number)
        if not expanded:
            # A slip may record only a page/line while the number is absent
            # from the retained row, or it may name a number that the real
            # retained page does not carry.  In both cases the allow-list is
            # only consulted for that sheet's row candidates; if it cannot
            # yield a candidate, the sheet is missing and the slip is left
            # unsatisfied rather than filled in.
            numbers = []
            for allowed in allowlist:
                numbers.extend(_allowed_candidates_for(allowed, slip, identity, rows))
            expanded = [(row, number) for row in rows for number in numbers]
        if not expanded:
            missing.append(sheet)
        choices[sheet] = expanded

    if missing:
        return [], choices, missing

    combos = []
    for selected in product(*(choices[sheet] for sheet in SHEETS)):
        physical = set()
        for row, _ in selected:
            key = row.physical_key()
            if key in physical:
                break
            physical.add(key)
        else:
            combos.append(selected)
    return combos, choices, []


def _combo_origins(combo):
    return tuple(row.origin(number=number) for row, number in combo)


def _combo_values(combo):
    values = OrderedDict()
    for row, _ in combo:
        for key, value in row.values.items():
            if key is None:
                values[row.sheet] = value
            else:
                values[key] = value
    return dict(values)


def _combo_signatures(combo, slip):
    signatures = OrderedDict()
    for row, _ in combo:
        if row.signature is not None:
            signatures[row.sheet] = row.signature
    if slip is not None and slip.signature is not None:
        signatures.setdefault("slip", slip.signature)
    return signatures


def _primary_signature(combo, slip):
    if slip is not None and slip.signature is not None:
        return slip.signature
    for row, _ in combo:
        if row.signature is not None:
            return row.signature
    return None


def _slip_identity(slip):
    if slip.identity is not None:
        return slip.identity
    return None


def _make_record(slip, combo):
    return ReconciledRecord(
        entry_key=slip.entry_key,
        batch=slip.batch,
        origins=_combo_origins(combo),
        values=_combo_values(combo),
        signature=_primary_signature(combo, slip),
        signatures=_combo_signatures(combo, slip),
        source=slip,
        identity=_slip_identity(slip),
    )


def _make_alternative(slip, combo):
    return RecordAlternative(
        entry_key=slip.entry_key,
        batch=slip.batch,
        origins=_combo_origins(combo),
        values=_combo_values(combo),
        signature=_primary_signature(combo, slip),
        signatures=_combo_signatures(combo, slip),
        source=slip,
    )


def _row_signed_key(row, number):
    if number is not None:
        return ("number", row.sheet, number)
    return ("physical", row.sheet, row.page, row.line)


def _common_origins(combos):
    """Origins present in every legal combination, when more than one exists."""
    if len(combos) < 2:
        return []
    keys = []
    for combo in combos:
        keys.append(set(_row_signed_key(row, number) for row, number in combo))
    common = set.intersection(*keys)
    first = combos[0]
    return [row.origin(number=number) for row, number in first if _row_signed_key(row, number) in common]


def _distinct_combos(combos):
    seen = set()
    result = []
    for combo in combos:
        key = tuple((row.physical_key(), number) for row, number in combo)
        if key in seen:
            continue
        seen.add(key)
        result.append(combo)
    return result


def _existing_combo(record, index, allowlist):
    identities = record.identity_by_sheet()
    selected = []
    for sheet in SHEETS:
        identity = identities.get(sheet)
        if identity is None:
            return None
        rows = _resolve_identity(identity, index, allowlist)
        expanded = _expand_candidates(rows, allowlist, desired=identity.number)
        if len(expanded) != 1:
            return None
        selected.append(expanded[0])
    return selected


def _existing_record(record, combo):
    return ReconciledRecord(
        entry_key=record.entry_key,
        batch=record.batch,
        origins=_combo_origins(combo),
        values=_combo_values(combo),
        signature=record.signature,
        signatures=_combo_signatures(combo, record),
        source=record,
        identity=record.identity,
    )


def _claim(combo, occupied):
    for row, _ in combo:
        if row.occurrence_keys() & occupied:
            return False
    for row, _ in combo:
        occupied.update(row.occurrence_keys())
    return True


def _pages_from_tables(tables):
    """Turn a mapping or sequence of ``rows.Table`` objects into pages."""
    if tables is None:
        return []
    if isinstance(tables, dict):
        return [
            Page(
                sheet=sheet,
                number=None,
                rows=[row._asdict() if hasattr(row, "_asdict") else row for row in table],
            )
            for sheet, table in tables.items()
        ]
    pages = []
    for table in tables:
        meta = getattr(table, "meta", {}) or {}
        pages.append(
            Page(
                sheet=meta.get("sheet"),
                number=meta.get("page"),
                rows=[row._asdict() if hasattr(row, "_asdict") else row for row in table],
            )
        )
    return pages


def reopen(pages=None, slips=None, allowlist=None, rows=None, existing=None, occupied=None, tables=None):
    """Reopen retained pages into confirmed, pending and unsatisfied records.

    Parameters
    ----------
    pages:
        Retained pages, mappings describing pages, or bare source rows.
    slips:
        Historical signed slips.  Each slip permits one legal combination of
        original occurrence numbers from the three sheets.
    allowlist:
        Allowed-number entries used only when a retained row is missing its
        original number.
    rows:
        Additional extracted rows to consider alongside ``pages``.
    existing:
        Previously confirmed records whose identities and formal signatures
        must be reused.
    occupied:
        Physical keys already delivered and therefore unavailable to new
        combinations.  This lets incremental callers avoid rereading history.

    Returns
    --------
    :class:`ReopenResult`
    """
    if tables is not None:
        pages = list(pages or []) + _pages_from_tables(tables)
    index = _Index(_collect_rows(pages, rows))
    allowlist = _create_allowlist(allowlist)
    slips = _create_slips(slips)
    existing = _create_existing(existing)
    occupied = set(occupied or [])
    result = ReopenResult(slips=slips, existing=existing)

    # Existing confirmed records are restored first.  Their formal signature
    # and historical identity are copied, never recomputed from a summary.
    for record in existing:
        combo = _existing_combo(record, index, allowlist)
        if combo is None:
            result.unsatisfied.append(
                Unsatisfied(
                    kind="record",
                    batch=record.batch,
                    entry_key=record.entry_key,
                    reason="record cannot be mapped to exactly one retained row per sheet",
                )
            )
            continue
        if not _claim(combo, occupied):
            result.conflicts.append(
                Unsatisfied(
                    kind=CONFLICT,
                    batch=record.batch,
                    entry_key=record.entry_key,
                    origins=_combo_origins(combo),
                    reason="retained occurrence already belongs to another record",
                )
            )
            continue
        result.records.append(_existing_record(record, combo))

    # Resolve the legal combinations of every signed slip before confirming
    # anything.  An occurrence named by more than one slip is contested: no
    # arbitrary first-comer is chosen for the user.
    resolved = []
    for slip in slips:
        combos, choices, missing = _candidate_combos(slip, index, allowlist)
        combos = _distinct_combos(combos)
        resolved.append({"slip": slip, "combos": combos, "choices": choices, "missing": missing})

    claims = defaultdict(list)
    for item in resolved:
        for combo_index, combo in enumerate(item["combos"]):
            for row, _ in combo:
                for key in row.occurrence_keys():
                    claims[key].append((item["slip"], combo_index))
    contested = set(
        key for key, owners in claims.items() if len(set(id(slip) for slip, _ in owners)) > 1
    )

    for item in resolved:
        slip = item["slip"]
        combos = item["combos"]
        viable = []
        for combo in combos:
            keys = set()
            for row, _ in combo:
                keys.update(row.occurrence_keys())
            if keys & contested:
                continue
            if keys & occupied:
                continue
            viable.append(combo)

        if not combos:
            # A missing sheet is not a conflict: report the actual retained
            # positions that were available and leave the missing sheet named.
            blockers = []
            for sheet in SHEETS:
                for row, _ in item["choices"].get(sheet, []):
                    origin = row.origin()
                    if origin not in blockers:
                        blockers.append(origin)
            result.unsatisfied.append(
                Unsatisfied(
                    kind="slip",
                    batch=slip.batch,
                    entry_key=slip.entry_key,
                    origins=blockers,
                    reason="signed slip has no complete legal combination",
                    details={"missing_sheets": item["missing"]},
                )
            )
            continue

        if not viable:
            blockers = []
            contested_origins = []
            occupied_origins = []
            for combo in combos:
                for row, _ in combo:
                    origin = row.origin()
                    if origin not in blockers:
                        blockers.append(origin)
                    if row.occurrence_keys() & contested and origin not in contested_origins:
                        contested_origins.append(origin)
                    if row.occurrence_keys() & occupied and origin not in occupied_origins:
                        occupied_origins.append(origin)
            conflict = Unsatisfied(
                kind=CONFLICT,
                batch=slip.batch,
                entry_key=slip.entry_key,
                origins=blockers,
                reason="every legal combination reuses an occurrence claimed elsewhere",
                details={
                    "missing_sheets": item["missing"],
                    "contested_origins": contested_origins,
                    "occupied_origins": occupied_origins,
                },
            )
            result.conflicts.append(conflict)
            result.unsatisfied.append(conflict)
            continue

        if len(viable) == 1:
            combo = viable[0]
            if not _claim(combo, occupied):
                conflict = Unsatisfied(
                    kind=CONFLICT,
                    batch=slip.batch,
                    entry_key=slip.entry_key,
                    origins=_combo_origins(combo),
                    reason="retained occurrence already belongs to another record",
                )
                result.conflicts.append(conflict)
                result.unsatisfied.append(conflict)
                continue
            result.records.append(_make_record(slip, combo))
            continue

        # Several legal interpretations remain.  The common origins and the
        # non-common alternatives are both preserved; no complete record is
        # invented and no alternative is selected.
        common = _common_origins(viable)
        alternatives = []
        for combo in viable:
            alternative = _make_alternative(slip, combo)
            if alternative not in alternatives:
                alternatives.append(alternative)
        pending_case = PendingCase(
            entry_key=slip.entry_key,
            batch=slip.batch,
            signature=_primary_signature(viable[0], slip),
            common=common,
            alternatives=alternatives,
            source=slip,
            reason="multiple legal correspondences; non-common results need review",
        )
        result.pending_cases.append(pending_case)
        for alternative in alternatives:
            if alternative not in result.pending:
                result.pending.append(alternative)
        if common:
            result.unsatisfied.append(
                Unsatisfied(
                    kind="ambiguous",
                    batch=slip.batch,
                    entry_key=slip.entry_key,
                    origins=common,
                    reason="only common origins are shared by every legal correspondence",
                    details={"alternatives": len(alternatives)},
                )
            )

    # Rows whose source file omitted an original number stay visible, even
    # when one exact allow-list candidate later made a record possible.  That
    # keeps the audit trail honest about which inputs still lack a number.
    for row in index.rows:
        if row.number is not None:
            continue
        candidates = _allowed_numbers(row, allowlist)
        result.missing_originals.append(
            MissingOriginal(
                entry_key=row.entry_key,
                batch=row.batch,
                sheet=row.sheet,
                page=row.page,
                line=row.line,
                candidates=candidates,
            )
        )

    return result


def restore(pages=None, records=None, allowlist=None, rows=None, tables=None):
    """Restore confirmed records from real retained pages.

    This does not search for new combinations.  Each record's signed identities
    must map to exactly one retained row per sheet; its formal signature and
    historical identity are preserved.  Records that cannot be mapped are
    returned as unsatisfied.
    """
    if tables is not None:
        pages = list(pages or []) + _pages_from_tables(tables)
    index = _Index(_collect_rows(pages, rows))
    allowlist = _create_allowlist(allowlist)
    restored = _create_existing(records)
    result = ReopenResult(existing=restored)
    occupied = set()
    for record in restored:
        combo = _existing_combo(record, index, allowlist)
        if combo is None:
            result.unsatisfied.append(
                Unsatisfied(
                    kind="record",
                    batch=record.batch,
                    entry_key=record.entry_key,
                    reason="record cannot be mapped to one real retained row per sheet",
                )
            )
            continue
        if not _claim(combo, occupied):
            conflict = Unsatisfied(
                kind=CONFLICT,
                batch=record.batch,
                entry_key=record.entry_key,
                origins=_combo_origins(combo),
                reason="retained occurrence already belongs to another restored record",
            )
            result.conflicts.append(conflict)
            result.unsatisfied.append(conflict)
            continue
        result.records.append(_existing_record(record, combo))
    return result


def _same_identity(record, slip):
    """Whether ``slip`` is the genuine historical handle for ``record``.

    A real object used to build the record always matches.  Otherwise an
    explicit historical identity token must match.  When a slip carried no
    explicit token, its signed entry key, occurrence cover and formal signature
    together form the historical identity; an altered cover does not match.
    """
    if record.source is slip:
        return True
    if slip.identity is not None or record.identity is not None:
        if slip.identity is None or record.identity is None:
            return False
        return slip.identity == record.identity
    if record.entry_key != slip.entry_key:
        return False
    if slip.batch is not None and record.batch is not None and slip.batch != record.batch:
        return False
    if slip.signature is not None and record.signature is not None and slip.signature != record.signature:
        return False
    record_keys = set()
    for origin in record.origins:
        if origin.number is not None:
            record_keys.add((origin.sheet, origin.number))
        else:
            record_keys.add((origin.sheet, origin.page, origin.line))
    slip_keys = set()
    for identity in slip.identities:
        if identity.number is not None:
            slip_keys.add((identity.sheet, identity.number))
        else:
            slip_keys.add((identity.sheet, identity.page, identity.line))
    return record_keys == slip_keys


def withdraw(result, slip):
    """Withdraw the record approved by a genuine historical signed identity.

    A fabricated or altered slip is ignored.  Only records whose historical
    identity (or source object) matches are removed; all other delivered
    originals stay untouched.
    """
    if not isinstance(result, ReopenResult):
        raise TypeError("withdraw() expects a ReopenResult")
    target = slip if isinstance(slip, (SignedSlip, ExistingRecord)) else SignedSlip.from_value(slip)
    removed = []
    for record in result.records:
        if _same_identity(record, target):
            removed.append(record)
    for record in removed:
        result.records.remove(record)
    return removed


class RowFile(object):
    """Incremental reopening state for one receiving area.

    The working set contains only rows that are not yet confirmed.  Confirmed
    records are compacted into history, so adding an already-confirmed area
    does not cause its pages to be reread or reprocessed.  Working memory
    therefore follows the current uncertain batch, not the whole area.
    """

    def __init__(self, allowlist=None):
        self.allowlist = _create_allowlist(allowlist)
        self.slips = []
        self.existing = []
        self._active_pages = []
        self._active_rows = []
        self._history = []
        self._occupied = set()
        self._result = ReopenResult()
        self._dirty = False
        self.stats = {
            "rows_added": 0,
            "rows_scanned": 0,
            "confirmed": 0,
            "history_added": 0,
            "withdrawn": 0,
        }

    @property
    def result(self):
        return self._result

    @property
    def working_set_size(self):
        return len(self._active_rows)

    @property
    def history_size(self):
        return len(self._history)

    def add_page(self, page=None, sheet=None, number=None, rows=None, signature=None):
        if isinstance(page, Page) or (isinstance(page, dict) and any(k in page for k in ("rows", "data", "items"))):
            page = Page.from_value(page)
        elif hasattr(page, "fields") and hasattr(page, "field_names"):
            meta = getattr(page, "meta", {}) or {}
            page = Page(
                sheet=meta.get("sheet"),
                number=meta.get("page"),
                rows=[row._asdict() if hasattr(row, "_asdict") else row for row in page],
                signature=signature,
            )
        else:
            page = Page(sheet=sheet, number=number, rows=rows or [], signature=signature)
        self._active_pages.append(page)
        before = len(self._active_rows)
        for row in page.rows:
            self._active_rows.append(row)
        self.stats["rows_added"] += len(self._active_rows) - before
        self._dirty = True
        return page

    def add_rows(self, rows):
        before = len(self._active_rows)
        for value in rows or []:
            row = SourceRow.from_value(value)
            self._active_rows.append(row)
            self._active_pages.append(Page(sheet=row.sheet, number=row.page, rows=[row]))
        self.stats["rows_added"] += len(self._active_rows) - before
        self._dirty = True

    def add_slip(self, slip):
        slip = SignedSlip.from_value(slip)
        self.slips.append(slip)
        self._dirty = True
        return slip

    def add_allowed(self, value):
        allowed = AllowedNumber.from_value(value)
        self.allowlist.append(allowed)
        self._dirty = True
        return allowed

    def add_existing(self, value):
        record = ExistingRecord.from_value(value)
        self.existing.append(record)
        self._dirty = True
        return record

    def add_history(self, records):
        """Append already-confirmed history without reading its source pages."""
        for value in records or []:
            record = value if isinstance(value, ReconciledRecord) else None
            if record is None:
                existing = ExistingRecord.from_value(value)
                origins = [
                    Origin(identity.sheet, identity.page, identity.line, identity.number)
                    for identity in existing.identities
                ]
                record = ReconciledRecord(
                    entry_key=existing.entry_key,
                    batch=existing.batch,
                    origins=origins,
                    signature=existing.signature,
                    source=existing,
                    identity=existing.identity,
                )
            self._history.append(record)
            self._occupied.update(record.occurrence_keys())
            self.stats["history_added"] += 1
        self._dirty = True
        return records

    def _drop_confirmed_rows(self, records):
        confirmed_keys = set()
        for record in records:
            confirmed_keys.update(record.occurrence_keys())
        new_rows = []
        new_pages = []
        for page in self._active_pages:
            page_rows = [row for row in page.rows if not (row.occurrence_keys() & confirmed_keys)]
            if page_rows:
                new_pages.append(Page(sheet=page.sheet, number=page.number, rows=page_rows, signature=page.signature))
                new_rows.extend(page_rows)
        self._active_pages = new_pages
        self._active_rows = new_rows

    def reconcile(self):
        if not self._dirty:
            return self._result
        # Only unresolved slips and active uncertain rows are inspected.
        # Slips whose complete record is already in history are not scanned
        # again, and confirmed history is represented by occupied keys and
        # compact records rather than by its source pages.
        settled = set()
        for record in self._history:
            if record.identity is not None:
                settled.add(record.identity)
        pending_slips = []
        for slip in self.slips:
            if _slip_identity(slip) in settled:
                continue
            # Only the exact slip that produced a record is settled.  Several
            # identical-looking items in one batch can have different signed
            # originals and must still be considered.
            if any(record.source is slip for record in self._history):
                continue
            pending_slips.append(slip)
        pending_existing = []
        for record in self.existing:
            if record.identity is not None and record.identity in settled:
                continue
            if any(history.source is record for history in self._history):
                continue
            pending_existing.append(record)
        before = len(self._active_rows)
        result = reopen(
            pages=self._active_pages,
            slips=pending_slips,
            allowlist=self.allowlist,
            existing=pending_existing,
            occupied=self._occupied,
        )
        self.stats["rows_scanned"] += before
        new_records = [record for record in result.records if record not in self._history]
        for record in new_records:
            self._history.append(record)
            self._occupied.update(record.occurrence_keys())
        self.stats["confirmed"] += len(new_records)
        self._drop_confirmed_rows(new_records)

        # The result contains only records confirmed from the current active
        # working set.  History is available separately and is not resent or
        # rebuilt just because it grows.
        self._result = result
        self._dirty = False
        return result

    def history_records(self):
        return list(self._history)

    def all_records(self):
        return list(self._history) + [
            record for record in self._result.records if record not in self._history
        ]

    def records(self):
        return list(self._result.records)

    def pending(self):
        return list(self._result.pending)

    def pending_cases(self):
        return list(self._result.pending_cases)

    def unsatisfied(self):
        return list(self._result.unsatisfied)

    def missing_originals(self):
        return list(self._result.missing_originals)

    def withdraw(self, slip):
        target = slip if isinstance(slip, (SignedSlip, ExistingRecord)) else SignedSlip.from_value(slip)
        removed = []
        for record in list(self._result.records) + list(self._history):
            if record not in removed and _same_identity(record, target):
                removed.append(record)
        for record in removed:
            if record in self._result.records:
                self._result.records.remove(record)
            if record in self._history:
                self._history.remove(record)
            self._occupied.difference_update(record.occurrence_keys())
            self.stats["withdrawn"] += 1
        return removed

    def withdraw_record(self, record):
        removed = []
        if record in self._result.records:
            self._result.records.remove(record)
            removed.append(record)
        if record in self._history:
            self._history.remove(record)
        self._occupied.difference_update(record.occurrence_keys())
        if removed:
            self.stats["withdrawn"] += 1
        return removed

    # Common method names used by callers.
    add = add_page
    process = reconcile
    reopen = reconcile
    run = reconcile


# Module-level compatibility aliases.
reconcile = reopen
reopen_pages = reopen
restore_records = restore
Occurrence = Origin
Candidate = RecordAlternative

__all__ = [
    "APPEARANCE",
    "AllowedNumber",
    "CONFLICT",
    "CONFIRMED",
    "Candidate",
    "ExistingRecord",
    "GOODS_LABEL",
    "GOODS_TAG",
    "MISSING_NUMBER",
    "MissingOriginal",
    "Occurrence",
    "Origin",
    "PENDING",
    "Page",
    "PendingCase",
    "REWEIGH",
    "ReconciledRecord",
    "RecordAlternative",
    "ReopenResult",
    "RowFile",
    "RowFileError",
    "SHEETS",
    "SignedIdentity",
    "SignedSlip",
    "SourceRow",
    "TAG",
    "UNSATISFIED",
    "Unsatisfied",
    "VISUAL",
    "WEIGHT",
    "canonical_sheet",
    "reconcile",
    "reopen",
    "reopen_pages",
    "restore",
    "restore_records",
    "withdraw",
]


