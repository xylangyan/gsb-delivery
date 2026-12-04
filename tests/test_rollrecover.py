"""Tests for the pyfixwidth layout-version recovery engine.

These tests exercise the real ``fixwidth.parse_lines`` path and the canonical
scenarios from the GSB1109-PERSONAL-60023 brief: A/B four-byte geometry, the
12AB/XG34 machine rules, the shared shift-H procedure with the A-only-field
exception, the XH spaces-vs-letters vacuum contrast, all-minimum-plan
certification, the unsatisfiable report, and million-repeat block handling.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fixwidth import parse_lines, read_file_format  # noqa: E402
from rollrecover.core import classify_slice, evaluate_sign, parse_cell  # noqa: E402
from rollrecover.model import load_package  # noqa: E402
from rollrecover.solver import solve_package, Checker  # noqa: E402
from rollrecover.compressed import analyze_block, brute_force_expanded_count  # noqa: E402

FIXTURES = ROOT / "fixtures" / "canonical"


@pytest.fixture(scope="module")
def canonical():
    return load_package(FIXTURES / "package.json")


@pytest.fixture(scope="module")
def solved(canonical):
    return solve_package(canonical)


def test_layout_files_match_brief_geometry():
    _title_a, spec_a = read_file_format(str(ROOT / "layouts" / "A.layout"))
    _title_b, spec_b = read_file_format(str(ROOT / "layouts" / "B.layout"))
    assert [(w, t, n) for w, t, n in spec_a] == [(2, "int", "num"), (2, "str", "loc")]
    assert [(w, t, n) for w, t, n in spec_b] == [(-1, "str", "_skip"), (1, "int", "loc"), (2, "int", "num")]


def test_four_byte_geometry_a_and_b_with_real_parse_lines():
    # A: first two bytes number, last two bytes slot.
    native_a, rep_a = parse_cell(bytes.fromhex("30313037"), "A")
    assert native_a == {"num": 1, "loc": "07"}
    assert [(r.name, r.start, r.end) for r in rep_a] == [("num", 0, 2), ("loc", 2, 4)]

    # B: skip one byte, one-byte slot, last two bytes number.
    native_b, rep_b = parse_cell(bytes.fromhex("58373038"), "B")
    assert native_b == {"loc": 7, "num": 8}
    assert [(r.name, r.start, r.end) for r in rep_b] == [("loc", 1, 2), ("num", 2, 4)]

    # The same B-native bytes are bad under A's number placement.
    row_a = dict(next(parse_lines([b"X708"], [(2, "int", "num"), (2, "str", "loc")], type_errors="ignore")))
    assert row_a["num"] is None  # bad X7 suppressed by ignore
    _cls, _val, err = classify_slice(b"X7", "int")
    assert _cls == "bad" and err


def test_xh_spaces_vs_letters_both_native_none_but_only_spaces_signs():
    spec = [(2, "str", "mark"), (2, "int", "value")]
    space_raw = b"XH  "
    letter_raw = b"XHZZ"

    row_space = dict(next(parse_lines([space_raw], spec, type_errors="ignore")))
    row_letters = dict(next(parse_lines([letter_raw], spec, type_errors="ignore")))
    # Native outputs are indistinguishable at the converted-value level.
    assert row_space == {"mark": "XH", "value": None}
    assert row_letters == {"mark": "XH", "value": None}

    assert classify_slice(space_raw[2:4], "int")[0] == "blank"
    assert classify_slice(letter_raw[2:4], "int")[0] == "bad"

    sign = {"marker": "XH", "slot_span": [2, 4], "slot_type": "int", "expect_empty": True}
    assert evaluate_sign(space_raw, sign).valid is True
    bad_verdict = evaluate_sign(letter_raw, sign)
    assert bad_verdict.valid is False
    assert "bad" in bad_verdict.reason and "not a vacuum" in bad_verdict.reason


def test_canonical_minimum_plan_objective_and_sequences(solved):
    d = solved.to_dict()
    assert solved.feasible
    assert d["objective"]["common_switch_count"] == 1
    assert d["objective"]["independent_switch_count"] == 1
    assert d["objective"]["minimum_plan_count"] == 2

    plan0 = {r["roll_id"]: r for r in d["plans"][0]["rolls"]}
    assert plan0["R12A"]["versions"] == ["A"] * 6
    assert plan0["R12B"]["versions"] == ["A"] * 6
    assert plan0["RXG"]["versions"] == ["B"] * 5
    assert plan0["RS1"]["versions"] == ["A", "A", "B", "B", "B", "B", "B", "B"]
    h_trans = [t for t in plan0["RS1"]["transitions"] if t["pos"] == 3]
    assert len(h_trans) == 1 and h_trans[0]["from"] == "A" and h_trans[0]["to"] == "B" and h_trans[0]["kind"] == "h"
    assert plan0["RS2"]["versions"] == ["A"] * 7 + ["B", "B", "B"]
    indep = [t for t in plan0["RS2"]["transitions"] if t["pos"] == 8]
    assert len(indep) == 1 and indep[0]["kind"] == "independent"

    # The only difference between the two minimum plans is the unsigned R_AMB start.
    plan1 = {r["roll_id"]: r for r in d["plans"][1]["rolls"]}
    assert plan1["R_AMB"]["versions"] == ["B", "B"]
    assert plan0["R_AMB"]["versions"] == ["A", "A"]
    for rid in ("R12A", "R12B", "RXG", "RS1", "RS2"):
        assert plan0[rid]["versions"] == plan1[rid]["versions"]


def test_all_minimum_plans_cell_certification(canonical, solved):
    d = solved.to_dict()
    amb = next(c for c in d["certified_cells"] if c["roll_id"] == "R_AMB" and c["line"] == 1)
    assert amb["layouts_selected_in_minimum_plans"] == ["A", "B"]
    assert amb["layout_certified"] is False
    by_key = {(f["layout"], f["field"]): f for f in amb["fields"]}
    assert by_key[("A", "num")]["provable_value"] == 12
    assert by_key[("A", "loc")]["provable_value"] == "34"
    assert by_key[("B", "loc")]["provable_value"] == 2
    assert by_key[("B", "num")]["provable_value"] == 34
    assert by_key[("A", "num")]["byte_range"] == [0, 2]
    assert by_key[("B", "num")]["byte_range"] == [2, 4]

    # A signed empty number on R12A line 4 is certified as true vacuum None.
    empty = next(c for c in d["certified_cells"] if c["roll_id"] == "R12A" and c["line"] == 4)
    num = next(f for f in empty["fields"] if f["field"] == "num")
    assert num["classifications"] == ["blank", "blank"]
    assert num["provable_value"] is None and num["raw_hex"] == "2020"

    # RS2's A-only H-adjacent field is certified under A with value 9.
    aonly = next(c for c in d["certified_cells"] if c["roll_id"] == "RS2" and c["line"] == 4)
    assert aonly["layouts_selected_in_minimum_plans"] == ["A"]
    assert aonly["fields"][0]["field"] == "num" and aonly["fields"][0]["provable_value"] == 9


def test_conflict_package_reports_restriction_rolls_and_fields():
    pkg = load_package(FIXTURES / "conflict_package.json")
    result = solve_package(pkg)
    d = result.to_dict()
    assert result.feasible is False
    codes = [c["code"] for c in d["conflicts"]]
    assert "H_PROCEDURE_DEADLOCK" in codes
    deadlock = next(c for c in d["conflicts"] if c["code"] == "H_PROCEDURE_DEADLOCK")
    assert set(deadlock["rolls"]) == {"RS1", "RS2"}
    assert "common" in deadlock["restriction"] or "共同" in deadlock["restriction"] or "procedure" in deadlock["restriction"]
    hexes = {f.get("raw_hex") for f in deadlock["fields"] if "raw_hex" in f}
    assert "30394232" in hexes and "30374131" in hexes
    a_only = [f for f in deadlock["fields"] if f.get("a_field")]
    assert any(f["a_field"]["classification"] == "valid" and f["b_field"]["classification"] == "bad" for f in a_only)
    meta = [f for f in deadlock["fields"] if f.get("roll_id") == "RS2"]
    assert any(f.get("has_later_independent_sign") is False for f in meta)


def test_million_repeat_block_symbolic_and_lazy():
    pkg = load_package(FIXTURES / "package.json")
    big = pkg.roll_by_id("R_BIG")
    analysis = analyze_block(big, checker=Checker(), receipt_range=(3_999_997, 4_000_000))
    d = analysis.to_dict()
    assert d["feasible"] is True
    # Finite N-copy optimum is 2N-1 (interior copies return to A; final ends B).
    assert d["minimum_total_switches"] == 1_999_999
    assert d["logical_length"] == 4_000_000
    assert d["lazy_guard"]["expanded"] is False
    assert d["lazy_guard"]["receipt_line_accesses"] == 4

    parsed = d["receipt_example"]["parsed"]
    assert [p["global_index"] for p in parsed] == [3_999_997, 3_999_998, 3_999_999, 4_000_000]
    assert [p["copy"] for p in parsed] == [999_999] * 4
    assert [p["offset_in_block_1based"] for p in parsed] == [1, 2, 3, 4]
    assert parsed[0]["selected_layout"] == "A" and parsed[2]["native_parse_lines_ignore"] == {"loc": 5, "num": 12}

    # Symbolic result agrees with actually expanded small rolls.
    assert brute_force_expanded_count(big, 2, Checker()) == 3
    assert brute_force_expanded_count(big, 3, Checker()) == 5
    assert brute_force_expanded_count(big, 4, Checker()) == 7


def test_block_view_maps_arbitrary_receipt_index():
    pkg = load_package(FIXTURES / "package.json")
    big = pkg.roll_by_id("R_BIG")
    from rollrecover.compressed import BlockView

    view = BlockView(big.block)
    assert view.length == 4_000_000
    seg = view.segment(1, 4)
    assert [s.global_index for s in seg] == [1, 2, 3, 4]
    assert all(s.copy == 0 for s in seg)
    deep = view.line_at(2_000_001)  # first line of copy 500000 (0-based)
    assert deep.copy == 500_000 and deep.offset == 0 and deep.line.raw.hex() == "30394232"
    with pytest.raises(IndexError):
        view.line_at(4_000_001)


def test_binary_roll_ingestion_preserves_space_only_cells(tmp_path):
    from rollrecover.model import cells_from_binary

    roll_file = tmp_path / "roll.bin"
    roll_file.write_bytes(
        bytes.fromhex("30313037") + b"\n"
        + b"XH  " + b"\n"
        + b"\n"
        + bytes.fromhex("20203039") + b"\r\n"
    )
    cells = cells_from_binary(roll_file)
    assert cells == [bytes.fromhex("30313037"), b"XH  ", bytes.fromhex("20203039")]
    space_only = tmp_path / "blank.bin"
    space_only.write_bytes(b"    \n")
    assert cells_from_binary(space_only) == [b"    "]


def test_cli_demo_and_solve_conflict_exit_codes():
    demo = subprocess.run(
        [sys.executable, str(ROOT / "verify_canonical.py")],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180,
    )
    assert demo.returncode == 0, demo.stderr[-2000:]

    solve = subprocess.run(
        [sys.executable, str(ROOT / "recover_rolls.py"), "solve",
         str(FIXTURES / "conflict_package.json")],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
    )
    assert solve.returncode == 2  # unsatisfiable is reported distinctly
    payload = json.loads(solve.stdout)
    assert payload["feasible"] is False
    assert any(c["code"] == "H_PROCEDURE_DEADLOCK" for c in payload["conflicts"])
