"""Core measurement reconciliation for the archive desk.

For every measurement that has two summaries (one per Define-XML
contract), the reconciler:

1. resolves each summary's actual ItemRef through the OID index (never by
   display name);
2. distinguishes ``present`` / ``explicit_blank`` / ``absent``;
3. applies the record's approved linear conversion with exact rational
   arithmetic and checks the possible raw-value range;
4. classifies the joint explanation as ``confirmed``,
   ``multiple_candidates`` or ``no_common_explanation``;
5. builds one :class:`ArchiveEntry` per out-value carrying its real numeric
   type and checkable source clauses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Optional

from .define_contract import ContractIndex
from .model import (
    ArchiveEntry,
    Conversion,
    MeasurementResolution,
    PresenceKind,
    ReconcileStatus,
    SummaryRecord,
)
from .numeric import (
    exact_string,
    grid_points,
    parse_exact,
    to_json_number,
    token_decimal_places,
    token_numeric_kind,
)

_NUMERIC_DATA_TYPES = {"integer", "float", "decimal", "double", "real", "numeric", "number"}
_INTEGER_DATA_TYPES = {"integer", "int"}


@dataclass
class SummaryEvaluation:
    record: SummaryRecord
    presence: PresenceKind
    item: Any = None
    resolve_reason: str = ""
    raw_fraction: Optional[Fraction] = None
    numeric_kind: str = "text"
    canonical: Optional[Fraction] = None
    canonical_kind: str = "text"
    conversion: Optional[Conversion] = None
    range_reasons: list[str] = field(default_factory=list)
    clauses: list[dict[str, Any]] = field(default_factory=list)
    primary_clause: dict[str, Any] = field(default_factory=dict)
    candidate_step: Optional[Fraction] = None


def record_raw_value(record: SummaryRecord) -> Any:
    if record.raw_value is not None or "raw_value" in record.extra:
        return record.raw_value
    for key in ("value", "raw", "raw_result", "result_value"):
        if key in record.extra and record.extra[key] is not None:
            return record.extra[key]
    return record.raw_value


def classify_presence(record: SummaryRecord) -> PresenceKind:
    explicit = (record.presence or "").strip().lower()
    if explicit:
        for kind in PresenceKind:
            if kind.value == explicit:
                return kind
    if record.received is False:
        return PresenceKind.ABSENT
    raw = record_raw_value(record)
    if raw is None:
        return PresenceKind.ABSENT
    if isinstance(raw, str) and raw.strip() == "":
        return PresenceKind.EXPLICIT_BLANK
    if isinstance(raw, str) and raw.strip().lower() in {"<blank>", "__blank__", "blank"}:
        return PresenceKind.EXPLICIT_BLANK
    return PresenceKind.PRESENT


def _parse_range_bounds(raw_range: Any) -> tuple[Optional[Fraction], Optional[Fraction]]:
    if raw_range is None:
        return None, None
    if isinstance(raw_range, dict):
        low = raw_range.get("min", raw_range.get("low"))
        high = raw_range.get("max", raw_range.get("high"))
        return parse_exact(low) if low is not None else None, parse_exact(high) if high is not None else None
    if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
        low, high = raw_range
        return parse_exact(low) if low is not None else None, parse_exact(high) if high is not None else None
    return None, None


def _range_allows(comparator: str, raw: Fraction, values: list[str]) -> bool:
    comparator = (comparator or "").upper()
    parsed = [parse_exact(value) for value in values]
    parsed = [value for value in parsed if value is not None]
    if comparator in {"GE", ">="}:
        return bool(parsed) and raw >= parsed[0]
    if comparator in {"GT", ">"}:
        return bool(parsed) and raw > parsed[0]
    if comparator in {"LE", "<="}:
        return bool(parsed) and raw <= parsed[0]
    if comparator in {"LT", "<"}:
        return bool(parsed) and raw < parsed[0]
    if comparator in {"EQ", "="}:
        return bool(parsed) and raw == parsed[0]
    if comparator in {"NE", "!=", "<>"}:
        return bool(parsed) and raw != parsed[0]
    if comparator in {"IN", "BETWEEN"}:
        if len(parsed) >= 2 and comparator == "BETWEEN":
            return min(parsed) <= raw <= max(parsed)
        return raw in parsed
    return True


class Reconciler:
    """Resolve measurement groups into the three verdict classes."""

    def __init__(self, index: ContractIndex, *, default_candidate_step: Optional[str] = None):
        self.index = index
        self.default_candidate_step = parse_exact(default_candidate_step) if default_candidate_step else None

    def evaluate(self, record: SummaryRecord) -> SummaryEvaluation:
        evaluation = SummaryEvaluation(record=record, presence=classify_presence(record))
        item, reason = self.index.resolve(record.contract_id, record.table_oid, record.item_ref)
        evaluation.item = item
        evaluation.resolve_reason = reason

        if item is not None:
            evaluation.clauses = [clause.to_dict() for clause in item.clauses]
            if evaluation.clauses:
                evaluation.primary_clause = evaluation.clauses[0]

        step_text = record.candidate_step
        if step_text is None and record.extra.get("candidate_step") is not None:
            step_text = record.extra.get("candidate_step")
        if step_text is not None:
            evaluation.candidate_step = parse_exact(step_text)
        elif self.default_candidate_step is not None:
            evaluation.candidate_step = self.default_candidate_step

        if evaluation.presence != PresenceKind.PRESENT:
            return evaluation

        raw = record_raw_value(record)
        try:
            evaluation.raw_fraction = parse_exact(raw)
        except ValueError as exc:
            evaluation.range_reasons.append(f"unparseable_numeric_value: {exc}")
            return evaluation
        if evaluation.raw_fraction is None:
            evaluation.presence = PresenceKind.EXPLICIT_BLANK if isinstance(raw, str) else PresenceKind.ABSENT
            return evaluation

        data_type = item.data_type if item is not None else ""
        evaluation.numeric_kind = token_numeric_kind(raw, data_type or None)

        conversion_data = record.conversion
        if conversion_data is None and isinstance(record.extra.get("conversion"), dict):
            conversion_data = record.extra["conversion"]
        if conversion_data is not None:
            conversion = Conversion.from_dict(conversion_data)
        else:
            conversion = Conversion(conversion_id="IDENTITY", factor="1", offset="0")
        evaluation.conversion = conversion

        if not conversion.approved:
            evaluation.range_reasons.append(f"conversion {conversion.conversion_id} is not approved")

        factor = parse_exact(conversion.factor) or Fraction(1)
        offset = parse_exact(conversion.offset) or Fraction(0)
        canonical = factor * evaluation.raw_fraction + offset
        evaluation.canonical = canonical
        if data_type and data_type.lower() in _INTEGER_DATA_TYPES:
            evaluation.canonical_kind = "integer"
        elif data_type and data_type.lower() in _NUMERIC_DATA_TYPES:
            evaluation.canonical_kind = "decimal"
        else:
            evaluation.canonical_kind = evaluation.numeric_kind if evaluation.numeric_kind != "text" else "decimal"

        low, high = _parse_range_bounds(record.raw_range)
        if low is not None and evaluation.raw_fraction < low:
            evaluation.range_reasons.append(
                f"raw {exact_string(evaluation.raw_fraction)} below possible range minimum {exact_string(low)}"
            )
        if high is not None and evaluation.raw_fraction > high:
            evaluation.range_reasons.append(
                f"raw {exact_string(evaluation.raw_fraction)} above possible range maximum {exact_string(high)}"
            )

        if item is not None:
            for range_constraint in item.ranges:
                if not _range_allows(range_constraint.comparator, evaluation.raw_fraction, range_constraint.values):
                    evaluation.range_reasons.append(
                        f"contract range check {range_constraint.comparator} "
                        f"{','.join(range_constraint.values)} rejects raw {exact_string(evaluation.raw_fraction)}"
                    )

        return evaluation

    def reconcile_measurement(
        self,
        group: list[SummaryRecord],
        candidate_step: Optional[Fraction] = None,
    ) -> MeasurementResolution:
        measurements = [record.measurement_id or record.summary_id for record in group]
        measurement_id = str(measurements[0])
        batch_id = group[0].batch_id if group else ""
        resolution = MeasurementResolution(
            measurement_id=measurement_id,
            batch_id=batch_id,
            status=ReconcileStatus.NO_COMMON_EXPLANATION.value,
        )
        evaluations = [self.evaluate(record) for record in group]
        resolution.summaries = [self._summary_evidence(evaluation) for evaluation in evaluations]

        presence_problems = [
            f"{evaluation.record.summary_id}: {evaluation.presence.value}"
            for evaluation in evaluations
            if evaluation.presence != PresenceKind.PRESENT
        ]
        if presence_problems:
            resolution.reasons.append("summary_value_not_present: " + "; ".join(presence_problems))
            return resolution

        unresolved = [
            f"{evaluation.record.summary_id}: {evaluation.resolve_reason}"
            for evaluation in evaluations
            if evaluation.item is None or evaluation.resolve_reason
        ]
        if unresolved:
            resolution.reasons.append("item_ref_unresolved: " + "; ".join(unresolved))
            return resolution

        conversion_problems = [
            f"{evaluation.record.summary_id}: {reason}"
            for evaluation in evaluations
            for reason in evaluation.range_reasons
        ]
        if conversion_problems:
            resolution.reasons.extend(conversion_problems)
            return resolution

        canonical_values = [evaluation.canonical for evaluation in evaluations]
        if any(value is None for value in canonical_values):
            resolution.reasons.append("canonical value could not be computed")
            return resolution

        if len(set(canonical_values)) == 1:
            common = canonical_values[0]
            resolution.status = ReconcileStatus.CONFIRMED.value
            resolution.common_value_exact = exact_string(common)
            kind = evaluations[0].canonical_kind
            resolution.numeric_type = kind
            resolution.common_value = to_json_number(common, kind)
            resolution.candidates = [self._candidate_dict(common, kind, "exact_agreement")]
            return resolution

        step = candidate_step
        if step is None:
            steps = [evaluation.candidate_step for evaluation in evaluations if evaluation.candidate_step is not None]
            step = steps[0] if steps else self.default_candidate_step

        intervals: list[tuple[Fraction, Fraction]] = []
        for evaluation in evaluations:
            token_places = token_decimal_places(evaluation.record.raw_value)
            raw_quantum = Fraction(1, 10**token_places) if token_places else Fraction(1)
            factor = parse_exact(evaluation.conversion.factor) if evaluation.conversion else Fraction(1)
            half_width = raw_quantum * abs(factor) / 2
            center = evaluation.canonical
            intervals.append((center - half_width, center + half_width))

        lower = max(interval[0] for interval in intervals)
        upper = min(interval[1] for interval in intervals)
        if lower > upper:
            resolution.reasons.append(
                "translated values have no common feasible interval: "
                + " | ".join(
                    f"{evaluation.record.summary_id}={exact_string(evaluation.canonical)}"
                    for evaluation in evaluations
                )
            )
            return resolution

        if step is None:
            quanta = []
            for evaluation in evaluations:
                token_places = token_decimal_places(evaluation.record.raw_value)
                raw_quantum = Fraction(1, 10**token_places) if token_places else Fraction(1)
                factor = parse_exact(evaluation.conversion.factor) if evaluation.conversion else Fraction(1)
                quanta.append(raw_quantum * abs(factor))
            step = min(quanta) if quanta else Fraction(1)
        resolution.candidate_step = exact_string(step)

        points = grid_points(step, lower, upper)
        unique_points = sorted(set(points))
        resolution.candidates = [
            self._candidate_dict(point, self._grid_kind(evaluations, step), "joint_precision_interval")
            for point in unique_points
        ]
        if len(unique_points) == 1:
            common = unique_points[0]
            resolution.status = ReconcileStatus.CONFIRMED.value
            resolution.common_value_exact = exact_string(common)
            resolution.numeric_type = self._grid_kind(evaluations, step)
            resolution.common_value = to_json_number(common, resolution.numeric_type)
            resolution.candidates[0]["evidence"] = "single grid point in joint feasible interval"
            return resolution

        if len(unique_points) > 1:
            resolution.status = ReconcileStatus.MULTIPLE_CANDIDATES.value
            resolution.reasons.append(
                f"{len(unique_points)} distinct common originals satisfy conversions, ranges and precision"
            )
            return resolution

        resolution.reasons.append("no grid candidate in joint feasible interval")
        return resolution

    @staticmethod
    def _grid_kind(evaluations: list[SummaryEvaluation], step: Fraction) -> str:
        if step.denominator == 1 and all(
            (evaluation.item.data_type if evaluation.item else "") .lower() in _INTEGER_DATA_TYPES
            for evaluation in evaluations
        ):
            return "integer"
        return "decimal"

    @staticmethod
    def _candidate_dict(value: Fraction, numeric_kind: str, evidence: str) -> dict[str, Any]:
        return {
            "value": to_json_number(value, numeric_kind),
            "value_exact": exact_string(value),
            "numeric_type": numeric_kind,
            "evidence": evidence,
        }

    @staticmethod
    def _summary_evidence(evaluation: SummaryEvaluation) -> dict[str, Any]:
        record = evaluation.record
        return {
            "summary_id": record.summary_id,
            "contract_id": record.contract_id,
            "define_version": record.define_version or (evaluation.item.define_version if evaluation.item else ""),
            "table_oid": record.table_oid or (evaluation.item.group_oid if evaluation.item else ""),
            "item_ref": record.item_ref,
            "item_name": record.item_name or (evaluation.item.name if evaluation.item else ""),
            "presence": evaluation.presence.value,
            "raw_value": record_raw_value(record),
            "raw_numeric_type": evaluation.numeric_kind,
            "data_type": evaluation.item.data_type if evaluation.item else "",
            "canonical_value_exact": exact_string(evaluation.canonical) if evaluation.canonical is not None else None,
            "canonical_numeric_type": evaluation.canonical_kind,
            "conversion_id": evaluation.conversion.conversion_id if evaluation.conversion else None,
            "conversion": evaluation.conversion.to_dict() if evaluation.conversion else None,
            "range_reasons": evaluation.range_reasons,
            "resolve_reason": evaluation.resolve_reason,
            "clause_locator": evaluation.primary_clause.get("locator") if evaluation.primary_clause else "",
        }

    def build_entry(
        self,
        record: SummaryRecord,
        evaluation: SummaryEvaluation,
        resolution: Optional[MeasurementResolution],
        signature_id: str,
        signature_scope: dict[str, Any],
        batch_conformant: Optional[bool],
    ) -> ArchiveEntry:
        if evaluation.presence == PresenceKind.PRESENT and evaluation.canonical is not None:
            numeric_type = evaluation.canonical_kind
            value = to_json_number(evaluation.canonical, numeric_type)
            value_exact = exact_string(evaluation.canonical)
        else:
            declared = (evaluation.item.data_type if evaluation.item else "") or ""
            if declared.lower() in _INTEGER_DATA_TYPES:
                numeric_type = "integer"
            elif declared.lower() in _NUMERIC_DATA_TYPES:
                numeric_type = "decimal"
            else:
                numeric_type = None
            value = None
            value_exact = None

        status = resolution.status if resolution is not None else ReconcileStatus.CONFIRMED.value
        candidates = resolution.candidates if resolution is not None else []
        reasons = list(resolution.reasons) if resolution is not None else []
        entry_id = f"{record.batch_id}::{record.summary_id}::{record.item_ref}"
        clause = evaluation.primary_clause or {
            "document": record.contract_id,
            "define_version": record.define_version,
            "item_group_oid": record.table_oid,
            "item_oid": record.item_ref,
            "locator": f"{record.contract_id} {record.table_oid}/{record.item_ref}",
        }
        return ArchiveEntry(
            entry_id=entry_id,
            batch_id=record.batch_id,
            summary_id=record.summary_id,
            contract_id=record.contract_id,
            define_version=record.define_version or (evaluation.item.define_version if evaluation.item else ""),
            table_oid=record.table_oid or (evaluation.item.group_oid if evaluation.item else ""),
            item_ref=record.item_ref,
            item_name=record.item_name or (evaluation.item.name if evaluation.item else ""),
            item_kind=record.item_kind,
            presence=evaluation.presence.value,
            data_type=evaluation.item.data_type if evaluation.item else "",
            numeric_type=numeric_type,
            value=value,
            value_exact=value_exact,
            raw_value=record_raw_value(record),
            raw_presence=evaluation.presence.value,
            conversion=evaluation.conversion.to_dict() if evaluation.conversion else None,
            raw_range=record.raw_range,
            clause=clause,
            clauses=evaluation.clauses,
            measurement_id=record.measurement_id,
            resolution_status=status,
            candidates=candidates,
            reasons=reasons,
            signature_id=signature_id,
            signature_scope=signature_scope,
            batch_conformant=batch_conformant,
        )
