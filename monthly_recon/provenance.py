"""Per-cell effective-source resolution.

Precedence (only within the cell's own dataset):

1. an active SDMX observation occurrence (observation original fill); an
   explicitly registered null on that occurrence is preserved;
2. an approved narrow group belonging to the same dataset and valid for the
   period and selector;
3. a site default rule;
4. UNRESOLVED / CONFLICT.

Same-named groups in another dataset are never visible: group lookup is keyed
by ``(dataset_id, group_id)``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .bundle import CaseBundle, parse_number

OBSERVATION = "OBSERVATION"
APPROVED_GROUP = "APPROVED_GROUP"
SITE_DEFAULT = "SITE_DEFAULT"
UNRESOLVED = "UNRESOLVED"
CONFLICT = "CONFLICT"

DEFAULT_SOURCE_KINDS = {SITE_DEFAULT, APPROVED_GROUP}


def normalize_value(value: Any, convention: dict[str, Any]) -> float | None:
    """Normalize a reading according to the published reading convention."""
    number = parse_number(value)
    if number is None:
        return None
    decimals = int(convention.get("round_decimals", 1))
    if decimals < 0:
        return number
    quantum = Decimal(1).scaleb(-decimals)
    rounded = Decimal(str(number)).quantize(quantum, rounding=ROUND_HALF_UP)
    return float(rounded)


def values_equal(left: Any, right: Any, convention: dict[str, Any]) -> bool:
    left_norm = normalize_value(left, convention)
    right_norm = normalize_value(right, convention)
    if left_norm is None or right_norm is None:
        return left_norm is None and right_norm is None
    return abs(left_norm - right_norm) < 10 ** (
        -int(convention.get("round_decimals", 1)) - 6
    )


@dataclass
class CellResolution:
    dataset_id: str
    period: str
    region: str
    series: str
    value: float | None = None
    displayed_text: str = ""
    value_kind: str = "UNRESOLVED"  # VALUE / EXPLICIT_NULL / UNRESOLVED / CONFLICT
    source_kind: str = UNRESOLVED
    source_ref: str = ""
    approved_source_id: str = ""
    source_dataset_id: str = ""
    occurrence_ids: list[str] = field(default_factory=list)
    doc_ids: list[str] = field(default_factory=list)
    null_reason: str | None = None
    convention_id: str = ""
    competing_sources: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    assignment_origin: str = (
        "known_region"  # known_region / handover_scheme / ambiguous / conflict
    )

    @property
    def cell_key(self) -> tuple[str, str, str, str]:
        return (self.dataset_id, self.period, self.region, self.series)

    def to_row(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "period": self.period,
            "region_id": self.region,
            "series_id": self.series,
            "displayed_value": "" if self.value is None else f"{self.value:.1f}",
            "displayed_text": self.displayed_text,
            "value_kind": self.value_kind,
            "effective_source_kind": self.source_kind,
            "effective_source_ref": self.source_ref,
            "approved_source_id": self.approved_source_id,
            "source_dataset_id": self.source_dataset_id,
            "occurrence_ids": "|".join(self.occurrence_ids),
            "original_doc_ids": "|".join(self.doc_ids),
            "null_reason": self.null_reason or "",
            "convention_id": self.convention_id,
            "assignment_origin": self.assignment_origin,
            "warnings": ";".join(self.warnings),
            "competing_sources": "|".join(
                f"{item['source_kind']}:{item['source_ref']}({item['status']})"
                for item in self.competing_sources
            ),
        }


def _render_text(
    value: float | None, value_kind: str, convention: dict[str, Any]
) -> str:
    if value_kind == "EXPLICIT_NULL":
        return str(convention.get("explicit_null_token", "NA"))
    if value is None:
        return ""
    decimals = int(convention.get("round_decimals", 1))
    return f"{value:.{decimals}f}"


def resolve_cell(  # noqa: C901 - precedence chain with conflict branches
    bundle: CaseBundle,
    dataset_id: str,
    period: str,
    region_id: str,
    series_id: str,
    *,
    cutoff_at: str | None = None,
    assignments: dict[str, str] | None = None,
    convention_id: str | None = None,
) -> CellResolution:
    """Resolve the single effective cell for one grid coordinate.

    ``assignments`` maps unattributed occurrence ids to regions (a candidate
    attribution scheme). Occurrences whose own ``region`` is known are used
    directly.
    """
    convention_id = convention_id or _convention_for_period(bundle, period)
    convention = bundle.convention(convention_id)
    cell = CellResolution(
        dataset_id=dataset_id,
        period=period,
        region=region_id,
        series=series_id,
        convention_id=convention_id,
    )

    assignments = assignments or {}
    matching_occurrences: list[dict[str, Any]] = []
    for occ in bundle.active_occurrences(cutoff_at):
        if (
            occ["dataset_id"] != dataset_id
            or occ["period"] != period
            or occ["series"] != series_id
        ):
            continue
        occ_region = occ.get("region") or assignments.get(occ["occ_id"])
        if occ_region == region_id:
            matching_occurrences.append(occ)

    # Record non-effective competing sources for the audit trail.
    default_rule = bundle.default_for_cell(dataset_id, period, region_id, series_id)
    matching_groups = bundle.groups_for_cell(
        dataset_id, period, region_id, series_id, cutoff_at
    )

    for group in matching_groups:
        cell.competing_sources.append(
            {
                "source_kind": APPROVED_GROUP,
                "source_ref": f"{group['dataset_id']}:{group['group_id']}",
                "status": "candidate",
                "detail": group.get("approval_id", ""),
            }
        )
    if default_rule:
        cell.competing_sources.append(
            {
                "source_kind": SITE_DEFAULT,
                "source_ref": default_rule["rule_id"],
                "status": "candidate",
                "detail": default_rule.get("source_name", ""),
            }
        )

    if matching_occurrences:
        cell.occurrence_ids = [occ["occ_id"] for occ in matching_occurrences]
        cell.doc_ids = [
            occ.get("doc_id", "") for occ in matching_occurrences if occ.get("doc_id")
        ]
        if len(matching_occurrences) > 1:
            cell.warnings.append(
                f"DUPLICATE_OCCURRENCES:{len(matching_occurrences)} active observations map to one cell"
            )
            cell.source_kind = CONFLICT
            cell.value_kind = "CONFLICT"
            cell.displayed_text = "CONFLICT"
            cell.source_ref = "|".join(cell.occurrence_ids)
            return cell

        occ = matching_occurrences[0]
        cell.source_kind = OBSERVATION
        cell.source_ref = occ["occ_id"]
        cell.source_dataset_id = dataset_id
        if occ.get("region") is None:
            cell.assignment_origin = "handover_scheme"
        else:
            cell.assignment_origin = "known_region"

        raw_value = occ.get("value")
        if raw_value is None:
            cell.value = None
            cell.value_kind = "EXPLICIT_NULL"
            cell.null_reason = occ.get("null_reason") or "NOT_REGISTERED"
            cell.displayed_text = _render_text(None, "EXPLICIT_NULL", convention)
        else:
            cell.value = normalize_value(raw_value, convention)
            cell.value_kind = "VALUE"
            cell.displayed_text = _render_text(cell.value, "VALUE", convention)

        for item in cell.competing_sources:
            item["status"] = "not_effective_observation_present"
        return cell

    # No valid observation: approved group wins over site default.
    if len(matching_groups) > 1:
        cell.warnings.append("MULTIPLE_APPROVED_GROUPS")
        cell.source_kind = CONFLICT
        cell.value_kind = "CONFLICT"
        cell.displayed_text = "CONFLICT"
        cell.source_ref = "|".join(
            f"{g['dataset_id']}:{g['group_id']}" for g in matching_groups
        )
        return cell

    if matching_groups:
        group = matching_groups[0]
        rule = group.get("rule", {})
        cell.source_kind = APPROVED_GROUP
        cell.source_ref = f"{group['dataset_id']}:{group['group_id']}"
        cell.approved_source_id = group.get("approval_id", "")
        cell.source_dataset_id = group["dataset_id"]
        raw_value = rule.get("value")
        if rule.get("kind") == "registered_null" or raw_value is None:
            cell.value = None
            cell.value_kind = "EXPLICIT_NULL"
            cell.null_reason = rule.get("null_reason", "GROUP_REGISTERED_NULL")
            cell.displayed_text = _render_text(None, "EXPLICIT_NULL", convention)
        else:
            cell.value = normalize_value(raw_value, convention)
            cell.value_kind = "VALUE"
            cell.displayed_text = _render_text(cell.value, "VALUE", convention)
        winning_ref = f"{group['dataset_id']}:{group['group_id']}"
        for item in cell.competing_sources:
            if (
                item["source_kind"] == APPROVED_GROUP
                and item["source_ref"] == winning_ref
            ):
                item["status"] = "effective"
            elif item["source_kind"] == SITE_DEFAULT:
                item["status"] = "not_effective_approved_group"
        return cell

    if default_rule:
        cell.source_kind = SITE_DEFAULT
        cell.source_ref = default_rule["rule_id"]
        cell.source_dataset_id = dataset_id
        if default_rule.get("registered_null") or default_rule.get("value") is None:
            cell.value = None
            cell.value_kind = "EXPLICIT_NULL"
            cell.null_reason = default_rule.get("null_reason", "DEFAULT_NULL")
            cell.displayed_text = _render_text(None, "EXPLICIT_NULL", convention)
        else:
            cell.value = normalize_value(default_rule["value"], convention)
            cell.value_kind = "VALUE"
            cell.displayed_text = _render_text(cell.value, "VALUE", convention)
        for item in cell.competing_sources:
            if (
                item["source_kind"] == SITE_DEFAULT
                and item["source_ref"] == default_rule["rule_id"]
            ):
                item["status"] = "effective"
        return cell

    cell.value_kind = UNRESOLVED
    cell.source_kind = UNRESOLVED
    cell.displayed_text = ""
    cell.warnings.append("NO_APPROVED_SOURCE")
    return cell


def _convention_for_period(bundle: CaseBundle, period: str) -> str:
    for convention_id, convention in bundle.conventions.items():
        name = convention.get("name", "")
        if period in name:
            return convention_id
    return f"CONV-{period}"


def count_default_usage(
    cells: list[CellResolution], source_kinds: set[str] | None = None
) -> int:
    kinds = source_kinds or DEFAULT_SOURCE_KINDS
    return sum(1 for cell in cells if cell.source_kind in kinds)
