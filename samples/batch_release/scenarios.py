"""Deterministic local acceptance scenarios for the batch lock sample.

The three scenarios mirror the release-tool story in the task brief:

1. ``scenario-1`` — real locks A and B plus one approved A alias; a fork child
   reads only the previous version and must not adopt the inherited A; a
   cooperating publisher requesting ``B, A`` in reverse order times out as a
   batch; a timed comparison releases only what the contender got while the
   process still modifying B keeps holding it; parameter-order swaps and
   repeated A mentions resolve to the same resource.
2. ``scenario-2`` — two overlapping batches in one process over ``A<B<C``; the
   outer read view holds A,B and the inner batch adds the approved A alias plus
   C; a reverse ``B,C`` publisher and a C holder contend; the C request ends on
   the shared budget while A,B survive; the same batch retries C after release
   without any physical release of the outer window; a later fork child does an
   independent hold/release; the pointer advances once atomically and the exact
   work order cannot advance twice on retry.
3. ``scenario-3`` — lock, read-check and correction failures leave the original
   pointer; two successful work orders each advance exactly once and retry
   idempotently.

``run_all`` is both the standalone demo (``python -m samples.batch_release``)
and the pytest acceptance target.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import BatchLock, BatchTimeout, FileLock

from .processes import fork_json, probe_lock, probe_lock_held, start_lock_holder
from .workspace import (
    ORDER_A_B_C,
    CorrectionRejected,
    JsonlTrace,
    ReadValidationError,
    ReleaseWorkspace,
)

WORK_ORDER = "WO-59960-PERSONAL-59960"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class ScenarioReport:
    key: str
    title: str
    root: Path
    checks: list[Check] = field(default_factory=list)
    acquire_order: list[str] = field(default_factory=list)
    physical_release_order: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name=name, ok=bool(ok), detail=detail))
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def failure_text(self) -> str:
        return "\n".join(f"    [FAIL] {check.name}: {check.detail}" for check in self.checks if not check.ok)


@dataclass
class AcceptanceReport:
    base: Path
    scenarios: list[ScenarioReport]

    @property
    def ok(self) -> bool:
        return all(scenario.ok for scenario in self.scenarios)

    def failure_text(self) -> str:
        return "\n".join(
            f"{scenario.key} ({scenario.title})\n{scenario.failure_text()}"
            for scenario in self.scenarios
            if not scenario.ok
        )


def _batch_kwargs(ws: ReleaseWorkspace) -> dict[str, Any]:
    return {"aliases": ws.aliases, "order": list(ORDER_A_B_C), "resource_paths": ws.resource_paths}


def run_scenario_1(base: Path | str) -> ScenarioReport:
    """A/B/alias basics, fork read-only check, reverse B,A contender, timeout comparison."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    root = base / "scenario-1-basic-ab-alias"
    ws = ReleaseWorkspace(root)
    ws.seed_version(1)
    report = ScenarioReport(
        "S1",
        "A/B real locks + A alias + fork read-only check + reverse B,A + timeout comparison",
        root,
    )
    parent_pid = os.getpid()
    path_a = ws.lock_path("A")
    path_b = ws.lock_path("B")
    path_alias = ws.lock_path("A-alias")

    report.check(
        "A alias is a symlink whose real path is A",
        path_alias.is_symlink() and os.path.realpath(path_alias) == os.path.realpath(path_a),
        f"alias_real={os.path.realpath(path_alias)} a_real={os.path.realpath(path_a)}",
    )
    report.check(
        "A alias shares device/inode with the real A lock",
        os.stat(path_alias).st_dev == os.stat(path_a).st_dev and os.stat(path_alias).st_ino == os.stat(path_a).st_ino,
    )
    manifest = json.loads(ws.alias_manifest_path.read_text(encoding="utf-8"))
    manifest_aliases = manifest.get("aliases", manifest)
    report.check("approved alias inventory lists A-alias -> A", manifest_aliases.get("A-alias") == "A", str(manifest))

    swapped_ba = BatchLock(["B", "A"], name="s1-resolve-BA", **_batch_kwargs(ws))
    normal_ab = BatchLock(["A", "B"], name="s1-resolve-AB", **_batch_kwargs(ws))
    report.check("call-site order [B,A] canonicalizes to A<B", [r.label for r in swapped_ba.resources] == ["A", "B"])
    report.check(
        "call-site order [A,B] yields the same canonical order", [r.label for r in normal_ab.resources] == ["A", "B"]
    )

    duplicate_a = BatchLock(["A", "A-alias", "A"], name="s1-dup-A", **_batch_kwargs(ws))
    report.check(
        "A mentioned twice plus its alias is still one resource",
        len(duplicate_a.resources) == 1 and duplicate_a.resources[0].label == "A",
        f"count={len(duplicate_a.resources)} labels={[r.label for r in duplicate_a.resources]}",
    )
    swapped_dup = BatchLock(["A-alias", "A"], name="s1-dup-swap", **_batch_kwargs(ws))
    report.check("swapped alias/A mentions still collapse to one resource", len(swapped_dup.resources) == 1)
    report.check(
        "merged resource locks the canonical A path",
        duplicate_a.resources[0].primary_path == str(path_a),
        duplicate_a.resources[0].primary_path,
    )

    trace_path = ws.events_dir / "s1-parent-trace.jsonl"
    recorder = JsonlTrace(trace_path)
    parent_batch = BatchLock(
        ["A", "B"], name="s1-parent-AB", timeout=5, poll_interval=0.02, trace=recorder, **_batch_kwargs(ws)
    )
    hook_state: dict[str, Any] = {}

    def readonly_child() -> dict[str, Any]:
        view = ws.read_current()
        # Captured in the parent before fork: in the child this is the inherited
        # object copy, which filelock's fork hook has already reset.  The batch
        # cache itself was cleared in the child, so look at this reference.
        shared_a = hook_state.get("shared_a_lock")
        info = {
            "child_pid": os.getpid(),
            "pointer_version": view.pointer["version"],
            "index_version": view.index["version"],
            "detail_version": view.detail["version"],
            "inherited_batch_owner_pid": parent_batch.owner_pid,
            "inherited_batch_held": list(parent_batch.held_labels),
            "inherited_batch_fork_reset": parent_batch._forked_in_child,
            "inherited_a_creator_pid": getattr(shared_a, "_creator_pid", None),
            "inherited_a_is_locked": bool(shared_a is not None and shared_a.is_locked),
        }
        parent_batch.release()
        info["inherited_release_returned"] = True
        return info

    def reverse_ba_child() -> dict[str, Any]:
        child_ws = ReleaseWorkspace(root)
        events: list[dict[str, Any]] = []
        batch = BatchLock(
            ["B", "A"],
            name="s1-reverse-publisher-BA",
            timeout=0.6,
            poll_interval=0.02,
            trace=lambda event: events.append(event),
            **_batch_kwargs(child_ws),
        )
        result: dict[str, Any] = {"requested": ["B", "A"], "child_pid": os.getpid()}
        try:
            batch.acquire()
            result.update(outcome="acquired", held=list(batch.held_labels))
            batch.release()
        except BatchTimeout as exc:
            result.update(
                outcome="timeout",
                failed_label=exc.resource_label,
                acquired=list(exc.acquired),
                elapsed=round(exc.elapsed, 3),
                budget=exc.budget,
            )
        except Exception as exc:  # noqa: BLE001 - reported through the pipe
            result.update(outcome="error", error=f"{type(exc).__name__}: {exc}")
        result["acquire_order"] = [event["label"] for event in events if event["event"] == "resource_acquired"]
        result["release_order"] = [event["label"] for event in events if event["event"] == "resource_released"]
        return result

    def on_resource(resource: Any, claim: Any, index: int, total: int) -> None:
        if resource.label != "A" or hook_state:
            return
        hook_state["parent_held_at_fork"] = list(parent_batch.held_labels)
        hook_state["shared_a_lock"] = parent_batch.lock_for("A")
        _, readonly_payload = fork_json(readonly_child)
        hook_state["readonly"] = readonly_payload
        _, reverse_payload = fork_json(reverse_ba_child)
        hook_state["reverse"] = reverse_payload
        hook_state["a_held_after_children"] = probe_lock_held(path_a, timeout=0.2)

    parent_batch.acquire(on_resource=on_resource)

    readonly_payload = hook_state.get("readonly", {})
    readonly = readonly_payload.get("result", {})
    report.check(
        "forked read-only child completed without error",
        readonly_payload.get("ok") is True,
        str(readonly_payload.get("error", "")),
    )
    report.check(
        "child read only the previous v1 from the original release pointer",
        readonly.get("pointer_version") == 1
        and readonly.get("index_version") == 1
        and readonly.get("detail_version") == 1,
        str({key: readonly.get(key) for key in ("pointer_version", "index_version", "detail_version")}),
    )
    report.check(
        "child treats the inherited batch as foreign (different pid, no claims)",
        readonly.get("inherited_batch_owner_pid") == parent_pid
        and readonly.get("child_pid") != parent_pid
        and readonly.get("inherited_batch_held") == []
        and readonly.get("inherited_batch_fork_reset") is True,
        str(readonly),
    )
    report.check(
        "inherited A lock was reset across fork (creator pid -1, not locked)",
        readonly.get("inherited_a_creator_pid") == -1 and readonly.get("inherited_a_is_locked") is False,
        str(readonly),
    )
    report.check(
        "child releasing the inherited batch object is a safe no-op", readonly.get("inherited_release_returned") is True
    )
    report.check("parent still holds A after the fork child exited", hook_state.get("a_held_after_children") is True)
    report.check(
        "parent batch had only A when the contender acted (group handoff incomplete)",
        hook_state.get("parent_held_at_fork") == ["A"],
        str(hook_state.get("parent_held_at_fork")),
    )

    reverse_payload = hook_state.get("reverse", {})
    reverse = reverse_payload.get("result", {})
    report.check("reverse B,A publisher times out as a batch", reverse.get("outcome") == "timeout", str(reverse))
    report.check(
        "reverse roster was canonicalized to A first and failed on A with nothing held",
        reverse.get("failed_label") == "A" and reverse.get("acquired") == [] and reverse.get("acquire_order") == [],
        str(reverse),
    )
    report.check(
        "reverse publisher actually waited under its 0.6s whole-batch budget",
        isinstance(reverse.get("elapsed"), (int, float)) and 0.4 <= reverse["elapsed"] <= 1.6,
        str(reverse.get("elapsed")),
    )

    report.check(
        "parent batch completes the group in canonical A,B order",
        parent_batch.is_complete and parent_batch.held_labels == ("A", "B"),
        str(parent_batch.held_labels),
    )
    report.check("A and B are still externally held by the parent", probe_lock_held(path_a) and probe_lock_held(path_b))
    parent_batch.release()

    parent_events = JsonlTrace.read(trace_path)
    acquire_order = [event["label"] for event in parent_events if event["event"] == "resource_acquired"]
    physical_release = [
        event["label"]
        for event in parent_events
        if event["event"] == "resource_released" and event.get("physically_released")
    ]
    report.acquire_order = acquire_order
    report.physical_release_order = physical_release
    report.check("parent acquire trace order is [A, B]", acquire_order == ["A", "B"], str(acquire_order))
    report.check(
        "parent physical release order is reverse [B, A]", physical_release == ["B", "A"], str(physical_release)
    )
    report.check(
        "both A and B are free after the parent batch releases",
        not probe_lock_held(path_a) and not probe_lock_held(path_b),
    )

    # Timed comparison: a contender that gets A but cannot get B must release A,
    # while a separate process still modifying B keeps holding B.
    ws_timeout = ReleaseWorkspace(base / "scenario-1b-timeout-comparison")
    ws_timeout.seed_version(1)
    timeout_a = ws_timeout.lock_path("A")
    timeout_b = ws_timeout.lock_path("B")
    marker = ws_timeout.events_dir / "B-modified.marker"
    holder = start_lock_holder(
        timeout_b, label="B-modifier", modify_marker=marker, modify_text="still-writing-detail-B"
    )
    report.check(
        "B-modifier process became ready while holding B", holder.ready.get("ready") is True, str(holder.ready)
    )
    time.sleep(0.05)

    contender_trace = JsonlTrace(ws_timeout.events_dir / "s1-timeout-contender.jsonl")
    contender = BatchLock(
        ["A", "B"],
        name="s1-timeout-contender",
        timeout=0.6,
        poll_interval=0.02,
        trace=contender_trace,
        **_batch_kwargs(ws_timeout),
    )
    started = time.perf_counter()
    failure: BatchTimeout | None = None
    try:
        contender.acquire()
    except BatchTimeout as exc:
        failure = exc
    contender_elapsed = time.perf_counter() - started

    report.check(
        "timed contender fails on held B after acquiring A",
        failure is not None and failure.resource_label == "B" and failure.acquired == ("A",),
        repr(failure),
    )
    report.check(
        "contender wait stayed within the single batch timeout",
        0.45 <= contender_elapsed <= 1.6,
        f"elapsed={contender_elapsed:.3f}s",
    )
    report.check(
        "failed contender has no outstanding claims", contender.held_labels == () and not contender.is_complete
    )
    released_labels = [event["label"] for event in contender.events if event["event"] == "resource_released"]
    report.check(
        "contender released only the lock it actually got (A)",
        released_labels == ["A"],
        str(released_labels),
    )
    report.check(
        "contender's A release was physical (its cache level reached zero)",
        any(
            event["event"] == "resource_released" and event["label"] == "A" and event.get("physically_released")
            for event in contender.events
        ),
    )
    report.check("A is free again after the contender rolled back", probe_lock_held(timeout_a, timeout=0.2) is False)
    report.check("B is still held by the process modifying it", probe_lock_held(timeout_b, timeout=0.2) is True)
    report.check(
        "B modifier left its modification marker while holding the lock",
        marker.exists() and "still-writing-detail-B" in marker.read_text(encoding="utf-8"),
        str(marker),
    )
    done = holder.release()
    report.check("B modifier released its lock and exited", done.get("released") is True, str(done))
    report.check("B is free after the modifier exits", probe_lock_held(timeout_b) is False)
    return report


def run_scenario_2(base: Path | str) -> ScenarioReport:
    """Overlapping A,B outer batch + A-alias/C inner batch; budget retry; publish; fork child; WO idempotency."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    root = base / "scenario-2-overlap-abc-publish"
    ws = ReleaseWorkspace(root)
    ws.seed_version(1)
    report = ScenarioReport(
        "S2",
        "Overlapping batches A<B<C, approved A alias, C budget+retry, fork independent check, atomic pointer, WO retry",
        root,
    )
    path_a = ws.lock_path("A")
    path_b = ws.lock_path("B")
    path_c = ws.lock_path("C")
    shared_trace = JsonlTrace(ws.events_dir / "s2-shared-trace.jsonl")

    c_holder = start_lock_holder(path_c, label="C-holder")
    report.check("external C holder is ready", c_holder.ready.get("ready") is True, str(c_holder.ready))

    outer = BatchLock(
        ["A", "B"], name="s2-outer-AB-readview", timeout=5, poll_interval=0.02, trace=shared_trace, **_batch_kwargs(ws)
    )
    outer.acquire()
    report.check(
        "outer read view holds the A,B group",
        outer.is_complete and outer.held_labels == ("A", "B"),
        str(outer.held_labels),
    )
    report.check(
        "outer shared lock counters are A=1 B=1",
        outer.lock_for("A") is not None
        and outer.lock_for("A").lock_counter == 1
        and outer.lock_for("B") is not None
        and outer.lock_for("B").lock_counter == 1,
    )

    def reverse_bc_child() -> dict[str, Any]:
        child_ws = ReleaseWorkspace(root)
        events: list[dict[str, Any]] = []
        batch = BatchLock(
            ["C", "B"],
            name="s2-reverse-publisher-BC",
            timeout=0.5,
            poll_interval=0.02,
            trace=lambda event: events.append(event),
            **_batch_kwargs(child_ws),
        )
        result: dict[str, Any] = {"requested": ["C", "B"], "child_pid": os.getpid()}
        try:
            batch.acquire()
            result.update(outcome="acquired", held=list(batch.held_labels))
            batch.release()
        except BatchTimeout as exc:
            result.update(
                outcome="timeout",
                failed_label=exc.resource_label,
                acquired=list(exc.acquired),
                elapsed=round(exc.elapsed, 3),
            )
        except Exception as exc:  # noqa: BLE001
            result.update(outcome="error", error=f"{type(exc).__name__}: {exc}")
        result["acquire_order"] = [event["label"] for event in events if event["event"] == "resource_acquired"]
        return result

    _, reverse_payload = fork_json(reverse_bc_child)
    reverse_bc = reverse_payload.get("result", {})
    report.check(
        "reverse [C,B] publisher canonicalizes to [B,C] and times out on outer-held B",
        reverse_bc.get("outcome") == "timeout"
        and reverse_bc.get("failed_label") == "B"
        and reverse_bc.get("acquired") == []
        and reverse_bc.get("acquire_order") == [],
        str(reverse_bc),
    )
    report.check(
        "reverse BC publisher respects its 0.5s budget",
        isinstance(reverse_bc.get("elapsed"), (int, float)) and 0.35 <= reverse_bc["elapsed"] <= 1.5,
        str(reverse_bc.get("elapsed")),
    )

    inner = BatchLock(
        ["A-alias", "C"],
        name="s2-inner-aliasA-addC",
        timeout=0.8,
        poll_interval=0.02,
        trace=shared_trace,
        **_batch_kwargs(ws),
    )
    started = time.perf_counter()
    inner_failure: BatchTimeout | None = None
    try:
        inner.acquire()
    except BatchTimeout as exc:
        inner_failure = exc
    inner_elapsed = time.perf_counter() - started

    report.check(
        "inner request for C fails on budget while C is externally held",
        inner_failure is not None and inner_failure.resource_label == "C" and inner_failure.acquired == ("A",),
        repr(inner_failure),
    )
    report.check(
        "inner blocking wait honors the whole-batch 0.8s budget",
        0.65 <= inner_elapsed <= 1.8,
        f"elapsed={inner_elapsed:.3f}s",
    )
    report.check("failed inner batch leaves no claims of its own", inner.held_labels == ())
    report.check(
        "outer A,B survive with their original nesting levels",
        outer.lock_for("A").lock_counter == 1 and outer.lock_for("B").lock_counter == 1,
        f"A={outer.lock_for('A').lock_counter} B={outer.lock_for('B').lock_counter}",
    )
    inner_a_releases = [
        event for event in inner.events if event["event"] == "resource_released" and event["label"] == "A"
    ]
    report.check(
        "inner rollback releases only its nested A level (not the physical A lock)",
        bool(inner_a_releases)
        and inner_a_releases[-1].get("physically_released") is False
        and inner_a_releases[-1].get("counter_after") == 1,
        str(inner_a_releases),
    )
    report.check(
        "inner never releases C (it never acquired a C level)",
        not [event for event in inner.events if event["event"] == "resource_released" and event["label"] == "C"],
    )
    report.check(
        "external hold state during failure: A,B by outer parent; C by holder",
        probe_lock_held(path_a) and probe_lock_held(path_b) and probe_lock_held(path_c),
    )

    c_done = c_holder.release()
    report.check("external C holder released cleanly", c_done.get("released") is True, str(c_done))
    report.check("C is free after the holder releases", probe_lock_held(path_c) is False)

    inner.acquire(timeout=1.0)
    report.check(
        "the same inner batch acquires A(alias)+C after C frees",
        inner.is_complete and inner.held_labels == ("A", "C"),
        str(inner.held_labels),
    )
    report.check(
        "retry nesting counters: A=2 (outer+inner), C=1, B=1 (outer)",
        inner.lock_for("A").lock_counter == 2
        and inner.lock_for("C").lock_counter == 1
        and outer.lock_for("B").lock_counter == 1,
        "A={a} C={c} B={b}".format(
            a=inner.lock_for("A").lock_counter,
            c=inner.lock_for("C").lock_counter,
            b=outer.lock_for("B").lock_counter,
        ),
    )
    report.check(
        "outer batch never released anything across the failed-then-retried C window",
        not [event for event in outer.events if event["event"] == "resource_released"],
    )

    inode_before = ws.pointer_inode()
    commit_result = ws.commit_locked(WORK_ORDER, 2)
    report.check(
        "full-group commit advances the pointer exactly once for the work order",
        commit_result.committed and commit_result.version == 2 and commit_result.pointer_replacements == 1,
        str(commit_result),
    )
    pointer = ws.read_pointer()
    report.check(
        "release pointer names v2 and the exact work order",
        pointer["version"] == 2 and pointer["work_order"] == WORK_ORDER,
        str(pointer),
    )
    report.check(
        "pointer replacement created a new inode (atomic replace)",
        ws.pointer_inode() != inode_before and ws.pointer_inode() is not None,
    )
    replacements = ws.pointer_replacements()
    report.check(
        "pointer-replaces log contains exactly the one v2 record",
        len(replacements) == 1 and replacements[0]["work_order"] == WORK_ORDER and replacements[0]["version"] == 2,
        str(replacements),
    )
    index_v2, detail_v2 = ws.read_version_files(2)
    report.check(
        "v2 index and detail agree on version and carry the B correction",
        index_v2["version"] == 2
        and detail_v2["version"] == 2
        and any(item.get("corrected") for item in detail_v2["items"]),
        str(detail_v2),
    )

    def acceptance_child() -> dict[str, Any]:
        info: dict[str, Any] = {
            "child_pid": os.getpid(),
            "outer_owner_pid": outer.owner_pid,
            "outer_held_in_child": list(outer.held_labels),
            "inner_held_in_child": list(inner.held_labels),
            "outer_fork_reset": outer._forked_in_child,
        }
        probe_path = ws.lock_path("fork-independent")
        independent = FileLock(probe_path, timeout=1.0, poll_interval=0.02)
        independent.acquire()
        marker = ws.events_dir / "fork-child-independent.marker"
        marker.write_text(f"child-pid={os.getpid()}\nindependent hold+release ok\n", encoding="utf-8")
        independent.release()
        info["independent_probe"] = "ok"
        info["contention"] = {
            label: probe_lock(ws.lock_path(label), timeout=0.2).get("held") for label in ("A", "B", "C")
        }
        view = ws.read_current()
        info["pointer_version"] = view.pointer["version"]
        info["pointer_work_order"] = view.pointer["work_order"]
        _, detail_version2 = ws.read_version_files(2)
        info["detail2_corrected"] = any(item.get("corrected") for item in detail_version2["items"])
        info["marker_exists"] = marker.exists()
        return info

    _, child_payload = fork_json(acceptance_child)
    child_info = child_payload.get("result", {})
    report.check(
        "forked acceptance child ran cleanly", child_payload.get("ok") is True, str(child_payload.get("error", ""))
    )
    report.check(
        "fork child does not inherit the parent batches' claims",
        child_info.get("outer_held_in_child") == []
        and child_info.get("inner_held_in_child") == []
        and child_info.get("outer_fork_reset") is True,
        str(child_info),
    )
    report.check(
        "fork child performs its own independent hold and release",
        child_info.get("independent_probe") == "ok" and child_info.get("marker_exists") is True,
        str(child_info),
    )
    report.check(
        "fork child observes parent A,B,C still held (fork did not release them)",
        child_info.get("contention") == {"A": True, "B": True, "C": True},
        str(child_info.get("contention")),
    )
    report.check(
        "fork child reads the advanced v2 pointer and corrected B detail",
        child_info.get("pointer_version") == 2
        and child_info.get("pointer_work_order") == WORK_ORDER
        and child_info.get("detail2_corrected") is True,
        str({key: child_info.get(key) for key in ("pointer_version", "pointer_work_order", "detail2_corrected")}),
    )

    parent_view = ws.read_current()
    report.check(
        "parent continues to read a consistent v2 index/detail/pointer view",
        parent_view.version == 2 and parent_view.index["version"] == 2 and parent_view.detail["version"] == 2,
    )
    report.check(
        "parent continues verifying B (detail) correction data",
        any(item.get("corrected") and item.get("note") for item in parent_view.detail["items"]),
    )

    same_order_retry = ws.publish(WORK_ORDER, 3, labels=("A", "B"), timeout=1.0)
    report.check(
        "in-process retry with the exact work order is skipped",
        same_order_retry.skipped and not same_order_retry.committed,
        str(same_order_retry),
    )
    report.check("pointer remains at v2 after the same-order retry", ws.read_pointer()["version"] == 2)
    report.check("pointer replacement log still has exactly one record", len(ws.pointer_replacements()) == 1)
    ledger_orders = set(ws.ledger().get("orders", {}))
    report.check(
        "ledger records exactly the one successful work order", ledger_orders == {WORK_ORDER}, str(ledger_orders)
    )

    def retry_child() -> dict[str, Any]:
        child_ws = ReleaseWorkspace(root)
        result = child_ws.publish(WORK_ORDER, 9, labels=("A", "B"), timeout=1.0)
        return {
            "skipped": result.skipped,
            "committed": result.committed,
            "version": result.version,
            "pointer_version": child_ws.read_pointer()["version"],
            "replacements": len(child_ws.pointer_replacements()),
        }

    _, retry_payload = fork_json(retry_child)
    retry_info = retry_payload.get("result", {})
    report.check(
        "cross-process same-work-order retry also no-ops",
        retry_payload.get("ok") is True
        and retry_info.get("skipped") is True
        and retry_info.get("pointer_version") == 2
        and retry_info.get("replacements") == 1,
        str(retry_info),
    )

    inner.release()
    outer.release()
    shared_events = JsonlTrace.read(shared_trace.path)
    physical_releases = [
        (event.get("label"), event.get("batch"), event.get("counter_after"))
        for event in shared_events
        if event["event"] == "resource_released" and event.get("physically_released")
    ]
    report.physical_release_order = [label for label, _, _ in physical_releases]
    report.acquire_order = [event.get("label") for event in shared_events if event["event"] == "resource_acquired"]
    report.check(
        "global physical release order from the temp trace is C then B then A",
        [label for label, _, _ in physical_releases] == ["C", "B", "A"],
        str(physical_releases),
    )
    report.check(
        "all A,B,C locks are free after both overlapping batches release",
        not probe_lock_held(path_a) and not probe_lock_held(path_b) and not probe_lock_held(path_c),
    )
    return report


def run_scenario_3(base: Path | str) -> ScenarioReport:
    """Failure leaves the original pointer; work-order retries never double-advance."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    root = base / "scenario-3-failures-idempotency"
    ws = ReleaseWorkspace(root)
    ws.seed_version(1)
    report = ScenarioReport(
        "S3",
        "Lock/read/correction failures preserve v1; two work orders commit once each; retries idempotent",
        root,
    )
    path_a = ws.lock_path("A")
    path_b = ws.lock_path("B")

    a_holder = start_lock_holder(path_a, label="A-holder")
    lock_trace = ws.jsonl_trace("s3-lock-failure")
    started = time.perf_counter()
    lock_error: BatchTimeout | None = None
    try:
        ws.publish("WO-LOCK-FAIL", 2, labels=("A", "B"), timeout=0.4, poll_interval=0.02, trace=lock_trace)
    except BatchTimeout as exc:
        lock_error = exc
    lock_elapsed = time.perf_counter() - started
    report.check(
        "publish blocked by a held A raises BatchTimeout on A with nothing acquired",
        lock_error is not None and lock_error.resource_label == "A" and lock_error.acquired == (),
        repr(lock_error),
    )
    report.check(
        "lock-failure wait respects the 0.4s budget", 0.3 <= lock_elapsed <= 1.4, f"elapsed={lock_elapsed:.3f}s"
    )
    report.check("pointer still points at original v1 after lock failure", ws.read_pointer()["version"] == 1)
    report.check("failed work order is absent from the ledger", ws.committed_order("WO-LOCK-FAIL") is None)
    report.check("no pointer replacement was recorded", ws.pointer_replacements() == [])
    a_done = a_holder.release()
    report.check("A holder released", a_done.get("released") is True, str(a_done))
    report.check("A is free after the holder exits", probe_lock_held(path_a) is False)
    report.check(
        "failed publish left neither A nor B held",
        not probe_lock_held(path_a) and not probe_lock_held(path_b),
    )

    def bad_correction(index: dict[str, Any], detail: dict[str, Any]) -> None:
        raise CorrectionRejected("inventory correction rejected: detail checksum mismatch")

    correction_error: BaseException | None = None
    try:
        ws.publish("WO-CORR-BAD", 2, labels=("A", "B"), timeout=2.0, correct=bad_correction)
    except CorrectionRejected as exc:
        correction_error = exc
    report.check("correction-step failure propagates", isinstance(correction_error, CorrectionRejected))
    report.check("pointer remains v1 after correction failure", ws.read_pointer()["version"] == 1)
    report.check("no immutable v2 directory was created", not (ws.releases_dir / "v2").exists())
    report.check("correction-failed order is absent from the ledger", ws.committed_order("WO-CORR-BAD") is None)
    report.check(
        "batch locks are released after correction failure",
        not probe_lock_held(path_a) and not probe_lock_held(path_b),
    )

    def bad_read_check(view: Any) -> None:
        raise ReadValidationError("read check failed: index and detail versions diverge")

    read_error: BaseException | None = None
    try:
        ws.publish("WO-READ-BAD", 2, labels=("A", "B"), timeout=2.0, read_check=bad_read_check)
    except ReadValidationError as exc:
        read_error = exc
    report.check("read-check failure propagates", isinstance(read_error, ReadValidationError))
    report.check("pointer remains v1 after read failure", ws.read_pointer()["version"] == 1)
    report.check("read-failed order is absent from the ledger", ws.committed_order("WO-READ-BAD") is None)
    report.check(
        "batch locks are released after read failure",
        not probe_lock_held(path_a) and not probe_lock_held(path_b),
    )

    first = ws.publish("WO-OK-001", 2, labels=("A", "B"), timeout=2.0)
    report.check(
        "WO-OK-001 commits v2 with one pointer replacement",
        first.committed and first.version == 2 and first.pointer_replacements == 1,
        str(first),
    )
    first_retry = ws.publish("WO-OK-001", 3, labels=("A", "B"), timeout=2.0)
    report.check(
        "WO-OK-001 exact-order retry is skipped at v2",
        first_retry.skipped and first_retry.version == 2,
        str(first_retry),
    )
    report.check(
        "pointer stays v2 with one replacement after retry",
        ws.read_pointer()["version"] == 2 and len(ws.pointer_replacements()) == 1,
    )

    second = ws.publish("WO-OK-002", 3, labels=("A", "B"), timeout=2.0)
    report.check(
        "WO-OK-002 commits v3 with a second replacement",
        second.committed and second.version == 3 and second.pointer_replacements == 2,
        str(second),
    )
    second_retry = ws.publish("WO-OK-002", 4, labels=("A", "B"), timeout=2.0)
    report.check(
        "WO-OK-002 exact-order retry is skipped at v3",
        second_retry.skipped and second_retry.version == 3,
        str(second_retry),
    )
    report.check(
        "final pointer is v3 with exactly two replacements total",
        ws.read_pointer()["version"] == 3 and len(ws.pointer_replacements()) == 2,
    )
    ledger_orders = set(ws.ledger().get("orders", {}))
    report.check(
        "ledger contains exactly the two successful work orders",
        ledger_orders == {"WO-OK-001", "WO-OK-002"},
        str(ledger_orders),
    )

    pointer = ws.read_pointer()
    index_v3, detail_v3 = ws.read_version_files(3)
    report.check(
        "final v3 pointer/index/detail are consistent and name WO-OK-002",
        pointer["version"] == index_v3["version"] == detail_v3["version"] == 3 and pointer["work_order"] == "WO-OK-002",
    )
    report.check("all locks free at end of scenario 3", not probe_lock_held(path_a) and not probe_lock_held(path_b))
    return report


def run_all(base_dir: Path | str | None = None, *, verbose: bool = True) -> AcceptanceReport:
    if base_dir is None:
        base = Path(tempfile.mkdtemp(prefix="gsb-batch-acceptance-", dir=os.environ.get("TMPDIR") or None))
    else:
        base = Path(base_dir)
        base.mkdir(parents=True, exist_ok=True)
    scenarios = [run_scenario_1(base), run_scenario_2(base), run_scenario_3(base)]
    acceptance = AcceptanceReport(base=base, scenarios=scenarios)
    if verbose:
        print_report(acceptance)
    return acceptance


def print_report(report: AcceptanceReport) -> None:
    print("=" * 78)
    print(f"Batch release acceptance sample — temp root: {report.base}")
    print("=" * 78)
    for scenario in report.scenarios:
        print(f"\n[{scenario.key}] {scenario.title}")
        print(f"  root: {scenario.root}")
        if scenario.acquire_order:
            print(f"  acquire order : {' -> '.join(scenario.acquire_order)}")
        if scenario.physical_release_order:
            print(f"  release order : {' -> '.join(scenario.physical_release_order)} (physical unlocks)")
        for check in scenario.checks:
            marker = "PASS" if check.ok else "FAIL"
            line = f"  {marker}  {check.name}"
            if not check.ok and check.detail:
                line += f"  :: {check.detail}"
            print(line)
    print("\n" + "=" * 78)
    if report.ok:
        total = sum(len(scenario.checks) for scenario in report.scenarios)
        print(f"ACCEPTANCE PASSED — {total} checks across {len(report.scenarios)} scenarios")
    else:
        print("ACCEPTANCE FAILED")
        print(report.failure_text())
    print("=" * 78)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the filelock batch-release local acceptance sample.")
    parser.add_argument(
        "--root", default=None, help="directory for the temporary sample workspace (default: a fresh temp dir)"
    )
    args = parser.parse_args(argv)
    report = run_all(args.root, verbose=True)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
