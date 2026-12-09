#!/usr/bin/env python3

"""Tests for psutil.sampling_archive.

These tests encode the archival contract described by the task:
identity-safe rows across PID reuse, sealed sampling windows, separated
field/exit/missing/zero outcomes, versioned late evidence, identity-resolved
parent edges, and a hot pending index bounded by unsealed active identities.
"""

import importlib.util
import json
import os
import sys

import pytest

import psutil

from psutil.sampling_archive import (
    AmbiguousIdentityError,
    ArchiveVersion,
    EdgeVerdict,
    FieldCategory,
    FieldEvidence as F,
    GrowthVerdict,
    Identity,
    JsonlEvidenceStore,
    ProcessArchive,
    SamplingWindow,
    Sample,
    ExitRecord,
    SealedWindowError,
    UnknownIdentityError,
    archive_samples,
    canonical_json,
    identity_compare,
    sample_from_process,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def sample(window, ts, pid, created=None, **fields):
    return Sample(
        window_id=window,
        ts=ts,
        pid=pid,
        created=created,
        **fields,
    )


def exit_record(window, ts, pid, created=None, **kwargs):
    return ExitRecord(
        window_id=window, ts=ts, pid=pid, created=created, **kwargs
    )


def build_narrative_archive(clock_value=1000.0):
    """Construct the full overlap scenario from the task statement."""

    archive = ProcessArchive(clock=lambda: clock_value)

    archive.ingest(sample(
        "W1", 0.0, 1001, 100.0,
        cpu_total=F.observed(10.0), memory_rss=F.observed(1000),
        ppid=3001, ppid_created=3000.0, status=F.observed("running"),
    ))
    archive.ingest(sample(
        "W1", 10.0, 1001, 100.0,
        cpu_total=F.observed(20.0), memory_rss=F.observed(1100),
        ppid=3001, ppid_created=3000.0, status=F.observed("running"),
    ))
    archive.ingest(sample("W1", 0.0, 1002, 300.0, memory_rss=F.denied()))
    archive.ingest(sample("W1", 10.0, 1002, 300.0, memory_rss=F.denied()))
    archive.ingest(sample("W1", 0.0, 1003, 400.0, cpu_total=F.observed(5.0)))
    archive.ingest(sample("W1", 10.0, 1003, 400.0, cpu_total=F.observed(5.0)))
    archive.ingest(sample("W1", 0.0, 1004, 500.0, memory_rss=F.observed(0)))
    archive.ingest(sample("W1", 10.0, 1004, 500.0, memory_rss=F.observed(0)))
    archive.ingest(sample(
        "W1", 0.0, 4001, 4000.0, ppid=3001, ppid_created=3000.0
    ))
    archive.ingest(sample(
        "W1", 10.0, 4001, 4000.0, ppid=3001, ppid_created=3000.0
    ))
    archive.record_exit("W1", 12.0, 3001, created=3000.0)
    archive.seal_window("W1", seal_id="seal-W1", issued_at=11.0)

    archive.ingest(sample(
        "W2", 29.0, 1001, 100.0,
        cpu_total=F.observed(21.0),
        memory_rss=F.failed("NoSuchProcess", "process exited mid-read"),
        gone=True, gone_reason="NoSuchProcess",
    ))
    archive.record_exit("W2", 30.0, 1001, created=100.0,
                        error_type="NoSuchProcess")
    archive.ingest(sample(
        "W2", 20.0, 1001, 200.0,
        cpu_total=F.observed(0.0), memory_rss=F.observed(9000),
        ppid=1, ppid_created=1.0, status=F.observed("running"),
    ))
    archive.ingest(sample(
        "W2", 30.0, 1001, 200.0,
        cpu_total=F.observed(3.0), memory_rss=F.observed(9100),
        ppid=1, ppid_created=1.0, status=F.observed("running"),
    ))
    archive.ingest(sample("W2", 20.0, 3001, 3100.0,
                          status=F.observed("running")))
    archive.ingest(sample(
        "W2", 25.0, 4001, 4000.0, ppid=1, ppid_created=1.0
    ))
    archive.seal_window("W2", seal_id="seal-W2", issued_at=31.0)

    archive.ingest(sample("W3", 40.0, 1005, 600.0, cpu_total=F.observed(0.0)))
    archive.ingest(sample("W3", 50.0, 1005, 600.0, cpu_total=F.observed(5.0)))

    return archive


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


class TestIdentity:
    def test_compare_same_different_unknown(self):
        assert identity_compare(Identity(7, 100.0), Identity(7, 100.0)) == "same"
        assert identity_compare(Identity(7, 100.0), Identity(7, 200.0)) == "different"
        assert identity_compare(Identity(7, 100.0), Identity(8, 100.0)) == "different"
        assert identity_compare(Identity(7, None), Identity(7, 100.0)) == "unknown"
        assert identity_compare(Identity(7, 0), Identity(7, 100.0)) == "unknown"

    def test_confirmed_flag_and_label(self):
        assert Identity(1, 1.5).confirmed is True
        assert Identity(1, None).confirmed is False
        assert Identity(1, 0).confirmed is False
        assert Identity(1, 1.5).label() == "1@1.5"
        assert Identity(1, None).label() == "pid:1?"

    def test_identity_roundtrip_dict(self):
        identity = Identity(42, 99.25)
        assert Identity.from_dict(identity.to_dict()) == identity


# ---------------------------------------------------------------------------
# Field outcomes and the zero / denied distinction
# ---------------------------------------------------------------------------


class TestFieldOutcomes:
    def test_genuine_zero_is_not_failure(self):
        zero = F.observed(0)
        assert zero.ok is True
        assert zero.genuine_zero is True
        assert F.observed(0.0).genuine_zero is True
        assert F.observed(False).genuine_zero is False

    def test_denied_and_error_are_not_zero(self):
        denied = F.denied("Permission denied")
        assert denied.ok is False
        assert denied.value is None
        assert denied.genuine_zero is False
        assert denied.error_type == "AccessDenied"

    def test_categorize(self):
        from psutil.sampling_archive import categorize_field

        assert categorize_field(None) == FieldCategory.MISSING
        assert categorize_field(F.observed(10)) == FieldCategory.NORMAL
        assert categorize_field(F.observed(0)) == FieldCategory.NORMAL_ZERO
        assert categorize_field(F.denied()) == FieldCategory.ACCESS_DENIED
        assert categorize_field(F.failed("NoSuchProcess")) == FieldCategory.EXITED
        assert categorize_field(F.failed("ParseError")) == FieldCategory.FIELD_ERROR


# ---------------------------------------------------------------------------
# Seals and manifest
# ---------------------------------------------------------------------------


class TestSeals:
    def test_seal_digest_verifies_and_detects_tampering(self):
        import hashlib

        window = SamplingWindow("W1")
        window.add(sample("W1", 1.0, 1, 10.0, cpu_total=F.observed(1.0)))
        seal = window.apply_seal(seal_id="s1", issued_at=2.0)
        assert window.is_sealed
        assert window.verify() is True
        expected = hashlib.sha256(window.canonical_payload()).hexdigest()
        assert seal.digest == expected
        assert len(seal.digest) == 64
        assert seal.verify_digest(window.canonical_payload()) is True
        assert seal.verify_digest(canonical_json({"tampered": True})) is False

        tampered = SamplingWindow("W1")
        tampered.add(sample("W1", 1.0, 1, 10.0, cpu_total=F.observed(999.0)))
        tampered._seal = seal
        assert tampered.verify() is False

    def test_seal_covers_exit_records(self):
        window = SamplingWindow("W1")
        window.add(sample("W1", 0.0, 1, 10.0))
        window.add_exit(exit_record("W1", 1.0, 1, created=10.0))
        seal = window.apply_seal()
        assert seal.exit_count == 1
        assert window.verify() is True

    def test_double_seal_rejected(self):
        window = SamplingWindow("W1")
        window.add(sample("W1", 1.0, 1))
        window.apply_seal()
        with pytest.raises(SealedWindowError):
            window.apply_seal()

    def test_sealed_window_refuses_mutation(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 1.0, 1, 10.0))
        archive.seal_window("W1")
        with pytest.raises(SealedWindowError):
            archive.window("W1").add(sample("W1", 2.0, 1, 10.0))

    def test_manifest_verify_all(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 1.0, 1, 10.0))
        archive.ingest(sample("W2", 1.0, 2, 20.0))
        archive.seal_window("W1")
        assert archive.verify_seals() == {"W1": True, "W2": False}
        assert archive.manifest.sealed_window_ids() == ("W1",)
        assert archive.manifest.unsealed_window_ids() == ("W2",)


# ---------------------------------------------------------------------------
# PID reuse: the central contamination bug
# ---------------------------------------------------------------------------


class TestPidReuseSplit:
    def test_same_pid_different_identity_becomes_two_rows(self):
        archive = build_narrative_archive()
        report = archive.build_report()
        old = archive.row(1001, 100.0)
        new = archive.row(1001, 200.0)

        assert old.identity == Identity(1001, 100.0)
        assert new.identity == Identity(1001, 200.0)
        assert len(report.rows_for_pid(1001)) == 2

    def test_old_growth_and_new_memory_are_not_merged(self):
        archive = build_narrative_archive()
        old = archive.row(1001, 100.0)
        new = archive.row(1001, 200.0)

        # Old identity cumulative CPU went 10 -> 21 across its sealed range.
        assert old.cpu_growth.verdict == GrowthVerdict.CONFIRMED
        assert old.cpu_growth.delta_total == pytest.approx(11.0)
        assert old.sealed_cpu_growth.delta_total == pytest.approx(11.0)

        # New identity starts its own cumulative counter at 0 -> 3.
        assert new.cpu_growth.verdict == GrowthVerdict.CONFIRMED
        assert new.cpu_growth.delta_total == pytest.approx(3.0)

        # The new process memory (9100) never lands on the old row and the
        # old last-good memory (1100) never lands on the new row.
        assert new.fields["memory_rss"].value == 9100
        assert new.fields["memory_rss"].category == FieldCategory.NORMAL
        old_mem = old.fields["memory_rss"]
        assert old_mem.category == FieldCategory.EXITED
        assert old_mem.value is None
        old_evidence = [
            archive.evidence(eid).evidence
            for eid in old.evidence_ids
            if eid
        ]
        old_rss_values = [
            item.memory_rss.value
            for item in old_evidence
            if isinstance(item, Sample) and item.memory_rss and item.memory_rss.ok
        ]
        assert 1100 in old_rss_values
        assert 9100 not in old_rss_values

    def test_pid_only_lookup_is_ambiguous_after_reuse(self):
        archive = build_narrative_archive()
        with pytest.raises(AmbiguousIdentityError):
            archive.row(1001)
        assert archive.row(1001, 100.0).pid == 1001
        with pytest.raises(UnknownIdentityError):
            archive.row(1001, 999.0)

    def test_pid_only_evidence_is_provisional_not_merged(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 7, None, cpu_total=F.observed(0.0)))
        archive.ingest(sample("W1", 1.0, 7, None, cpu_total=F.observed(9.0)))
        archive.ingest(sample("W1", 2.0, 7, 55.0, cpu_total=F.observed(1.0)))
        archive.seal_window("W1")
        report = archive.build_report()
        assert len(report.rows_for_pid(7)) == 1
        assert report.rows_for_pid(7)[0].identity.created == 55.0
        assert len(report.provisional_rows) == 1
        provisional = report.provisional_rows[0]
        assert provisional.pid == 7
        assert provisional.cpu_growth.verdict == GrowthVerdict.AMBIGUOUS_IDENTITY
        assert provisional.cpu_growth.delta_total is None


# ---------------------------------------------------------------------------
# Outcome separation
# ---------------------------------------------------------------------------


class TestOutcomeSeparation:
    def test_access_denied_is_distinct_from_zero(self):
        archive = build_narrative_archive()
        denied_row = archive.row(1002, 300.0)
        field = denied_row.fields["memory_rss"]
        assert field.category == FieldCategory.ACCESS_DENIED
        assert field.value is None
        assert field.error_type == "AccessDenied"
        table = archive.table()
        denied_table_row = next(r for r in table if r.get("pid") == 1002)
        assert denied_table_row["memory_rss"] is None
        assert denied_table_row["memory_rss__category"] == "access_denied"

    def test_normal_zero_field_and_zero_growth(self):
        archive = build_narrative_archive()
        zero_mem = archive.row(1004, 500.0)
        assert zero_mem.fields["memory_rss"].category == FieldCategory.NORMAL_ZERO
        assert zero_mem.fields["memory_rss"].value == 0

        zero_cpu = archive.row(1003, 400.0)
        assert zero_cpu.cpu_growth.verdict == GrowthVerdict.NORMAL_ZERO
        assert zero_cpu.cpu_growth.delta_total == 0
        assert zero_cpu.cpu_growth.provable is True

    def test_counter_regression_is_anomaly(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 9, 1.0, cpu_total=F.observed(100.0)))
        archive.ingest(sample("W1", 10.0, 9, 1.0, cpu_total=F.observed(40.0)))
        archive.seal_window("W1")
        row = archive.row(9, 1.0)
        assert row.cpu_growth.verdict == GrowthVerdict.ANOMALY
        assert row.cpu_growth.delta_total == -60
        assert "regressed" in row.cpu_growth.reason

    def test_missing_cpu_evidence_is_missing_not_zero(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 9, 1.0, memory_rss=F.observed(10)))
        archive.ingest(sample("W1", 10.0, 9, 1.0, memory_rss=F.observed(12)))
        archive.seal_window("W1")
        row = archive.row(9, 1.0)
        assert row.cpu_growth.verdict == GrowthVerdict.MISSING_EVIDENCE
        assert row.cpu_growth.delta_total is None

    def test_denied_cpu_growth_verdict(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 9, 1.0, cpu_user=F.observed(1.0),
                              cpu_system=F.observed(0.1)))
        archive.ingest(sample("W1", 10.0, 9, 1.0, cpu_user=F.denied(),
                              cpu_system=F.observed(0.2)))
        archive.seal_window("W1")
        row = archive.row(9, 1.0)
        assert row.cpu_growth.verdict == GrowthVerdict.ACCESS_DENIED
        assert row.cpu_growth.delta_system == pytest.approx(0.1)
        assert row.cpu_growth.delta_user is None

    def test_user_system_combination(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 9, 1.0,
                              cpu_user=F.observed(1.0), cpu_system=F.observed(2.0)))
        archive.ingest(sample("W1", 10.0, 9, 1.0,
                              cpu_user=F.observed(4.0), cpu_system=F.observed(5.0)))
        archive.seal_window("W1")
        growth = archive.row(9, 1.0).cpu_growth
        assert growth.delta_user == pytest.approx(3.0)
        assert growth.delta_system == pytest.approx(3.0)
        assert growth.delta_total == pytest.approx(6.0)
        assert growth.elapsed == 10.0
        assert growth.utilization == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# Seal gate on continuous results
# ---------------------------------------------------------------------------


class TestSealGate:
    def test_unsealed_endpoints_do_not_form_continuous_result(self):
        archive = build_narrative_archive()
        row = archive.row(1005, 600.0)
        assert row.cpu_growth.verdict == GrowthVerdict.UNPROVABLE
        assert row.cpu_growth.delta_total is None
        assert row.cpu_growth.start_sealed is False
        assert row.cpu_growth.end_sealed is False
        assert row.sealed_cpu_growth is None

    def test_sealing_the_window_makes_growth_provable(self):
        archive = ProcessArchive()
        archive.ingest(sample("W3", 40.0, 1005, 600.0, cpu_total=F.observed(0.0)))
        archive.ingest(sample("W3", 50.0, 1005, 600.0, cpu_total=F.observed(5.0)))
        assert archive.row(1005, 600.0).cpu_growth.verdict == GrowthVerdict.UNPROVABLE
        archive.seal_window("W3", issued_at=51.0)
        growth = archive.row(1005, 600.0).cpu_growth
        assert growth.verdict == GrowthVerdict.CONFIRMED
        assert growth.delta_total == 5.0

    def test_growth_across_two_sealed_windows(self):
        archive = ProcessArchive()
        archive.ingest(sample("WA", 0.0, 1, 10.0, cpu_total=F.observed(0.0)))
        archive.seal_window("WA")
        archive.ingest(sample("WB", 10.0, 1, 10.0, cpu_total=F.observed(7.0)))
        archive.seal_window("WB")
        growth = archive.row(1, 10.0).cpu_growth
        assert growth.start_window_id == "WA"
        assert growth.end_window_id == "WB"
        assert growth.verdict == GrowthVerdict.CONFIRMED
        assert growth.delta_total == 7.0

    def test_one_unsealed_endpoint_blocks_interval(self):
        archive = ProcessArchive()
        archive.ingest(sample("WA", 0.0, 1, 10.0, cpu_total=F.observed(0.0)))
        archive.seal_window("WA")
        archive.ingest(sample("WB", 10.0, 1, 10.0, cpu_total=F.observed(7.0)))
        # WB left unsealed
        growth = archive.row(1, 10.0).cpu_growth
        assert growth.verdict == GrowthVerdict.UNPROVABLE
        assert growth.start_sealed is True
        assert growth.end_sealed is False


# ---------------------------------------------------------------------------
# Versions and late evidence
# ---------------------------------------------------------------------------


class TestVersionsAndLateEvidence:
    def test_late_evidence_enters_only_next_version(self):
        archive = build_narrative_archive()
        v1 = archive.publish_version("batch-1")
        assert isinstance(v1, ArchiveVersion)
        assert v1.number == 1

        late_sample = sample(
            "W1", 11.0, 1001, 100.0,
            memory_vms=F.observed(7777), evidence_id="late-vms-1",
        )
        late_id = archive.receive_late(late_sample)

        assert len(archive.late_records()) == 1
        assert late_id == "late-vms-1"
        # The frozen v1 report is untouched and lacks the late evidence.
        assert not any(late_id in row.evidence_ids for row in v1.report.rows)
        assert not any(
            late_id in row.evidence_ids
            for row in archive.version_report(1).rows
        )
        # Live report still holds late evidence out.
        assert archive.row(1001, 100.0).fields["memory_vms"].category == (
            FieldCategory.MISSING
        )
        # Explicit inclusion sees it.
        included = archive.build_report(include_late=True)
        old = included.row_for(1001, 100.0)
        assert old.fields["memory_vms"].value == 7777
        assert old.fields["memory_vms"].category == FieldCategory.NORMAL

        v2 = archive.publish_version("batch-2")
        assert v2.number == 2
        assert any(late_id in row.evidence_ids for row in v2.report.rows)
        # Version 1 remains reproducible and unchanged.
        assert not any(
            late_id in row.evidence_ids
            for row in archive.version_report(1).rows
        )
        assert [version.number for version in archive.versions] == [1, 2]

    def test_ingest_into_sealed_window_is_auto_late(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 1, 10.0, cpu_total=F.observed(0.0)))
        seal = archive.seal_window("W1")
        late_id = archive.ingest(
            sample("W1", 5.0, 1, 10.0, cpu_total=F.observed(5.0))
        )
        record = archive.evidence(late_id)
        assert record.late is True
        # Sealed roster stays frozen at one sample and its digest still verifies.
        window = archive.window("W1")
        assert window.sample_count == 1
        assert window.seal.digest == seal.digest
        assert archive.verify_window("W1") is True
        # Live report has only the single sealed endpoint: no interval yet.
        assert archive.row(1, 10.0).cpu_growth is None
        # Even when late evidence is included for the next version, its
        # endpoint is outside the original seal roster and stays uncertified.
        included = archive.build_report(include_late=True)
        growth = included.row_for(1, 10.0).cpu_growth
        assert growth.verdict == GrowthVerdict.UNPROVABLE
        assert growth.delta_total is None
        assert growth.end_sealed is False

    def test_duplicate_evidence_id_rejected(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 1, 10.0, evidence_id="dup"))
        with pytest.raises(Exception):
            archive.ingest(sample("W1", 1.0, 1, 10.0, evidence_id="dup"))


# ---------------------------------------------------------------------------
# Parent / child relations under inheritance and PID reuse
# ---------------------------------------------------------------------------


class TestParentEdges:
    def test_direct_parent_identity_corroborated(self):
        archive = ProcessArchive()
        archive.ingest(sample(
            "W1", 0.0, 10, 100.0, ppid=20, ppid_created=200.0
        ))
        archive.seal_window("W1")
        row = archive.row(10, 100.0)
        assert len(row.parent_edges) == 1
        edge = row.parent_edges[0]
        assert edge.verdict == EdgeVerdict.CONFIRMED
        assert edge.parent == Identity(20, 200.0)

    def test_pid_only_parent_resolves_to_single_identity(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 20, 200.0, status=F.observed("running")))
        archive.ingest(sample("W1", 0.0, 10, 100.0, ppid=20))
        archive.seal_window("W1")
        child = archive.row(10, 100.0)
        edge = child.parent_edges[0]
        assert edge.verdict == EdgeVerdict.PID_ONLY
        assert edge.parent == Identity(20, 200.0)
        assert edge.parent_in_archive is True

    def test_reused_parent_pid_is_ambiguous_not_merged(self):
        archive = ProcessArchive()
        # Old parent identity and its exit.
        archive.ingest(sample("W1", 0.0, 20, 200.0))
        archive.record_exit("W1", 1.0, 20, created=200.0)
        archive.seal_window("W1")
        # New parent reuses PID 20.
        archive.ingest(sample("W2", 2.0, 20, 201.0))
        # Child only knows ppid=20, no parent creation time.
        archive.ingest(sample("W2", 2.0, 10, 100.0, ppid=20))
        archive.seal_window("W2")
        child = archive.row(10, 100.0)
        edge = child.parent_edges[0]
        assert edge.verdict == EdgeVerdict.AMBIGUOUS
        assert edge.parent is None
        assert "reused" in edge.reason

    def test_reparenting_and_parent_reuse_produce_separate_edges(self):
        archive = build_narrative_archive()
        child = archive.row(4001, 4000.0)
        assert len(child.parent_edges) == 2
        by_parent = {
            edge.parent.key if edge.parent else ("pid", edge.parent_pid): edge
            for edge in child.parent_edges
        }
        old_edge = by_parent[(3001, 3000.0)]
        init_edge = by_parent[(1, 1.0)]
        assert old_edge.verdict == EdgeVerdict.CONFIRMED
        assert init_edge.verdict == EdgeVerdict.CONFIRMED
        assert old_edge.reparented is True
        assert init_edge.reparented is True
        assert old_edge.valid_from == 0.0
        assert old_edge.valid_to == 10.0
        # The reused PID-3001 newcomer identity is never the child's parent.
        new_parent_row = archive.row(3001, 3100.0)
        assert new_parent_row is not None
        assert all(
            edge.parent != Identity(3001, 3100.0)
            for edge in child.parent_edges
        )
        report = archive.build_report()
        assert len(report.parent_edges) >= 4


# ---------------------------------------------------------------------------
# Exit handling
# ---------------------------------------------------------------------------


class TestExits:
    def test_confirmed_exit_marks_row_exited(self):
        archive = build_narrative_archive()
        old = archive.row(1001, 100.0)
        assert old.lifecycle.value == "exited"
        assert old.exit_notice is not None
        assert old.exit_notice.attribution == "confirmed"
        assert old.exit_notice.attributed_identity == Identity(1001, 100.0)

    def test_pid_only_exit_attributed_by_time_order(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 7, 100.0, status=F.observed("running")))
        archive.ingest(sample("W1", 10.0, 7, 100.0, status=F.observed("sleeping")))
        archive.record_exit("W1", 12.0, 7)
        archive.seal_window("W1")
        report = archive.build_report()
        notice = next(n for n in report.exit_notices if n.exit_record.pid == 7)
        assert notice.attribution == "time_order"
        assert notice.attributed_identity == Identity(7, 100.0)
        assert archive.row(7, 100.0).lifecycle.value == "exited"

    def test_ambiguous_pid_only_exit_left_unresolved(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 7, 100.0))
        archive.record_exit("W1", 5.0, 7, created=100.0)
        archive.ingest(sample("W2", 6.0, 7, 200.0))
        archive.record_exit("W2", 7.0, 7)
        archive.seal_window("W1")
        archive.seal_window("W2")
        report = archive.build_report()
        ambiguous = [
            n for n in report.exit_notices
            if n.exit_record.ts == 7.0 and n.attribution == "unresolved"
        ]
        assert len(ambiguous) == 1


# ---------------------------------------------------------------------------
# Long batches: archive grows, pending stays bounded
# ---------------------------------------------------------------------------


class TestLongBatchAndPending:
    def test_archive_grows_while_pending_tracks_unsealed_identities(self, tmp_path):
        store = JsonlEvidenceStore(tmp_path / "long-batch.jsonl")
        archive = ProcessArchive(store=store, clock=lambda: 0.0)
        windows = 120
        identities_per_window = 25
        max_active_seen = 0

        for window_index in range(windows):
            window_id = f"W{window_index:04d}"
            for identity_index in range(identities_per_window):
                pid = 10_000 + window_index * 100 + identity_index
                created = 200_000 + window_index * 100 + identity_index
                archive.ingest(sample(
                    window_id,
                    float(identity_index),
                    pid,
                    float(created),
                    cpu_total=F.observed(float(identity_index)),
                ))
                stats = archive.pending_stats()
                max_active_seen = max(max_active_seen, stats.active_identities)
                assert stats.active_identities <= identities_per_window
            archive.seal_window(window_id)
            assert archive.pending_stats().active_identities == 0

        total = windows * identities_per_window
        assert len(archive) == total
        assert len(store) == total
        assert archive.pending_stats().pending_total == 0
        report = archive.build_report()
        assert report.stats.confirmed_identities == total
        assert report.stats.sealed_windows == windows
        assert os.path.getsize(tmp_path / "long-batch.jsonl") > 0

    def test_pending_count_matches_unsealed_active_identities(self):
        archive = ProcessArchive()
        for window_id, pid, created in (
            ("U1", 1, 10.0), ("U1", 2, 20.0),
            ("U2", 3, 30.0), ("U2", 4, 40.0),
            ("S1", 5, 50.0), ("S1", 6, 60.0),
        ):
            archive.ingest(sample(window_id, 0.0, pid, created))
        archive.seal_window("S1")
        stats = archive.pending_stats()
        assert stats.active_identities == 4
        view = archive.pending_view()
        assert {identity.pid for identity in view.active_identities} == {1, 2, 3, 4}

        archive.seal_window("U1")
        assert archive.pending_stats().active_identities == 2
        archive.seal_window("U2")
        assert archive.pending_stats().active_identities == 0

    def test_unresolved_pid_fragments_are_counted(self):
        archive = ProcessArchive()
        archive.ingest(sample("W1", 0.0, 9, None))
        archive.ingest(sample("W1", 1.0, 9, None))
        stats = archive.pending_stats()
        assert stats.unresolved_items == 2
        assert stats.active_identities == 0


# ---------------------------------------------------------------------------
# Provenance, serialization and one-shot helper
# ---------------------------------------------------------------------------


class TestProvenanceAndSerialization:
    def test_every_field_carries_evidence_and_seal_provenance(self):
        archive = build_narrative_archive()
        row = archive.row(1001, 200.0)
        memory = row.fields["memory_rss"]
        assert memory.evidence_id is not None
        assert memory.window_id == "W2"
        assert memory.sealed is True
        record = archive.evidence(memory.evidence_id)
        assert isinstance(record.evidence, Sample)
        assert record.evidence.memory_rss.value == 9100

    def test_report_is_json_serializable(self):
        archive = build_narrative_archive()
        payload = archive.build_report().to_dict()
        encoded = json.dumps(payload, ensure_ascii=False)
        assert "1001@100.0" in encoded or "1001" in encoded
        json.loads(encoded)

    def test_archive_samples_oneshot(self):
        samples = [
            sample("W1", 0.0, 1, 10.0, cpu_total=F.observed(0.0)),
            sample("W1", 5.0, 1, 10.0, cpu_total=F.observed(2.5)),
        ]
        report = archive_samples(samples, seals=["W1"])
        assert report.stats.sealed_windows == 1
        row = report.row_for(1, 10.0)
        assert row.cpu_growth.verdict == GrowthVerdict.CONFIRMED
        assert row.cpu_growth.delta_total == pytest.approx(2.5)

    def test_jsonl_store_roundtrip(self, tmp_path):
        path = tmp_path / "ev.jsonl"
        store = JsonlEvidenceStore(path)
        archive = ProcessArchive(store=store)
        archive.ingest(sample("W1", 1.0, 1, 10.0, cpu_total=F.observed(1.0)))
        archive.ingest(exit_record("W1", 2.0, 1, created=10.0))
        loaded = JsonlEvidenceStore(path).load()
        assert len(loaded) == 2
        from psutil.sampling_archive import StoredRecord

        records = [StoredRecord.from_log_dict(item) for item in loaded]
        assert records[0].kind == "sample"
        assert records[1].kind == "exit"
        assert isinstance(records[1].evidence, ExitRecord)


# ---------------------------------------------------------------------------
# psutil adapter with a duck-typed process
# ---------------------------------------------------------------------------


class FakeCpuTimes:
    def __init__(self, user, system):
        self.user = user
        self.system = system


class FakeMemoryInfo:
    def __init__(self, rss, vms=None):
        self.rss = rss
        self.vms = vms


class FakeProcess:
    def __init__(self, pid, *, created=123.0, cpu=(1.0, 0.2),
                 memory=(4096, 8192), ppid=1, status="running",
                 memory_error=None, cpu_error=None, create_error=None):
        self.pid = pid
        self._created = created
        self._cpu = cpu
        self._memory = memory
        self._ppid = ppid
        self._status = status
        self._memory_error = memory_error
        self._cpu_error = cpu_error
        self._create_error = create_error

    def create_time(self):
        if self._create_error is not None:
            raise self._create_error
        return self._created

    def cpu_times(self):
        if self._cpu_error is not None:
            raise self._cpu_error
        return FakeCpuTimes(*self._cpu)

    def memory_info(self):
        if self._memory_error is not None:
            raise self._memory_error
        return FakeMemoryInfo(*self._memory)

    def ppid(self):
        return self._ppid

    def status(self):
        return self._status


class TestPsutilAdapter:
    def test_happy_path_maps_fields(self):
        proc = FakeProcess(4242, created=999.0, cpu=(3.5, 0.5),
                           memory=(2**20, 4 * 2**20), ppid=7, status="sleeping")
        observed = sample_from_process(
            proc, "W1", ts=10.0, resolve_parent_created=False
        )
        assert observed.pid == 4242
        assert observed.created == 999.0
        assert observed.cpu_user.value == pytest.approx(3.5)
        assert observed.cpu_system.value == pytest.approx(0.5)
        assert observed.memory_rss.value == 2**20
        assert observed.memory_vms.value == 4 * 2**20
        assert observed.ppid == 7
        assert observed.status.value == "sleeping"
        assert observed.gone is False

    def test_access_denied_on_memory_is_captured_not_zero(self):
        proc = FakeProcess(
            4242,
            memory_error=psutil.AccessDenied(pid=4242, msg="denied"),
        )
        observed = sample_from_process(
            proc, "W1", ts=1.0, resolve_parent_created=False
        )
        assert observed.memory_rss.ok is False
        assert observed.memory_rss.error_type == "AccessDenied"
        assert observed.memory_rss.value is None
        assert observed.cpu_user.ok is True

    def test_exit_mid_read_marks_sample_gone(self):
        proc = FakeProcess(
            4242,
            memory_error=psutil.NoSuchProcess(4242),
            cpu=(2.0, 0.1),
        )
        observed = sample_from_process(
            proc, "W1", ts=1.0, resolve_parent_created=False
        )
        assert observed.gone is True
        assert observed.memory_rss.error_type == "NoSuchProcess"
        assert observed.cpu_user.value == pytest.approx(2.0)

        archive = ProcessArchive()
        archive.ingest(observed)
        archive.seal_window("W1")
        row = archive.row(4242, 123.0)
        assert row.lifecycle.value == "exited"
        assert row.fields["memory_rss"].category == FieldCategory.EXITED

    def test_real_current_process_samples(self):
        observed = sample_from_process(
            psutil.Process(os.getpid()), "LIVE",
            resolve_parent_created=False,
        )
        assert observed.pid == os.getpid()
        assert observed.created is not None
        assert observed.cpu_user is not None and observed.cpu_user.ok
        assert observed.memory_rss is not None and observed.memory_rss.ok
        assert observed.memory_rss.value > 0
        assert observed.status is not None and observed.status.ok


# ---------------------------------------------------------------------------
# Compatibility shim modules at repository root
# ---------------------------------------------------------------------------


class TestRootShims:
    @pytest.mark.parametrize("module_name", ["process_archive", "sampling_archive"])
    def test_root_shim_reexports_core(self, module_name):
        path = os.path.join(REPO_ROOT, f"{module_name}.py")
        assert os.path.exists(path)
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        assert module.ProcessArchive is ProcessArchive
        assert module.Sample is Sample
        assert module.Seal is not None


# ---------------------------------------------------------------------------
# The complete narrative as one acceptance scenario
# ---------------------------------------------------------------------------


class TestNarrativeAcceptance:
    def test_each_confirmed_evidence_item_is_separately_verifiable(self):
        archive = build_narrative_archive()
        report = archive.build_report()

        assert archive.verify_seals() == {"W1": True, "W2": True, "W3": False}

        old = archive.row(1001, 100.0)
        new = archive.row(1001, 200.0)
        assert old.lifecycle.value == "exited"
        assert new.lifecycle.value == "running"

        # Four separated outcome classes are all present in the report.
        categories = {
            field.category.value
            for row in report.rows
            for field in row.fields.values()
        }
        assert "access_denied" in categories
        assert "normal_zero" in categories
        assert "exited" in categories
        assert "missing" in categories

        # Every certified growth segment references sealed endpoints.
        for growth in report.cpu_segments:
            if growth.verdict in (GrowthVerdict.CONFIRMED, GrowthVerdict.NORMAL_ZERO):
                assert growth.start_sealed and growth.end_sealed

        # Each evidence id can be fetched and each seal verified.
        for row in report.rows:
            for evidence_id in row.evidence_ids:
                record = archive.evidence(evidence_id)
                assert record.evidence is not None
        for window_id in ("W1", "W2"):
            window = archive.window(window_id)
            assert window.seal is not None
            assert window.verify() is True

        # Pending hot state only holds the unsealed W3 identity.
        assert archive.pending_stats().active_identities == 1
        assert archive.pending_view().active_identities[0].pid == 1005

        # Long-batch archive accounting is independent of the scenario size.
        assert len(archive) == 19
