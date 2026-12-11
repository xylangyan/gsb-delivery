"""Exercise the PyMySQL adapter with a scripted unbuffered cursor."""

from batch_reconcile import ReconciliationStore
from batch_reconcile.procedure import call_reconcile


class FakeCursor:
    def __init__(self, detail_rows, control_rows, *, fail_nextset=False):
        self.detail_rows = list(detail_rows)
        self.control_rows = list(control_rows)
        self.fail_nextset = fail_nextset
        self.calls = []
        self.closed = False

    def callproc(self, name, args=()):
        self.calls.append(("callproc", name, args))

    def fetchone(self):
        if self.detail_rows:
            return self.detail_rows.pop(0)
        if self.control_rows is None:
            return None
        return None

    def nextset(self):
        if self.fail_nextset:
            raise RuntimeError("connection lost")
        self.detail_rows = []
        self._control = list(self.control_rows)
        return True

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, cursorclass=None):
        return self._cursor


class StreamingCursor(FakeCursor):
    """A cursor whose control rows are separate from detail rows."""

    def __init__(self, detail_rows, control_rows, **kwargs):
        super().__init__(detail_rows, control_rows, **kwargs)
        self._phase = "detail"

    def fetchone(self):
        if self._phase == "detail":
            if self.detail_rows:
                return self.detail_rows.pop(0)
            return None
        if self.control_rows:
            return self.control_rows.pop(0)
        return None

    def nextset(self):
        if self.fail_nextset:
            raise RuntimeError("connection lost")
        self._phase = "control"
        return True


def test_adapter_streams_details_then_control(tmp_path):
    cursor = StreamingCursor(
        [(1, None, 4), (2, None, 6)], [("batch-A", "PO-1", 10, 2, True)]
    )
    conn = FakeConnection(cursor)
    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        result = call_reconcile(
            conn,
            "reconcile_batch",
            ("PO-1",),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert result.status == "confirmed"
        assert result.receipt_no == "RC-000001"
        assert [row.amount for row in store.query_final("batch-A")] == [4, 6]
        assert cursor.calls == [("callproc", "reconcile_batch", ("PO-1",))]
        assert cursor.closed


def test_adapter_marks_control_interrupted_when_nextset_drops(tmp_path):
    cursor = StreamingCursor(
        [(1, None, 4), (2, None, 6)],
        [("batch-A", "PO-1", 10, 2, True)],
        fail_nextset=True,
    )
    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        result = call_reconcile(
            FakeConnection(cursor),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert result.status == "control_interrupted"
        assert result.receipt_no is None
        assert [row.amount for row in store.query_staging("batch-A")] == [4, 6]


def test_adapter_ignores_foreign_control(tmp_path):
    cursor = StreamingCursor(
        [(1, None, 7), (2, None, 8)],
        [("batch-B", "PO-1", 10, 2, True)],
    )
    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        result = call_reconcile(
            FakeConnection(cursor),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert result.status != "confirmed"
        assert result.receipt_no is None
        assert store.get_receipt("batch-A") is None


def test_adapter_missing_control_set_leaves_open(tmp_path):
    cursor = StreamingCursor([(1, None, 4)], [])
    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        result = call_reconcile(
            FakeConnection(cursor),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert result.status in ("control_interrupted", "awaiting_control")
        assert result.receipt_no is None


def test_adapter_skips_work_for_already_confirmed_batch(tmp_path):
    cursor = StreamingCursor(
        [(1, None, 4), (2, None, 6)], [("batch-A", "PO-1", 10, 2, True)]
    )
    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        first = call_reconcile(
            FakeConnection(cursor),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert first.status == "confirmed"
        second_cursor = StreamingCursor(
            [(1, None, 4)], [("batch-A", "PO-1", 10, 2, True)]
        )
        second = call_reconcile(
            FakeConnection(second_cursor),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert second.status == "duplicate_skipped"
        assert second.receipt_no == first.receipt_no
        assert second_cursor.calls == []


def test_adapter_marks_detail_interruption(tmp_path):
    class BrokenCursor(StreamingCursor):
        def fetchone(self):
            raise ConnectionError("detail stream lost")

    with ReconciliationStore(tmp_path / "db.sqlite") as store:
        result = call_reconcile(
            FakeConnection(BrokenCursor([], [])),
            "reconcile_batch",
            (),
            batch_key="batch-A",
            display_batch_no="PO-1",
            store=store,
        )
        assert result.status == "detail_interrupted"
        assert store.get_batch("batch-A")["details_complete"] == 0
        assert store.get_receipt("batch-A") is None
