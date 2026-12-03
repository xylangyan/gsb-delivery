"""Tests for the additive ``filelock.batch`` ordered batch lock layer."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

import filelock
from filelock import BatchAliasError, BatchLock, BatchTimeout, FileLock, batch_lock
from samples.batch_release.processes import fork_json, probe_lock, probe_lock_held, start_lock_holder

ORDER = ["A", "B", "C"]
ALIASES = {"A-alias": "A"}


@pytest.fixture
def lock_layout(tmp_path: Path) -> dict[str, Any]:
    locks = tmp_path / "locks"
    locks.mkdir()
    paths = {
        "A": str(locks / "A.lock"),
        "B": str(locks / "B.lock"),
        "C": str(locks / "C.lock"),
        "A-alias": str(locks / "A-alias.lock"),
    }
    for label in ("A", "B", "C"):
        Path(paths[label]).touch()
    os.symlink(paths["A"], paths["A-alias"])
    return {"root": tmp_path, "locks": locks, "paths": paths, "aliases": dict(ALIASES), "order": list(ORDER)}


def _kwargs(layout: dict[str, Any]) -> dict[str, Any]:
    return {"aliases": layout["aliases"], "order": layout["order"], "resource_paths": layout["paths"]}


def test_public_api_exports_batch_names() -> None:
    for name in (
        "BatchLock",
        "BatchFileLock",
        "BatchTimeout",
        "BatchResource",
        "BatchAliasError",
        "BatchOrderError",
        "batch_lock",
        "batch",
    ):
        assert hasattr(filelock, name), name
    from filelock.batch import BatchLock as DirectBatchLock

    assert filelock.BatchLock is DirectBatchLock
    assert issubclass(BatchTimeout, filelock.Timeout)
    assert batch_lock is filelock.batch_lock


def test_resolution_canonical_order_dedup_and_swaps(lock_layout: dict[str, Any]) -> None:
    reversed_request = BatchLock(["C", "B", "A"], name="reversed", **_kwargs(lock_layout))
    assert [resource.label for resource in reversed_request.resources] == ["A", "B", "C"]
    assert [resource.rank for resource in reversed_request.resources] == [0, 1, 2]

    forward_request = BatchLock(["A", "B", "C"], name="forward", **_kwargs(lock_layout))
    assert [resource.label for resource in forward_request.resources] == ["A", "B", "C"]

    repeated_a = BatchLock(["A", "A-alias", "A"], name="repeated-a", **_kwargs(lock_layout))
    assert len(repeated_a.resources) == 1
    only_a = repeated_a.resources[0]
    assert only_a.label == "A"
    assert only_a.primary_path == lock_layout["paths"]["A"]
    assert lock_layout["paths"]["A-alias"] in only_a.spellings

    swapped_alias = BatchLock(["A-alias", "A"], name="swapped-alias", **_kwargs(lock_layout))
    assert len(swapped_alias.resources) == 1


def test_order_mapping_and_default_path_order(lock_layout: dict[str, Any]) -> None:
    rank_map = BatchLock(["A", "B", "C"], order={"A": 2, "B": 1, "C": 0}, resource_paths=lock_layout["paths"])
    assert [resource.label for resource in rank_map.resources] == ["C", "B", "A"]

    default_order = BatchLock(["C", "A", "B"], resource_paths=lock_layout["paths"])
    assert [resource.label for resource in default_order.resources] == ["A", "B", "C"]


def test_approved_alias_pointing_at_a_different_inode_is_rejected(tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    locks.mkdir()
    canonical_a = locks / "A.lock"
    rogue_alias = locks / "A-alias.lock"
    canonical_a.write_text("a")
    rogue_alias.write_text("different-physical-file")
    paths = {"A": str(canonical_a), "A-alias": str(rogue_alias)}
    with pytest.raises(BatchAliasError, match="same physical lock"):
        BatchLock(["A-alias", "A"], aliases={"A-alias": "A"}, order=["A"], resource_paths=paths)


def test_acquire_and_release_trace_order(lock_layout: dict[str, Any]) -> None:
    events: list[dict[str, Any]] = []
    batch = BatchLock(["C", "A", "B"], name="trace", poll_interval=0.01, trace=events.append, **_kwargs(lock_layout))
    with batch as held:
        assert held is batch
        assert batch.is_complete
        assert batch.held_labels == ("A", "B", "C")
        assert all(status.held_in_process for status in batch.status())
    acquire_order = [event["label"] for event in events if event["event"] == "resource_acquired"]
    release_order = [
        event["label"] for event in events if event["event"] == "resource_released" and event.get("physically_released")
    ]
    assert acquire_order == ["A", "B", "C"]
    assert release_order == ["C", "B", "A"]
    assert not probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["B"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)


def test_timeout_rolls_back_only_acquired_resources(lock_layout: dict[str, Any]) -> None:
    holder = start_lock_holder(lock_layout["paths"]["C"], label="C-holder")
    assert holder.ready.get("ready") is True
    batch = BatchLock(["A", "B", "C"], name="budget", timeout=0.5, poll_interval=0.02, **_kwargs(lock_layout))
    started = time.perf_counter()
    with pytest.raises(BatchTimeout) as exc_info:
        batch.acquire()
    elapsed = time.perf_counter() - started
    assert exc_info.value.resource_label == "C"
    assert exc_info.value.acquired == ("A", "B")
    assert 0.4 <= elapsed <= 1.6
    assert batch.held_labels == ()
    assert not batch.is_complete
    assert not probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["B"], timeout=0.15)
    assert probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)
    done = holder.release()
    assert done.get("released") is True
    assert not probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)


class _StubLock:
    """Minimal ordinary-lock stand-in recording the timeout each level receives."""

    def __init__(self, path: str, **options: Any) -> None:
        self.lock_file = path
        self.timeout_args: list[float | None] = []
        self._locked = False
        self.lock_counter = 0

    @property
    def is_locked(self) -> bool:
        return self._locked

    def acquire(self, timeout: float | None = None, **kwargs: Any) -> None:
        self.timeout_args.append(timeout)
        if self.lock_file.endswith("B.lock"):
            raise filelock.Timeout(self.lock_file)
        time.sleep(0.2)
        self._locked = True
        self.lock_counter = 1

    def release(self) -> None:
        self._locked = False
        self.lock_counter = 0


def test_whole_batch_deadline_is_propagated_as_remaining(tmp_path: Path) -> None:
    paths = {"A": str(tmp_path / "A.lock"), "B": str(tmp_path / "B.lock")}
    stub_factory_calls: list[_StubLock] = []

    def factory(path: str, **options: Any) -> _StubLock:
        stub = _StubLock(path, **options)
        stub_factory_calls.append(stub)
        return stub

    batch = BatchLock(
        ["A", "B"],
        order=["A", "B"],
        resource_paths=paths,
        timeout=0.5,
        poll_interval=0.01,
        lock_factory=factory,
        name="deadline",
    )
    with pytest.raises(BatchTimeout) as exc_info:
        batch.acquire()
    assert exc_info.value.resource_label == "B"
    assert exc_info.value.acquired == ("A",)
    locks_by_label = {Path(stub.lock_file).stem: stub for stub in stub_factory_calls}
    timeout_for_a = locks_by_label["A"].timeout_args[-1]
    timeout_for_b = locks_by_label["B"].timeout_args[-1]
    assert timeout_for_a == pytest.approx(0.5, abs=0.05)
    # B receives only the budget left after A's 0.2s wait, not a fresh 0.5.
    assert timeout_for_b is not None and timeout_for_b < 0.38
    assert timeout_for_b == pytest.approx(0.3, abs=0.08)
    # The A claim was rolled back through the same shared lock's release.
    assert locks_by_label["A"].lock_counter == 0


def test_overlapping_batches_share_outer_and_retry_without_dropping_it(lock_layout: dict[str, Any]) -> None:
    holder_c = start_lock_holder(lock_layout["paths"]["C"], label="C-holder")
    assert holder_c.ready.get("ready") is True

    outer = BatchLock(["A", "B"], name="outer", timeout=5, poll_interval=0.02, **_kwargs(lock_layout))
    outer.acquire()
    assert outer.held_labels == ("A", "B")
    assert outer.lock_for("A").lock_counter == 1
    assert outer.lock_for("B").lock_counter == 1

    inner = BatchLock(["A-alias", "C"], name="inner", timeout=0.5, poll_interval=0.02, **_kwargs(lock_layout))
    with pytest.raises(BatchTimeout) as exc_info:
        inner.acquire()
    assert exc_info.value.resource_label == "C"
    assert exc_info.value.acquired == ("A",)
    assert inner.held_labels == ()
    # The failed inner attempt dropped only its nested A level.
    assert outer.lock_for("A").lock_counter == 1
    assert outer.lock_for("B").lock_counter == 1
    assert probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    assert probe_lock_held(lock_layout["paths"]["B"], timeout=0.15)
    assert probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)

    assert holder_c.release().get("released") is True
    assert not probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)

    inner.acquire(timeout=1.0)
    assert inner.held_labels == ("A", "C")
    assert inner.lock_for("A").lock_counter == 2
    assert inner.lock_for("C").lock_counter == 1
    assert outer.lock_for("B").lock_counter == 1

    inner.release()
    assert inner.held_labels == ()
    # Inner's A release removed its nesting level; outer still owns A and B.
    assert outer.lock_for("A").lock_counter == 1
    assert outer.lock_for("B").lock_counter == 1
    outer.release()
    assert not probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["B"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["C"], timeout=0.15)


def test_fork_child_does_not_inherit_or_release_parent_batch(lock_layout: dict[str, Any]) -> None:
    batch = BatchLock(["A"], name="fork-parent", timeout=5, poll_interval=0.02, **_kwargs(lock_layout))
    batch.acquire()
    shared_a = batch.lock_for("A")
    parent_pid = os.getpid()
    probe_path = lock_layout["root"] / "child-own.lock"

    def child_check() -> dict[str, Any]:
        info = {
            "child_pid": os.getpid(),
            "owner_pid": batch.owner_pid,
            "held": list(batch.held_labels),
            "fork_reset": batch._forked_in_child,
            "inherited_creator_pid": getattr(shared_a, "_creator_pid", None),
            "inherited_locked": bool(shared_a is not None and shared_a.is_locked),
        }
        batch.release()  # must be a safe no-op in the child
        own = FileLock(probe_path, timeout=1.0, poll_interval=0.02)
        own.acquire()
        own.release()
        info["independent_probe"] = "ok"
        info["a_contended"] = probe_lock(lock_layout["paths"]["A"], timeout=0.2).get("held")
        return info

    _, payload = fork_json(child_check)
    assert payload.get("ok") is True, payload
    child = payload["result"]
    assert child["child_pid"] != parent_pid
    assert child["owner_pid"] == parent_pid
    assert child["held"] == []
    assert child["fork_reset"] is True
    assert child["inherited_creator_pid"] == -1
    assert child["inherited_locked"] is False
    assert child["independent_probe"] == "ok"
    assert child["a_contended"] is True

    # The parent's A lock survived the child's exit.
    assert batch.is_complete
    assert probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    batch.release()
    assert not probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)


def test_plain_filelock_single_location_usage_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "single.lock"
    lock = FileLock(path, timeout=1, poll_interval=0.01)
    with lock as entered:
        assert entered is lock
        assert lock.is_locked
        lock.acquire()
        assert lock.lock_counter == 2
        lock.release()
        assert lock.lock_counter == 1
    assert not lock.is_locked

    holder = start_lock_holder(path, label="plain-holder")
    assert holder.ready.get("ready") is True
    contender = FileLock(path, timeout=0.2, poll_interval=0.01)
    with pytest.raises(filelock.Timeout):
        contender.acquire()
    assert holder.release().get("released") is True
    assert not probe_lock_held(path, timeout=0.15)


def test_batch_lock_context_manager_and_factory_equivalence(lock_layout: dict[str, Any]) -> None:
    with batch_lock(["A", "B"], **_kwargs(lock_layout), timeout=2, name="factory") as batch:
        assert isinstance(batch, BatchLock)
        assert batch.held_labels == ("A", "B")
    assert not probe_lock_held(lock_layout["paths"]["A"], timeout=0.15)
    assert not probe_lock_held(lock_layout["paths"]["B"], timeout=0.15)
