"""Exhaustive region-attribution constraint solving.

For each handover case the solver enumerates every assignment of the
region-missing occurrences to their candidate regions, keeps assignments that
reconcile the signed-out original-document counts, then evaluates every old
receipt (displayed value, source proof, default-usage bounds). All jointly
consistent schemes are returned so that residual ambiguity can be queried
separately instead of silently picking one.
"""

from __future__ import annotations

from collections import Counter
from itertools import product
from typing import Any

from .bundle import CaseBundle
from .provenance import (
    APPROVED_GROUP,
    OBSERVATION,
    SITE_DEFAULT,
    CellResolution,
    resolve_cell,
    values_equal,
)


def _convention_for(bundle: CaseBundle, handover: dict[str, Any]) -> dict[str, Any]:
    return bundle.convention(handover.get("convention_id"))


def evaluate_receipt_on_cell(
    receipt: dict[str, Any], cell: CellResolution | None, convention: dict[str, Any]
) -> dict[str, Any]:
    """Check one receipt against a resolved cell."""
    checks: list[dict[str, str]] = []
    if cell is None:
        return {"ok": False, "reasons": ["TARGET_CELL_MISSING"], "checks": checks}

    expected_value = receipt.get("value")
    if receipt.get("null_registered") or expected_value is None:
        value_ok = cell.value_kind == "EXPLICIT_NULL" and cell.value is None
        checks.append(
            {
                "check": "registered_null",
                "ok": str(value_ok),
                "detail": f"cell={cell.value_kind}:{cell.null_reason or ''}",
            }
        )
    else:
        value_ok = values_equal(expected_value, cell.value, convention)
        checks.append(
            {
                "check": "displayed_value",
                "ok": str(value_ok),
                "detail": f"receipt={expected_value} cell={cell.displayed_text}",
            }
        )

    proof = receipt.get("proves")
    proof_ok = True
    if proof:
        kind = proof.get("kind")
        if kind == OBSERVATION:
            occ_id = proof["occ_id"]
            proof_ok = cell.source_kind == OBSERVATION and cell.source_ref == occ_id
            checks.append(
                {
                    "check": "source_proof_observation",
                    "ok": str(proof_ok),
                    "detail": f"expected OBSERVATION:{occ_id} actual {cell.source_kind}:{cell.source_ref}",
                }
            )
        elif kind == APPROVED_GROUP:
            group_id = proof["group_id"]
            proof_dataset = proof.get("dataset_id") or receipt.get("dataset_id")
            ref_ok = cell.source_kind == APPROVED_GROUP and cell.source_ref.endswith(
                f":{group_id}"
            )
            dataset_ok = cell.source_dataset_id == proof_dataset
            proof_ok = ref_ok and dataset_ok
            checks.append(
                {
                    "check": "source_proof_group",
                    "ok": str(proof_ok),
                    "detail": f"expected GROUP:{proof_dataset}:{group_id} actual {cell.source_kind}:{cell.source_ref} dataset={cell.source_dataset_id}",
                }
            )
        elif kind == SITE_DEFAULT:
            rule_id = proof["rule_id"]
            proof_ok = cell.source_kind == SITE_DEFAULT and cell.source_ref == rule_id
            checks.append(
                {
                    "check": "source_proof_default",
                    "ok": str(proof_ok),
                    "detail": f"expected SITE_DEFAULT:{rule_id} actual {cell.source_kind}:{cell.source_ref}",
                }
            )

    reasons = [check["check"] for check in checks if check["ok"] != "True"]
    return {"ok": value_ok and proof_ok, "reasons": reasons, "checks": checks}


def _evaluate_limit(
    limit: dict[str, Any], touched_cells: list[CellResolution]
) -> dict[str, Any]:
    kinds = set(limit.get("source_kinds") or [SITE_DEFAULT, APPROVED_GROUP])
    used = sum(1 for cell in touched_cells if cell.source_kind in kinds)
    op = limit.get("op", "<=")
    target = int(limit.get("count", 0))
    if op == "<=":
        ok = used <= target
    elif op == ">=":
        ok = used >= target
    elif op == "=":
        ok = used == target
    elif op == "<":
        ok = used < target
    elif op == ">":
        ok = used > target
    else:
        ok = False
    return {
        "limit": limit,
        "actual_default_cells": used,
        "ok": ok,
        "detail": f"default_usage={used} {op} {target} kinds={sorted(kinds)}",
    }


def _scheme_cells(
    bundle: CaseBundle, handover: dict[str, Any], assignment: dict[str, str]
) -> dict[tuple[str, str, str, str], CellResolution]:
    convention_id = handover.get("convention_id")
    cells: dict[tuple[str, str, str, str], CellResolution] = {}
    for occ_id in handover["unattributed_occ_ids"]:
        occ = bundle.occ_by_id[occ_id]
        region = assignment[occ_id]
        key = (handover["dataset_id"], handover["period"], region, occ["series"])
        if key not in cells:
            cells[key] = resolve_cell(
                bundle,
                handover["dataset_id"],
                handover["period"],
                region,
                occ["series"],
                assignments=assignment,
                convention_id=convention_id,
            )
    return cells


def solve_handover(bundle: CaseBundle, handover: dict[str, Any]) -> dict[str, Any]:
    """Enumerate and evaluate all attribution schemes for one handover case."""
    hc_id = handover["handover_id"]
    occ_ids = list(handover["unattributed_occ_ids"])
    candidates = handover["candidates"]
    counts = handover.get("region_doc_counts", {})
    convention = _convention_for(bundle, handover)

    receipt_rows = [
        rcpt for rcpt in bundle.receipts if rcpt.get("period") == handover["period"]
    ]
    schemes: list[dict[str, Any]] = []

    candidate_lists = [candidates[occ_id] for occ_id in occ_ids]
    for combo in product(*candidate_lists):
        assignment = dict(zip(occ_ids, combo))
        loads = Counter(assignment.values())
        all_regions = set(counts) | set(loads)
        count_details = {
            region: {
                "signed_out": int(counts.get(region, 0)),
                "assigned": int(loads.get(region, 0)),
            }
            for region in sorted(all_regions)
        }
        count_ok = all(
            loads.get(region, 0) == int(counts.get(region, 0)) for region in all_regions
        )

        cells = _scheme_cells(bundle, handover, assignment)
        receipt_evals: list[dict[str, Any]] = []
        for receipt in receipt_rows:
            if receipt.get("default_limit"):
                continue
            target_key = (
                receipt["dataset_id"],
                receipt["period"],
                receipt.get("signed_region"),
                receipt.get("series"),
            )
            cell = cells.get(target_key) if receipt.get("signed_region") else None
            evaluation = evaluate_receipt_on_cell(receipt, cell, convention)
            receipt_evals.append({"receipt_id": receipt["receipt_id"], **evaluation})

        limit_evals: list[dict[str, Any]] = []
        for receipt in receipt_rows:
            limit = receipt.get("default_limit")
            if not limit:
                continue
            scope_id = limit.get("scope_id")
            if limit.get("scope_type") == "handover" and scope_id != hc_id:
                continue
            touched = list(cells.values())
            limit_evals.append(
                {"receipt_id": receipt["receipt_id"], **_evaluate_limit(limit, touched)}
            )

        receipts_ok = all(item["ok"] for item in receipt_evals)
        limits_ok = all(item["ok"] for item in limit_evals)
        consistent = count_ok and receipts_ok and limits_ok

        cell_signature = {
            "|".join(key): {
                "value": cell.value,
                "displayed_text": cell.displayed_text,
                "value_kind": cell.value_kind,
                "source_kind": cell.source_kind,
                "source_ref": cell.source_ref,
                "occurrence_ids": cell.occurrence_ids,
                "warnings": cell.warnings,
            }
            for key, cell in sorted(cells.items())
        }

        schemes.append(
            {
                "scheme_key": "|".join(f"{occ}={assignment[occ]}" for occ in occ_ids),
                "assignment": assignment,
                "region_loads": dict(sorted(loads.items())),
                "count_details": count_details,
                "count_ok": count_ok,
                "receipt_evaluations": receipt_evals,
                "limit_evaluations": limit_evals,
                "receipts_ok": receipts_ok,
                "limits_ok": limits_ok,
                "consistent": consistent,
                "violations": _violations(count_ok, receipt_evals, limit_evals),
                "cell_signature": cell_signature,
            }
        )

    count_schemes = [scheme for scheme in schemes if scheme["count_ok"]]
    count_schemes.sort(key=lambda scheme: scheme["scheme_key"])
    for index, scheme in enumerate(count_schemes, start=1):
        scheme["scheme_id"] = f"{hc_id}-S{index}"
    id_by_key = {scheme["scheme_key"]: scheme["scheme_id"] for scheme in count_schemes}
    for scheme in schemes:
        scheme["scheme_id"] = id_by_key.get(scheme["scheme_key"], "COUNT_INFEASIBLE")

    consistent_schemes = [scheme for scheme in count_schemes if scheme["consistent"]]
    for scheme in consistent_schemes:
        scheme["consistent"] = True

    return {
        "handover_id": hc_id,
        "title": handover.get("title", ""),
        "period": handover["period"],
        "dataset_id": handover["dataset_id"],
        "convention_id": handover.get("convention_id"),
        "occurrence_ids": occ_ids,
        "candidates": candidates,
        "region_doc_counts": counts,
        "legacy_pinned_assignment": handover.get("legacy_pinned_assignment", {}),
        "all_combos": len(schemes),
        "count_feasible_count": len(count_schemes),
        "consistent_count": len(consistent_schemes),
        "consistent_schemes": consistent_schemes,
        "unique_winner_id": consistent_schemes[0]["scheme_id"]
        if len(consistent_schemes) == 1
        else None,
        "infeasible": len(consistent_schemes) == 0,
        "schemes": count_schemes,
        "all_schemes_including_count_failures": schemes,
    }


def _violations(
    count_ok: bool,
    receipt_evals: list[dict[str, Any]],
    limit_evals: list[dict[str, Any]],
) -> list[str]:
    violations: list[str] = []
    if not count_ok:
        violations.append("DOCUMENT_COUNT_MISMATCH")
    for evaluation in receipt_evals:
        if not evaluation["ok"]:
            violations.append(f"RECEIPT_FAILED:{evaluation['receipt_id']}")
    for evaluation in limit_evals:
        if not evaluation["ok"]:
            violations.append(f"DEFAULT_LIMIT_FAILED:{evaluation['receipt_id']}")
    return violations


def scheme_by_assignment(
    result: dict[str, Any], assignment: dict[str, str]
) -> dict[str, Any] | None:
    target = "|".join(f"{occ}={assignment[occ]}" for occ in result["occurrence_ids"])
    for scheme in result["schemes"]:
        if scheme["scheme_key"] == target:
            return scheme
    return None


def diff_schemes(
    bundle: CaseBundle,
    result: dict[str, Any],
    scheme_a: dict[str, Any],
    scheme_b: dict[str, Any],
) -> dict[str, Any]:
    """Return the actual differences between two attribution schemes."""
    hc = next(
        item
        for item in bundle.handover_cases
        if item["handover_id"] == result["handover_id"]
    )
    assignment_a = scheme_a["assignment"]
    assignment_b = scheme_b["assignment"]

    assignment_diffs: list[dict[str, Any]] = []
    for occ_id in result["occurrence_ids"]:
        region_a = assignment_a[occ_id]
        region_b = assignment_b[occ_id]
        if region_a != region_b:
            occ = bundle.occ_by_id[occ_id]
            assignment_diffs.append(
                {
                    "occurrence_id": occ_id,
                    "original_doc_id": occ.get("doc_id", ""),
                    "series": occ["series"],
                    "value": "" if occ.get("value") is None else occ.get("value"),
                    "region_a": region_a,
                    "region_b": region_b,
                    "region_name_a": bundle.region_names.get(region_a, region_a),
                    "region_name_b": bundle.region_names.get(region_b, region_b),
                }
            )

    cells_a = _scheme_cells(bundle, hc, assignment_a)
    cells_b = _scheme_cells(bundle, hc, assignment_b)
    keys = sorted(set(cells_a) | set(cells_b))
    cell_diffs: list[dict[str, Any]] = []
    for key in keys:
        cell_a = cells_a.get(key)
        cell_b = cells_b.get(key)
        signature_a = _cell_signature(cell_a)
        signature_b = _cell_signature(cell_b)
        if signature_a != signature_b:
            cell_diffs.append(
                {
                    "dataset_id": key[0],
                    "period": key[1],
                    "region": key[2],
                    "region_name": bundle.region_names.get(key[2], key[2]),
                    "series": key[3],
                    "scheme_a": scheme_a["scheme_id"],
                    "a_value": signature_a["displayed_text"],
                    "a_value_kind": signature_a["value_kind"],
                    "a_source": f"{signature_a['source_kind']}:{signature_a['source_ref']}",
                    "b_value": signature_b["displayed_text"],
                    "b_value_kind": signature_b["value_kind"],
                    "b_source": f"{signature_b['source_kind']}:{signature_b['source_ref']}",
                    "value_changed": signature_a["displayed_text"]
                    != signature_b["displayed_text"],
                    "source_changed": (
                        signature_a["source_kind"],
                        signature_a["source_ref"],
                    )
                    != (signature_b["source_kind"], signature_b["source_ref"]),
                }
            )

    values_identical_grid = all(not row["value_changed"] for row in cell_diffs)
    return {
        "handover_id": result["handover_id"],
        "scheme_a": scheme_a["scheme_id"],
        "scheme_b": scheme_b["scheme_id"],
        "assignment_diffs": assignment_diffs,
        "cell_diffs": cell_diffs,
        "displayed_value_grid_identical": values_identical_grid and bool(cell_diffs),
        "assignment_diff_count": len(assignment_diffs),
        "cell_diff_count": len(cell_diffs),
    }


def _cell_signature(cell: CellResolution | None) -> dict[str, Any]:
    if cell is None:
        return {
            "displayed_text": "",
            "value_kind": "MISSING",
            "source_kind": "MISSING",
            "source_ref": "",
        }
    return {
        "displayed_text": cell.displayed_text,
        "value_kind": cell.value_kind,
        "source_kind": cell.source_kind,
        "source_ref": cell.source_ref,
    }
