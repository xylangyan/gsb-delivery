import io
import json
import os

import numpy as np
import pytest

import resfo
from resfo.split import (
    SplitPlanError,
    WorkOrder,
    formatted_piece_size,
    plan_split,
    unformatted_piece_size,
    write_split,
)


def _texts(array):
    return [
        (item.decode("ascii") if isinstance(item, np.bytes_) else str(item)).rstrip()
        for item in array
    ]


def _records(path, fileformat):
    records = resfo.read(path, fileformat)
    return [(keyword, _texts(array)) for keyword, array in records]


def test_piece_sizes_match_actual_files(tmp_path):
    order = WorkOrder("WELLS   ", ["A", "BB", "CCC"], [0, 1, 3])

    with (tmp_path / "formatted.fegrid").open("w") as stream:
        resfo.write(stream, [(order.keyword, order.plates)], resfo.Format.FORMATTED)
    with (tmp_path / "unformatted.egrid").open("wb") as stream:
        resfo.write(stream, [(order.keyword, order.plates)], resfo.Format.UNFORMATTED)

    assert (tmp_path / "formatted.fegrid").stat().st_size == formatted_piece_size(3, 3)
    assert (tmp_path / "unformatted.egrid").stat().st_size == (
        unformatted_piece_size(3, 3)
    )


def test_width_99_is_a_native_type_both_ways():
    wider = np.array(["X" * 99], dtype="|S99")
    buffer = io.BytesIO()
    resfo.write(buffer, [("WIDE    ", wider)])
    buffer.seek(0)
    ((keyword, array),) = resfo.read(buffer)
    assert keyword == "WIDE    "
    assert _texts(array) == ["X" * 99]

    text = io.StringIO()
    resfo.write(text, [("WIDE    ", wider)], resfo.Format.FORMATTED)
    assert "'C099'" in text.getvalue()


def test_both_files_share_piece_table_and_occurrences(tmp_path):
    plates = ["W%d" % index for index in range(60)]
    plates[30] = "LONG-WELL-NAME-0000000000030"
    order = WorkOrder("WELLS   ", plates, list(range(0, 61, 10)) + [30, 31])

    plan = write_split(
        order,
        tmp_path / "wells.fegrid",
        tmp_path / "wells.egrid",
        530,
        400,
        manifest=tmp_path / "wells.json",
    )

    assert plan.formatted_bytes == os.path.getsize(tmp_path / "wells.fegrid")
    assert plan.unformatted_bytes == os.path.getsize(tmp_path / "wells.egrid")
    assert plan.formatted_bytes <= 530
    assert plan.unformatted_bytes <= 400

    formatted = _records(tmp_path / "wells.fegrid", resfo.Format.FORMATTED)
    unformatted = _records(tmp_path / "wells.egrid", resfo.Format.UNFORMATTED)
    assert (
        [len(array) for _, array in formatted]
        == [len(array) for _, array in unformatted]
        == [piece.length for piece in plan.pieces]
    )
    assert sum((array for _, array in formatted), []) == plates
    assert sum((array for _, array in unformatted), []) == plates
    assert formatted[0][0] == "WELLS   " == unformatted[0][0]

    for index, plate in enumerate(plates):
        location = plan.location("WELLS   ", index)
        assert location.plate == plate
        assert location.formatted.record_occurrence == (
            location.unformatted.record_occurrence
        )
        formatted_bytes = (tmp_path / "wells.fegrid").read_bytes()
        unformatted_bytes = (tmp_path / "wells.egrid").read_bytes()
        assert formatted_bytes[
            location.formatted.byte_offset : location.formatted.byte_offset + 2
        ] == ("'" + plate[:1]).encode("ascii")
        assert unformatted_bytes[
            location.unformatted.byte_offset : location.unformatted.byte_offset
            + len(plate)
        ] == plate.encode("ascii")


def test_repeated_names_and_candidates_keep_original_plates(tmp_path):
    plates = ["A", "A", "B", "A", "B", "B", "A"]
    order = WorkOrder("DUP     ", plates, [0, 1, 2, 5, 7])
    plan = write_split(
        order,
        tmp_path / "dup.fegrid",
        tmp_path / "dup.egrid",
        1000,
        1000,
        manifest=tmp_path / "dup.json",
    )

    for index, plate in enumerate(plates):
        location = plan.location("DUP     ", index)
        assert location.plate == plate
        assert location.formatted.record_occurrence == 1
    assert plan.pieces[0].start == 0
    assert plan.pieces[0].stop == 7

    manifest = json.loads((tmp_path / "dup.json").read_text())
    assert [entry["original_index"] for entry in manifest["plates"]] == list(range(7))


def test_minimum_total_is_chosen(tmp_path):
    plates = ["W"] * 200
    order = WorkOrder("MANY    ", plates, [0, 40, 100, 200])
    plan = write_split(
        order,
        tmp_path / "many.fegrid",
        tmp_path / "many.egrid",
        6000,
        5000,
        manifest=tmp_path / "many.json",
    )
    assert plan.formatted_bytes <= 6000
    assert plan.unformatted_bytes <= 5000
    assert plan.pieces[0].start == 0
    assert plan.pieces[0].stop == 200
    assert plan.total_bytes <= min(
        formatted_piece_size(1, 200) + unformatted_piece_size(1, 200),
        formatted_piece_size(1, 100) * 2 + unformatted_piece_size(1, 100) * 2,
    )


def test_infeasible_plan_names_the_side_and_original_run():
    order = WorkOrder("WIDE    ", ["A", "B" * 99, "C"], [0, 1, 2, 3])
    with pytest.raises(SplitPlanError) as raised:
        plan_split(order, 130, 200)

    error = raised.value
    assert "formatted" in error.blocked_sides
    assert error.stuck_blocks
    block = error.stuck_blocks[0]
    assert (block.keyword, block.start, block.stop) == ("WIDE    ", 1, 2)
    assert block.side == "formatted"
    assert block.minimum_bytes > 130
    assert error.diagnostics["stuck_blocks"][0]["controlling_plate_index"] == 1


def test_negative_and_out_of_range_cuts_are_rejected():
    with pytest.raises(resfo.ResfoSplitError):
        WorkOrder("BAD     ", ["A"], [-1])
    with pytest.raises(resfo.ResfoSplitError):
        WorkOrder("BAD     ", ["A"], [2])
    with pytest.raises(resfo.ResfoSplitError):
        WorkOrder("TOOLONG", ["A"])


def test_mapping_and_tuple_orders_are_accepted():
    plan = plan_split(
        [{"keyword": "MAPPED  ", "plates": ["A", "B"], "cuts": [0, 2]}], 100, 100
    )
    assert plan.formatted_bytes <= 100
    assert plan.unformatted_bytes <= 100

    plan = plan_split([("TUPLE   ", ["A", "B"], [0, 2])], 100, 100)
    assert plan.formatted_bytes <= 100


def test_empty_filler_is_not_part_of_the_plate():
    order = WorkOrder("FILLER  ", ["WELL-A  ", b"WELL-B  ", "WELL-C  "], [0, 3])
    plan = plan_split(order, 1000, 1000)
    assert list(order.plates) == ["WELL-A", "WELL-B", "WELL-C"]
    assert plan.location("FILLER  ", 0).plate == "WELL-A"
    assert plan.pieces[0].width == 6
    assert plan.formatted_bytes == formatted_piece_size(6, 3)


def test_record_index_matches_physical_record_order(tmp_path):
    first = WorkOrder("FIRST   ", ["F0", "F1", "F2"], [0, 2, 3])
    second = WorkOrder("SECOND  ", ["S0", "S1"], [0, 1, 2])
    plan = write_split(
        [first, second],
        tmp_path / "q.fegrid",
        tmp_path / "q.egrid",
        100,
        100,
    )
    assert [piece.keyword for piece in plan.piece_table] == [
        "FIRST   ",
        "SECOND  ",
    ]
    assert len(plan.pieces_for("SECOND  ")) == 1
    assert plan.location("SECOND  ", 0).formatted.record_index == 1
    assert plan.location("SECOND  ", 0).formatted.record_occurrence == 1
    assert plan.location("SECOND  ", 1).unformatted.record_index == 1
    formatted = _records(tmp_path / "q.fegrid", resfo.Format.FORMATTED)
    unformatted = _records(tmp_path / "q.egrid", resfo.Format.UNFORMATTED)
    assert (
        [keyword for keyword, _ in formatted]
        == [keyword for keyword, _ in unformatted]
        == ["FIRST   ", "SECOND  "]
    )


def test_sizes_reject_non_native_widths():
    with pytest.raises(resfo.ResfoSplitError):
        formatted_piece_size(0, 1)
    with pytest.raises(resfo.ResfoSplitError):
        unformatted_piece_size(100, 1)
