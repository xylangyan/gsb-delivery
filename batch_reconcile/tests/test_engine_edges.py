"""Edge cases around result-set completeness and mismatch reporting."""

import pytest

from batch_reconcile import (
    ReconciliationEngine,
    ReconciliationStore,
)


@pytest.fixture
def store(tmp_path):
    with ReconciliationStore(tmp_path / "reconcile.sqlite") as db:
        yield db


def test_missing_second_result_set_is_reported(store):
    result = ReconciliationEngine(store).reconcile(
        "batch-A", "D", [(1, None, 4), (2, None, 6)], []
    )
    assert result.status == "control_interrupted"
    assert result.receipt_no is None
    assert "no control result set" in result.message


def test_row_count_mismatch_is_a_discrepancy(store):
    result = ReconciliationEngine(store).reconcile(
        "batch-A",
        "D",
        [(1, None, 4), (2, None, 6)],
        [("batch-A", "D", 10, 3, True)],
    )
    assert result.status == "discrepancy"
    assert "row count" in result.message


def test_multiple_control_rows_can_reach_second_batch_only_when_named(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "D", [(1, None, 4), (2, None, 6)])
    result = store.record_control("batch-A", ("batch-B", "D", 10, 2, True))
    assert result.status == "awaiting_control"
    result = store.record_control("batch-A", ("batch-A", "D", 10, 2, True))
    assert result.status == "confirmed"


def test_confirmed_batch_rejects_new_rows(store):
    from batch_reconcile import BatchAlreadyConfirmed

    ReconciliationEngine(store).reconcile(
        "batch-A", "D", [(1, None, 4)], [("batch-A", "D", 4, 1, True)]
    )
    with pytest.raises(BatchAlreadyConfirmed):
        store.add_detail_row("batch-A", (2, None, 1))


def test_receipt_numbers_are_unique_across_batches(store):
    engine = ReconciliationEngine(store)
    first = engine.reconcile(
        "batch-A", "D", [(1, None, 4)], [("batch-A", "D", 4, 1, True)]
    )
    second = engine.reconcile(
        "batch-B", "D", [(1, None, 5)], [("batch-B", "D", 5, 1, True)]
    )
    assert first.receipt_no != second.receipt_no
    assert {first.receipt_no, second.receipt_no} == {"RC-000001", "RC-000002"}


def test_same_batch_replay_before_finalize_does_not_duplicate_rows(store):
    engine = ReconciliationEngine(store)
    engine.start_batch("batch-A", "D", [(1, None, 4)], details_complete=False)
    engine.resume(
        "batch-A",
        "D",
        details=[(1, None, 4), (2, None, 6)],
        details_complete=True,
        controls=[("batch-A", "D", 10, 2, True)],
    )
    assert store.staging_summary("batch-A").row_count == 2


def test_start_batch_on_confirmed_batch_is_a_noop(store):
    ReconciliationEngine(store).reconcile(
        "batch-A", "D", [(1, None, 4)], [("batch-A", "D", 4, 1, True)]
    )
    summary = ReconciliationEngine(store).start_batch(
        "batch-A", "D", [(1, None, 4), (2, None, 99)]
    )
    assert summary.row_count == 1
    assert store.get_batch("batch-A")["status"] == "confirmed"
    assert store.get_receipt("batch-A").receipt_no == "RC-000001"
