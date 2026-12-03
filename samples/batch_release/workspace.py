"""The inbound release workspace used by the local batch-lock sample.

Layout under a temporary root::

    locks/A.lock  locks/B.lock  locks/C.lock
    locks/A-alias.lock -> A.lock          # one approved alias, same physical inode
    locks/aliases.json                    # inventory-approved alias list
    releases/v1/index.json  releases/v1/detail.json   # immutable data versions
    pointer/release-pointer.json          # the single external visibility switch
    ledger/work-orders.json               # exact work-order idempotency record
    events/pointer-replaces.jsonl         # one line per atomic pointer replacement
    events/<trace>.jsonl                  # batch acquire/release order traces

The pointer is the only thing that makes a version externally visible, and it is
advanced with exactly one ``os.replace`` after the whole batch (locks, reads and
corrections) succeeds.  Reads resolve the pointer first and then read the
immutable version directory, so a forked checker always observes one consistent
previous version even while a new batch is in flight.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from filelock import BatchLock

ORDER_A_B_C: tuple[str, ...] = ("A", "B", "C")

#: Inventory-approved alias list: logical alias label -> canonical lock label.
#: The sample additionally creates ``locks/A-alias.lock`` as a symlink to
#: ``locks/A.lock`` so the alias genuinely names the same physical lock.
APPROVED_ALIASES: dict[str, str] = {"A-alias": "A"}

POINTER_NAME = "release-pointer.json"
LEDGER_NAME = "work-orders.json"
POINTER_EVENTS_NAME = "pointer-replaces.jsonl"


class CorrectionRejected(RuntimeError):
    """A correction step rejected the prepared index/detail payload."""


class ReadValidationError(RuntimeError):
    """A read or cross-file version check failed."""


class BatchCommitError(RuntimeError):
    """The commit body refused to advance the pointer."""


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON to a sibling temp file and atomically replace *path* once."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class JsonlTrace:
    """Trace callback that appends every batch event as one JSON line."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, event: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

    @staticmethod
    def read(path: Path | str) -> list[dict[str, Any]]:
        target = Path(path)
        if not target.exists():
            return []
        events: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        return events


@dataclass(frozen=True, slots=True)
class VersionView:
    pointer: dict[str, Any]
    index: dict[str, Any]
    detail: dict[str, Any]

    @property
    def version(self) -> int:
        return int(self.pointer["version"])


@dataclass(frozen=True, slots=True)
class PublishResult:
    work_order: str
    version: int
    committed: bool
    skipped: bool
    reason: str | None = None
    pointer_replacements: int = 0


CorrectionFn = Callable[[dict[str, Any], dict[str, Any]], None]
ValidateFn = Callable[[dict[str, Any], dict[str, Any]], None]
ReadCheckFn = Callable[[VersionView], None]
BuildFn = Callable[[dict[str, Any], dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]]


def default_build(index: dict[str, Any], detail: dict[str, Any], version: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bump the data version and apply the inbound correction for the sample."""
    new_index = dict(index)
    new_detail = dict(detail)
    new_index["version"] = version
    new_detail["version"] = version
    new_index["entries"] = [*index.get("entries", []), {"id": f"idx-v{version}", "title": f"index revision {version}"}]
    new_detail["items"] = [
        *detail.get("items", []),
        {"id": f"d-v{version}", "qty": 1, "corrected": True, "note": f"detail correction for v{version}"},
    ]
    return new_index, new_detail


class ReleaseWorkspace:
    """A temporary inbound-release root with real A/B/C locks and a pointer."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.locks_dir = self.root / "locks"
        self.releases_dir = self.root / "releases"
        self.pointer_dir = self.root / "pointer"
        self.ledger_dir = self.root / "ledger"
        self.events_dir = self.root / "events"
        for directory in (
            self.locks_dir,
            self.releases_dir,
            self.pointer_dir,
            self.ledger_dir,
            self.events_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.pointer_path = self.pointer_dir / POINTER_NAME
        self.ledger_path = self.ledger_dir / LEDGER_NAME
        self.pointer_events_path = self.events_dir / POINTER_EVENTS_NAME
        self.alias_manifest_path = self.locks_dir / "aliases.json"
        self._ensure_lock_layout()

    def lock_path(self, label: str) -> Path:
        return self.locks_dir / f"{label}.lock"

    @property
    def resource_paths(self) -> dict[str, str]:
        return {label: str(self.lock_path(label)) for label in (*ORDER_A_B_C, "A-alias")}

    @property
    def aliases(self) -> dict[str, str]:
        return dict(APPROVED_ALIASES)

    def jsonl_trace(self, name: str) -> JsonlTrace:
        return JsonlTrace(self.events_dir / f"{name}.jsonl")

    def _ensure_lock_layout(self) -> None:
        for label in ORDER_A_B_C:
            path = self.lock_path(label)
            if not path.exists():
                path.touch()
        alias_path = self.lock_path("A-alias")
        if not alias_path.exists() or not alias_path.is_symlink():
            if alias_path.exists() or alias_path.is_symlink():
                alias_path.unlink()
            os.symlink("A.lock", alias_path)
        if not self.alias_manifest_path.exists():
            atomic_write_json(self.alias_manifest_path, {"aliases": dict(APPROVED_ALIASES), "approved": True})
        if not self.ledger_path.exists():
            atomic_write_json(self.ledger_path, {"orders": {}})

    # ---- pointer / data reads -------------------------------------------------

    def read_pointer(self) -> dict[str, Any]:
        return read_json(self.pointer_path)

    def pointer_inode(self) -> int | None:
        try:
            return self.pointer_path.stat().st_ino
        except OSError:
            return None

    def read_version_files(self, version: int) -> tuple[dict[str, Any], dict[str, Any]]:
        version_dir = self.releases_dir / f"v{version}"
        return read_json(version_dir / "index.json"), read_json(version_dir / "detail.json")

    def read_current(self, *, check_consistency: bool = True) -> VersionView:
        pointer = self.read_pointer()
        index, detail = self.read_version_files(int(pointer["version"]))
        if check_consistency and not (
            int(index.get("version", -1)) == int(detail.get("version", -1)) == int(pointer["version"])
        ):
            msg = (
                f"index/detail/pointer versions diverge: pointer={pointer.get('version')} "
                f"index={index.get('version')} detail={detail.get('version')}"
            )
            raise ReadValidationError(msg)
        return VersionView(pointer=pointer, index=index, detail=detail)

    def pointer_replacements(self) -> list[dict[str, Any]]:
        return JsonlTrace.read(self.pointer_events_path)

    def ledger(self) -> dict[str, Any]:
        return read_json(self.ledger_path)

    def committed_order(self, work_order: str) -> dict[str, Any] | None:
        return self.ledger().get("orders", {}).get(work_order)

    # ---- seeding the previous (visible) version --------------------------------

    def seed_version(
        self,
        version: int = 1,
        *,
        work_order: str = "WO-SEED",
        index: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> VersionView:
        index_payload = index or {
            "version": version,
            "entries": [{"id": "idx-seed", "title": f"seed index v{version}"}],
        }
        detail_payload = detail or {"version": version, "items": [{"id": "d-seed", "qty": 7}]}
        version_dir = self.releases_dir / f"v{version}"
        version_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(version_dir / "index.json", index_payload)
        atomic_write_json(version_dir / "detail.json", detail_payload)
        pointer = {
            "version": version,
            "work_order": work_order,
            "digest": self._digest(index_payload, detail_payload),
            "index": f"releases/v{version}/index.json",
            "detail": f"releases/v{version}/detail.json",
            "committed_at": time.time(),
        }
        atomic_write_json(self.pointer_path, pointer)
        return VersionView(pointer=pointer, index=index_payload, detail=detail_payload)

    @staticmethod
    def _digest(index: dict[str, Any], detail: dict[str, Any]) -> str:
        blob = json.dumps({"index": index, "detail": detail}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def _record_pointer_replacement(self, work_order: str, version: int, inode_before: int | None) -> None:
        record = {
            "seq": len(self.pointer_replacements()) + 1,
            "work_order": work_order,
            "version": version,
            "inode_before": inode_before,
            "inode_after": self.pointer_inode(),
            "wall": time.time(),
        }
        with self.pointer_events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _save_ledger(self, ledger: dict[str, Any]) -> None:
        atomic_write_json(self.ledger_path, ledger)

    # ---- the locked commit body ------------------------------------------------

    def commit_locked(
        self,
        work_order: str,
        version: int,
        *,
        build: BuildFn | None = None,
        validate: ValidateFn | None = None,
        correct: CorrectionFn | None = None,
        read_check: ReadCheckFn | None = None,
        base_version: int | None = None,
    ) -> PublishResult:
        """Run read/correct/commit while the caller already holds the batch.

        The pointer is replaced exactly once, only after every step succeeds.
        """
        view = self.read_current()
        expected_base = view.version if base_version is None else base_version
        if view.version != expected_base:
            raise ReadValidationError(f"expected base version {expected_base}, found {view.version}")
        if read_check is not None:
            read_check(view)

        build_fn = build or (lambda index, detail: default_build(index, detail, version))
        new_index, new_detail = build_fn(view.index, view.detail)
        new_index["version"] = version
        new_detail["version"] = version

        if validate is not None:
            validate(new_index, new_detail)
        if correct is not None:
            correct(new_index, new_detail)

        version_dir = self.releases_dir / f"v{version}"
        if version_dir.exists():
            raise BatchCommitError(f"release directory {version_dir} already exists; versions are immutable")
        version_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(version_dir / "index.json", new_index)
        atomic_write_json(version_dir / "detail.json", new_detail)

        inode_before = self.pointer_inode()
        pointer = {
            "version": version,
            "work_order": work_order,
            "digest": self._digest(new_index, new_detail),
            "index": f"releases/v{version}/index.json",
            "detail": f"releases/v{version}/detail.json",
            "committed_at": time.time(),
        }
        atomic_write_json(self.pointer_path, pointer)
        self._record_pointer_replacement(work_order, version, inode_before)

        ledger = self.ledger()
        ledger.setdefault("orders", {})[work_order] = {
            "version": version,
            "digest": pointer["digest"],
            "pointer_inode": self.pointer_inode(),
            "committed_at": time.time(),
        }
        self._save_ledger(ledger)
        return PublishResult(
            work_order=work_order,
            version=version,
            committed=True,
            skipped=False,
            pointer_replacements=len(self.pointer_replacements()),
        )

    # ---- high-level publish with its own batch --------------------------------

    def publish(
        self,
        work_order: str,
        version: int,
        *,
        labels: Sequence[str] = ("A", "B"),
        include_alias: bool = False,
        timeout: float = 2.0,
        poll_interval: float = 0.02,
        trace: Callable[[dict[str, Any]], None] | None = None,
        name: str | None = None,
        build: BuildFn | None = None,
        validate: ValidateFn | None = None,
        correct: CorrectionFn | None = None,
        read_check: ReadCheckFn | None = None,
        base_version: int | None = None,
    ) -> PublishResult:
        """Idempotent work-order publish guarded by a fresh ordered batch."""
        existing = self.committed_order(work_order)
        pointer = self.read_pointer() if self.pointer_path.exists() else {}
        if existing is not None or pointer.get("work_order") == work_order:
            ledger = self.ledger()
            if existing is None:
                ledger.setdefault("orders", {})[work_order] = {
                    "version": int(pointer.get("version", version)),
                    "digest": pointer.get("digest"),
                    "pointer_inode": self.pointer_inode(),
                    "committed_at": time.time(),
                    "repaired_from_pointer": True,
                }
                self._save_ledger(ledger)
            return PublishResult(
                work_order=work_order,
                version=int((existing or {}).get("version", pointer.get("version", version))),
                committed=False,
                skipped=True,
                reason="work-order already committed",
                pointer_replacements=len(self.pointer_replacements()),
            )

        resources: list[str] = list(labels)
        if include_alias and "A" in resources and "A-alias" not in resources:
            resources.append("A-alias")
        batch = BatchLock(
            resources,
            aliases=self.aliases,
            order=list(ORDER_A_B_C),
            resource_paths=self.resource_paths,
            timeout=timeout,
            poll_interval=poll_interval,
            name=name or f"publish:{work_order}",
            trace=trace,
        )
        with batch:
            return self.commit_locked(
                work_order,
                version,
                build=build,
                validate=validate,
                correct=correct,
                read_check=read_check,
                base_version=base_version,
            )
