"""
Registration-aware adaptation for range and multirange archives.

Psycopg identifies PostgreSQL types by numeric oid.  An oid is only unique
inside one database: two archives may both contain a custom range type with
the same name, and they may even use the same numeric oid for unrelated
types.  This module adds the information needed to tell those cases apart
when data is reopened from an archive:

- :class:`TypeRegistration` records the source database, the type identity,
  the element type, the registration revision, and the time window in which
  the registration was valid.
- :class:`Batch` identifies a batch of data and the time it was received.
  A batch may only use a registration whose validity window contains its
  receipt time, in its own source database.
- :class:`Certificate` lists the batches approved to be issued together and
  the registration revision they must all use.  If no common revision can be
  found, a :class:`CertificateConflict` reports the conflicting columns.
- :class:`BatchDecoder` decodes one batch at a time, per column, in text,
  binary, array, and multirange form.  It therefore can't mix loaders which
  were in force in different batches.

The module deliberately doesn't replace the existing range adapters: it is a
compatibility layer for archives which need to record which registration was
actually used, rather than relying on the process-wide type registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from .. import errors as e
from ..abc import Buffer
from ..pq import Format
from .multirange import Multirange
from .range import Range, load_range_binary, load_range_text

__all__ = [
    "ArchiveConflict",
    "Batch",
    "BatchDecoder",
    "Certificate",
    "CertificateConflict",
    "ColumnReference",
    "RegistrationBook",
    "RegistrationConflict",
    "SigningScope",
    "TypeRegistration",
]

_KINDS = ("text", "binary", "array", "multirange")


class RegistrationConflict(e.ProgrammingError):
    """Base class for conflicts in a registration book."""


class ArchiveConflict(RegistrationConflict):
    """Raised when a batch has no valid registration in its source database."""


class CertificateConflict(RegistrationConflict):
    """Raised when approved batches don't share one registration revision.

    :ivar columns: names of the columns which caused the conflict.
    :ivar certificates: the certificates which were found to disagree.
    """

    def __init__(
        self,
        message: str,
        columns: Sequence[str] = (),
        certificates: Sequence["Certificate"] = (),
    ) -> None:
        super().__init__(message)
        self.columns = tuple(columns)
        self.certificates = tuple(certificates)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Batch:
    """A batch of data received from a source database.

    :param id: identifier of the batch, unique in the archive.
    :param database: identity of the database which produced the batch.
    :param received: time at which the batch was received.  A batch without
        a receipt time is not governed by registration validity windows.
    """

    id: str
    database: str
    received: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "received", _as_utc(self.received))


@dataclass(frozen=True)
class TypeRegistration:
    """A type registered in a source database.

    :param database: identity of the database the type belongs to.
    :param name: name of the type inside the database.
    :param oid: numeric oid of the type, unique only inside `database`.
    :param array_oid: oid of the type's array, if any.
    :param subtype_oid: oid of the element type, for range types.
    :param range_oid: oid of the range type, for multirange types.
    :param revision: revision of the registration.  Batches approved to be
        issued together must use the same revision.
    :param valid_from: beginning of the validity window; `!None` is unbounded.
    :param valid_to: end of the validity window; `!None` is unbounded.
    :param regtype: the SQL name of the type; defaults to `name`.
    """

    database: str
    name: str
    oid: int
    array_oid: int = 0
    subtype_oid: int = 0
    range_oid: int = 0
    revision: str = ""
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    regtype: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "valid_from", _as_utc(self.valid_from))
        object.__setattr__(self, "valid_to", _as_utc(self.valid_to))
        if not self.regtype:
            object.__setattr__(self, "regtype", self.name)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__qualname__}: {self.database}.{self.name}"
            f" (oid: {self.oid}, revision: {self.revision!r})>"
        )

    @property
    def is_range(self) -> bool:
        return bool(self.subtype_oid)

    @property
    def is_multirange(self) -> bool:
        return bool(self.range_oid)

    @property
    def is_array(self) -> bool:
        return bool(self.array_oid)

    @property
    def identity(self) -> tuple[str, str, str, int]:
        """Multi-field identity of the registration.

        The database is part of the identity, so simply reusing a numeric oid
        in another database doesn't make the registrations the same source.
        """
        return (self.database, self.revision, self.name, self.oid)

    def is_valid_at(self, when: datetime | None) -> bool:
        """Return `!True` if the registration is valid at the given time."""
        if when is None:
            return True
        when = _as_utc(when)
        assert when is not None
        if self.valid_from is not None and when < self.valid_from:
            return False
        if self.valid_to is not None and when >= self.valid_to:
            return False
        return True

    def covers_kind(self, kind: str) -> bool:
        """Return `!True` if the registration can describe a column kind."""
        if kind in ("text", "binary"):
            return True
        if kind == "multirange":
            return self.is_multirange
        if kind == "array":
            return self.is_array
        raise ValueError(f"unknown column kind {kind!r}")


@dataclass(frozen=True)
class ColumnReference:
    """Reference to a typed column in a batch.

    :param name: name of the column in the archive.
    :param kind: one of ``text``, ``binary``, ``array``, ``multirange``.
    :param oid: numeric oid found in the source archive, if any.
    :param array_oid: numeric array oid found in the source archive, if any.
    :param element_oid: numeric element oid found in the source archive, if
        any.
    """

    name: str
    kind: str
    oid: int = 0
    array_oid: int = 0
    element_oid: int = 0

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(
                f"unknown column kind {self.kind!r};"
                f" expected one of {', '.join(_KINDS)}"
            )

    @property
    def type_oid(self) -> int:
        """The oid of the column's own type."""
        if self.kind == "array" and self.array_oid:
            return self.array_oid
        return self.oid


class Certificate:
    """A certificate approving batches to be issued together.

    :param batches: ids of the batches approved for co-issuance.
    :param revision: the registration revision all the batches must use.
    :param columns: the columns covered by the certificate.  An empty
        sequence means the certificate covers every column.
    """

    def __init__(
        self,
        batches: Iterable[str],
        revision: str,
        columns: Iterable[str] = (),
    ) -> None:
        self.batches = tuple(dict.fromkeys(batches))
        self.revision = revision
        self.columns = tuple(dict.fromkeys(columns))

    def __repr__(self) -> str:
        return (
            f"<{type(self).__qualname__}:"
            f" batches={self.batches!r} revision={self.revision!r}>"
        )

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Certificate):
            return NotImplemented
        return (
            self.batches == other.batches
            and self.revision == other.revision
            and self.columns == other.columns
        )

    def __hash__(self) -> int:
        return hash((self.batches, self.revision, self.columns))


class RegistrationBook:
    """A collection of type registrations from one or more databases.

    The book indexes registrations by database, name, and oid, so resolving
    a batch doesn't require scanning unrelated historical registrations.
    """

    def __init__(self, registrations: Iterable[TypeRegistration] = ()) -> None:
        self._registrations: list[TypeRegistration] = []
        self._by_database: dict[str, list[TypeRegistration]] = {}
        self._by_name: dict[tuple[str, str], list[TypeRegistration]] = {}
        self._by_oid: dict[tuple[str, int], list[TypeRegistration]] = {}
        for info in registrations:
            self.add(info)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__qualname__}: {len(self._registrations)}"
            " registrations>"
        )

    def __iter__(self) -> Iterable[TypeRegistration]:
        return iter(self._registrations)

    def __len__(self) -> int:
        return len(self._registrations)

    def add(self, info: TypeRegistration) -> None:
        """Add a registration to the book."""
        self._registrations.append(info)
        self._by_database.setdefault(info.database, []).append(info)
        self._index(self._by_name, (info.database, info.name), info)
        self._index(self._by_name, (info.database, info.regtype), info)
        self._index(self._by_oid, (info.database, info.oid), info)
        if info.array_oid:
            self._index(self._by_oid, (info.database, info.array_oid), info)

    @staticmethod
    def _index(
        index: dict[Any, list[TypeRegistration]],
        key: Any,
        info: TypeRegistration,
    ) -> None:
        index.setdefault(key, []).append(info)

    def registrations(
        self, database: str | None = None
    ) -> list[TypeRegistration]:
        """Return the registrations, optionally restricted to a database."""
        if database is None:
            return list(self._registrations)
        return list(self._by_database.get(database, ()))

    def candidates(
        self,
        database: str,
        when: datetime | None,
        *,
        kind: str | None = None,
        oid: int | None = None,
        name: str | None = None,
        element_oid: int | None = None,
    ) -> list[TypeRegistration]:
        """Return all the registrations matching the criteria at a time."""
        pools: list[Iterable[TypeRegistration]] = []
        if oid is not None:
            pools.append(self._by_oid.get((database, oid), ()))
        if name is not None:
            pools.append(self._by_name.get((database, name), ()))
        if not pools:
            pools.append(self._by_database.get(database, ()))

        # Use a merged pool, not just the narrowest index: a registration
        # found by name may not be found by oid and vice versa.
        pool: list[TypeRegistration] = []
        seen: dict[int, None] = {}
        for infos in pools:
            for info in infos:
                if id(info) not in seen:
                    seen[id(info)] = None
                    pool.append(info)
        return [
            info
            for info in pool
            if info.is_valid_at(when)
            and (name is None or name in (info.name, info.regtype))
            and (kind is None or info.covers_kind(kind))
            and (oid is None or oid in (info.oid, info.array_oid))
            and (element_oid is None or element_oid == info.subtype_oid)
        ]

    def select(
        self,
        database: str,
        when: datetime | None,
        *,
        kind: str | None = None,
        oid: int | None = None,
        name: str | None = None,
        element_oid: int | None = None,
    ) -> TypeRegistration:
        """Return the registration to use for the criteria.

        If more than one registration is valid, the most recent one is
        selected; :meth:`candidates` returns all the feasible readings.
        """
        matches = self.candidates(
            database,
            when,
            kind=kind,
            oid=oid,
            name=name,
            element_oid=element_oid,
        )
        if not matches:
            what = name if name is not None else oid
            raise ArchiveConflict(
                f"no valid registration for type {what!r}"
                f" in database {database!r} at {when!r}"
            )
        matches.sort(key=_registration_order)
        return matches[-1]

    def for_batch(self, batch: Batch, **criteria: Any) -> TypeRegistration:
        """Return the registration selected for a batch."""
        return self.select(batch.database, batch.received, **criteria)

    def readings(
        self, batch: Batch, **criteria: Any
    ) -> list["BatchDecoder"]:
        """Return a decoder for each feasible reading of a batch.

        Normally one registration is valid at a batch receipt time.  If two
        registrations are both valid, each feasible combination can be
        reopened independently, and the caller can compare the results.
        """
        refs = criteria.pop("refs", ())
        matches = self.candidates(
            batch.database, batch.received, **criteria
        )
        if not matches:
            what = criteria.get("name")
            if what is None:
                what = criteria.get("oid")
            raise ArchiveConflict(
                f"no valid registration for type {what!r}"
                f" in database {batch.database!r} at {batch.received!r}"
            )

        rv: list[BatchDecoder] = []
        for info in sorted(matches, key=_registration_order):
            decoder = BatchDecoder(self, batch, refs)
            decoder._resolved = dict(decoder._resolved)
            for ref in decoder.columns:
                if _registration_matches(info, ref):
                    decoder._resolved[ref.name] = info
            rv.append(decoder)
        return rv

    def columns(
        self, batch: Batch, refs: Iterable[ColumnReference]
    ) -> dict[str, TypeRegistration]:
        """Resolve every column reference to an actual registration."""
        rv: dict[str, TypeRegistration] = {}
        for ref in refs:
            rv[ref.name] = self.for_batch(
                batch,
                kind=ref.kind,
                oid=ref.type_oid or None,
                element_oid=ref.element_oid or None,
            )
        return rv

    def excerpt(
        self, batches: Iterable[Batch], refs: Iterable[ColumnReference] = ()
    ) -> "RegistrationBook":
        """Return a minimal book with only the registrations in scope.

        The excerpt contains every registration which is a feasible reading
        for the given batches and columns, so either reading can be reopened.
        Registrations which are not referenced by the involved batches don't
        contribute, so the excerpt doesn't grow with other history.
        """
        rv = RegistrationBook()
        seen: set[tuple[str, str, str, int]] = set()
        for batch in batches:
            for ref in refs:
                for info in self.candidates(
                    batch.database,
                    batch.received,
                    kind=ref.kind,
                    oid=ref.type_oid or None,
                    element_oid=ref.element_oid or None,
                ):
                    if info.identity not in seen:
                        seen.add(info.identity)
                        rv.add(info)
        return rv

    def signing_scope(
        self,
        batches: Iterable[Batch],
        refs: Iterable[ColumnReference] = (),
    ) -> "SigningScope":
        """Prepare a partial re-signing of the given batches and columns."""
        batches = list(batches)
        refs = list(refs)
        return SigningScope(
            excerpt=self.excerpt(batches, refs),
            decoders={
                batch.id: BatchDecoder(self, batch, refs) for batch in batches
            },
        )

    def _covered_refs(
        self, certificate: Certificate, refs: Iterable[ColumnReference]
    ) -> list[ColumnReference]:
        rv = [
            ref
            for ref in refs
            if not certificate.columns or ref.name in certificate.columns
        ]
        if not rv:
            rv = [ColumnReference("", "text")]
        return rv

    def _certificate_readings(
        self,
        certificate: Certificate,
        batches: dict[str, Batch],
        refs: Iterable[ColumnReference],
    ) -> tuple[dict[str, dict[str, TypeRegistration]], list[str]]:
        """Return the readings allowed by a certificate and failing columns."""
        covered = self._covered_refs(certificate, refs)
        rv: dict[str, dict[str, TypeRegistration]] = {}
        bad: list[str] = []

        for batch_id in certificate.batches:
            batch = batches.get(batch_id)
            if batch is None:
                raise CertificateConflict(
                    f"certificate references unknown batch {batch_id!r}",
                    _column_names(covered),
                    [certificate],
                )

            reading: dict[str, TypeRegistration] = {}
            for ref in covered:
                candidates = self.candidates(
                    batch.database,
                    batch.received,
                    kind=ref.kind,
                    oid=ref.type_oid or None,
                    element_oid=ref.element_oid or None,
                )
                matching = [
                    info
                    for info in candidates
                    if info.revision == certificate.revision
                ]
                if not matching:
                    if ref.name:
                        bad.append(ref.name)
                    continue
                matching.sort(key=_registration_order)
                reading[ref.name] = matching[-1]
            rv[batch_id] = reading

        return rv, bad

    def certificate_readings(
        self,
        certificate: Certificate,
        batches: dict[str, Batch],
        refs: Iterable[ColumnReference] = (),
    ) -> dict[str, dict[str, TypeRegistration]]:
        """Validate a certificate and return the registrations it approves.

        The certificate revision is matched against every feasible reading
        of each column, not only the most recently valid one.  Raise
        `CertificateConflict` if a referenced batch is unknown or if a
        column has no reading with the approved revision.
        """
        covered = self._covered_refs(certificate, refs)
        reading, bad = self._certificate_readings(
            certificate, batches, refs
        )
        if bad:
            raise CertificateConflict(
                "certificate revision"
                f" {certificate.revision!r} is not available for"
                f" column(s) {', '.join(bad)}",
                tuple(dict.fromkeys(bad)),
                [certificate],
            )
        return reading

    def certificate(
        self,
        certificate: Certificate,
        batches: dict[str, Batch],
        refs: Iterable[ColumnReference] = (),
    ) -> dict[str, dict[str, TypeRegistration]]:
        """Alias of :meth:`certificate_readings`."""
        return self.certificate_readings(certificate, batches, refs)

    def validate_certificates(
        self,
        certificates: Iterable[Certificate],
        batches: dict[str, Batch],
        refs: Iterable[ColumnReference] = (),
    ) -> str:
        """Return the revision on which all the certificates agree.

        Raise `CertificateConflict` if the certificates don't approve one
        common revision for every batch and column in the group.  The
        exception contains both the conflicting certificates and the specific
        columns which can't be issued together.
        """
        certificates = list(certificates)
        refs = list(refs)
        revisions = {cert.revision for cert in certificates}
        if len(revisions) != 1:
            covered = self._covered_refs(certificates[0], refs) if certificates else []
            raise CertificateConflict(
                "certificates don't approve one common registration revision:"
                f" {', '.join(sorted(revisions))}",
                _column_names(covered),
                certificates,
            )

        revision = next(iter(revisions))
        bad: list[str] = []
        for certificate in certificates:
            _reading, cert_bad = self._certificate_readings(
                certificate, batches, refs
            )
            bad.extend(cert_bad)

        if bad:
            raise CertificateConflict(
                "certificates don't approve one common registration revision"
                f" {revision!r} for column(s) {', '.join(dict.fromkeys(bad))}",
                tuple(dict.fromkeys(bad)),
                certificates,
            )

        return revision


def _registration_order(info: TypeRegistration) -> tuple[float, str, int]:
    start = info.valid_from.timestamp() if info.valid_from else float("-inf")
    return (start, info.revision, info.oid)


def _registration_matches(
    info: TypeRegistration, ref: ColumnReference
) -> bool:
    return (
        info.covers_kind(ref.kind)
        and (not ref.type_oid or ref.type_oid in (info.oid, info.array_oid))
        and (
            not ref.element_oid
            or ref.element_oid == info.subtype_oid
        )
    )


def _column_names(refs: Iterable[ColumnReference]) -> tuple[str, ...]:
    return tuple(ref.name for ref in refs if ref.name)


class BatchDecoder:
    """Decode the columns of one batch with that batch's registrations.

    :param book: the registration book.
    :param batch: the batch to decode.
    :param columns: the typed columns of the batch.
    """

    def __init__(
        self,
        book: RegistrationBook,
        batch: Batch,
        columns: Iterable[ColumnReference],
    ) -> None:
        self.book = book
        self.batch = batch
        self.columns = tuple(columns)
        self._resolved = book.columns(batch, self.columns)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__qualname__}: batch={self.batch.id!r}"
            f" columns={[c.name for c in self.columns]!r}>"
        )

    def registration(self, column: str) -> TypeRegistration:
        """Return the registration actually used for a column."""
        try:
            return self._resolved[column]
        except KeyError:
            raise KeyError(
                f"no column {column!r} in batch {self.batch.id!r}"
            ) from None

    def reference_oid(
        self, column: str, dialect: str | None = None
    ) -> int:
        """Return the numeric oid which the reference actually used.

        For arrays this is the array oid; for ranges it's the range oid; for
        multiranges it's the multirange oid.  The returned number is still
        scoped by the registration's source database.
        """
        ref = self._column(column)
        info = self.registration(column)
        kind = dialect or ref.kind
        if kind == "array":
            return ref.array_oid or info.array_oid
        if kind == "multirange":
            return info.oid
        if kind == "text":
            return info.oid
        if kind == "binary":
            return info.oid
        raise ValueError(f"unknown column kind {kind!r}")

    def reference(self, column: str, dialect: str | None = None) -> str:
        """Return a reviewable reference for a column.

        The reference contains the source database, the actual numeric oid,
        the registration revision, the column name, and the dialect used.
        Because the database is included, the same numeric oid reused by two
        databases remains distinguishable.
        """
        info = self.registration(column)
        kind = dialect or self._column(column).kind
        oid = self.reference_oid(column, kind)
        return f"{info.database}:{oid}:{info.revision}:{column}:{kind}"

    def references(self, dialect: str | None = None) -> dict[str, str]:
        """Return references for all the columns."""
        return {
            ref.name: self.reference(ref.name, dialect) for ref in self.columns
        }

    def decode(
        self, column: str, data: Buffer | None, fmt: Format
    ) -> Any:
        """Decode one column value.

        `!None` data decodes to SQL `!None`; an empty range literal decodes
        to a `Range` with `isempty` set, so the two cases remain distinct.
        """
        if data is None:
            return None
        ref = self._column(column)
        info = self.registration(column)
        if fmt == Format.BINARY:
            return _decode_binary(info, ref, data)
        return _decode_text(info, ref, data)

    def decode_row(
        self, values: Sequence[Buffer | None], fmt: Format
    ) -> tuple[Any, ...]:
        """Decode a row one column at a time."""
        if len(values) != len(self.columns):
            raise e.DataError(
                f"expected {len(self.columns)} values, got {len(values)}"
            )
        return tuple(
            self.decode(ref.name, value, fmt)
            for ref, value in zip(self.columns, values)
        )

    def provenance(self) -> dict[str, dict[str, Any]]:
        """Return the registration details used by each column."""
        return {
            ref.name: {
                "database": info.database,
                "name": info.name,
                "oid": info.oid,
                "array_oid": info.array_oid,
                "subtype_oid": info.subtype_oid,
                "range_oid": info.range_oid,
                "revision": info.revision,
                "kind": ref.kind,
            }
            for ref in self.columns
            for info in (self._resolved[ref.name],)
        }

    def _column(self, name: str) -> ColumnReference:
        for ref in self.columns:
            if ref.name == name:
                return ref
        raise KeyError(f"no column {name!r} in batch {self.batch.id!r}")


class SigningScope:
    """The registrations and decoders needed for a partial re-signing.

    :ivar excerpt: a registration book containing only the involved
        registrations.
    :ivar decoders: a decoder for each involved batch.
    """

    def __init__(
        self,
        excerpt: RegistrationBook,
        decoders: dict[str, BatchDecoder],
    ) -> None:
        self.excerpt = excerpt
        self.decoders = decoders

    def __repr__(self) -> str:
        return (
            f"<{type(self).__qualname__}:"
            f" batches={list(self.decoders)!r}>"
        )

    def decode(
        self, batch_id: str, column: str, data: Buffer | None, fmt: Format
    ) -> Any:
        return self.decoders[batch_id].decode(column, data, fmt)


def _decode_text(
    info: TypeRegistration, ref: ColumnReference, data: Buffer
) -> Any:
    data = bytes(data)
    if ref.kind == "array":
        return _load_array(data, _array_element_loader(info, ref, True))
    return _text_loader(info, ref)(data)


def _decode_binary(
    info: TypeRegistration, ref: ColumnReference, data: Buffer
) -> Any:
    data = bytes(data)
    if ref.kind == "array":
        return _load_array_binary(data, _array_element_loader(info, ref, False))
    return _binary_loader(info, ref)(data)


def _array_element_loader(
    info: TypeRegistration, ref: ColumnReference, text: bool
) -> Any:
    if ref.element_oid:
        return _element_loader(ref.element_oid, text)
    if info.subtype_oid and info.oid and ref.type_oid == info.array_oid:
        return _range_loader(info, text)
    return _element_loader(ref.type_oid or info.oid, text)


def _range_loader(info: TypeRegistration, text: bool) -> Any:
    load = _element_loader(info.subtype_oid, text)
    if info.is_multirange:
        if text:
            return _multirange_text_loader(load)
        return _multirange_binary_loader(load)
    if info.is_range:
        if text:
            return _range_text_loader(load)
        return _range_binary_loader(load)
    return load


def _text_loader(info: TypeRegistration, ref: ColumnReference) -> Any:
    if info.is_multirange or info.is_range:
        return _range_loader(info, True)
    return _element_loader(ref.element_oid or info.subtype_oid or info.oid, True)


def _binary_loader(info: TypeRegistration, ref: ColumnReference) -> Any:
    if info.is_multirange or info.is_range:
        return _range_loader(info, False)
    return _element_loader(ref.element_oid or info.subtype_oid or info.oid, False)


def _element_loader(oid: int, text: bool) -> Any:
    from ..postgres import adapters as _global_adapters
    from ..postgres import types as _global_types

    if not oid:
        return _identity
    info = _global_types.get(oid)
    if info is None:
        return _identity
    fmt = Format.TEXT if text else Format.BINARY
    loader_cls = _global_adapters.get_loader(info.oid, fmt)
    if loader_cls is None:
        return _identity
    return loader_cls(info.oid, None).load


def _identity(data: Buffer) -> Any:
    return bytes(data)


def _range_text_loader(load: Any) -> Any:
    def loader(data: Buffer) -> Range[Any]:
        return load_range_text(data, load)[0]

    return loader


def _range_binary_loader(load: Any) -> Any:
    def loader(data: Buffer) -> Range[Any]:
        return load_range_binary(data, load)

    return loader


def _multirange_text_loader(load: Any) -> Any:
    from .multirange import _END_INT, _SEP_INT, _START_INT

    def loader(data: Buffer) -> Multirange[Any]:
        data = bytes(data)
        if not data or data[0] != _START_INT:
            raise e.DataError(
                "malformed multirange starting with"
                f" {data[:1].decode('utf8', 'replace')}"
            )
        out: Multirange[Any] = Multirange()
        if data == b"{}":
            return out
        data = data[1:]
        while True:
            r, pos = load_range_text(data, load)
            out.append(r)
            try:
                sep = data[pos]
            except IndexError:
                raise e.DataError(
                    "malformed multirange: separator missing"
                ) from None
            if sep == _SEP_INT:
                data = data[pos + 1 :]
            elif sep == _END_INT:
                if len(data) == pos + 1:
                    return out
                raise e.DataError(
                    "malformed multirange: data after closing brace"
                )
            else:
                raise e.DataError(
                    f"malformed multirange: found unexpected {chr(sep)}"
                )

    return loader


def _multirange_binary_loader(load: Any) -> Any:
    from .._struct import unpack_len

    def loader(data: Buffer) -> Multirange[Any]:
        data = bytes(data)
        if len(data) < 4:
            raise e.DataError(f"invalid multirange data: len = {len(data)}")
        nelems = unpack_len(data, 0)[0]
        pos = 4
        out: Multirange[Any] = Multirange()
        try:
            for _ in range(nelems):
                length = unpack_len(data, pos)[0]
                pos += 4
                out.append(load_range_binary(data[pos : pos + length], load))
                pos += length
        except Exception as ex:
            raise e.DataError(
                f"invalid multirange data: {type(ex).__name__} - {ex}"
            ) from None
        if pos != len(data):
            raise e.DataError("unexpected trailing data in multirange")
        return out

    return loader


def _load_array(data: bytes, load: Any) -> list[Any]:
    from .array import _load_text

    return _load_text(data, _LoadShim(load), b",")


def _load_array_binary(data: bytes, load: Any) -> list[Any]:
    from math import prod

    from .._struct import unpack_len

    if len(data) < 12:
        raise e.DataError(f"invalid array data: len = {len(data)}")
    ndims, _hasnull, _oid = _unpack_array_head(data)
    if not ndims:
        return []
    pos = 12 + 8 * ndims
    dims = [_unpack_array_dim(data, i)[0] for i in range(12, pos, 8)]
    nelems = prod(dims)

    out: list[Any] = [None] * nelems
    for i in range(nelems):
        size = unpack_len(data, pos)[0]
        pos += 4
        if size == -1:
            continue
        out[i] = load(data[pos : pos + size])
        pos += size

    for dim in dims[-1:0:-1]:
        out = [out[i : i + dim] for i in range(0, len(out), dim)]

    return out


def _unpack_array_head(data: bytes) -> tuple[int, int, int]:
    return (
        int.from_bytes(data[0:4], "big"),
        int.from_bytes(data[4:8], "big"),
        int.from_bytes(data[8:12], "big"),
    )


def _unpack_array_dim(data: bytes, offset: int) -> tuple[int, int]:
    return (
        int.from_bytes(data[offset : offset + 4], "big"),
        int.from_bytes(data[offset + 4 : offset + 8], "big"),
    )


class _LoadShim:
    """Minimal loader wrapper used by the array helper."""

    def __init__(self, load: Any) -> None:
        self.load = load
