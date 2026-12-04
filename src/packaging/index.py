# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the BSD License. See the LICENSE file in the root of this repository
# for complete details.
"""An append-only index of package release records with paged queries.

An :class:`ReleaseArchive` records every version string it receives, in
reception order.  Each :class:`ReleaseRecord` keeps its own archive number and
the exact version literal; equal versions and equal literals are never
collapsed.  Withdrawing a record creates a new archive revision without
removing the record, and restoring it creates another revision.

A :class:`ReleaseIndex` answers queries against a pinned revision and an
original ingestion-position interval.  It applies
:meth:`~packaging.specifiers.SpecifierSet.filter` exactly once to the records
of the whole interval, then serves pages of that result.  Cursors pin the
revision, the query interval, the specifier, and the prerelease policy, and
carry an HMAC signature.

.. testsetup::

    from packaging.index import ReleaseArchive, ReleaseIndex
    from packaging.specifiers import SpecifierSet
"""

from __future__ import annotations

__lazy_modules__ = {
    "base64",
    "copy",
    "collections.abc",
    "dataclasses",
    "enum",
    "hashlib",
    "hmac",
    "json",
    "secrets",
    f"{__spec__.parent}.specifiers",
    f"{__spec__.parent}.version",
}

import base64
import copy
import dataclasses
import enum
import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .specifiers import SpecifierSet
from .version import InvalidVersion, Version

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

RecordInput = str | tuple[int, str] | Mapping[str, object]

__all__ = [
    "Archive",
    "ArchiveRevision",
    "Cursor",
    "Index",
    "InvalidCursor",
    "PackageArchive",
    "PackageIndex",
    "Page",
    "PrereleaseDecision",
    "QueryExplanation",
    "QueryPage",
    "Record",
    "ReleaseArchive",
    "ReleaseIndex",
    "ReleaseRecord",
    "Revision",
    "SuppressionReason",
    "UnknownRevision",
    "build_index",
    "index_releases",
]


def __dir__() -> list[str]:
    return __all__


class UnknownRevision(KeyError):
    """Raised when a cursor names an archive revision that no longer exists."""


class InvalidCursor(ValueError):
    """Raised when a cursor is malformed, altered, or names an impossible page."""


class SuppressionReason(enum.Enum):
    """Why a prerelease record was not yielded."""

    PRERELEASES_FALSE = "prereleases=False"
    FINAL_RELEASE_PRESENT = "final release in range"


def _parse_version(version: str) -> Version | None:
    try:
        return Version(version)
    except InvalidVersion:
        return None


@dataclasses.dataclass(frozen=True, slots=True)
class ReleaseRecord:
    """One received release record.

    ``archive_number`` is the record's own identity, ``version`` is the exact
    string that was ingested, and ``position`` is the zero-based location in
    reception order.  None of these are unique keys for the others: the same
    version may appear any number of times.
    """

    archive_number: int
    version: str
    position: int
    parsed: Version | None = dataclasses.field(default=None, repr=False, compare=False)
    is_prerelease: bool = dataclasses.field(default=False, init=False)

    def __post_init__(self) -> None:
        is_prerelease = bool(self.parsed and self.parsed.is_prerelease)
        object.__setattr__(self, "is_prerelease", is_prerelease)

    @property
    def raw_version(self) -> str:
        """The exact version literal as received."""
        return self.version

    @property
    def ingest_position(self) -> int:
        """The zero-based reception position."""
        return self.position

    def __str__(self) -> str:
        return self.version


@dataclasses.dataclass(frozen=True, slots=True, eq=False)
class ArchiveRevision:
    """An immutable view of an archive at one revision."""

    number: int
    parent: int | None
    operation: str
    record_count: int
    active_numbers: frozenset[int]
    _archive: ReleaseArchive = dataclasses.field(repr=False, compare=False)

    @property
    def records(self) -> tuple[ReleaseRecord, ...]:
        """Every record known when this revision was created."""
        return tuple(self._archive._records[: self.record_count])  # noqa: SLF001

    @property
    def active_records(self) -> tuple[ReleaseRecord, ...]:
        """The records not withdrawn at this revision, in reception order."""
        active = self.active_numbers
        return tuple(
            record
            for record in self._archive._records[: self.record_count]  # noqa: SLF001
            if record.archive_number in active
        )

    @property
    def withdrawn_records(self) -> tuple[ReleaseRecord, ...]:
        """The records withdrawn at this revision, in reception order."""
        active = self.active_numbers
        return tuple(
            record
            for record in self._archive._records[: self.record_count]  # noqa: SLF001
            if record.archive_number not in active
        )

    def interval(self, start: int, stop: int) -> tuple[ReleaseRecord, ...]:
        """Active records in the half-open original-position interval."""
        active = self.active_numbers
        return tuple(
            record
            for record in self._archive._records[start:stop]  # noqa: SLF001
            if record.archive_number in active
        )

    @property
    def revision(self) -> int:
        """Alias for :attr:`number`."""
        return self.number

    def __len__(self) -> int:
        return len(self.active_numbers)

    def __iter__(self) -> Iterator[ReleaseRecord]:
        return iter(self.active_records)

    def __contains__(self, archive_number: object) -> bool:
        return archive_number in self.active_numbers


class ReleaseArchive:
    """An append-only archive of release records with immutable revisions.

    Every append, withdrawal, and restoration produces a new revision.  Old
    revisions remain usable, so cursors signed against them keep their
    snapshot of the archive even after later changes.
    """

    def __init__(
        self, versions: Iterable[RecordInput] | RecordInput | None = None
    ) -> None:
        self._records: list[ReleaseRecord] = []
        self._by_number: dict[int, ReleaseRecord] = {}
        self._revisions: list[ArchiveRevision] = []
        self._active_numbers = frozenset[int]()
        self._number = 0
        self._revisions.append(
            ArchiveRevision(
                number=0,
                parent=None,
                operation="init",
                record_count=0,
                active_numbers=self._active_numbers,
                _archive=self,
            )
        )

        if versions is not None:
            if isinstance(versions, str):
                versions = (versions,)
            for version in versions:
                self.append(version)

    @property
    def revision(self) -> int:
        """The number of the current revision."""
        return self._number

    @property
    def archive_version(self) -> int:
        """Alias for :attr:`revision`."""
        return self._number

    @property
    def current_revision(self) -> ArchiveRevision:
        """The current :class:`ArchiveRevision`."""
        return self._revisions[-1]

    @property
    def revisions(self) -> tuple[ArchiveRevision, ...]:
        """All retained revisions, oldest first."""
        return tuple(self._revisions)

    @property
    def records(self) -> tuple[ReleaseRecord, ...]:
        """Every record ever received, in reception order."""
        return tuple(self._records)

    @property
    def active_records(self) -> tuple[ReleaseRecord, ...]:
        """Records active in the current revision, in reception order."""
        return self.current_revision.active_records

    @property
    def withdrawn_records(self) -> tuple[ReleaseRecord, ...]:
        """Records withdrawn in the current revision, in reception order."""
        return self.current_revision.withdrawn_records

    def snapshot(self, revision: int | None = None) -> ArchiveRevision:
        """Return the immutable revision, defaulting to the current one."""
        if revision is None:
            return self.current_revision
        try:
            return self._revisions[revision]
        except IndexError:
            raise UnknownRevision(f"unknown archive revision: {revision!r}") from None

    def record(self, archive_number: int) -> ReleaseRecord:
        """Return the record with *archive_number*."""
        try:
            return self._by_number[archive_number]
        except KeyError:
            raise KeyError(f"unknown archive number: {archive_number!r}") from None

    def append(
        self,
        version: RecordInput,
        archive_number: int | None = None,
        *,
        approved_by: str | None = None,
    ) -> ReleaseRecord:
        """Append one record and return it.

        *version* is either a version literal or a ``(archive_number, version)``
        pair, or a mapping with those two keys. Duplicate versions and
        duplicate literals are retained as separate records. An explicit
        archive number must be unique and positive.
        """
        if archive_number is None and not isinstance(version, str):
            if isinstance(version, Mapping):
                archive_number = version["archive_number"]
                version = version["version"]
            else:
                archive_number, version = version
        if not isinstance(version, str):
            raise TypeError("version must be a string")
        if not isinstance(archive_number, (int, type(None))) or isinstance(
            archive_number, bool
        ):
            raise TypeError("archive_number must be an integer")
        if archive_number is None:
            archive_number = max(self._by_number, default=0) + 1
        if archive_number <= 0:
            raise ValueError("archive_number must be positive")
        if archive_number in self._by_number:
            raise ValueError(f"duplicate archive number: {archive_number!r}")

        record = ReleaseRecord(
            archive_number=archive_number,
            version=version,
            position=len(self._records),
            parsed=_parse_version(version),
        )
        self._records.append(record)
        self._by_number[archive_number] = record
        active = self._active_numbers | {archive_number}
        self._commit("append", active, record.position + 1, approved_by=approved_by)
        return record

    def append_many(
        self, versions: Iterable[RecordInput]
    ) -> tuple[ReleaseRecord, ...]:
        """Append several records, returning them in reception order."""
        return tuple(self.append(version) for version in versions)

    add = append
    ingest = append

    def retract(
        self,
        archive_number: int,
        *,
        approved_by: str | None = None,
    ) -> int:
        """Withdraw an active record by its archive number; return the new revision.

        Withdrawal never removes the record.  A later query against the new
        revision skips it, while an old cursor continues to use the old
        snapshot.
        """
        record = self.record(archive_number)
        if archive_number not in self._active_numbers:
            raise ValueError(f"archive number is already withdrawn: {archive_number!r}")
        active = self._active_numbers - {archive_number}
        self._commit(
            f"retract:{record.archive_number}",
            active,
            len(self._records),
            approved_by=approved_by,
        )
        return self._number

    withdraw = retract
    remove = retract

    def restore(
        self,
        archive_number: int,
        *,
        approved_by: str | None = None,
    ) -> int:
        """Restore a withdrawn record by its archive number; return the new revision."""
        record = self.record(archive_number)
        if archive_number in self._active_numbers:
            raise ValueError(f"archive number is already active: {archive_number!r}")
        active = self._active_numbers | {archive_number}
        self._commit(
            f"restore:{record.archive_number}",
            active,
            len(self._records),
            approved_by=approved_by,
        )
        return self._number

    reinstate = restore
    readd = restore

    def __copy__(self) -> ReleaseArchive:
        clone = type(self).__new__(type(self))
        clone._records = self._records.copy()
        clone._by_number = self._by_number.copy()
        clone._revisions = self._revisions.copy()
        clone._active_numbers = self._active_numbers
        clone._number = self._number
        clone._revisions = [
            dataclasses.replace(
                revision,
                _archive=clone,
            )
            for revision in self._revisions
        ]
        return clone

    def _commit(
        self,
        operation: str,
        active: frozenset[int],
        record_count: int,
        *,
        approved_by: str | None,
    ) -> None:
        self._active_numbers = active
        self._number += 1
        if approved_by is not None:
            operation = f"{operation}:{approved_by}"
        self._revisions.append(
            ArchiveRevision(
                number=self._number,
                parent=self._number - 1,
                operation=operation,
                record_count=record_count,
                active_numbers=active,
                _archive=self,
            )
        )

    def __len__(self) -> int:
        return len(self._active_numbers)

    def __iter__(self) -> Iterator[ReleaseRecord]:
        return iter(self.active_records)

    def __contains__(self, archive_number: object) -> bool:
        return archive_number in self._active_numbers


class Cursor(str):
    """An opaque, signed page cursor.

    The value is a string token, so it can be stored and passed back to
    :meth:`ReleaseIndex.page` directly.  The token encodes and authenticates
    the archive revision, query interval, specifier, prerelease policy, page
    size, and offset.
    """

    revision: int
    offset: int
    page_size: int

    def __new__(
        cls,
        token: str,
        *,
        revision: int = 0,
        offset: int = 0,
        page_size: int = 0,
    ) -> Cursor:
        instance = str.__new__(cls, token)
        instance.revision = revision
        instance.offset = offset
        instance.page_size = page_size
        return instance

    def __repr__(self) -> str:
        return f"<Cursor revision={self.revision} offset={self.offset}>"


@dataclasses.dataclass(frozen=True, slots=True)
class PrereleaseDecision:
    """The decision made for one matching prerelease record."""

    record: ReleaseRecord
    admitted: bool
    reason: str
    evidence: tuple[ReleaseRecord, ...] = ()

    @property
    def suppressed(self) -> bool:
        """Whether this prerelease was withheld."""
        return not self.admitted

    @property
    def fallback(self) -> bool:
        """Whether this prerelease was admitted only because no final matched."""
        return self.admitted and self.reason == "no-final-release-in-range"

    @property
    def final_evidence(self) -> tuple[ReleaseRecord, ...]:
        """In-range final records that justify the decision."""
        return self.evidence


@dataclasses.dataclass(frozen=True, slots=True)
class QueryExplanation:
    """The prerelease decisions and the final-release evidence behind them."""

    revision: int
    start: int
    stop: int
    specifier: SpecifierSet
    prereleases: bool | None
    records: tuple[ReleaseRecord, ...]
    suppressed: tuple[ReleaseRecord, ...]
    decisions: tuple[PrereleaseDecision, ...]
    final_evidence: tuple[ReleaseRecord, ...]
    fallback: bool
    reason: str

    @property
    def archive_version(self) -> int:
        """Alias for :attr:`revision`."""
        return self.revision

    @property
    def yielded(self) -> tuple[ReleaseRecord, ...]:
        """Records admitted by the query."""
        return self.records

    def reason_for(self, record: ReleaseRecord | int) -> str | None:
        """Return the decision reason for a record or archive number."""
        archive_number = (
            record if isinstance(record, int) else record.archive_number
        )
        for decision in self.decisions:
            if decision.record.archive_number == archive_number:
                return decision.reason
        return None


@dataclasses.dataclass(frozen=True, slots=True)
class QueryPage:
    """One page of records from a pinned query."""

    records: tuple[ReleaseRecord, ...]
    next_cursor: Cursor | None
    revision: int
    start: int
    stop: int
    specifier: SpecifierSet
    prereleases: bool | None
    decisions: tuple[PrereleaseDecision, ...] = ()
    final_evidence: tuple[ReleaseRecord, ...] = ()
    fallback: bool = False
    reason: str = ""

    @property
    def items(self) -> tuple[ReleaseRecord, ...]:
        """Alias for :attr:`records`."""
        return self.records

    @property
    def results(self) -> tuple[ReleaseRecord, ...]:
        """Alias for :attr:`records`."""
        return self.records

    @property
    def versions(self) -> tuple[str, ...]:
        """The exact version literals of the records on this page."""
        return tuple(record.version for record in self.records)

    @property
    def archive_numbers(self) -> tuple[int, ...]:
        """The archive numbers of the records on this page."""
        return tuple(record.archive_number for record in self.records)

    @property
    def cursor(self) -> Cursor | None:
        """Alias for :attr:`next_cursor`."""
        return self.next_cursor

    @property
    def has_more(self) -> bool:
        """Whether another page is available."""
        return self.next_cursor is not None

    @property
    def done(self) -> bool:
        """Whether this is the final page."""
        return self.next_cursor is None

    @property
    def suppressed(self) -> tuple[ReleaseRecord, ...]:
        """Prerelease records withheld from the whole query."""
        return tuple(
            decision.record for decision in self.decisions if decision.suppressed
        )

    @property
    def suppressed_records(self) -> tuple[ReleaseRecord, ...]:
        """Alias for :attr:`suppressed`."""
        return self.suppressed

    @property
    def evidence(self) -> tuple[ReleaseRecord, ...]:
        """Alias for :attr:`final_evidence`."""
        return self.final_evidence

    @property
    def archive_version(self) -> int:
        """Alias for :attr:`revision`."""
        return self.revision

    @property
    def range(self) -> tuple[int, int]:
        """The original ingestion-position interval, half-open."""
        return (self.start, self.stop)

    def reason_for(self, record: ReleaseRecord | int) -> str | None:
        """Return the prerelease decision reason for a record or archive number."""
        archive_number = (
            record if isinstance(record, int) else record.archive_number
        )
        for decision in self.decisions:
            if decision.record.archive_number == archive_number:
                return decision.reason
        return None

    def explain(self) -> QueryExplanation:
        """Return the query-level explanation."""
        return _explanation(
            revision=self.revision,
            start=self.start,
            stop=self.stop,
            specifier=self.specifier,
            prereleases=self.prereleases,
            records=self.records,
            decisions=self.decisions,
            final_evidence=self.final_evidence,
            fallback=self.fallback,
            reason=self.reason,
        )

    def __iter__(self) -> Iterator[ReleaseRecord]:
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, index: int) -> ReleaseRecord:
        return self.records[index]


def _explanation(
    *,
    revision: int,
    start: int,
    stop: int,
    specifier: SpecifierSet,
    prereleases: bool | None,
    records: tuple[ReleaseRecord, ...],
    decisions: tuple[PrereleaseDecision, ...],
    final_evidence: tuple[ReleaseRecord, ...],
    fallback: bool,
    reason: str,
) -> QueryExplanation:
    return QueryExplanation(
        revision=revision,
        start=start,
        stop=stop,
        specifier=specifier,
        prereleases=prereleases,
        records=records,
        suppressed=tuple(d.record for d in decisions if d.suppressed),
        decisions=decisions,
        final_evidence=final_evidence,
        fallback=fallback,
        reason=reason,
    )


@dataclasses.dataclass(frozen=True, slots=True)
class _PreparedQuery:
    records: tuple[ReleaseRecord, ...]
    decisions: tuple[PrereleaseDecision, ...]
    final_evidence: tuple[ReleaseRecord, ...]
    fallback: bool
    reason: str


class ReleaseIndex:
    """A paged query index over a :class:`ReleaseArchive`.

    The index applies the native :class:`~packaging.specifiers.SpecifierSet`
    filter once per prepared query and caches only queries that were actually
    requested.  It never precomputes a cross product of specifiers and ranges.
    """

    _CACHE_LIMIT = 64

    def __init__(
        self,
        archive: ReleaseArchive | Iterable[RecordInput] | RecordInput | None = None,
        *,
        versions: Iterable[RecordInput] | RecordInput | None = None,
        secret: bytes | str | None = None,
    ) -> None:
        if isinstance(archive, ReleaseArchive):
            self.archive = archive
            if versions is not None:
                raise TypeError("pass either archive or versions, not both")
        else:
            if archive is not None and versions is not None:
                raise TypeError("pass either archive or versions, not both")
            self.archive = ReleaseArchive(archive if archive is not None else versions)

        if secret is None:
            secret = secrets.token_bytes(32)
        elif isinstance(secret, str):
            secret = secret.encode("utf-8")
        elif not isinstance(secret, bytes):
            raise TypeError("secret must be bytes or str")
        self._secret = secret
        self._cache: dict[tuple[int, tuple[Any, ...]], _PreparedQuery] = {}
        self._cursor_cache: dict[str, _PreparedQuery] = {}

    def __copy__(self) -> ReleaseIndex:
        clone = type(self).__new__(type(self))
        clone.archive = copy.copy(self.archive)
        clone._secret = self._secret
        clone._cache = self._cache.copy()
        clone._cursor_cache = self._cursor_cache.copy()
        return clone

    @property
    def secret(self) -> bytes:
        """The HMAC key used to sign cursors."""
        return self._secret

    @classmethod
    def from_versions(
        cls,
        versions: Iterable[RecordInput],
        *,
        secret: bytes | str | None = None,
    ) -> ReleaseIndex:
        """Build an index and archive from an iterable of version strings."""
        return cls(versions, secret=secret)

    @property
    def revision(self) -> int:
        """The archive's current revision."""
        return self.archive.revision

    @property
    def archive_version(self) -> int:
        """Alias for :attr:`revision`."""
        return self.archive.revision

    @property
    def records(self) -> tuple[ReleaseRecord, ...]:
        """Every archive record, in reception order."""
        return self.archive.records

    @property
    def active_records(self) -> tuple[ReleaseRecord, ...]:
        """Active records in the current revision."""
        return self.archive.active_records

    @property
    def withdrawn_records(self) -> tuple[ReleaseRecord, ...]:
        """Withdrawn records in the current revision."""
        return self.archive.withdrawn_records

    def append(
        self,
        version: str,
        archive_number: int | None = None,
        *,
        approved_by: str | None = None,
    ) -> ReleaseRecord:
        """Append a record to the underlying archive."""
        return self.archive.append(
            version, archive_number, approved_by=approved_by
        )

    add = append
    ingest = append

    def append_many(self, versions: Iterable[str]) -> tuple[ReleaseRecord, ...]:
        """Append several records, returning them in reception order."""
        return self.archive.append_many(versions)

    def retract(
        self,
        archive_number: int,
        *,
        approved_by: str | None = None,
    ) -> int:
        """Withdraw a record and return the new revision."""
        return self.archive.retract(archive_number, approved_by=approved_by)

    withdraw = retract
    remove = retract

    def restore(
        self,
        archive_number: int,
        *,
        approved_by: str | None = None,
    ) -> int:
        """Restore a withdrawn record and return the new revision."""
        return self.archive.restore(archive_number, approved_by=approved_by)

    reinstate = restore
    readd = restore

    def query(
        self,
        specifier: SpecifierSet | str = "",
        start: int = 0,
        stop: int | None = None,
        prereleases: bool | None = None,
        *,
        revision: int | None = None,
        page_size: int = 10,
        end: int | None = None,
        limit: int | None = None,
    ) -> QueryPage:
        """Prepare a pinned query and return its first page.

        *start* and *stop* are original ingestion positions with a half-open
        interval.  *stop* may be omitted to run to the end of the pinned
        revision.  *revision* defaults to the archive's current revision.
        """
        if end is not None:
            if stop is not None:
                raise TypeError("pass either stop or end, not both")
            stop = end
        if limit is not None:
            page_size = limit
        if page_size <= 0:
            raise ValueError("page_size must be positive")

        pinned = self.archive.snapshot(revision)
        start, stop = self._resolve_interval(pinned, start, stop)
        spec = (
            specifier
            if isinstance(specifier, SpecifierSet)
            else SpecifierSet(specifier)
        )
        prepared = self._prepare(pinned, spec, prereleases, start, stop)
        return self._page_from_prepared(
            prepared,
            revision=pinned.number,
            start=start,
            stop=stop,
            specifier=spec,
            prereleases=prereleases,
            offset=0,
            page_size=page_size,
        )

    def query_at(
        self,
        revision: int,
        specifier: SpecifierSet | str = "",
        start: int = 0,
        stop: int | None = None,
        prereleases: bool | None = None,
        *,
        page_size: int = 10,
    ) -> QueryPage:
        """Query a specific archive revision, even after newer ones exist."""
        return self.query(
            specifier,
            start,
            stop,
            prereleases,
            revision=revision,
            page_size=page_size,
        )

    def page(
        self,
        cursor: Cursor | str,
        *,
        page_size: int | None = None,
    ) -> QueryPage:
        """Return the page named by a signed cursor."""
        token = str(cursor)
        payload = self._decode_cursor(token)
        spec = SpecifierSet(payload["specifier"], prereleases=payload["configured"])
        prepared = self._cursor_cache.get(token)
        if prepared is None:
            revision = self.archive.snapshot(payload["revision"])
            prepared = self._prepare(
                revision,
                spec,
                payload["prereleases"],
                payload["start"],
                payload["stop"],
            )
        size = payload["page_size"] if page_size is None else page_size
        if size <= 0:
            raise ValueError("page_size must be positive")
        offset = payload["offset"]
        if offset > len(prepared.records):
            raise InvalidCursor("cursor offset is past the end of the query")
        return self._page_from_prepared(
            prepared,
            revision=payload["revision"],
            start=payload["start"],
            stop=payload["stop"],
            specifier=spec,
            prereleases=payload["prereleases"],
            offset=offset,
            page_size=size,
        )

    next_page = page

    def scan(
        self,
        specifier: SpecifierSet | str = "",
        start: int = 0,
        stop: int | None = None,
        prereleases: bool | None = None,
        *,
        revision: int | None = None,
        page_size: int = 10,
    ) -> Iterator[QueryPage]:
        """Yield every page of a query in order."""
        page = self.query(
            specifier,
            start,
            stop,
            prereleases,
            revision=revision,
            page_size=page_size,
        )
        while True:
            yield page
            if page.next_cursor is None:
                return
            page = self.page(page.next_cursor, page_size=page_size)

    def pages(
        self,
        specifier: SpecifierSet | str = "",
        start: int = 0,
        stop: int | None = None,
        prereleases: bool | None = None,
        *,
        revision: int | None = None,
        page_size: int = 10,
    ) -> Iterator[QueryPage]:
        """Alias for :meth:`scan`."""
        return self.scan(
            specifier,
            start,
            stop,
            prereleases,
            revision=revision,
            page_size=page_size,
        )

    def filter(
        self,
        specifier: SpecifierSet | str = "",
        start: int = 0,
        stop: int | None = None,
        prereleases: bool | None = None,
        *,
        revision: int | None = None,
    ) -> list[ReleaseRecord]:
        """Return every record the query admits, not just one page."""
        page = self.query(
            specifier,
            start,
            stop,
            prereleases,
            revision=revision,
            page_size=self._all_page_size(),
        )
        return list(page.records)

    select = filter

    def explain(
        self,
        cursor: Cursor | str | QueryPage,
        archive_number: int | None = None,
    ) -> QueryExplanation:
        """Return the explanation carried by a cursor or page."""
        if isinstance(cursor, QueryPage):
            explanation = cursor.explain()
        else:
            page = self.page(cursor)
            explanation = page.explain()
        if archive_number is None:
            return explanation
        reason = explanation.reason_for(archive_number)
        if reason is None:
            raise KeyError(
                f"no prerelease decision for archive number: {archive_number!r}"
            )
        return explanation

    def evidence(
        self,
        cursor: Cursor | str | QueryPage,
        archive_number: int | None = None,
    ) -> QueryExplanation:
        """Alias for :meth:`explain`."""
        return self.explain(cursor, archive_number)

    def clear_query_cache(self) -> None:
        """Drop cached prepared queries."""
        self._cache.clear()
        self._cursor_cache.clear()

    def _all_page_size(self) -> int:
        return max(len(self.archive.records), 1)

    def _resolve_interval(
        self,
        revision: ArchiveRevision,
        start: int,
        stop: int | None,
    ) -> tuple[int, int]:
        if not isinstance(start, int) or isinstance(start, bool):
            raise TypeError("start must be an integer")
        if stop is None:
            stop = revision.record_count
        if not isinstance(stop, int) or isinstance(stop, bool):
            raise TypeError("stop must be an integer")

        count = revision.record_count
        if start < 0:
            start = max(count + start, 0)
        if stop < 0:
            stop = max(count + stop, 0)
        start = min(max(start, 0), count)
        stop = min(max(stop, 0), count)
        if stop < start:
            stop = start
        return start, stop

    def _prepare(
        self,
        revision: ArchiveRevision,
        spec: SpecifierSet,
        prereleases: bool | None,
        start: int,
        stop: int,
    ) -> _PreparedQuery:
        key = self._query_key(revision, spec, prereleases, start, stop)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        records = revision.interval(start, stop)
        if not records:
            prepared = _PreparedQuery((), (), (), False, "empty range")
        else:
            prepared = self._prepare_records(records, spec, prereleases)

        if len(self._cache) >= self._CACHE_LIMIT:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = prepared
        return prepared

    @staticmethod
    def _prepare_records(
        records: tuple[ReleaseRecord, ...],
        spec: SpecifierSet,
        prereleases: bool | None,
    ) -> _PreparedQuery:
        def key(record: ReleaseRecord) -> str:
            return record.version

        # The native filter runs once over the whole interval.  Its output
        # is the authoritative page sequence; the remaining bookkeeping only
        # classifies records it withheld.
        admitted = tuple(spec.filter(records, prereleases=prereleases, key=key))
        admitted_numbers = {record.archive_number for record in admitted}
        candidates = tuple(
            record
            for record in records
            if record.archive_number in admitted_numbers
            or spec.contains(record.version, prereleases=True)
        )

        effective = prereleases
        if effective is None and spec.prereleases is not None:
            effective = spec.prereleases

        final_candidates = tuple(
            record
            for record in candidates
            if record.parsed is not None and not record.parsed.is_prerelease
        )
        final_evidence = tuple(
            record
            for record in admitted
            if record.parsed is not None and not record.parsed.is_prerelease
        )

        decisions: list[PrereleaseDecision] = []
        for record in candidates:
            if record.parsed is None or not record.parsed.is_prerelease:
                continue
            is_admitted = record.archive_number in admitted_numbers
            if is_admitted:
                if effective is True:
                    reason = "explicit prereleases=True"
                else:
                    reason = "no-final-release-in-range"
                evidence: tuple[ReleaseRecord, ...] = ()
            else:
                if effective is False:
                    reason = SuppressionReason.PRERELEASES_FALSE.value
                else:
                    reason = SuppressionReason.FINAL_RELEASE_PRESENT.value
                evidence = final_evidence
            decisions.append(
                PrereleaseDecision(
                    record=record,
                    admitted=is_admitted,
                    reason=reason,
                    evidence=evidence,
                )
            )

        suppressed = tuple(d.record for d in decisions if d.suppressed)
        fallback = bool(
            effective is None
            and not final_candidates
            and any(d.fallback for d in decisions)
        )
        if suppressed:
            if effective is False:
                reason = "prereleases suppressed by prereleases=False"
            else:
                reason = "prereleases suppressed by final releases in range"
        elif fallback:
            reason = "prerelease fallback: no final release in range"
        elif effective is True:
            reason = "prereleases explicitly enabled"
        else:
            reason = "no prerelease decision"

        return _PreparedQuery(
            records=admitted,
            decisions=tuple(decisions),
            final_evidence=final_evidence,
            fallback=fallback,
            reason=reason,
        )

    def _page_from_prepared(
        self,
        prepared: _PreparedQuery,
        *,
        revision: int,
        start: int,
        stop: int,
        specifier: SpecifierSet,
        prereleases: bool | None,
        offset: int,
        page_size: int,
    ) -> QueryPage:
        end = offset + page_size
        records = prepared.records[offset:end]
        next_cursor: Cursor | None = None
        if end < len(prepared.records):
            next_cursor = self._encode_cursor(
                revision=revision,
                specifier=specifier,
                prereleases=prereleases,
                start=start,
                stop=stop,
                offset=end,
                page_size=page_size,
            )
            self._cursor_cache[str(next_cursor)] = prepared
            if len(self._cursor_cache) > self._CACHE_LIMIT:
                self._cursor_cache.pop(next(iter(self._cursor_cache)))
        return QueryPage(
            records=records,
            next_cursor=next_cursor,
            revision=revision,
            start=start,
            stop=stop,
            specifier=specifier,
            prereleases=prereleases,
            decisions=prepared.decisions,
            final_evidence=prepared.final_evidence,
            fallback=prepared.fallback,
            reason=prepared.reason,
        )

    @staticmethod
    def _query_key(
        revision: ArchiveRevision,
        spec: SpecifierSet,
        prereleases: bool | None,
        start: int,
        stop: int,
    ) -> tuple[int, tuple[Any, ...]]:
        return (
            revision.number,
            (
                str(spec),
                spec._prereleases,  # noqa: SLF001
                prereleases,
                start,
                stop,
            ),
        )

    def _encode_cursor(
        self,
        *,
        revision: int,
        specifier: SpecifierSet,
        prereleases: bool | None,
        start: int,
        stop: int,
        offset: int,
        page_size: int,
    ) -> Cursor:
        payload = {
            "revision": revision,
            "specifier": str(specifier),
            "configured": specifier._prereleases,  # noqa: SLF001
            "prereleases": prereleases,
            "start": start,
            "stop": stop,
            "offset": offset,
            "page_size": page_size,
        }
        encoded = (
            base64.urlsafe_b64encode(
                json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
                    "utf-8"
                )
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        signature = hmac.new(
            self._secret, encoded.encode("ascii"), hashlib.sha256
        ).hexdigest()
        token = f"{encoded}.{signature}"
        return Cursor(
            token,
            revision=revision,
            offset=offset,
            page_size=page_size,
        )

    def _decode_cursor(self, cursor: Cursor | str) -> dict[str, Any]:
        token = str(cursor)
        try:
            encoded, signature = token.rsplit(".", 1)
        except ValueError:
            raise InvalidCursor("cursor is not a signed token") from None
        expected = hmac.new(
            self._secret, encoded.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise InvalidCursor("cursor signature is invalid")
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise InvalidCursor("cursor payload is malformed") from exc
        if not isinstance(payload, dict):
            raise InvalidCursor("cursor payload is malformed")
        required = {
            "revision",
            "specifier",
            "configured",
            "prereleases",
            "start",
            "stop",
            "offset",
            "page_size",
        }
        if set(payload) != required:
            raise InvalidCursor("cursor payload is malformed")
        if not isinstance(payload["revision"], int) or payload["revision"] < 0:
            raise InvalidCursor("cursor revision is invalid")
        if not isinstance(payload["specifier"], str):
            raise InvalidCursor("cursor specifier is invalid")
        if payload["configured"] not in (None, True, False):
            raise InvalidCursor("cursor prerelease configuration is invalid")
        if payload["prereleases"] not in (None, True, False):
            raise InvalidCursor("cursor prerelease policy is invalid")
        for field in ("start", "stop", "offset", "page_size"):
            if not isinstance(payload[field], int) or isinstance(payload[field], bool):
                raise InvalidCursor(f"cursor {field} is invalid")
        if payload["start"] < 0 or payload["stop"] < payload["start"]:
            raise InvalidCursor("cursor interval is invalid")
        if payload["offset"] < 0 or payload["page_size"] <= 0:
            raise InvalidCursor("cursor page position is invalid")
        return payload


# The names below are deliberate aliases for the vocabulary used by callers.
Archive = ReleaseArchive
Index = ReleaseIndex
PackageArchive = ReleaseArchive
PackageIndex = ReleaseIndex
Page = QueryPage
Record = ReleaseRecord
Revision = ArchiveRevision


def build_index(
    versions: Iterable[RecordInput],
    *,
    secret: bytes | str | None = None,
) -> ReleaseIndex:
    """Build a :class:`ReleaseIndex` from an iterable of version strings."""
    return ReleaseIndex.from_versions(versions, secret=secret)


def index_releases(
    versions: Iterable[RecordInput],
    *,
    secret: bytes | str | None = None,
) -> ReleaseIndex:
    """Alias for :func:`build_index`."""
    return build_index(versions, secret=secret)
