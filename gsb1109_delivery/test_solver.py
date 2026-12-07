#!/usr/bin/env python3
"""solve.py 的分支与规模自测（不依赖 pytest，直接 python test_solver.py 运行）。

覆盖：
  - 同价可行单按原批准编号字典序决胜；
  - 没有共用补录时返回不相容原签单与逐条冲突（run 落 incompatible_orders.json）；
  - 非法落点（整路缺席通道 / 越界位置 / 已确认字段）被拒；
  - 长档拼局部方案冒烟：数百炉中只涉及少数炉次的批单，构建一次两份数组即可，
    且结果在被补炉次与未涉及炉次上都正确。
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

import awkward as ak

import solve


def _write_scenario(tmp: Path, furnaces, orders, states) -> Path:
    input_dir = tmp / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    (input_dir / "source_sample.json").write_text(
        json.dumps({"furnaces": furnaces}, ensure_ascii=False), encoding="utf-8"
    )
    (input_dir / "orders.json").write_text(
        json.dumps({"tie_break": "same_cost_order_id_ascending", "orders": orders},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    (input_dir / "signatures.json").write_text(
        json.dumps({"states": states}, ensure_ascii=False), encoding="utf-8"
    )
    return input_dir


def _point_state(fid, channel, pos, signed, value=None):
    state = {"warehouse": "test", "furnace_id": fid, "channel": channel,
             "position": pos, "signed_state": signed}
    if value is not None:
        state["expected_value"] = value
    return state


def test_tie_break_by_order_id():
    furnaces = [{"furnace_id": "F1", "X": [None, 2], "Y": [10, 20]}]
    states = [_point_state("F1", "X", 0, "confirmed", 7),
              _point_state("F1", "Y", 0, "confirmed", 10)]
    orders = [
        {"order_id": "ORDER-ZZZ", "cost": 5,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7}]},
        {"order_id": "ORDER-AAA", "cost": 5,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7}]},
    ]
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        input_dir = _write_scenario(tmp, furnaces, orders, states)
        decision = solve.run(input_dir, tmp / "output")
    assert decision["status"] == "delivered"
    assert decision["selected_order_id"] == "ORDER-AAA", decision["selected_order_id"]
    assert decision["total_cost"] == 5
    print("PASS test_tie_break_by_order_id")


def test_no_shared_supplement_reports_original_orders():
    furnaces = [
        {"furnace_id": "F1", "X": [None], "Y": [10]},
        {"furnace_id": "F2", "X": [None], "Y": [30]},
    ]
    states = [
        _point_state("F1", "X", 0, "confirmed", 7),
        _point_state("F2", "X", 0, "pending_unconfirmed"),
    ]
    orders = [
        {"order_id": "ORDER-CHEAP-BATCH", "cost": 1, "scope": "whole_batch",
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7},
                   {"furnace_id": "F2", "channel": "X", "position": 0, "value": 7}]},
    ]
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        input_dir = _write_scenario(tmp, furnaces, orders, states)
        decision = solve.run(input_dir, tmp / "output")
        assert decision["status"] == "no_shared_supplement"
        incompatible = json.loads((tmp / "output" / "incompatible_orders.json").read_text("utf-8"))
        codes = [c["code"] for c in incompatible["order_evaluation"][0]["conflicts"]]
        assert "VIOLATES_SIGNED_PENDING" in codes, codes
        assert (tmp / "output" / "furnace_book.pkl").exists() is False
    print("PASS test_no_shared_supplement_reports_original_orders")


def test_illegal_targets_rejected():
    furnaces = [
        {"furnace_id": "F1", "X": [None, 2], "Y": [10, 20]},
        {"furnace_id": "F4", "X": None, "Y": [40]},
        {"furnace_id": "F3", "X": [], "Y": []},
    ]
    states = []
    orders = [
        {"order_id": "BAD-ABSENT", "cost": 1,
         "lines": [{"furnace_id": "F4", "channel": "X", "position": 0, "value": 9}]},
        {"order_id": "BAD-RANGE", "cost": 1,
         "lines": [{"furnace_id": "F3", "channel": "X", "position": 0, "value": 9}]},
        {"order_id": "BAD-CONFIRMED", "cost": 1,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 1, "value": 9}]},
        {"order_id": "GOOD", "cost": 4,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7}]},
    ]
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        input_dir = _write_scenario(tmp, furnaces, orders, states)
        decision = solve.run(input_dir, tmp / "output")
        by_id = {item["order_id"]: item for item in decision["order_evaluation"]}
        assert by_id["BAD-ABSENT"]["feasible"] is False
        assert any(c["code"] == "LINE_TARGETS_ABSENT_CHANNEL" for c in by_id["BAD-ABSENT"]["conflicts"])
        assert by_id["BAD-RANGE"]["feasible"] is False
        assert any(c["code"] == "LINE_POSITION_OUT_OF_RANGE" for c in by_id["BAD-RANGE"]["conflicts"])
        assert by_id["BAD-CONFIRMED"]["feasible"] is False
        assert any(c["code"] == "LINE_TARGET_NOT_PENDING" for c in by_id["BAD-CONFIRMED"]["conflicts"])
        assert decision["selected_order_id"] == "GOOD"
    print("PASS test_illegal_targets_rejected")


def test_long_archive_local_fragments_smoke():
    furnaces = []
    states = []
    special = {
        "F1": {"X": [None, 2], "Y": [10, 20]},
        "F2": {"X": [None], "Y": [30]},
        "F3": {"X": [], "Y": []},
        "F4": {"X": None, "Y": [40]},
    }
    furnaces.extend({"furnace_id": fid, **cols} for fid, cols in special.items())
    states += [
        _point_state("F1", "X", 0, "confirmed", 7),
        _point_state("F2", "X", 0, "pending_unconfirmed"),
        {"warehouse": "duty", "furnace_id": "F4", "channel": "X", "signed_state": "channel_absent"},
        {"warehouse": "duty", "furnace_id": "F3", "channel": "X", "signed_state": "list_empty"},
    ]
    rng = __import__("random").Random(20261208)
    total_furnaces = 420
    for index in range(4, total_furnaces):
        fid = f"F{index + 1:04d}"
        length = rng.randint(1, 12)
        x_values = [rng.randint(0, 99) for _ in range(length)]
        y_values = [rng.randint(0, 99) for _ in range(length)]
        if index % 37 == 0:
            x_values[0] = None
        furnaces.append({"furnace_id": fid, "X": x_values, "Y": y_values})
        if x_values[0] is None:
            states.append(_point_state(fid, "X", 0, "pending_unconfirmed"))

    orders = [
        {"order_id": "LONG-CHEAP-ALL-PENDING", "cost": 2,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7}]
                   + [{"furnace_id": f"F{i + 1:04d}", "channel": "X", "position": 0, "value": 50}
                      for i in range(4, total_furnaces) if i % 37 == 0]
                   + [{"furnace_id": "F2", "channel": "X", "position": 0, "value": 7}]},
        {"order_id": "LONG-CORRECT-F1-ONLY", "cost": 3,
         "lines": [{"furnace_id": "F1", "channel": "X", "position": 0, "value": 7}]},
    ]
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        input_dir = _write_scenario(tmp, furnaces, orders, states)
        started = time.perf_counter()
        decision = solve.run(input_dir, tmp / "output")
        elapsed = time.perf_counter() - started
        assert decision["status"] == "delivered", decision
        assert decision["selected_order_id"] == "LONG-CORRECT-F1-ONLY"
        import pickle
        book_arr = pickle.loads((tmp / "output" / "furnace_book.pkl").read_bytes())
        fine_arr = pickle.loads((tmp / "output" / "quality_fine.pkl").read_bytes())
        assert len(book_arr) == total_furnaces
        assert len(fine_arr) == total_furnaces
        book_list = ak.to_list(book_arr)
        fine_list = ak.to_list(fine_arr)
        assert book_list[0]["X"] == [7, 2]
        assert book_list[1]["X"] == [None]
        assert book_list[2]["X"] == []
        assert book_list[3]["X"] is None
        assert fine_list[0][0] == {"X": 7, "Y": 10}
        assert fine_list[1] == [None]
        assert fine_list[2] == []
        assert fine_list[3] is None
        untouched = book_list[4]
        assert untouched["X"] == furnaces[4]["X"]
        print(f"PASS test_long_archive_local_fragments_smoke ({total_furnaces} 炉, {elapsed:.3f}s)")


def main():
    test_tie_break_by_order_id()
    test_no_shared_supplement_reports_original_orders()
    test_illegal_targets_rejected()
    test_long_archive_local_fragments_smoke()
    print("\n所有自测通过")


if __name__ == "__main__":
    main()
