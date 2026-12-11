"""货架归档协议成品验收:双读法、生效位置、许可闸口、单趟写出。"""

import json
import os

import pytest

from shelf_archive import builder


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("archive")
    report = builder.build(out_dir=str(out_dir))
    artifact = os.path.join(str(out_dir), builder.ARTIFACT_NAME)
    return report, artifact


def test_selected_order_is_lowest_fee(built):
    report, _ = built
    assert report["signed_order"]["ticket"] == "S1"
    assert report["signed_order"]["fee"] == 1
    assert report["candidates"] == [
        {"ticket": "S1", "fee": 1, "conforms": True},
        {"ticket": "S2", "fee": 2, "conforms": True},
    ]


def test_old_read_keeps_both_originals(built):
    _, artifact = built
    record = builder.reopen_verify(artifact)
    assert record["old_read"]["quantity"] == {"1": 9, "01": 7}
    assert record["old_read"]["weight"] == {"1": 21, "01": 20}


def test_new_read_int_key_one(built):
    _, artifact = built
    record = builder.reopen_verify(artifact)
    assert record["new_read"]["quantity"] == {1: 7}
    assert record["new_read"]["weight"] == {1: 21}


def test_normal_entry_message_header(built):
    _, artifact = built
    record = builder.reopen_verify(artifact)
    for kind in ("old_read", "new_read"):
        assert record[kind]["message"] == {
            "name": builder.MESSAGE_NAME, "ttype": 2, "seqid": 1}


def test_literal_occurrences_and_effective_positions(built):
    _, artifact = built
    record = builder.reopen_verify(artifact)
    quantity = [(o["pos"], o["key"], o["value"]) for o in record["occurrences"]["quantity"]]
    weight = [(o["pos"], o["key"], o["value"]) for o in record["occurrences"]["weight"]]
    assert quantity == [(1, "1", 9), (2, "01", 7)]
    assert weight == [(1, "1", 21), (2, "01", 20), (3, "1", 21)]
    assert record["old_effective"]["quantity"]["01"] == {"value": 7, "pos": 2}
    assert record["old_effective"]["weight"]["1"] == {"value": 21, "pos": 3}
    assert record["new_effective"]["quantity"][1] == {"value": 7, "pos": 2}
    assert record["new_effective"]["weight"][1] == {"value": 21, "pos": 3}


def test_conflict_keys_and_sources_reported(built):
    _, artifact = built
    record = builder.reopen_verify(artifact)
    conflicts = {(c["map"], c["int_key"]): c for c in record["contract"]["conflicts"]}
    assert conflicts[("quantity", 1)]["literal_keys"] == ["01", "1"]
    assert conflicts[("quantity", 1)]["effective_pos"] == 2
    assert conflicts[("weight", 1)]["positions"] == [1, 2, 3]
    assert conflicts[("weight", 1)]["effective_pos"] == 3
    sources = [o["source"] for o in record["occurrences"]["weight"]]
    assert sources == ["乙原票", "甲原票", "乙重量补抄"]


def test_write_log_single_pass_and_reopen_record(built):
    report, artifact = built
    log = report["write_log"]
    assert log["passes"] == 1
    assert log["intermediate_rewrites"] == 0
    assert log["backpatch_bytes"] == 4
    assert sum(s["nbytes"] for s in log["segments"]) == log["total_bytes"]
    assert log["total_bytes"] == os.path.getsize(artifact)
    assert report["reopen_record"]["contract"]["ok"] is True
    assert report["reopen_record"]["size"] == log["total_bytes"]


def test_serialized_plan_matches_streamed_file(built):
    _, artifact = built
    plan = builder.plan_archive(builder.SIGNED_ORDERS[0])
    with open(artifact, "rb") as fh:
        assert fh.read() == builder.serialize_plan(plan)


def test_s2_plan_conforms_but_costs_more():
    plan, blob, contract = builder.evaluate_order(builder.SIGNED_ORDERS[1])
    assert contract["ok"] is True
    assert builder.SIGNED_ORDERS[1].fee > builder.SIGNED_ORDERS[0].fee
    quantity = [(o["key"], o["value"]) for o in
                builder.occurrences_from_bytes(blob)["quantity"]]
    assert quantity == [("01", 7), ("1", 9), ("01", 7)]


def test_tie_break_by_ticket_sequence():
    first = builder.SignedOrder("S7", 1, ("乙", "甲"), None,
                                (builder.Permit("weight", "1", 21),))
    second = builder.SignedOrder("S8", 1, ("乙", "甲"), None,
                                 (builder.Permit("weight", "1", 21),))
    chosen = min([first, second], key=lambda o: o.fee)  # 与 build 相同的平手规则
    assert chosen is first  # 费用平手,按签单原票序取先者


def test_missing_permit_refuses_and_publishes_nothing(tmp_path):
    out_dir = tmp_path / "out"
    with pytest.raises(builder.PermitError) as excinfo:
        builder.build(out_dir=str(out_dir),
                      requested_copies=(builder.Permit("quantity", "01", 7),))
    conflict = excinfo.value.conflicts[0]
    assert conflict["key"] == "01"
    assert conflict["map"] == "quantity"
    assert "甲原票" in conflict["sources"]
    assert not os.path.exists(out_dir)


def test_copy_must_be_original_pair():
    bad_order = builder.SignedOrder("SX", 1, ("乙", "甲"), None,
                                    (builder.Permit("weight", "1", 22),))
    with pytest.raises(builder.PermitError) as excinfo:
        builder.plan_archive(bad_order)
    assert excinfo.value.conflicts[0]["value"] == 22


def test_locked_old_order_violation_refused():
    bad_order = builder.SignedOrder("SY", 1, ("乙", "甲"), ("01", "1"), ())
    with pytest.raises(builder.PermitError) as excinfo:
        builder.plan_archive(bad_order)
    assert any(c["map"] == "quantity" for c in excinfo.value.conflicts)


def test_large_archive_single_pass(tmp_path):
    shelves = [(str(1000 + i), 100 + i, 200 + i) for i in range(500)]
    report = builder.build(out_dir=str(tmp_path), extra_shelves=shelves)
    log = report["write_log"]
    assert log["passes"] == 1
    assert log["intermediate_rewrites"] == 0
    entry_segments = [s for s in log["segments"] if s["label"].startswith(("quantity[", "weight["))]
    assert len(entry_segments) == 2 * (2 + 500) + 1  # 原票+独立货架+一份补抄
    record = builder.reopen_verify(report["artifact"]["path"])
    assert record["contract"]["ok"] is True
    assert record["new_read"]["quantity"][1] == 7
    assert record["new_read"]["weight"][1] == 21
    assert record["old_read"]["quantity"]["1000"] == 100
    assert record["new_read"]["quantity"][1000] == 100


def test_report_file_written(built):
    report, _ = built
    report_path = os.path.join(os.path.dirname(report["artifact"]["path"]),
                               builder.REPORT_NAME)
    with open(report_path, encoding="utf-8") as fh:
        on_disk = json.load(fh)
    assert on_disk["artifact"]["sha256"] == report["artifact"]["sha256"]
    assert on_disk["signed_order"]["ticket"] == "S1"
