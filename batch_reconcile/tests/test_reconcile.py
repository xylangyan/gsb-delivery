"""Behavioral tests for streaming reconciliation."""

import sqlite3

import pytest

from batch_reconcile import (
    BatchKeyMismatch,
    DetailConflict,
    ReconciliationEngine,
    ReconciliationStore,
    parse_control_row,
)


@pytest.fixture
def store(tmp_path):
    with ReconciliationStore(tmp_path / "reconcile.sqlite") as db:
        yield db


def sample_details():
    return [(1, None, 4), (2, None, 6)]


def confirm(store, batch_key="batch-A", display="PO-SHARED", rows=None, total=10):
    engine = ReconciliationEngine(store)
    return engine.reconcile(
        batch_key,
        display,
        sample_details() if rows is None else rows,
        [(batch_key, display, total, 2, True)],
    )


def test_detail_then_control_confirms_and_writes_final_records(store):
    result = confirm(store)

    assert result.status == "confirmed"
    assert result.receipt_no == "RC-000001"
    assert [row.amount for row in store.query_final("batch-A")] == [4, 6]
    assert store.final_summary("batch-A").total == 10
    verification = store.verify("batch-A")
    assert verification.ok
    assert verification.staging == verification.final or (
        verification.staging.row_hash == verification.final.row_hash
        and verification.staging.total == verification.final.total
        and verification.staging.row_count == verification.final.row_count
    )


def test_staging_is_queryable_before_details_finish(store):
    observed = []

    def details():
        yield (1, "row-1", 4)
        yield (2, "row-2", 6)

    engine = ReconciliationEngine(store)

    def on_row(row, summary):
        observed.append((row.line_no, summary.row_count, summary.total))
        assert store.get_staging_row("batch-A", row.line_no).amount == row.amount
        if row.line_no == 1:
            assert store.get_staging_row("batch-A", 2) is None

    result = engine.reconcile(
        "batch-A",
        "PO-SHARED",
        details(),
        [("batch-A", "PO-SHARED", 10, 2, True)],
        on_row=on_row,
    )

    assert observed == [(1, 1, 4), (2, 2, 10)]
    assert result.status == "confirmed"


def test_cursor_with_partial_detail_does_not_confirm_early(store):
    stream = iter([(1, None, 4), (2, None, 6)])
    engine = ReconciliationEngine(store)
    summary = engine.start_batch("batch-A", "PO-SHARED", stream, details_complete=False)
    assert summary.row_count == 2
    state = store.get_batch("batch-A")
    assert state["status"] == "staging"
    assert state["details_complete"] == 0
    assert store.get_receipt("batch-A") is None


def test_same_display_number_different_batch_does_not_cross(store):
    first = confirm(store, "batch-A", "PO-SHARED", total=10)
    assert first.status == "confirmed"

    result = ReconciliationEngine(store).reconcile(
        "batch-B",
        "PO-SHARED",
        [(1, None, 7), (2, None, 8)],
        [("batch-A", "PO-SHARED", 10, 2, True)],
    )

    assert result.status != "confirmed"
    assert result.receipt_no is None
    assert store.get_receipt("batch-B") is None
    assert [row.amount for row in store.query_staging("batch-B")] == [7, 8]
    observations = store.control_observations("batch-B")
    assert observations[-1]["received_batch_key"] == "batch-A"
    assert observations[-1]["accepted"] == 0


def test_control_total_nine_reports_delta_and_stays_open(store):
    result = confirm(store, total=9)

    assert result.status == "discrepancy"
    assert result.control_total == 9
    assert result.detail_total == 10
    assert result.delta == -1
    assert result.receipt_no is None
    assert "not passed" in result.message
    assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]
    assert store.get_receipt("batch-A") is None
    assert store.final_summary("batch-A").row_count == 0


def test_interrupted_control_keeps_details_and_resumes_without_duplicate_receipt(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", sample_details())
    interrupted = store.mark_control_interrupted("batch-A", "connection lost")
    assert interrupted.status == "control_interrupted"
    assert interrupted.receipt_no is None
    assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]

    resumed = engine.resume(
        "batch-A",
        "PO-SHARED",
        details=sample_details(),
        controls=[("batch-A", "PO-SHARED", 10, 2, True)],
    )
    assert resumed.status == "confirmed"
    assert resumed.receipt_no == "RC-000001"

    replay = engine.resume(
        "batch-A",
        "PO-SHARED",
        details=sample_details(),
        controls=[("batch-A", "PO-SHARED", 10, 2, True)],
    )
    assert replay.status == "duplicate_skipped"
    assert replay.receipt_no == "RC-000001"
    receipt_count = store._conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    assert receipt_count == 1


def test_replay_of_partial_rows_is_idempotent(store):
    engine = ReconciliationEngine(store)
    engine.start_batch(
        "batch-A",
        "PO-SHARED",
        iter([(1, None, 4)]),
        details_complete=False,
    )
    engine.resume(
        "batch-A",
        "PO-SHARED",
        details=[(1, None, 4), (2, None, 6)],
        details_complete=True,
        controls=[("batch-A", "PO-SHARED", 10, 2, True)],
    )
    assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]
    assert store.staging_summary("batch-A").total == 10


def test_conflicting_replay_is_rejected(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", [(1, None, 4)])
    with pytest.raises(DetailConflict):
        store.add_detail_row("batch-A", (1, None, 5))


def test_control_from_other_batch_cannot_complete_interrupted_batch(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", sample_details())
    store.mark_control_interrupted("batch-A", "lost control")
    result = store.record_control("batch-A", ("batch-B", "PO-SHARED", 10, 2, True))
    assert result.status == "control_interrupted"
    assert store.get_receipt("batch-A") is None
    assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]


def test_incomplete_control_is_not_accepted(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", sample_details())
    result = store.record_control("batch-A", ("batch-A", "PO-SHARED", 10, 2, False))
    assert result.status == "awaiting_control"
    assert result.receipt_no is None
    assert store.get_receipt("batch-A") is None


def test_display_number_mismatch_on_same_key_is_rejected(store):
    confirm(store, "batch-A", "PO-1")
    with pytest.raises(BatchKeyMismatch):
        ReconciliationEngine(store).reconcile(
            "batch-A",
            "PO-2",
            sample_details(),
            [("batch-A", "PO-2", 10, 2, True)],
        )


def test_parse_control_mapping_and_tuples():
    assert (
        parse_control_row(
            {
                "batch_key": "K",
                "display_batch_no": "D",
                "control_total": 10,
                "detail_count": 2,
                "complete": True,
            }
        ).control_total
        == 10
    )
    assert parse_control_row(("K", "D", 10)).batch_key == "K"


def test_verification_detects_tampering(store):
    confirm(store)
    with sqlite3.connect(store.path) as raw:
        raw.execute("UPDATE final_details SET amount=5 WHERE line_no=2")
        raw.commit()
    verification = store.verify("batch-A")
    assert not verification.ok
    assert verification.checks["final_matches_staging"] is False


def test_many_rows_do_not_require_materializing_all_in_memory(store):
    count = 5000
    result = ReconciliationEngine(store).reconcile(
        "batch-many",
        "PO-MANY",
        ((line, f"r{line}", 1) for line in range(1, count + 1)),
        [("batch-many", "PO-MANY", count, count, True)],
    )
    assert result.status == "confirmed"
    assert result.row_count == count
    page = store.query_final("batch-many", after_line=2500, limit=2)
    assert [row.line_no for row in page] == [2501, 2502]


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))


def test_new_row_after_detail_completion_reopens_batch_and_invalidates_control(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", sample_details())
    assert store.get_batch("batch-A")["details_complete"] == 1

    store.add_detail_row("batch-A", (3, None, 1))
    state = store.get_batch("batch-A")
    assert state["details_complete"] == 0
    assert state["status"] == "staging"


def test_control_before_detail_completion_waits_for_details(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", [(1, None, 4)], details_complete=False)
    result = store.record_control("batch-A", ("batch-A", "PO-SHARED", 10, 2, True))
    assert result.status == "awaiting_details"
    assert result.receipt_no is None

    resumed = engine.resume(
        "batch-A",
        "PO-SHARED",
        details=[(2, None, 6)],
        details_complete=True,
    )
    assert resumed.status == "confirmed"


def test_discrepancy_then_matching_control_can_still_be_corrected(store):
    confirm(store, total=9)
    result = store.record_control("batch-A", ("batch-A", "PO-SHARED", 10, 2, True))
    assert result.status == "confirmed"


def test_verify_partial_batch_reports_no_final_records(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "PO-SHARED", sample_details())
    store.mark_control_interrupted("batch-A", "lost")
    verification = store.verify("batch-A")
    assert verification.ok
    assert verification.final.row_count == 0
    assert verification.receipt_no is None


def test_interrupted_control_iterator_never_confirms(store):
    def controls():
        yield ("batch-A", "PO-SHARED", 10, 2, True)
        raise ConnectionError("control cursor dropped before EOF")

    engine = ReconciliationEngine(store)
    result = engine.reconcile("batch-A", "PO-SHARED", sample_details(), controls())
    assert result.status == "control_interrupted"
    assert result.receipt_no is None
    assert store.get_receipt("batch-A") is None
    assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]


def test_mapping_control_may_bind_expected_batch_key(store):
    result = ReconciliationEngine(store).reconcile(
        "batch-A",
        "PO-SHARED",
        sample_details(),
        [{"control_total": 10, "detail_count": 2}],
    )
    assert result.status == "confirmed"


def test_mapping_control_with_another_key_is_still_rejected(store):
    ReconciliationEngine(store).start_batch("batch-A", "PO-SHARED", sample_details())
    result = store.record_control(
        "batch-A", {"batch_key": "batch-B", "control_total": 10, "detail_count": 2}
    )
    assert result.status != "confirmed"
    assert store.get_receipt("batch-A") is None
