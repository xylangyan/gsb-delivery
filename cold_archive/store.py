"""Local object-storage double and the versioned current manifest.

The store is a filesystem-backed stand-in for the cold object endpoint:

* a write credential owns a temporary session with immutable, indexed parts;
* ``put_part`` success only means the bytes arrived -- same-index re-uploads
  of identical bytes are idempotent no-ops, different bytes conflict (received
  parts are never overwritten by retransmission);
* ``commit`` reads every part back from disk and verifies size/hash part by
  part, assembles the object and runs an object verifier (standard ZIP checks)
  before minting a content-addressed :class:`ObjectCredential`;
* :class:`Manifest` switches the current pointer with monotonic revisions and
  keeps a snapshot per revision so older manifests still open their versions.

A fresh ``LocalObjectStore(root)`` over the same directory simulates a recovery
process querying the real server state.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .model import (
    ObjectCredential,
    PartReadback,
    PartReceipt,
    WriteCredential,
    sha256_hex,
)
from .errors import (
    CommitOutcomeUnknown,
    ManifestConflict,
    ObjectVerificationError,
    UnknownWriteCredential,
)


class PartConflictError(Exception):
    """A part index already holds different bytes; retransmission cannot overwrite."""


class CommitResultLost(CommitOutcomeUnknown):
    """Connection dropped after the server committed, before the result returned."""


class CommitReceiptLate(CommitOutcomeUnknown):
    """No transport error, but the commit receipt arrived after the wait window."""


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_bytes(path, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"))


@dataclass
class SessionState:
    credential_id: str
    batch_id: str
    object_key: str
    status: str  # 'writing' | 'committed'
    parts: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    committed: Optional[ObjectCredential] = None
    last_error: Optional[str] = None


class LocalObjectStore:
    def __init__(self, root: os.PathLike | str):
        self.root = Path(root)
        self.sessions_dir = self.root / "sessions"
        self.manifests_dir = self.root / "manifests"
        self.manifest_path = self.root / "manifest.json"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.manifests_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    def _session_dir(self, credential_id: str) -> Path:
        return self.sessions_dir / credential_id

    def _parts_dir(self, credential_id: str) -> Path:
        return self._session_dir(credential_id) / "parts"

    def _part_path(self, credential_id: str, index: int) -> Path:
        return self._parts_dir(credential_id) / f"{index:06d}.part"

    def _session_file(self, credential_id: str) -> Path:
        return self._session_dir(credential_id) / "session.json"

    def _credential_file(self, credential_id: str) -> Path:
        return self._session_dir(credential_id) / "credential.json"

    def _committed_dir(self, credential_id: str) -> Path:
        return self._session_dir(credential_id) / "committed"

    # ----------------------------------------------------------------- session
    def begin_write(self, credential: WriteCredential) -> SessionState:
        session_dir = self._session_dir(credential.credential_id)
        if self._session_file(credential.credential_id).exists():
            return self.get_session_state(credential.credential_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        self._parts_dir(credential.credential_id).mkdir(parents=True, exist_ok=True)
        state = SessionState(
            credential_id=credential.credential_id,
            batch_id=credential.batch_id,
            object_key=credential.object_key,
            status="writing",
        )
        self._write_session(state)
        return state

    def _write_session(self, state: SessionState) -> None:
        payload = {
            "credential_id": state.credential_id,
            "batch_id": state.batch_id,
            "object_key": state.object_key,
            "status": state.status,
            "parts": {str(index): meta for index, meta in sorted(state.parts.items())},
            "committed": state.committed.as_dict() if state.committed else None,
            "last_error": state.last_error,
        }
        _atomic_write_json(self._session_file(state.credential_id), payload)

    def get_session_state(self, credential_id: str) -> SessionState:
        path = self._session_file(credential_id)
        if not path.exists():
            raise UnknownWriteCredential(f"no write session for credential {credential_id!r}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        committed = None
        if raw.get("committed"):
            committed = ObjectCredential(**raw["committed"])
        return SessionState(
            credential_id=raw["credential_id"],
            batch_id=raw["batch_id"],
            object_key=raw["object_key"],
            status=raw["status"],
            parts={int(index): meta for index, meta in raw.get("parts", {}).items()},
            committed=committed,
            last_error=raw.get("last_error"),
        )

    # -------------------------------------------------------------------- parts
    def put_part(self, credential_id: str, index: int, data: bytes) -> PartReceipt:
        state = self.get_session_state(credential_id)
        if state.status == "committed":
            # A committed session never accepts new parts; return the existing
            # receipt for the index when bytes match.
            existing = state.parts.get(index)
            if existing is not None and existing["sha256"] == sha256_hex(data):
                return PartReceipt(
                    index=index, size=len(data), sha256=existing["sha256"],
                    etag=existing["etag"], arrived=True, reused=True,
                )
            raise PartConflictError(
                f"session {credential_id} already committed; cannot write part {index}"
            )
        if index < 0:
            raise ValueError("part index must be non-negative")

        part_path = self._part_path(credential_id, index)
        digest = sha256_hex(data)
        if part_path.exists():
            existing_bytes = part_path.read_bytes()
            existing_digest = sha256_hex(existing_bytes)
            if existing_digest == digest:
                return PartReceipt(
                    index=index, size=len(existing_bytes), sha256=existing_digest,
                    etag=f"local-{existing_digest[:16]}", arrived=True, reused=True,
                )
            raise PartConflictError(
                f"part {index} of credential {credential_id} already holds "
                f"{len(existing_bytes)} bytes ({existing_digest[:12]}); refusing to "
                f"overwrite with {len(data)} bytes ({digest[:12]})"
            )

        _atomic_write_bytes(part_path, data)
        meta = {"size": len(data), "sha256": digest, "etag": f"local-{digest[:16]}"}
        state.parts[index] = meta
        self._write_session(state)
        return PartReceipt(
            index=index, size=len(data), sha256=digest,
            etag=meta["etag"], arrived=True, reused=False,
        )

    def readback_part(self, credential_id: str, index: int) -> PartReadback:
        state = self.get_session_state(credential_id)
        meta = state.parts.get(index)
        if meta is None:
            return PartReadback(index=index, size=0, sha256="", expected_size=0,
                                 expected_sha256="", ok=False)
        part_path = self._part_path(credential_id, index)
        data = part_path.read_bytes() if part_path.exists() else b""
        actual_sha = sha256_hex(data)
        ok = len(data) == meta["size"] and actual_sha == meta["sha256"]
        return PartReadback(
            index=index, size=len(data), sha256=actual_sha,
            expected_size=meta["size"], expected_sha256=meta["sha256"], ok=ok,
        )

    def readback_all_parts(self, credential_id: str) -> List[PartReadback]:
        state = self.get_session_state(credential_id)
        return [self.readback_part(credential_id, index) for index in sorted(state.parts)]

    def assemble_parts(self, credential_id: str) -> bytes:
        state = self.get_session_state(credential_id)
        indices = sorted(state.parts)
        if not indices:
            return b""
        if indices != list(range(len(indices))):
            missing = sorted(set(range(max(indices) + 1)) - set(indices))
            raise ObjectVerificationError(
                f"credential {credential_id} has non-contiguous parts; missing {missing}"
            )
        return b"".join(self._part_path(credential_id, index).read_bytes() for index in indices)

    # ------------------------------------------------------------------- commit
    def commit(
        self,
        credential_id: str,
        verifier: Optional[Callable[[bytes], None]] = None,
        *,
        now_iso: Optional[str] = None,
        member_count: int = 0,
    ) -> ObjectCredential:
        """Verify and commit the temp object; idempotent for a committed session."""
        state = self.get_session_state(credential_id)
        if state.status == "committed" and state.committed is not None:
            return state.committed

        readbacks = self.readback_all_parts(credential_id)
        bad = [rb for rb in readbacks if not rb.ok]
        if bad:
            state.last_error = f"part readback mismatch at {[rb.index for rb in bad]}"
            self._write_session(state)
            raise ObjectVerificationError(state.last_error)

        try:
            obj = self.assemble_parts(credential_id)
        except ObjectVerificationError as exc:
            state.last_error = str(exc)
            self._write_session(state)
            raise

        if verifier is not None:
            try:
                verifier(obj)
            except Exception as exc:  # verification failure must not publish
                state.last_error = f"object verification failed: {exc}"
                self._write_session(state)
                raise ObjectVerificationError(state.last_error) from exc

        digest = sha256_hex(obj)
        version_id = f"objver-{digest[:16]}"
        committed_dir = self._committed_dir(credential_id)
        committed_dir.mkdir(parents=True, exist_ok=True)
        object_path = committed_dir / f"{version_id}.zip"
        _atomic_write_bytes(object_path, obj)

        credential = ObjectCredential(
            credential_id=credential_id,
            object_key=state.object_key,
            version_id=version_id,
            sha256=digest,
            size=len(obj),
            member_count=member_count,
            created_at=now_iso or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            manifest_revision=0,
        )
        _atomic_write_json(self._credential_file(credential_id), credential.as_dict())
        state.status = "committed"
        state.committed = credential
        state.last_error = None
        self._write_session(state)
        return credential

    def read_committed_object(self, credential: ObjectCredential) -> bytes:
        path = self._committed_dir(credential.credential_id) / f"{credential.version_id}.zip"
        return path.read_bytes()

    def committed_version_ids(self, credential_id: str) -> List[str]:
        directory = self._committed_dir(credential_id)
        if not directory.exists():
            return []
        return sorted(p.stem for p in directory.glob("*.zip"))

    # ----------------------------------------------------------------- manifest
    def load_manifest(self) -> Dict[str, Any]:
        if not self.manifest_path.exists():
            return {"revision": 0, "current": None, "history": []}
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def publish_manifest(
        self,
        credential: ObjectCredential,
        *,
        expected_revision: Optional[int] = None,
    ) -> tuple[int, bool]:
        """Atomically switch the current manifest pointer.

        Idempotent on ``version_id``/``credential_id`` and guarded by an
        optimistic revision check so a stale writer cannot roll the pointer
        back with an old manifest.
        """
        manifest = self.load_manifest()
        current = manifest.get("current")
        if expected_revision is not None and expected_revision != manifest["revision"]:
            raise ManifestConflict(
                f"stale manifest writer expected revision {expected_revision} but disk "
                f"is at revision {manifest['revision']}; refusing to overwrite"
            )
        if current and current.get("version_id") == credential.version_id and (
            current.get("credential_id") == credential.credential_id
        ):
            return manifest["revision"], False
        for entry in manifest.get("history", []):
            cand = entry.get("credential", {})
            if cand.get("version_id") == credential.version_id:
                return manifest["revision"], False

        new_revision = int(manifest["revision"]) + 1
        entry = {
            "revision": new_revision,
            "published_at": credential.created_at,
            "credential": credential.as_dict(),
        }
        manifest["revision"] = new_revision
        manifest["current"] = credential.as_dict()
        manifest.setdefault("history", []).append(entry)
        _atomic_write_json(self.manifest_path, manifest)
        _atomic_write_json(self.manifests_dir / f"rev-{new_revision}.json", manifest)
        return new_revision, True

    def current_credential(self) -> Optional[ObjectCredential]:
        current = self.load_manifest().get("current")
        return ObjectCredential(**current) if current else None

    def load_revision(self, revision: int) -> Dict[str, Any]:
        snapshot = self.manifests_dir / f"rev-{revision}.json"
        if snapshot.exists():
            return json.loads(snapshot.read_text(encoding="utf-8"))
        if revision == self.load_manifest()["revision"]:
            return self.load_manifest()
        raise FileNotFoundError(f"manifest revision {revision} not found")

    def current_revision(self) -> int:
        return int(self.load_manifest()["revision"])


class Manifest:
    """Versioned current-manifest facade over a :class:`LocalObjectStore`."""

    def __init__(self, store: "LocalObjectStore"):
        self.store = store

    def load(self) -> Dict[str, Any]:
        return self.store.load_manifest()

    def publish(
        self, credential: ObjectCredential, *, expected_revision: Optional[int] = None
    ) -> tuple[int, bool]:
        return self.store.publish_manifest(credential, expected_revision=expected_revision)

    def current(self) -> Optional[ObjectCredential]:
        return self.store.current_credential()

    def revision(self) -> int:
        return self.store.current_revision()

    def load_revision(self, revision: int) -> Dict[str, Any]:
        return self.store.load_revision(revision)


class NetworkSim:
    """Scripted network behavior around the commit result.

    Part writes are intentionally reliable: the brief's failure happens after
    the last part has arrived and while the commit result is in flight.
    """

    def __init__(self, commit_fault: Optional[str] = None):
        # commit_fault: None | 'drop_response_after_commit' | 'late_receipt'
        self.commit_fault = commit_fault
        self.events: List[str] = []

    def run_commit(self, server_commit: Callable[[], ObjectCredential]) -> ObjectCredential:
        credential = server_commit()
        self.events.append("server-commit-completed")
        if self.commit_fault == "drop_response_after_commit":
            self.events.append("connection-reset-before-commit-result")
            raise CommitResultLost(
                "network disconnected after the last part arrived and before the "
                "commit result returned; the server-side commit state is unknown to the caller"
            )
        if self.commit_fault == "late_receipt":
            self.events.append("commit-receipt-delayed-beyond-wait")
            raise CommitReceiptLate(
                "no transport error, but the commit receipt arrived after the client "
                "wait window; the write credential must be reconciled via state query"
            )
        self.events.append("commit-result-received")
        return credential
