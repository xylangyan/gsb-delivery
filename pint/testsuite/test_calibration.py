"""
校验单复查（pint.calibration）测试。

覆盖日结表分档报数复查：带单位量域、十进制半入舍入、共享基准与共享
变量、跨单线性对照、联合申报不可能性，以及收到新校验单后的增量复查。
"""

from __future__ import annotations

from fractions import Fraction

import pytest

import pint
from pint.calibration import (
    BaselineRangeError,
    BaselineSpec,
    CalibrationError,
    CalibrationFormula,
    CalibrationRechecker,
    CalibrationSheet,
    Device,
    Domain,
    FormulaSegment,
    LinearCheck,
    MeterGroup,
    RoundingRule,
    TierRule,
    VariableTerm,
    BaselineTerm,
    round_half_up,
)


@pytest.fixture
def ureg():
    return pint.UnitRegistry()


@pytest.fixture
def pressure_parts(ureg):
    rule = RoundingRule("half_up_2", 2)
    identity = CalibrationFormula(
        "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
    )
    tier = TierRule(rule, ureg.Quantity(Fraction(2), "kPa"))
    return rule, identity, tier


def _four_meter_rechecker(ureg, identity, tier):
    """题面四台验收设备：A/C/D 加同一个 d，B 减同一个 d。"""
    sheet = CalibrationSheet("S1", formulas={"identity": identity})
    checker = CalibrationRechecker(ureg)
    checker.add_sheet(sheet)
    checker.add_variable(
        "d",
        ureg.Quantity(Fraction(-4, 100), "kPa"),
        ureg.Quantity(Fraction(4, 100), "kPa"),
    )
    reading = ureg.Quantity(Fraction(199, 100), "kPa")
    for device_id, sign, group_id in (
        ("A", 1, "AB"),
        ("B", -1, "AB"),
        ("C", 1, "CD"),
        ("D", 1, "CD"),
    ):
        checker.add_device(
            Device(
                device_id,
                "S1",
                reading,
                identity,
                group_id,
                variable_terms=[VariableTerm("d", sign)],
                tier=tier,
            )
        )
    checker.add_group(MeterGroup("AB", ["A", "B"]))
    checker.add_group(MeterGroup("CD", ["C", "D"]))
    return checker


class TestRounding:
    def test_half_up_exact_boundary(self):
        # 1.995 半入到 2.00，是进高档的临界。
        assert round_half_up(Fraction(1995, 1000), 2) == Fraction(2)
        assert round_half_up(Fraction(1985, 1000), 2) == Fraction(199, 100)

    def test_half_up_negative_half_moves_away_from_zero(self):
        assert round_half_up(Fraction(-1995, 1000), 2) == Fraction(-2)

    def test_zero_places(self):
        assert round_half_up(Fraction(9, 2), 0) == Fraction(5)
        assert round_half_up(Fraction(7, 2), 0) == Fraction(4)


class TestFourMeterAcceptance:
    def test_reachable_count_vectors(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        result = checker.recheck()
        # (AB 件数, CD 件数)：AB 只能 0/1，CD 只能 0/2，且不能同时 (0,2)。
        assert sorted(result.feasible_vectors) == [
            (0, 0),
            (1, 0),
            (1, 2),
        ]
        assert sorted(result.reachable_counts["AB"]) == [0, 1]
        assert sorted(result.reachable_counts["CD"]) == [0, 2]

    def test_each_table_alone_is_plausible(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        assert checker.recheck({"AB": 0}).ok
        assert checker.recheck({"CD": 2}).ok

    def test_joint_claim_zero_and_two_is_impossible(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        result = checker.recheck({"AB": 0, "CD": 2})
        assert not result.ok
        assert result.feasible is False
        assert result.gaps
        # 缺口要指出真实可达件数。
        joined = " ".join(result.gaps)
        assert "[0, 1]" in joined and "[0, 2]" in joined

    @pytest.mark.parametrize(
        "claim",
        [
            {"AB": 0, "CD": 0},
            {"AB": 1, "CD": 0},
            {"AB": 1, "CD": 2},
        ],
    )
    def test_feasible_joint_claims(self, ureg, pressure_parts, claim):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        result = checker.recheck(claim)
        assert result.ok, result.gaps
        assert result.witness is not None

    def test_single_high_in_cd_group_never_supported(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        result = checker.recheck({"CD": 1})
        assert not result.ok
        assert sorted(result.reachable_counts["CD"]) == [0, 2]

    def test_witness_uses_one_shared_d_and_pressure_units(
        self, ureg, pressure_parts
    ):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        result = checker.recheck({"AB": 1, "CD": 2})
        witness = result.witness
        assert set(witness.variables) == {"d"}
        d = witness.variables["d"]
        assert d.units == ureg.kPa
        # 同一套共享 d 与原始读数支撑起完整证据，且件数与证据自洽。
        assert Fraction(-4, 100) <= d.magnitude <= Fraction(4, 100)
        assert witness.devices["A"].is_high is True
        assert witness.devices["B"].is_high is False
        assert witness.counts == {"AB": 1, "CD": 2}
        for evidence in witness.devices.values():
            assert evidence.actual.units == ureg.kPa

    def test_exact_critical_d_rounds_to_high_tier(self):
        # d = 0.005 kPa 时 A/C/D 恰为 1.995 -> 半入 2.00，B 为 1.985 -> 1.99。
        assert round_half_up(Fraction(1995, 1000), 2) == Fraction(2)
        assert round_half_up(Fraction(1985, 1000), 2) == Fraction(199, 100)

    def test_evidence_carries_reading_and_actual(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        evidence = checker.recheck({"AB": 0, "CD": 0}).witness.devices["A"]
        assert evidence.reading == ureg.Quantity(Fraction(199, 100), "kPa")
        assert evidence.actual.units == ureg.kPa


class TestSharedBaseline:
    def test_all_meters_on_a_sheet_share_one_real_baseline(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        rule = RoundingRule("half_up_0", 0)
        tier = TierRule(rule, ureg.Quantity(5, "kPa"))
        sheet = CalibrationSheet(
            "S",
            baselines=[
                BaselineSpec(
                    "b", ureg.Quantity(0, "kPa"), ureg.Quantity(10, "kPa")
                )
            ],
            formulas={"identity": identity},
        )
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet)
        for device_id in ("M1", "M2"):
            checker.add_device(
                Device(
                    device_id,
                    "S",
                    ureg.Quantity(0, "kPa"),
                    identity,
                    "G",
                    baseline_terms=[BaselineTerm("S", "b", 1)],
                    tier=tier,
                )
            )
        checker.add_group(MeterGroup("G", ["M1", "M2"]))
        # 两台用同一个基准，高档件数只能同时为 0 或同时为 2。
        result = checker.recheck()
        assert sorted(result.reachable_counts["G"]) == [0, 2]
        assert not checker.recheck({"G": 1}).ok

    def test_choosing_baseline_outside_range_raises(self, ureg):
        spec = BaselineSpec(
            "b", ureg.Quantity(0, "kPa"), ureg.Quantity(10, "kPa")
        )
        with pytest.raises(BaselineRangeError):
            spec.choose(ureg.Quantity(11, "kPa"))

    def test_fixed_baseline_is_the_single_value_in_witness(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet = CalibrationSheet(
            "S",
            baselines=[
                BaselineSpec(
                    "b", ureg.Quantity(0, "kPa"), ureg.Quantity(10, "kPa")
                )
            ],
            formulas={"identity": identity},
        )
        sheet.choose_baseline("b", ureg.Quantity(7, "kPa"))
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet)
        checker.add_device(
            Device(
                "M",
                "S",
                ureg.Quantity(1, "kPa"),
                identity,
                "G",
                baseline_terms=[BaselineTerm("S", "b", 1)],
            )
        )
        checker.add_group(MeterGroup("G", ["M"]))
        baseline = checker.recheck().witness.baselines["baseline:S:b"]
        assert baseline == ureg.Quantity(Fraction(7), "kPa")


class TestTemperatureDomain:
    def _build(self, ureg, domain):
        identity = CalibrationFormula(
            "identity", "degC", "degC", [FormulaSegment(1, 0)]
        )
        sheet = CalibrationSheet(
            "ST",
            baselines=[
                BaselineSpec(
                    "tb",
                    ureg.Quantity(20, "degC"),
                    ureg.Quantity(30, "degC"),
                )
            ],
            formulas={"identity": identity},
        )
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet)
        checker.add_device(
            Device(
                "T1",
                "ST",
                ureg.Quantity(22, "degC"),
                identity,
                "TG",
                baseline_terms=[BaselineTerm("ST", "tb", 1)],
                domain=domain,
            )
        )
        checker.add_group(MeterGroup("TG", ["T1"]))
        return checker

    def test_domain_violation_makes_claim_infeasible(self, ureg):
        # 实际温度 = 22 + tb ∈ [42, 52]，量域 [25, 40] 必然不满足。
        domain = Domain(
            "tight", ureg.Quantity(25, "degC"), ureg.Quantity(40, "degC")
        )
        result = self._build(ureg, domain).recheck()
        assert not result.feasible
        assert result.gaps

    def test_closed_domain_boundary_is_reachable_exactly(self, ureg):
        domain = Domain(
            "window", ureg.Quantity(42, "degC"), ureg.Quantity(52, "degC")
        )
        result = self._build(ureg, domain).recheck()
        evidence = result.witness.devices["T1"]
        assert result.feasible
        assert evidence.domain_inside is True
        assert evidence.at_boundary is True
        assert evidence.actual == ureg.Quantity(Fraction(42), "degC")

    def test_open_domain_excludes_boundary_but_keeps_interior(self, ureg):
        domain = Domain(
            "open",
            ureg.Quantity(42, "degC"),
            ureg.Quantity(52, "degC"),
            low_inclusive=False,
            high_inclusive=False,
        )
        result = self._build(ureg, domain).recheck()
        evidence = result.witness.devices["T1"]
        assert result.feasible
        assert evidence.domain_inside is True
        assert evidence.at_boundary is False

    def test_offset_unit_arithmetic_is_exact_not_float(self, ureg):
        # 摄氏度基准 + 读数必须得到精确分数，而不是 47.000000000000004。
        domain = Domain(
            "window", ureg.Quantity(42, "degC"), ureg.Quantity(52, "degC")
        )
        result = self._build(ureg, domain).recheck()
        magnitude = result.witness.devices["T1"].actual.magnitude
        assert isinstance(magnitude, Fraction)


class TestLinearCheck:
    def test_cross_sheet_check_couples_baselines(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet_a = CalibrationSheet(
            "SA",
            baselines=[
                BaselineSpec("x", ureg.Quantity(0, "kPa"), ureg.Quantity(10, "kPa"))
            ],
            formulas={"identity": identity},
        )
        sheet_b = CalibrationSheet(
            "SB",
            baselines=[
                BaselineSpec("y", ureg.Quantity(0, "kPa"), ureg.Quantity(21, "kPa"))
            ],
            formulas={"identity": identity},
        )
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet_a)
        checker.add_sheet(sheet_b)
        checker.add_linear_check(
            LinearCheck(
                "lc", "SA", "x", "SB", "y", 2, ureg.Quantity(1, "kPa")
            )
        )
        tier = TierRule(
            RoundingRule("half_up_0", 0), ureg.Quantity(5, "kPa")
        )
        checker.add_device(
            Device(
                "P",
                "SA",
                ureg.Quantity(0, "kPa"),
                identity,
                "G",
                baseline_terms=[BaselineTerm("SA", "x", 1)],
                tier=tier,
            )
        )
        checker.add_group(MeterGroup("G", ["P"]))
        result = checker.recheck()
        assert sorted(result.reachable_counts["G"]) == [0, 1]

    def test_tightening_checked_baseline_propagates_to_count(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet_a = CalibrationSheet(
            "SA",
            baselines=[
                BaselineSpec("x", ureg.Quantity(0, "kPa"), ureg.Quantity(10, "kPa"))
            ],
            formulas={"identity": identity},
        )
        sheet_b = CalibrationSheet(
            "SB",
            baselines=[
                BaselineSpec("y", ureg.Quantity(0, "kPa"), ureg.Quantity(21, "kPa"))
            ],
            formulas={"identity": identity},
        )
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet_a)
        checker.add_sheet(sheet_b)
        checker.add_linear_check(
            LinearCheck(
                "lc", "SA", "x", "SB", "y", 2, ureg.Quantity(1, "kPa")
            )
        )
        tier = TierRule(
            RoundingRule("half_up_0", 0), ureg.Quantity(5, "kPa")
        )
        checker.add_device(
            Device(
                "P",
                "SA",
                ureg.Quantity(0, "kPa"),
                identity,
                "G",
                baseline_terms=[BaselineTerm("SA", "x", 1)],
                tier=tier,
            )
        )
        checker.add_group(MeterGroup("G", ["P"]))
        # y <= 5 且 y = 2x + 1 => x <= 2，永远进不了高档。
        sheet_b.baselines["y"].high = ureg.Quantity(5, "kPa")
        result = checker.recheck()
        assert sorted(result.reachable_counts["G"]) == [0]
        witness = result.witness
        x_value = witness.baselines["baseline:SA:x"].magnitude
        y_value = witness.baselines["baseline:SB:y"].magnitude
        assert y_value == 2 * x_value + 1

    def test_check_referencing_unknown_sheet_raises(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(
            CalibrationSheet(
                "SA",
                baselines=[
                    BaselineSpec(
                        "x", ureg.Quantity(0, "kPa"), ureg.Quantity(1, "kPa")
                    )
                ],
                formulas={"identity": identity},
            )
        )
        with pytest.raises(CalibrationError):
            checker.add_linear_check(
                LinearCheck(
                    "lc", "SA", "x", "SB", "y", 1, ureg.Quantity(0, "kPa")
                )
            )


class TestPiecewiseFormula:
    def test_segment_selection(self, ureg):
        formula = CalibrationFormula(
            "piece",
            "kPa",
            "kPa",
            [
                FormulaSegment(1, 0, None),
                FormulaSegment(2, -10, Fraction(10)),
            ],
        )
        assert formula.apply(
            ureg, ureg.Quantity(5, "kPa")
        ).magnitude == Fraction(5)
        assert formula.apply(
            ureg, ureg.Quantity(10, "kPa")
        ).magnitude == Fraction(10)
        assert formula.apply(
            ureg, ureg.Quantity(12, "kPa")
        ).magnitude == Fraction(14)

    def test_empty_formula_rejected(self):
        with pytest.raises(CalibrationError):
            CalibrationFormula("empty", "kPa", "kPa", [])


class TestIncrementalRecheck:
    def _checker(self, ureg):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet_1 = CalibrationSheet("S1", formulas={"identity": identity})
        sheet_2 = CalibrationSheet("S2", formulas={"identity": identity})
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet_1)
        checker.add_sheet(sheet_2)
        checker.add_device(
            Device(
                "a",
                "S1",
                ureg.Quantity(Fraction(199, 100), "kPa"),
                identity,
                "G1",
            )
        )
        checker.add_device(
            Device(
                "b",
                "S2",
                ureg.Quantity(Fraction(199, 100), "kPa"),
                identity,
                "G2",
            )
        )
        checker.add_group(MeterGroup("G1", ["a"]))
        checker.add_group(MeterGroup("G2", ["b"]))
        return checker, sheet_1, sheet_2

    def test_only_coconstrained_group_is_re_audited(self, ureg):
        checker, _, _ = self._checker(ureg)
        checker.recheck()
        result = checker.recheck_sheet("S1")
        assert result.re_audited_groups == ("G1",)
        assert result.group_results["G1"].re_audited is True
        assert result.group_results["G2"].re_audited is False

    def test_linear_check_spreads_reaudit_to_linked_group(self, ureg):
        checker, sheet_1, sheet_2 = self._checker(ureg)
        sheet_1.baselines["z"] = BaselineSpec(
            "z", ureg.Quantity(0, "kPa"), ureg.Quantity(1, "kPa")
        )
        sheet_2.baselines["z"] = BaselineSpec(
            "z", ureg.Quantity(0, "kPa"), ureg.Quantity(1, "kPa")
        )
        checker.add_linear_check(
            LinearCheck(
                "lk", "S1", "z", "S2", "z", 1, ureg.Quantity(0, "kPa")
            )
        )
        result = checker.recheck_sheet("S1")
        assert set(result.re_audited_groups) == {"G1", "G2"}

    def test_unknown_sheet_raises(self, ureg):
        checker, _, _ = self._checker(ureg)
        with pytest.raises(CalibrationError):
            checker.recheck_sheet("nope")


class TestRegistrationAndConversion:
    def test_incompatible_variable_dimension_rejected(self, ureg, pressure_parts):
        _, identity, _ = pressure_parts
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(
            CalibrationSheet("X", formulas={"identity": identity})
        )
        checker.add_variable(
            "t", ureg.Quantity(0, "degC"), ureg.Quantity(1, "degC")
        )
        with pytest.raises(CalibrationError):
            checker.add_device(
                Device(
                    "q",
                    "X",
                    ureg.Quantity(1, "kPa"),
                    identity,
                    "G",
                    variable_terms=[VariableTerm("t", 1)],
                )
            )

    def test_unknown_variable_rejected(self, ureg, pressure_parts):
        _, identity, _ = pressure_parts
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(
            CalibrationSheet("X", formulas={"identity": identity})
        )
        with pytest.raises(CalibrationError):
            checker.add_device(
                Device(
                    "q",
                    "X",
                    ureg.Quantity(1, "kPa"),
                    identity,
                    "G",
                    variable_terms=[VariableTerm("missing", 1)],
                )
            )

    def test_duplicate_registration_rejected(self, ureg, pressure_parts):
        _, identity, _ = pressure_parts
        checker = CalibrationRechecker(ureg)
        sheet = CalibrationSheet("X", formulas={"identity": identity})
        checker.add_sheet(sheet)
        with pytest.raises(CalibrationError):
            checker.add_sheet(sheet)

    def test_plain_conversion_unchanged(self, ureg):
        checker = CalibrationRechecker(ureg)
        converted = checker.convert(
            ureg.Quantity(Fraction(199, 100), "kPa"), "Pa"
        )
        assert converted == ureg.Quantity(Fraction(1990), "Pa")

    def test_claim_against_unknown_group_rejected(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = _four_meter_rechecker(ureg, identity, tier)
        with pytest.raises(CalibrationError):
            checker.recheck({"NOPE": 1})

    def test_device_with_unregistered_group_rejected(self, ureg, pressure_parts):
        _, identity, tier = pressure_parts
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(
            CalibrationSheet("X", formulas={"identity": identity})
        )
        checker.add_variable(
            "d", ureg.Quantity(-1, "kPa"), ureg.Quantity(1, "kPa")
        )
        checker.add_device(
            Device(
                "q",
                "X",
                ureg.Quantity(1, "kPa"),
                identity,
                "GHOST",
                variable_terms=[VariableTerm("d", 1)],
                tier=tier,
            )
        )
        with pytest.raises(CalibrationError):
            checker.recheck()


class TestExactness:
    def test_narrow_count_region_not_missed(self, ureg):
        # 三个分档翻转点夹出一个宽度仅 0.025 的 count=2 区间，
        # 粗网格会漏掉；精确枚举必须报告件数 1/2/3 全部可达。
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet = CalibrationSheet("S", formulas={"identity": identity})
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet)
        checker.add_variable(
            "d", ureg.Quantity(0, "kPa"), ureg.Quantity(1, "kPa")
        )
        tier = TierRule(
            RoundingRule("half_up_1", 1), ureg.Quantity(-1, "kPa")
        )
        specs = [
            (-2, -1),  # -2d - 1
            (-1, 0),   # -d
            (-1, -1),  # -d - 1
        ]
        device_ids = []
        for index, (coeff, const) in enumerate(specs):
            device_id = f"D{index}"
            device_ids.append(device_id)
            checker.add_device(
                Device(
                    device_id,
                    "S",
                    ureg.Quantity(const, "kPa"),
                    identity,
                    "G",
                    variable_terms=[VariableTerm("d", coeff)],
                    tier=tier,
                )
            )
        checker.add_group(MeterGroup("G", device_ids))
        result = checker.recheck()
        assert sorted(result.reachable_counts["G"]) == [1, 2, 3]

    def test_dense_multivariable_model_raises_instead_of_silent_error(
        self, ureg
    ):
        identity = CalibrationFormula(
            "identity", "kPa", "kPa", [FormulaSegment(1, 0)]
        )
        sheet = CalibrationSheet("S", formulas={"identity": identity})
        checker = CalibrationRechecker(ureg)
        checker.add_sheet(sheet)
        checker.add_variable(
            "v0", ureg.Quantity(-2, "kPa"), ureg.Quantity(3, "kPa")
        )
        checker.add_variable(
            "v1", ureg.Quantity(-2, "kPa"), ureg.Quantity(3, "kPa")
        )
        tier = TierRule(
            RoundingRule("half_up_1", 1), ureg.Quantity(1, "kPa")
        )
        checker.add_device(
            Device(
                "D0",
                "S",
                ureg.Quantity(0, "kPa"),
                identity,
                "G",
                variable_terms=[VariableTerm("v0", 1), VariableTerm("v1", 1)],
                tier=tier,
            )
        )
        checker.add_device(
            Device(
                "D1",
                "S",
                ureg.Quantity(0, "kPa"),
                identity,
                "G",
                variable_terms=[VariableTerm("v0", 2), VariableTerm("v1", -1)],
                tier=tier,
            )
        )
        checker.add_group(MeterGroup("G", ["D0", "D1"]))
        with pytest.raises(CalibrationError):
            checker.recheck()
