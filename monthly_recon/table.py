"""Assemble the current effective monthly table and audit registers."""

from __future__ import annotations

from typing import Any

from .bundle import CaseBundle
from .provenance import (
    APPROVED_GROUP,
    CONFLICT,
    OBSERVATION,
    SITE_DEFAULT,
    CellResolution,
)
from .solver import evaluate_receipt_on_cell, solve_handover

TABLE_FIELDS = [
    "section",
    "attribution_status",
    "scheme_id",
    "dataset_id",
    "dataset_name",
    "period",
    "region_id",
    "region_name",
    "series_id",
    "series_name",
    "displayed_value",
    "displayed_text",
    "value_kind",
    "effective_source_kind",
    "effective_source_ref",
    "approved_source_id",
    "source_dataset_id",
    "occurrence_ids",
    "original_doc_ids",
    "null_reason",
    "convention_id",
    "assignment_origin",
    "warnings",
    "competing_sources",
    "candidate_scheme_ids",
    "candidate_occurrence_ids",
]

SOURCE_REGISTER_FIELDS = [
    "dataset_id",
    "period",
    "region_id",
    "region_name",
    "series_id",
    "series_name",
    "displayed_value",
    "value_kind",
    "effective_source_kind",
    "effective_source_ref",
    "approved_source_id",
    "source_dataset_id",
    "occurrence_ids",
    "original_doc_ids",
    "null_reason",
    "convention_id",
    "attribution_status",
    "scheme_id",
    "evidence_receipt_ids",
    "competing_sources",
    "warnings",
]

RECEIPT_AUDIT_FIELDS = [
    "receipt_id",
    "issued_at",
    "period",
    "dataset_id",
    "signed_region",
    "series",
    "receipt_value",
    "claimed_proof",
    "default_limit",
    "status",
    "conflict_class",
    "reasons",
    "detail",
]

DOCUMENT_COUNT_FIELDS = [
    "handover_id",
    "basis_scheme_id",
    "basis_status",
    "region",
    "region_name",
    "signed_out_count",
    "assigned_count",
    "reconciled",
]

ORIGINAL_DOCUMENT_FIELDS = [
    "doc_id",
    "occurrence_id",
    "dataset_id",
    "period",
    "series",
    "value",
    "null_reason",
    "handover_id",
    "known_region",
    "resolved_region",
    "region_resolution",
    "convention_id",
]


def solve_all(bundle: CaseBundle) -> dict[str, dict[str, Any]]:
    return {
        hc["handover_id"]: solve_handover(bundle, hc) for hc in bundle.handover_cases
    }


def _base_row(
    bundle: CaseBundle,
    cell: CellResolution,
    section: str,
    attribution_status: str,
    scheme_id: str = "",
    candidate_schemes: list[str] | None = None,
    candidate_occs: list[str] | None = None,
) -> dict[str, Any]:
    row = cell.to_row()
    row.update(
        {
            "section": section,
            "attribution_status": attribution_status,
            "scheme_id": scheme_id,
            "dataset_name": bundle.dataset_names.get(cell.dataset_id, cell.dataset_id),
            "region_name": bundle.region_names.get(cell.region, cell.region)
            if cell.region
            else "",
            "series_name": bundle.series_names.get(cell.series, cell.series),
            "candidate_scheme_ids": "|".join(candidate_schemes or []),
            "candidate_occurrence_ids": "|".join(candidate_occs or []),
        }
    )
    return {field: row.get(field, "") for field in TABLE_FIELDS}


def build_current_table(  # noqa: C901 - handover branches plus regular grid assembly
    bundle: CaseBundle, results: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    as_of = bundle.meta["as_of"]
    rows: list[dict[str, Any]] = []
    emitted_keys: set[tuple[str, str, str, str]] = set()

    # 1) Handover cases drive the historical attribution rows.
    for handover in bundle.handover_cases:
        hc_id = handover["handover_id"]
        result = results[hc_id]
        if result["consistent_count"] == 1:
            winner = result["consistent_schemes"][0]
            for occ_id in result["occurrence_ids"]:
                occ = bundle.occ_by_id[occ_id]
                region = winner["assignment"][occ_id]
                cell = resolve_cell_direct(bundle, handover, winner["assignment"], occ)
                key = cell.cell_key
                emitted_keys.add(key)
                status = "RESOLVED_UNIQUE_SCHEME"
                rows.append(
                    _base_row(
                        bundle,
                        cell,
                        "HISTORICAL_HANDOVER"
                        if handover["period"] < bundle.meta["monthly_grid_months"][0]
                        else "MONTHLY_GRID",
                        status,
                        winner["scheme_id"],
                    )
                )
        elif result["consistent_count"] > 1:
            for coordinate in _ambiguous_coordinates(bundle, handover, result):
                cell = resolve_cell_direct(
                    bundle,
                    handover,
                    result["consistent_schemes"][0]["assignment"],
                    coordinate[3],
                    forced_region=coordinate[2],
                )
                cell.assignment_origin = "ambiguous"
                cell.warnings.append("ATTRIBUTION_MULTIPLE_CONSISTENT_SCHEMES")
                cell.occurrence_ids = list(result["occurrence_ids"])
                cell.doc_ids = [
                    bundle.occ_by_id[occ_id].get("doc_id", "")
                    for occ_id in result["occurrence_ids"]
                    if bundle.occ_by_id[occ_id].get("doc_id")
                ]
                cell.source_ref = "|".join(result["occurrence_ids"])
                rows.append(
                    _base_row(
                        bundle,
                        cell,
                        "HISTORICAL_HANDOVER",
                        "MULTIPLE_CONSISTENT_SCHEMES",
                        "",
                        candidate_schemes=[
                            scheme["scheme_id"]
                            for scheme in result["consistent_schemes"]
                        ],
                        candidate_occs=list(result["occurrence_ids"]),
                    )
                )
                emitted_keys.add(cell.cell_key)
        else:
            for occ_id in result["occurrence_ids"]:
                occ = bundle.occ_by_id[occ_id]
                conflict_cell = CellResolution(
                    dataset_id=handover["dataset_id"],
                    period=handover["period"],
                    region="",
                    series=occ["series"],
                    value=occ.get("value"),
                    displayed_text="CONFLICT",
                    value_kind="CONFLICT",
                    source_kind=CONFLICT,
                    source_ref=occ_id,
                    occurrence_ids=[occ_id],
                    doc_ids=[occ.get("doc_id", "")],
                    convention_id=handover.get("convention_id", ""),
                    assignment_origin="conflict",
                    warnings=[f"INFEASIBLE_HANDOVER:{hc_id}"]
                    + result["schemes"][0]["violations"]
                    if result["schemes"]
                    else [f"INFEASIBLE_HANDOVER:{hc_id}"],
                )
                rows.append(
                    _base_row(
                        bundle,
                        conflict_cell,
                        "HISTORICAL_CONFLICT",
                        "INFEASIBLE_NO_CONSISTENT_SCHEME",
                        "COUNT_NAIVE_ONLY",
                        candidate_schemes=[
                            scheme["scheme_id"] for scheme in result["schemes"]
                        ],
                        candidate_occs=[occ_id],
                    )
                )

    # 2) Regular grid coordinates from known occurrences, defaults and groups.
    coordinates: set[tuple[str, str, str, str]] = set()
    for occ in bundle.active_occurrences(as_of):
        if occ.get("region"):
            coordinates.add(
                (occ["dataset_id"], occ["period"], occ["region"], occ["series"])
            )
    for rule in bundle.default_rules:
        for period in rule.get("periods", []):
            coordinates.add(
                (rule["dataset_id"], period, rule["region"], rule["series"])
            )
    for group in bundle.groups:
        if group.get("available_at", "") > as_of:
            continue
        for period in group.get("valid_months", []):
            for region in group.get("selector", {}).get("regions", []):
                for series in group.get("selector", {}).get("series", []):
                    coordinates.add((group["dataset_id"], period, region, series))

    for key in sorted(coordinates):
        if key in emitted_keys:
            continue
        dataset_id, period, region, series = key
        cell = resolve_cell_direct_kw(bundle, dataset_id, period, region, series, as_of)
        section = (
            "MONTHLY_GRID"
            if period in bundle.meta["monthly_grid_months"]
            else "HISTORICAL"
        )
        status = (
            "RESOLVED"
            if cell.source_kind not in {CONFLICT, "UNRESOLVED"}
            else cell.source_kind
        )
        rows.append(_base_row(bundle, cell, section, status))

    rows.sort(
        key=lambda row: (
            row["period"],
            row["dataset_id"],
            row["region_id"],
            row["series_id"],
            row["section"],
            row["effective_source_ref"],
        )
    )
    return rows


def resolve_cell_direct(
    bundle: CaseBundle,
    handover: dict[str, Any],
    assignment: dict[str, str],
    occ_or_series: Any,
    forced_region: str | None = None,
) -> CellResolution:
    if isinstance(occ_or_series, dict):
        occ = occ_or_series
        region = assignment[occ["occ_id"]]
        series = occ["series"]
    else:
        series = occ_or_series
        region = forced_region or ""
    return resolve_cell_direct_kw(
        bundle,
        handover["dataset_id"],
        handover["period"],
        region,
        series,
        assignments=assignment,
        convention_id=handover.get("convention_id"),
    )


def resolve_cell_direct_kw(
    bundle: CaseBundle,
    dataset_id: str,
    period: str,
    region: str,
    series: str,
    cutoff_at: str | None = None,
    assignments: dict[str, str] | None = None,
    convention_id: str | None = None,
) -> CellResolution:
    from .provenance import resolve_cell

    return resolve_cell(
        bundle,
        dataset_id,
        period,
        region,
        series,
        cutoff_at=cutoff_at,
        assignments=assignments,
        convention_id=convention_id,
    )


def _ambiguous_coordinates(
    bundle: CaseBundle, handover: dict[str, Any], result: dict[str, Any]
) -> list[tuple[str, str, str]]:
    coordinates: set[tuple[str, str, str]] = set()
    for scheme in result["consistent_schemes"]:
        for occ_id in result["occurrence_ids"]:
            occ = bundle.occ_by_id[occ_id]
            coordinates.add(
                (
                    handover["dataset_id"],
                    handover["period"],
                    scheme["assignment"][occ_id],
                    occ["series"],
                )
            )
    return sorted(coordinates)


def build_source_register(
    bundle: CaseBundle,
    table_rows: list[dict[str, Any]],
    receipt_status: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    receipt_by_cell: dict[tuple[str, str, str, str], list[str]] = {}
    for receipt in bundle.receipts:
        key = (
            receipt["dataset_id"],
            receipt["period"],
            receipt.get("signed_region") or "",
            receipt.get("series") or "",
        )
        receipt_by_cell.setdefault(key, []).append(receipt["receipt_id"])

    register: list[dict[str, Any]] = []
    for row in table_rows:
        key = (row["dataset_id"], row["period"], row["region_id"], row["series_id"])
        evidence = list(receipt_by_cell.get(key, []))
        if row["candidate_occurrence_ids"]:
            for occ_id in row["candidate_occurrence_ids"].split("|"):
                for receipt in bundle.receipts:
                    proof = receipt.get("proves") or {}
                    if (
                        proof.get("occ_id") == occ_id
                        and receipt["receipt_id"] not in evidence
                    ):
                        evidence.append(receipt["receipt_id"])
        register.append(
            {
                "dataset_id": row["dataset_id"],
                "period": row["period"],
                "region_id": row["region_id"],
                "region_name": row["region_name"],
                "series_id": row["series_id"],
                "series_name": row["series_name"],
                "displayed_value": row["displayed_text"] or row["displayed_value"],
                "value_kind": row["value_kind"],
                "effective_source_kind": row["effective_source_kind"],
                "effective_source_ref": row["effective_source_ref"],
                "approved_source_id": row["approved_source_id"],
                "source_dataset_id": row["source_dataset_id"],
                "occurrence_ids": row["occurrence_ids"]
                or row["candidate_occurrence_ids"],
                "original_doc_ids": row["original_doc_ids"],
                "null_reason": row["null_reason"],
                "convention_id": row["convention_id"],
                "attribution_status": row["attribution_status"],
                "scheme_id": row["scheme_id"],
                "evidence_receipt_ids": "|".join(sorted(set(evidence))),
                "competing_sources": row["competing_sources"],
                "warnings": row["warnings"],
            }
        )
    return register


def build_document_counts(
    bundle: CaseBundle, results: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for handover in bundle.handover_cases:
        hc_id = handover["handover_id"]
        result = results[hc_id]
        bases: list[tuple[str, str, dict[str, Any]]] = []
        if result["consistent_count"] == 1:
            winner = result["consistent_schemes"][0]
            bases.append((winner["scheme_id"], "UNIQUE_CONSISTENT", winner))
        elif result["consistent_count"] > 1:
            for scheme in result["consistent_schemes"]:
                bases.append((scheme["scheme_id"], "MULTIPLE_CONSISTENT", scheme))
        for scheme in result["schemes"]:
            if not scheme["consistent"] and scheme["count_ok"]:
                bases.append(
                    (scheme["scheme_id"], "COUNT_FEASIBLE_BUT_EVIDENCE_FAILED", scheme)
                )
        seen = set()
        for scheme_id, status, scheme in bases:
            for region, detail in scheme["count_details"].items():
                dedup_key = (hc_id, scheme_id, region)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                rows.append(
                    {
                        "handover_id": hc_id,
                        "basis_scheme_id": scheme_id,
                        "basis_status": status,
                        "region": region,
                        "region_name": bundle.region_names.get(region, region),
                        "signed_out_count": detail["signed_out"],
                        "assigned_count": detail["assigned"],
                        "reconciled": detail["signed_out"] == detail["assigned"],
                    }
                )
    return rows


def build_original_documents(
    bundle: CaseBundle, results: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    hc_by_occ = {
        occ_id: hc
        for hc in bundle.handover_cases
        for occ_id in hc["unattributed_occ_ids"]
    }
    winner_region: dict[str, str] = {}
    ambiguous_occs: set[str] = set()
    conflict_occs: set[str] = set()
    for hc in bundle.handover_cases:
        result = results[hc["handover_id"]]
        if result["consistent_count"] == 1:
            winner = result["consistent_schemes"][0]
            winner_region.update(winner["assignment"])
        elif result["consistent_count"] > 1:
            ambiguous_occs.update(result["occurrence_ids"])
        else:
            conflict_occs.update(result["occurrence_ids"])

    rows: list[dict[str, Any]] = []
    for occ in bundle.occurrences:
        hc = hc_by_occ.get(occ["occ_id"])
        known_region = occ.get("region") or ""
        if occ["occ_id"] in conflict_occs:
            resolved_region, resolution = "", "INFEASIBLE_CONFLICT"
        elif occ["occ_id"] in ambiguous_occs:
            resolved_region, resolution = "AMBIGUOUS", "MULTIPLE_CONSISTENT_SCHEMES"
        elif occ["occ_id"] in winner_region:
            resolved_region = winner_region[occ["occ_id"]]
            resolution = "HANDOVER_UNIQUE_WINNER"
        else:
            resolved_region = known_region
            resolution = "KNOWN_REGION"
        rows.append(
            {
                "doc_id": occ.get("doc_id", ""),
                "occurrence_id": occ["occ_id"],
                "dataset_id": occ["dataset_id"],
                "period": occ["period"],
                "series": occ["series"],
                "value": "" if occ.get("value") is None else occ.get("value"),
                "null_reason": occ.get("null_reason") or "",
                "handover_id": hc["handover_id"] if hc else "",
                "known_region": known_region,
                "resolved_region": resolved_region,
                "region_resolution": resolution,
                "convention_id": occ.get("convention_id", ""),
            }
        )
    rows.sort(key=lambda row: (row["period"], row["dataset_id"], row["doc_id"]))
    return rows


def audit_receipts(  # noqa: C901 - per-receipt proof and limit classification
    bundle: CaseBundle,
    table_rows: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Evaluate every receipt against the current basis plus solver outcomes."""
    cell_index: dict[tuple[str, str, str, str], CellResolution] = {}
    for row in table_rows:
        if row["value_kind"] == "CONFLICT" and not row["region_id"]:
            continue
        cell_index[
            (row["dataset_id"], row["period"], row["region_id"], row["series_id"])
        ] = _row_as_cell(row)

    limit_status_by_receipt: dict[str, dict[str, Any]] = {}
    for hc in bundle.handover_cases:
        result = results[hc["handover_id"]]
        basis_schemes = result["consistent_schemes"] or result["schemes"]
        for scheme in basis_schemes:
            for evaluation in scheme["limit_evaluations"]:
                limit_status_by_receipt[evaluation["receipt_id"]] = evaluation

    rows: list[dict[str, Any]] = []
    for receipt in bundle.receipts:
        claim = receipt.get("proves")
        claim_text = ""
        if claim:
            claim_text = f"{claim.get('kind')}:" + (
                claim.get("occ_id")
                or claim.get("group_id")
                or claim.get("rule_id")
                or ""
            )
        limit = receipt.get("default_limit")
        limit_text = ""
        status = "OK"
        conflict_class = ""
        reasons: list[str] = []
        detail = receipt.get("note", "")

        if limit:
            limit_text = f"{limit.get('scope_type')}:{limit.get('scope_id', '')} {limit.get('op')}{limit.get('count')}"
            evaluation = limit_status_by_receipt.get(receipt["receipt_id"])
            if evaluation is None and limit.get("scope_type") == "period":
                cells = [
                    _row_as_cell(row)
                    for row in table_rows
                    if row["dataset_id"] == receipt["dataset_id"]
                    and row["period"] == receipt["period"]
                    and row["section"] == "MONTHLY_GRID"
                ]
                from .provenance import count_default_usage

                used = count_default_usage(cells, set(limit.get("source_kinds") or []))
                op, target = limit.get("op", "<="), int(limit.get("count", 0))
                ok = (
                    used <= target
                    if op == "<="
                    else used == target
                    if op == "="
                    else used >= target
                )
                evaluation = {
                    "ok": ok,
                    "actual_default_cells": used,
                    "detail": f"month default usage {used} {op} {target}",
                }
            if evaluation and not evaluation["ok"]:
                status = "CONFLICT"
                conflict_class = "DEFAULT_COUNT_BOUND_VIOLATED"
                reasons.append("DEFAULT_LIMIT_FAILED")
            if evaluation:
                detail = f"{detail} | {evaluation.get('detail', '')}"
        elif receipt.get("signed_region") and receipt.get("series"):
            key = (
                receipt["dataset_id"],
                receipt["period"],
                receipt["signed_region"],
                receipt["series"],
            )
            cell = cell_index.get(key)
            convention = bundle.convention(_convention_for_receipt(bundle, receipt))
            evaluation = evaluate_receipt_on_cell(receipt, cell, convention)
            if not evaluation["ok"]:
                status = "CONFLICT"
                reasons.extend(evaluation["reasons"])
                conflict_class = _classify_receipt_conflict(
                    bundle, receipt, cell, evaluation
                )
                detail = (
                    " | ".join(check["detail"] for check in evaluation["checks"])
                    + " | "
                    + detail
                )

        rows.append(
            {
                "receipt_id": receipt["receipt_id"],
                "issued_at": receipt.get("issued_at", ""),
                "period": receipt.get("period", ""),
                "dataset_id": receipt.get("dataset_id", ""),
                "signed_region": receipt.get("signed_region") or "",
                "series": receipt.get("series") or "",
                "receipt_value": ""
                if receipt.get("value") is None
                else receipt.get("value"),
                "claimed_proof": claim_text,
                "default_limit": limit_text,
                "status": status,
                "conflict_class": conflict_class,
                "reasons": ";".join(reasons),
                "detail": detail,
            }
        )
    return rows


def _convention_for_receipt(bundle: CaseBundle, receipt: dict[str, Any]) -> str:
    period = receipt.get("period", "")
    for convention_id, convention in bundle.conventions.items():
        if period in convention.get("name", ""):
            return convention_id
    return f"CONV-{period}"


def _classify_receipt_conflict(
    bundle: CaseBundle,
    receipt: dict[str, Any],
    cell: CellResolution | None,
    evaluation: dict[str, Any],
) -> str:
    proof = receipt.get("proves") or {}
    if proof.get("kind") == APPROVED_GROUP and receipt.get("value") is not None:
        for group in bundle.groups:
            if (
                group["group_id"] == proof.get("group_id")
                and group["dataset_id"] != receipt["dataset_id"]
            ):
                if (
                    abs(float(group["rule"].get("value", -1)) - float(receipt["value"]))
                    < 1e-9
                ):
                    return "CROSS_DATASET_SAME_NAME_GROUP"
    if (
        proof.get("kind") == SITE_DEFAULT
        and cell is not None
        and cell.source_kind == OBSERVATION
    ):
        return "SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION"
    if cell is None or cell.value_kind == "CONFLICT":
        return "ATTRIBUTION_INFEASIBLE_OR_DUPLICATE"
    return "RECEIPT_VALUE_OR_SOURCE_MISMATCH"


def _row_as_cell(row: dict[str, Any]) -> CellResolution:
    value = (
        None if row["displayed_value"] in {"", "NA"} else float(row["displayed_value"])
    )
    return CellResolution(
        dataset_id=row["dataset_id"],
        period=row["period"],
        region=row["region_id"],
        series=row["series_id"],
        value=value,
        displayed_text=row["displayed_text"],
        value_kind=row["value_kind"],
        source_kind=row["effective_source_kind"],
        source_ref=row["effective_source_ref"],
        approved_source_id=row["approved_source_id"],
        source_dataset_id=row["source_dataset_id"],
        occurrence_ids=[item for item in row["occurrence_ids"].split("|") if item],
        doc_ids=[item for item in row["original_doc_ids"].split("|") if item],
        null_reason=row["null_reason"] or None,
        convention_id=row["convention_id"],
        warnings=[item for item in row["warnings"].split(";") if item],
    )
