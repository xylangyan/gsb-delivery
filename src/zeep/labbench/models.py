"""Data model for the lab-bench report reconciliation service.

The model keeps three things separate on purpose:

* the authoritative value and unit of a measurement, exactly as read from the
  source document;
* the display unit of each occurrence, which may differ between groups; and
* the canonical value used only for arithmetic when reconciling reports.

Reference identity is also separate from sample identity.  A measurement that
is referenced by two display groups is one actual measurement; two rows that
merely share a sample number and a value are two actual measurements.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Optional, Tuple

__all__ = [
    "BatchReport",
    "DetailScope",
    "ExportResult",
    "Group",
    "LabBenchError",
    "Measurement",
    "Occurrence",
    "Quantity",
    "Reconciliation",
    "SamplePair",
    "Status",
    "contract_error",
    "export_error",
]


class LabBenchError(ValueError):
    """Base error for lab-bench report handling."""


class ContractError(LabBenchError):
    """A document could not be read through its locked WSDL."""


class ExportError(LabBenchError):
    """A report cannot be represented without inventing data."""


def contract_error(message: str) -> ContractError:
    return ContractError(message)


def export_error(message: str) -> ExportError:
    return ExportError(message)


class Status(str, Enum):
    MEASURED = "measured"
    PENDING = "pending"
    UNKNOWN = "unknown"


class DetailScope(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    SUBTOTAL_ONLY = "subtotal_only"
    UNAVAILABLE = "unavailable"


def _decimal_text(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return format(value, "f")


@dataclass(frozen=True)
class Quantity:
    """An amount together with the unit that was present beside it."""

    amount: Optional[Decimal]
    unit: Optional[str] = None

    @property
    def complete(self) -> bool:
        return self.amount is not None and self.unit is not None

    def as_dict(self) -> dict:
        return {"amount": _decimal_text(self.amount), "unit": self.unit}


@dataclass(frozen=True)
class Occurrence:
    """A place where a measurement was displayed.

    ``display_amount`` is the value converted to ``display_unit`` for this
    particular group.  It is presentation data only; arithmetic for the batch
    uses ``Measurement.native``.
    """

    group_index: int
    group_key: Optional[str]
    audience: Optional[str]
    item_index: int
    display_amount: Optional[Decimal]
    display_unit: Optional[str]
    unit_source: str
    xpath: str
    reference_id: Optional[str] = None

    @property
    def is_reference(self) -> bool:
        return self.reference_id is not None

    def as_dict(self) -> dict:
        return {
            "group_index": self.group_index,
            "group_key": self.group_key,
            "audience": self.audience,
            "item_index": self.item_index,
            "display_amount": _decimal_text(self.display_amount),
            "display_unit": self.display_unit,
            "unit_source": self.unit_source,
            "xpath": self.xpath,
            "is_reference": self.is_reference,
            "reference_id": self.reference_id,
        }


@dataclass(frozen=True)
class Measurement:
    """One actual measurement, deduplicated by source reference only."""

    identity: str
    sample_id: Optional[str]
    native: Quantity
    status: Status
    occurrences: Tuple[Occurrence, ...] = ()
    reference_id: Optional[str] = None
    source_xpath: Optional[str] = None
    unit_missing: bool = False

    @property
    def aggregatable(self) -> bool:
        return self.status == Status.MEASURED and self.native.complete

    @property
    def safe_to_forward(self) -> bool:
        """Whether the row can be replayed without inventing sample data.

        A pending value is safe to forward as an explicit nil; an unknown value
        is not, because its absence does not mean "waiting for the original".
        """
        if self.sample_id is None or self.status == Status.UNKNOWN:
            return False
        if self.status == Status.PENDING:
            return True
        return self.native.amount is not None

    @property
    def display_units(self) -> Tuple[str, ...]:
        units = {
            occurrence.display_unit
            for occurrence in self.occurrences
            if occurrence.display_unit is not None
        }
        if self.native.unit is not None:
            units.add(self.native.unit)
        return tuple(sorted(units))

    def as_dict(self) -> dict:
        return {
            "identity": self.identity,
            "sample_id": self.sample_id,
            "native": self.native.as_dict(),
            "status": self.status.value,
            "aggregatable": self.aggregatable,
            "safe_to_forward": self.safe_to_forward,
            "unit_missing": self.unit_missing,
            "reference_id": self.reference_id,
            "source_xpath": self.source_xpath,
            "occurrences": [item.as_dict() for item in self.occurrences],
        }


@dataclass(frozen=True)
class Group:
    """A display group read from one report generation."""

    index: int
    key: Optional[str]
    audience: Optional[str]
    unit: Optional[str]
    unit_source: str
    subtotal: Optional[Quantity] = None
    subtotal_unit_source: Optional[str] = None
    occurrences: Tuple[Occurrence, ...] = ()
    measured_subtotal: Optional[Decimal] = None
    subtotal_matches: Optional[bool] = None
    scope: DetailScope = DetailScope.UNAVAILABLE

    @property
    def item_count(self) -> int:
        return len(self.occurrences)

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "key": self.key,
            "audience": self.audience,
            "unit": self.unit,
            "unit_source": self.unit_source,
            "subtotal": self.subtotal.as_dict() if self.subtotal else None,
            "subtotal_unit_source": self.subtotal_unit_source,
            "measured_subtotal": _decimal_text(self.measured_subtotal),
            "subtotal_matches": self.subtotal_matches,
            "scope": self.scope.value,
            "items": [item.as_dict() for item in self.occurrences],
        }


@dataclass(frozen=True)
class BatchReport:
    """A normalized report for one generation and one sample batch."""

    generation: str
    batch_id: Optional[str]
    groups: Tuple[Group, ...] = ()
    measurements: Tuple[Measurement, ...] = ()
    reported_total: Optional[Quantity] = None
    canonical_unit: Optional[str] = None
    measured_total: Optional[Decimal] = None
    scope: DetailScope = DetailScope.UNAVAILABLE
    warnings: Tuple[str, ...] = ()
    source_sha256: Optional[str] = None

    @classmethod
    def from_source(cls, *, generation: str, source: bytes, **kwargs) -> "BatchReport":
        return cls(
            generation=generation,
            source_sha256=hashlib.sha256(source).hexdigest(),
            **kwargs,
        )

    @property
    def pending(self) -> Tuple[Measurement, ...]:
        return tuple(
            item for item in self.measurements if item.status == Status.PENDING
        )

    @property
    def unknown(self) -> Tuple[Measurement, ...]:
        return tuple(
            item for item in self.measurements if item.status == Status.UNKNOWN
        )

    @property
    def forwardable(self) -> Tuple[Measurement, ...]:
        return tuple(item for item in self.measurements if item.safe_to_forward)

    @property
    def total(self) -> Optional[Decimal]:
        """The best provable total in ``canonical_unit``.

        For reports with details this is the deduplicated sum.  For a
        subtotal-only report it is the declared subtotal.  A partial total is a
        known lower bound and is reported together with ``scope``.
        """
        if self.measurements:
            return self.measured_total
        if (
            self.reported_total is not None
            and self.reported_total.amount is not None
            and self.reported_total.unit is not None
            and self.canonical_unit is not None
        ):
            from zeep.labbench.units import convert

            return convert(
                self.reported_total.amount,
                self.reported_total.unit,
                self.canonical_unit,
            )
        if self.reported_total is not None:
            return self.reported_total.amount
        return None

    @property
    def total_complete(self) -> bool:
        return self.total is not None and self.scope in (
            DetailScope.COMPLETE,
            DetailScope.SUBTOTAL_ONLY,
        )

    def measurement_for(self, identity: str) -> Optional[Measurement]:
        return next(
            (item for item in self.measurements if item.identity == identity),
            None,
        )

    def as_dict(self) -> dict:
        return {
            "generation": self.generation,
            "batch_id": self.batch_id,
            "scope": self.scope.value,
            "canonical_unit": self.canonical_unit,
            "measured_total": _decimal_text(self.measured_total),
            "reported_total": (
                self.reported_total.as_dict() if self.reported_total else None
            ),
            "total": _decimal_text(self.total),
            "total_complete": self.total_complete,
            "source_sha256": self.source_sha256,
            "groups": [group.as_dict() for group in self.groups],
            "measurements": [item.as_dict() for item in self.measurements],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class SamplePair:
    """A report row keyed by actual sample identity, never by value."""

    batch_id: Optional[str]
    sample_id: Optional[str]
    ordinal: int
    legacy: Optional[Measurement]
    current: Optional[Measurement]

    @property
    def pending(self) -> bool:
        return any(
            item is not None and item.status == Status.PENDING
            for item in (self.legacy, self.current)
        )

    @property
    def forwardable(self) -> bool:
        return all(
            item is None or item.safe_to_forward for item in (self.legacy, self.current)
        )

    def as_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "sample_id": self.sample_id,
            "ordinal": self.ordinal,
            "pending": self.pending,
            "forwardable": self.forwardable,
            "legacy": self.legacy.as_dict() if self.legacy else None,
            "current": self.current.as_dict() if self.current else None,
        }


@dataclass(frozen=True)
class Reconciliation:
    batch_id: Optional[str]
    canonical_unit: Optional[str]
    legacy_total: Optional[Decimal]
    current_total: Optional[Decimal]
    legacy_scope: DetailScope
    current_scope: DetailScope
    warnings: Tuple[str, ...] = ()
    unmatched_legacy: Tuple[str, ...] = ()
    unmatched_current: Tuple[str, ...] = ()
    samples: Tuple[SamplePair, ...] = ()

    @property
    def delta(self) -> Optional[Decimal]:
        if self.legacy_total is None or self.current_total is None:
            return None
        return self.legacy_total - self.current_total

    @property
    def totals_match(self) -> Optional[bool]:
        if self.legacy_total is None or self.current_total is None:
            return None
        return self.legacy_total == self.current_total

    @property
    def complete(self) -> bool:
        return (
            self.totals_match is True
            and not self.unmatched_legacy
            and not self.unmatched_current
            and self.legacy_scope == DetailScope.COMPLETE
            and self.current_scope == DetailScope.COMPLETE
        )

    def as_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "canonical_unit": self.canonical_unit,
            "legacy_total": _decimal_text(self.legacy_total),
            "current_total": _decimal_text(self.current_total),
            "delta": _decimal_text(self.delta),
            "totals_match": self.totals_match,
            "complete": self.complete,
            "legacy_scope": self.legacy_scope.value,
            "current_scope": self.current_scope.value,
            "warnings": list(self.warnings),
            "unmatched_legacy": list(self.unmatched_legacy),
            "unmatched_current": list(self.unmatched_current),
            "samples": [item.as_dict() for item in self.samples],
        }


@dataclass(frozen=True)
class ExportResult:
    """A rendered document plus what could not be forwarded safely."""

    generation: str
    xml: bytes
    report: BatchReport
    dropped: Tuple[Measurement, ...] = ()
    warnings: Tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict:
        return {
            "generation": self.generation,
            "xml_sha256": hashlib.sha256(self.xml).hexdigest(),
            "report": self.report.as_dict(),
            "dropped": [item.as_dict() for item in self.dropped],
            "warnings": list(self.warnings),
        }
