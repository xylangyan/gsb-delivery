"""结算领域模型与原票校验。

原票（``voucher`` 注解的 Ion struct）约定：

````ion
voucher::{
  voucher_id: "V001",
  period: "2026-11",
  received_at: 2026-12-01T10:00:00Z,
  store_subtotals: signed::{ STORE_A: 100.00, STORE_B: -0.00 },
  category_subtotals: signed::{ CATERING: 40.00, TRAVEL: 60.00 },
  lines: [
    line::{
      line_id: "V001-1",
      store: "STORE_A",
      category: "CATERING",
      approved: 30.00,            // 可选；null.decimal 表示该笔无独立审批额
      actual: 29.90,
      fee: 1.50,
      reversal_of: null.string,   // 成对冲销时指向对方 line_id
      corrects: null.string       // 更正链：本笔过账必须晚于被更正笔
    }
  ]
}
````

同号原票必须是同一张纸：``voucher_id`` 相同而指纹不同一律拒收。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from .errors import VoucherValidationError
from .ionio import (
    annotations_of,
    canonical_fingerprint,
    decimal_exponent,
    ion_struct,
    is_ion_null,
    is_list,
    is_struct,
    require_decimal,
)

ZERO = Decimal("0")


def _signed_zero(value: Decimal) -> Decimal:
    """加和后若数值为零，保留参与方带来的负零符号。"""
    if value == 0:
        return Decimal("-0.00") if value.is_signed() else Decimal("0.00")
    return value


@dataclass(frozen=True)
class Line:
    line_id: str
    voucher_id: str
    store: str
    category: str
    approved: Optional[Decimal]
    actual: Decimal
    fee: Decimal
    reversal_of: Optional[str]
    corrects: Optional[str]
    received_at: Optional[str] = None

    @property
    def delta(self) -> Decimal:
        """审批余量增量。

        带批准金额的笔：先补充 ``approved`` 再消耗 ``actual``，增量为
        ``approved - actual``；批准可选，缺省时只按实际费用消耗，增量为
        ``-actual``（负实际费用即退款，回补余量）。
        """
        if self.approved is None:
            return -self.actual
        return self.approved - self.actual

    def to_ion(self) -> Any:
        pairs = [
            ("line_id", self.line_id),
            ("voucher_id", self.voucher_id),
            ("store", self.store),
            ("category", self.category),
            ("approved", self.approved if self.approved is not None else None),
            ("actual", self.actual),
            ("fee", self.fee),
            ("reversal_of", self.reversal_of),
            ("corrects", self.corrects),
        ]
        if self.received_at is not None:
            pairs.append(("received_at", self.received_at))
        return ion_struct(("line",), pairs)


@dataclass(frozen=True)
class Voucher:
    voucher_id: str
    period: str
    received_at: Optional[str]
    store_subtotals: dict[str, Decimal]
    category_subtotals: dict[str, Decimal]
    lines: tuple[Line, ...]
    fingerprint: str

    def line_index(self) -> dict[str, Line]:
        return {line.line_id: line for line in self.lines}


def _optional_string(value: Any) -> Optional[str]:
    if value is None or is_ion_null(value):
        return None
    if not isinstance(value, str):
        raise TypeError("可选字符串字段必须是 Ion string 或 null.string")
    return value


def _optional_decimal(value: Any, field_name: str) -> Optional[Decimal]:
    if value is None or is_ion_null(value):
        return None
    return require_decimal(value, field_name)


def parse_line(raw: Any, voucher_id: str) -> Line:
    if not is_struct(raw):
        raise VoucherValidationError("lines 的每个元素必须是 struct", voucher_id=voucher_id)
    try:
        line_id = str(raw["line_id"])
        store = str(raw["store"])
        category = str(raw["category"])
        actual = require_decimal(raw["actual"], "actual")
        fee = require_decimal(raw["fee"], "fee")
        approved = _optional_decimal(raw.get("approved"), "approved")
        reversal_of = _optional_string(raw.get("reversal_of"))
        corrects = _optional_string(raw.get("corrects"))
        received_at = raw.get("received_at")
    except KeyError as exc:
        raise VoucherValidationError(f"明细缺少必填字段 {exc}", voucher_id=voucher_id) from exc
    return Line(
        line_id=line_id,
        voucher_id=voucher_id,
        store=store,
        category=category,
        approved=approved,
        actual=actual,
        fee=fee,
        reversal_of=reversal_of,
        corrects=corrects,
        received_at=str(received_at) if received_at is not None else None,
    )


def _sum_lines(lines: tuple[Line, ...], attr: str) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for line in lines:
        key = getattr(line, attr)
        amount = line.actual
        if key in totals:
            amount = _signed_zero(totals[key] + amount)
        totals[key] = amount
    return dict(sorted(totals.items()))


def parse_voucher(raw: Any) -> Voucher:
    if not is_struct(raw):
        raise VoucherValidationError("原票必须是 Ion struct")
    if "voucher" not in annotations_of(raw):
        raise VoucherValidationError("原票必须带 voucher 注解")
    try:
        voucher_id = str(raw["voucher_id"])
        period = str(raw["period"])
    except KeyError as exc:
        raise VoucherValidationError(f"原票缺少必填字段 {exc}") from exc

    evidence: list[str] = []
    try:
        raw_lines = raw["lines"]
        raw_store = raw["store_subtotals"]
        raw_category = raw["category_subtotals"]
    except KeyError as exc:
        raise VoucherValidationError(f"原票缺少必填字段 {exc}", voucher_id=voucher_id) from exc

    if not is_list(raw_lines):
        raise VoucherValidationError("lines 必须是 list", voucher_id=voucher_id)
    lines = tuple(parse_line(item, voucher_id) for item in raw_lines)

    seen_ids: set[str] = set()
    for line in lines:
        if line.line_id in seen_ids:
            evidence.append(f"line_id 重复: {line.line_id}")
        seen_ids.add(line.line_id)
    _validate_reversals(lines, voucher_id, evidence)
    _validate_corrections(lines, voucher_id, evidence)

    store_subtotals = _parse_signed_subtotals(raw_store, "store_subtotals", voucher_id)
    category_subtotals = _parse_signed_subtotals(raw_category, "category_subtotals", voucher_id)

    computed_store = _sum_lines(lines, "store")
    computed_category = _sum_lines(lines, "category")
    _check_subtotals("门店", store_subtotals, computed_store, lines, "store", voucher_id, evidence)
    _check_subtotals("费用类别", category_subtotals, computed_category, lines, "category", voucher_id, evidence)

    for line in lines:
        if line.store not in store_subtotals:
            evidence.append(f"明细 {line.line_id} 的门店 {line.store} 不在门店小计内")
        if line.category not in category_subtotals:
            evidence.append(f"明细 {line.line_id} 的费用类别 {line.category} 不在费用类别小计内")

    if evidence:
        raise VoucherValidationError(
            f"原票 {voucher_id} 校验失败: " + "; ".join(evidence),
            voucher_id=voucher_id,
            evidence=evidence,
        )

    received_at = raw.get("received_at")
    return Voucher(
        voucher_id=voucher_id,
        period=period,
        received_at=str(received_at) if received_at is not None else None,
        store_subtotals=store_subtotals,
        category_subtotals=dict(sorted(category_subtotals.items())),
        lines=lines,
        fingerprint=canonical_fingerprint(raw),
    )


def _parse_signed_subtotals(raw: Any, field_name: str, voucher_id: str) -> dict[str, Decimal]:
    if not is_struct(raw):
        raise VoucherValidationError(f"{field_name} 必须是带 signed 注解的 struct", voucher_id=voucher_id)
    if "signed" not in annotations_of(raw):
        raise VoucherValidationError(f"{field_name} 必须带 signed 注解", voucher_id=voucher_id)
    result: dict[str, Decimal] = {}
    for key, value in raw.items():
        result[str(key)] = require_decimal(value, f"{field_name}.{key}")
    return dict(sorted(result.items()))


def _check_subtotals(
    label: str,
    signed: dict[str, Decimal],
    computed: dict[str, Decimal],
    lines: tuple[Line, ...],
    attr: str,
    voucher_id: str,
    evidence: list[str],
) -> None:
    if set(signed) != set(computed):
        missing = set(signed) ^ set(computed)
        evidence.append(f"{label}小计的键与明细不一致: 差异 {sorted(missing)}")
        return
    for key in sorted(signed):
        expected = signed[key]
        actual = computed[key]
        if expected != actual:
            evidence.append(
                f"{label} {key} 已签小计 {expected} 与明细合计 {actual} 不抵平"
            )
        elif decimal_exponent(expected) != decimal_exponent(actual):
            evidence.append(
                f"{label} {key} 小计 {expected} 与合计 {actual} 数值相同但分位精度不一致"
            )


def _validate_reversals(lines: tuple[Line, ...], voucher_id: str, evidence: list[str]) -> None:
    index = {line.line_id: line for line in lines}
    referenced: dict[str, list[str]] = {}
    for line in lines:
        if line.reversal_of is not None:
            referenced.setdefault(line.reversal_of, []).append(line.line_id)
            target = index.get(line.reversal_of)
            if target is None:
                evidence.append(f"冲销 {line.line_id} 指向不存在的 {line.reversal_of}")
                continue
            if target.reversal_of != line.line_id:
                evidence.append(f"冲销必须成对: {line.line_id} 与 {line.reversal_of} 未互相指向")
            elif (line.actual + target.actual) != 0:
                evidence.append(
                    f"已签冲销 {line.line_id}/{target.line_id} 未抵平: "
                    f"{line.actual} + {target.actual}"
                )
    for target_id, sources in referenced.items():
        if len(sources) > 1:
            evidence.append(f"{target_id} 被多笔明细冲销: {sorted(sources)}")


def validate_line_relations(lines: tuple[Line, ...], context_id: str = "") -> None:
    """对任意来源的明细集合校验成对冲销与更正链（用于补单请求）。"""
    evidence: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if line.line_id in seen:
            evidence.append(f"line_id 重复: {line.line_id}")
        seen.add(line.line_id)
    _validate_reversals(lines, context_id, evidence)
    _validate_corrections(lines, context_id, evidence)
    if evidence:
        raise VoucherValidationError(
            f"明细关系校验失败 {context_id}: " + "; ".join(evidence),
            voucher_id=context_id or None,
            evidence=evidence,
        )


def _validate_corrections(lines: tuple[Line, ...], voucher_id: str, evidence: list[str]) -> None:
    index = {line.line_id: line for line in lines}
    for line in lines:
        if line.corrects is None:
            continue
        target = index.get(line.corrects)
        if target is None:
            continue
        seen = {line.line_id}
        cursor = target
        while cursor.corrects is not None:
            if cursor.line_id in seen:
                evidence.append(f"更正链存在环: {line.line_id}")
                break
            seen.add(cursor.line_id)
            cursor = index.get(cursor.corrects)
            if cursor is None:
                break


def precision_report(voucher: Voucher) -> dict[str, Any]:
    """供测试与查询核对的精度报告：指数与负零逐项列出。"""
    report: dict[str, Any] = {
        "voucher_id": voucher.voucher_id,
        "store_subtotals": {k: str(v) for k, v in voucher.store_subtotals.items()},
        "category_subtotals": {k: str(v) for k, v in voucher.category_subtotals.items()},
        "lines": [
            {
                "line_id": line.line_id,
                "actual": str(line.actual),
                "actual_exponent": decimal_exponent(line.actual),
                "negative_zero": line.actual == 0 and line.actual.is_signed(),
                "approved": None if line.approved is None else str(line.approved),
                "approved_exponent": None if line.approved is None else decimal_exponent(line.approved),
            }
            for line in voucher.lines
        ],
    }
    return report


@dataclass(frozen=True)
class Option:
    option_id: str
    fee: Decimal
    lines: tuple[Line, ...]


@dataclass(frozen=True)
class OptionGroup:
    group_id: str
    options: tuple[Option, ...]


@dataclass(frozen=True)
class BackfillRequest:
    request_id: str
    period: str
    required: tuple[Line, ...]
    option_groups: tuple[OptionGroup, ...] = field(default_factory=tuple)
    submitted_at: Optional[str] = None
    fingerprint: str = ""
