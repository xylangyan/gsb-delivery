"""Cross-collection CQL2 publication pipeline.

Collections that share the same filtered field set are grouped. Each group gets
one shared CQL2-JSON filter verified against *every* member Queryables, and one
real ItemSearch request whose ``collections`` parameter does the scoping. A
single CQL2 document cannot mix unrelated field universes, so distinct field
sets become distinct groups rather than illegal cross-property predicates.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pystac_client.item_search import ItemSearch

from . import cql
from .schema import Branch, QueryablesModel, build_model, record_is_legal

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "cql2-combinations"
QUERYABLES_DIR = DATA_DIR / "queryables"
WORK_ORDER_PATH = DATA_DIR / "work_order.json"

# group_id -> (member collections, controller field, dependent field)
GROUPS: dict[str, dict[str, Any]] = {
    "resolution-asset": {
        "collections": ["provider-a", "provider-b"],
        "branch_fields": ("resolution", "asset"),
    },
    "platform-level": {
        "collections": ["provider-c"],
        "branch_fields": ("platform", "processing_level"),
    },
}


def load_work_order(path: Path = WORK_ORDER_PATH) -> dict[str, Any]:
    return json.loads(path.read_text())


def load_model(collection_id: str) -> QueryablesModel:
    raw = json.loads((QUERYABLES_DIR / f"{collection_id}.json").read_text())
    return build_model(collection_id, raw)


def _const_value(node: dict[str, Any]) -> Any:
    if "const" in node:
        return node["const"]
    if "enum" in node and len(node["enum"]) == 1:
        return node["enum"][0]
    return node


def _violated_branches(
    model: QueryablesModel, record: dict[str, Any]
) -> list[Branch]:
    violated: list[Branch] = []
    for branch in model.branches:
        if_applies = all(
            record.get(name) == _const_value(branch.if_properties[name])
            for name in branch.if_required
        )
        if not if_applies:
            continue
        then_ok = all(
            record.get(name) == _const_value(branch.then_properties[name])
            for name in branch.then_required
        )
        if not then_ok:
            violated.append(branch)
    return violated


@dataclass(frozen=True)
class FeasibilityReport:
    collection_id: str
    requested: dict[str, Any]
    feasible: bool
    violated_branches: tuple[str, ...]
    detail: str


def check_feasibility(
    model: QueryablesModel, requested: dict[str, Any]
) -> FeasibilityReport:
    """Quarantine one infeasible incoming combo while keeping the rest."""
    if record_is_legal(model, requested):
        return FeasibilityReport(
            model.collection_id, requested, True, (), "satisfiable"
        )
    descriptions = tuple(
        "if "
        + ", ".join(
            f"{name}={_const_value(node)!r}"
            for name, node in branch.if_properties.items()
        )
        + " then "
        + ", ".join(
            f"{name}={_const_value(node)!r}"
            for name, node in branch.then_properties.items()
        )
        for branch in _violated_branches(model, requested)
    )
    return FeasibilityReport(
        model.collection_id,
        requested,
        False,
        descriptions,
        "quarantined: each value is legal alone but the pairing violates a "
        "declared conditional branch; the other candidates stay publishable",
    )


def _narrowing_predicates(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for spec in specs:
        op, name = spec["op"], spec["property"]
        if op == "eq":
            out.append(cql.eq(name, spec["value"]))
        elif op == "lte":
            out.append(cql.lte(name, spec["value"]))
        elif op == "gte":
            out.append(cql.gte(name, spec["value"]))
        elif op == "between":
            low, high = spec["args"]
            out.append(cql.between(name, low, high))
        else:
            raise ValueError(f"Unsupported narrowing op {op}")
    return out


def build_pipeline(work_order: dict[str, Any]) -> dict[str, Any]:
    group_results: dict[str, dict[str, Any]] = {}

    for group_id, spec in GROUPS.items():
        member_ids = spec["collections"]
        models = {cid: load_model(cid) for cid in member_ids}
        signed_by = {
            cid: [s["properties"] for s in work_order["signed_combinations"][cid]]
            for cid in member_ids
        }
        isolated_by = {
            cid: [s["properties"] for s in work_order["isolated_combinations"][cid]]
            for cid in member_ids
        }
        approved_by = {
            cid: work_order["approved_fields"][cid] for cid in member_ids
        }

        result = cql.build_group_filter(
            group_id=group_id,
            models=models,
            signed_by=signed_by,
            isolated_by=isolated_by,
            approved_by=approved_by,
            branch_fields=tuple(spec["branch_fields"]),
        )

        final_filter = result.filter
        narrowing: list[dict[str, Any]] = []
        for cid in member_ids:
            narrowing.extend(
                _narrowing_predicates(
                    work_order.get("independent_narrowing_demo", {}).get(cid, [])
                )
            )
        if narrowing:
            final_filter = cql.add_independent_narrowing(
                models=models,
                field_names=result.field_names,
                narrowing=narrowing,
                approved_by=approved_by,
                base_filter=result.filter,
            )

        group_results[group_id] = {
            "collections": member_ids,
            "branch_filter": result.filter,
            "filter": final_filter,
            "leaf_predicates": cql.count_predicates(final_filter),
            "merges_applied": list(result.merges_applied),
            "merges_rejected": list(result.merges_rejected),
            "per_collection": result.per_collection,
            "declared_fields": {
                cid: list(models[cid].declared_field_names()) for cid in member_ids
            },
            "additional_properties_open": {
                cid: models[cid].additional_properties for cid in member_ids
            },
        }

    quarantine = [
        check_feasibility(load_model(item["collection"]), item["requested"])
        for item in work_order["infeasible_requests"]
    ]

    return {
        "search": work_order["search"],
        "groups": group_results,
        "quarantine": [q.__dict__ for q in quarantine],
    }


def build_item_searches(
    pipeline: dict[str, Any], *, stac_io: Any = None, client: Any = None
) -> dict[str, ItemSearch]:
    """One real ItemSearch per field-set group; no HTTP request is sent."""
    search = pipeline["search"]
    searches: dict[str, ItemSearch] = {}
    for group_id, group in pipeline["groups"].items():
        searches[group_id] = ItemSearch(
            url=search["endpoint"],
            method=search["method"],
            stac_io=stac_io,
            client=client,
            collections=list(group["collections"]),
            filter=group["filter"],
            filter_lang=search["filter_lang"],
        )
    return searches
