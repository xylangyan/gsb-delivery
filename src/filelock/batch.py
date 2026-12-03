"""Ordered batches of ordinary :class:`~filelock.FileLock` resources.

A :class:`BatchLock` groups several single-location file locks and acquires them
in one global order.  Every cooperating publisher that names the same resource
group therefore walks the locks in the same direction (``A < B < C``), so two
sides can never each hold half the group and wait on each other.

The batch layer adds four guarantees on top of the ordinary locks:

* **One resource per physical lock.**  Approved aliases (an inventory manifest
  such as ``{"A-alias": "A"}``) and filesystem identity (device/inode, so a
  symlink or hard link counts too) collapse repeated spellings and repeated
  mentions of the same resource into a single :class:`BatchResource`.
* **One shared deadline for the whole batch.**  Each lock receives only the
  time left on the batch budget, so a group that cannot be fully acquired gives
  up within the caller's timeout instead of spending one timeout per lock.
* **Only levels this batch added are released.**  Failed acquisition rolls back
  the claims it succeeded in taking, in reverse order; a batch nested inside an
  outer batch reuses the process-wide reentrant lock instance and releases only
  its own nesting level, leaving the outer hold intact.
* **Fork isolation.**  A forked child resets the shared lock cache and the
  batch's claims.  An inherited lock object is never treated as the child's own
  resource, and child exit cannot release a lock the parent still holds.

The ordinary one-location :class:`~filelock.FileLock` API is unchanged; this
module is purely additive.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ._core import BaseFileLock, Timeout, register_fork_object

if TYPE_CHECKING:
    from types import TracebackType

__all__ = [
    "BatchAliasError",
    "BatchClaim",
    "BatchFileLock",
    "BatchLock",
    "BatchOrderError",
    "BatchResource",
    "BatchTimeout",
    "batch_lock",
    "resolve_batch_resources",
]

#: Rank used when a resource is absent from the explicit ``order`` table.
_UNRANKED: Final[int] = 10**12

TraceCallback = Callable[[dict[str, Any]], None]
ResourceSpec = "str | os.PathLike[str] | BatchResource | tuple[str, str | os.PathLike[str]]"


class BatchError(RuntimeError):
    """Base class for batch configuration and coordination failures."""


class BatchAliasError(BatchError, ValueError):
    """An approved alias does not resolve to the same physical lock."""


class BatchOrderError(BatchError, ValueError):
    """The supplied order is inconsistent with the resolved resources."""


class BatchTimeout(Timeout):
    """A batch could not acquire every resource before its shared deadline.

    This is a :class:`~filelock.Timeout` subclass, so code that already catches
    ``filelock.Timeout`` keeps working.  Every claim the failed attempt added
    has already been released; :attr:`acquired` names the resources that were
    taken before the batch gave up.
    """

    def __init__(
        self,
        *,
        batch_name: str,
        resource: BatchResource,
        elapsed: float,
        budget: float | None,
        acquired: Sequence[BatchClaim | BatchResource],
    ) -> None:
        super().__init__(resource.primary_path)
        self.batch_name = batch_name
        self.resource_label = resource.label
        self.elapsed = elapsed
        self.budget = budget
        labels: list[str] = []
        for item in acquired:
            labels.append(item.resource.label if isinstance(item, BatchClaim) else item.label)
        self.acquired: tuple[str, ...] = tuple(labels)

    def __str__(self) -> str:
        budget = "unlimited" if self.budget is None or self.budget < 0 else f"{self.budget:.3f}s"
        return (
            f"Batch {self.batch_name!r} did not acquire resource {self.resource_label!r} "
            f"on {self.lock_file!r} within {budget} (elapsed {self.elapsed:.3f}s); "
            f"acquired so far: {list(self.acquired)}"
        )


@dataclass(frozen=True, slots=True)
class BatchResource:
    """One distinct physical lock inside a batch.

    :param label: canonical logical name used by the ordering table and traces
    :param primary_path: path handed to the shared ordinary ``FileLock``
    :param spellings: every requested or aliased spelling merged into this resource
    :param identity: filesystem identity key (``("ino", device, inode)`` or a realpath key)
    :param rank: explicit order rank, or :data:`_UNRANKED` when unordered
    """

    label: str
    primary_path: str
    spellings: tuple[str, ...]
    identity: tuple[str, Any, ...]
    rank: int

    @property
    def sort_key(self) -> tuple[int, str]:
        return self.rank, self.primary_path


@dataclass(slots=True)
class BatchClaim:
    """One acquire level held by a :class:`BatchLock` on a shared lock."""

    resource: BatchResource
    lock: BaseFileLock
    pid: int
    sequence: int
    acquired_at: float
    timeout_used: float | None
    already_held: bool


@dataclass(frozen=True, slots=True)
class ResourceStatus:
    """Observed state of one resolved resource without taking a new hold."""

    resource: BatchResource
    held_in_process: bool
    lock_counter: int
    claim_count: int


class _Ref:
    """A normalized input spelling before grouping."""

    __slots__ = ("label", "path", "raw", "physical", "source_path")

    def __init__(
        self,
        raw: str,
        label: str,
        path: str,
        physical: tuple[str, Any, ...] | None,
        source_path: str | None = None,
    ) -> None:
        self.raw = raw
        self.label = label
        self.path = path
        self.physical = physical
        self.source_path = source_path or path


def _source_path_for(spelling: str, label_paths: Mapping[str, str]) -> str:
    if spelling in label_paths:
        return label_paths[spelling]
    return os.path.abspath(spelling)


def _physical_identity(path: str) -> tuple[str, Any, ...]:
    try:
        stat_result = os.stat(path)
    except OSError:
        return ("realpath", os.path.realpath(path))
    return ("ino", stat_result.st_dev, stat_result.st_ino)


def _as_text(value: str | os.PathLike[str]) -> str:
    return os.fspath(value)


def _build_alias_edges(aliases: Mapping[str, str] | Iterable[tuple[str, str]] | None) -> dict[str, str]:
    if aliases is None:
        return {}
    if isinstance(aliases, Mapping):
        return {_as_text(key): _as_text(value) for key, value in aliases.items()}
    return {_as_text(key): _as_text(value) for key, value in aliases}


def _build_rank_map(order: Sequence[str] | Mapping[str, int] | None) -> dict[str, int]:
    if order is None:
        return {}
    if isinstance(order, Mapping):
        return {_as_text(key): int(rank) for key, rank in order.items()}
    return {_as_text(label): index for index, label in enumerate(order)}


def _rank_for(rank_map: Mapping[str, int], *candidates: str) -> int:
    for candidate in candidates:
        if candidate in rank_map:
            return rank_map[candidate]
        stem = os.path.basename(candidate)
        if stem in rank_map:
            return rank_map[stem]
        stem_no_ext = os.path.splitext(stem)[0]
        if stem_no_ext in rank_map:
            return rank_map[stem_no_ext]
        absolute = os.path.abspath(candidate)
        if absolute in rank_map:
            return rank_map[absolute]
    return _UNRANKED


def resolve_batch_resources(
    resources: Iterable[ResourceSpec],
    *,
    aliases: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    order: Sequence[str] | Mapping[str, int] | None = None,
    resource_paths: Mapping[str, str | os.PathLike[str]] | None = None,
) -> tuple[BatchResource, ...]:
    """Resolve, de-duplicate and order a batch's resources.

    :param resources: lock labels, paths, ``(label, path)`` pairs or existing
        :class:`BatchResource` objects.
    :param aliases: approved alias table mapping an alias spelling to its
        canonical spelling (label or path).  Chains are followed.
    :param order: explicit total order as a sequence of canonical labels
        (``["A", "B", "C"]``) or a ``{label: rank}`` mapping.  Resources absent
        from the table sort after ranked ones by canonical path.
    :param resource_paths: maps logical labels to their lock file paths.
    :returns: the distinct physical resources in acquisition order.
    :raises BatchAliasError: an approved alias does not share the target inode.
    """
    alias_edges = _build_alias_edges(aliases)
    rank_map = _build_rank_map(order)
    label_paths = {_as_text(label): _as_text(path) for label, path in (resource_paths or {}).items()}

    def follow_alias(spelling: str) -> str:
        seen: set[str] = set()
        current = spelling
        while current in alias_edges and current not in seen:
            seen.add(current)
            current = alias_edges[current]
        return current

    def resolve_spelling(spelling: str) -> tuple[str, str]:
        """Return ``(canonical_label, canonical_path)`` for one spelling."""
        canonical = follow_alias(spelling)
        if canonical in label_paths:
            return canonical, label_paths[canonical]
        if spelling in label_paths and spelling != canonical:
            return spelling, label_paths[spelling]
        if os.sep in canonical or os.path.exists(canonical):
            return os.path.splitext(os.path.basename(canonical))[0], os.path.abspath(canonical)
        if os.sep in spelling or os.path.exists(spelling):
            return os.path.splitext(os.path.basename(spelling))[0], os.path.abspath(spelling)
        return canonical, os.path.abspath(canonical)

    refs: list[_Ref] = []
    raw_spellings: list[str] = []
    for spec in resources:
        if isinstance(spec, BatchResource):
            refs.append(_Ref(spec.label, spec.label, spec.primary_path, spec.identity, spec.primary_path))
            raw_spellings.extend(spec.spellings)
            continue
        if isinstance(spec, tuple):
            raw_label, raw_path = spec
            label = _as_text(raw_label)
            path = _as_text(raw_path)
            canonical_label, canonical_path = resolve_spelling(label)
            if label in label_paths:
                canonical_label, canonical_path = label, label_paths[label]
            refs.append(
                _Ref(
                    label,
                    canonical_label,
                    canonical_path,
                    _physical_identity(canonical_path),
                    os.path.abspath(path),
                )
            )
            raw_spellings.append(f"{label}->{path}")
            continue
        raw = _as_text(spec)
        canonical_label, canonical_path = resolve_spelling(raw)
        refs.append(
            _Ref(
                raw,
                canonical_label,
                canonical_path,
                _physical_identity(canonical_path),
                _source_path_for(raw, label_paths),
            )
        )
        raw_spellings.append(raw)

    # Union groups by canonical path first, then by physical device/inode.
    parent: list[int] = list(range(len(refs)))

    def find(index: int) -> int:
        root = index
        while parent[root] != root:
            root = parent[root]
        while parent[index] != index:
            parent[index], index = root, parent[index]
        return root

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    path_group: dict[str, int] = {}
    identity_group: dict[tuple[str, Any, ...], int] = {}
    for index, ref in enumerate(refs):
        path_root = path_group.get(ref.path)
        if path_root is None:
            path_group[ref.path] = index
        else:
            union(index, path_root)
        if ref.physical[0] == "ino":
            identity_root = identity_group.get(ref.physical)
            if identity_root is None:
                identity_group[ref.physical] = index
            else:
                union(index, identity_root)

    groups: dict[int, list[int]] = {}
    for index in range(len(refs)):
        groups.setdefault(find(index), []).append(index)

    # Verify every approved alias really points at the same physical lock.
    for alias, target in alias_edges.items():
        # Resolve the alias spelling's own location without following its edge:
        # the manifest entry is only trustworthy if that path is the same inode
        # as the canonical target.
        if alias in label_paths:
            alias_path = label_paths[alias]
        else:
            alias_path = os.path.abspath(alias)
        _, target_path = resolve_spelling(target)
        alias_identity = _physical_identity(alias_path) if os.path.exists(alias_path) else None
        target_identity = _physical_identity(target_path) if os.path.exists(target_path) else None
        if (
            alias_identity is not None
            and target_identity is not None
            and alias_identity[0] == "ino"
            and target_identity[0] == "ino"
            and alias_identity != target_identity
        ):
            msg = (
                f"approved alias {alias!r} ({alias_path}) resolves to physical lock "
                f"{alias_identity[1:]} but its canonical target {target!r} ({target_path}) "
                f"is {target_identity[1:]}; the alias list must name the same physical lock"
            )
            raise BatchAliasError(msg)

    resources: list[BatchResource] = []
    for members in groups.values():
        member_refs = [refs[index] for index in members]
        paths = tuple(dict.fromkeys(ref.path for ref in member_refs))
        identities = tuple(ref.physical for ref in member_refs if ref.physical[0] == "ino")
        identity = identities[0] if identities else member_refs[0].physical
        labels = [ref.label for ref in member_refs]
        spellings = tuple(
            dict.fromkeys(
                [
                    *(ref.raw for ref in member_refs),
                    *labels,
                    *paths,
                    *(ref.source_path for ref in member_refs),
                ]
            )
        )

        ranked_label = next((label for label in labels if _rank_for(rank_map, label) != _UNRANKED), None)
        canonical_label = ranked_label or labels[0]
        rank = _rank_for(rank_map, canonical_label, *labels, *paths)
        resources.append(
            BatchResource(
                label=canonical_label,
                primary_path=paths[0],
                spellings=spellings,
                identity=identity,
                rank=rank,
            )
        )

    resources.sort(key=lambda resource: resource.sort_key)

    ranked_labels = [resource.label for resource in resources if resource.rank != _UNRANKED]
    if order is not None and isinstance(order, Sequence) and not isinstance(order, (str, bytes)):
        missing = [label for label in order if _rank_for(rank_map, _as_text(label)) == _UNRANKED]
        if missing:
            msg = f"order entries {missing!r} do not match any resolved batch resource"
            raise BatchOrderError(msg)
    if ranked_labels and len(ranked_labels) != len(resources) and order is not None:
        # Partial tables are allowed (remaining resources sort after), but a
        # sequence order that names resources absent from the batch is caught above.
        pass
    return tuple(resources)


class _SharedLockCache:
    """Process-wide reuse of one ordinary lock instance per physical resource.

    Overlapping batches in the same process share the reentrant ``FileLock`` so
    an inner batch can claim an already-held resource as a nesting level instead
    of opening a competing descriptor.  The cache is reset in a forked child so
    the child builds fresh locks rather than reusing inherited objects.
    """

    def __init__(self) -> None:
        self._locks: dict[tuple[str, Any, ...] | str, BaseFileLock] = {}
        self._guard = threading.RLock()
        register_fork_object(self)

    def get(
        self,
        resource: BatchResource,
        *,
        poll_interval: float,
        lock_kwargs: Mapping[str, Any],
        lock_factory: Callable[..., BaseFileLock],
    ) -> BaseFileLock:
        key: tuple[str, Any, ...] | str = resource.identity if resource.identity[0] == "ino" else resource.primary_path
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                options = {"timeout": -1, "poll_interval": poll_interval}
                options.update(dict(lock_kwargs))
                lock = lock_factory(resource.primary_path, **options)
                self._locks[key] = lock
            return lock

    def lock_for_path(self, path: str) -> BaseFileLock | None:
        with self._guard:
            for lock in self._locks.values():
                if lock.lock_file == path:
                    return lock
        return None

    def _reset_after_fork_in_child(self) -> None:
        with self._guard:
            self._locks.clear()


_CACHE: _SharedLockCache | None = None
_CACHE_GUARD = threading.RLock()


def _shared_cache() -> _SharedLockCache:
    global _CACHE
    with _CACHE_GUARD:
        if _CACHE is None:
            _CACHE = _SharedLockCache()
        return _CACHE


def _default_lock_factory(path: str, **options: Any) -> BaseFileLock:
    from filelock import FileLock

    return FileLock(path, **options)


class BatchLock:
    """Acquire a group of ordinary locks in canonical order under one budget.

    Use as a context manager::

        with BatchLock(["A", "B"], aliases={"A-alias": "A"}, order=["A", "B"],
                       resource_paths={"A": a_path, "B": b_path}, timeout=2) as batch:
            ...  # all resources held as one group

    Or drive acquisition explicitly with :meth:`acquire` / :meth:`release`.
    A failed :meth:`acquire` rolls back every level it added; the same instance
    can call :meth:`acquire` again after the contention clears without dropping
    locks held by an outer batch.
    """

    def __init__(
        self,
        resources: Iterable[ResourceSpec],
        *,
        aliases: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        order: Sequence[str] | Mapping[str, int] | None = None,
        resource_paths: Mapping[str, str | os.PathLike[str]] | None = None,
        timeout: float = -1,
        poll_interval: float = 0.05,
        blocking: bool = True,
        name: str | None = None,
        trace: TraceCallback | None = None,
        lock_kwargs: Mapping[str, Any] | None = None,
        lock_factory: Callable[..., BaseFileLock] | None = None,
    ) -> None:
        self.name = name or "batch"
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.blocking = blocking
        self._trace_callback = trace
        self._lock_kwargs = dict(lock_kwargs or {})
        self._lock_factory = lock_factory or _default_lock_factory
        self.resources: tuple[BatchResource, ...] = resolve_batch_resources(
            resources,
            aliases=aliases,
            order=order,
            resource_paths=resource_paths,
        )
        self._claims: list[BatchClaim] = []
        self._state_lock = threading.RLock()
        self._pid = os.getpid()
        self._forked_in_child = False
        self.events: list[dict[str, Any]] = []
        self._event_seq = 0
        register_fork_object(self)
        self._emit(
            {
                "event": "batch_configured",
                "batch": self.name,
                "pid": self._pid,
                "order": [resource.label for resource in self.resources],
                "paths": {resource.label: resource.primary_path for resource in self.resources},
            }
        )

    @property
    def owner_pid(self) -> int:
        """PID of the process that created this batch object."""
        return self._pid

    @property
    def claims(self) -> tuple[BatchClaim, ...]:
        with self._state_lock:
            return tuple(self._claims)

    @property
    def held_labels(self) -> tuple[str, ...]:
        with self._state_lock:
            return tuple(claim.resource.label for claim in self._claims)

    @property
    def is_complete(self) -> bool:
        """Whether every resolved resource currently has one of this batch's claims."""
        with self._state_lock:
            return len(self._claims) == len(self.resources) and len(self.resources) > 0

    def lock_for(self, label: str) -> BaseFileLock | None:
        """Return the shared ordinary lock instance backing a resolved label."""
        for resource in self.resources:
            if resource.label == label:
                return _shared_cache().lock_for_path(resource.primary_path)
        return None

    def status(self) -> tuple[ResourceStatus, ...]:
        """Report per-resource hold state in this process without acquiring."""
        claim_counts: dict[str, int] = {}
        with self._state_lock:
            for claim in self._claims:
                claim_counts[claim.resource.label] = claim_counts.get(claim.resource.label, 0) + 1
        statuses: list[ResourceStatus] = []
        for resource in self.resources:
            lock = _shared_cache().lock_for_path(resource.primary_path)
            held = bool(lock is not None and lock.is_locked)
            counter = int(lock.lock_counter) if lock is not None and held else 0
            statuses.append(
                ResourceStatus(
                    resource=resource,
                    held_in_process=held,
                    lock_counter=counter,
                    claim_count=claim_counts.get(resource.label, 0),
                )
            )
        return tuple(statuses)

    def _emit(self, event: dict[str, Any]) -> None:
        self._event_seq += 1
        event.setdefault("seq", self._event_seq)
        event.setdefault("monotonic", time.perf_counter())
        event.setdefault("wall", time.time())
        event.setdefault("pid", os.getpid())
        self.events.append(event)
        if self._trace_callback is not None:
            self._trace_callback(event)

    def _budget(self, timeout: float | None) -> float:
        resolved = self.timeout if timeout is None else timeout
        return float(resolved)

    def acquire(
        self,
        timeout: float | None = None,
        *,
        blocking: bool | None = None,
        cancel_check: Callable[[], bool] | None = None,
        on_resource: Callable[[BatchResource, BatchClaim, int, int], None] | None = None,
    ) -> BatchLock:
        """Acquire all resources in canonical order under one shared deadline.

        :param timeout: whole-batch budget in seconds; ``None`` uses the
            instance default; a negative value waits indefinitely.
        :param blocking: override the instance blocking default for every lock.
        :param cancel_check: optional predicate polled while any lock waits.
        :param on_resource: progress hook invoked after each resource is taken,
            with ``(resource, claim, index, total)``.  It may fork a read-only
            checker at the exact ``A``-held/``B``-not-yet window.
        :returns: this batch, so it can be used as ``batch = BatchLock(...).acquire()``.
        :raises BatchTimeout: the group could not be fully acquired; claims taken
            before the failure were released in reverse order.
        """
        if self._forked_in_child or self._pid != os.getpid():
            msg = (
                f"BatchLock {self.name!r} was inherited across fork in pid {os.getpid()} "
                f"(created in pid {self._pid}); construct a new BatchLock in the child"
            )
            raise RuntimeError(msg)
        with self._state_lock:
            if self._claims:
                msg = f"BatchLock {self.name!r} already holds {self.held_labels}; call release() before acquire()"
                raise RuntimeError(msg)

        budget = self._budget(timeout)
        blocking_value = self.blocking if blocking is None else blocking
        deadline: float | None = None if budget < 0 else time.perf_counter() + budget
        started = time.perf_counter()
        acquired: list[BatchClaim] = []
        failed_resource: BatchResource | None = None
        self._emit(
            {
                "event": "batch_acquire_start",
                "batch": self.name,
                "budget": budget,
                "blocking": blocking_value,
                "order": [resource.label for resource in self.resources],
            }
        )
        try:
            for index, resource in enumerate(self.resources):
                remaining: float | None
                if deadline is None:
                    remaining = -1.0
                else:
                    remaining = max(deadline - time.perf_counter(), 0.0)
                    if remaining <= 0.0:
                        failed_resource = resource
                        raise BatchTimeout(
                            batch_name=self.name,
                            resource=resource,
                            elapsed=time.perf_counter() - started,
                            budget=budget,
                            acquired=acquired,
                        )
                lock = _shared_cache().get(
                    resource,
                    poll_interval=self.poll_interval,
                    lock_kwargs=self._lock_kwargs,
                    lock_factory=self._lock_factory,
                )
                was_locked = bool(lock.is_locked)
                counter_before = int(lock.lock_counter) if was_locked else 0
                acquire_kwargs: dict[str, Any] = {"poll_interval": self.poll_interval}
                if blocking is not None:
                    acquire_kwargs["blocking"] = blocking_value
                if cancel_check is not None:
                    acquire_kwargs["cancel_check"] = cancel_check
                lock.acquire(timeout=remaining, **acquire_kwargs)
                claim = BatchClaim(
                    resource=resource,
                    lock=lock,
                    pid=os.getpid(),
                    sequence=len(acquired),
                    acquired_at=time.perf_counter(),
                    timeout_used=remaining,
                    already_held=was_locked and counter_before > 0,
                )
                acquired.append(claim)
                with self._state_lock:
                    self._claims.append(claim)
                self._emit(
                    {
                        "event": "resource_acquired",
                        "batch": self.name,
                        "label": resource.label,
                        "path": resource.primary_path,
                        "spellings": list(resource.spellings),
                        "index": index,
                        "total": len(self.resources),
                        "already_held": claim.already_held,
                        "counter_before": counter_before,
                        "counter_after": int(lock.lock_counter),
                        "timeout_used": remaining,
                    }
                )
                if on_resource is not None:
                    on_resource(resource, claim, index, len(self.resources))
            self._emit(
                {
                    "event": "batch_acquired",
                    "batch": self.name,
                    "labels": self.held_labels,
                    "elapsed": time.perf_counter() - started,
                }
            )
            return self
        except BaseException as error:
            if failed_resource is None and isinstance(error, Timeout):
                failed_resource = (
                    self.resources[len(acquired)] if len(acquired) < len(self.resources) else self.resources[-1]
                )
            release_errors = self._release_claims(acquired, phase="rollback")
            with self._state_lock:
                self._claims = []
            self._emit(
                {
                    "event": "batch_acquire_failed",
                    "batch": self.name,
                    "failed_label": failed_resource.label if failed_resource is not None else None,
                    "acquired": [claim.resource.label for claim in acquired],
                    "elapsed": time.perf_counter() - started,
                    "error": type(error).__name__,
                    "release_errors": [repr(item) for item in release_errors],
                }
            )
            if isinstance(error, BatchTimeout):
                raise
            if isinstance(error, Timeout) and failed_resource is not None:
                raise BatchTimeout(
                    batch_name=self.name,
                    resource=failed_resource,
                    elapsed=time.perf_counter() - started,
                    budget=budget,
                    acquired=acquired,
                ) from error
            raise

    def _release_claim(self, claim: BatchClaim, *, phase: str) -> BaseException | None:
        if claim.pid != os.getpid():
            self._emit(
                {
                    "event": "claim_release_skipped_inherited",
                    "batch": self.name,
                    "label": claim.resource.label,
                    "claim_pid": claim.pid,
                    "current_pid": os.getpid(),
                    "phase": phase,
                }
            )
            return None
        try:
            claim.lock.release()
        except BaseException as error:  # noqa: BLE001 - reported to the caller and trace
            self._emit(
                {
                    "event": "resource_release_error",
                    "batch": self.name,
                    "label": claim.resource.label,
                    "error": repr(error),
                    "phase": phase,
                }
            )
            return error
        try:
            counter_after = int(claim.lock.lock_counter)
            physically_released = not claim.lock.is_locked
        except Exception:  # noqa: BLE001 - observation must not mask release success
            counter_after = -1
            physically_released = False
        self._emit(
            {
                "event": "resource_released",
                "batch": self.name,
                "label": claim.resource.label,
                "path": claim.resource.primary_path,
                "counter_after": counter_after,
                "physically_released": physically_released,
                "phase": phase,
            }
        )
        return None

    def _release_claims(self, claims: Sequence[BatchClaim], *, phase: str) -> list[BaseException]:
        errors: list[BaseException] = []
        for claim in reversed(tuple(claims)):
            error = self._release_claim(claim, phase=phase)
            if error is not None:
                errors.append(error)
        return errors

    def release(self) -> None:
        """Release every claim this batch still owns, in reverse acquisition order."""
        with self._state_lock:
            claims = tuple(self._claims)
            self._claims = []
        if not claims:
            return
        errors = self._release_claims(claims, phase="exit")
        self._emit(
            {"event": "batch_released", "batch": self.name, "labels": [claim.resource.label for claim in claims]}
        )
        if errors:
            raise errors[0]

    def _reset_after_fork_in_child(self) -> None:
        # The child inherits the object image but must not own the parent's claims.
        with self._state_lock:
            self._claims = []
            self._forked_in_child = True

    def __enter__(self) -> BatchLock:
        return self.acquire()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()

    def __repr__(self) -> str:
        labels = [resource.label for resource in self.resources]
        state = "held" if self.is_complete else f"partial:{self.held_labels}" if self.held_labels else "free"
        return f"BatchLock(name={self.name!r}, resources={labels!r}, state={state!r})"


#: Descriptive alias matching the library's ``FileLock`` naming.
BatchFileLock = BatchLock


def batch_lock(
    resources: Iterable[ResourceSpec],
    *,
    aliases: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    order: Sequence[str] | Mapping[str, int] | None = None,
    resource_paths: Mapping[str, str | os.PathLike[str]] | None = None,
    timeout: float = -1,
    poll_interval: float = 0.05,
    blocking: bool = True,
    name: str | None = None,
    trace: TraceCallback | None = None,
    lock_kwargs: Mapping[str, Any] | None = None,
    lock_factory: Callable[..., BaseFileLock] | None = None,
) -> BatchLock:
    """Construct a :class:`BatchLock` (see its docstring for the full contract)."""
    return BatchLock(
        resources,
        aliases=aliases,
        order=order,
        resource_paths=resource_paths,
        timeout=timeout,
        poll_interval=poll_interval,
        blocking=blocking,
        name=name,
        trace=trace,
        lock_kwargs=lock_kwargs,
        lock_factory=lock_factory,
    )
