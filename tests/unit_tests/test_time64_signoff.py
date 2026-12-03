"""Offline sign-off tests for the Nullable(Time64(9)) scenario (GSB1109-PERSONAL-59928).

These tests run fully offline against the repository driver's real ``Time64(9)``
conversion code.  The live ClickHouse provisioning path is exercised separately
by ``python -m time64_signoff live`` and skips nothing here because the audit
engine only needs the tick array and null bitmap.
"""

from __future__ import annotations

import json
from datetime import time as clock_time
from datetime import timedelta
from pathlib import Path

import pytest

from time64_signoff.artifacts import run_offline_demo
from time64_signoff.core import (
    CATEGORY_CLOCK_EXACT,
    CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE,
    CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY,
    CATEGORY_CLOCK_TICK_LOSS,
    CATEGORY_TRUE_NULL,
    DAY_TICKS,
    DECISION_NULL_PASSTHROUGH,
    DECISION_PENDING,
    DECISION_RELEASED_OBJECT,
    DECISION_RELEASED_STRING,
    FORMAT_DB_STRING,
    FORMAT_NULL,
    MACHINE_CLOCK,
    MACHINE_DURATION,
    LicenseLedger,
    RowCoord,
    Time64Codec,
    audit_rows,
    rows_from_matrix,
)
from time64_signoff.fixtures import (
    BLOCK_LONG,
    BLOCK_MAIN,
    BLOCK_SECOND,
    MAIN_MATRIX,
    SOURCE_VERSION,
    batch_segments,
    long_block_matrix,
)
from time64_signoff.protocol import (
    ForwardOnlySource,
    ReceiptStore,
    SourceExhaustedError,
    WithdrawalLog,
    build_uniform_string_plan,
    recover_and_verify,
    run_batch_scenario,
    run_preview_segment,
    seed_batch_preview_licenses,
    seed_main_column_licenses,
    supplement_batch_string_licenses,
)


@pytest.fixture(scope="module")
def codec() -> Time64Codec:
    return Time64Codec()


def main_rows() -> list:
    return rows_from_matrix(SOURCE_VERSION, BLOCK_MAIN, MAIN_MATRIX)


def test_driver_codec_is_backed_by_repo_time64(codec: Time64Codec) -> None:
    assert codec.driver_backed is True
    assert codec.driver_type is not None
    assert codec.driver_type.scale == 9
    assert codec.driver_type.precision == 10**9


@pytest.mark.parametrize(
    "tick,expected_string,clock_repr,clock_writeback,duration_repr,duration_writeback",
    [
        (0, "000:00:00.000000000", "datetime.time(0, 0)", 0, "datetime.timedelta(0)", 0),
        (
            1500,
            "000:00:00.000001500",
            "datetime.time(0, 0, 0, 1)",
            1000,
            "datetime.timedelta(microseconds=1)",
            1000,
        ),
        (
            -1500,
            "-000:00:00.000001500",
            None,
            None,
            "datetime.timedelta(days=-1, seconds=86399, microseconds=999999)",
            -1000,
        ),
        (
            86_400_000_000_001,
            "024:00:00.000000001",
            None,
            None,
            "datetime.timedelta(days=1)",
            86_400_000_000_000,
        ),
        (
            2000,
            "000:00:00.000002000",
            "datetime.time(0, 0, 0, 2)",
            2000,
            "datetime.timedelta(microseconds=2)",
            2000,
        ),
    ],
)
def test_scale9_objects_and_strings_match_spec(
    codec: Time64Codec,
    tick: int,
    expected_string: str,
    clock_repr: str | None,
    clock_writeback: int | None,
    duration_repr: str,
    duration_writeback: int,
) -> None:
    assert codec.ticks_to_string(tick) == expected_string
    assert codec.string_to_ticks(expected_string) == tick
    assert repr(codec.ticks_to_timedelta(tick)) == duration_repr
    assert codec.timedelta_to_ticks(codec.ticks_to_timedelta(tick)) == duration_writeback
    if clock_repr is None:
        with pytest.raises(ValueError, match="outside valid range"):
            codec.ticks_to_clock_time(tick)
    else:
        clock_object = codec.ticks_to_clock_time(tick)
        assert repr(clock_object) == clock_repr
        assert codec.clock_time_to_ticks(clock_object) == clock_writeback


def test_python_objects_are_real_datetime_types(codec: Time64Codec) -> None:
    assert isinstance(codec.ticks_to_clock_time(2000), clock_time)
    assert isinstance(codec.ticks_to_timedelta(2000), timedelta)


def test_main_column_cert_view_decisions(codec: Time64Codec) -> None:
    view = audit_rows(main_rows(), seed_main_column_licenses(SOURCE_VERSION), codec)
    by_row = {record.row.phys_row: record for record in view.rows}
    assert len(by_row) == 6

    zero = by_row[0]
    assert zero.category == CATEGORY_CLOCK_EXACT
    assert zero.clock.decision == DECISION_RELEASED_OBJECT
    assert zero.duration.decision == DECISION_RELEASED_OBJECT
    assert zero.clock.license_id is None
    assert zero.duration.license_id is None

    null_row = by_row[1]
    assert null_row.category == CATEGORY_TRUE_NULL
    assert null_row.row.tick is None
    assert null_row.clock.decision == DECISION_NULL_PASSTHROUGH
    assert null_row.duration.decision == DECISION_NULL_PASSTHROUGH
    assert null_row.clock.object_reading.value_repr == "None"

    t1500 = by_row[2]
    assert t1500.row.tick == 1500
    assert t1500.category == CATEGORY_CLOCK_TICK_LOSS
    assert t1500.clock.object_reading.exact is False
    assert t1500.clock.object_reading.writeback_ticks == 1000
    assert t1500.string_reading.text == "000:00:00.000001500"
    assert t1500.clock.decision == DECISION_RELEASED_STRING
    assert t1500.clock.license_id == "LIC-59928-CLK-BLK1-R2-STRING"
    assert t1500.duration.decision == DECISION_PENDING
    assert t1500.duration.license_id is None

    neg = by_row[3]
    assert neg.category == CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE
    assert neg.clock.object_reading.available is False
    assert neg.clock.decision == DECISION_PENDING
    assert neg.duration.object_reading.exact is False
    assert neg.duration.decision == DECISION_RELEASED_STRING
    assert neg.duration.license_id == "LIC-59928-DUR-BLK1-R3-STRING"
    assert neg.string_reading.text == "-000:00:00.000001500"

    over_day = by_row[4]
    assert over_day.category == CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY
    assert over_day.row.tick >= DAY_TICKS
    assert over_day.clock.object_reading.available is False
    assert over_day.clock.decision == DECISION_RELEASED_STRING
    assert over_day.clock.license_id == "LIC-59928-CLK-BLK1-R4-STRING"
    assert over_day.duration.decision == DECISION_PENDING
    assert over_day.duration.object_reading.writeback_ticks == 86_400_000_000_000

    plain = by_row[5]
    assert plain.row.tick == 2000
    assert plain.category == CATEGORY_CLOCK_EXACT
    assert plain.clock.decision == DECISION_RELEASED_OBJECT
    assert plain.duration.decision == DECISION_RELEASED_OBJECT
    assert plain.clock.object_reading.exact is True
    assert plain.duration.object_reading.exact is True

    assert len(view.confirmed_keys(MACHINE_CLOCK)) == 5
    assert [item["physical_row"] for item in view.pending_keys(MACHINE_CLOCK)] == [3]
    assert len(view.confirmed_keys(MACHINE_DURATION)) == 4
    assert [item["physical_row"] for item in view.pending_keys(MACHINE_DURATION)] == [2, 4]


def test_license_does_not_cross_block_even_with_same_local_row(codec: Time64Codec) -> None:
    licenses = seed_main_column_licenses(SOURCE_VERSION)
    second_rows = rows_from_matrix(SOURCE_VERSION, BLOCK_SECOND, MAIN_MATRIX)
    view = audit_rows(second_rows, licenses, codec)
    by_row = {record.row.phys_row: record for record in view.rows}

    assert licenses.allows(RowCoord(SOURCE_VERSION, BLOCK_SECOND, 2), MACHINE_CLOCK, FORMAT_DB_STRING) is None
    assert by_row[2].clock.decision == DECISION_PENDING
    assert by_row[2].duration.decision == DECISION_PENDING
    assert by_row[4].clock.decision == DECISION_PENDING
    assert by_row[3].duration.decision == DECISION_PENDING

    repaired = LicenseLedger(licenses.all())
    repaired.grant(
        license_id="LIC-BLK2-CLK-R2",
        version=SOURCE_VERSION,
        block_id=BLOCK_SECOND,
        phys_row=2,
        machine=MACHINE_CLOCK,
    )
    repaired.grant(
        license_id="LIC-BLK2-CLK-R4",
        version=SOURCE_VERSION,
        block_id=BLOCK_SECOND,
        phys_row=4,
        machine=MACHINE_CLOCK,
    )
    repaired.grant(
        license_id="LIC-BLK2-DUR-R3",
        version=SOURCE_VERSION,
        block_id=BLOCK_SECOND,
        phys_row=3,
        machine=MACHINE_DURATION,
    )
    repaired_view = audit_rows(second_rows, repaired, codec)
    repaired_by_row = {record.row.phys_row: record for record in repaired_view.rows}
    assert repaired_by_row[2].clock.decision == DECISION_RELEASED_STRING
    assert repaired_by_row[4].clock.decision == DECISION_RELEASED_STRING
    assert repaired_by_row[3].duration.decision == DECISION_RELEASED_STRING
    assert repaired_by_row[2].duration.decision == DECISION_PENDING


def test_long_block_processes_every_row_with_isolated_failures(codec: Time64Codec) -> None:
    matrix = long_block_matrix()
    rows = rows_from_matrix(SOURCE_VERSION, BLOCK_LONG, matrix)
    view = audit_rows(rows, LicenseLedger(), codec)
    assert len(view.rows) == len(matrix) == 20_006
    assert sum(1 for row in rows if row.is_null) == view.summary()["null_count"]

    poison_rows = rows_from_matrix(
        SOURCE_VERSION,
        "poison-block",
        [("clean-zero", 0), ("negative", -1500), ("over-day", 86_400_000_000_001), ("clean-2000", 2000)],
    )
    poison_view = audit_rows(poison_rows, LicenseLedger(), codec)
    assert [record.row.phys_row for record in poison_view.rows] == [0, 1, 2, 3]
    assert poison_view.rows[1].clock.object_reading.available is False
    assert poison_view.rows[2].clock.object_reading.available is False
    assert poison_view.rows[0].clock.decision == DECISION_RELEASED_OBJECT
    assert poison_view.rows[3].clock.decision == DECISION_RELEASED_OBJECT


def test_forward_only_source_reads_each_segment_once() -> None:
    source = ForwardOnlySource(batch_segments(), SOURCE_VERSION)
    first_spec, first_rows = source.read_next()
    assert first_spec.block_id == "batch-seg-1"
    assert [row.tick for row in first_rows] == [0, 2000]
    second_spec, second_rows = source.read_next()
    assert second_spec.block_id == "batch-seg-2"
    assert [row.tick for row in second_rows] == [1500, -1500, 86_400_000_000_001, None]
    assert source.rows_read == 6
    assert source.segments_read == ["batch-seg-1", "batch-seg-2"]
    with pytest.raises(SourceExhaustedError):
        source.read_next()


def test_batch_scenario_full_protocol_and_recovery(tmp_path: Path, codec: Time64Codec) -> None:
    result = run_batch_scenario(tmp_path, codec)

    assert (tmp_path / "receipts.jsonl").exists()
    assert (tmp_path / "withdrawals.jsonl").exists()
    assert (tmp_path / "batch_plan_uniform_string.json").exists()
    assert (tmp_path / "recovery_report.json").exists()

    initial = result["plan_initial"]
    uniform = result["plan_uniform"]
    assert initial["feasible"] is False
    assert len(initial["missing_grants"]) == 7
    assert uniform["feasible"] is True
    assert uniform["item_count"] == 12

    report = result["recovery_report"]
    assert report["checkpoint_after_segment_1"]["ok"] is True
    assert report["checkpoint_after_uniform_switch"]["ok"] is True
    assert report["plan_reconciliation"]["ok"] is True
    assert report["plan_reconciliation"]["active_receipt_count"] == 12
    assert report["source_forward_once"]["rows_read_total"] == 6

    store = ReceiptStore.load(tmp_path / "receipts.jsonl")
    assert store.verify_chain() == []
    withdrawals = WithdrawalLog.load(tmp_path / "withdrawals.jsonl")
    assert withdrawals.withdrawn_receipt_ids() == {"RCP-00001", "RCP-00002", "RCP-00003", "RCP-00004"}

    blocked = result["blocked_branch"]
    assert blocked["uniform_plan_feasible"] is False
    assert blocked["recovery_ok"] is True
    assert (tmp_path / "batch_decision_blocked.json").exists()


def test_recovery_detects_tampered_receipt_tick(tmp_path: Path, codec: Time64Codec) -> None:
    result = run_batch_scenario(tmp_path / "main", codec)
    assert result["recovery_report"]["checkpoint_after_uniform_switch"]["ok"] is True

    log_path = tmp_path / "main" / "receipts.jsonl"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    receipt = json.loads(lines[0])
    receipt["tick"] = 123456
    lines[0] = json.dumps(receipt, ensure_ascii=False)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    store = ReceiptStore.load(log_path)
    from time64_signoff.fixtures import batch_segments

    ledger_rows: list = []
    for spec in batch_segments():
        ledger_rows.extend(rows_from_matrix(SOURCE_VERSION, spec.block_id, spec.matrix))
    licenses = seed_batch_preview_licenses(SOURCE_VERSION)
    supplemented = LicenseLedger(licenses.all())
    supplement_batch_string_licenses(supplemented, "BATCH-GSB59928", ledger_rows)
    report = recover_and_verify(
        store=store,
        withdrawal_log=WithdrawalLog.load(tmp_path / "main" / "withdrawals.jsonl"),
        ledger_rows=ledger_rows,
        licenses=supplemented,
        codec=codec,
    )
    assert report.ok is False
    assert any("tick" in error for error in report.errors)


def test_uniform_plan_supplement_makes_all_rows_string_issuable(codec: Time64Codec) -> None:
    rows: list = []
    for spec in batch_segments():
        rows.extend(rows_from_matrix(SOURCE_VERSION, spec.block_id, spec.matrix))
    licenses = seed_batch_preview_licenses(SOURCE_VERSION)
    before = build_uniform_string_plan("BATCH-GSB59928", rows, licenses, codec)
    assert before.feasible is False
    supplement_batch_string_licenses(licenses, "BATCH-GSB59928", rows)
    after = build_uniform_string_plan("BATCH-GSB59928", rows, licenses, codec)
    assert after.feasible is True
    string_items = [item for item in after.items if item.issued_format == FORMAT_DB_STRING]
    null_items = [item for item in after.items if item.issued_format == FORMAT_NULL]
    assert len(string_items) == 10
    assert len(null_items) == 2
    assert all(item.license_id for item in string_items)
    assert all(item.value_text and len(item.value_text.split(".")[1]) == 9 for item in string_items)


def test_offline_demo_writes_all_artifacts_and_passes_checks(tmp_path: Path) -> None:
    summary = run_offline_demo(tmp_path)
    assert summary["checks_failed"] == 0, [check for check in summary["checks"] if not check["ok"]]
    expected_files = {
        "tick_ledger.json",
        "licenses.json",
        "cert_view.json",
        "cert_view.md",
        "string_writeback_offline.json",
        "block2_scope.json",
        "long_block_report.json",
        "long_block_results.json",
        "segment_acks.json",
        "batch_plan_initial.json",
        "batch_plan_uniform_string.json",
        "receipts.jsonl",
        "withdrawals.jsonl",
        "recovery_report.json",
        "batch_decision_blocked.json",
        "REPORT.md",
        "run_summary.json",
    }
    present = {path.name for path in tmp_path.iterdir() if path.is_file()}
    assert expected_files <= present
    cert = json.loads((tmp_path / "cert_view.json").read_text(encoding="utf-8"))
    assert cert["summary"]["confirmed_count_by_machine"][MACHINE_CLOCK] == 5
    assert cert["summary"]["pending_count_by_machine"][MACHINE_CLOCK] == 1
    assert cert["summary"]["confirmed_count_by_machine"][MACHINE_DURATION] == 4
    assert cert["summary"]["pending_count_by_machine"][MACHINE_DURATION] == 2

    writeback = json.loads((tmp_path / "string_writeback_offline.json").read_text(encoding="utf-8"))
    assert writeback["all_same_tick_writeback"] is True
    assert len(writeback["items"]) == 5
    licensed = {(item["physical_row"], machine) for item in writeback["items"] for machine in item["licensed_release_machines"]}
    assert licensed == {(2, MACHINE_CLOCK), (3, MACHINE_DURATION), (4, MACHINE_CLOCK)}


def test_segment_ack_carries_continuation_cursor(codec: Time64Codec, tmp_path: Path) -> None:
    source = ForwardOnlySource(batch_segments(), SOURCE_VERSION)
    licenses = seed_batch_preview_licenses(SOURCE_VERSION)
    store = ReceiptStore()
    spec, rows = source.read_next()
    ack = run_preview_segment(
        batch_id="BATCH-GSB59928",
        segment_seq=spec.seq,
        block_id=spec.block_id,
        rows=rows,
        licenses=licenses,
        codec=codec,
        store=store,
        source_rows_read_total=source.rows_read,
    )
    assert ack.continuation["cursor_block_id"] == "batch-seg-1"
    assert ack.continuation["cursor_physical_row"] == 1
    assert ack.continuation["receipts_total"] == 4
    assert set(ack.confirmed_by_machine) == {MACHINE_CLOCK, MACHINE_DURATION}
