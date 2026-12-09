"""Versioned, sealable and independently reopenable ledger books.

The three artefacts in the scenario -- the signed annual old draft
(已签年度旧稿), the quarterly supplement (季度补版) and the archived balances
(归档余额) -- are separate books.  Each book keeps an append-only event log
and numbered revisions.  Signing seals a revision with a SHA-256 digest of the
canonical result; reopening a sealed book records a ``reopened`` event and
starts a new draft revision without mutating the sealed history.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from xbrl.reconcile.aggregate import ReconciliationResult

EVENT_SAVED = "revision_saved"
EVENT_SIGNED = "product_signed"
EVENT_REOPENED = "product_reopened"
EVENT_RESIGNED = "product_resigned"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def seal_payload(payload: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


@dataclass
class RevisionInfo:
    book_id: str
    revision: str
    path: Path
    status: str
    created_at: str
    seal: str | None
    parent: str | None
    record_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "book_id": self.book_id,
            "revision": self.revision,
            "path": str(self.path),
            "status": self.status,
            "created_at": self.created_at,
            "seal": self.seal,
            "parent": self.parent,
            "record_count": self.record_count,
        }


@dataclass
class BookMeta:
    book_id: str
    title: str
    kind: str
    created_at: str
    current_revision: str | None
    sealed_revision: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "book_id": self.book_id,
            "title": self.title,
            "kind": self.kind,
            "created_at": self.created_at,
            "current_revision": self.current_revision,
            "sealed_revision": self.sealed_revision,
        }


class ReopenedBook:
    """A working handle returned by :meth:`LedgerStore.reopen_book`."""

    def __init__(self, store: LedgerStore, book_id: str, base_revision: str, result: dict[str, Any]) -> None:
        self.store = store
        self.book_id = book_id
        self.base_revision = base_revision
        self.result = result

    def save(self, *, note: str | None = None) -> RevisionInfo:
        return self.store.save_revision(
            self.book_id,
            self.result,
            status="draft",
            parent=self.base_revision,
            note=note or f"reopened from {self.base_revision}",
        )

    def sign(self, *, note: str | None = None) -> RevisionInfo:
        revision = self.save(note=note or f"re-sign after reopening {self.base_revision}")
        return self.store.sign_revision(self.book_id, revision.revision, event_type=EVENT_RESIGNED)


class LedgerStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.root / "store.json"
        if not self.registry_path.exists():
            self._write_registry({"books": {}})

    def _read_registry(self) -> dict[str, Any]:
        return json.loads(self.registry_path.read_text(encoding="utf-8"))

    def _write_registry(self, registry: dict[str, Any]) -> None:
        self.registry_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")

    def book_dir(self, book_id: str) -> Path:
        return self.root / "books" / book_id

    def _events_path(self, book_id: str) -> Path:
        return self.book_dir(book_id) / "events.jsonl"

    def _append_event(
        self, book_id: str, event_type: str, revision: str | None, detail: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        events_path = self._events_path(book_id)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        existing = events_path.read_text(encoding="utf-8").splitlines() if events_path.exists() else []
        event = {
            "seq": len(existing) + 1,
            "ts": _now(),
            "book_id": book_id,
            "event": event_type,
            "revision": revision,
            "detail": detail or {},
        }
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def create_book(self, book_id: str, title: str, kind: str = "general") -> BookMeta:
        registry = self._read_registry()
        if book_id in registry["books"]:
            return self.get_book(book_id)
        book_dir = self.book_dir(book_id)
        book_dir.mkdir(parents=True, exist_ok=True)
        meta = {"book_id": book_id, "title": title, "kind": kind, "created_at": _now()}
        (book_dir / "book.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        registry["books"][book_id] = {**meta, "current_revision": None, "sealed_revision": None}
        self._write_registry(registry)
        self._append_event(book_id, "book_created", None, {"title": title, "kind": kind})
        return self.get_book(book_id)

    def get_book(self, book_id: str) -> BookMeta:
        registry = self._read_registry()
        if book_id not in registry["books"]:
            raise KeyError(f"unknown book: {book_id}")
        return BookMeta(**registry["books"][book_id])

    def list_books(self) -> list[BookMeta]:
        registry = self._read_registry()
        return [BookMeta(**meta) for meta in sorted(registry["books"].values(), key=lambda item: item["created_at"])]

    def events(self, book_id: str) -> list[dict[str, Any]]:
        path = self._events_path(book_id)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _next_revision(self, book_id: str) -> str:
        revisions_dir = self.book_dir(book_id) / "revisions"
        existing = (
            sorted(path.name for path in revisions_dir.glob("rev-*") if path.is_dir()) if revisions_dir.exists() else []
        )
        return f"rev-{len(existing) + 1:04d}"

    def save_revision(
        self,
        book_id: str,
        result: ReconciliationResult | dict[str, Any],
        *,
        status: str = "draft",
        parent: str | None = None,
        note: str | None = None,
    ) -> RevisionInfo:
        if isinstance(result, ReconciliationResult):
            payload = result.to_dict()
        else:
            payload = result
        meta = self.get_book(book_id)
        revision = self._next_revision(book_id)
        revision_dir = self.book_dir(book_id) / "revisions" / revision
        revision_dir.mkdir(parents=True, exist_ok=True)
        result_path = revision_dir / "reconciliation.json"
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        seal = seal_payload(payload) if status == "signed" else None
        manifest = {
            "book_id": book_id,
            "revision": revision,
            "parent": parent or meta.current_revision,
            "created_at": _now(),
            "status": status,
            "seal": seal,
            "result_file": str(result_path.relative_to(self.root)),
            "record_count": payload.get("summary", {}).get("total_records", len(payload.get("cells", []))),
            "note": note,
        }
        (revision_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        registry = self._read_registry()
        registry["books"][book_id]["current_revision"] = revision
        if status == "signed":
            registry["books"][book_id]["sealed_revision"] = revision
        self._write_registry(registry)

        self._append_event(
            book_id,
            EVENT_SIGNED if status == "signed" else EVENT_SAVED,
            revision,
            {"status": status, "seal": seal, "note": note, "parent": manifest["parent"]},
        )
        return RevisionInfo(
            book_id=book_id,
            revision=revision,
            path=revision_dir,
            status=status,
            created_at=manifest["created_at"],
            seal=seal,
            parent=manifest["parent"],
            record_count=manifest["record_count"],
        )

    def sign_revision(
        self, book_id: str, revision: str | None = None, *, event_type: str = EVENT_SIGNED
    ) -> RevisionInfo:
        meta = self.get_book(book_id)
        revision = revision or meta.current_revision
        if revision is None:
            raise ValueError(f"book {book_id} has no revision to sign")
        revision_dir = self.book_dir(book_id) / "revisions" / revision
        manifest_path = revision_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload = json.loads((revision_dir / "reconciliation.json").read_text(encoding="utf-8"))
        manifest["status"] = "signed"
        manifest["seal"] = seal_payload(payload)
        manifest["signed_at"] = _now()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        registry = self._read_registry()
        registry["books"][book_id]["current_revision"] = revision
        registry["books"][book_id]["sealed_revision"] = revision
        self._write_registry(registry)
        self._append_event(book_id, event_type, revision, {"seal": manifest["seal"]})
        return RevisionInfo(
            book_id=book_id,
            revision=revision,
            path=revision_dir,
            status="signed",
            created_at=manifest["created_at"],
            seal=manifest["seal"],
            parent=manifest.get("parent"),
            record_count=manifest.get("record_count", 0),
        )

    def list_revisions(self, book_id: str) -> list[dict[str, Any]]:
        revisions_dir = self.book_dir(book_id) / "revisions"
        if not revisions_dir.exists():
            return []
        result = []
        for manifest_path in sorted(revisions_dir.glob("rev-*/manifest.json")):
            result.append(json.loads(manifest_path.read_text(encoding="utf-8")))
        return result

    def load_revision(self, book_id: str, revision: str | None = None) -> dict[str, Any]:
        meta = self.get_book(book_id)
        revision = revision or meta.current_revision
        if revision is None:
            raise KeyError(f"book {book_id} has no revisions")
        path = self.book_dir(book_id) / "revisions" / revision / "reconciliation.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def verify_seal(self, book_id: str, revision: str | None = None) -> bool:
        meta = self.get_book(book_id)
        revision = revision or meta.sealed_revision or meta.current_revision
        if revision is None:
            return False
        revision_dir = self.book_dir(book_id) / "revisions" / revision
        manifest = json.loads((revision_dir / "manifest.json").read_text(encoding="utf-8"))
        if not manifest.get("seal"):
            return False
        payload = json.loads((revision_dir / "reconciliation.json").read_text(encoding="utf-8"))
        return seal_payload(payload) == manifest["seal"]

    def reopen_book(self, book_id: str, revision: str | None = None) -> ReopenedBook:
        """Reopen a book independently of every other book.

        Defaults to the latest sealed revision (the signed artefact).  The
        reopen event is appended to this book's log only.
        """
        meta = self.get_book(book_id)
        base = revision or meta.sealed_revision or meta.current_revision
        if base is None:
            raise KeyError(f"book {book_id} has no revision to reopen")
        payload = self.load_revision(book_id, base)
        self._append_event(
            book_id, EVENT_REOPENED, base, {"from_status": "sealed" if base == meta.sealed_revision else "revision"}
        )
        return ReopenedBook(self, book_id, base, payload)
