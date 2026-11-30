"""Versioned, mmap-backed prefix catalog built on top of :mod:`marisa_trie`.

The quote-approval flow needs to classify a product *detail* (e.g. ``PA72``)
by the longest dictionary prefix it carries (``P`` -> ``PA`` -> ``PA7``).
A MARISA trie is rebuilt whenever the dictionary changes, and rebuilding
reassigns every key's internal id: an id that meant ``PA7`` in one build can
mean ``PB`` (or ``PA``) in the next one.  An approval that only persisted the
internal id therefore re-opens as the wrong category once a new dictionary is
published.

This module makes a rebuild safe to roll out:

* every approval stores the *version*, the matched *prefix* and the *internal
  id* together, so an old audit is always re-interpreted through the exact
  dictionary that was active when it was taken;
* each dictionary version is an immutable, memory-mapped
  :class:`marisa_trie.Trie` wrapped in a :class:`ReadWindow`;
* publishing a new version first builds and maps the new window and only then
  flips the "current" pointer, so batches still reading an old window keep
  their original mapping and business numbers;
* a version may declare paused (blocked) prefixes.  A paused range stops the
  lookup instead of letting it fall through to a shorter, still-active rule.

Every lookup returns a :class:`PrefixResult` carrying the version, the
matched prefix and an explicit miss/block reason.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

import marisa_trie

# Reason codes attached to every :class:`PrefixResult`.
REASON_MATCH = "match"
REASON_NO_PREFIX = "no_prefix"
REASON_RANGE_PAUSED = "range_paused"
REASON_UNKNOWN_VERSION = "unknown_version"
REASON_CATALOG_CLOSED = "catalog_closed"

_MARISA_SUFFIX = ".marisa"
_SIDECAR_SUFFIX = ".json"
_CATALOG_FILE = "catalog.json"


@dataclass(frozen=True)
class PrefixResult:
    """Outcome of a single prefix lookup.

    ``matched`` is ``False`` for misses and paused ranges; in that case
    ``prefix``/``internal_id``/``business_no`` describe the closest candidate
    (the blocking prefix when paused) rather than a usable category.
    """

    version: str | None
    detail: str
    prefix: str | None
    internal_id: int | None
    business_no: Any
    matched: bool
    reason: str
    candidates: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "detail": self.detail,
            "prefix": self.prefix,
            "internal_id": self.internal_id,
            "business_no": self.business_no,
            "matched": self.matched,
            "reason": self.reason,
            "candidates": list(self.candidates),
        }


def _atomic_write(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` atomically (same-directory temp + rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


@dataclass
class CatalogVersion:
    """One immutable dictionary version, backed by a memory-mapped trie."""

    version: str
    trie: marisa_trie.Trie
    path: Path
    business_numbers: dict[str, Any]
    paused: frozenset[str]
    order: int

    def prefixes(self, detail: str) -> tuple[str, ...]:
        return tuple(self.trie.prefixes(detail))

    def internal_id(self, prefix: str) -> int:
        return self.trie.key_id(prefix)

    def resolve(self, detail: str) -> PrefixResult:
        candidates = tuple(self.trie.prefixes(detail))
        if not candidates:
            return PrefixResult(
                version=self.version,
                detail=detail,
                prefix=None,
                internal_id=None,
                business_no=None,
                matched=False,
                reason=REASON_NO_PREFIX,
                candidates=candidates,
            )

        # A paused prefix anywhere in the matched chain blocks the detail.
        # We deliberately do *not* fall through to a shorter active rule such
        # as "P" when the whole "PA" range is suspended.
        paused_hits = [prefix for prefix in candidates if prefix in self.paused]
        if paused_hits:
            blocker = max(paused_hits, key=len)
            return PrefixResult(
                version=self.version,
                detail=detail,
                prefix=blocker,
                internal_id=self.trie.key_id(blocker),
                business_no=self.business_numbers.get(blocker),
                matched=False,
                reason=REASON_RANGE_PAUSED,
                candidates=candidates,
            )

        longest = max(candidates, key=len)
        return PrefixResult(
            version=self.version,
            detail=detail,
            prefix=longest,
            internal_id=self.trie.key_id(longest),
            business_no=self.business_numbers.get(longest),
            matched=True,
            reason=REASON_MATCH,
            candidates=candidates,
        )


class ReadWindow:
    """A pinned read handle onto one :class:`CatalogVersion`.

    A window keeps its version alive for as long as the handle exists, so a
    batch that opened the window before a rebuild keeps resolving against its
    own dictionary even after newer versions have been published.
    """

    def __init__(self, catalog: "VersionedPrefixCatalog", version: CatalogVersion):
        self._catalog = catalog
        self._version = version
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def version(self) -> str:
        return self._version.version

    @property
    def trie(self) -> marisa_trie.Trie:
        return self._version.trie

    @property
    def paused(self) -> frozenset[str]:
        return self._version.paused

    def prefixes(self, detail: str) -> tuple[str, ...]:
        return self._version.prefixes(detail)

    def internal_id(self, prefix: str) -> int:
        return self._version.internal_id(prefix)

    def resolve(self, detail: str) -> PrefixResult:
        if self._closed:
            raise RuntimeError(f"read window for version {self.version!r} is closed")
        return self._version.resolve(detail)

    def resolve_many(self, details: Iterable[str]) -> list[PrefixResult]:
        return [self.resolve(detail) for detail in details]

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._catalog._release_window(self._version.version)

    def __enter__(self) -> "ReadWindow":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class VersionedPrefixCatalog:
    """Holds every published dictionary version and hands out read windows.

    Each version is persisted as ``<version>.marisa`` (the memory-mapped trie)
    plus a ``<version>.json`` sidecar holding business numbers and paused
    prefixes.  A ``catalog.json`` file remembers which version is current, so a
    catalog can be re-opened in a new process against the same directory and
    still audit old approvals through their original dictionary.
    """

    def __init__(self, store_dir: str | os.PathLike[str]):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._versions: dict[str, CatalogVersion] = {}
        self._window_refs: dict[str, int] = {}
        self._current: str | None = None
        self._closed = False
        self._load_pointer()

    # ------------------------------------------------------------------ state

    def _load_pointer(self) -> None:
        pointer = self.store_dir / _CATALOG_FILE
        if pointer.exists():
            data = json.loads(pointer.read_text(encoding="utf-8"))
            self._current = data.get("current")

    def _write_pointer(self) -> None:
        _atomic_write(
            self.store_dir / _CATALOG_FILE,
            json.dumps({"current": self._current}, ensure_ascii=False).encode("utf-8"),
        )

    def _marisa_path(self, version: str) -> Path:
        self._validate_version(version)
        return self.store_dir / f"{version}{_MARISA_SUFFIX}"

    def _sidecar_path(self, version: str) -> Path:
        self._validate_version(version)
        return self.store_dir / f"{version}{_SIDECAR_SUFFIX}"

    @staticmethod
    def _validate_version(version: str) -> None:
        if not isinstance(version, str) or not version:
            raise ValueError("version must be a non-empty string")
        if os.sep in version or "/" in version or version in {".", ".."}:
            raise ValueError(f"invalid version id: {version!r}")

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def current_version(self) -> str | None:
        with self._lock:
            return self._current

    def versions(self) -> tuple[str, ...]:
        with self._lock:
            on_disk = {
                path.name[: -len(_MARISA_SUFFIX)]
                for path in self.store_dir.glob(f"*{_MARISA_SUFFIX}")
            }
            return tuple(sorted(on_disk | set(self._versions)))

    def is_paused(self, version: str, prefix: str) -> bool:
        return prefix in self._require_version(version).paused

    # ---------------------------------------------------------------- publish

    def publish(
        self,
        version: str,
        entries: Iterable[str | tuple[str, Any]],
        paused: Iterable[str] = (),
        *,
        order: int = marisa_trie.LABEL_ORDER,
        make_current: bool = True,
    ) -> CatalogVersion:
        """Build, persist and map a new dictionary version.

        ``entries`` is an iterable of either plain prefix strings or
        ``(prefix, business_no)`` pairs.  Internal ids are assigned by MARISA
        when the trie is built and therefore change between rebuilds; the
        business number is caller-owned and stays stable across versions.

        The heavy build/mmap happens before the current pointer is touched, so
        readers already holding a window are unaffected by the publish.
        """
        self._validate_version(version)
        with self._lock:
            if self._closed:
                raise RuntimeError("catalog is closed")
            if version in self._versions or self._marisa_path(version).exists():
                raise ValueError(f"version {version!r} already exists")

        business_numbers: dict[str, Any] = {}
        prefixes: list[str] = []
        for entry in entries:
            if isinstance(entry, str):
                prefix, business_no = entry, None
            else:
                prefix, business_no = entry
            if prefix in business_numbers:
                raise ValueError(f"duplicate prefix in version {version!r}: {prefix!r}")
            business_numbers[prefix] = business_no
            prefixes.append(prefix)

        paused_set = frozenset(paused)
        unknown_paused = paused_set - set(prefixes)
        if unknown_paused:
            raise ValueError(
                f"paused prefixes missing from version {version!r}: {sorted(unknown_paused)}"
            )

        # Build the immutable trie.  LABEL_ORDER gives deterministic,
        # lexicographic internal ids, so inserting a key before an existing one
        # visibly shifts the survivors' ids on rebuild.
        trie = marisa_trie.Trie(prefixes, order=order)

        marisa_path = self._marisa_path(version)
        sidecar_path = self._sidecar_path(version)
        _atomic_write(
            sidecar_path,
            json.dumps(
                {
                    "version": version,
                    "order": int(order),
                    "business_numbers": business_numbers,
                    "paused": sorted(paused_set),
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        trie.save(str(marisa_path))

        # Re-open through mmap: the published, long-lived read window.
        mapped = marisa_trie.Trie().mmap(str(marisa_path))
        published = CatalogVersion(
            version=version,
            trie=mapped,
            path=marisa_path,
            business_numbers=dict(business_numbers),
            paused=paused_set,
            order=int(order),
        )

        with self._lock:
            self._versions[version] = published
            if make_current or self._current is None:
                self._current = version
                self._write_pointer()
        return published

    # ------------------------------------------------------------------ reads

    def _load_version(self, version: str) -> CatalogVersion:
        marisa_path = self._marisa_path(version)
        sidecar_path = self._sidecar_path(version)
        if not marisa_path.exists() or not sidecar_path.exists():
            raise KeyError(f"unknown dictionary version: {version!r}")
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        mapped = marisa_trie.Trie().mmap(str(marisa_path))
        return CatalogVersion(
            version=version,
            trie=mapped,
            path=marisa_path,
            business_numbers=dict(sidecar.get("business_numbers", {})),
            paused=frozenset(sidecar.get("paused", ())),
            order=int(sidecar.get("order", marisa_trie.LABEL_ORDER)),
        )

    def _require_version(self, version: str) -> CatalogVersion:
        with self._lock:
            existing = self._versions.get(version)
            if existing is not None:
                return existing
        loaded = self._load_version(version)
        with self._lock:
            # Another thread may have loaded it concurrently; keep one copy.
            existing = self._versions.setdefault(version, loaded)
            return existing

    def open_window(self, version: str | None = None) -> ReadWindow:
        """Open a read window, pinning one dictionary version.

        ``version=None`` pins the current version.  Old versions stay on disk
        and are re-mapped on demand, so historical audits never depend on the
        newest dictionary.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError(REASON_CATALOG_CLOSED)
            if version is None:
                if self._current is None:
                    raise KeyError("no dictionary version has been published yet")
                version = self._current
            target = self._require_version(version)
            self._window_refs[version] = self._window_refs.get(version, 0) + 1
            return ReadWindow(self, target)

    def current_window(self) -> ReadWindow:
        return self.open_window(None)

    def read(self, version: str | None = None) -> ReadWindow:
        """Alias for :meth:`open_window` (the prefix-read backend entry)."""
        return self.open_window(version)

    def _release_window(self, version: str) -> None:
        with self._lock:
            refs = self._window_refs.get(version, 0)
            if refs > 0:
                self._window_refs[version] = refs - 1

    def open_window_count(self, version: str | None = None) -> int:
        with self._lock:
            if version is None:
                return sum(self._window_refs.values())
            return self._window_refs.get(version, 0)

    def resolve(self, detail: str, version: str | None = None) -> PrefixResult:
        with self.open_window(version) as window:
            return window.resolve(detail)

    # --------------------------------------------------------------- teardown

    def close(self) -> None:
        """Release every memory-mapped window."""
        with self._lock:
            self._versions.clear()
            self._window_refs.clear()
            self._closed = True

    def __contains__(self, version: object) -> bool:
        return version in self.versions()


class AuditService:
    """Persists quote-approval decisions and re-opens them by version.

    An approval record stores the version, detail, matched prefix, internal id
    and business number captured at decision time.  Re-auditing always routes
    through the recorded version, never through whatever dictionary is current.
    """

    def __init__(self, catalog: VersionedPrefixCatalog, audit_path: str | os.PathLike[str]):
        self.catalog = catalog
        self.audit_path = Path(audit_path)
        self._write_lock = threading.Lock()

    def record_approval(
        self,
        detail: str,
        *,
        version: str | None = None,
        window: ReadWindow | None = None,
        approval_id: str | int | None = None,
    ) -> dict[str, Any]:
        own_window = window is None
        if window is None:
            window = self.catalog.open_window(version)
        try:
            result = window.resolve(detail)
        finally:
            if own_window:
                window.close()

        entry = {
            "approval_id": approval_id,
            **result.to_dict(),
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._write_lock:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return entry

    def history(self) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        with self.audit_path.open("r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def review(self, entry: dict[str, Any] | str | int) -> PrefixResult:
        """Re-resolve a stored approval through its original dictionary.

        ``entry`` may be an approval record, an approval id, or an index.
        """
        record = self._coerce_entry(entry)
        version = record["version"]
        with self.catalog.open_window(version) as window:
            return window.resolve(record["detail"])

    def _coerce_entry(self, entry: dict[str, Any] | str | int) -> dict[str, Any]:
        if isinstance(entry, dict):
            return entry
        history = self.history()
        if isinstance(entry, int):
            return history[entry]
        for record in history:
            if record.get("approval_id") == entry:
                return record
        raise KeyError(f"unknown approval id: {entry!r}")

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.history())
