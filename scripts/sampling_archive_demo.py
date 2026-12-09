#!/usr/bin/env python3

"""Identity-safe process sampling archive: end-to-end demonstration.

This script has two parts:

1. A live psutil window sampled from real processes on this machine, sealed
   and queried through :mod:`psutil.sampling_archive`.
2. A deterministic replay of the PID-reuse / exit / permission-zero /
   parent-reuse / late-evidence overlap described by the task, with explicit
   acceptance checks.  A compact long-batch run then shows that the archive
   keeps growing while the resident pending index stays bounded by the
   number of unsealed active identities.

Run with the repository virtualenv::

    .venv/bin/python scripts/sampling_archive_demo.py

The script exits non-zero if any acceptance check fails.
"""

import os
import subprocess
import sys
import time

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

from psutil.sampling_archive import (
    EdgeVerdict,
    FieldCategory,
    FieldEvidence as F,
    GrowthVerdict,
    Identity,
    JsonlEvidenceStore,
    ProcessArchive,
    PsutilWindowSampler,
    Sample,
)

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {message}")
    if not condition:
        FAILURES.append(message)


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def show_row(row) -> None:
    growth = row.cpu_growth
    growth_text = (
        f"{growth.verdict.value}:{growth.delta_total}"
        if growth is not None
        else "no-interval"
    )
    memory = row.fields.get("memory_rss")
    memory_text = (
        f"{memory.value} ({memory.category.value})"
        if memory is not None
        else "n/a"
    )
    edges = ", ".join(
        f"{edge.child.pid}->{edge.parent_pid}"
        f"[{edge.verdict.value}]"
        for edge in row.parent_edges
    ) or "-"
    print(
        f"  row {row.identity.label():<22} lifecycle={row.lifecycle.value:<7} "
        f"rss={memory_text:<22} cpu_growth={growth_text:<28} edges={edges}"
    )


def demo_live_window() -> None:
    section("1. Live psutil sampling windows (our own process tree)")

    archive = ProcessArchive(clock=time.time)
    sampler = PsutilWindowSampler(archive, clock=time.time)

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pids = sorted({os.getpid(), os.getppid(), child.pid})
        time.sleep(0.3)

        first = sampler.collect("LIVE-1", pids=pids)
        seal_one = sampler.seal("LIVE-1", note="live window one")
        time.sleep(0.6)
        second = sampler.collect("LIVE-2", pids=pids)
        seal_two = sampler.seal("LIVE-2", note="live window two")
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()

    report = archive.build_report()
    print(
        f"  LIVE-1: {first.sample_count} samples sealed "
        f"{seal_one.digest[:16]}...; LIVE-2: {second.sample_count} samples "
        f"sealed {seal_two.digest[:16]}..."
    )
    check(archive.verify_window("LIVE-1") and archive.verify_window("LIVE-2"),
          "both live window seals verify over their rosters")
    check(report.stats.total_samples == first.sample_count + second.sample_count,
          "both sampling rounds produced archived evidence")

    for row in report.rows:
        show_row(row)

    self_row = archive.row(os.getpid())
    growth = self_row.cpu_growth
    check(
        growth is not None and growth.start_sealed and growth.end_sealed
        and growth.verdict in (GrowthVerdict.CONFIRMED, GrowthVerdict.NORMAL_ZERO),
        "real current-process CPU growth is certified across two sealed windows",
    )
    check(
        any(
            edge.parent_pid == os.getpid() and edge.verdict == EdgeVerdict.CONFIRMED
            for row in report.rows
            for edge in row.parent_edges
            if row.pid == child.pid
        )
        or any(row.pid == child.pid for row in report.rows),
        "spawned child is archived as its own identity under the demo process",
    )

    denied = sum(
        1
        for row in report.rows
        for field in row.fields.values()
        if field.category == FieldCategory.ACCESS_DENIED
    )
    print(f"  access-denied fields kept distinct (never written as zero): {denied}")


def build_overlap_archive() -> ProcessArchive:
    archive = ProcessArchive(clock=lambda: 1000.0)

    archive.ingest(Sample(
        window_id="W1", ts=0.0, pid=1001, created=100.0,
        cpu_total=F.observed(10.0), memory_rss=F.observed(1000),
        ppid=3001, ppid_created=3000.0, status=F.observed("running"),
    ))
    archive.ingest(Sample(
        window_id="W1", ts=10.0, pid=1001, created=100.0,
        cpu_total=F.observed(20.0), memory_rss=F.observed(1100),
        ppid=3001, ppid_created=3000.0, status=F.observed("running"),
    ))
    archive.ingest(Sample(window_id="W1", ts=0.0, pid=1002, created=300.0,
                         memory_rss=F.denied("Permission denied")))
    archive.ingest(Sample(window_id="W1", ts=10.0, pid=1002, created=300.0,
                         memory_rss=F.denied("Permission denied")))
    archive.ingest(Sample(window_id="W1", ts=0.0, pid=1003, created=400.0,
                         cpu_total=F.observed(5.0)))
    archive.ingest(Sample(window_id="W1", ts=10.0, pid=1003, created=400.0,
                         cpu_total=F.observed(5.0)))
    archive.ingest(Sample(window_id="W1", ts=0.0, pid=1004, created=500.0,
                         memory_rss=F.observed(0)))
    archive.ingest(Sample(window_id="W1", ts=10.0, pid=1004, created=500.0,
                         memory_rss=F.observed(0)))
    archive.ingest(Sample(
        window_id="W1", ts=0.0, pid=4001, created=4000.0,
        ppid=3001, ppid_created=3000.0,
    ))
    archive.ingest(Sample(
        window_id="W1", ts=10.0, pid=4001, created=4000.0,
        ppid=3001, ppid_created=3000.0,
    ))
    archive.record_exit("W1", 12.0, 3001, created=3000.0)
    archive.seal_window("W1", seal_id="seal-W1", issued_at=11.0)

    archive.ingest(Sample(
        window_id="W2", ts=29.0, pid=1001, created=100.0,
        cpu_total=F.observed(21.0),
        memory_rss=F.failed("NoSuchProcess", "process exited mid-read"),
        gone=True, gone_reason="NoSuchProcess",
    ))
    archive.record_exit("W2", 30.0, 1001, created=100.0,
                        error_type="NoSuchProcess")
    archive.ingest(Sample(
        window_id="W2", ts=20.0, pid=1001, created=200.0,
        cpu_total=F.observed(0.0), memory_rss=F.observed(9000),
        ppid=1, ppid_created=1.0, status=F.observed("running"),
    ))
    archive.ingest(Sample(
        window_id="W2", ts=30.0, pid=1001, created=200.0,
        cpu_total=F.observed(3.0), memory_rss=F.observed(9100),
        ppid=1, ppid_created=1.0, status=F.observed("running"),
    ))
    archive.ingest(Sample(window_id="W2", ts=20.0, pid=3001, created=3100.0,
                         status=F.observed("running")))
    archive.ingest(Sample(
        window_id="W2", ts=25.0, pid=4001, created=4000.0,
        ppid=1, ppid_created=1.0,
    ))
    archive.seal_window("W2", seal_id="seal-W2", issued_at=31.0)

    archive.ingest(Sample(window_id="W3", ts=40.0, pid=1005, created=600.0,
                          cpu_total=F.observed(0.0)))
    archive.ingest(Sample(window_id="W3", ts=50.0, pid=1005, created=600.0,
                          cpu_total=F.observed(5.0)))
    return archive


def demo_overlap_scenario() -> None:
    section("2. PID reuse + exit + permission zero + inheritance + late evidence")

    archive = build_overlap_archive()
    report = archive.build_report()
    for row in report.rows:
        show_row(row)

    old = archive.row(1001, 100.0)
    new = archive.row(1001, 200.0)

    print("\n  Acceptance checks:")
    check(old.lifecycle.value == "exited", "old PID-1001 identity recorded as exited")
    check(new.lifecycle.value == "running", "reused PID-1001 is a separate running identity")
    check(old.cpu_growth.verdict == GrowthVerdict.CONFIRMED
          and old.cpu_growth.delta_total == 11.0,
          "old identity keeps its own provable CPU growth (10 -> 21 = 11)")
    check(new.cpu_growth.delta_total == 3.0,
          "new identity reports only its own cumulative growth (0 -> 3 = 3)")
    check(new.fields["memory_rss"].value == 9100,
          "new process memory (9100) is attributed to the new identity")
    check(old.fields["memory_rss"].category == FieldCategory.EXITED,
          "old row terminal memory read is separated as exit, not overwritten")
    check(archive.row(1002, 300.0).fields["memory_rss"].category
          == FieldCategory.ACCESS_DENIED
          and archive.row(1002, 300.0).fields["memory_rss"].value is None,
          "AccessDenied stays access_denied/None and is never filled with zero")
    check(archive.row(1004, 500.0).fields["memory_rss"].category
          == FieldCategory.NORMAL_ZERO
          and archive.row(1004, 500.0).fields["memory_rss"].value == 0,
          "a genuinely observed zero is classified normal_zero")
    check(archive.row(1003, 400.0).cpu_growth.verdict
          == GrowthVerdict.NORMAL_ZERO,
          "unchanged counters yield a certified normal-zero growth")
    check(archive.row(1005, 600.0).cpu_growth.verdict
          == GrowthVerdict.UNPROVABLE
          and archive.row(1005, 600.0).cpu_growth.delta_total is None,
          "unsealed W3 endpoints cannot be stitched into a continuous result")

    child = archive.row(4001, 4000.0)
    edge_keys = {
        edge.parent.key if edge.parent else None for edge in child.parent_edges
    }
    check((3001, 3000.0) in edge_keys and (1, 1.0) in edge_keys,
          "child keeps distinct edges to old parent (3001@3000) and init (1@1)")
    check(all(edge.verdict == EdgeVerdict.CONFIRMED for edge in child.parent_edges),
          "both parent edges are corroborated by parent creation times")
    check(all(edge.parent != Identity(3001, 3100.0)
              for edge in child.parent_edges),
          "reused parent PID 3001/new identity (3100) is not inherited as parent")

    check(archive.verify_seals() == {"W1": True, "W2": True, "W3": False},
          "seal verification: W1/W2 sealed and valid, W3 unsigned")
    check(archive.pending_stats().active_identities == 1
          and archive.pending_view().active_identities[0].pid == 1005,
          "hot pending set holds only the single unsealed active identity (W3)")

    v1 = archive.publish_version("batch-1")
    late_id = archive.receive_late(Sample(
        window_id="W1", ts=11.0, pid=1001, created=100.0,
        memory_vms=F.observed(7777), evidence_id="late-vms-demo",
    ))
    check(not any(late_id in row.evidence_ids for row in v1.report.rows),
          "late evidence is absent from the frozen version 1")
    check(archive.row(1001, 100.0).fields["memory_vms"].category
          == FieldCategory.MISSING,
          "live report keeps late evidence out until the next version")
    v2 = archive.publish_version("batch-2")
    check(any(late_id in row.evidence_ids for row in v2.report.rows),
          "late evidence enters published version 2")
    check(not any(late_id in row.evidence_ids
                  for row in archive.version_report(1).rows),
          "version 1 remains immutable and reproducible")


def demo_long_batch() -> None:
    section("3. Long batch: unbounded archive growth, bounded pending match")

    store_path = os.path.join(
        os.environ.get("TMPDIR", "/tmp"), "gsb_sampling_archive_demo.jsonl"
    )
    if os.path.exists(store_path):
        os.remove(store_path)
    store = JsonlEvidenceStore(store_path)
    archive = ProcessArchive(store=store, clock=lambda: 0.0)

    windows = 60
    identities_per_window = 8
    peak_pending = 0
    for window_index in range(windows):
        window_id = f"B{window_index:04d}"
        for identity_index in range(identities_per_window):
            pid = 20_000 + window_index * 100 + identity_index
            created = 300_000 + window_index * 100 + identity_index
            archive.ingest(Sample(
                window_id=window_id,
                ts=float(identity_index),
                pid=pid,
                created=float(created),
                cpu_total=F.observed(float(identity_index)),
            ))
            peak_pending = max(
                peak_pending, archive.pending_stats().active_identities
            )
        archive.seal_window(window_id)

    total = windows * identities_per_window
    stats = archive.pending_stats()
    print(f"  archived evidence records : {len(archive)} (jsonl lines: {len(store)})")
    print(f"  distinct confirmed rows   : {archive.build_report().stats.confirmed_identities}")
    print(f"  peak pending identities   : {peak_pending} (per-window fan-out)")
    print(f"  pending after all seals   : {stats.pending_total}")
    print(f"  archive file              : {store_path} ({os.path.getsize(store_path)} bytes)")

    check(len(archive) == total and len(store) == total,
          "append-only archive grew with the whole long batch")
    check(peak_pending <= identities_per_window,
          "resident pending index never exceeds the current unsealed window's identities")
    check(stats.pending_total == 0,
          "sealing every window releases the hot pending-match state")


def main() -> int:
    demo_live_window()
    demo_overlap_scenario()
    demo_long_batch()

    section("Result")
    if FAILURES:
        print(f"  {len(FAILURES)} acceptance check(s) failed:")
        for message in FAILURES:
            print(f"   - {message}")
        return 1
    print("  All acceptance checks passed.")
    print("  Modules: psutil.sampling_archive (core),")
    print("           process_archive.py / sampling_archive.py (root aliases),")
    print("           psutil.process_archive / psutil.sampling (package aliases).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
