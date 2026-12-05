
import csv
import hashlib
import json
from pathlib import Path
from typing import Optional

import pytest
from pydantic import BaseModel

from redbird.repos import (
    CSVFileRepo,
    CorrectionConflict,
    CorrectionOrder,
    CorrectionNotFound,
    SessionInterrupted,
)
from redbird.repos.corrections import (
    FAULT_POST_COMMIT,
    FAULT_PRE_REPLACE,
    read_logical_records,
    scan_logical_spans,
)


FIELDNAMES = ["item", "qty", "remark"]
INITIAL_ROWS = [
    {"item": "X", "qty": "4", "remark": "old-x-one"},
    {"item": "Y", "qty": "待核", "remark": "y-line-one\ny-line-two"},
    {"item": "X", "qty": "4", "remark": "old-x-three"},
]


class LedgerItem(BaseModel):
    item: str
    qty: int
    remark: Optional[str] = None


def write_ledger(path, rows=None, fieldnames=None, lineterminator="\n"):
    rows = INITIAL_ROWS if rows is None else rows
    fieldnames = FIELDNAMES if fieldnames is None else fieldnames
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fieldnames, lineterminator=lineterminator
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def plain_logical_rows(path):
    with open(path, "r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    header, data = rows[0], rows[1:]
    return header, [dict(zip(header, row)) for row in data], rows


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_scanner_counts_quoted_newline_as_one_record(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    text = path.read_bytes().decode("utf-8")
    spans = scan_logical_spans(text)
    # header + 3 logical records (Y spans two physical lines)
    assert len(spans) == 4

    _header, records = read_logical_records(path, headers=FIELDNAMES)
    assert [record.record_no for record in records] == [1, 2, 3]
    bad = records[1]
    assert bad.fields["item"] == "Y"
    assert bad.fields["qty"] == "待核"
    assert bad.fields["remark"] == "y-line-one\ny-line-two"
    assert bad.physical_start_line == 3
    assert bad.physical_end_line == 4
    assert '"y-line-one\ny-line-two"' in bad.text


def test_discard_query_skips_bad_but_correction_preserves_it(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")

    items = repo.filter_by().all()
    assert [(item.item, item.qty) for item in items] == [("X", 4), ("X", 4)]

    bad_text_before = repo.read_logical_records()[1].text
    receipt = repo.submit_correction(CorrectionOrder(
        order_id="C1", base_version=1, record_no=3,
        signed={"item": "X", "qty": "4"}, changes={"qty": 7},
    ))
    assert receipt.status == "applied"
    assert receipt.original_record_no == 3
    assert receipt.record_no == 3
    assert receipt.version == 2

    _header, rows, raw_rows = plain_logical_rows(path)
    assert [row["qty"] for row in rows] == ["4", "待核", "7"]
    assert raw_rows[2][1] == "待核"
    # The bad record text is copied verbatim, including the real newline.
    _header_after, records_after = read_logical_records(path, headers=FIELDNAMES)
    assert records_after[1].text == bad_text_before

    reopened = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    assert [(item.item, item.qty) for item in reopened.filter_by().all()] == [
        ("X", 4), ("X", 7)
    ]


def test_disjoint_field_orders_merge_across_front_insert_lineage(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    old_remark_target = repo.read_logical_records()[2].fields["remark"]

    receipt_qty = repo.submit_correction(CorrectionOrder(
        order_id="QTY", base_version=1, record_no=3,
        signed={"item": "X", "qty": "4"}, changes={"qty": 7}, writer="qty-writer",
    ))
    assert receipt_qty.record_no == 3

    receipt_insert = repo.submit_correction(CorrectionOrder(
        order_id="INSERT-X", base_version=2, action="insert", position="front",
        item={"item": "X", "qty": "4", "remark": "inserted-front-x"},
    ))
    assert receipt_insert.inserted_record_no == 1

    receipt_remark = repo.submit_correction(CorrectionOrder(
        order_id="REMARK", base_version=1, record_no=3,
        signed={"remark": old_remark_target},
        changes={"remark": "signed-remark-corrected"}, writer="remark-writer",
    ))
    # The claimed original record #3 is now logical record #4 thanks to the
    # confirmed front insert; lineage follows the insert record.
    assert receipt_remark.original_record_no == 3
    assert receipt_remark.resolved_record_no == 4
    assert receipt_remark.new_position == 4
    assert receipt_remark.version == 4

    _header, rows, _raw = plain_logical_rows(path)
    assert len(rows) == 4
    assert rows[0] == {"item": "X", "qty": "4", "remark": "inserted-front-x"}
    assert rows[1] == {"item": "X", "qty": "4", "remark": "old-x-one"}
    assert rows[2]["item"] == "Y" and rows[2]["qty"] == "待核"
    assert rows[2]["remark"] == "y-line-one\ny-line-two"
    assert rows[3] == {"item": "X", "qty": "7", "remark": "signed-remark-corrected"}

    reopened = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    assert [(item.item, item.qty, item.remark) for item in reopened.filter_by().all()] == [
        ("X", 4, "inserted-front-x"),
        ("X", 4, "old-x-one"),
        ("X", 7, "signed-remark-corrected"),
    ]

    ledger = repo.correction_ledger()
    lineage_v1 = ledger._load_lineage(1)
    assert [entry["row_id"] for entry in lineage_v1] == [
        f"row-{i:06d}" for i in (1, 2, 3)
    ]
    lineage_v4 = json.loads((ledger.snapshots_dir / "lineage-000004.json").read_text())
    assert lineage_v4[0]["kind"] == "inserted"
    assert lineage_v4[3]["origin_version"] == 1
    assert lineage_v4[3]["origin_record_no"] == 3


def test_signed_qty_condition_conflict_rejects_whole_order(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    repo.submit_correction(CorrectionOrder(
        order_id="QTY-7", base_version=1, record_no=3,
        signed={"qty": "4"}, changes={"qty": 7},
    ))
    sha_after_qty = sha256(path)

    with pytest.raises(CorrectionConflict) as exc_info:
        repo.submit_correction(CorrectionOrder(
            order_id="REMARK-WITH-QTY-CONDITION", base_version=1, record_no=3,
            signed={"remark": "old-x-three", "qty": 4},
            changes={"remark": "must-not-land"},
        ))
    conflict = exc_info.value
    assert conflict.field == "qty"
    assert str(conflict.conflicts[0]["expected"]) == "4"
    assert conflict.conflicts[0]["actual"] == "7"

    # Nothing of the rejected order landed: qty stays 7 from the first order
    # and the remark is still the original signed value.
    _header, rows, _raw = plain_logical_rows(path)
    assert rows[2]["qty"] == "7"
    assert rows[2]["remark"] == "old-x-three"
    assert sha256(path) == sha_after_qty


def test_unknown_record_is_not_retargeted_by_equal_values(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    # Two X qty=4 rows exist; referencing a nonexistent logical number must
    # fail instead of picking a coincidentally equal row.
    with pytest.raises(CorrectionNotFound):
        repo.submit_correction(CorrectionOrder(
            order_id="GHOST", base_version=1, record_no=99,
            signed={"qty": "4"}, changes={"qty": 1},
        ))
    _header, rows, _raw = plain_logical_rows(path)
    assert [row["qty"] for row in rows] == ["4", "待核", "4"]


def test_duplicate_order_id_replays_without_second_change(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    order = CorrectionOrder(
        order_id="DUP", base_version=1, record_no=3,
        signed={"remark": "old-x-three"}, changes={"remark": "once-only"},
    )
    first = repo.submit_correction(order)
    assert first.status == "applied" and first.actual_changes == 1
    sha_after_first = sha256(path)

    new_session = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    replay = new_session.submit_correction(order)
    assert replay.status == "replayed"
    assert replay.replayed is True
    assert replay.actual_changes == 0
    assert replay.original_record_no == 3
    assert replay.record_no == 3
    assert sha256(path) == sha_after_first

    receipt = new_session.correction_ledger().get_receipt("DUP")
    assert receipt["order_id"] == "DUP"
    assert receipt["status"] == "applied"


def test_interruption_before_and_after_commit_resends_idempotent(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")

    def interrupt_at(point):
        def hook(stage, context):
            if stage == point:
                raise SessionInterrupted(f"session died at {stage}")
        return hook

    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    pre_order = CorrectionOrder(
        order_id="PRE-CRASH", base_version=1, record_no=3,
        signed={"qty": "4"}, changes={"remark": "pre-crash-result"},
    )
    sha_initial = sha256(path)
    with pytest.raises(SessionInterrupted):
        repo.submit_correction(pre_order, fault=interrupt_at(FAULT_PRE_REPLACE))
    assert sha256(path) == sha_initial

    resumed = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    receipt_pre = resumed.submit_correction(pre_order)
    assert receipt_pre.status == "applied" and receipt_pre.actual_changes == 1
    sha_after_pre = sha256(path)
    assert sha_after_pre != sha_initial
    # Resending the same order again changes nothing.
    assert resumed.submit_correction(pre_order).actual_changes == 0
    assert sha256(path) == sha_after_pre

    resumed.submit_correction(CorrectionOrder(
        order_id="FRONT-INSERT", base_version=2, action="insert", position="front",
        item={"item": "X", "qty": "4", "remark": "crash-front"},
    ))
    post_order = CorrectionOrder(
        order_id="POST-CRASH", base_version=1, record_no=3,
        signed={"remark": "pre-crash-result"}, changes={"qty": 9},
    )
    sha_before_post = sha256(path)
    crashing_session = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    with pytest.raises(SessionInterrupted):
        crashing_session.submit_correction(
            post_order, fault=interrupt_at(FAULT_POST_COMMIT)
        )
    # The commit succeeded before the session died: the file already moved.
    sha_after_crash = sha256(path)
    assert sha_after_crash != sha_before_post

    reopened = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    replay_post = reopened.submit_correction(post_order)
    assert replay_post.status == "replayed"
    assert replay_post.actual_changes == 0
    # Receipt points at the claimed original position and the new position
    # after the confirmed front insert.
    assert replay_post.original_record_no == 3
    assert replay_post.record_no == 4
    assert sha256(path) == sha_after_crash

    _header, rows, _raw = plain_logical_rows(path)
    assert rows[0]["remark"] == "crash-front"
    assert rows[3]["qty"] == "9"
    assert rows[3]["remark"] == "pre-crash-result"


def test_batch_is_atomic_when_later_order_conflicts(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    sha_initial = sha256(path)

    batch = [
        CorrectionOrder(
            order_id="B1", base_version=1, record_no=3,
            signed={"qty": "4"}, changes={"qty": 8},
        ),
        CorrectionOrder(
            order_id="B2", base_version=1, record_no=3,
            signed={"qty": "4"}, changes={"remark": "batch-remark"},
        ),
    ]
    with pytest.raises(CorrectionConflict) as exc_info:
        repo.submit_corrections(batch)
    assert exc_info.value.field == "qty"
    assert sha256(path) == sha_initial
    _header, rows, _raw = plain_logical_rows(path)
    assert rows[2]["qty"] == "4"
    assert rows[2]["remark"] == "old-x-three"
    # No partial order index entries were published.
    assert repo.correction_ledger().get_receipt("B1") is None
    assert repo.correction_ledger().get_receipt("B2") is None


def test_last_complete_ledger_remains_readable_after_rejection(tmp_path):
    path = write_ledger(tmp_path / "ledger.csv")
    repo = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")

    with pytest.raises(CorrectionConflict):
        repo.submit_correction(CorrectionOrder(
            order_id="BAD", base_version=1, record_no=2,
            signed={"qty": "1"}, changes={"qty": 2},
        ))

    # Redbird discard query still reads the last complete ledger.
    reopened = CSVFileRepo(filename=path, model=LedgerItem, errors_query="discard")
    items = reopened.filter_by().all()
    assert [(item.item, item.qty) for item in items] == [("X", 4), ("X", 4)]

    # Plain csv reader sees all three logical records with the bad row intact.
    _header, rows, raw = plain_logical_rows(path)
    assert len(rows) == 3
    assert raw[2] == ["Y", "待核", "y-line-one\ny-line-two"]

    # The registered v1 snapshot is the last complete ledger and matches
    # the live file because the rejected order never published.
    ledger = repo.correction_ledger()
    snapshot = ledger.latest_snapshot()
    assert snapshot is not None
    assert snapshot.read_bytes() == path.read_bytes()
    assert ledger.current_version() == 1
