"""Aggregation and reconciliation over validated inbox facts.

Aggregation coordinate (the "回查" key) is exactly:

    approved QName + approved periodType + real entity + period +
    dimensions + unit signature

Precision is *not* a split key: each observation keeps its own decimals /
precision interval, and duplicate submissions are reconciled through the
intersection of those intervals.  Duration flows and instant balances are
always produced as separate result sets; facts with different unit signatures
are never added into one number.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from xbrl.reconcile.catalog import ApprovedCatalog
from xbrl.reconcile.model import FactRecord, PeriodKind, ValueState
from xbrl.reconcile.precision import PrecisionRange, common_range, fact_range
from xbrl.reconcile.units import signature_from_key
from xbrl.reconcile.validate import QuarantineItem, partition_records


@dataclass
class ObservationView:
    record_id: str
    ticket_id: str
    fact_id: str | None
    value: str | None
    state: str
    decimals: int | None
    precision: int | None
    range: dict[str, Any] | None
    duplicate_group: str | None
    signing_id: str | None
    submission_kind: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "ticket_id": self.ticket_id,
            "fact_id": self.fact_id,
            "value": self.value,
            "state": self.state,
            "decimals": self.decimals,
            "precision": self.precision,
            "range": self.range,
            "duplicate_group": self.duplicate_group,
            "signing_id": self.signing_id,
            "submission_kind": self.submission_kind,
        }


@dataclass
class ConflictRecord:
    cell_key: str
    concept_qname: str
    label_zh: str | None
    period_type: str
    entity: str
    period: dict[str, Any]
    dimensions: list[dict[str, Any]]
    unit_key: str
    unit_display: str
    reason: str
    sources: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell_key": self.cell_key,
            "concept_qname": self.concept_qname,
            "label_zh": self.label_zh,
            "period_type": self.period_type,
            "entity": self.entity,
            "period": self.period,
            "dimensions": self.dimensions,
            "unit_key": self.unit_key,
            "unit_display": self.unit_display,
            "reason": self.reason,
            "sources": self.sources,
        }


@dataclass
class CellResult:
    key: str
    concept_qname: str
    label_zh: str | None
    semantic_group: str | None
    period_type: str
    entity: str
    period: dict[str, Any]
    dimensions: list[dict[str, Any]]
    unit: dict[str, Any]
    status: str  # single | coexisting | conflict | nil | empty
    canonical_value: str | None
    canonical_source: dict[str, Any] | None
    coexisting_range: dict[str, Any] | None
    accounting_range: dict[str, Any] | None
    observations: list[ObservationView] = field(default_factory=list)
    nil_sources: list[dict[str, Any]] = field(default_factory=list)
    empty_sources: list[dict[str, Any]] = field(default_factory=list)
    zero_sources: list[dict[str, Any]] = field(default_factory=list)
    conflict: ConflictRecord | None = None
    duplicate_groups: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "concept_qname": self.concept_qname,
            "label_zh": self.label_zh,
            "semantic_group": self.semantic_group,
            "period_type": self.period_type,
            "entity": self.entity,
            "period": self.period,
            "dimensions": self.dimensions,
            "unit": self.unit,
            "status": self.status,
            "canonical_value": self.canonical_value,
            "canonical_source": self.canonical_source,
            "coexisting_range": self.coexisting_range,
            "accounting_range": self.accounting_range,
            "observations": [item.to_dict() for item in self.observations],
            "nil_sources": self.nil_sources,
            "empty_sources": self.empty_sources,
            "zero_sources": self.zero_sources,
            "conflict": self.conflict.to_dict() if self.conflict else None,
            "duplicate_groups": self.duplicate_groups,
        }


@dataclass
class SubtotalRow:
    scope: str
    concept_qname: str
    label_zh: str | None
    semantic_group: str | None
    period_type: str
    entity: str
    period_key: str
    period_label: str
    unit_key: str
    unit_display: str
    value: str | None
    range_low: str
    range_high: str
    cell_count: int
    source_count: int
    conflict_cells: int
    excluding_conflict_value: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "concept_qname": self.concept_qname,
            "label_zh": self.label_zh,
            "semantic_group": self.semantic_group,
            "period_type": self.period_type,
            "entity": self.entity,
            "period_key": self.period_key,
            "period_label": self.period_label,
            "unit_key": self.unit_key,
            "unit_display": self.unit_display,
            "value": self.value,
            "range": {"low": self.range_low, "high": self.range_high},
            "cell_count": self.cell_count,
            "source_count": self.source_count,
            "conflict_cells": self.conflict_cells,
            "excluding_conflict_value": self.excluding_conflict_value,
        }


@dataclass
class LegacyBucket:
    qname: str | None
    label: str
    category: str
    period_type: str | None
    total: str
    row_count: int
    rows: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "qname": self.qname,
            "label": self.label,
            "category": self.category,
            "period_type": self.period_type,
            "total": self.total,
            "row_count": self.row_count,
            "rows": self.rows,
        }


@dataclass
class LegacyAudit:
    old_combined_total: str
    corrected_total: str
    buckets: list[LegacyBucket]
    unclassified: list[dict[str, Any]]
    warning: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_combined_total": self.old_combined_total,
            "corrected_total": self.corrected_total,
            "buckets": [bucket.to_dict() for bucket in self.buckets],
            "unclassified": self.unclassified,
            "warning": self.warning,
        }


@dataclass
class ReconciliationResult:
    catalog_id: str | None
    total_records: int
    eligible_records: int
    quarantine: list[QuarantineItem]
    cells: list[CellResult]
    flow_rows: list[SubtotalRow]
    balance_rows: list[SubtotalRow]
    group_rows: list[SubtotalRow]
    conflicts: list[ConflictRecord]
    state_sources: dict[str, list[dict[str, Any]]]
    unit_mixes: list[dict[str, Any]]
    legacy_audit: LegacyAudit | None = None
    book: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_id": self.catalog_id,
            "book": self.book,
            "summary": {
                "total_records": self.total_records,
                "eligible_records": self.eligible_records,
                "quarantined": len(self.quarantine),
                "cells": len(self.cells),
                "conflicts": len(self.conflicts),
                "flow_rows": len(self.flow_rows),
                "balance_rows": len(self.balance_rows),
                "group_rows": len(self.group_rows),
            },
            "quarantine": [item.to_dict() for item in self.quarantine],
            "cells": [cell.to_dict() for cell in self.cells],
            "flow_results": [row.to_dict() for row in self.flow_rows],
            "balance_results": [row.to_dict() for row in self.balance_rows],
            "semantic_group_totals": [row.to_dict() for row in self.group_rows],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "state_sources": self.state_sources,
            "unit_mixes": self.unit_mixes,
            "legacy_audit": self.legacy_audit.to_dict() if self.legacy_audit else None,
        }

    def to_json(self, path: str | Path | None = None, *, indent: int = 2) -> str | None:
        text = json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)
        if path is not None:
            Path(path).write_text(text, encoding="utf-8")
            return None
        return text


def _source_brief(record: FactRecord) -> dict[str, Any]:
    return {
        "ticket_id": record.source.ticket_id,
        "file": record.source.file,
        "fact_id": record.source.fact_id,
        "record_id": record.record_id,
        "qname": record.catalog_qname or record.qname,
        "entity": record.real_entity,
        "period": record.period.key,
        "dimensions": [dim.to_dict() for dim in record.dimensions],
        "unit": record.unit_key,
        "unit_display": record.unit_display,
        "value": str(record.value) if record.value is not None else None,
        "state": record.state.value,
        "decimals": record.decimals,
        "precision": record.precision,
        "duplicate_group": record.source.duplicate_group,
        "signing_id": record.source.signing_id,
    }


def _canonical_precedence(record: FactRecord) -> tuple[int, int, int, str]:
    """Deterministic choice of the reported point that feeds subtotals.

    Signed submissions win over unsigned ones; then the finest precision
    (largest decimals, then largest significant-digit count); finally the
    ticket id keeps the choice stable.
    """
    signed_rank = 0 if record.source.signing_id else 1
    decimal_rank = -(record.decimals if record.decimals is not None else -10_000)
    precision_rank = -(record.precision if record.precision is not None else 0)
    return signed_rank, decimal_rank, precision_rank, record.source.ticket_id


def _build_conflict(cell_key: str, records: list[FactRecord], ranges: list[PrecisionRange]) -> ConflictRecord:
    anchor = records[0]
    sources = []
    for record, interval in zip([r for r in records if r.state is ValueState.VALUE], ranges):
        sources.append(
            {
                "ticket_id": record.source.ticket_id,
                "file": record.source.file,
                "fact_id": record.source.fact_id,
                "record_id": record.record_id,
                "reported_value": str(record.value),
                "decimals": record.decimals,
                "precision": record.precision,
                "precision_range": interval.to_dict(),
                "duplicate_group": record.source.duplicate_group,
            }
        )
    return ConflictRecord(
        cell_key=cell_key,
        concept_qname=anchor.catalog_qname or anchor.qname,
        label_zh=anchor.label_zh,
        period_type=(anchor.period_type or anchor.period.kind).value,
        entity=anchor.real_entity,
        period=anchor.period.to_dict(),
        dimensions=[dim.to_dict() for dim in anchor.dimensions],
        unit_key=anchor.unit_key,
        unit_display=anchor.unit_display,
        reason=(
            "同一汇总坐标下的独立数值其精度区间无交集，无法在各自声明的精度内共存；"
            "具体冲突源见 sources（含原票、事实 id、报告值与精度区间）。"
        ),
        sources=sources,
    )


def _build_cell(key: str, records: list[FactRecord]) -> CellResult:
    anchor = records[0]
    unit = signature_from_key(anchor.unit_key, anchor.unit_display)

    value_records = [record for record in records if record.state is ValueState.VALUE and record.value is not None]
    nil_records = [record for record in records if record.state is ValueState.NIL]
    empty_records = [record for record in records if record.state is ValueState.EMPTY]
    zero_records = [record for record in value_records if record.value == 0]

    observations: list[ObservationView] = []
    ranges: list[PrecisionRange] = []
    for record in value_records:
        interval = fact_range(record.value, record.decimals, record.precision)  # type: ignore[arg-type]
        ranges.append(interval)
        observations.append(
            ObservationView(
                record_id=record.record_id,
                ticket_id=record.source.ticket_id,
                fact_id=record.source.fact_id,
                value=str(record.value),
                state=record.state.value,
                decimals=record.decimals,
                precision=record.precision,
                range=interval.to_dict(),
                duplicate_group=record.source.duplicate_group,
                signing_id=record.source.signing_id,
                submission_kind=record.source.submission_kind,
            )
        )

    common = common_range(ranges) if ranges else None
    conflict = None
    status = "single"
    coexisting_dict = common.to_dict() if common is not None else None

    if not value_records:
        status = ValueState.NIL.value if nil_records else ValueState.EMPTY.value if empty_records else "empty"
    elif len(value_records) == 1:
        status = "single"
    elif common is not None:
        status = "coexisting"
    else:
        status = "conflict"
        conflict = _build_conflict(key, value_records, ranges)

    canonical_record = min(value_records, key=_canonical_precedence) if value_records else None
    canonical_value = (
        str(canonical_record.value) if canonical_record is not None and canonical_record.value is not None else None
    )
    canonical_source = _source_brief(canonical_record) if canonical_record is not None else None

    # The subtotal envelope follows the canonical accounting source; the
    # multi-source intersection is reported separately as coexisting_range.
    if canonical_record is not None and canonical_record.value is not None:
        accounting_range = fact_range(
            canonical_record.value, canonical_record.decimals, canonical_record.precision
        ).to_dict()
    else:
        accounting_range = None

    duplicate_groups = sorted({record.source.duplicate_group for record in records if record.source.duplicate_group})

    return CellResult(
        key=key,
        concept_qname=anchor.catalog_qname or anchor.qname,
        label_zh=anchor.label_zh,
        semantic_group=anchor.semantic_group,
        period_type=(anchor.period_type or anchor.period.kind).value,
        entity=anchor.real_entity,
        period=anchor.period.to_dict(),
        dimensions=[dim.to_dict() for dim in anchor.dimensions],
        unit=unit.to_dict(),
        status=status,
        canonical_value=canonical_value,
        canonical_source=canonical_source,
        coexisting_range=coexisting_dict,
        accounting_range=accounting_range,
        observations=observations,
        nil_sources=[_source_brief(record) for record in nil_records],
        empty_sources=[_source_brief(record) for record in empty_records],
        zero_sources=[_source_brief(record) for record in zero_records],
        conflict=conflict,
        duplicate_groups=duplicate_groups,
    )


def _sum_cells(cells: list[CellResult], *, exclude_conflicts: bool = False) -> tuple[Decimal, Decimal, Decimal, int]:
    total = Decimal(0)
    low_total = Decimal(0)
    high_total = Decimal(0)
    counted = 0
    for cell in cells:
        if exclude_conflicts and cell.status == "conflict":
            continue
        if cell.canonical_value is None:
            continue
        total += Decimal(cell.canonical_value)
        if cell.accounting_range is not None:
            low_total += Decimal(cell.accounting_range["low"])
            high_total += Decimal(cell.accounting_range["high"])
        else:
            low_total += Decimal(cell.canonical_value)
            high_total += Decimal(cell.canonical_value)
        counted += 1
    return total, low_total, high_total, counted


def _build_subtotal_rows(cells: list[CellResult], scope: str) -> list[SubtotalRow]:
    """Roll cells up to concept + period + entity + unit (dimensions summed).

    Units stay separate rows; cells of different unit signatures are never added.
    """
    buckets: dict[tuple[str, str, str, str, str, str], list[CellResult]] = {}
    for cell in cells:
        period_key = cell.period["key"]
        bucket_key = (cell.concept_qname, cell.period_type, cell.entity, period_key, cell.unit["key"], scope)
        buckets.setdefault(bucket_key, []).append(cell)

    rows: list[SubtotalRow] = []
    for (qname, period_type, entity, period_key, unit_key, scope_value), bucket_cells in sorted(buckets.items()):
        anchor = bucket_cells[0]
        total, low, high, counted = _sum_cells(bucket_cells)
        if counted == 0:
            # nil/empty-only coordinates stay in cells/state_sources with their
            # provenance but do not fabricate a zero subtotal row.
            continue
        clean_total, _, _, _ = _sum_cells(bucket_cells, exclude_conflicts=True)
        conflict_count = sum(1 for cell in bucket_cells if cell.status == "conflict")
        source_count = sum(len(cell.observations) for cell in bucket_cells)
        rows.append(
            SubtotalRow(
                scope=scope_value,
                concept_qname=qname,
                label_zh=anchor.label_zh,
                semantic_group=anchor.semantic_group,
                period_type=period_type,
                entity=entity,
                period_key=period_key,
                period_label=str(anchor.period.get("date") or anchor.period.get("start") or ""),
                unit_key=unit_key,
                unit_display=anchor.unit["display"] or unit_key,
                value=str(total),
                range_low=str(low),
                range_high=str(high),
                cell_count=len(bucket_cells),
                source_count=source_count,
                conflict_cells=conflict_count,
                excluding_conflict_value=str(clean_total),
            )
        )
    return rows


def _build_group_rows(
    flow_rows: list[SubtotalRow], balance_rows: list[SubtotalRow], catalog: ApprovedCatalog | None
) -> list[SubtotalRow]:
    """Group concept-period rows by approved semantic group, keeping period/entity/unit."""
    buckets: dict[tuple[str, str, str, str, str], list[SubtotalRow]] = {}
    for row in [*flow_rows, *balance_rows]:
        group = row.semantic_group or f"UNGROUPED:{row.concept_qname}"
        buckets.setdefault((group, row.period_type, row.entity, row.period_key, row.unit_key), []).append(row)

    group_rows: list[SubtotalRow] = []
    for (group, period_type, entity, period_key, unit_key), rows in sorted(buckets.items()):
        total = sum((Decimal(row.value) for row in rows), Decimal(0))
        low = sum((Decimal(row.range_low) for row in rows), Decimal(0))
        high = sum((Decimal(row.range_high) for row in rows), Decimal(0))
        clean = sum((Decimal(row.excluding_conflict_value) for row in rows), Decimal(0))
        label = catalog.group_label(group) if catalog is not None else group
        group_rows.append(
            SubtotalRow(
                scope=f"semantic_group:{group}",
                concept_qname=f"GROUP:{group}",
                label_zh=label,
                semantic_group=group,
                period_type=period_type,
                entity=entity,
                period_key=period_key,
                period_label=rows[0].period_label,
                unit_key=unit_key,
                unit_display=rows[0].unit_display,
                value=str(total),
                range_low=str(low),
                range_high=str(high),
                cell_count=sum(row.cell_count for row in rows),
                source_count=sum(row.source_count for row in rows),
                conflict_cells=sum(row.conflict_cells for row in rows),
                excluding_conflict_value=str(clean),
            )
        )
    return group_rows


def audit_legacy_ledger(rows: list[dict[str, Any]], catalog: ApprovedCatalog | None = None) -> LegacyAudit:
    """Re-audit the old ledger that added three categories into one group.

    Each legacy row may carry ``qname`` (approved QName), ``label``/``category``
    and ``amount``.  The function reproduces the old combined total and splits
    the same rows back into approved concept / periodType buckets.
    """
    buckets_map: dict[tuple[str | None, str, str, str | None], LegacyBucket] = {}
    unclassified: list[dict[str, Any]] = []
    old_total = Decimal(0)
    corrected_total = Decimal(0)

    for row in rows:
        amount_raw = row.get("amount", row.get("value"))
        try:
            amount = Decimal(str(amount_raw).replace(",", ""))
        except Exception:  # noqa: BLE001 - legacy rows may be dirty; keep them visible
            unclassified.append(row)
            continue
        old_total += amount
        qname = row.get("qname")
        concept = catalog.resolve_qname(qname) if catalog is not None and qname else None
        period_type = concept.period_type.value if concept is not None else row.get("period_type")
        label = row.get("label_zh") or (
            concept.label_zh if concept is not None else row.get("label") or qname or "未命名"
        )
        category = row.get("category") or "未分类"
        bucket_key = (qname, label, category, period_type)
        bucket = buckets_map.get(bucket_key)
        if bucket is None:
            bucket = LegacyBucket(
                qname=qname,
                label=label,
                category=category,
                period_type=period_type,
                total=str(amount),
                row_count=1,
                rows=[row],
            )
            buckets_map[bucket_key] = bucket
        else:
            bucket.total = str(Decimal(bucket.total) + amount)
            bucket.row_count += 1
            bucket.rows.append(row)
        corrected_total += amount

    warning = (
        "旧账把期间流量(duration)、某日余额(instant)与不同获批概念的三类记录当作一组直接相加；"
        "流量与余额、不同 QName/单位之间不存在可加性。下列桶按批准 QName 与 periodType 重新切分，"
        "旧的合并总额仅作为对照保留。"
    )
    return LegacyAudit(
        old_combined_total=str(old_total),
        corrected_total=str(corrected_total),
        buckets=sorted(buckets_map.values(), key=lambda item: (item.period_type or "", item.qname or "")),
        unclassified=unclassified,
        warning=warning,
    )


def read_legacy_ledger(path: str | Path, catalog: ApprovedCatalog | None = None) -> LegacyAudit:
    path = Path(path)
    rows: list[dict[str, Any]] = []
    if path.suffix.lower() == ".jsonl":
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    else:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload.get("rows", payload if isinstance(payload, list) else [])
    return audit_legacy_ledger(rows, catalog)


def reconcile(
    records: list[FactRecord],
    catalog: ApprovedCatalog | None = None,
    *,
    legacy_rows: list[dict[str, Any]] | None = None,
    legacy_path: str | Path | None = None,
    book: str | None = None,
) -> ReconciliationResult:
    """Run the full reconciliation pipeline over normalized inbox records."""
    eligible, quarantine_items = partition_records(records, catalog)

    grouped: dict[str, list[FactRecord]] = {}
    for record in eligible:
        grouped.setdefault(record.coordinate_key(), []).append(record)

    cells = [_build_cell(key, cell_records) for key, cell_records in sorted(grouped.items())]
    conflicts = [cell.conflict for cell in cells if cell.conflict is not None]

    flow_cells = [cell for cell in cells if cell.period_type == PeriodKind.DURATION.value]
    balance_cells = [cell for cell in cells if cell.period_type == PeriodKind.INSTANT.value]
    flow_rows = _build_subtotal_rows(flow_cells, scope="period_flow")
    balance_rows = _build_subtotal_rows(balance_cells, scope="period_end_balance")
    group_rows = _build_group_rows(flow_rows, balance_rows, catalog)

    state_sources: dict[str, list[dict[str, Any]]] = {"nil": [], "empty": [], "true_zero": []}
    unit_mix_map: dict[tuple[str, str, str, str], set[str]] = {}
    for cell in cells:
        state_sources["nil"].extend(cell.nil_sources)
        state_sources["empty"].extend(cell.empty_sources)
        state_sources["true_zero"].extend(cell.zero_sources)
        mix_key = (cell.concept_qname, cell.period_type, cell.entity, cell.period["key"])
        unit_mix_map.setdefault(mix_key, set()).add(cell.unit["key"])
    unit_mixes = [
        {
            "concept_qname": key[0],
            "period_type": key[1],
            "entity": key[2],
            "period": key[3],
            "units": sorted(unit_keys),
            "addable": len(unit_keys) == 1,
            "note": "同一概念-期间存在多个单位签名，已按单位分别出数，未跨单位相加。"
            if len(unit_keys) > 1
            else "单一单位签名，可在维度间相加。",
        }
        for key, unit_keys in sorted(unit_mix_map.items())
        if len(unit_keys) > 1
    ]

    legacy_audit = None
    if legacy_rows is not None:
        legacy_audit = audit_legacy_ledger(legacy_rows, catalog)
    elif legacy_path is not None:
        legacy_audit = read_legacy_ledger(legacy_path, catalog)

    return ReconciliationResult(
        catalog_id=catalog.catalog_id if catalog is not None else None,
        total_records=len(records),
        eligible_records=len(eligible),
        quarantine=quarantine_items,
        cells=cells,
        flow_rows=flow_rows,
        balance_rows=balance_rows,
        group_rows=group_rows,
        conflicts=conflicts,
        state_sources=state_sources,
        unit_mixes=unit_mixes,
        legacy_audit=legacy_audit,
        book=book,
    )
