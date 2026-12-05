"""Tests for vcd.archive."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vcd.archive import (
    ApprovedOrder,
    ArchiveError,
    Lane,
    Sample,
    SourceBit,
    build_archive,
    summarise,
    write_archive,
)
from vcd.gtkw import make_translation_filter

VCD = """\
$timescale 1ns $end
$scope module bench $end
$var wire 2 ! alpha [1:0] $end
$var wire 2 " beta [1:0] $end
$var wire 3 # gamma [2:0] $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
b10 !
b10 "
b110 #
$end
#10
b01 !
b01 "
b010 #
"""


@pytest.fixture
def vcd_path(tmp_path: Path) -> Path:
    path = tmp_path / "bench.vcd"
    path.write_text(VCD, encoding="ascii")
    return path


def _bit(variable: str, index: int) -> SourceBit:
    return SourceBit(f"bench.{variable}", index)


ALPHA = (_bit("alpha", 1), _bit("alpha", 0))
BETA = (_bit("beta", 1), _bit("beta", 0))
GAMMA = (_bit("gamma", 2), _bit("gamma", 1), _bit("gamma", 0))


def _lanes(beta_swapped: bool = True) -> tuple[Lane, ...]:
    beta_orders = [ApprovedOrder(BETA, cost=0, sequence=2)]
    if beta_swapped:
        beta_orders.append(ApprovedOrder(tuple(reversed(BETA)), cost=1, sequence=3))
    return (
        Lane("alpha", "bin", (ApprovedOrder(ALPHA, cost=0, sequence=1),)),
        Lane("beta", "bin", tuple(beta_orders)),
        Lane("gamma", "bin", (ApprovedOrder(GAMMA, cost=0, sequence=4),)),
    )


def _samples() -> tuple[Sample, ...]:
    return (
        Sample("alpha", 0, {ALPHA[0]: 1, ALPHA[1]: 0}, "BOOT"),
        Sample("beta", 0, {BETA[0]: 1, BETA[1]: 0}, "RUN"),
        Sample("beta", 10, {BETA[0]: 0, BETA[1]: 1}, "IDLE", allow_unshared=True),
        Sample("gamma", 10, {GAMMA[0]: 0, GAMMA[1]: 1, GAMMA[2]: 0}, "MODE_A"),
    )


def test_prompt_example(vcd_path: Path) -> None:
    result = build_archive(vcd_path, _lanes(), _samples(), "archive.xlate")

    assert result.total_cost == 1
    assert result.chosen["alpha"].sequence == 1
    assert result.chosen["beta"].sequence == 3
    assert result.chosen["beta"].bits == tuple(reversed(BETA))

    summary = summarise(result)
    assert "beta: (0)bench.beta (1)bench.beta" in summary
    assert "beta@0: 01 -> RUN (shared)" in summary
    assert "beta@10: 10 -> IDLE (actual-only)" in summary

    # One shared filter: 10 is BOOT (alpha), 01 is RUN (swapped beta).
    assert result.filter_text.splitlines() == ["01 RUN", "10 BOOT", "010 MODE_A"]

    # The save file shows beta's high bit is the original second bit.
    assert "#{beta} (0)bench.beta[1:0] (1)bench.beta[1:0]" in result.save_text
    # IDLE is traced as an actual sample and never references the shared filter.
    assert "#{beta_actual_10} (0)bench.beta[1:0] (1)bench.beta[1:0]" in result.save_text
    assert result.save_text.count("^1 archive.xlate") == 3


def test_widths_are_two_keys(vcd_path: Path) -> None:
    result = build_archive(vcd_path, _lanes(), _samples(), "archive.xlate")
    lines = result.filter_text.splitlines()
    assert "010 MODE_A" in lines
    assert "10 BOOT" in lines
    two_bit = make_translation_filter(
        [(int("10", 2), "BOOT")], datafmt="bin", size=2
    )
    three_bit = make_translation_filter(
        [(int("010", 2), "MODE_A")], datafmt="bin", size=3
    )
    assert two_bit == "10 BOOT"
    assert three_bit == "010 MODE_A"


def test_order_costs_and_tie_break(tmp_path: Path) -> None:
    path = tmp_path / "tie.vcd"
    path.write_text(
        "$timescale 1ns $end\n"
        "$scope module bench $end\n"
        '$var wire 2 ! alpha [1:0] $end\n'
        '$var wire 2 " beta [1:0] $end\n'
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n$dumpvars\nb10 !\nb10 \"\n$end\n"
        "#10\nb10 !\nb01 \"\n",
        encoding="ascii",
    )
    # Both beta orders cost 1, so the earlier approval row (sequence 2) wins.
    lanes = (
        Lane("alpha", "bin", (ApprovedOrder(ALPHA, cost=0, sequence=1),)),
        Lane(
            "beta",
            "bin",
            (
                ApprovedOrder(tuple(reversed(BETA)), cost=1, sequence=2),
                ApprovedOrder(BETA, cost=1, sequence=3),
            ),
        ),
    )
    samples = (
        Sample("alpha", 0, {ALPHA[0]: 1, ALPHA[1]: 0}, "SAME"),
        Sample("beta", 0, {BETA[0]: 1, BETA[1]: 0}, "SAME"),
    )
    result = build_archive(path, lanes, samples, "tie.xlate")
    assert result.chosen["beta"].sequence == 2
    assert result.total_cost == 1


def test_cheapest_order_wins_over_tie_break(tmp_path: Path) -> None:
    path = tmp_path / "cost.vcd"
    path.write_text(
        "$timescale 1ns $end\n"
        "$scope module bench $end\n"
        '$var wire 2 ! alpha [1:0] $end\n'
        '$var wire 2 " beta [1:0] $end\n'
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n$dumpvars\nb10 !\nb10 \"\n$end\n",
        encoding="ascii",
    )
    lanes = (
        Lane("alpha", "bin", (ApprovedOrder(ALPHA, cost=0, sequence=1),)),
        Lane(
            "beta",
            "bin",
            (
                ApprovedOrder(tuple(reversed(BETA)), cost=3, sequence=2),
                ApprovedOrder(BETA, cost=0, sequence=3),
            ),
        ),
    )
    samples = (
        Sample("alpha", 0, {ALPHA[0]: 1, ALPHA[1]: 0}, "SAME"),
        Sample("beta", 0, {BETA[0]: 1, BETA[1]: 0}, "SAME"),
    )
    result = build_archive(path, lanes, samples, "cost.xlate")
    assert result.chosen["beta"].sequence == 3
    assert result.total_cost == 0


def test_conflict_without_unshared_is_rejected(vcd_path: Path) -> None:
    samples = (
        Sample("alpha", 0, {ALPHA[0]: 1, ALPHA[1]: 0}, "BOOT"),
        Sample("beta", 10, {BETA[0]: 0, BETA[1]: 1}, "IDLE"),
    )
    lanes = (
        Lane("alpha", "bin", (ApprovedOrder(ALPHA, cost=0, sequence=1),)),
        Lane("beta", "bin", (ApprovedOrder(tuple(reversed(BETA)), cost=0, sequence=2),)),
    )
    with pytest.raises(ArchiveError, match="No approved order assignment"):
        build_archive(vcd_path, lanes, samples, "bad.xlate")


def test_tampered_value_is_rejected(vcd_path: Path) -> None:
    samples = list(_samples())
    samples[0] = Sample("alpha", 0, {ALPHA[0]: 0, ALPHA[1]: 1}, "BOOT")
    with pytest.raises(ArchiveError, match="tampered"):
        build_archive(vcd_path, _lanes(), samples, "bad.xlate")


def test_unknown_identity_is_rejected(vcd_path: Path) -> None:
    lanes = (
        Lane(
            "alpha",
            "bin",
            (ApprovedOrder((_bit("aloop", 1), _bit("alpha", 0)), cost=0, sequence=1),),
        ),
    )
    with pytest.raises(ArchiveError, match="Unknown VCD identity"):
        build_archive(vcd_path, lanes, (), "bad.xlate")


def test_alias_spelling_cannot_add_bits(vcd_path: Path) -> None:
    # A sample that uses an alias for an already-approved bit is fine; an
    # extra alias key for the same bit is the same original bit.
    samples = (
        Sample(
            "alpha",
            0,
            {_bit("alpha", 1): 1, _bit("alpha", 0): 0},
            "BOOT",
        ),
    )
    result = build_archive(
        vcd_path, _lanes(beta_swapped=False)[:1], samples, "alias.xlate"
    )
    assert result.chosen["alpha"].bits == ALPHA


def test_provenance_records_bit_sources(vcd_path: Path, tmp_path: Path) -> None:
    result = build_archive(vcd_path, _lanes(), _samples(), "archive.xlate")
    write_archive(result, tmp_path / "archive.gtkw", tmp_path / "archive.xlate")
    provenance = json.dumps(result.provenance)
    assert '"variable": "bench.beta"' in provenance
    assert (tmp_path / "archive.xlate").read_text() == result.filter_text


def test_example_files_are_stable() -> None:
    example = Path(__file__).parents[1] / "examples" / "archive"
    source = example / "bench.vcd"
    assert source.exists()
    result = build_archive(source, _lanes(), _samples(), "archive.xlate")
    assert result.filter_text.splitlines() == ["01 RUN", "10 BOOT", "010 MODE_A"]


def test_hex_oct_dec_keys(tmp_path: Path) -> None:
    path = tmp_path / "formats.vcd"
    path.write_text(
        "$timescale 1ns $end\n"
        "$scope module bench $end\n"
        '$var wire 4 ! a [3:0] $end\n'
        '$var wire 4 " b [3:0] $end\n'
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n$dumpvars\nb1010 !\nb1010 \"\n$end\n",
        encoding="ascii",
    )
    a = (SourceBit("bench.a", 3), SourceBit("bench.a", 2), SourceBit("bench.a", 1), SourceBit("bench.a", 0))
    b = (SourceBit("bench.b", 3), SourceBit("bench.b", 2), SourceBit("bench.b", 1), SourceBit("bench.b", 0))
    lanes = (Lane("a", "hex", (ApprovedOrder(a, 0, 1),)), Lane("b", "oct", (ApprovedOrder(b, 0, 2),)))
    values = {bit: (10 >> (3 - i)) & 1 for i, bit in enumerate(a)}
    samples = (
        Sample("a", 0, values, "TEN_HEX"),
        Sample("b", 0, {bit: (10 >> (3 - i)) & 1 for i, bit in enumerate(b)}, "TEN_OCT"),
    )
    result = build_archive(path, lanes, samples, "fmt.xlate")
    lines = result.filter_text.splitlines()
    # hex 4-bit "a" and oct 4-bit "12" never share a key; groups sort by format.
    assert lines == ["a TEN_HEX", "12 TEN_OCT"]


def test_scalar_trace_has_no_bit_index(tmp_path: Path) -> None:
    path = tmp_path / "scalar.vcd"
    path.write_text(
        "$timescale 1ns $end\n$scope module bench $end\n"
        '$var wire 1 ! flag $end\n$upscope $end\n'
        "$enddefinitions $end\n#0\n1!\n",
        encoding="ascii",
    )
    bit = SourceBit("bench.flag", 0)
    result = build_archive(
        path,
        (Lane("flag", "bin", (ApprovedOrder((bit,), 0, 1),)),),
        (Sample("flag", 0, {bit: 1}, "ON"),),
        "s.xlate",
    )
    assert "#{flag} bench.flag" in result.save_text
    assert result.filter_text == "1 ON\n"


def test_same_displayed_token_across_formats_conflicts(tmp_path: Path) -> None:
    path = tmp_path / "cross.vcd"
    path.write_text(
        "$timescale 1ns $end\n$scope module bench $end\n"
        '$var wire 2 ! a [1:0] $end\n$var wire 2 " b [1:0] $end\n$upscope $end\n'
        "$enddefinitions $end\n#0\nb10 !\nb01 \"\n",
        encoding="ascii",
    )
    a = (SourceBit("bench.a", 1), SourceBit("bench.a", 0))
    b = (SourceBit("bench.b", 1), SourceBit("bench.b", 0))
    lanes = (Lane("a", "dec", (ApprovedOrder(a, 0, 1),)), Lane("b", "signed", (ApprovedOrder(b, 0, 2),)))
    # dec 2 -> "2"; signed of 01 (value 1) -> "1": no clash here.
    samples = (
        Sample("a", 0, {a[0]: 1, a[1]: 0}, "TWO"),
        Sample("b", 0, {b[0]: 0, b[1]: 1}, "ONE"),
    )
    result = build_archive(path, lanes, samples, "cross.xlate")
    assert result.filter_text.splitlines() == ["2 TWO", "1 ONE"]


def test_cross_format_shared_display_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "clash.vcd"
    path.write_text(
        "$timescale 1ns $end\n$scope module bench $end\n"
        '$var wire 2 ! a [1:0] $end\n$var wire 4 " b [3:0] $end\n$upscope $end\n'
        "$enddefinitions $end\n#0\nb10 !\nb0010 \"\n",
        encoding="ascii",
    )
    a = (SourceBit("bench.a", 1), SourceBit("bench.a", 0))
    b = tuple(SourceBit("bench.b", i) for i in (3, 2, 1, 0))
    lanes = (
        Lane("a", "bin", (ApprovedOrder(a, 0, 1),)),
        Lane("b", "hex", (ApprovedOrder(b, 0, 2),)),
    )
    samples = (
        Sample("a", 0, {a[0]: 1, a[1]: 0}, "TWO_BIN"),
        Sample("b", 0, {b[0]: 0, b[1]: 0, b[2]: 1, b[3]: 0}, "TWO_HEX"),
    )
    # bin "10" and hex "2" are distinct displayed tokens, so this is allowed.
    result = build_archive(path, lanes, samples, "tokens.xlate")
    assert result.filter_text.splitlines() == ["10 TWO_BIN", "2 TWO_HEX"]


def test_true_alias_adds_no_source_bits(tmp_path: Path) -> None:
    path = tmp_path / "alias.vcd"
    path.write_text(
        "$timescale 1ns $end\n$scope module bench $end\n"
        '$var wire 2 ! alpha [1:0] $end\n'
        '$var wire 2 ! alpha_alias [1:0] $end\n'
        "$upscope $end\n$enddefinitions $end\n#0\nb10 !\n",
        encoding="ascii",
    )
    bits = (SourceBit("bench.alpha", 1), SourceBit("bench.alpha", 0))
    result = build_archive(
        path,
        (Lane("alpha", "bin", (ApprovedOrder(bits, 0, 1),)),),
        (Sample("alpha", 0, {bits[0]: 1, bits[1]: 0}, "BOOT"),),
        "alias.vcd.xlate",
    )
    # The alias spelling resolves to the same original bits, so a mixed-key
    # sample still covers exactly the lane's two source bits.
    mixed = build_archive(
        path,
        (Lane("alpha", "bin", (ApprovedOrder(bits, 0, 1),)),),
        (
            Sample(
                "alpha",
                0,
                {SourceBit("bench.alpha_alias", 1): 1, bits[1]: 0},
                "BOOT",
            ),
        ),
        "alias.vcd.xlate",
    )
    assert mixed.chosen["alpha"].bits == result.chosen["alpha"].bits
    assert mixed.filter_text == "10 BOOT\n"
