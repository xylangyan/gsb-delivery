import json
import math
import sys
from decimal import Decimal

import pytest

import tomli_w
from tomli_w import (
    CalibrationError,
    CellSpec,
    issue,
    issue_file,
    observe,
    parse_float_token,
)
from tomli_w.calibration import PathTuple, SpecMap, read_record

if sys.version_info >= (3, 11):
    import tomllib as tomli
else:  # pragma: no cover
    import tomli as tomli


def _by_path(report):
    return {cell.path: cell for cell in report.cells}


def test_resolution_and_negative_zero_package():
    doc = {"resolution": Decimal("0.30"), "bias": Decimal("-0.00")}
    specs: SpecMap = {
        ("resolution",): CellSpec(
            Decimal("0.30"), -2, ("0.3", "30e-2")
        ),
        ("bias",): CellSpec(
            Decimal("-0.00"), -2, ("0.00", "-0e-2", "-0.0")
        ),
    }
    report = issue(doc, specs)

    assert report.text == "resolution = 0.3\nbias = -0.0\n"
    parsed = tomli.loads(report.text)
    assert parsed["resolution"] == 0.3
    assert math.copysign(1.0, parsed["bias"]) < 0.0
    assert parsed["bias"] == 0.0

    cells = _by_path(report)
    resolution = cells[("resolution",)].readback
    assert resolution.literal == "0.3"
    assert resolution.legacy_value == 0.3
    assert resolution.review_value == Decimal("0.3")
    assert resolution.review_exponent == -2
    assert resolution.token_exponent == -1
    assert not resolution.legacy_is_negative_zero

    bias = cells[("bias",)].readback
    assert bias.literal == "-0.0"
    assert bias.legacy_is_negative_zero
    assert bias.review_is_negative_zero
    assert bias.review_value == Decimal("-0.0")
    assert bias.review_exponent == -2
    assert bias.token_exponent == -1


def test_underflowing_small_value_kept_exact_on_review_side():
    doc = {"tiny": Decimal("1e-400"), "tiny_neg": Decimal("-1e-400")}
    specs: SpecMap = {
        ("tiny",): CellSpec(Decimal("1e-400"), -401, ("0.0", "1e-400", "10e-401")),
        ("tiny_neg",): CellSpec(Decimal("-1e-400"), -401, ("-1e-400",)),
    }
    report = issue(doc, specs)

    assert "tiny = 1e-400\n" in report.text
    parsed = tomli.loads(report.text)
    assert parsed["tiny"] == 0.0
    assert math.copysign(1.0, parsed["tiny"]) > 0.0
    assert math.copysign(1.0, parsed["tiny_neg"]) < 0.0

    cells = _by_path(report)
    tiny = cells[("tiny",)].readback
    assert tiny.legacy_value == 0.0
    assert not tiny.legacy_is_negative_zero
    assert tiny.review_value == Decimal("1e-400")
    assert tiny.review_exponent == -401
    assert tiny.token_exponent == -400

    neg = cells[("tiny_neg",)].readback
    assert neg.legacy_is_negative_zero
    assert neg.review_value == Decimal("-1e-400")
    assert neg.review_exponent == -401


def test_shortest_literal_with_approval_order_tiebreak():
    doc = {"k": Decimal("1.0")}
    specs: SpecMap = {("k",): CellSpec(Decimal("1.0"), 0, ("1e0", "1.0"))}
    assert len("1e0") == len("1.0")
    assert issue(doc, specs).text == "k = 1e0\n"

    specs_reversed: SpecMap = {
        ("k",): CellSpec(Decimal("1.0"), 0, ("1.0", "1e0"))
    }
    assert issue(doc, specs_reversed).text == "k = 1.0\n"

    longer_first: SpecMap = {
        ("k",): CellSpec(Decimal("0.30"), -2, ("30e-2", "0.3"))
    }
    assert issue({"k": Decimal("0.30")}, longer_first).text == "k = 0.3\n"


def test_legal_underscores_accepted_but_illegal_forms_rejected():
    token = parse_float_token("3_0e-2")
    assert token is not None
    assert token.value == Decimal("30e-2")
    for illegal in ("_30e-2", "30__0e-2", "030e-2", "1.", ".5", "1e", "inf", "nan"):
        assert parse_float_token(illegal) is None
        assert observe(illegal, -2) is None

    doc = {"k": Decimal("0.30")}
    specs: SpecMap = {("k",): CellSpec(Decimal("0.30"), -2, ("3_0e-2",))}
    report = issue(doc, specs)
    assert report.text == "k = 3_0e-2\n"
    assert tomli.loads(report.text)["k"] == 0.3


def test_revoked_approvals_produce_conflict_receipt():
    doc = {"bias": Decimal("-0.00")}
    specs: SpecMap = {
        ("bias",): CellSpec(Decimal("-0.00"), -2, ("0.00", "0.0", "030e-2"))
    }
    with pytest.raises(CalibrationError) as exc_info:
        issue(doc, specs)
    conflict = exc_info.value.conflicts[0]
    assert conflict.path == ("bias",)
    assert conflict.approved == ("0.00", "0.0", "030e-2")
    observed_literals = [
        readback.literal if readback is not None else None
        for readback in conflict.observed
    ]
    assert observed_literals == ["0.00", "0.0", None]
    for readback in conflict.observed[:2]:
        assert readback is not None
        assert not readback.review_is_negative_zero
    message = str(exc_info.value)
    assert "['bias']" in message
    assert "'0.00'" in message


def test_no_split_files_when_relation_cannot_hold():
    doc = {"a": Decimal("0.30"), "b": Decimal("0.30")}
    specs: SpecMap = {
        ("a",): CellSpec(Decimal("0.30"), -2, ("0.3",)),
        ("b",): CellSpec(Decimal("0.30"), -3, ("0.300",)),
    }
    relations = ((("a",), ("b",), 0),)
    with pytest.raises(CalibrationError) as exc_info:
        issue(doc, specs, relations=relations)
    conflict = exc_info.value.conflicts[0]
    assert "delta 0" in conflict.reason
    assert "observed 1" in conflict.reason
    assert len(conflict.observed) == 2


def test_common_and_one_step_scale_relations():
    doc = {
        "coarse": Decimal("0.30"),
        "fine": Decimal("0.300"),
        "peer": Decimal("0.30"),
    }
    specs: SpecMap = {
        ("coarse",): CellSpec(Decimal("0.30"), -2, ("0.3",)),
        ("fine",): CellSpec(Decimal("0.300"), -3, ("0.300",)),
        ("peer",): CellSpec(Decimal("0.30"), -2, ("30e-2",)),
    }
    relations = (
        (("coarse",), ("fine",), 1),
        (("coarse",), ("peer",), 0),
    )
    report = issue(doc, specs, relations=relations)
    assert report.text == "coarse = 0.3\nfine = 0.300\npeer = 30e-2\n"


def test_calibrated_cells_inside_array_of_tables():
    doc = {
        "package": [
            {"resolution": Decimal("0.30"), "bias": Decimal("-0.00")},
            {"resolution": Decimal("0.30"), "bias": Decimal("-0.00")},
        ]
    }
    specs: SpecMap = {
        ("package", 0, "resolution"): CellSpec(
            Decimal("0.30"), -2, ("0.3", "30e-2")
        ),
        ("package", 0, "bias"): CellSpec(
            Decimal("-0.00"), -2, ("-0e-2", "-0.0")
        ),
        ("package", 1, "resolution"): CellSpec(
            Decimal("0.30"), -2, ("30e-2",)
        ),
        ("package", 1, "bias"): CellSpec(
            Decimal("-0.00"), -2, ("-0.0",)
        ),
    }
    report = issue(doc, specs)
    parsed = tomli.loads(report.text)
    assert parsed["package"][0]["resolution"] == 0.3
    assert math.copysign(1.0, parsed["package"][0]["bias"]) < 0.0
    assert "30e-2" in report.text
    cells = _by_path(report)
    assert cells[("package", 1, "resolution")].readback.literal == "30e-2"
    assert cells[("package", 0, "bias")].readback.literal == "-0.0"


def test_fallback_approvals_at_certified_scale():
    doc = {
        "resolution": Decimal("0.30"),
        "bias": Decimal("-0.00"),
        "tiny": Decimal("1e-400"),
    }
    specs: SpecMap = {
        ("resolution",): CellSpec(Decimal("0.30"), -2),
        ("bias",): CellSpec(Decimal("-0.00"), -2),
        ("tiny",): CellSpec(Decimal("1e-400"), -401),
    }
    report = issue(doc, specs)
    assert "resolution = 30e-2\n" in report.text
    assert "bias = -0e-2\n" in report.text
    assert "tiny = 10e-401\n" in report.text
    cells = _by_path(report)
    assert cells[("tiny",)].readback.review_exponent == -401
    assert cells[("tiny",)].readback.token_exponent == -401


def test_absent_specification_path_conflicts():
    specs: SpecMap = {("missing",): CellSpec(Decimal("1"), 0)}
    with pytest.raises(CalibrationError) as exc_info:
        issue({"k": 1}, specs)
    assert exc_info.value.conflicts[0].reason == (
        "specification path absent from document"
    )


def test_append_only_ledger_tracks_only_reissued_range(tmp_path):
    record = tmp_path / "signed.jsonl"
    doc = {
        "cells": [
            {"v": Decimal("0.30"), "b": Decimal("-0.00")},
            {"v": Decimal("0.30"), "b": Decimal("-0.00")},
        ]
    }

    def specs(restrict_second_v: bool) -> SpecMap:
        second_v = ("30e-2",) if restrict_second_v else ("0.3", "30e-2")
        return {
            ("cells", 0, "v"): CellSpec(Decimal("0.30"), -2, ("0.3", "30e-2")),
            ("cells", 0, "b"): CellSpec(Decimal("-0.00"), -2, ("-0e-2", "-0.0")),
            ("cells", 1, "v"): CellSpec(Decimal("0.30"), -2, second_v),
            ("cells", 1, "b"): CellSpec(Decimal("-0.00"), -2, ("-0e-2", "-0.0")),
        }

    first = issue(doc, specs(False), record_path=record)
    assert len(first.changed_paths) == 4
    lines = record.read_text().splitlines()
    assert len(lines) == 4

    second = issue(doc, specs(False), record_path=record)
    assert second.changed_paths == frozenset()
    assert record.read_text().splitlines() == lines

    amended = issue(doc, specs(True), record_path=record)
    assert amended.changed_paths == frozenset({("cells", 1, "v")})
    new_lines = record.read_text().splitlines()
    assert len(new_lines) == 5
    entry = json.loads(new_lines[-1])
    assert entry["path"] == ["cells", 1, "v"]
    assert entry["literal"] == "30e-2"
    assert entry["review_exponent"] == -2

    ledger = read_record(record)
    assert ledger[("cells", 0, "v")]["literal"] == "0.3"
    assert ledger[("cells", 1, "v")]["literal"] == "30e-2"
    assert ledger[("cells", 1, "b")]["literal"] == "-0.0"


def test_large_array_only_amended_cells_reissue(tmp_path):
    record = tmp_path / "signed.jsonl"
    size = 20_000
    doc = {"cells": [{"v": Decimal("0.30")} for _ in range(size)]}
    specs: SpecMap = {
        ("cells", index, "v"): CellSpec(Decimal("0.30"), -2, ("0.3", "30e-2"))
        for index in range(size)
    }
    first = issue(doc, specs, record_path=record)
    assert len(first.changed_paths) == size
    assert sum(1 for _ in record.open()) == size

    amended_specs: dict[PathTuple, CellSpec] = dict(specs)
    amended_specs[("cells", 12_345, "v")] = CellSpec(
        Decimal("0.30"), -2, ("30e-2",)
    )
    second = issue(doc, amended_specs, record_path=record)
    assert second.changed_paths == frozenset({("cells", 12_345, "v")})
    assert sum(1 for _ in record.open()) == size + 1
    assert tomli.loads(second.text)["cells"][12_345]["v"] == 0.3


def test_issue_file_writes_same_text(tmp_path):
    output = tmp_path / "calibration.toml"
    doc = {"resolution": Decimal("0.30")}
    specs: SpecMap = {("resolution",): CellSpec(Decimal("0.30"), -2, ("0.3",))}
    report = issue_file(doc, specs, output)
    assert output.read_text() == report.text

    stream = tmp_path / "stream.toml"
    with stream.open("wb") as fp:
        issue_file(doc, specs, fp)
    assert stream.read_text() == report.text


def test_legacy_plain_writer_remains_unchanged():
    assert tomli_w.dumps({"a": -0.0, "b": 0.3}) == "a = -0.0\nb = 0.3\n"
    assert tomli.loads(tomli_w.dumps({"k": [1, 2.5]})) == {"k": [1, 2.5]}


def test_amended_file_reads_identically_on_legacy_runtime():
    doc = {"v": Decimal("0.30")}
    old_specs: SpecMap = {("v",): CellSpec(Decimal("0.30"), -2, ("30e-2",))}
    old_text = issue(doc, old_specs).text

    new_specs: SpecMap = {
        ("v",): CellSpec(Decimal("0.30"), -2, ("0.3", "30e-2"))
    }
    new_text = issue(doc, new_specs).text
    assert old_text == "v = 30e-2\n"
    assert new_text == "v = 0.3\n"
    assert tomli.loads(old_text) == tomli.loads(new_text) == {"v": 0.3}


def test_path_tuple_alias_is_exported():
    path: PathTuple = ("package", 0, "resolution")
    assert path == ("package", 0, "resolution")


def test_marker_collision_with_user_string_is_avoided():
    import itertools

    import tomli_w.calibration as calibration

    calibration._marker_counter = itertools.count()
    doc = {
        "label": "tomli_w_cal_0",
        "v": Decimal("0.30"),
    }
    specs: SpecMap = {("v",): CellSpec(Decimal("0.30"), -2, ("0.3",))}
    report = issue(doc, specs)
    parsed = tomli.loads(report.text)
    assert parsed["label"] == "tomli_w_cal_0"
    assert parsed["v"] == 0.3
    assert 'label = "tomli_w_cal_0"' in report.text
    assert "v = 0.3\n" in report.text
    assert "tomli_w_cal_1" not in report.text
