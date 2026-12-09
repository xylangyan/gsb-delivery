"""Validation rules that decide which inbox facts may enter subtotals.

Blocking problems (unapproved QName, context/periodType mismatch, unresolved
context or unreadable value) produce a :class:`QuarantineItem` that keeps the
original ticket and fact reference plus a machine code and human reason.
Quarantined facts never participate in subtotals but remain fully queryable.

The three non-numeric source states ``empty``, explicit ``nil`` and true zero
are *not* validation failures: they are preserved as distinct states.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from xbrl.reconcile.catalog import ApprovedCatalog
from xbrl.reconcile.model import FactRecord, IssueCode, PeriodKind, ValueState


@dataclass
class QuarantineItem:
    record: FactRecord
    reasons: list[dict[str, str]] = field(default_factory=list)

    @property
    def codes(self) -> list[str]:
        return [reason["code"] for reason in self.reasons]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.record.source.ticket_id,
            "file": self.record.source.file,
            "fact_id": self.record.source.fact_id,
            "record_id": self.record.record_id,
            "qname": self.record.catalog_qname or self.record.qname,
            "label_zh": self.record.label_zh,
            "context_id": self.record.context_id,
            "context_period": self.record.period.to_dict(),
            "approved_period_type": self.record.period_type.value if self.record.period_type else None,
            "state": self.record.state.value,
            "reasons": self.reasons,
            "source": self.record.source.to_dict(),
        }


def context_mismatch_reason(record: FactRecord) -> dict[str, str] | None:
    """Return a mismatch issue when the context period shape contradicts the approved periodType."""
    expected = record.period_type
    if expected is None or not record.approved:
        return None
    actual = record.period.kind
    if expected is PeriodKind.DURATION and actual is not PeriodKind.DURATION:
        return {
            "code": IssueCode.CONTEXT_PERIOD_MISMATCH.value,
            "reason": (
                f"获批概念 {record.catalog_qname} 的 periodType=duration（按期间计的流量），"
                f"原票 {record.source.label} 却配置了 {actual.value} 上下文（{record.period.key}）；"
                "瞬时上下文不能配给期间收入概念，该事实隔离且不参加小计。"
            ),
        }
    if expected is PeriodKind.INSTANT and actual is PeriodKind.DURATION:
        return {
            "code": IssueCode.CONTEXT_PERIOD_MISMATCH.value,
            "reason": (
                f"获批概念 {record.catalog_qname} 的 periodType=instant（某日余额），"
                f"原票 {record.source.label} 却配置了 duration 上下文（{record.period.key}）；"
                "期间上下文不能配给时点余额概念，该事实隔离且不参加小计。"
            ),
        }
    return None


def validate_record(record: FactRecord, catalog: ApprovedCatalog | None = None) -> list[dict[str, str]]:
    """Collect all blocking issues for one record."""
    reasons: list[dict[str, str]] = list(record.issues)
    if catalog is not None and not record.approved:
        concept = catalog.resolve(record.namespace, record.local_name)
        if concept is None:
            reasons.append(
                {
                    "code": IssueCode.UNAPPROVED_CONCEPT.value,
                    "reason": (
                        f"事实 QName {record.qname}（namespace={record.namespace}, local={record.local_name}）"
                        "不在批准分类中；汇总只接受获准概念，该事实隔离待核。"
                    ),
                }
            )
    mismatch = context_mismatch_reason(record)
    if mismatch is not None:
        reasons.append(mismatch)
    if record.state is ValueState.VALUE and record.value is None:
        reasons.append(
            {"code": IssueCode.UNREADABLE_VALUE.value, "reason": f"数值 {record.raw_value!r} 无法解析为十进制数。"}
        )
    return reasons


def partition_records(
    records: list[FactRecord], catalog: ApprovedCatalog | None = None
) -> tuple[list[FactRecord], list[QuarantineItem]]:
    """Split records into subtotal-eligible records and quarantined items."""
    eligible: list[FactRecord] = []
    quarantined: list[QuarantineItem] = []
    for record in records:
        reasons = validate_record(record, catalog)
        record.issues = reasons
        blocking = [reason for reason in reasons if reason["code"] != ""]
        if blocking:
            quarantined.append(QuarantineItem(record=record, reasons=reasons))
        else:
            eligible.append(record)
    return eligible, quarantined
