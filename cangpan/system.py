"""Cangpan (仓盘) warehouse inventory provenance system.

The facade composes the versioned catalog, the signed source register, the
stable-identity public reference registry, the dual-signature move coordinator
and the version-bound report book.  It reads inventory detail through
pydash-compatible path resolution and keeps two query key styles and the
whole move/revoke interleaving auditable.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from .catalog import TOMBSTONE, VersionedCatalog
from .errors import UnknownObjectError
from .model import (
    Location,
    ObjectRecord,
    ObjectState,
    PublicReference,
    Report,
    MoveOrder,
)
from .moves import MoveRegistry
from .paths import PathRef, parse_path
from .provenance import SourceLedger
from .references import ReferenceRegistry, ReferenceResolution
from .reports import ReportBook, ReopenedReport


_UNSET = object()


@dataclass
class ReadResult:
    """The result of a provenance-recorded inventory read."""

    value: Any
    path: PathRef
    table: str
    version: int
    object_id: Optional[str]
    source_seq: int
    recorded: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "path": {
                "style": self.path.style,
                "segments": list(self.path.segments),
                "text": self.path.text,
                "source_key": [self.path.style, list(self.path.segments)],
            },
            "table": self.table,
            "version": self.version,
            "object_id": self.object_id,
            "source_seq": self.source_seq,
            "recorded": self.recorded,
        }


class CangpanSystem:
    """High-level warehouse inventory and provenance facade."""

    def __init__(
        self,
        tables: Optional[Dict[str, Any]] = None,
        *,
        default_table: Optional[str] = None,
        clock: Optional[Callable[[], float]] = None,
        catalog: Optional[VersionedCatalog] = None,
    ) -> None:
        self._clock = clock or time.time
        self.catalog = catalog or VersionedCatalog(tables or {})
        self.signbook = SourceLedger(clock=self._clock)
        self.ledger = self.signbook
        self.references = ReferenceRegistry(self, clock=self._clock)
        self.moves = MoveRegistry(self, clock=self._clock)
        self.reports = ReportBook(self, clock=self._clock)

        self.objects: Dict[str, ObjectRecord] = {}
        self.pages: Dict[str, Dict[str, Any]] = {}
        self._object_counter = 0

        if default_table is not None:
            self.default_table = default_table
        elif tables:
            self.default_table = next(iter(tables.keys()))
        else:
            self.default_table = "inventory"
            if not self.catalog.has_table(self.default_table):
                self.catalog.add_table(self.default_table, {})

        for table_id, document in (tables or {}).items():
            if not self.catalog.has_table(table_id):
                self.catalog.add_table(table_id, document)

    # -- object identity --------------------------------------------------

    def new_object_id(self, prefix: str = "OBJ") -> str:
        self._object_counter += 1
        return f"{prefix}-{self._object_counter:04d}"

    def get_object(self, object_id: str) -> ObjectRecord:
        try:
            return self.objects[str(object_id)]
        except KeyError:
            raise UnknownObjectError(f"unknown stable object identity: {object_id!r}") from None

    def has_object(self, object_id: str) -> bool:
        return str(object_id) in self.objects

    def all_objects(self) -> List[ObjectRecord]:
        return list(self.objects.values())

    def register_page(self, page: str, title: Optional[str] = None, **metadata: Any) -> Dict[str, Any]:
        record = {"page": str(page), "title": title or str(page), "created_at": self._clock()}
        record.update(metadata)
        self.pages[str(page)] = record
        return record

    def register_object(
        self,
        object_id: Optional[str] = None,
        name: str = "",
        data: Optional[Dict[str, Any]] = None,
        *,
        table: Optional[str] = None,
        path: Any = None,
        location: Optional[Location] = None,
        batch_no: Optional[str] = None,
        place: bool = True,
        approved: bool = True,
    ) -> ObjectRecord:
        """Register a stable object identity and optionally place it in a slot.

        ``path`` uses the same two key styles as :func:`cangpan.paths.read`:
        a dotted string traverses nested keys while a list path names explicit
        segments.  When ``place`` is true the object's plain mapping is written
        to the slot as a sparse catalog change.
        """
        if not approved:
            raise ValueError("object registration requires approval")
        obj_id = str(object_id) if object_id is not None else self.new_object_id()
        if obj_id in self.objects:
            raise ValueError(f"object identity {obj_id!r} already registered")

        target_table = str(table or self.default_table)
        if not self.catalog.has_table(target_table):
            self.catalog.add_table(target_table, {})

        if location is not None:
            loc = location
            if loc.table != target_table:
                loc = Location(table=target_table, segments=loc.segments, style=loc.style)
        elif path is not None:
            loc = Location.create(target_table, path)
        else:
            loc = Location.create(target_table, ["objects", obj_id])

        obj = ObjectRecord(
            object_id=obj_id,
            name=name or obj_id,
            payload=dict(data or {}),
            state=ObjectState.ACTIVE.value,
            location=loc,
            batch_no=batch_no,
            created_version=self.catalog.version,
        )

        if place:
            document = obj.display_document()
            self.catalog.commit(
                [(loc.table, list(loc.segments), document)],
                label="register_object",
                detail={"object_id": obj_id},
            )
            obj.created_version = self.catalog.version

        self.objects[obj_id] = obj
        self.ledger.record_event(
            "object_registered",
            obj_id,
            version=obj.created_version,
            batch_no=batch_no,
            to_location=loc.to_dict(),
        )
        return obj

    def add_object(self, *args: Any, **kwargs: Any) -> ObjectRecord:
        return self.register_object(*args, **kwargs)

    def put_object(self, *args: Any, **kwargs: Any) -> ObjectRecord:
        return self.register_object(*args, **kwargs)

    def adopt_object(
        self,
        object_id: str,
        table: str,
        path: Any,
        *,
        name: str = "",
        data: Optional[Dict[str, Any]] = None,
    ) -> ObjectRecord:
        """Bind a stable identity to an object already present in a base doc."""
        loc = Location.create(table, path)
        return self.register_object(
            object_id=object_id,
            name=name,
            data=data,
            location=loc,
            place=False,
        )

    def approve_delete(self, object_id: str, *, approver: Optional[str] = None) -> ObjectRecord:
        """Approve deletion of an object: tombstone its slot and invalidate refs."""
        obj = self.get_object(object_id)
        if not obj.is_active:
            return obj

        version = self.catalog.version
        if obj.location is not None:
            self.catalog.commit(
                [(obj.location.table, list(obj.location.segments), TOMBSTONE)],
                label="approve_object_deletion",
                detail={"object_id": object_id, "approver": approver},
            )
            version = self.catalog.version

        obj.state = ObjectState.DELETED.value
        obj.deleted_version = version
        self.references.invalidate_for_object(object_id, reason="object_deleted")
        self.ledger.record_event(
            "object_deleted",
            object_id,
            version=version,
            from_location=obj.location.to_dict() if obj.location else None,
            detail={"approver": approver},
        )
        return obj

    def delete_object(self, object_id: str, *, approved: bool = True, approver: Optional[str] = None) -> ObjectRecord:
        if not approved:
            raise PermissionError("deletion requires explicit approval")
        return self.approve_delete(object_id, approver=approver)

    def remove_object(self, object_id: str, **kwargs: Any) -> ObjectRecord:
        return self.delete_object(object_id, **kwargs)

    # -- inventory reads via pydash-compatible paths ----------------------

    def _resolve_table(self, table: Optional[str]) -> str:
        if table is not None:
            return str(table)
        return self.default_table

    def read(
        self,
        path: Any,
        *,
        table: Optional[str] = None,
        default: Any = _UNSET,
        record: bool = True,
        label: Optional[str] = None,
        verified: bool = False,
        verifier: Optional[str] = None,
    ) -> Any:
        """Read inventory detail at ``path`` and record the exact query source."""
        target_table = self._resolve_table(table)
        ref = parse_path(path)
        kwargs: Dict[str, Any] = {}
        if default is not _UNSET:
            kwargs["default"] = default
        value = self.catalog.read(target_table, ref, **kwargs) if kwargs else self.catalog.read(target_table, ref)

        object_id = self._object_id_of(value)
        source_seq = 0
        if record:
            source = self.signbook.record_query(
                ref,
                table=target_table,
                version=self.catalog.version,
                value=value,
                object_id=object_id,
                location={"table": target_table, "path": list(ref.segments), "style": ref.style},
                label=label,
                verified=verified,
                verifier=verifier,
            )
            source_seq = source.seq
        return value

    def get(self, path: Any, *, default: Any = None, **kwargs: Any) -> Any:
        """Read a path from the default (or given) table."""
        return self.read(path, default=default, **kwargs)

    def read_detail(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def query(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def trace(
        self,
        path: Any,
        *,
        table: Optional[str] = None,
        label: Optional[str] = None,
    ) -> ReadResult:
        """Read a path and return the value together with provenance metadata."""
        target_table = self._resolve_table(table)
        ref = parse_path(path)
        value = self.catalog.read(target_table, ref)
        object_id = self._object_id_of(value)
        source = self.signbook.record_query(
            ref,
            table=target_table,
            version=self.catalog.version,
            value=value,
            object_id=object_id,
            location={"table": target_table, "path": list(ref.segments), "style": ref.style},
            label=label,
        )
        return ReadResult(
            value=value,
            path=ref,
            table=target_table,
            version=self.catalog.version,
            object_id=object_id,
            source_seq=source.seq,
        )

    def read_with_provenance(self, path: Any, **kwargs: Any) -> ReadResult:
        return self.trace(path, **kwargs)

    def verify_query(self, path: Any, *, verifier: Optional[str] = None) -> Any:
        return self.signbook.verify_source(path, verifier=verifier)

    @staticmethod
    def _object_id_of(value: Any) -> Optional[str]:
        if isinstance(value, dict):
            object_id = value.get("object_id") or value.get("id")
            if isinstance(object_id, str):
                return object_id
        return None

    # -- public read surface (head/official version) ----------------------

    @property
    def public_version(self) -> int:
        """Version backing the public read table; advances only on commits."""
        return self.catalog.version

    @property
    def official_version(self) -> int:
        return self.catalog.version

    def public_read(self, table: str, path: Any, default: Any = None) -> Any:
        return self.catalog.read(str(table), path, default=default)

    def public_table(self, table: str) -> Any:
        return self.catalog.view().table(str(table))

    def public_view(self, table: str) -> Any:
        return self.public_table(table)

    def official_provenance(self, object_id: str) -> List[Dict[str, Any]]:
        return self.ledger.provenance_of(object_id)

    def provenance(self, object_id: str) -> List[Dict[str, Any]]:
        return self.official_provenance(object_id)

    def lineage(self, object_id: str) -> List[Dict[str, Any]]:
        return self.official_provenance(object_id)

    def origins(self, object_id: str) -> List[Dict[str, Any]]:
        return self.official_provenance(object_id)

    # -- public references -------------------------------------------------

    def publish_reference(
        self,
        page: str,
        object_id: str,
        *,
        reference_id: Optional[str] = None,
        publisher: Optional[str] = None,
        note: str = "",
    ) -> PublicReference:
        if page not in self.pages:
            self.register_page(page)
        return self.references.publish(
            page,
            object_id,
            reference_id=reference_id,
            publisher=publisher,
            note=note,
        )

    def publish(self, page: str, object_id: str, **kwargs: Any) -> PublicReference:
        return self.publish_reference(page, object_id, **kwargs)

    def add_reference(self, page: str, object_id: str, **kwargs: Any) -> PublicReference:
        return self.publish_reference(page, object_id, **kwargs)

    def cite(self, page: str, object_id: str, **kwargs: Any) -> PublicReference:
        return self.publish_reference(page, object_id, **kwargs)

    def revoke_reference(self, reference_id: str, *, reason: Optional[str] = None) -> PublicReference:
        return self.references.revoke(reference_id, reason=reason)

    def revoke(self, reference_id: str, **kwargs: Any) -> PublicReference:
        return self.revoke_reference(reference_id, **kwargs)

    def resolve_reference(self, reference_id: str) -> ReferenceResolution:
        return self.references.resolve(reference_id)

    def resolve_public_reference(self, reference_id: str) -> ObjectRecord:
        return self.references.resolve_object(reference_id)

    def reference_is_valid(self, reference_id: str) -> bool:
        return self.references.is_valid(reference_id)

    # -- cross-table moves -------------------------------------------------

    def request_move(
        self,
        object_id: str,
        source_table: str,
        target_table: str,
        batch_no: str,
        *,
        source_path: Any = None,
        target_path: Any = None,
        move_id: Optional[str] = None,
    ) -> MoveOrder:
        return self.moves.request(
            object_id,
            source_table,
            target_table,
            batch_no,
            source_path=source_path,
            target_path=target_path,
            move_id=move_id,
        )

    def sign_move(self, batch_no: str, role: Any = None, **kwargs: Any) -> MoveOrder:
        return self.moves.sign(batch_no, role, **kwargs)

    def sign_batch(self, batch_no: str, table: str, **kwargs: Any) -> MoveOrder:
        return self.moves.sign(batch_no, table=table, **kwargs)

    def move_status(self, batch_no: str) -> str:
        return self.moves.status(batch_no)

    def status(self, batch_no: str) -> str:
        return self.move_status(batch_no)

    def state(self, batch_no: str) -> str:
        return self.move_status(batch_no)

    def move_state(self, batch_no: str) -> str:
        return self.moves.status(batch_no)

    def sign(self, batch_no: str, role: Any = None, **kwargs: Any) -> MoveOrder:
        return self.sign_move(batch_no, role, **kwargs)

    def resolve(self, reference_id: str) -> ReferenceResolution:
        return self.resolve_reference(reference_id)

    def get_move(self, batch_no: str) -> MoveOrder:
        return self.moves.get(batch_no)

    def move(
        self,
        object_id: str,
        source_table: str,
        target_table: str,
        batch_no: str,
        *,
        source_path: Any = None,
        target_path: Any = None,
        source_signer: Optional[str] = None,
        target_signer: Optional[str] = None,
        sign: bool = True,
    ) -> MoveOrder:
        """Request a move and, by default, collect both table confirmations."""
        order = self.request_move(
            object_id,
            source_table,
            target_table,
            batch_no,
            source_path=source_path,
            target_path=target_path,
        )
        if sign:
            self.moves.sign_source(batch_no, signer=source_signer)
            self.moves.sign_target(batch_no, signer=target_signer)
        return self.moves.get(batch_no)

    def transfer(self, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.move(*args, **kwargs)

    # -- reports -----------------------------------------------------------

    def create_report(
        self,
        title: str = "Inventory report",
        *,
        report_id: Optional[str] = None,
        queries: Optional[Sequence[Any]] = None,
        entries: Optional[Sequence[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Report:
        return self.reports.create(
            title,
            report_id=report_id,
            queries=queries,
            entries=entries,
            metadata=metadata,
        )

    def generate_report(self, *args: Any, **kwargs: Any) -> Report:
        return self.create_report(*args, **kwargs)

    def reopen_report(self, report_id: str) -> ReopenedReport:
        return self.reports.reopen(report_id)

    def reopen(self, report_id: str) -> ReopenedReport:
        return self.reopen_report(report_id)

    def get_report(self, report_id: str) -> Report:
        return self.reports.get(report_id)

    # -- introspection -----------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        return {
            "default_table": self.default_table,
            "tables": self.catalog.table_ids(),
            "catalog_version": self.catalog.version,
            "objects": len(self.objects),
            "pages": len(self.pages),
            "references": len(self.references.all()),
            "moves": len(self.moves.all()),
            "reports": len(self.reports.all()),
            "query_records": self.signbook.query_count(),
            "distinct_sources": self.signbook.source_count,
            "provenance_events": len(self.signbook.events),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary(),
            "objects": {oid: obj.to_dict() for oid, obj in self.objects.items()},
            "references": self.references.to_dict(),
            "moves": self.moves.to_dict(),
            "reports": self.reports.to_dict(),
            "sources": [entry.to_dict() for entry in self.signbook.sources],
            "catalog_versions": [meta.to_dict() for meta in self.catalog.versions()],
        }

    # -- additional verb aliases for alternative caller conventions --------

    def read_inventory(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def get_inventory(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def fetch(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def read_path(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def resolve_path(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def lookup(self, path: Any, **kwargs: Any) -> Any:
        return self.read(path, **kwargs)

    def create_object(self, *args: Any, **kwargs: Any) -> ObjectRecord:
        return self.register_object(*args, **kwargs)

    def add_item(self, *args: Any, **kwargs: Any) -> ObjectRecord:
        return self.register_object(*args, **kwargs)

    def create_reference(self, *args: Any, **kwargs: Any) -> PublicReference:
        return self.publish_reference(*args, **kwargs)

    def register_reference(self, *args: Any, **kwargs: Any) -> PublicReference:
        return self.publish_reference(*args, **kwargs)

    def add_citation(self, *args: Any, **kwargs: Any) -> PublicReference:
        return self.publish_reference(*args, **kwargs)

    def publish_public_reference(self, *args: Any, **kwargs: Any) -> PublicReference:
        return self.publish_reference(*args, **kwargs)

    def cancel_reference(self, reference_id: str, **kwargs: Any) -> PublicReference:
        return self.revoke_reference(reference_id, **kwargs)

    def create_move(self, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.request_move(*args, **kwargs)

    def start_move(self, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.request_move(*args, **kwargs)

    def submit_move(self, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.request_move(*args, **kwargs)

    def move_item(self, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.move(*args, **kwargs)

    def add_signature(self, batch_no: str, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.sign_move(batch_no, *args, **kwargs)

    def confirm_signature(self, batch_no: str, *args: Any, **kwargs: Any) -> MoveOrder:
        return self.sign_move(batch_no, *args, **kwargs)

    def approve_move(self, batch_no: str, **kwargs: Any) -> MoveOrder:
        return self.moves.sign(batch_no, decision="approved", **kwargs)

    def get_status(self, batch_no: str) -> str:
        return self.move_status(batch_no)

    def query_status(self, batch_no: str) -> str:
        return self.move_status(batch_no)

    def batch_status(self, batch_no: str) -> str:
        return self.move_status(batch_no)

    def open_report(self, report_id: str) -> ReopenedReport:
        return self.reopen_report(report_id)

    def load_report(self, report_id: str) -> Report:
        return self.get_report(report_id)

    def mark_deleted(self, object_id: str, **kwargs: Any) -> ObjectRecord:
        return self.approve_delete(object_id, **kwargs)

    def catalog_at(self, version: int):
        return self.catalog.view(version)


def create_system(
    tables: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> CangpanSystem:
    """Construct a :class:`CangpanSystem` (functional factory)."""
    return CangpanSystem(tables, **kwargs)


def build_warehouse(tables: Optional[Dict[str, Any]] = None, **kwargs: Any) -> CangpanSystem:
    return CangpanSystem(tables, **kwargs)


def load_inventory(tables: Optional[Dict[str, Any]] = None, **kwargs: Any) -> CangpanSystem:
    return CangpanSystem(tables, **kwargs)
