"""Offline point-in-time catalog over archived S3 request/response packets.

Typical use::

    from minio.archive import LocalArchive

    archive = LocalArchive.open("audit.sqlite3")
    archive.add_packet(packet)          # idempotent by packet digest
    archive.put_clock("node-a", offset=30, uncertainty=2)
    catalog = archive.catalog("2026-01-01T00:00:00Z",
                              objects=[("bucket", "obj")])
    archive.sign(catalog, private_key)
    catalog.to_json()

The archive never talks to an object service.  Every catalog entry cites the
original packets it came from, and those packets can be re-checked locally.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

from .catalog import Catalog, build_catalog
from .clock import ClockModel, ClockRegistry, parse_time
from .packet import parse_packet
from .signing import attach_signature
from .store import EvidenceStore

PathLike = Union[str, Path]


def _read_json(value: Union[bytes, str, Path, Mapping[str, Any]]
               ) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, Path):
        return json.loads(value.read_text(encoding="utf-8"))
    if isinstance(value, bytes):
        return json.loads(value.decode("utf-8"))
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            return json.loads(text)
        return json.loads(Path(value).read_text(encoding="utf-8"))
    raise TypeError(f"expected a packet object, path or JSON, got "
                    f"{type(value)!r}")


class LocalArchive:
    """A local, offline archive of original request/response packets."""

    def __init__(self, store: EvidenceStore, clocks: ClockRegistry) -> None:
        self.store = store
        self.clocks = clocks

    @classmethod
    def open(cls, path: PathLike) -> "LocalArchive":
        """Open or create an archive database."""
        store = EvidenceStore(path)
        clocks = ClockRegistry.from_json(store.get_meta("clocks"))
        return cls(store, clocks)

    @classmethod
    def memory(cls) -> "LocalArchive":
        """Create a transient in-memory archive (tests, one-shot checks)."""
        return cls(EvidenceStore(":memory:"), ClockRegistry())

    def close(self) -> None:
        """Close the underlying store."""
        self.store.close()

    def __enter__(self) -> "LocalArchive":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def add_packet(
            self,
            packet: Union[Mapping[str, Any], bytes, str, Path],
    ) -> list[Any]:
        """Ingest one packet.

        The packet may be an object, a path, or JSON text.  It is parsed and
        its digest verified before any statement is stored.  Returns the
        evidence rows now available from this packet.
        """
        body = _read_json(packet)
        rows = parse_packet(body, self.clocks)
        packet_id = rows[0].packet_id if rows else str(
            body.get("packet_id") or body.get("id") or "")
        packet_hash = rows[0].packet_hash if rows else ""
        if not packet_hash:
            from .packet import packet_digest

            packet_hash = packet_digest(body)
        machine = rows[0].machine if rows else str(
            body.get("machine") or body.get("node") or "")
        with self.store.transaction():
            self.store.add_packet(packet_id, packet_hash, machine, body)
            self.store.add_evidence(rows)
        return rows

    def add_packets(self, packets: Iterable[Any]) -> int:
        """Ingest several packets, returning the evidence row count."""
        count = 0
        with self.store.transaction():
            for packet in packets:
                count += len(self.add_packet(packet))
        return count

    add_packet_file = add_packet

    def put_clock(
            self,
            machine: str,
            *,
            offset: float = 0.0,
            uncertainty: float = 0.0,
            offset_low: Optional[float] = None,
            offset_high: Optional[float] = None,
            drift: float = 0.0,
            reference: Optional[Any] = None,
    ) -> ClockModel:
        """Declare or replace the clock bound for a machine."""
        if offset_low is not None or offset_high is not None:
            if offset_low is None or offset_high is None:
                raise ValueError(
                    "both offset_low and offset_high are required")
            model = ClockModel(
                offset_low=offset_low,
                offset_high=offset_high,
                drift=drift,
                reference=(
                    parse_time(reference) if reference is not None else None
                ),
            )
        else:
            model = ClockModel.symmetric(
                offset, uncertainty, drift=drift, reference=reference)
        self.clocks.machines[machine] = model
        self.store.set_meta("clocks", self.clocks.to_json())
        return model

    def clocks_from(self, value: Mapping[str, Any]) -> None:
        """Replace all machine clock models from a document."""
        self.clocks = ClockRegistry.from_json(value)
        self.store.set_meta("clocks", self.clocks.to_json())

    def subjects(self) -> list[tuple[str, str]]:
        """All objects present in the archive."""
        return sorted(self.store.subjects())

    def catalog(
            self,
            point: Any,
            *,
            objects: Optional[Iterable[Any]] = None,
            prefix: Optional[str] = None,
            include_hidden: bool = False,
    ) -> Catalog:
        """Build a catalog for an audit point."""
        return build_catalog(
            self.store,
            point,
            objects=objects,
            prefix=prefix,
            include_hidden=include_hidden,
        )

    def sign(self, catalog: Catalog, private_key: str) -> Catalog:
        """Sign a catalog with an Ed25519 private key."""
        attach_signature(catalog, private_key)
        return catalog

    def save_catalog(self, catalog: Catalog, path: PathLike) -> None:
        """Persist a signed catalog as JSON."""
        Path(path).write_text(catalog.to_json(), encoding="utf-8")

    def verify(
            self,
            catalog: Union[Catalog, Mapping[str, Any], str, Path],
            *,
            public_keys: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        """Re-check a catalog entirely from its embedded packets."""
        from .catalog import verify_catalog_document

        if isinstance(catalog, Catalog):
            value: Any = catalog.document()
        elif isinstance(catalog, Path):
            value = json.loads(catalog.read_text(encoding="utf-8"))
        elif isinstance(catalog, Mapping):
            value = dict(catalog)
        else:
            value = catalog
        return verify_catalog_document(value, public_keys=public_keys)

    def reopen(
            self,
            catalog: Union[Catalog, Mapping[str, Any], str, Path],
            *,
            run_point: Optional[Any] = None,
            objects: Optional[Iterable[Any]] = None,
            prefix: Optional[str] = None,
            private_key: Optional[str] = None,
            include_hidden: bool = False,
    ) -> Catalog:
        """Re-open a signed catalog after adding evidence.

        The old document is never mutated.  A new catalog is built at the
        same audit point by default (or at ``run_point`` when supplied), so
        the previous signature stops applying as soon as the evidence changes.
        """
        original = (
            catalog if isinstance(catalog, Catalog)
            else Catalog.from_json(
                json.loads(
                    catalog.read_text(encoding="utf-8")
                ) if isinstance(catalog, Path)
                else catalog)
        )
        if objects is None and prefix is None and not original.meta.get(
                "include_hidden", include_hidden):
            objects = [
                (item["bucket"], item["key"]) for item in original.objects
            ]
        reopened = self.catalog(
            original.point if run_point is None else run_point,
            objects=objects,
            prefix=prefix,
            include_hidden=original.meta.get(
                "include_hidden", include_hidden),
        )
        if private_key is not None:
            self.sign(reopened, private_key)
        return reopened
