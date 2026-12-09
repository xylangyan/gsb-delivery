"""Neutral fact model for the approved-classification reconciliation engine.

The engine works on :class:`FactRecord` instances regardless of whether they
originated from a streaming XBRL instance parse or a neutral JSONL inbox export.
Every record keeps its full provenance so that every subtotal can be traced back
to the original ticket (submission file), fact id and the exact coordinates used
for grouping.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any


class ValueState(str, Enum):
    """The three mutually exclusive source states a numeric fact can carry."""

    VALUE = "value"
    NIL = "nil"
    EMPTY = "empty"


class PeriodKind(str, Enum):
    INSTANT = "instant"
    DURATION = "duration"
    FOREVER = "forever"


class IssueCode(str, Enum):
    UNAPPROVED_CONCEPT = "unapproved_concept"
    CONTEXT_PERIOD_MISMATCH = "context_period_mismatch"
    MISSING_CONTEXT = "missing_context"
    UNREADABLE_VALUE = "unreadable_value"
    UNSUPPORTED_UNIT = "unsupported_unit"


@dataclass(frozen=True)
class DimensionCoord:
    """One explicit or typed dimension member on a context."""

    dimension_qname: str
    member_qname: str | None = None
    typed_value: str | None = None

    @property
    def key(self) -> str:
        if self.member_qname is not None:
            return f"{self.dimension_qname}={self.member_qname}"
        return f"{self.dimension_qname}={self.typed_value}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension_qname,
            "member": self.member_qname,
            "typed_value": self.typed_value,
            "key": self.key,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DimensionCoord:
        return cls(
            dimension_qname=data["dimension_qname"] if "dimension_qname" in data else data["dimension"],
            member_qname=data.get("member_qname", data.get("member")),
            typed_value=data.get("typed_value"),
        )


@dataclass(frozen=True)
class PeriodCoord:
    """Canonical period coordinate.

    * instant: ``date`` is the single balance date (``YYYY-MM-DD``).
    * duration: ``start``/``end`` are the inclusive flow interval.
    """

    kind: PeriodKind
    date: str | None = None
    start: str | None = None
    end: str | None = None

    @property
    def key(self) -> str:
        if self.kind is PeriodKind.INSTANT:
            return f"instant:{self.date}"
        if self.kind is PeriodKind.DURATION:
            return f"duration:{self.start}/{self.end}"
        return "forever"

    @property
    def label(self) -> str:
        if self.kind is PeriodKind.INSTANT:
            return self.date or ""
        if self.kind is PeriodKind.DURATION:
            return f"{self.start}..{self.end}"
        return "forever"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "date": self.date, "start": self.start, "end": self.end, "key": self.key}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PeriodCoord:
        return cls(kind=PeriodKind(data["kind"]), date=data.get("date"), start=data.get("start"), end=data.get("end"))


@dataclass(frozen=True)
class SourceRef:
    """Pointer back to the original incoming ticket and XML fact."""

    ticket_id: str
    file: str
    fact_id: str | None = None
    duplicate_group: str | None = None
    submission_kind: str | None = None
    signing_id: str | None = None
    book: str | None = None

    @property
    def label(self) -> str:
        fact_part = f"#{self.fact_id}" if self.fact_id else ""
        return f"{self.ticket_id}{fact_part}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "file": self.file,
            "fact_id": self.fact_id,
            "duplicate_group": self.duplicate_group,
            "submission_kind": self.submission_kind,
            "signing_id": self.signing_id,
            "book": self.book,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceRef:
        return cls(
            ticket_id=data["ticket_id"],
            file=data["file"],
            fact_id=data.get("fact_id"),
            duplicate_group=data.get("duplicate_group"),
            submission_kind=data.get("submission_kind"),
            signing_id=data.get("signing_id"),
            book=data.get("book"),
        )


@dataclass
class FactRecord:
    """One normalized fact from the temporary inbox."""

    record_id: str
    source: SourceRef
    namespace: str
    local_name: str
    qname: str
    context_id: str | None
    entity: str
    entity_scheme: str | None
    period: PeriodCoord
    dimensions: tuple[DimensionCoord, ...]
    unit_id: str | None
    unit_key: str
    unit_display: str
    state: ValueState
    value: Decimal | None
    raw_value: str | None
    decimals: int | None
    precision: int | None
    catalog_qname: str | None = None
    approved: bool = False
    period_type: PeriodKind | None = None
    label_zh: str | None = None
    semantic_group: str | None = None
    canonical_entity: str | None = None
    issues: list[dict[str, str]] = field(default_factory=list)

    @property
    def real_entity(self) -> str:
        """The reporting entity from the context identifier, normalized via catalog aliases."""
        if self.canonical_entity:
            return self.canonical_entity
        if self.entity_scheme:
            return f"{self.entity_scheme}|{self.entity}"
        return self.entity

    @property
    def dimensions_key(self) -> str:
        return "|".join(dim.key for dim in sorted(self.dimensions, key=lambda item: item.key))

    def coordinate_key(self) -> str:
        """Full aggregation coordinate excluding precision/value.

        Precision is kept as per-observation evidence and reconciled through
        rounding intervals instead of splitting duplicate reports into groups.
        """
        return "::".join(
            (
                self.catalog_qname or self.qname,
                (self.period_type or self.period.kind).value,
                self.real_entity,
                self.period.key,
                self.dimensions_key or "-",
                self.unit_key,
            )
        )

    def to_dict(self, *, decimal_as_string: bool = True) -> dict[str, Any]:
        value: Any
        if self.value is None:
            value = None
        elif decimal_as_string:
            value = str(self.value)
        else:
            value = float(self.value)
        return {
            "record_id": self.record_id,
            "source": self.source.to_dict(),
            "namespace": self.namespace,
            "local_name": self.local_name,
            "qname": self.qname,
            "context_id": self.context_id,
            "entity": self.entity,
            "entity_scheme": self.entity_scheme,
            "real_entity": self.real_entity,
            "period": self.period.to_dict(),
            "dimensions": [dim.to_dict() for dim in self.dimensions],
            "dimensions_key": self.dimensions_key,
            "unit_id": self.unit_id,
            "unit_key": self.unit_key,
            "unit_display": self.unit_display,
            "state": self.state.value,
            "value": value,
            "raw_value": self.raw_value,
            "decimals": self.decimals,
            "precision": self.precision,
            "catalog_qname": self.catalog_qname,
            "approved": self.approved,
            "period_type": self.period_type.value if self.period_type else None,
            "label_zh": self.label_zh,
            "semantic_group": self.semantic_group,
            "canonical_entity": self.canonical_entity,
            "coordinate_key": self.coordinate_key(),
            "issues": self.issues,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FactRecord:
        value_raw = data.get("value")
        value = Decimal(str(value_raw)) if value_raw is not None else None
        return cls(
            record_id=data["record_id"],
            source=SourceRef.from_dict(data["source"]),
            namespace=data["namespace"],
            local_name=data["local_name"],
            qname=data["qname"],
            context_id=data.get("context_id"),
            entity=data["entity"],
            entity_scheme=data.get("entity_scheme"),
            period=PeriodCoord.from_dict(data["period"]),
            dimensions=tuple(DimensionCoord.from_dict(item) for item in data.get("dimensions", [])),
            unit_id=data.get("unit_id"),
            unit_key=data.get("unit_key", ""),
            unit_display=data.get("unit_display", ""),
            state=ValueState(data.get("state", "value")),
            value=value,
            raw_value=data.get("raw_value"),
            decimals=data.get("decimals"),
            precision=data.get("precision"),
            catalog_qname=data.get("catalog_qname"),
            approved=data.get("approved", False),
            period_type=PeriodKind(data["period_type"]) if data.get("period_type") else None,
            label_zh=data.get("label_zh"),
            semantic_group=data.get("semantic_group"),
            canonical_entity=data.get("canonical_entity"),
            issues=data.get("issues", []),
        )


def canonical_decimal(value: Any) -> Decimal | None:
    """Parse a numeric XML/JSON value exactly as Decimal."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    return Decimal(text)
