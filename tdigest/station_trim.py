"""Cross-station trimmed means built only from archived t-digest centroids.

业务约定（GSB1109-PERSONAL-43913）
----------------------------------
1. 留样站只上报 t-digest 的中心 ``c`` 与权重 ``w``。每个归档中心在该站
   已批准的线性变换 ``v = a * c + b``（偏移 ``b``，老量程系数 ``a`` 可为
   负）之后，只看作**一个**位于目标单位 ``v`` 的加权点；不根据 t-digest
   内部样本反推值，也不再把收到的 digest 压缩/合并一次。
2. 所有站的变换后点合在一起，按值排序并在**合在一起的权重秩**上切若干
   个半开百分位范围 ``[lo%, hi%)``。百分位 ``p`` 映射到秩坐标
   ``r = p / 100 * W``，``W`` 为全部正权重之和。
3. 边界截进某个中心的权重段时，该中心只按交集段的重量计入，值仍取该归档
   中心的变换值。
4. 同一个变换后值来自多个站时（并列值组），落到窗口内的那一段重量按各站
   并列权重的比例拆分；与输入/来源次序无关，账不能因排序而改变。
5. 空输入、或来源只有零权重中心，都给“无值”，但原因分别记录；负权重在
   建账时即报错，错误必须点名**变换前的原中心**。

本模块全程使用 :class:`fractions.Fraction` 做精确有理核算，便于用小整数
展开权重对照，避免浮点在边界拆账时产生残差。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from decimal import Decimal, getcontext
from fractions import Fraction
from typing import Any, Iterable, Mapping, Sequence

getcontext().prec = 50

F0 = Fraction(0)
F1 = Fraction(1)
F100 = Fraction(100)

STATUS_OK = "ok"
STATUS_NO_VALUE = "no_value"

REASON_EMPTY_INPUT = "empty_input"
REASON_ALL_ZERO_WEIGHT = "all_zero_weight"
REASON_EMPTY_WINDOW = "empty_window"

NO_VALUE_MESSAGES = {
    REASON_EMPTY_INPUT: "无值：未收到任何留样站中心（空输入），权重秩为空，无法计算区间均值。",
    REASON_ALL_ZERO_WEIGHT: "无值：所有来源的中心权重均为 0，没有可进入权重秩的质量，无法计算区间均值。",
    REASON_EMPTY_WINDOW: "无值：该半开百分位范围长度为 0（或窗内未截到任何正权重段），区间均值不存在。",
}


class StationLedgerError(ValueError):
    """Invalid station ledger input."""


class NegativeWeightError(StationLedgerError):
    """A reported centroid carries a negative weight.

    The error keeps the **original (pre-transform) center** so the station
    can correct the archived t-digest record.
    """

    def __init__(
        self,
        station_id: str,
        raw_center: Any,
        weight: Any,
        transform: str | None = None,
    ) -> None:
        self.station_id = str(station_id)
        self.raw_center = raw_center
        self.weight = weight
        self.transform = transform
        rule = f"，变换规则 {transform}" if transform else ""
        super().__init__(
            f"负权重错误：站「{self.station_id}」上报的原中心 c={raw_center}"
            f"{rule} 的权重 w={weight} 为负；负权重不得进入权重秩，"
            f"请按原中心（变换前 c={raw_center}）核对该站归档记录后重报。"
        )


def to_fraction(value: Any, what: str = "数值") -> Fraction:
    """Coerce int/float/Decimal/str/Fraction into an exact :class:`Fraction`."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise StationLedgerError(f"{what}无法解析为有理数: {value!r}") from exc
    raise StationLedgerError(f"{what}类型不支持: {type(value).__name__}: {value!r}")


def affine_from_expression(expr: str) -> tuple[Fraction, Fraction]:
    """Parse a linear expression in ``x`` into ``(a, b)`` for ``a*x + b``.

    Supports the approved-station notation such as ``"10 - 2*x"`` or
    ``"40 - 3*x"``. Only affine expressions are accepted; any multiplication
    of two variable terms is rejected.
    """

    def walk(node: ast.AST) -> tuple[Fraction, Fraction]:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return F0, to_fraction(node.value, "变换常数")
        if isinstance(node, ast.Name) and node.id == "x":
            return F1, F0
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
            return walk(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            coef, const = walk(node.operand)
            return -coef, -const
        if isinstance(node, ast.BinOp):
            left = walk(node.left)
            right = walk(node.right)
            if isinstance(node.op, ast.Add):
                return left[0] + right[0], left[1] + right[1]
            if isinstance(node.op, ast.Sub):
                return left[0] - right[0], left[1] - right[1]
            if isinstance(node.op, ast.Mult):
                la, lb = left
                ra, rb = right
                if la == F0:
                    return lb * ra, lb * rb
                if ra == F0:
                    return la * rb, lb * rb
                raise StationLedgerError(f"线性变换不能含 x 的高次项: {expr!r}")
        raise StationLedgerError(f"无法解析的线性变换表达式: {expr!r}")

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise StationLedgerError(f"线性变换表达式语法错误: {expr!r}") from exc
    return walk(tree)


def parse_transform(spec: Any) -> tuple[Fraction, Fraction, str | None]:
    """Return ``(coefficient_a, offset_b, expression_text)`` from a transform spec."""
    if spec is None:
        return F1, F0, None
    if isinstance(spec, str):
        a, b = affine_from_expression(spec)
        return a, b, spec
    if isinstance(spec, Mapping):
        a = F1
        b = F0
        for key in ("a", "coefficient", "slope", "scale", "factor"):
            if key in spec and spec[key] is not None:
                a = to_fraction(spec[key], f"变换系数 {key}")
                break
        for key in ("b", "offset", "intercept", "shift"):
            if key in spec and spec[key] is not None:
                b = to_fraction(spec[key], f"变换偏移 {key}")
                break
        expr = spec.get("expression") or spec.get("expr") or spec.get("rule")
        if isinstance(expr, str):
            ea, eb = affine_from_expression(expr)
            if "a" not in spec and "coefficient" not in spec and "slope" not in spec and "scale" not in spec and "factor" not in spec:
                a, b = ea, eb
        return a, b, expr if isinstance(expr, str) else None
    raise StationLedgerError(f"不支持的变换规则: {spec!r}")


@dataclass(frozen=True)
class CenterRecord:
    """One archived t-digest centroid: original center + received weight."""

    raw_center: Fraction
    weight: Fraction


@dataclass(frozen=True)
class StationSpec:
    station_id: str
    coefficient: Fraction
    offset: Fraction
    centers: tuple[CenterRecord, ...]
    transform_text: str | None = None

    def transform(self, raw_center: Fraction) -> Fraction:
        return self.coefficient * raw_center + self.offset


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def parse_stations(payload: Any) -> list[StationSpec]:
    """Parse the HQ JSON-ish payload into :class:`StationSpec` list.

    Accepted shape::

        {"stations": [
            {"station": "甲",
             "transform": {"a": 1, "b": 0},   # or "10 - 2*x", or omitted
             "centers": [{"c": 0, "w": 2}, {"center": 10, "weight": 2}]}
        ]}

    A bare list of station dicts is also accepted.
    """
    if payload is None:
        return []
    if isinstance(payload, Mapping):
        raw_stations = _first_present(
            payload, ("stations", "sources", "station_reports", "data"), []
        )
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        raw_stations = payload
    else:
        raise StationLedgerError("站点数据必须是站点列表或含 stations 的对象")

    stations: list[StationSpec] = []
    for index, raw_station in enumerate(raw_stations):
        if not isinstance(raw_station, Mapping):
            raise StationLedgerError(f"第 {index + 1} 个站点不是对象: {raw_station!r}")
        station_id = str(
            _first_present(raw_station, ("station", "station_id", "id", "name", "site"), f"station-{index + 1}")
        )
        transform_spec = _first_present(
            raw_station, ("transform", "linear_transform", "scale_rule", "rule", "mapping")
        )
        a, b, transform_text = parse_transform(transform_spec)

        raw_centers = _first_present(raw_station, ("centers", "centroids", "digest_centers", "points"), [])
        if raw_centers is None:
            raw_centers = []
        if not isinstance(raw_centers, Sequence) or isinstance(raw_centers, (str, bytes)):
            raise StationLedgerError(f"站「{station_id}」的 centers 必须是列表")

        centers: list[CenterRecord] = []
        for c_index, raw_center in enumerate(raw_centers):
            if isinstance(raw_center, Mapping):
                center_value = _first_present(
                    raw_center, ("c", "center", "mean", "value", "centroid"), None
                )
                weight_value = _first_present(
                    raw_center, ("w", "weight", "mass", "count", "m"), None
                )
                if center_value is None or weight_value is None:
                    raise StationLedgerError(
                        f"站「{station_id}」第 {c_index + 1} 个中心缺少 c/w: {raw_center!r}"
                    )
            elif isinstance(raw_center, Sequence) and not isinstance(raw_center, (str, bytes)) and len(raw_center) == 2:
                center_value, weight_value = raw_center
            else:
                raise StationLedgerError(
                    f"站「{station_id}」第 {c_index + 1} 个中心格式无法识别: {raw_center!r}"
                )

            raw_center_value = to_fraction(center_value, f"站「{station_id}」原中心 c")
            weight = to_fraction(weight_value, f"站「{station_id}」权重 w")
            if weight < F0:
                # Report the ORIGINAL pre-transform center, per business rule.
                raise NegativeWeightError(station_id, center_value, weight_value, transform_text)
            centers.append(CenterRecord(raw_center_value, weight))

        stations.append(
            StationSpec(
                station_id=station_id,
                coefficient=a,
                offset=b,
                centers=tuple(centers),
                transform_text=transform_text,
            )
        )
    return stations


@dataclass(frozen=True)
class WeightedPoint:
    value: Fraction
    weight: Fraction
    station_id: str
    raw_center: Fraction


@dataclass(frozen=True)
class ValueGroup:
    """All archived points sharing one transformed target value."""

    value: Fraction
    members: tuple[WeightedPoint, ...]
    group_weight: Fraction


@dataclass(frozen=True)
class Allocation:
    station_id: str
    raw_center: Fraction
    share_weight: Fraction


@dataclass(frozen=True)
class GroupSlice:
    """The intersection of one tied-value group's rank span with a window."""

    value: Fraction
    rank_start: Fraction
    rank_end: Fraction
    group_weight: Fraction
    window_left: Fraction
    window_right: Fraction
    slice_weight: Fraction
    allocations: tuple[Allocation, ...]


@dataclass
class Ledger:
    stations: tuple[StationSpec, ...]
    points: tuple[WeightedPoint, ...]
    groups: tuple[ValueGroup, ...]
    total_weight: Fraction
    submitted_weight_by_station: dict[str, Fraction]
    has_center_records: bool


def build_ledger(stations: Sequence[StationSpec]) -> Ledger:
    """Apply approved transforms and pool points on the combined weight rank."""
    points: list[WeightedPoint] = []
    submitted: dict[str, Fraction] = {}
    has_records = False

    for station in stations:
        station_total = F0
        for center in station.centers:
            has_records = True
            if center.weight < F0:  # defensive; parse_stations already checks
                raise NegativeWeightError(
                    station.station_id, center.raw_center, center.weight, station.transform_text
                )
            value = station.transform(center.raw_center)
            points.append(
                WeightedPoint(
                    value=value,
                    weight=center.weight,
                    station_id=station.station_id,
                    raw_center=center.raw_center,
                )
            )
            station_total += center.weight
        submitted[station.station_id] = submitted.get(station.station_id, F0) + station_total

    groups: list[ValueGroup] = []
    for value in sorted({point.value for point in points}):
        members = tuple(
            sorted(
                (point for point in points if point.value == value),
                key=lambda p: (p.station_id, p.raw_center, p.weight),
            )
        )
        groups.append(ValueGroup(value=value, members=members, group_weight=sum((m.weight for m in members), F0)))

    total_weight = sum((point.weight for point in points), F0)
    return Ledger(
        stations=tuple(stations),
        points=tuple(points),
        groups=tuple(groups),
        total_weight=total_weight,
        submitted_weight_by_station=submitted,
        has_center_records=has_records,
    )


@dataclass
class WindowResult:
    lo_pct: Fraction
    hi_pct: Fraction
    rank_left: Fraction | None
    rank_right: Fraction | None
    status: str
    reason: str | None
    message: str
    mean: Fraction | None
    adopted_weight: Fraction
    adopted_numerator: Fraction
    station_weights: dict[str, Fraction] = field(default_factory=dict)
    station_numerators: dict[str, Fraction] = field(default_factory=dict)
    slices: list[GroupSlice] = field(default_factory=list)

    def station_weight_decimal(self, station_id: str, digits: int = 12) -> str:
        weight = self.station_weights.get(station_id, F0)
        return format_fraction_decimal(weight, digits)


@dataclass
class Report:
    status: str
    reason: str | None
    message: str
    ledger: Ledger | None
    windows: list[WindowResult]


def format_fraction_exact(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def format_fraction_decimal(value: Fraction, digits: int = 10) -> str:
    quant = Decimal(1).scaleb(-digits)
    text = format((Decimal(value.numerator) / Decimal(value.denominator)).quantize(quant), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _no_value_window(lo_pct: Fraction, hi_pct: Fraction, reason: str, message: str) -> WindowResult:
    return WindowResult(
        lo_pct=lo_pct,
        hi_pct=hi_pct,
        rank_left=None,
        rank_right=None,
        status=STATUS_NO_VALUE,
        reason=reason,
        message=message,
        mean=None,
        adopted_weight=F0,
        adopted_numerator=F0,
    )


def evaluate_window(ledger: Ledger, lo_pct: Any, hi_pct: Any) -> WindowResult:
    """Compute the half-open percentile range ``[lo%, hi%)`` interval mean.

    Rank coordinates use the pooled weight axis ``[0, W]`` with
    ``r = p/100 * W``. Group slices are intersected with ``[L, R)``; a
    partial slice of a multi-station tied value is split pro rata by the
    tied stations' weights.
    """
    lo = to_fraction(lo_pct, "窗口下界百分位")
    hi = to_fraction(hi_pct, "窗口上界百分位")
    if not (F0 <= lo <= F100 and F0 <= hi <= F100):
        raise StationLedgerError(f"百分位范围必须落在 [0, 100]: [{lo_pct}, {hi_pct}]")
    if lo > hi:
        raise StationLedgerError(f"半开范围要求 lo <= hi: [{lo_pct}, {hi_pct}]")

    if ledger.total_weight == F0:
        reason = REASON_ALL_ZERO_WEIGHT if ledger.has_center_records else REASON_EMPTY_INPUT
        return _no_value_window(lo, hi, reason, NO_VALUE_MESSAGES[reason])

    width_pct = hi - lo
    if width_pct == F0:
        return _no_value_window(lo, hi, REASON_EMPTY_WINDOW, NO_VALUE_MESSAGES[REASON_EMPTY_WINDOW])

    total_w = ledger.total_weight
    left = lo / F100 * total_w
    right = hi / F100 * total_w

    station_weights: dict[str, Fraction] = {}
    station_numerators: dict[str, Fraction] = {}
    slices: list[GroupSlice] = []
    adopted_weight = F0
    adopted_numerator = F0
    cursor = F0

    for group in ledger.groups:
        group_start = cursor
        group_end = group_start + group.group_weight
        overlap_left = max(left, group_start)
        overlap_right = min(right, group_end)
        slice_weight = overlap_right - overlap_left if overlap_right > overlap_left else F0

        if slice_weight > F0:
            allocations: list[Allocation] = []
            if group.group_weight > F0:
                for member in group.members:
                    share = slice_weight * member.weight / group.group_weight
                    if share == F0:
                        continue
                    alloc = Allocation(
                        station_id=member.station_id,
                        raw_center=member.raw_center,
                        share_weight=share,
                    )
                    allocations.append(alloc)
                    station_weights[member.station_id] = (
                        station_weights.get(member.station_id, F0) + share
                    )
                    station_numerators[member.station_id] = (
                        station_numerators.get(member.station_id, F0) + group.value * share
                    )
            slices.append(
                GroupSlice(
                    value=group.value,
                    rank_start=group_start,
                    rank_end=group_end,
                    group_weight=group.group_weight,
                    window_left=left,
                    window_right=right,
                    slice_weight=slice_weight,
                    allocations=tuple(allocations),
                )
            )
            adopted_weight += slice_weight
            adopted_numerator += group.value * slice_weight

        cursor = group_end

    if adopted_weight == F0:
        return _no_value_window(lo, hi, REASON_EMPTY_WINDOW, NO_VALUE_MESSAGES[REASON_EMPTY_WINDOW])

    mean = adopted_numerator / adopted_weight
    return WindowResult(
        lo_pct=lo,
        hi_pct=hi,
        rank_left=left,
        rank_right=right,
        status=STATUS_OK,
        reason=None,
        message="",
        mean=mean,
        adopted_weight=adopted_weight,
        adopted_numerator=adopted_numerator,
        station_weights=dict(sorted(station_weights.items())),
        station_numerators=dict(sorted(station_numerators.items())),
        slices=slices,
    )


def run_report(payload: Any, windows: Sequence[tuple[Any, Any]]) -> Report:
    """Parse payload, build the pooled ledger, and evaluate every window.

    Empty input and all-zero-weight sources produce a :class:`Report` with
    ``status="no_value"`` and distinct reasons instead of raising. Negative
    weights raise :class:`NegativeWeightError` at parse time.
    """
    stations = parse_stations(payload)
    ledger = build_ledger(stations)

    if not ledger.has_center_records:
        return Report(
            status=STATUS_NO_VALUE,
            reason=REASON_EMPTY_INPUT,
            message=NO_VALUE_MESSAGES[REASON_EMPTY_INPUT],
            ledger=ledger,
            windows=[evaluate_window(ledger, lo, hi) for lo, hi in windows],
        )
    if ledger.total_weight == F0:
        return Report(
            status=STATUS_NO_VALUE,
            reason=REASON_ALL_ZERO_WEIGHT,
            message=NO_VALUE_MESSAGES[REASON_ALL_ZERO_WEIGHT],
            ledger=ledger,
            windows=[evaluate_window(ledger, lo, hi) for lo, hi in windows],
        )

    results = [evaluate_window(ledger, lo, hi) for lo, hi in windows]
    return Report(
        status=STATUS_OK,
        reason=None,
        message="",
        ledger=ledger,
        windows=results,
    )


def window_to_dict(result: WindowResult) -> dict[str, Any]:
    return {
        "window_percent": [format_fraction_exact(result.lo_pct), format_fraction_exact(result.hi_pct)],
        "rank_interval": (
            [format_fraction_exact(result.rank_left), format_fraction_exact(result.rank_right)]
            if result.rank_left is not None and result.rank_right is not None
            else None
        ),
        "status": result.status,
        "reason": result.reason,
        "message": result.message,
        "mean": (
            {
                "fraction": format_fraction_exact(result.mean),
                "decimal": format_fraction_decimal(result.mean, 12),
            }
            if result.mean is not None
            else None
        ),
        "adopted_total_weight": format_fraction_exact(result.adopted_weight),
        "adopted_numerator": format_fraction_exact(result.adopted_numerator),
        "station_weights": {
            station: format_fraction_exact(weight)
            for station, weight in result.station_weights.items()
        },
        "station_weight_decimal": {
            station: format_fraction_decimal(weight, 12)
            for station, weight in result.station_weights.items()
        },
        "slices": [
            {
                "value": format_fraction_exact(slice_.value),
                "rank_span": [format_fraction_exact(slice_.rank_start), format_fraction_exact(slice_.rank_end)],
                "group_weight": format_fraction_exact(slice_.group_weight),
                "slice_weight": format_fraction_exact(slice_.slice_weight),
                "allocations": [
                    {
                        "station": alloc.station_id,
                        "original_center": format_fraction_exact(alloc.raw_center),
                        "share_weight": format_fraction_exact(alloc.share_weight),
                        "share_decimal": format_fraction_decimal(alloc.share_weight, 12),
                    }
                    for alloc in slice_.allocations
                ],
            }
            for slice_ in result.slices
        ],
    }


def report_to_dict(report: Report) -> dict[str, Any]:
    ledger = report.ledger
    return {
        "status": report.status,
        "reason": report.reason,
        "message": report.message,
        "pool_total_weight": (
            format_fraction_exact(ledger.total_weight) if ledger is not None else "0"
        ),
        "submitted_weight_by_station": (
            {
                station: format_fraction_exact(weight)
                for station, weight in sorted(ledger.submitted_weight_by_station.items())
            }
            if ledger is not None
            else {}
        ),
        "windows": [window_to_dict(w) for w in report.windows],
    }
