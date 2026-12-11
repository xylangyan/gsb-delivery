"""Cross-reopen persistence behavior."""

from batch_reconcile import ReconciliationEngine, ReconciliationStore


def test_staging_controls_and_receipt_survive_reopen(tmp_path):
    path = tmp_path / "reconcile.sqlite"
    with ReconciliationStore(path) as store:
        ReconciliationEngine(store).start_batch(
            "batch-A", "PO-SHARED", [(1, "r1", 4), (2, "r2", 6)]
        )
        store.mark_control_interrupted("batch-A", "connection lost")
    with ReconciliationStore(path) as store:
        assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]
        result = ReconciliationEngine(store).resume(
            "batch-A",
            "PO-SHARED",
            controls=[("batch-A", "PO-SHARED", 10, 2, True)],
        )
        assert result.status == "confirmed"
        receipt_no = result.receipt_no
    with ReconciliationStore(path) as store:
        replay = ReconciliationEngine(store).resume(
            "batch-A",
            "PO-SHARED",
            controls=[("batch-A", "PO-SHARED", 10, 2, True)],
        )
        assert replay.status == "duplicate_skipped"
        assert replay.receipt_no == receipt_no
        assert store.verify("batch-A").ok


def test_confirmed_batches_are_listed_for_skip_on_restart(tmp_path):
    path = tmp_path / "reconcile.sqlite"
    with ReconciliationStore(path) as store:
        engine = ReconciliationEngine(store)
        engine.reconcile("batch-A", "D", [(1, None, 4)], [("batch-A", "D", 4, 1, True)])
        engine.start_batch("batch-B", "D", [(1, None, 5)])
    with ReconciliationStore(path) as store:
        assert store.confirmed_batch_keys() == ["batch-A"]
        assert store.pending_batch_keys() == ["batch-B"]
