import time

import pandas as pd
import pytest

from bigtree.stocktake import (
    Change,
    Conflict,
    PathResult,
    Result,
    Stocktake,
    dataframe_to_stocktake,
    stocktake_to_dataframe,
)


def build_rows():
    rows = [
        ("总仓", "总仓", 0, None, []),
        ("北仓", "北仓", 0, "总仓", []),
        ("南仓", "南仓", 0, "总仓", []),
        ("R1", "R1", 0, "北仓", []),
    ]
    rows += [(f"R{i}", f"R{i}", 0, "南仓", []) for i in range(2, 42)]
    rows += [
        ("S1", "常备件", 30, "R1", []),
        ("C", "备件箱", 0, "R1", []),
    ]
    rows += [(f"A{i}", "备件箱", 1, None, [f"R{i}", f"R{i + 1}"]) for i in range(1, 41)]
    rows += [
        (f"D{i}", f"盘点车-{i}", 7, None, [f"A{i}", f"R{i + 1}"]) for i in range(1, 41)
    ]
    return rows


def build_stocktake():
    data = pd.DataFrame(
        build_rows(), columns=["id", "name", "quantity", "parent", "candidates"]
    )
    return dataframe_to_stocktake(data)


def test_initial_numbers():
    stocktake = build_stocktake()
    assert stocktake.subtotal("北仓") == 30
    assert stocktake.subtotal("南仓") == 40
    assert stocktake.pending() == 280
    for index in range(1, 41):
        result = stocktake.row(f"A{index}")
        assert result.status == "determined"
        assert result.parent == f"R{index + 1}"
        assert result.path == ("总仓", "南仓", f"R{index + 1}", f"A{index}")
        assert result.path_names == (
            "总仓",
            "南仓",
            f"R{index + 1}",
            "备件箱",
        )


def test_initial_stock_rows_only_are_exported_with_candidates():
    stocktake = build_stocktake()
    data = stocktake.to_dataframe(include_zero=False)
    assert len(data) == 81  # 30 spare + 40 A + 40 D
    row = data[data["node_id"] == "A20"].iloc[0]
    assert row["order_id"] == "A20"
    assert list(row["candidates"]) == ["R20", "R21"]
    assert row["parent"] == "R21"
    assert row["path"] == "总仓/南仓/R21/A20"
    assert row["path_names"] == "总仓/南仓/R21/备件箱"
    assert row["status"] == "determined"
    assert row["warehouse"] == "南仓"


def test_pending_rows_keep_candidates_and_no_parent():
    stocktake = build_stocktake()
    row = stocktake.row("D1")
    assert row.status == "pending"
    assert row.parent is None
    assert row.path is None
    assert row.candidates == ("A1", "R2")
    assert len(row.options) == 3


def test_pending_even_if_all_options_share_a_warehouse():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, []),
            ("南仓", "南仓", 0, "总仓", []),
            ("R1", "R1", 0, "南仓", []),
            ("R2", "R2", 0, "南仓", []),
            ("S", "常备件", 5, "R1", []),
            ("A", "单", 3, None, ["R1", "R2"]),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    stocktake = dataframe_to_stocktake(data)
    assert stocktake.row("A").status == "pending"
    assert stocktake.subtotal("南仓") == 5
    assert stocktake.pending() == 3


def test_rename_breaks_sibling_uniqueness():
    stocktake = build_stocktake()
    result = stocktake.rename("C", "空位")
    assert result.ok
    assert result.subtotal("北仓") == 30
    assert result.subtotal("南仓") == 0
    assert result.pending() == 320
    for index in range(1, 41):
        assert result[f"A{index}"].status == "pending"
        assert result[f"A{index}"].path is None
    assert len(result.changes) == 40
    assert {change.node_id for change in result.changes} == {
        f"A{index}" for index in range(1, 41)
    }
    assert all(change.kind == "pending" for change in result.changes)


def test_lock_reaches_fixed_point():
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    result = stocktake.lock_parent("A20", "R20")
    assert result.ok
    assert result.subtotal("北仓") == 31
    assert result.subtotal("南仓") == 19
    assert result.pending() == 300
    for index in range(1, 21):
        assert result[f"A{index}"].path[-3:] == (
            f"R{index}",
            f"A{index}",
        ) or result[f"A{index}"].path == (
            "总仓",
            "北仓" if index == 1 else "南仓",
            f"R{index}",
            f"A{index}",
        )
    assert result["A1"].path == ("总仓", "北仓", "R1", "A1")
    for index in range(2, 21):
        assert result[f"A{index}"].path == (
            "总仓",
            "南仓",
            f"R{index}",
            f"A{index}",
        )
    for index in range(21, 41):
        assert result[f"A{index}"].status == "pending"


def test_rejected_rename_preserves_numbers_and_explains_blockers():
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    stocktake.lock_parent("A20", "R20")
    before = stocktake.to_dataframe()

    result = stocktake.rename("C", "备件箱")
    assert not result.ok
    assert result.subtotal("北仓") == 31
    assert result.subtotal("南仓") == 19
    assert result.pending() == 300
    assert stocktake.subtotal("北仓") == 31
    assert stocktake.subtotal("南仓") == 19
    assert stocktake.pending() == 300
    assert result.changes == []
    blocked = {conflict.node_id for conflict in result.conflicts}
    assert "C" in blocked
    assert "A20" in blocked
    assert {f"A{index}" for index in range(1, 20)} <= blocked
    after = stocktake.to_dataframe()
    pd.testing.assert_frame_equal(before, after)

    c_conflict = next(item for item in result.conflicts if item.node_id == "C")
    assert "renamed to" in c_conflict.reason
    a20_conflict = next(item for item in result.conflicts if item.node_id == "A20")
    assert a20_conflict.candidates == ("R20", "R21")
    assert "locked" in a20_conflict.reason


def test_unlock_and_rename_restores():
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    stocktake.lock_parent("A20", "R20")
    stocktake.rename("C", "备件箱")
    result = stocktake.unlock_parent("A20")
    assert result.ok
    assert result.subtotal("北仓") == 30
    assert result.subtotal("南仓") == 0
    assert result.pending() == 320
    result = stocktake.rename("C", "备件箱")
    assert result.ok
    assert result.subtotal("北仓") == 30
    assert result.subtotal("南仓") == 40
    assert result.pending() == 280


def test_rename_updates_sibling_check_but_keeps_candidates():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, []),
            ("北仓", "北仓", 1, "总仓", []),
            ("南仓", "南仓", 1, "总仓", []),
            ("R1", "R1", 0, "北仓", []),
            ("R2", "R2", 0, "南仓", []),
            ("A", "旧名", 2, None, ["R1", "R2"]),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    stocktake = dataframe_to_stocktake(data)
    assert stocktake.row("A").status == "pending"
    result = stocktake.rename("A", "新名")
    assert result.ok
    assert result["A"].name == "新名"
    assert result["A"].candidates == ("R1", "R2")
    assert result["A"].status == "pending"


def test_d_rows_stay_pending_throughout():
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    stocktake.lock_parent("A20", "R20")
    stocktake.unlock_parent("A20")
    stocktake.rename("C", "备件箱")
    for index in range(1, 41):
        assert stocktake.row(f"D{index}").status == "pending"


def test_export_after_corrections_has_determined_paths():
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    stocktake.lock_parent("A20", "R20")
    data = stocktake.to_dataframe()
    row = data[data["node_id"] == "A1"].iloc[0]
    assert row["parent"] == "R1"
    assert row["path"] == "总仓/北仓/R1/A1"
    assert row["warehouse"] == "北仓"
    row = data[data["node_id"] == "A20"].iloc[0]
    assert row["parent"] == "R20"
    assert row["path"] == "总仓/南仓/R20/A20"


def test_candidate_string_parsing():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, ""),
            ("北仓", "北仓", 1, "总仓", ""),
            ("R1", "R1", 0, "北仓", ""),
            ("R2", "R2", 0, "总仓", ""),
            ("A", "单", 2, None, "R1, R2"),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    stocktake = dataframe_to_stocktake(data)
    assert stocktake.row("A").candidates == ("R1", "R2")
    assert stocktake.row("A").status == "pending"


def test_repeated_rows_merge_candidates():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, ""),
            ("北仓", "北仓", 1, "总仓", ""),
            ("R1", "R1", 0, "北仓", ""),
            ("R2", "R2", 0, "总仓", ""),
            ("A", "单", 2, None, ["R1"]),
            ("A", "单", 2, None, ["R2"]),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    stocktake = dataframe_to_stocktake(data)
    assert stocktake.row("A").candidates == ("R1", "R2")
    assert stocktake.row("A").status == "pending"


def test_no_cycle():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, []),
            ("X", "X", 0, "Y", []),
            ("Y", "Y", 0, "X", []),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    with pytest.raises(ValueError):
        dataframe_to_stocktake(data)


def test_import_rejects_no_legal_attachment():
    data = pd.DataFrame(
        [
            ("总仓", "总仓", 0, None, []),
            ("P", "P", 0, "总仓", []),
            ("X", "同名", 1, "P", []),
            ("Y", "同名", 1, "P", []),
        ],
        columns=["id", "name", "quantity", "parent", "candidates"],
    )
    with pytest.raises(ValueError) as exc_info:
        dataframe_to_stocktake(data)
    assert "No legal attachment" in str(exc_info.value)


def test_totals_from_result_object():
    stocktake = build_stocktake()
    result = stocktake.evaluate()
    assert isinstance(result, Result)
    assert result.subtotals() == {"北仓": 30, "南仓": 40}
    assert result.subtotal("北仓") == 30
    assert result.pending() == 280
    assert len(result.stock_rows()) == 81


def test_dataframe_helper_roundtrip():
    stocktake = build_stocktake()
    data = stocktake_to_dataframe(stocktake, include_zero=False)
    assert len(data) == 81


def test_scenario_completes_within_budget():
    start = time.perf_counter()
    stocktake = build_stocktake()
    stocktake.rename("C", "空位")
    stocktake.lock_parent("A20", "R20")
    stocktake.rename("C", "备件箱")
    stocktake.unlock_parent("A20")
    stocktake.rename("C", "备件箱")
    stocktake.to_dataframe()
    elapsed = time.perf_counter() - start
    assert elapsed < 30
