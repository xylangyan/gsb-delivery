"""Identity, provenance and verdict models for the audit engine.

The audit never trusts a literal sheet name. A cell is addressed through three
stable identifiers:

* ``workbook_id`` - the real identity of the workbook package;
* ``sheet_id``    - the stable sheet identity that survives renames;
* ``row``/``col`` - the zero based cell address within that sheet.

Cell revisions and the dependency versions recorded by the approval manifest
are compared against those identifiers, so a renamed or duplicated sheet with
the same literal name can never be confused with the attested one.
"""

from dataclasses import dataclass
from types import MappingProxyType

# Origin kinds describe where the stored value actually came from.
ORIGIN_CONSTANT = 'constant'
ORIGIN_FORMULA_CACHE = 'formula_cache'
ORIGIN_ERROR_CACHE = 'error_cache'
ORIGIN_NO_VALUE = 'no_value'

# Verdicts.
VERDICT_VERIFIED = 'verified'
VERDICT_STALE = 'stale'
VERDICT_UNAPPROVED = 'unapproved'


def cell_a1(row, col):
    """Convert a zero based row/column pair to an A1 style cell address."""
    name = ''
    index = col + 1
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return '{}{}'.format(name, row + 1)


@dataclass(frozen=True)
class WorkbookIdentity:
    """The real identity of a workbook package."""

    workbook_id: str
    revision: int = 0


@dataclass(frozen=True)
class SheetIdentity:
    """The stable identity of a sheet, independent of its current name."""

    sheet_id: str
    current_name: str
    revision: int = 0


@dataclass(frozen=True)
class RenameRecord:
    """A surviving entry in the sheet rename log."""

    sheet_id: str
    old_name: str
    new_name: str
    revision: int


@dataclass(frozen=True)
class CellRevision:
    """The immutable version coordinates of one cell."""

    workbook_id: str
    sheet_id: str
    row: int
    col: int
    revision: int
    dependency_versions: tuple = ()

    @property
    def key(self):
        return (self.workbook_id, self.sheet_id, self.row, self.col)

    @property
    def address(self):
        return cell_a1(self.row, self.col)


@dataclass(frozen=True)
class ApprovalEntry:
    """One attested cell line in the approval manifest."""

    workbook_id: str
    sheet_id: str
    row: int
    col: int
    revision: int
    dependency_versions: tuple = ()

    @property
    def key(self):
        return (self.workbook_id, self.sheet_id, self.row, self.col)


class ApprovalList(object):
    """The parsed approval manifest.

    The manifest maps a stable cell key to the approved cell revision and, for
    cached formula values, the approved revision of every dependency. Lookups
    never fall back to literal sheet names.
    """

    def __init__(self, entries=()):
        self._entries = {entry.key: entry for entry in entries}

    @classmethod
    def from_manifest(cls, manifest):
        """Build an approval list from a plain JSON compatible mapping."""
        entries = []
        for item in manifest.get('approvals', ()):
            dependencies = tuple(
                (str(dep['source']), int(dep['revision']))
                for dep in item.get('dependencies', ())
            )
            entries.append(ApprovalEntry(
                workbook_id=str(item['workbook_id']),
                sheet_id=str(item['sheet_id']),
                row=int(item['row']),
                col=int(item['col']),
                revision=int(item['revision']),
                dependency_versions=tuple(sorted(dependencies)),
            ))
        return cls(entries)

    def get(self, workbook_id, sheet_id, row, col):
        return self._entries.get((workbook_id, sheet_id, row, col))

    def __len__(self):
        return len(self._entries)

    def __contains__(self, key):
        return key in self._entries


@dataclass(frozen=True)
class EvidenceRecord(object):
    """The verdict and full provenance collected for one observed cell."""

    verdict: str
    workbook_id: str
    sheet_id: str
    row: int
    col: int
    origin_kind: str
    cell_revision: CellRevision
    has_cached_value: bool
    cached_value: object = None
    origin_ref: str = ''
    approved_dependency_versions: tuple = ()
    note: str = ''

    @property
    def key(self):
        return (self.workbook_id, self.sheet_id, self.row, self.col)

    @property
    def address(self):
        return cell_a1(self.row, self.col)

    @property
    def is_verified(self):
        return self.verdict == VERDICT_VERIFIED


ORIGIN_LABELS = MappingProxyType({
    ORIGIN_CONSTANT: 'constant',
    ORIGIN_FORMULA_CACHE: 'formula cache',
    ORIGIN_ERROR_CACHE: 'formula error cache',
    ORIGIN_NO_VALUE: 'stored blank',
})
