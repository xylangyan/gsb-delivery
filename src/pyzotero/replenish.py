"""Replenishment batches: pinned orders, durable receipts and safe re-claims.

A replenishment order (``补货单``) pins the four identity facts that make a
download auditable:

* the library number (``library`` / 库号),
* the attachment item key (``item_key`` / 条目),
* the approved version (``version`` / 已批版本), and
* the licensed file name (``filename`` / 许可名字, e.g. ``field.pdf``).

The :class:`ReplenishmentRunner` pulls each attachment through the ordinary
:meth:`pyzotero.Zotero.file` entry point, classifies PDF-versus-snapshot from
the *current* successful response (a ``text/html`` snapshot is stored with
the conventional ``.zip`` name, so a licensed ``field.pdf`` lands as
``field.zip``), writes the payload atomically and records a reviewable
:class:`BatchReceipt` on disk.

Re-claim rules implemented here:

* A receipt that was persisted but never reached the caller can be replayed.
  An existing landed original is reused only when its receipt proves it
  belongs to the same library, item and version **and** its bytes match the
  current successful response and the file on disk.
* A same-named file that belongs to another library/item/version (or has no
  receipt identity) is never adopted. The incoming order may use only the
  backup name it is licensed for; without one the claim raises
  :class:`ReplenishConflictError` and records a ``conflict`` receipt entry.
* An approved newer version cannot overwrite the old entity: the old receipt
  is valid only for its own version and body.
* Downloads, writes and receipt updates are atomic or append-only, so while a
  transfer is paused, failing or blocked on a name conflict, only files that
  were completely delivered are visible.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._utils import atomic_write_bytes, atomic_write_text
from .errors import PyZoteroError

if TYPE_CHECKING:
    from ._client import Zotero

__all__ = [
    "COMMITTED_STATUSES",
    "KIND_FILE",
    "KIND_PDF",
    "KIND_SNAPSHOT",
    "REASON_BACKUP_OCCUPIED",
    "REASON_CONTENT_MISMATCH",
    "REASON_FOREIGN_IDENTITY",
    "REASON_RECLAIM_NOT_APPROVED",
    "REASON_UNTRACKED_NAME",
    "REASON_VERSION_MISMATCH",
    "BatchReceipt",
    "EntryCheck",
    "ReceiptEntry",
    "ReceiptStore",
    "ReplenishConflictError",
    "ReplenishError",
    "ReplenishOrder",
    "ReplenishmentRunner",
    "classify_attachment_response",
    "conventional_filename",
    "safe_component",
    "sha256_file",
    "verify_receipt",
]

# Receipt entry outcomes.
STATUS_LANDED = "landed"
STATUS_LANDED_BACKUP = "landed_backup"
STATUS_REUSED = "reused"
STATUS_CONFLICT = "conflict"
STATUS_FAILED = "failed"

# Outcomes that represent a complete file actually present on disk.
COMMITTED_STATUSES = (STATUS_LANDED, STATUS_LANDED_BACKUP, STATUS_REUSED)

# Machine-readable conflict/failure reasons.
REASON_VERSION_MISMATCH = "version_mismatch"
REASON_CONTENT_MISMATCH = "content_mismatch"
REASON_FOREIGN_IDENTITY = "foreign_identity"
REASON_UNTRACKED_NAME = "untracked_name"
REASON_BACKUP_OCCUPIED = "backup_occupied"
REASON_RECLAIM_NOT_APPROVED = "reclaim_not_approved"

KIND_SNAPSHOT = "snapshot"
KIND_PDF = "pdf"
KIND_FILE = "file"

_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ReplenishError(PyZoteroError):
    """Base class for replenishment batch errors."""


class ReplenishConflictError(ReplenishError):
    """A licensed target name is held by a non-matching entity.

    The existing file is never overwritten. The order can resolve the clash
    only through its permitted backup name; when none is licensed this error
    is raised and a ``conflict`` entry is written to the receipt.
    """

    def __init__(
        self,
        message: str,
        *,
        order: ReplenishOrder | None = None,
        target: str | Path | None = None,
        reason: str | None = None,
        occupant: ReceiptEntry | None = None,
    ) -> None:
        super().__init__(message)
        self.order = order
        self.target = Path(target) if target is not None else None
        self.reason = reason
        self.occupant = occupant


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_component(value: str | int) -> str:
    """Turn a library/item identifier into one safe path component."""
    text = str(value).strip()
    if not text or text in {".", ".."}:
        msg = f"unsafe path component: {value!r}"
        raise ReplenishError(msg)
    cleaned = _SAFE_COMPONENT_RE.sub("_", text)
    return cleaned or "component"


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: str | Path, chunk_size: int = 1 << 20) -> str:
    """Return the SHA-256 hex digest of the file at ``path``."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def classify_attachment_response(
    response: Any, formats: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """Classify one download response as ``(kind, content_type)``.

    ``kind`` is :data:`KIND_SNAPSHOT` for ``text/html`` website snapshots,
    :data:`KIND_PDF` for PDF responses and :data:`KIND_FILE` for everything
    else. Only the response's own ``Content-Type`` is consulted; no client
    level flag from an earlier request is involved.
    """
    headers = getattr(response, "headers", None)
    raw_content_type = ""
    if headers is not None:
        raw_content_type = str(headers.get("Content-Type", "") or "")
    content_type = raw_content_type.lower().split(";", 1)[0].strip()

    fmt = formats.get(content_type) if formats is not None else None
    if fmt is None:
        fmt = {
            "text/html": "snapshot",
            "application/pdf": "pdf",
        }.get(content_type)

    if fmt == "snapshot" or content_type == "text/html":
        return KIND_SNAPSHOT, content_type
    if fmt == "pdf" or content_type == "application/pdf":
        return KIND_PDF, content_type
    return KIND_FILE, content_type


def conventional_filename(licensed_name: str, kind: str) -> str:
    """Return the conventional on-disk name for a licensed name and kind.

    A website snapshot is stored as a zip archive: ``field.pdf`` with a
    snapshot response becomes ``field.zip`` (the suffix is replaced). PDF
    and ordinary attachments keep the licensed name verbatim. Any directory
    component is stripped so an order cannot escape its library/item folder.
    """
    name = Path(str(licensed_name)).name
    if not name or name in {".", ".."}:
        msg = f"licensed filename must be a plain file name, got {licensed_name!r}"
        raise ReplenishError(msg)
    if kind == KIND_SNAPSHOT and Path(name).suffix.lower() != ".zip":
        return Path(name).with_suffix(".zip").name
    return name


@dataclass(frozen=True)
class ReplenishOrder:
    """One pinned replenishment order (补货单).

    Attributes:
        library: Library number (库号), e.g. ``"A"`` or ``"0"``.
        item_key: Attachment/item key (条目), e.g. ``"K"``.
        version: Approved item/attachment version (已批版本).
        filename: Licensed file name (许可名字), e.g. ``"field.pdf"``.
        backup_filename: Optional backup name this order is licensed to use
            when the primary name is blocked by a non-matching entity.
        reclaim_allowed: Whether re-claiming the same attachment at the same
            approved version is approved.
        order_id: Stable order identifier; derived from the four pinned
            facts when omitted.

    """

    library: str
    item_key: str
    version: int
    filename: str
    backup_filename: str | None = None
    reclaim_allowed: bool = True
    order_id: str | None = None

    def __post_init__(self) -> None:
        if not str(self.library).strip():
            msg = "ReplenishOrder.library (库号) is required"
            raise ReplenishError(msg)
        if not str(self.item_key).strip():
            msg = "ReplenishOrder.item_key (条目) is required"
            raise ReplenishError(msg)
        if (
            isinstance(self.version, bool)
            or not isinstance(self.version, int)
            or self.version < 0
        ):
            msg = "ReplenishOrder.version (已批版本) must be a non-negative int"
            raise ReplenishError(msg)
        if not str(self.filename).strip():
            msg = "ReplenishOrder.filename (许可名字) is required"
            raise ReplenishError(msg)
        if Path(self.filename).name != self.filename:
            msg = (
                f"filename must be a plain name without directories: {self.filename!r}"
            )
            raise ReplenishError(msg)
        if (
            self.backup_filename is not None
            and Path(self.backup_filename).name != self.backup_filename
        ):
            msg = f"backup_filename must be a plain name without directories: {self.backup_filename!r}"
            raise ReplenishError(msg)
        if self.order_id is None:
            derived = f"{self.library}/{self.item_key}@v{self.version}/{self.filename}"
            object.__setattr__(self, "order_id", derived)


@dataclass
class ReceiptEntry:
    """One auditable claim attempt recorded in a batch receipt."""

    receipt_id: str
    batch_id: str
    order_id: str
    library: str
    item_key: str
    version: int
    licensed_name: str
    status: str
    created_at: str
    attempt: int = 1
    backup_filename: str | None = None
    reclaim_allowed: bool = True
    kind: str | None = None
    content_type: str | None = None
    filename: str | None = None
    relative_path: str | None = None
    sha256: str | None = None
    size: int | None = None
    source_url: str | None = None
    reused_receipt_id: str | None = None
    reason: str | None = None
    error: str | None = None
    order_seq: int | None = None

    @classmethod
    def new(
        cls,
        batch_id: str,
        order: ReplenishOrder,
        order_seq: int | None = None,
        attempt: int = 1,
    ) -> ReceiptEntry:
        return cls(
            receipt_id=uuid.uuid4().hex,
            batch_id=batch_id,
            order_id=order.order_id or "",
            library=order.library,
            item_key=order.item_key,
            version=order.version,
            licensed_name=order.filename,
            status=STATUS_FAILED,
            created_at=_now_iso(),
            attempt=attempt,
            backup_filename=order.backup_filename,
            reclaim_allowed=order.reclaim_allowed,
            order_seq=order_seq,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReceiptEntry:
        known = {field.name for field in cls.__dataclass_fields__.values()}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class BatchReceipt:
    """The on-disk receipt for one replenishment batch."""

    batch_id: str
    root: str
    created_at: str
    updated_at: str
    entries: list[ReceiptEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "root": self.root,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchReceipt:
        return cls(
            batch_id=data["batch_id"],
            root=data.get("root", ""),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            entries=[ReceiptEntry.from_dict(item) for item in data.get("entries", [])],
        )

    def latest_by_order(self) -> dict[str, ReceiptEntry]:
        latest: dict[str, ReceiptEntry] = {}
        for entry in self.entries:
            latest[entry.order_id] = entry
        return latest


class ReceiptStore:
    """Durable receipt storage: an append-only journal plus batch snapshots.

    The journal (``receipts/journal.jsonl``) is the cross-batch audit trail
    and the index used when a receipt was lost and a re-claim arrives in a
    later process. Each batch also gets an atomically rewritten
    ``receipts/batches/<batch_id>.json`` snapshot.
    """

    JOURNAL_NAME = "journal.jsonl"
    BATCHES_DIRNAME = "batches"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.receipts_dir = self.root / "receipts"
        self.batches_dir = self.receipts_dir / self.BATCHES_DIRNAME
        self.journal_path = self.receipts_dir / self.JOURNAL_NAME
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)

    def append_journal(self, entry: ReceiptEntry) -> None:
        line = json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True)
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def journal_entries(self) -> list[ReceiptEntry]:
        if not self.journal_path.exists():
            return []
        entries: list[ReceiptEntry] = []
        for raw_line in self.journal_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if stripped:
                entries.append(ReceiptEntry.from_dict(json.loads(stripped)))
        return entries

    def batch_path(self, batch_id: str) -> Path:
        return self.batches_dir / f"{safe_component(batch_id)}.json"

    def write_batch(self, receipt: BatchReceipt) -> Path:
        receipt.updated_at = _now_iso()
        payload = json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2)
        return atomic_write_text(self.batch_path(receipt.batch_id), payload)

    def load_batch(self, batch_id: str) -> BatchReceipt | None:
        path = self.batch_path(batch_id)
        if not path.exists():
            return None
        return BatchReceipt.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def latest_committed_for_path(self, relative_path: str) -> ReceiptEntry | None:
        latest: ReceiptEntry | None = None
        for entry in self.journal_entries():
            if (
                entry.status in COMMITTED_STATUSES
                and entry.relative_path == relative_path
            ):
                latest = entry
        return latest

    def latest_committed_for_identity(
        self, library: str, item_key: str, version: int
    ) -> ReceiptEntry | None:
        latest: ReceiptEntry | None = None
        for entry in self.journal_entries():
            if (
                entry.status in COMMITTED_STATUSES
                and entry.library == library
                and entry.item_key == item_key
                and entry.version == version
            ):
                latest = entry
        return latest


@dataclass
class EntryCheck:
    """Result of re-checking one receipt entry against the finished file."""

    entry: ReceiptEntry
    ok: bool
    problems: list[str] = field(default_factory=list)
    path: Path | None = None
    actual_sha256: str | None = None


def verify_receipt(
    root: str | Path,
    receipt: BatchReceipt | str | Path | None = None,
) -> list[EntryCheck]:
    """Re-check committed receipt entries against the files on disk.

    With ``receipt=None`` every committed entry in the journal is checked.
    A :class:`BatchReceipt` or path to a batch receipt JSON checks that
    receipt's committed entries. Each check verifies presence, SHA-256 and
    size, and that the relative path is partitioned by the entry's library
    and item identity.
    """
    store = ReceiptStore(root)
    if receipt is None:
        entries = [
            entry
            for entry in store.journal_entries()
            if entry.status in COMMITTED_STATUSES
        ]
    elif isinstance(receipt, BatchReceipt):
        entries = [
            entry for entry in receipt.entries if entry.status in COMMITTED_STATUSES
        ]
    else:
        loaded = BatchReceipt.from_dict(
            json.loads(Path(receipt).read_text(encoding="utf-8"))
        )
        entries = [
            entry for entry in loaded.entries if entry.status in COMMITTED_STATUSES
        ]

    checks: list[EntryCheck] = []
    root_path = Path(root)
    for entry in entries:
        problems: list[str] = []
        path = root_path / entry.relative_path if entry.relative_path else None
        if path is None or not path.is_file():
            checks.append(
                EntryCheck(entry=entry, ok=False, problems=["file missing"], path=path)
            )
            continue
        actual_digest = sha256_file(path)
        if entry.sha256 and actual_digest != entry.sha256:
            problems.append("sha256 mismatch")
        if entry.size is not None and path.stat().st_size != entry.size:
            problems.append("size mismatch")
        identity_prefix = (
            f"{safe_component(entry.library)}/{safe_component(entry.item_key)}/"
        )
        if entry.relative_path and not entry.relative_path.startswith(identity_prefix):
            problems.append("path does not encode library/item identity")
        checks.append(
            EntryCheck(
                entry=entry,
                ok=not problems,
                problems=problems,
                path=path,
                actual_sha256=actual_digest,
            )
        )
    return checks


class ReplenishmentRunner:
    """Execute replenishment orders against PyZotero clients and land receipts.

    Args:
        root: Landing root. Files are stored under
            ``<root>/<library>/<item_key>/<name>`` and receipts under
            ``<root>/receipts/``.
        clients: Mapping of library number to a configured
            :class:`pyzotero.Zotero` client (each client is bound to one
            library/endpoint).
        client_factory: Optional callable ``(library) -> Zotero`` used when
            ``clients`` has no entry for the order's library.
        batch_id: Stable batch id. Reusing the same id in a later process
            continues the same batch receipt; the journal always persists.

    """

    def __init__(
        self,
        root: str | Path,
        clients: Mapping[str, Zotero] | None = None,
        client_factory: Callable[[str], Zotero] | None = None,
        batch_id: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = ReceiptStore(self.root)
        self.batch_id = batch_id or f"batch-{uuid.uuid4().hex[:12]}"
        self._clients: dict[str, Zotero] = dict(clients or {})
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._last_error: Exception | None = None
        existing = self.store.load_batch(self.batch_id)
        if existing is not None:
            self.receipt = existing
        else:
            now = _now_iso()
            self.receipt = BatchReceipt(
                batch_id=self.batch_id,
                root=str(self.root),
                created_at=now,
                updated_at=now,
            )
            self.store.write_batch(self.receipt)

    def client_for(self, order: ReplenishOrder) -> Zotero:
        """Return the Zotero client bound to the order's library."""
        client = self._clients.get(order.library)
        if client is not None:
            return client
        if self._client_factory is not None:
            client = self._client_factory(order.library)
            self._clients[order.library] = client
            return client
        msg = (
            f"no Zotero client registered for library {order.library!r}; "
            "pass a clients mapping or a client_factory to ReplenishmentRunner"
        )
        raise ReplenishError(msg)

    def run(
        self,
        orders: Iterable[ReplenishOrder],
        *,
        continue_on_error: bool = True,
    ) -> BatchReceipt:
        """Run a batch of orders in sequence and return the batch receipt.

        Per-order download/conflict failures are recorded as ``failed`` or
        ``conflict`` receipt entries; with ``continue_on_error=True`` (the
        default) the remaining orders still run.
        """
        for order_seq, order in enumerate(orders):
            if not self._run_one(order, order_seq) and not continue_on_error:
                raise self._last_error
        return self.receipt

    def _run_one(self, order: ReplenishOrder, order_seq: int) -> bool:
        """Run one order, capturing and recording its failure.

        Returns ``True`` when the claim completed (including a recorded
        conflict, which :meth:`claim` raises) and ``False`` when it raised.
        """
        try:
            self.claim(order, order_seq=order_seq)
        except Exception as exc:  # recorded inside claim; batch keeps going
            self._last_error = exc
            return False
        return True

    def claim(
        self,
        order: ReplenishOrder,
        *,
        order_seq: int | None = None,
    ) -> ReceiptEntry:
        """Execute one order (or an approved same-version re-claim).

        Returns the persisted :class:`ReceiptEntry`. Raises
        :class:`ReplenishConflictError` for an unresolvable name clash and
        re-raises transport errors after recording a ``failed`` entry.
        """
        entry = ReceiptEntry.new(self.batch_id, order, order_seq=order_seq)

        prior = self.store.latest_committed_for_identity(
            order.library, order.item_key, order.version
        )
        if prior is not None and not order.reclaim_allowed:
            entry.status = STATUS_CONFLICT
            entry.reason = REASON_RECLAIM_NOT_APPROVED
            entry.relative_path = (
                f"{safe_component(order.library)}/"
                f"{safe_component(order.item_key)}/{order.filename}"
            )
            self._record(entry)
            msg = (
                f"re-claim of {order.library}/{order.item_key}@v{order.version} "
                "is not approved by this order"
            )
            raise ReplenishConflictError(
                msg, order=order, reason=REASON_RECLAIM_NOT_APPROVED, occupant=prior
            )

        client = self.client_for(order)
        try:
            payload = client.file(order.item_key)
        except Exception as exc:  # transport/protocol failure: record and surface
            entry.status = STATUS_FAILED
            entry.error = f"{type(exc).__name__}: {exc}"
            request = getattr(client, "request", None)
            entry.source_url = str(getattr(request, "url", "") or "") or None
            self._record(entry)
            raise

        payload = bytes(payload)
        response = getattr(client, "request", None)
        kind, content_type = classify_attachment_response(
            response, getattr(client, "formats", None)
        )
        entry.kind = kind
        entry.content_type = content_type or None
        entry.sha256 = sha256_bytes(payload)
        entry.size = len(payload)
        entry.source_url = str(getattr(response, "url", "") or "") or None

        with self._lock:
            self._resolve_and_land(order, entry, payload, kind)
            self._record(entry)
        return entry

    def _record(self, entry: ReceiptEntry) -> None:
        with self._lock:
            # The journal is the durable audit trail. Append first, then
            # rebuild this batch's snapshot from it so that a re-claim run in
            # a second process (or a second runner instance sharing the root)
            # can never overwrite entries it did not hold in memory.
            self.store.append_journal(entry)
            self.receipt.entries = [
                logged
                for logged in self.store.journal_entries()
                if logged.batch_id == self.batch_id
            ]
            self.store.write_batch(self.receipt)

    def _relative(self, target: Path) -> str:
        return target.relative_to(self.root).as_posix()

    def _matching_committed_file(
        self,
        target: Path,
        relative_path: str,
        order: ReplenishOrder,
        digest: str,
    ) -> ReceiptEntry | None:
        """Return the receipt proving ``target`` is this exact approved entity."""
        record = self.store.latest_committed_for_path(relative_path)
        if record is None or not target.is_file():
            return None
        try:
            disk_digest = sha256_file(target)
        except OSError:
            return None
        if (
            record.library == order.library
            and record.item_key == order.item_key
            and record.version == order.version
            and record.sha256 == digest
            and disk_digest == record.sha256 == digest
        ):
            return record
        return None

    def _occupancy_reason(self, relative_path: str, order: ReplenishOrder) -> str:
        record = self.store.latest_committed_for_path(relative_path)
        if record is None:
            return REASON_UNTRACKED_NAME
        if record.library == order.library and record.item_key == order.item_key:
            if record.version != order.version:
                return REASON_VERSION_MISMATCH
            if record.sha256:
                return REASON_CONTENT_MISMATCH
        return REASON_FOREIGN_IDENTITY

    def _resolve_and_land(
        self,
        order: ReplenishOrder,
        entry: ReceiptEntry,
        payload: bytes,
        kind: str,
    ) -> None:
        library_dir = (
            self.root / safe_component(order.library) / safe_component(order.item_key)
        )
        primary_name = conventional_filename(order.filename, kind)
        primary_target = library_dir / primary_name
        primary_relative = self._relative(primary_target)
        entry.filename = primary_name
        entry.relative_path = primary_relative

        matching = self._matching_committed_file(
            primary_target, primary_relative, order, entry.sha256 or ""
        )
        if matching is not None:
            entry.status = STATUS_REUSED
            entry.reused_receipt_id = matching.receipt_id
            return

        if primary_target.exists():
            reason = self._occupancy_reason(primary_relative, order)
            self._route_blocked_name(
                order,
                entry,
                payload,
                kind,
                contested_target=primary_target,
                contested_relative=primary_relative,
                reason=reason,
            )
            return

        atomic_write_bytes(primary_target, payload)
        entry.status = STATUS_LANDED

    def _route_blocked_name(
        self,
        order: ReplenishOrder,
        entry: ReceiptEntry,
        payload: bytes,
        kind: str,
        *,
        contested_target: Path,
        contested_relative: str,
        reason: str,
    ) -> None:
        occupant = self.store.latest_committed_for_path(contested_relative)
        if not order.backup_filename:
            entry.status = STATUS_CONFLICT
            entry.reason = reason
            self._record(entry)
            msg = (
                f"licensed name {order.filename!r} for library {order.library!r} "
                f"item {order.item_key!r} version {order.version} is occupied by a "
                f"non-matching entity ({reason}); the order permits no backup name"
            )
            raise ReplenishConflictError(
                msg,
                order=order,
                target=contested_target,
                reason=reason,
                occupant=occupant,
            )

        backup_name = conventional_filename(order.backup_filename, kind)
        backup_target = contested_target.parent / backup_name
        backup_relative = self._relative(backup_target)
        entry.filename = backup_name
        entry.relative_path = backup_relative

        matching = self._matching_committed_file(
            backup_target, backup_relative, order, entry.sha256 or ""
        )
        if matching is not None:
            entry.status = STATUS_REUSED
            entry.reused_receipt_id = matching.receipt_id
            return

        if backup_target.exists():
            entry.status = STATUS_CONFLICT
            entry.reason = REASON_BACKUP_OCCUPIED
            self._record(entry)
            msg = (
                f"backup name {order.backup_filename!r} is also occupied; "
                f"cannot land {order.library}/{order.item_key}@v{order.version}"
            )
            raise ReplenishConflictError(
                msg,
                order=order,
                target=backup_target,
                reason=REASON_BACKUP_OCCUPIED,
                occupant=self.store.latest_committed_for_path(backup_relative),
            )

        atomic_write_bytes(backup_target, payload)
        entry.status = STATUS_LANDED_BACKUP
