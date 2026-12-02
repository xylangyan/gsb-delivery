# SPDX-FileCopyrightText: 2026 GSB1109-PERSONAL-59919
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the offline forensic replay engine (GSB1109-PERSONAL-59919).

Every numeric claim in the task brief is pinned here:

* the canonical 小样 (Date seconds 100, max-age 10, no ETag; checks at
  recorded 105 ``min-fresh=6`` and 112 ``max-age=30``; delta in [-3, 3]);
* the strict boundary "first check hits only for delta < -1", with the
  controller-side purge for delta >= -1 making the second check miss even with
  ``max-age=30``;
* the ``no-cache`` variant (all first checks miss, entry retained, second
  checks all hit);
* the saved-ETag contrast (stale miss retains the object for revalidation vs.
  the no-ETag purge leaving nothing to revalidate);
* the determined / ambiguous / conflict verdicts with two evidence-compliant
  replay paths;
* occurrence identity for same-URL same-name entities;
* symbolic handling of billion-second ranges and real-CacheController
  cross-checks over short ranges with a clock double.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cachecontrol import forensics as fz
from cachecontrol.cache import DictCache
from cachecontrol.controller import CacheController
from cachecontrol.forensics import (
    OUTCOME_HIT,
    OUTCOME_MISS_ABSENT,
    OUTCOME_STALE_PURGED,
    OUTCOME_STALE_RETAINED,
    VERDICT_AMBIGUOUS,
    VERDICT_CONFLICT,
    VERDICT_DETERMINED,
    DeletionTrace,
    EvidencePackage,
    StreamEvent,
    SyncPeriod,
    analyze_check,
    build_sample_package,
    build_showcase_package,
    cross_check_enumeration,
    entity_report,
    evaluate_check,
    first_divergence,
    first_stale_offset,
    machine_report,
    replay_machine,
)

REPO_ROOT = Path(fz.__file__).resolve().parent.parent
MACHINE = fz.SAMPLE_MACHINE
PERIOD = fz.SAMPLE_PERIOD
URL = fz.SAMPLE_URL


def offsets(delta: int) -> dict[str, int]:
    return {PERIOD: delta}


def step_table(package: EvidencePackage, event_id: str, deltas=range(-3, 4)):
    return {
        delta: replay_machine(package, MACHINE, offsets(delta)).step(event_id)
        for delta in deltas
    }


# ---------------------------------------------------------------------------
# The canonical small sample from the brief
# ---------------------------------------------------------------------------


def test_bare_sample_threshold_table_matches_brief() -> None:
    package = build_sample_package("bare")

    c1 = step_table(package, "C1")
    c2 = step_table(package, "C2")

    # First check (min-fresh=6 at recorded 105, Date=100, max-age=10):
    # hit only when delta < -1, i.e. delta in {-3, -2}.
    for delta in (-3, -2):
        assert c1[delta].outcome == OUTCOME_HIT
        assert c1[delta].served_occurrence_id == "O-SAMPLE-1"
        assert c1[delta].clock == 105 + delta
        assert c1[delta].cache_after[URL] == "O-SAMPLE-1"
        assert c2[delta].outcome == OUTCOME_HIT
        assert c2[delta].served_occurrence_id == "O-SAMPLE-1"

    # From delta = -1 on, the strict inequality flips (10 > 10 is false):
    # the stale no-ETag entry is purged by the controller replay, and the
    # second check (max-age=30 at 112) finds nothing and cannot hit.
    for delta in (-1, 0, 1, 2, 3):
        assert c1[delta].outcome == OUTCOME_STALE_PURGED
        purge_mutations = [m for m in c1[delta].mutations if m.kind == "delete"]
        assert len(purge_mutations) == 1
        assert purge_mutations[0].occurrence_id == "O-SAMPLE-1"
        assert purge_mutations[0].url == URL
        # The purge removed the key from the post-step cache snapshot.
        assert URL not in c1[delta].cache_after
        assert c2[delta].outcome == OUTCOME_MISS_ABSENT
        assert c2[delta].served_occurrence_id is None
        assert c2[delta].mutations == []

    # The exact equality at delta=-1 is the off-by-one boundary the brief
    # hinges on: adjusted age = 4 (age) + 6 (min-fresh) = 10 == lifetime.
    assert "lifetime 10 <= age 4 + min-fresh 6 = 10" in c1[-1].detail
    assert c1[-2].detail.startswith("fresh:")

    # Symbolic boundaries agree with the enumerated table.
    occurrence = package.occurrences[0]
    c1_cut = first_stale_offset(
        status=200,
        response_headers=fz.oracle_headers(occurrence),
        request_headers={"Cache-Control": "min-fresh=6"},
        recorded_at=105,
        date_epoch=100,
    )
    c2_cut = first_stale_offset(
        status=200,
        response_headers=fz.oracle_headers(occurrence),
        request_headers={"Cache-Control": "max-age=30"},
        recorded_at=112,
        date_epoch=100,
    )
    assert c1_cut == -1  # hit iff delta < -1
    assert c2_cut == 18  # request max-age=30: hit iff delta < 18


def test_bare_sample_cross_checks_real_cache_controller() -> None:
    package = build_sample_package("bare")
    reports = cross_check_enumeration(package, MACHINE)
    assert len(reports) == 7
    assert all(report.ok for report in reports)

    by_delta = {report.offsets[PERIOD]: report for report in reports}
    c1_at_minus_one = next(o for o in by_delta[-1].observations if o["event_id"] == "C1")
    assert c1_at_minus_one["outcome"] == OUTCOME_STALE_PURGED
    assert c1_at_minus_one["presence_after"] is False
    c2_at_minus_one = next(o for o in by_delta[-1].observations if o["event_id"] == "C2")
    assert c2_at_minus_one["outcome"] == OUTCOME_MISS_ABSENT
    c1_at_minus_two = next(o for o in by_delta[-2].observations if o["event_id"] == "C1")
    assert c1_at_minus_two["outcome"] == OUTCOME_HIT
    assert c1_at_minus_two["presence_after"] is True


def test_no_cache_variant_bypasses_and_keeps_entry() -> None:
    package = build_sample_package("no-cache")
    c1 = step_table(package, "C1")
    c2 = step_table(package, "C2")

    for delta in range(-3, 4):
        assert c1[delta].outcome == fz.OUTCOME_BYPASS_NO_CACHE
        assert c1[delta].mutations == []  # bypass happens before load/delete
        assert URL in c1[delta].cache_after  # the old entity is untouched
        assert c2[delta].outcome == OUTCOME_HIT
        assert c2[delta].served_occurrence_id == "O-SAMPLE-1"

    reports = cross_check_enumeration(package, MACHINE)
    assert all(report.ok for report in reports)
    for report in reports:
        c1_obs = next(o for o in report.observations if o["event_id"] == "C1")
        assert c1_obs["outcome"] == fz.OUTCOME_BYPASS_NO_CACHE
        assert c1_obs["presence_after"] is True


def test_etag_variant_retains_object_for_revalidation() -> None:
    package = build_sample_package("etag")
    c1 = step_table(package, "C1")
    c2 = step_table(package, "C2")

    for delta in (-3, -2):
        assert c1[delta].outcome == OUTCOME_HIT
    for delta in (-1, 0, 1, 2, 3):
        assert c1[delta].outcome == OUTCOME_STALE_RETAINED
        assert c1[delta].mutations == []  # ETag saves the entry from purge
        assert URL in c1[delta].cache_after
        assert c1[delta].conditional_headers["If-None-Match"] == '"sample-v1"'

    # Request max-age=30 overrides the response lifetime, so the retained
    # occurrence is fresh enough for C2 on every candidate offset.
    for delta in range(-3, 4):
        assert c2[delta].outcome == OUTCOME_HIT

    # The given 304 row is applied (never fabricated): ETag rotates v1 -> v2.
    r1 = {
        d: replay_machine(package, MACHINE, offsets(d)).step("R1")
        for d in range(-3, 4)
    }
    for delta, step in r1.items():
        assert step.outcome == fz.OUTCOME_REVALIDATE_UPDATED
        assert step.conditional_headers["If-None-Match"] == '"sample-v2"'
        merge = [m for m in step.mutations if m.kind == "merge"]
        assert len(merge) == 1

    reports = cross_check_enumeration(package, MACHINE)
    assert all(report.ok for report in reports)
    oracle_r1 = next(
        o for o in next(r for r in reports if r.offsets[PERIOD] == -1).observations
        if o["event_id"] == "R1"
    )
    assert oracle_r1["outcome"] == fz.OUTCOME_REVALIDATE_UPDATED
    assert oracle_r1["conditional_headers"]["If-None-Match"] == '"sample-v2"'


def test_no_etag_purge_leaves_nothing_to_revalidate() -> None:
    package = build_sample_package("bare")
    # A later explicit revalidation marker (no validator in the stream) after
    # the first check.
    package.events.append(
        StreamEvent(
            event_id="R2", seq=4, machine=MACHINE, period_id=PERIOD,
            recorded_at=113, kind="revalidate", url=URL,
        )
    )
    package.events.sort(key=lambda e: e.seq)

    at_minus_one = replay_machine(package, MACHINE, offsets(-1))
    assert at_minus_one.step("C1").outcome == OUTCOME_STALE_PURGED
    assert at_minus_one.step("R2").outcome == fz.OUTCOME_REVALIDATE_NO_OBJECT
    assert at_minus_one.step("R2").conditional_headers == {}

    at_minus_two = replay_machine(package, MACHINE, offsets(-2))
    assert at_minus_two.step("C1").outcome == OUTCOME_HIT
    assert at_minus_two.step("R2").outcome == fz.OUTCOME_REVALIDATE_READY


# ---------------------------------------------------------------------------
# Freshness model vs the real CacheController._is_fresh
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "now,date_epoch,resp_cc,req_headers,status,expected",
    [
        # Canonical boundary: Date=100, max-age=10, min-fresh=6, recorded 105.
        (104, 100, "max-age=10", {"Cache-Control": "min-fresh=6"}, 200, False),
        (103, 100, "max-age=10", {"Cache-Control": "min-fresh=6"}, 200, True),
        # Plain max-age boundary with strict >.
        (110, 100, "max-age=10", {}, 200, False),
        (109, 100, "max-age=10", {}, 200, True),
        # Request max-age overrides response max-age.
        (115, 100, "max-age=10", {"Cache-Control": "max-age=30"}, 200, True),
        (131, 100, "max-age=10", {"Cache-Control": "max-age=30"}, 200, False),
        # Permanent redirect heuristic without explicit lifetime.
        (9999, 100, "", {}, 301, True),
        # Response max-age still wins over the redirect heuristic once stale.
        (111, 100, "max-age=10", {}, 301, False),
    ],
)
def test_freshness_model_matches_controller_is_fresh(
    now, date_epoch, resp_cc, req_headers, status, expected
) -> None:
    response_headers = {"Date": fz.http_date(date_epoch)}
    if resp_cc:
        response_headers["Cache-Control"] = resp_cc

    decision = evaluate_check(
        status=status,
        response_headers=response_headers,
        request_headers=req_headers,
        recorded_at=now,
        delta=0,
        explicit_date_epoch=date_epoch,
    )
    assert decision.fresh is expected

    controller = CacheController(DictCache())
    request_cc = controller.parse_cache_control(req_headers)
    resp_headers_ci = fz.CaseInsensitiveDict(response_headers)
    with patch.object(time, "time", lambda: float(now)):
        fresh = controller._is_fresh(
            SimpleNamespace(status=status),
            resp_headers_ci,
            request_cc,
            date_epoch,
        )
    assert fresh is expected


# ---------------------------------------------------------------------------
# Verdicts: determined / ambiguous / conflict
# ---------------------------------------------------------------------------


def test_verdict_determined_when_receipt_narrows_offset() -> None:
    package = build_showcase_package("determined")
    verdict = analyze_check(package, "C1")
    assert verdict.status == VERDICT_DETERMINED
    assert verdict.target_outcome == OUTCOME_HIT
    assert verdict.saved_result == "hit"
    assert verdict.receipt_supported is True
    assert verdict.feasible_intervals[PERIOD] == [(-3, -2)]
    assert verdict.paths
    for path in verdict.paths:
        assert path.evidence.ok
        assert -3 <= path.offsets[PERIOD] <= -2
        assert path.target_outcome == OUTCOME_HIT

    # With the C1 hit receipt as evidence, C2 is determined to hit too.
    c2 = analyze_check(package, "C2")
    assert c2.status == VERDICT_DETERMINED
    assert c2.target_outcome == OUTCOME_HIT


def test_verdict_ambiguous_returns_two_evidence_compliant_paths() -> None:
    package = build_showcase_package("ambiguous")
    verdict = analyze_check(package, "C2")
    assert verdict.status == VERDICT_AMBIGUOUS
    assert verdict.target_outcome in {"hit|miss_absent", "miss_absent|hit"}

    pair = [(p.offsets[PERIOD], p.target_outcome) for p in verdict.paths]
    assert (-3, OUTCOME_HIT) in pair
    assert (-2, OUTCOME_MISS_ABSENT) in pair
    boundary_paths = [p for p in verdict.paths if p.is_boundary_pair]
    assert len(boundary_paths) == 2

    for path in verdict.paths:
        assert path.evidence.ok
        # The saved original hit receipt at C1 is satisfied on both paths.
        receipt = next(r for r in path.evidence.receipt_checks if r["check_id"] == "C1")
        assert receipt["satisfied"] is True
        assert receipt["replayed_outcome"] == OUTCOME_HIT
        # The stream deletion trace DEL-1 (explicit clear at seq 5) is applied.
        trace_records = [t for t in path.evidence.deletion_traces if t["trace_id"] == "DEL-1"]
        assert trace_records and all(t["satisfied"] for t in trace_records)

    miss_path = next(p for p in verdict.paths if p.target_outcome == OUTCOME_MISS_ABSENT)
    cp_step = miss_path.trace.step("CP")
    assert cp_step.outcome == OUTCOME_STALE_PURGED
    assert any(m.kind == "delete" and m.occurrence_id == "O-SAMPLE-1" for m in cp_step.mutations)

    # The first evidence-admissible branch is the extra plain check CP at the
    # same recorded second as C2; its first downstream conclusion change is C2.
    assert verdict.branch_points[0]["event_id"] == "CP"
    assert set(verdict.branch_points[0]["outcomes"]) == {OUTCOME_HIT, OUTCOME_STALE_PURGED}
    downstream = verdict.branch_points[0]["first_downstream_changes"]
    assert any(d["event_id"] == "C2" for d in downstream)


def test_verdict_conflict_when_clear_precedes_hit_receipt() -> None:
    package = build_showcase_package("conflict")
    verdict = analyze_check(package, "C1")
    assert verdict.status == VERDICT_CONFLICT
    assert verdict.paths == []
    assert verdict.receipt_supported is False
    assert verdict.feasible_intervals == {PERIOD: []}
    assert verdict.contradictions
    assert any("C1" in line and "hit" in line for line in verdict.contradictions)


def test_deletion_trace_can_constrain_and_conflict() -> None:
    # A preserved trace tying the deletion to C1 is only reproducible on the
    # delta >= -1 branch where C1 purges the no-ETag entry.
    package = build_sample_package("bare")
    package.deletion_traces.append(
        DeletionTrace(trace_id="DT-C1", machine=MACHINE, url=URL, ref_event="C1")
    )
    verdict = analyze_check(package, "C1")
    assert verdict.status == VERDICT_DETERMINED
    assert verdict.target_outcome == OUTCOME_STALE_PURGED
    assert verdict.feasible_intervals[PERIOD] == [(-1, 3)]
    assert verdict.paths[0].offsets[PERIOD] == -1
    trace_record = verdict.paths[0].evidence.deletion_traces[0]
    assert trace_record["trace_id"] == "DT-C1"
    assert trace_record["satisfied"] is True
    assert trace_record["mutation_event"] == "C1"

    # A trace expecting a deletion at C2 can never be reproduced (C2 either
    # hits or finds the entry already gone without deleting).
    package2 = build_sample_package("bare")
    package2.deletion_traces.append(
        DeletionTrace(trace_id="DT-C2", machine=MACHINE, url=URL, ref_event="C2")
    )
    conflict = analyze_check(package2, "C1")
    assert conflict.status == VERDICT_CONFLICT
    assert any("DT-C2" in line for line in conflict.contradictions)


# ---------------------------------------------------------------------------
# Occurrence identity, machine/entity queries, divergence
# ---------------------------------------------------------------------------


def test_occurrence_identity_same_url_same_name() -> None:
    period = SyncPeriod(PERIOD, MACHINE, -3, 3, recorded_start=90, recorded_end=260)
    package = EvidencePackage(
        title="same URL/name two occurrences",
        sync_periods=[period],
        occurrences=[
            fz.Occurrence(
                occurrence_id="occ-A", url=URL, name="old-item", status=200,
                date_epoch=100, headers={"Cache-Control": "max-age=10"},
            ),
            fz.Occurrence(
                occurrence_id="occ-B", url=URL, name="old-item", status=200,
                date_epoch=150, headers={"Cache-Control": "max-age=100"},
            ),
        ],
        events=[
            StreamEvent(event_id="WA", seq=1, machine=MACHINE, recorded_at=100,
                        kind="write", period_id=PERIOD, url=URL, occurrence_id="occ-A"),
            StreamEvent(event_id="CA", seq=2, machine=MACHINE, recorded_at=105,
                        kind="check", period_id=PERIOD, url=URL, check_id="CA",
                        request_headers={"Cache-Control": "min-fresh=6"}),
            StreamEvent(event_id="DA", seq=3, machine=MACHINE, recorded_at=120,
                        kind="clear", period_id=PERIOD, url=URL, trace_id="DEL-A"),
            StreamEvent(event_id="WB", seq=4, machine=MACHINE, recorded_at=150,
                        kind="write", period_id=PERIOD, url=URL, occurrence_id="occ-B"),
            StreamEvent(event_id="CB", seq=5, machine=MACHINE, recorded_at=155,
                        kind="check", period_id=PERIOD, url=URL, check_id="CB",
                        request_headers={"Cache-Control": "max-age=30"}),
        ],
    )
    package.normalize()

    trace = replay_machine(package, MACHINE, offsets(0))
    # delta=0: CA stale-purges occ-A; DA clears an absent key; WB stores B.
    assert trace.step("CA").outcome == OUTCOME_STALE_PURGED
    assert trace.step("CB").outcome == OUTCOME_HIT
    assert trace.step("CB").served_occurrence_id == "occ-B"  # the actual occurrence
    assert trace.step("CB").cache_after[URL] == "occ-B"

    report_a = entity_report(package, "occ-A")
    assert {o["occurrence_id"] for o in report_a.same_url_occurrences} == {"occ-A", "occ-B"}
    lifecycle_a = {(row["event_id"], row["outcome"]) for row in report_a.lifecycle}
    assert ("CA", OUTCOME_STALE_PURGED) in lifecycle_a
    assert ("WA", "write") in lifecycle_a

    report_b = entity_report(package, "occ-B")
    lifecycle_b = {(row["event_id"], row["outcome"]) for row in report_b.lifecycle}
    assert ("CB", OUTCOME_HIT) in lifecycle_b

    machine = machine_report(package, MACHINE)
    assert machine.cell_count >= 2
    assert any(b["event_id"] == "CA" for b in machine.branch_points)

    divergence = first_divergence(package, MACHINE, -2, -1)
    # On this custom package the first divergence is CA (same boundary as the
    # canonical sample); the downstream CB conclusion is unaffected by A's
    # purge because WB rewrites the URL before CB.
    assert divergence.first_event_id == "CA"
    assert divergence.first_seq == 2


def test_first_divergence_canonical_boundary_pair() -> None:
    package = build_sample_package("bare")
    report = first_divergence(package, MACHINE, -2, -1)
    assert report.first_event_id == "C1"
    assert report.first_seq == 2
    assert report.comparison[1]["outcome_a"] == OUTCOME_HIT
    assert report.comparison[1]["outcome_b"] == OUTCOME_STALE_PURGED
    downstream = [(d["event_id"], d["outcome_a"], d["outcome_b"])
                 for d in report.downstream_changes]
    assert ("C2", OUTCOME_HIT, OUTCOME_MISS_ABSENT) in downstream


def test_shared_offset_per_sync_period_and_multi_period_coupling() -> None:
    period1 = SyncPeriod("P1", MACHINE, -3, 3, recorded_start=90, recorded_end=110)
    period2 = SyncPeriod("P2", MACHINE, -3, 3, recorded_start=111, recorded_end=130)
    package = EvidencePackage(
        title="two sync periods one machine cache",
        sync_periods=[period1, period2],
        occurrences=[
            fz.Occurrence(
                occurrence_id="O1", url=URL, date_epoch=100,
                headers={"Cache-Control": "max-age=10"},
            )
        ],
        events=[
            StreamEvent(event_id="W1", seq=1, machine=MACHINE, recorded_at=100,
                        kind="write", period_id="P1", url=URL, occurrence_id="O1"),
            StreamEvent(event_id="C1", seq=2, machine=MACHINE, recorded_at=105,
                        kind="check", period_id="P1", url=URL, check_id="C1",
                        request_headers={"Cache-Control": "min-fresh=6"}),
            StreamEvent(event_id="C2", seq=3, machine=MACHINE, recorded_at=112,
                        kind="check", period_id="P2", url=URL, check_id="C2",
                        request_headers={"Cache-Control": "max-age=30"}),
        ],
    )
    package.normalize()

    # Same delta shared by all requests inside P1: -1 flips C1 to purge.
    trace = replay_machine(package, MACHINE, {"P1": -1, "P2": -3})
    assert trace.step("C1").outcome == OUTCOME_STALE_PURGED
    assert trace.step("C2").outcome == OUTCOME_MISS_ABSENT

    verdict = analyze_check(package, "C2")
    assert verdict.status == VERDICT_AMBIGUOUS
    offset_sets = [p.offsets for p in verdict.paths]
    assert all(set(offsets) == {"P1", "P2"} for offsets in offset_sets)
    hit_path = next(p for p in verdict.paths if p.target_outcome == OUTCOME_HIT)
    miss_path = next(p for p in verdict.paths if p.target_outcome == OUTCOME_MISS_ABSENT)
    assert hit_path.offsets["P1"] == -3
    assert miss_path.offsets["P1"] == -1


# ---------------------------------------------------------------------------
# Large ranges: arithmetic partitions, no second-by-second scan
# ---------------------------------------------------------------------------


def test_huge_ranges_are_partitioned_symbolically() -> None:
    package = build_sample_package("bare")
    package.sync_periods[0] = replace(
        package.sync_periods[0], offset_low=-10**12, offset_high=10**12
    )
    started = time.perf_counter()
    verdict_c1 = analyze_check(package, "C1")
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    assert verdict_c1.status == VERDICT_AMBIGUOUS
    assert [(p.offsets[PERIOD], p.target_outcome) for p in verdict_c1.paths] == [
        (-2, OUTCOME_HIT),
        (-1, OUTCOME_STALE_PURGED),
    ]

    partition = fz.partition_machine(package, MACHINE)
    # C1 cut -1 and C2 cut 18 split the billion-second domain into 3 cells.
    assert len(partition.cells) == 3

    nc = build_sample_package("no-cache")
    nc.sync_periods[0] = replace(
        nc.sync_periods[0], offset_low=-10**12, offset_high=10**12
    )
    verdict_c2 = analyze_check(nc, "C2")
    assert [(p.offsets[PERIOD], p.target_outcome) for p in verdict_c2.paths] == [
        (17, OUTCOME_HIT),
        (18, fz.OUTCOME_STALE_PURGED),
    ]

    with pytest.raises(ValueError, match="limit"):
        cross_check_enumeration(package, MACHINE, limit=100)


# ---------------------------------------------------------------------------
# Serialization and CLI
# ---------------------------------------------------------------------------


def test_json_roundtrip(tmp_path: Path) -> None:
    package = build_showcase_package("ambiguous")
    path = tmp_path / "package.json"
    package.dump(path)
    loaded = EvidencePackage.load(path)
    assert loaded.to_dict() == package.to_dict()
    verdict = analyze_check(loaded, "C2")
    assert verdict.status == VERDICT_AMBIGUOUS


def test_cli_sample_main(capsys: pytest.CaptureFixture[str]) -> None:
    rc = fz.main(["sample", "--variant", "bare"])
    assert rc == 0
    output = capsys.readouterr().out
    assert "delta < -1" in output
    assert "ALL MATCH" in output
    assert "stale_purged" in output


def test_cli_module_subprocess() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "cachecontrol.forensics", "sample", "--variant", "etag"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "stale_retained" in result.stdout
    assert "ALL MATCH" in result.stdout


def test_cli_analyze_json_on_written_sample(tmp_path: Path) -> None:
    package_path = tmp_path / "bare.json"
    build_sample_package("bare").dump(package_path)
    result = subprocess.run(
        [
            sys.executable, "-m", "cachecontrol.forensics", "analyze",
            str(package_path), "C2",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == VERDICT_AMBIGUOUS
    assert len(payload["paths"]) == 2
