"""
pint.calibration
~~~~~~~~~~~~~~~~

用校验单复查日结表分档报数的入口。

日结表只给各测点组的高档件数，安装人员需要拿实际压差（或其它实际
读数）复查。本模块把标定方提供的下列资料建成带单位的模型：

- 线性或分段线性换算公式（:class:`CalibrationFormula`）
- 实际适用量域、单位（:class:`Domain`）
- 舍入规则，如十进制半入保留两位（:class:`RoundingRule`）
- 校验单上允许在范围内取值的基准；引用同一张单的所有仪表共用一个
  真实基准（:class:`BaselineSpec` / :class:`CalibrationSheet`）
- 多张校验单之间已签的线性对照（:class:`LinearCheck`）

复查约定：先用实际带单位的值检查适用条件（量域、跨单对照），再在
要求的位置做原有的舍入，最后与分档阈值比较。枚举全程用
:class:`fractions.Fraction` 精确算术，避免浮点误判；证据里的舍入值
用 :class:`decimal.Decimal` 按声明的舍入规则给出。

典型用法见 :class:`CalibrationRechecker`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any, Optional

from .errors import PintError

# 数量各维度内部统一使用的工作单位（Pint 基准单位），仅用于精确建模。
_Number = int | float | Fraction | Decimal


class CalibrationError(PintError):
    """复查模型本身的错误（登记冲突、基准越界、量域不满足等）。"""


class BaselineRangeError(CalibrationError):
    """选定的基准值落在校验单允许范围之外。"""


# ---------------------------------------------------------------------------
# 数值辅助
# ---------------------------------------------------------------------------


def _as_fraction(number: _Number) -> Fraction:
    """把允许的量值类型无损转成 ``Fraction``。

    ``float`` 按其二进制精确值转换；调用方若想要十进制语义，应直接传
    ``str`` / ``Decimal`` / ``Fraction`` 构造读数。
    """
    if isinstance(number, Fraction):
        return number
    if isinstance(number, int):
        return Fraction(number)
    if isinstance(number, Decimal):
        return Fraction(number)
    return Fraction(number)


def _as_decimal(number: _Number) -> Decimal:
    if isinstance(number, Decimal):
        return number
    if isinstance(number, Fraction):
        return Decimal(number.numerator) / Decimal(number.denominator)
    return Decimal(str(number))


def round_half_up(value: Fraction, places: int) -> Fraction:
    """十进制四舍五入（半入，即半点远离零），保留 ``places`` 位小数。"""
    scale = 10**places
    scaled = value * scale
    if scaled >= 0:
        rounded = math.floor(scaled + Fraction(1, 2))
    else:
        rounded = math.ceil(scaled - Fraction(1, 2))
    return Fraction(rounded, scale)


def _linear(x: _Number, slope: _Number, intercept: _Number) -> _Number:
    """按输入量值的类型做线性计算，尽量保持 Fraction/Decimal 不退化。"""
    if isinstance(x, Fraction) or isinstance(slope, Fraction) or isinstance(intercept, Fraction):
        return _as_fraction(x) * _as_fraction(slope) + _as_fraction(intercept)
    if isinstance(x, Decimal) or isinstance(slope, Decimal) or isinstance(intercept, Decimal):
        return _as_decimal(x) * _as_decimal(slope) + _as_decimal(intercept)
    return x * slope + intercept


# ---------------------------------------------------------------------------
# 舍入规则
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoundingRule:
    """在指定位置执行的舍入规则。

    Parameters
    ----------
    name
        规则名称（如 ``"half_up_2"``）。
    places
        保留的小数位数。
    rounding
        :mod:`decimal` 舍入常量，默认十进制半入（``ROUND_HALF_UP``）。
    """

    name: str
    places: int
    rounding: str = ROUND_HALF_UP

    def round_fraction(self, value: Fraction) -> Fraction:
        if self.rounding != ROUND_HALF_UP:
            # 精确枚举目前只需要半入；其它模式走 Decimal 路径。
            return _as_fraction(self.round_decimal(value))
        return round_half_up(value, self.places)

    def round_decimal(self, value: _Number) -> Decimal:
        return _as_decimal(value).quantize(
            Decimal(1).scaleb(-self.places), rounding=self.rounding
        )


# ---------------------------------------------------------------------------
# 换算公式与量域
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FormulaSegment:
    """分段线性公式的一段：``x >= breakpoint`` 时 ``y = slope * x + intercept``。

    ``breakpoint`` 以公式输入单位表示；第一段用 ``None`` 表示负无穷。
    """

    slope: _Number
    intercept: _Number
    breakpoint: Optional[_Number] = None


class CalibrationFormula:
    """标定方提供的线性或分段线性换算公式。

    分段按输入断点从大到小匹配；单段线性公式只传一个 :class:`FormulaSegment`。
    """

    def __init__(
        self,
        formula_id: str,
        input_unit: str,
        output_unit: str,
        segments: list[FormulaSegment],
    ) -> None:
        if not segments:
            raise CalibrationError(f"公式 {formula_id!r} 至少需要一段")
        ordered = sorted(
            segments,
            key=lambda seg: (seg.breakpoint is not None, seg.breakpoint),
        )
        self.formula_id = formula_id
        self.input_unit = input_unit
        self.output_unit = output_unit
        self.segments = tuple(ordered)

    def _select_segment(self, x: _Number) -> FormulaSegment:
        chosen = self.segments[0]
        for segment in self.segments:
            if segment.breakpoint is None:
                chosen = segment
            elif x >= segment.breakpoint:
                chosen = segment
        return chosen

    def apply(self, ureg: Any, quantity: Any) -> Any:
        """对带单位读数执行换算，返回输出单位的 Pint 量。"""
        x_quantity = quantity.to(self.input_unit)
        x = x_quantity.magnitude
        segment = self._select_segment(x)
        y = _linear(x, segment.slope, segment.intercept)
        return ureg.Quantity(y, self.output_unit)

    def __repr__(self) -> str:
        return (
            f"CalibrationFormula({self.formula_id!r}, {self.input_unit!r} -> "
            f"{self.output_unit!r}, {len(self.segments)} 段)"
        )


@dataclass(frozen=True)
class Domain:
    """实际适用量域，边界默认闭区间。"""

    name: str
    low: Any
    high: Any
    low_inclusive: bool = True
    high_inclusive: bool = True

    def evaluate(self, quantity: Any) -> "DomainResult":
        """检查带单位的实际值是否落在量域内（含边界标记）。"""
        converted = quantity.to(self.low.units)
        value = _as_fraction(converted.magnitude)
        low = _as_fraction(self.low.magnitude)
        high = _as_fraction(self.high.magnitude)
        above_low = value >= low if self.low_inclusive else value > low
        below_high = value <= high if self.high_inclusive else value < high
        at_boundary = value == low or value == high
        return DomainResult(
            inside=bool(above_low and below_high),
            at_boundary=bool(at_boundary),
            quantity=converted,
        )


@dataclass(frozen=True)
class DomainResult:
    inside: bool
    at_boundary: bool
    quantity: Any


# ---------------------------------------------------------------------------
# 校验单、基准与跨单线性对照
# ---------------------------------------------------------------------------


@dataclass
class BaselineSpec:
    """校验单上允许在 ``[low, high]`` 内取值的基准。"""

    name: str
    low: Any
    high: Any
    value: Optional[Any] = None

    def choose(self, quantity: Any) -> None:
        chosen = quantity.to(self.low.units)
        if not (
            _as_fraction(self.low.magnitude)
            <= _as_fraction(chosen.magnitude)
            <= _as_fraction(self.high.to(self.low.units).magnitude)
        ):
            raise BaselineRangeError(
                f"基准 {self.name!r} 取值 {quantity} 超出允许范围 "
                f"[{self.low}, {self.high}]"
            )
        self.value = quantity


class CalibrationSheet:
    """一张校验单：基准、量域、公式的载体。"""

    def __init__(
        self,
        sheet_id: str,
        baselines: Optional[list[BaselineSpec]] = None,
        formulas: Optional[dict[str, CalibrationFormula]] = None,
    ) -> None:
        self.sheet_id = sheet_id
        self.baselines: dict[str, BaselineSpec] = {
            spec.name: spec for spec in (baselines or [])
        }
        self.formulas = dict(formulas or {})

    def baseline(self, name: str) -> BaselineSpec:
        try:
            return self.baselines[name]
        except KeyError:
            raise CalibrationError(
                f"校验单 {self.sheet_id!r} 上没有基准 {name!r}"
            ) from None

    def choose_baseline(self, name: str, quantity: Any) -> None:
        self.baseline(name).choose(quantity)


@dataclass(frozen=True)
class LinearCheck:
    """两张校验单之间已签的线性对照：``to_value = slope * from_value + intercept``。

    两边单位可以不同，复查时按带单位量换算到同一单位后精确比较。
    """

    check_id: str
    from_sheet: str
    from_baseline: str
    to_sheet: str
    to_baseline: str
    slope: _Number
    intercept: Any


# ---------------------------------------------------------------------------
# 分档规则与设备
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TierRule:
    """进高档规则：在 ``rule`` 舍入后，达到 ``threshold`` 即进档。"""

    rule: RoundingRule
    threshold: Any
    direction: str = "ge"

    def __post_init__(self) -> None:
        if self.direction != "ge":
            raise CalibrationError("目前仅支持 >= 阈值的进档方向")

    def crossing(self) -> Fraction:
        """半入舍入后越过阈值的实际值分界（阈值单位下的精确分数）。"""
        threshold = _as_fraction(self.threshold.magnitude)
        half = Fraction(1, 2 * 10**self.rule.places)
        return threshold - half


@dataclass(frozen=True)
class BaselineTerm:
    """设备实际值对某张校验单基准的线性引用（如另一批温度基准）。"""

    sheet_id: str
    baseline_name: str
    coefficient: _Number = 1


@dataclass(frozen=True)
class VariableTerm:
    """设备有效结果对命名共享变量（如同一个 d）的引用。

    变量的单位与取值范围在 :meth:`CalibrationRechecker.add_variable`
    登记时确定，这里只给系数，避免同一变量出现两套单位。
    """

    variable: str
    coefficient: _Number = 1


class Device:
    """一台待复查的仪表。

    Parameters
    ----------
    device_id
        设备编号。
    sheet_id
        引用的校验单。
    reading
        原始实际读数（带单位）。
    formula
        校验单上的换算公式。
    group_id
        所属测点组。
    variable_terms
        有效结果上叠加的共享变量项（如 ``+d`` / ``-d``）。
    baseline_terms
        有效结果引用的基准项（带系数）。
    domain
        变换后实际值必须满足的适用量域；没有则不做量域检查。
    tier
        分档规则；为 ``None`` 时只做量域/对照核查，不计高档件数。
    """

    def __init__(
        self,
        device_id: str,
        sheet_id: str,
        reading: Any,
        formula: CalibrationFormula,
        group_id: str,
        variable_terms: Optional[list[VariableTerm]] = None,
        baseline_terms: Optional[list[BaselineTerm]] = None,
        domain: Optional[Domain] = None,
        tier: Optional[TierRule] = None,
    ) -> None:
        self.device_id = device_id
        self.sheet_id = sheet_id
        self.reading = reading
        self.formula = formula
        self.group_id = group_id
        self.variable_terms = tuple(variable_terms or [])
        self.baseline_terms = tuple(baseline_terms or [])
        self.domain = domain
        self.tier = tier


@dataclass
class MeterGroup:
    """测点组：日结表上按组申报高档件数。"""

    group_id: str
    device_ids: list[str]
    claimed_count: Optional[int] = None


# ---------------------------------------------------------------------------
# 精确线性表达式与复查结论
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Expr:
    """基准单位下的线性表达式 ``const + sum(coeff[var] * var)``，系数均为 Fraction。"""

    const: Fraction
    coeffs: dict[str, Fraction]
    unit: Any

    def evaluate(self, assignment: dict[str, Fraction]) -> Fraction:
        total = self.const
        for name, coeff in self.coeffs.items():
            total += coeff * assignment[name]
        return total


@dataclass(frozen=True)
class _Affine:
    """有理系数仿射式 ``sum(coeff[var] * var) + const``。

    量域与分档约束统一取非负侧（``>= 0``）；跨单线性对照在消元阶段单独
    处理为等式，不在此处标记。
    """

    coeffs: dict[str, Fraction]
    const: Fraction

    def evaluate(self, assignment: dict[str, Fraction]) -> Fraction:
        total = self.const
        for name, coeff in self.coeffs.items():
            total += coeff * assignment[name]
        return total


@dataclass(frozen=True)
class DeviceEvidence:
    device_id: str
    reading: Any
    transformed: Any
    actual: Any
    domain_inside: Optional[bool]
    at_boundary: bool
    rounded: Optional[str]
    is_high: Optional[bool]


@dataclass(frozen=True)
class Witness:
    """一组可行取值及其完整证据链。"""

    variables: dict[str, Any]
    baselines: dict[str, Any]
    devices: dict[str, DeviceEvidence]
    counts: dict[str, int]


@dataclass
class GroupRecheck:
    group_id: str
    claimed_count: Optional[int]
    reachable_counts: set[int]
    re_audited: bool


@dataclass
class RecheckResult:
    """一次复查的结论。"""

    feasible: bool
    claimed: dict[str, int]
    reachable_counts: dict[str, set[int]]
    feasible_vectors: set[tuple[int, ...]]
    witness: Optional[Witness]
    gaps: list[str] = field(default_factory=list)
    group_results: dict[str, GroupRecheck] = field(default_factory=dict)
    re_audited_groups: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.feasible and not self.gaps


# ---------------------------------------------------------------------------
# 复查入口
# ---------------------------------------------------------------------------


class CalibrationRechecker:
    """登记校验单与测点组、用实际表复查报数的入口。

    一个复查器绑定一个 :class:`~pint.UnitRegistry`，所有传入的 Pint 量
    都应由该 registry 构造。不带分档校验的普通单位换算仍直接走 Pint，
    见 :meth:`convert`，本模块不改变其行为。
    """

    def __init__(self, ureg: Any) -> None:
        self.ureg = ureg
        self.sheets: dict[str, CalibrationSheet] = {}
        self.variables: dict[str, tuple[Any, Any]] = {}
        self.devices: dict[str, Device] = {}
        self.groups: dict[str, MeterGroup] = {}
        self.linear_checks: list[LinearCheck] = []
        self._cache: dict[str, GroupRecheck] = {}

    # -- 登记 -------------------------------------------------------------

    def add_sheet(self, sheet: CalibrationSheet) -> None:
        if sheet.sheet_id in self.sheets:
            raise CalibrationError(f"校验单 {sheet.sheet_id!r} 已登记")
        self.sheets[sheet.sheet_id] = sheet

    def add_variable(self, name: str, low: Any, high: Any) -> None:
        """登记命名共享变量及其闭区间取值范围（带单位）。"""
        if name in self.variables:
            raise CalibrationError(f"变量 {name!r} 已登记")
        low.to(high.units)
        self.variables[name] = (low, high)

    def add_linear_check(self, check: LinearCheck) -> None:
        for sheet_id in (check.from_sheet, check.to_sheet):
            if sheet_id not in self.sheets:
                raise CalibrationError(f"线性对照引用了未登记的校验单 {sheet_id!r}")
        self.linear_checks.append(check)

    def add_device(self, device: Device) -> None:
        if device.device_id in self.devices:
            raise CalibrationError(f"设备 {device.device_id!r} 已登记")
        if device.sheet_id not in self.sheets:
            raise CalibrationError(
                f"设备 {device.device_id!r} 引用了未登记的校验单 {device.sheet_id!r}"
            )
        output_unit = device.formula.output_unit
        for term in device.variable_terms:
            if term.variable not in self.variables:
                raise CalibrationError(
                    f"设备 {device.device_id!r} 引用了未登记的变量 {term.variable!r}"
                )
            var_unit = self.variables[term.variable][0].units
            if not self.ureg.Quantity(1, var_unit).is_compatible_with(output_unit):
                raise CalibrationError(
                    f"设备 {device.device_id!r} 的变量 {term.variable!r} 单位 "
                    f"{var_unit} 与公式输出单位 {output_unit} 量纲不兼容"
                )
        for term in device.baseline_terms:
            if term.sheet_id not in self.sheets:
                raise CalibrationError(
                    f"设备 {device.device_id!r} 引用了未登记的校验单 {term.sheet_id!r}"
                )
            spec = self.sheets[term.sheet_id].baseline(term.baseline_name)
            if not self.ureg.Quantity(1, spec.low.units).is_compatible_with(output_unit):
                raise CalibrationError(
                    f"设备 {device.device_id!r} 的基准 {term.baseline_name!r} 单位 "
                    f"{spec.low.units} 与公式输出单位 {output_unit} 量纲不兼容"
                )
        self.devices[device.device_id] = device

    def add_group(self, group: MeterGroup) -> None:
        for device_id in group.device_ids:
            if device_id not in self.devices:
                raise CalibrationError(
                    f"测点组 {group.group_id!r} 引用了未登记的设备 {device_id!r}"
                )
        self.groups[group.group_id] = group

    def convert(self, quantity: Any, unit: str) -> Any:
        """普通单位换算，照旧直接委托给 Pint（不做分档校验）。"""
        return quantity.to(unit)

    # -- 精确建模 ----------------------------------------------------------

    def _baseline_var(self, sheet_id: str, name: str) -> str:
        return f"baseline:{sheet_id}:{name}"

    def _all_variables(self) -> dict[str, tuple[Fraction, Fraction, Any]]:
        """返回每个变量（含基准变量）在其登记单位下的数值范围与单位。

        变量按登记单位的数值建模，跨单位叠加时用增量（delta）因子，避免
        摄氏度等偏移单位被误做绝对换算。
        """
        variables: dict[str, tuple[Fraction, Fraction, Any]] = {}
        for name, (low, high) in self.variables.items():
            variables[name] = (
                _as_fraction(low.magnitude),
                _as_fraction(high.to(low.units).magnitude),
                low.units,
            )
        for sheet in self.sheets.values():
            for spec in sheet.baselines.values():
                var = self._baseline_var(sheet.sheet_id, spec.name)
                if spec.value is not None:
                    chosen = _as_fraction(spec.value.to(spec.low.units).magnitude)
                    variables[var] = (chosen, chosen, spec.low.units)
                else:
                    variables[var] = (
                        _as_fraction(spec.low.magnitude),
                        _as_fraction(spec.high.to(spec.low.units).magnitude),
                        spec.low.units,
                    )
        return variables

    def _delta_factor(self, src_unit: Any, work_unit: Any) -> Fraction:
        """源单位上的一个增量换算到工作单位后的精确系数。

        对偏移单位（如摄氏度）必须用差值而不是绝对零点换算：1°C 的增量
        等于 1 K，而不是 274.15 K。
        """
        if src_unit == work_unit:
            return Fraction(1)
        delta = self.ureg.Quantity(2, src_unit) - self.ureg.Quantity(1, src_unit)
        converted = delta.to(work_unit)
        return _as_fraction(converted.magnitude)

    def _build_expr(self, device: Device) -> tuple[_Expr, Any]:
        """构建设备有效结果在工作（基准）单位下的仿射表达式。

        常数项取公式输出的绝对换算值；共享变量与基准项按登记单位的数值
        配增量因子计入，保证偏移单位语义正确。
        """
        sheet = self.sheets[device.sheet_id]
        formula = device.formula
        if formula.formula_id not in sheet.formulas:
            raise CalibrationError(
                f"设备 {device.device_id!r} 的公式 {formula.formula_id!r} "
                f"不在校验单 {device.sheet_id!r} 上"
            )
        x = device.reading.to(formula.input_unit).magnitude
        segment = formula._select_segment(x)
        # 归一化为 Fraction 再换算基准单位，避免 int/float 量值在偏移单位
        # （如摄氏度）上走 Pint 的浮点路径污染精确枚举。
        y = _as_fraction(_linear(x, segment.slope, segment.intercept))
        output = self.ureg.Quantity(y, formula.output_unit)
        work = output.to_base_units()
        coeffs: dict[str, Fraction] = {}
        for term in device.variable_terms:
            registered_unit = self.variables[term.variable][0].units
            factor = self._delta_factor(registered_unit, work.units)
            coeffs[term.variable] = coeffs.get(term.variable, Fraction(0)) + (
                _as_fraction(term.coefficient) * factor
            )
        for term in device.baseline_terms:
            spec = self.sheets[term.sheet_id].baseline(term.baseline_name)
            factor = self._delta_factor(spec.low.units, work.units)
            var = self._baseline_var(term.sheet_id, term.baseline_name)
            coeffs[var] = coeffs.get(var, Fraction(0)) + (
                _as_fraction(term.coefficient) * factor
            )
        return _Expr(_as_fraction(work.magnitude), coeffs, work.units), output

    def _device_constraints(
        self, device: Device, expr: "_Expr"
    ) -> tuple[list[tuple["_Affine", bool]], list["_Affine"]]:
        """返回设备的硬约束（量域）与软约束（分档翻转）。

        硬约束是 ``(仿射式, 是否含边界)``：量域必须满足，违反则整组取值不可行；
        软约束是分档翻转面 ``a·x + b >= 0``，两侧都合法，只决定高档计数。
        """
        hard: list[tuple[_Affine, bool]] = []
        soft: list[_Affine] = []
        if device.domain is not None:
            domain = device.domain
            low = self.ureg.Quantity(
                _as_fraction(domain.low.magnitude), domain.low.units
            ).to(expr.unit)
            high = self.ureg.Quantity(
                _as_fraction(domain.high.magnitude), domain.high.units
            ).to(expr.unit)
            low_fraction = _as_fraction(low.magnitude)
            high_fraction = _as_fraction(high.magnitude)
            # 实际值 >= 量域下限
            hard.append(
                (_Affine(dict(expr.coeffs), expr.const - low_fraction),
                 domain.low_inclusive)
            )
            # 量域上限 >= 实际值
            hard.append(
                (_Affine(
                    {name: -coeff for name, coeff in expr.coeffs.items()},
                    high_fraction - expr.const,
                ), domain.high_inclusive)
            )
        if device.tier is not None:
            # 半入后越过阈值，等价于实际值 >= 阈值 - 半个最小计数单位。
            crossing = self.ureg.Quantity(
                device.tier.crossing(), device.tier.threshold.units
            ).to(expr.unit)
            soft.append(
                _Affine(
                    dict(expr.coeffs),
                    expr.const - _as_fraction(crossing.magnitude),
                )
            )
        return hard, soft

    def _check_constraints(self) -> list["_Affine"]:
        """跨单线性对照整理成各自登记单位数值下的等式 ``y - m·x - b = 0``。"""
        constraints: list[_Affine] = []
        for check in self.linear_checks:
            to_spec = self.sheets[check.to_sheet].baseline(check.to_baseline)
            intercept = (
                self.ureg.Quantity(
                    _as_fraction(check.intercept.magnitude), check.intercept.units
                )
                .to(to_spec.low.units)
            )
            from_var = self._baseline_var(check.from_sheet, check.from_baseline)
            to_var = self._baseline_var(check.to_sheet, check.to_baseline)
            constraints.append(
                _Affine(
                    {to_var: Fraction(1), from_var: -_as_fraction(check.slope)},
                    -_as_fraction(intercept.magnitude),
                )
            )
        return constraints

    # -- 枚举 --------------------------------------------------------------

    #: 分支定界访问的盒子上限，超过则判定模型超出精确枚举能力。
    _NODE_LIMIT = 20000

    def _eliminate_equalities(
        self,
        variables: dict[str, tuple[Fraction, Fraction, Any]],
        equalities: list["_Affine"],
    ) -> tuple[dict[str, "_Affine"], list[str]]:
        """高斯消元把等式（含已固定变量）写成自由变量上的枢轴表达式。

        返回 ``(pivot_expr, free_vars)``：每个枢轴变量等于一个只含自由变量
        的 :class:`_Affine`；线性对照因此把可行空间降到真正的自由维，避免
        在低维可行集上做笛卡尔爆炸。
        """
        rows: list[tuple[dict[str, Fraction], Fraction]] = []
        pivot_of: dict[str, int] = {}

        seeds = list(equalities)
        for name, (low, high, _) in variables.items():
            if low == high:
                seeds.append(_Affine({name: Fraction(1)}, -low))

        for seed in seeds:
            work = dict(seed.coeffs)
            const = seed.const
            progress = True
            while progress:
                progress = False
                for var in list(work):
                    if var in pivot_of and work[var] != 0:
                        row_coeffs, row_const = rows[pivot_of[var]]
                        factor = work[var] / row_coeffs[var]
                        for row_var, row_coeff in row_coeffs.items():
                            work[row_var] = (
                                work.get(row_var, Fraction(0)) - factor * row_coeff
                            )
                        const -= factor * row_const
                        work = {k: v for k, v in work.items() if v != 0}
                        progress = True
            if not work:
                if const != 0:
                    raise CalibrationError(
                        "线性对照与已固定基准互相矛盾，不存在任何可行取值；"
                        "请先核查跨单对照或基准取值"
                    )
                continue
            pivot = next(iter(work))
            pivot_coeff = work[pivot]
            normalized = {var: coeff / pivot_coeff for var, coeff in work.items()}
            rows.append((normalized, const / pivot_coeff))
            pivot_of[pivot] = len(rows) - 1

        free_vars = [name for name in variables if name not in pivot_of]
        pivot_expr: dict[str, _Affine] = {}
        for coeffs, const in reversed(rows):
            pivot = next(iter(coeffs))
            reduced: dict[str, Fraction] = {}
            reduced_const = const
            for var, coeff in coeffs.items():
                if var == pivot:
                    continue
                if var in pivot_expr:
                    nested = pivot_expr[var]
                    for free_var, nested_coeff in nested.coeffs.items():
                        reduced[free_var] = (
                            reduced.get(free_var, Fraction(0))
                            + coeff * nested_coeff
                        )
                    reduced_const += coeff * nested.const
                else:
                    reduced[var] = reduced.get(var, Fraction(0)) + coeff
            # pivot + reduced·free + reduced_const = 0
            pivot_expr[pivot] = _Affine(
                {var: -coeff for var, coeff in reduced.items()},
                -reduced_const,
            )
        return pivot_expr, free_vars

    def _to_free_space(
        self, affine: "_Affine", pivot_expr: dict[str, "_Affine"]
    ) -> "_Affine":
        """把含枢轴变量的仿射式改写为只含自由变量。"""
        coeffs: dict[str, Fraction] = {}
        const = affine.const
        for var, coeff in affine.coeffs.items():
            if var in pivot_expr:
                nested = pivot_expr[var]
                for free_var, nested_coeff in nested.coeffs.items():
                    coeffs[free_var] = (
                        coeffs.get(free_var, Fraction(0)) + coeff * nested_coeff
                    )
                const += coeff * nested.const
            else:
                coeffs[var] = coeffs.get(var, Fraction(0)) + coeff
        return _Affine({k: v for k, v in coeffs.items() if v != 0}, const)

    def _pivot_bounds(
        self,
        variables: dict[str, tuple[Fraction, Fraction, Any]],
        pivot_expr: dict[str, "_Affine"],
    ) -> list[tuple["_Affine", bool]]:
        """枢轴变量允许区间投影到自由变量上的硬约束 ``low <= expr <= high``。"""
        bounds: list[tuple[_Affine, bool]] = []
        for pivot, expr in pivot_expr.items():
            low, high, _ = variables[pivot]
            bounds.append((_Affine(dict(expr.coeffs), expr.const - low), True))
            bounds.append((
                _Affine(
                    {var: -coeff for var, coeff in expr.coeffs.items()},
                    high - expr.const,
                ),
                True,
            ))
        return bounds

    #: 单个自由变量的事件点上限，超过则判定模型超出精确枚举能力。
    _SAMPLE_LIMIT = 500

    def _hard_holds(
        self,
        point: dict[str, Fraction],
        hard: list[tuple["_Affine", bool]],
    ) -> bool:
        for affine, inclusive in hard:
            value = affine.evaluate(point)
            if inclusive:
                if value < 0:
                    return False
            elif value <= 0:
                return False
        return True

    @staticmethod
    def _cartesian(
        samples: dict[str, list[Fraction]], names: list[str]
    ) -> list[dict[str, Fraction]]:
        if not names:
            return [{}]
        results: list[dict[str, Fraction]] = []
        first, *rest = names
        for value in samples[first]:
            for tail in CalibrationRechecker._cartesian(samples, rest):
                results.append({first: value, **tail})
        return results

    def _build_free_samples(
        self,
        variables: dict[str, tuple[Fraction, Fraction, Any]],
        free_vars: list[str],
        event_affines: list["_Affine"],
    ) -> dict[str, list[Fraction]]:
        """在自由变量空间做事件点闭包并补中点。

        跨单线性对照已由 :meth:`_eliminate_equalities` 消元，这里只剩设备
        量域与分档的有限个仿射超平面。一维（题面中单个共享变量 d）走精确
        根收集；多维沿坐标轴求超平面与当前事件网格的交点，闭包到不动点，
        则相邻事件点之间没有任何状态翻转；再补中点即可让每个可行开单元都
        有代表点，边界单元由事件点本身覆盖。
        """
        samples: dict[str, list[Fraction]] = {
            name: [variables[name][0], variables[name][1]] for name in free_vars
        }

        if len(free_vars) == 1:
            name = free_vars[0]
            low, high, _ = variables[name]
            roots = [low, high]
            for affine in event_affines:
                coeff = affine.coeffs.get(name)
                if not coeff:
                    continue
                root = -affine.const / coeff
                if low <= root <= high:
                    roots.append(root)
            ordered = sorted(set(roots))
            expanded = list(ordered)
            for left, right in zip(ordered, ordered[1:]):
                expanded.append((left + right) / 2)
            return {name: sorted(set(expanded))}

        changed = True
        while changed:
            changed = False
            for affine in event_affines:
                for target, target_coeff in affine.coeffs.items():
                    if target not in samples:
                        continue
                    others = [name for name in affine.coeffs if name != target]
                    for assignment in self._cartesian(samples, others):
                        value = -affine.const
                        for other in others:
                            value -= affine.coeffs[other] * assignment[other]
                        value /= target_coeff
                        low, high, _ = variables[target]
                        if low <= value <= high and value not in samples[target]:
                            if len(samples[target]) >= self._SAMPLE_LIMIT:
                                raise CalibrationError(
                                    f"变量 {target!r} 的状态翻转点超过 "
                                    f"{self._SAMPLE_LIMIT} 个，模型超出精确枚举"
                                    "能力；请固定部分基准或缩小共享变量范围"
                                )
                            samples[target].append(value)
                            changed = True

        filled: dict[str, list[Fraction]] = {}
        for name, points in samples.items():
            low, high, _ = variables[name]
            ordered = sorted(set(points))
            expanded = list(ordered)
            for left, right in zip(ordered, ordered[1:]):
                expanded.append((left + right) / 2)
            filled[name] = sorted(set(expanded))
        return filled

    def _back_substitute(
        self,
        free_assignment: dict[str, Fraction],
        pivot_expr: dict[str, "_Affine"],
        all_names: list[str],
    ) -> dict[str, Fraction]:
        """由自由变量取值恢复全部变量（含枢轴）的完整取值。"""
        assignment = dict(free_assignment)
        for name in all_names:
            if name in pivot_expr:
                assignment[name] = pivot_expr[name].evaluate(assignment)
        return assignment

    def _evaluate(
        self,
        device_models: list[tuple[Device, _Expr]],
        assignment: dict[str, Fraction],
    ) -> tuple[dict[str, DeviceEvidence], dict[str, int], Optional[str]]:
        evidence: dict[str, DeviceEvidence] = {}
        counts = {group_id: 0 for group_id in self.groups}
        for device, expr in device_models:
            actual_fraction = expr.evaluate(assignment)
            actual_quantity = self.ureg.Quantity(actual_fraction, expr.unit)
            if device.tier is not None:
                display_unit = device.tier.threshold.units
            elif device.domain is not None:
                display_unit = device.domain.low.units
            else:
                display_unit = device.formula.output_unit
            actual_display = actual_quantity.to(display_unit)
            domain_inside: Optional[bool] = None
            at_boundary = False
            if device.domain is not None:
                result = device.domain.evaluate(actual_quantity)
                domain_inside = result.inside
                at_boundary = result.at_boundary
                if not result.inside:
                    return evidence, counts, (
                        f"设备 {device.device_id!r} 变换后的实际值 "
                        f"{result.quantity} 不在量域 {device.domain.name!r} 内"
                    )
            rounded_text: Optional[str] = None
            is_high: Optional[bool] = None
            if device.tier is not None:
                in_tier_unit = actual_quantity.to(device.tier.threshold.units)
                rounded_fraction = device.tier.rule.round_fraction(
                    _as_fraction(in_tier_unit.magnitude)
                )
                rounded_text = format(
                    device.tier.rule.round_decimal(rounded_fraction), "f"
                )
                threshold = _as_fraction(device.tier.threshold.magnitude)
                is_high = bool(rounded_fraction >= threshold)
                if is_high:
                    counts[device.group_id] += 1
            evidence[device.device_id] = DeviceEvidence(
                device_id=device.device_id,
                reading=device.reading,
                transformed=self._transformed(device),
                actual=actual_display,
                domain_inside=domain_inside,
                at_boundary=at_boundary,
                rounded=rounded_text,
                is_high=is_high,
            )
        return evidence, counts, None

    def _transformed(self, device: Device) -> Any:
        """公式直接输出（未叠加共享变量/基准项），用于证据展示。"""
        output = device.formula.apply(self.ureg, device.reading)
        return self.ureg.Quantity(_as_fraction(output.magnitude), output.units)

    def _make_witness(
        self,
        assignment: dict[str, Fraction],
        variables: dict[str, tuple[Fraction, Fraction, Any]],
        evidence: dict[str, DeviceEvidence],
        counts: dict[str, int],
    ) -> Witness:
        variable_values: dict[str, Any] = {}
        baseline_values: dict[str, Any] = {}
        for name, value in assignment.items():
            quantity = self.ureg.Quantity(value, variables[name][2])
            if name.startswith("baseline:"):
                baseline_values[name] = quantity
            else:
                variable_values[name] = quantity
        return Witness(
            variables=variable_values,
            baselines=baseline_values,
            devices=evidence,
            counts=dict(counts),
        )

    # -- 复查入口 ----------------------------------------------------------

    def recheck(
        self,
        claimed: Optional[dict[str, int]] = None,
        re_audited_groups: Optional[tuple[str, ...]] = None,
    ) -> RecheckResult:
        """按实际表复查申报件数。

        Parameters
        ----------
        claimed
            各组申报的高档件数，如 ``{"AB": 0, "CD": 2}``；缺省取各组登记
            时的 :attr:`MeterGroup.claimed_count`。
        re_audited_groups
            增量复查时由 :meth:`recheck_sheet` 传入，表示本次实际重核的
            共同约束组；其它组沿用上次结论。
        """
        claimed = dict(claimed or {})
        for group in self.groups.values():
            if group.group_id not in claimed and group.claimed_count is not None:
                claimed[group.group_id] = group.claimed_count
        unknown = set(claimed) - set(self.groups)
        if unknown:
            raise CalibrationError(f"申报引用了未登记的测点组: {sorted(unknown)}")
        orphan_groups = {
            device.group_id
            for device in self.devices.values()
            if device.group_id not in self.groups
        }
        if orphan_groups:
            raise CalibrationError(
                f"设备引用了未登记的测点组: {sorted(orphan_groups)}"
            )

        variables = self._all_variables()
        device_models = [
            (device, self._build_expr(device)[0]) for device in self.devices.values()
        ]
        equalities = self._check_constraints()
        pivot_expr, free_vars = self._eliminate_equalities(variables, equalities)

        hard_free: list[tuple[_Affine, bool]] = []
        event_affines: list[_Affine] = []
        for device, expr in device_models:
            hard, soft = self._device_constraints(device, expr)
            for affine, inclusive in hard:
                projected = self._to_free_space(affine, pivot_expr)
                hard_free.append((projected, inclusive))
                event_affines.append(projected)
            for affine in soft:
                event_affines.append(
                    self._to_free_space(affine, pivot_expr)
                )
        # 枢轴变量允许区间：既参与事件点闭包，又是必须满足的硬约束。
        for bound, inclusive in self._pivot_bounds(variables, pivot_expr):
            hard_free.append((bound, inclusive))
            event_affines.append(bound)
        samples = self._build_free_samples(
            variables, free_vars, event_affines
        )

        all_names = list(variables)
        feasible_vectors: set[tuple[int, ...]] = set()
        reachable: dict[str, set[int]] = {group_id: set() for group_id in self.groups}
        witness_by_vector: dict[tuple[int, ...], Witness] = {}
        gaps: list[str] = []

        group_order = list(self.groups)
        for free_assignment in self._cartesian(samples, free_vars):
            if not self._hard_holds(free_assignment, hard_free):
                continue
            raw_assignment = self._back_substitute(
                free_assignment, pivot_expr, all_names
            )
            evidence, counts, violation = self._evaluate(device_models, raw_assignment)
            if violation is not None:
                continue
            vector = tuple(counts[group_id] for group_id in group_order)
            feasible_vectors.add(vector)
            for group_id, count in counts.items():
                reachable[group_id].add(count)
            if vector not in witness_by_vector:
                witness_by_vector[vector] = self._make_witness(
                    raw_assignment, variables, evidence, counts
                )

        if not feasible_vectors:
            gaps.append(
                "不存在任何满足全部量域与跨单对照的取值，无法支持任何申报；"
                "请先核查量域关联或温度基准引用"
            )

        witness: Optional[Witness] = None
        if claimed:
            # 未申报的组不参与联合判定，但证据仍会展示其真实件数。
            declared = tuple(
                claimed[group_id] if group_id in claimed else None
                for group_id in group_order
            )
            matched = None
            for vector, candidate in witness_by_vector.items():
                if all(
                    declared[index] is None or declared[index] == vector[index]
                    for index in range(len(group_order))
                ):
                    matched = vector
                    witness = candidate
                    break
            if matched is None and feasible_vectors:
                parts = [
                    f"{group_id} 组真实可达件数为 {sorted(reachable[group_id])}"
                    for group_id in group_order
                    if group_id in claimed
                ]
                gaps.append(
                    "联合申报 "
                    + ", ".join(f"{g}={n}" for g, n in claimed.items())
                    + " 没有任何同批真实取值可以支持；"
                    + "；".join(parts)
                )
        elif witness_by_vector:
            # 没有具体申报时，给一套默认可行取值作为证据样例。
            witness = next(iter(witness_by_vector.values()))

        group_results: dict[str, GroupRecheck] = {}
        audited = re_audited_groups or tuple(group_order)
        for group_id in group_order:
            group = self.groups[group_id]
            if group_id not in audited and group_id in self._cache:
                # 增量复查：未受新校验单共同约束的组沿用上次结论。
                group_results[group_id] = replace(
                    self._cache[group_id], re_audited=False
                )
                continue
            result = GroupRecheck(
                group_id=group_id,
                claimed_count=claimed.get(group_id, group.claimed_count),
                reachable_counts=set(reachable[group_id]),
                re_audited=True,
            )
            group_results[group_id] = result
            self._cache[group_id] = result

        feasible = witness is not None if claimed else bool(feasible_vectors)
        return RecheckResult(
            feasible=feasible,
            claimed=claimed,
            reachable_counts={key: set(value) for key, value in reachable.items()},
            feasible_vectors=set(feasible_vectors),
            witness=witness,
            gaps=gaps,
            group_results=group_results,
            re_audited_groups=audited,
        )

    def recheck_sheet(self, sheet_id: str) -> RecheckResult:
        """收到新校验单后的增量复查。

        只重核与该单共同约束的测点组：直接引用该单，或通过已签线性对照
        关联到该单；没有共同约束的组沿用缓存结论。普通单位换算不受影响。
        """
        if sheet_id not in self.sheets:
            raise CalibrationError(f"未登记的校验单 {sheet_id!r}")
        linked = {sheet_id}
        for check in self.linear_checks:
            if check.from_sheet in linked or check.to_sheet in linked:
                linked.add(check.from_sheet)
                linked.add(check.to_sheet)
        affected = tuple(
            group_id
            for group_id, group in self.groups.items()
            if any(
                self.devices[device_id].sheet_id in linked
                or any(
                    term.sheet_id in linked
                    for term in self.devices[device_id].baseline_terms
                )
                for device_id in group.device_ids
            )
        )
        result = self.recheck(re_audited_groups=affected)
        return result
