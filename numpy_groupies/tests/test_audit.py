"""The versioned group-peak audit of the numpy backend.

The audit is a stateful, signable book over sharded inspection readings:
every reading carries its original row, bin and value, shards may overlap,
and the books answer the peak, the distinct orders reaching it and the
earliest tied row per bin, with explicit empty and conflict-suspended
marks.  These tests pin the whole lifecycle - ingestion, signing, approved
corrections, reopenable old versions and the exact uint64 integers behind it.
"""

import numpy as np
import pytest

from numpy_groupies import npg_numpy
from numpy_groupies.npg_numpy import EMPTY, SUSPENDED, VALID, BinAudit, GroupPeakAudit

BIG1 = 9007199254740992
BIG2 = 9007199254740993
PREVIOUS = BIG1 - 5


def _open_books() -> GroupPeakAudit:
    """The canonical small sample: bin A holds rows 7 and 88 at the larger
    uint64 value and row 5 at the previous one; row 88 is redelivered
    verbatim in a second, overlapping shard."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([7, 88, 5]),
        bins=np.array([0, 0, 0]),
        values=np.array([BIG2, BIG2, PREVIOUS], dtype=np.uint64),
        shards="shard-1",
    )
    audit.ingest(
        rows=np.array([88]),
        bins=np.array([0]),
        values=np.array([BIG2], dtype=np.uint64),
        shards="shard-2",
    )
    return audit


def test_first_signing_reports_peak_tie_and_earliest_row():
    """The initial signing keeps the two tied orders and points at row 7."""
    audit = _open_books()
    assert audit.version == 0
    version = audit.sign()
    verdict = audit.query(0)

    assert version == 1
    assert verdict.status == VALID
    assert verdict.peak == BIG2
    assert isinstance(verdict.peak, int)
    assert verdict.distinct_orders == 2
    assert verdict.representative_row == 7
    assert verdict.evidence is None


def test_overlapping_identical_redelivery_is_counted_once():
    """Row 88 arrives twice with the same material and value: one order, not
    two, and one extra shard changes nothing about the verdict."""
    audit = _open_books()
    audit.sign()
    verdict = audit.query(0)
    assert verdict.distinct_orders == 2

    rows = audit.report().rows
    assert sum(1 for entry in rows if entry[0] == 88) == 1


def test_uint64_values_keep_exact_integers():
    """The two values float64 cannot tell apart stay ordered, and the verdict
    carries the actual integer rather than a rounded float."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([1, 2]),
        bins=np.array([0, 0]),
        values=np.array([BIG1, BIG2], dtype=np.uint64),
    )
    audit.sign()
    verdict = audit.query(0)
    assert verdict.peak == BIG2
    assert str(verdict.peak) == "9007199254740993"
    assert float(BIG1) == float(BIG2)  # the float64 view would hide the gap


def test_move_and_revocation_redo_only_affected_bins():
    """In version 2 row 7 moves to B and row 88 is revoked: A falls back to
    the previous value, B's peak points back at row 7, and the frozen
    version 1 still holds the original peak."""
    audit = _open_books()
    audit.sign()
    untouched = audit.query(0)

    audit.correct(7, bin_id=1)
    assert audit.revoke(88) is True
    audit.sign()

    bin_a = audit.query(0)
    bin_b = audit.query(1)
    assert bin_a.status == VALID
    assert bin_a.peak == PREVIOUS
    assert bin_a.representative_row == 5
    assert bin_b.status == VALID
    assert bin_b.peak == BIG2
    assert bin_b.representative_row == 7

    # the old version is reopened by its original rows, not recomputed
    old_a = audit.query(0, version=1)
    assert old_a.peak == BIG2
    assert old_a.representative_row == 7
    assert old_a is untouched

    report_v1 = audit.report(1)
    assert report_v1.find_row(88) == (88, 0, 0, BIG2)
    assert report_v1.find_row(7) == (7, 0, 0, BIG2)
    report_v2 = audit.report(2)
    assert report_v2.find_row(88) is None
    assert report_v2.find_row(7) == (7, 0, 1, BIG2)


def test_unaffected_bins_keep_their_frozen_verdict():
    """Settling one order never rescans the warehouse: the verdicts of the
    bins the credentials do not touch are the very same frozen objects."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([1, 2, 3]),
        bins=np.array([0, 1, 2]),
        values=np.array([10, 20, 30], dtype=np.uint64),
    )
    audit.sign()
    frozen_b, frozen_c = audit.query(1), audit.query(2)

    audit.correct(1, value=11)
    audit.sign()

    assert audit.query(1) is frozen_b
    assert audit.query(2) is frozen_c
    assert audit.query(0).peak == 11


def test_replaying_a_revocation_is_a_noop():
    """The same revocation against the same signing does not queue twice."""
    audit = _open_books()
    audit.sign()
    assert audit.revoke(88) is True
    assert audit.revoke(88) is False
    audit.sign()
    assert audit.revoke(88) is False


def test_unapproved_patch_cannot_restore_a_revoked_row():
    """A raw shard attempting to bring signed-and-revoked row 88 back is
    refused and cannot bypass the signed revocation."""
    audit = _open_books()
    audit.sign()
    audit.correct(7, bin_id=1)
    audit.revoke(88)
    audit.sign()
    assert audit.query(0).peak == PREVIOUS

    with pytest.raises(ValueError, match="revoked in a signed version"):
        audit.ingest(
            rows=np.array([88]),
            bins=np.array([0]),
            values=np.array([BIG2], dtype=np.uint64),
            shards="rogue-patch",
        )
    assert audit.query(0).peak == PREVIOUS


def test_approved_credential_restores_a_revoked_row():
    """A later credential naming the original row may restore it; the old
    versions keep their own state."""
    audit = _open_books()
    audit.sign()
    audit.revoke(88)
    audit.sign()
    assert audit.report(2).find_row(88) is None

    audit.correct(88, value=BIG2, bin_id=0)
    audit.sign()
    assert audit.report(3).find_row(88) == (88, 0, 0, BIG2)
    assert audit.query(0).peak == BIG2
    assert audit.report(2).find_row(88) is None
    assert audit.report(1).find_row(88) == (88, 0, 0, BIG2)


def test_raw_shard_cannot_correct_a_settled_row():
    """After a signing only an approved credential can change a row; a raw
    redelivery with another value is refused."""
    audit = _open_books()
    audit.sign()
    with pytest.raises(ValueError, match="settled in version 1"):
        audit.ingest(
            rows=np.array([7]),
            bins=np.array([0]),
            values=np.array([BIG1], dtype=np.uint64),
        )


def test_identical_redelivery_of_a_signed_row_stays_idempotent():
    """Repeating a signed reading exactly, in an overlapping shard, needs no
    credential and changes nothing."""
    audit = _open_books()
    audit.sign()
    audit.ingest(
        rows=np.array([7]),
        bins=np.array([0]),
        values=np.array([BIG2], dtype=np.uint64),
        shards="shard-3",
    )
    with pytest.raises(ValueError, match="nothing pending to sign"):
        audit.sign()


def test_conflict_suspends_the_bin_with_two_pieces_of_evidence():
    """One row with two values and no credential suspends the bin even though
    the conflicting value is not the maximum of its shard; the evidence
    carries both values and the actual shards behind each occurrence."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([1, 1, 2]),
        bins=np.array([0, 0, 0]),
        values=np.array([100, 99, 1000], dtype=np.uint64),
        shards=("s1", "s2", "s1"),
    )
    audit.sign()
    verdict = audit.query(0)

    assert verdict.status == SUSPENDED
    assert verdict.peak is None
    assert verdict.distinct_orders is None
    assert verdict.representative_row is None
    assert verdict.evidence is not None
    by_value = {side.value: side for side in verdict.evidence}
    assert set(by_value) == {99, 100}
    assert by_value[99].occurrences[0].shard == "s2"
    assert by_value[100].occurrences[0].shard == "s1"
    assert all(side.row == 1 and side.material == 0 for side in verdict.evidence)


def test_conflict_across_two_bins_suspends_both():
    """The same row delivered to two bins with two values suspends each bin
    named by either side."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([10], dtype=np.uint64))
    audit.ingest(rows=np.array([1]), bins=np.array([1]), values=np.array([11], dtype=np.uint64))
    audit.sign()
    assert audit.query(0).status == SUSPENDED
    assert audit.query(1).status == SUSPENDED


def test_approved_correction_clears_a_conflict():
    """A credential on the conflicting row lifts the suspension at the next
    signing, and the bin is recomputed through the ordinary peak path."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1, 1]), bins=np.array([0, 0]), values=np.array([100, 99], dtype=np.uint64))
    audit.sign()
    assert audit.query(0).status == SUSPENDED

    audit.correct(1, value=120)
    audit.sign()
    verdict = audit.query(0)
    assert verdict.status == VALID
    assert verdict.peak == 120
    assert verdict.evidence is None


def test_bin_with_no_valid_reading_is_marked_empty():
    """Revoking every reading of a bin leaves an explicit empty mark, not a
    stale peak or a fill value masquerading as one."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([1, 2]),
        bins=np.array([0, 1]),
        values=np.array([10, 20], dtype=np.uint64),
    )
    audit.sign()
    audit.revoke(1)
    audit.sign()

    verdict = audit.query(0)
    assert verdict.status == EMPTY
    assert verdict.peak is None
    assert verdict.distinct_orders is None
    assert verdict.representative_row is None
    assert audit.query(1).peak == 20


def test_distinct_orders_separate_materials_and_tie_break_on_row():
    """The same row with two materials counts as two orders, and the earliest
    original row (then the smallest material) represents the tie."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([9, 9, 7]),
        bins=np.array([0, 0, 0]),
        values=np.array([5, 5, 5], dtype=np.uint64),
        materials=np.array([0, 1, 0]),
    )
    audit.sign()
    verdict = audit.query(0)
    assert verdict.peak == 5
    assert verdict.distinct_orders == 3
    assert verdict.representative_row == 7


def test_verdict_is_independent_of_input_order():
    """Shuffling the shard deliveries changes neither the peak nor the
    representative: the earliest original row wins regardless of the
    position it arrived at."""

    def build(order: tuple[int, ...]) -> BinAudit:
        rows = np.array([88, 7, 5])[list(order)]
        bins = np.array([0, 0, 0])[list(order)]
        values = np.array([BIG2, BIG2, PREVIOUS], dtype=np.uint64)[list(order)]
        audit = GroupPeakAudit()
        audit.ingest(rows=rows, bins=bins, values=values)
        audit.sign()
        return audit.query(0)

    first = build((0, 1, 2))
    shuffled = build((2, 0, 1))
    assert (first.peak, first.distinct_orders, first.representative_row) == (
        shuffled.peak,
        shuffled.distinct_orders,
        shuffled.representative_row,
    )
    assert shuffled.representative_row == 7


def test_original_argmax_still_returns_input_positions():
    """The audit sits beside the existing reductions: argmax still answers
    with the first input position of the maximum, uint64 ordering included."""
    group_idx = np.array([0, 0, 0, 1])
    values = np.array([BIG1, BIG2, BIG2, BIG1], dtype=np.uint64)
    positions = npg_numpy.aggregate(group_idx, values, func="argmax", fill_value=-1)
    np.testing.assert_array_equal(positions, np.array([1, 3]))


def test_query_and_report_guard_their_versions():
    """No verdicts before the first signing; unknown bins and versions say
    so instead of inventing an answer."""
    audit = GroupPeakAudit()
    with pytest.raises(ValueError, match="no signed version"):
        audit.query()
    with pytest.raises(ValueError, match="no signed version"):
        audit.report()

    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([1], dtype=np.uint64))
    audit.sign()
    with pytest.raises(ValueError, match="unknown"):
        audit.query(9)
    with pytest.raises(ValueError, match="version 7"):
        audit.query(0, version=7)
    with pytest.raises(ValueError, match="nothing pending"):
        audit.sign()


def test_validation_refuses_bad_shapes_and_dtypes():
    """The books only accept aligned 1-D integer columns of one value dtype."""
    audit = GroupPeakAudit()
    with pytest.raises(ValueError, match="same length"):
        audit.ingest(rows=np.array([1, 2]), bins=np.array([0]), values=np.array([1, 2], dtype=np.uint64))
    with pytest.raises(ValueError, match="integer readings"):
        audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([1.0]))
    with pytest.raises(ValueError, match="non-negative"):
        audit.ingest(rows=np.array([-1]), bins=np.array([0]), values=np.array([1], dtype=np.uint64))

    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([1], dtype=np.uint64))
    with pytest.raises(ValueError, match="value dtype"):
        audit.ingest(rows=np.array([2]), bins=np.array([0]), values=np.array([2], dtype=np.int64))


def test_credentials_require_a_signing_and_known_rows():
    """Corrections and revocations belong to the signed phase and name an
    original row the books know."""
    audit = GroupPeakAudit()
    with pytest.raises(ValueError, match="before the first signing"):
        audit.correct(1, value=2)
    with pytest.raises(ValueError, match="before the first signing"):
        audit.revoke(1)

    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([1], dtype=np.uint64))
    audit.sign()
    with pytest.raises(ValueError, match="unknown"):
        audit.correct(9, value=2)
    with pytest.raises(ValueError, match="unknown"):
        audit.revoke(9)
    with pytest.raises(ValueError, match="new value, a new bin, or both"):
        audit.correct(1)


def test_query_all_bins_returns_every_known_bin():
    """The bin-less query hands out the verdict of every bin of the version,
    including the empty and suspended ones."""
    audit = GroupPeakAudit()
    audit.ingest(
        rows=np.array([1, 2]),
        bins=np.array([0, 1]),
        values=np.array([10, 20], dtype=np.uint64),
    )
    audit.sign()
    audit.revoke(1)
    audit.sign()
    verdicts = audit.query()
    assert set(verdicts) == {0, 1}
    assert verdicts[0].status == EMPTY
    assert verdicts[1].status == VALID


def test_late_shard_adds_a_new_row_between_signings():
    """A previously unseen row delivered between two signings is an ordinary
    addition, journaled with no old side."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([10], dtype=np.uint64))
    audit.sign()
    audit.ingest(rows=np.array([2]), bins=np.array([0]), values=np.array([12], dtype=np.uint64))
    audit.sign()
    assert audit.query(0).peak == 12
    assert audit.query(0, version=1).peak == 10
    assert audit.report(2).find_row(2) == (2, 0, 0, 12)


def test_same_value_two_bins_is_still_a_conflict():
    """One row delivered to two bins with the same value cannot quietly pick a
    bin: it is an uncredentialed disagreement about where the order lives."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([10], dtype=np.uint64))
    audit.ingest(rows=np.array([1]), bins=np.array([1]), values=np.array([10], dtype=np.uint64))
    audit.sign()
    for bin_id in (0, 1):
        verdict = audit.query(bin_id)
        assert verdict.status == SUSPENDED
        assert {side.value for side in verdict.evidence} == {10}


def test_two_conflicting_rows_keep_one_bin_suspended():
    """A bin with two conflicting rows carries four evidence sides and stays
    suspended until both rows are settled."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1, 1]), bins=np.array([0, 0]), values=np.array([10, 11], dtype=np.uint64))
    audit.ingest(rows=np.array([2, 2]), bins=np.array([0, 0]), values=np.array([20, 21], dtype=np.uint64))
    audit.sign()
    verdict = audit.query(0)
    assert verdict.status == SUSPENDED
    assert len(verdict.evidence) == 4
    assert {side.row for side in verdict.evidence} == {1, 2}

    audit.correct(1, value=30)
    audit.sign()
    assert audit.query(0).status == SUSPENDED

    audit.correct(2, value=40)
    audit.sign()
    settled = audit.query(0)
    assert settled.status == VALID
    assert settled.peak == 40


def test_repeated_credentials_before_signing_merge_into_one():
    """Correcting the same row twice queues one final credential, and the
    signing writes one journal entry rather than two contradictory ones."""
    audit = _open_books()
    audit.sign()
    audit.correct(7, value=BIG1)
    audit.correct(7, bin_id=1)
    audit.sign()
    assert audit.version == 2
    assert len(audit._journals[2]) == 1
    assert audit.report(2).find_row(7) == (7, 0, 1, BIG1)


def test_multi_version_chain_reopens_every_signed_version():
    """Old versions rebuild from the row-level journals across a chain of
    moves, revocations and restores without rescanning any bin."""
    audit = _open_books()
    audit.sign()  # v1: rows 5, 7, 88 in bin A
    audit.correct(7, bin_id=1)
    audit.revoke(88)
    audit.sign()  # v2: row 7 in B, row 88 gone
    audit.correct(88, value=BIG2)
    audit.sign()  # v3: row 88 restored to bin A
    audit.correct(5, value=BIG1)
    audit.sign()  # v4: row 5 corrected to the smaller large integer

    assert audit.report(1).find_row(88) == (88, 0, 0, BIG2)
    assert audit.report(2).find_row(88) is None
    assert audit.report(3).find_row(88) == (88, 0, 0, BIG2)
    assert audit.report(4).find_row(5) == (5, 0, 0, BIG1)

    # frozen verdicts survive the whole chain untouched
    assert audit.query(0, version=1).peak == BIG2
    assert audit.query(0, version=2).peak == PREVIOUS
    assert audit.query(0, version=3).peak == BIG2
    assert audit.query(0, version=4).peak == BIG2
    assert audit.query(1, version=4).representative_row == 7


def test_evidence_picks_up_occurrences_from_later_shards():
    """Before the signing, a third shard adding another occurrence of a
    claimed value shows up in the evidence of the suspended bin; after the
    signing the same uncredentialed delivery is refused instead."""
    audit = GroupPeakAudit()
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([100], dtype=np.uint64), shards="s1")
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([99], dtype=np.uint64), shards="s2")
    audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([99], dtype=np.uint64), shards="s3")
    audit.sign()
    assert audit.query(0).status == SUSPENDED

    evidence = {side.value: side.occurrences for side in audit.query(0).evidence}
    assert [obs.shard for obs in evidence[99]] == ["s2", "s3"]
    assert [obs.shard for obs in evidence[100]] == ["s1"]

    with pytest.raises(ValueError, match="settled in version 1"):
        audit.ingest(rows=np.array([1]), bins=np.array([0]), values=np.array([99], dtype=np.uint64), shards="s4")
