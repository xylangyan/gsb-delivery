"""Build and verify CQL2-JSON filters against archived Queryables.

The engine turns the work order's signed segment combinations into a real
ItemSearch-ready CQL2-JSON document. It starts from a guaranteed-correct
OR-of-ANDs baseline, then tries to shorten it by merging same-field equalities
into ``in`` lists. Every merge is re-verified against the schema-legal record
universe: a merge is kept only if it matches exactly the signed records and
admits none of the isolated cross combinations.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any

from .schema import QueryablesModel, record_is_legal, value_satisfies


# --------------------------------------------------------------------------- #
# CQL2-JSON expression constructors
# --------------------------------------------------------------------------- #
def prop(name: str) -> dict[str, Any]:
    return {"property": name}


def eq(name: str, value: Any) -> dict[str, Any]:
    return {"op": "eq", "args": [prop(name), value]}


def in_list(name: str, values: list[Any]) -> dict[str, Any]:
    return {"op": "in", "args": [prop(name), list(values)]}


def gte(name: str, value: Any) -> dict[str, Any]:
    return {"op": "gte", "args": [prop(name), value]}


def lte(name: str, value: Any) -> dict[str, Any]:
    return {"op": "lte", "args": [prop(name), value]}


def between(name: str, low: Any, high: Any) -> dict[str, Any]:
    return {"op": "between", "args": [prop(name), low, high]}


def and_(*args: dict[str, Any]) -> dict[str, Any]:
    if len(args) == 1:
        return args[0]
    return {"op": "and", "args": list(args)}


def or_(*args: dict[str, Any]) -> dict[str, Any]:
    if len(args) == 1:
        return args[0]
    return {"op": "or", "args": list(args)}


# --------------------------------------------------------------------------- #
# Record-level evaluation of the subset of CQL2 we emit
# --------------------------------------------------------------------------- #
def evaluate(node: dict[str, Any], record: dict[str, Any]) -> bool:
    op = node["op"]
    if op == "and":
        return all(evaluate(child, record) for child in node["args"])
    if op == "or":
        return any(evaluate(child, record) for child in node["args"])

    name = node["args"][0]["property"]
    if name not in record:
        # A missing property never satisfies a value predicate. Null and
        # absence are deliberately not collapsed into one condition.
        return False
    actual = record[name]

    if op == "eq":
        return actual == node["args"][1]
    if op == "in":
        return actual in node["args"][1]
    if actual is None:
        # An explicit null never satisfies an ordering predicate; it remains
        # distinct from a missing property (handled above), not collapsed.
        return False
    if op == "gte":
        return actual >= node["args"][1]
    if op == "lte":
        return actual <= node["args"][1]
    if op == "between":
        return node["args"][1] <= actual <= node["args"][2]
    raise ValueError(f"Unsupported CQL2 op for verification: {op}")


def count_predicates(node: dict[str, Any]) -> int:
    """Number of leaf comparison predicates (size metric)."""
    if node["op"] in ("and", "or"):
        return sum(count_predicates(child) for child in node["args"])
    return 1


# --------------------------------------------------------------------------- #
# Legality of a single predicate against the declared Queryables
# --------------------------------------------------------------------------- #
class IllegalFilter(ValueError):
    pass


def _assert_predicate_legal(
    model: QueryablesModel, node: dict[str, Any], approved: set[str]
) -> None:
    if node["op"] in ("and", "or"):
        for child in node["args"]:
            _assert_predicate_legal(model, child, approved)
        return

    name = node["args"][0]["property"]
    if name not in model.fields:
        if model.additional_properties:
            raise IllegalFilter(
                f"{model.collection_id}: field '{name}' is not a declared "
                "queryable; open additionalProperties does not promote an "
                "undeclared field into a documented queryable"
            )
        raise IllegalFilter(
            f"{model.collection_id}: field '{name}' is not declared and the "
            "schema is closed (additionalProperties=false)"
        )
    if name not in approved:
        raise IllegalFilter(
            f"{model.collection_id}: field '{name}' is not on the approved list"
        )

    op = node["op"]
    if op == "in":
        candidate_values = node["args"][1]
    elif op == "between":
        candidate_values = [node["args"][1], node["args"][2]]
    else:
        candidate_values = node["args"][1:]

    field = model.fields[name]
    for value in candidate_values:
        if value is None and not field.nullable:
            raise IllegalFilter(
                f"{model.collection_id}: null is not allowed for '{name}'"
            )
        if value is not None and not value_satisfies(
            model.raw["properties"][name], value, model.raw
        ):
            raise IllegalFilter(
                f"{model.collection_id}: value {value!r} is outside the "
                f"declared domain of '{name}'"
            )


# --------------------------------------------------------------------------- #
# Record universe and verified construction
# --------------------------------------------------------------------------- #
def _full_universe(
    model: QueryablesModel, field_names: tuple[str, ...]
) -> list[dict[str, Any]]:
    domains: list[tuple[Any, ...]] = []
    for name in field_names:
        field = model.fields[name]
        if not field.enum:
            raise IllegalFilter(
                f"{model.collection_id}: field '{name}' has no finite enum; "
                "branch merging is only defined over finite tables"
            )
        domains.append(field.enum)
    keys = list(field_names)
    return [dict(zip(keys, combo)) for combo in itertools.product(*domains)]


def matched_records(
    model: QueryablesModel, flt: dict[str, Any], field_names: tuple[str, ...]
) -> set[tuple[tuple[str, Any], ...]]:
    """Records a filter matches over the *full* cartesian value universe.

    Deliberately independent of schema legality: an incoming item can still
    carry a pairing the Queryables forbid, so the CQL2 must itself keep the
    isolated cross combinations out rather than relying on the schema.
    """
    universe = _full_universe(model, field_names)
    return {
        tuple(sorted(record.items()))
        for record in universe
        if evaluate(flt, record)
    }


def _record_key(record: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    return tuple(sorted(record.items()))


@dataclass(frozen=True)
class GroupBuildResult:
    group_id: str
    collection_ids: tuple[str, ...]
    filter: dict[str, Any]
    field_names: tuple[str, ...]
    leaf_count: int
    merges_applied: tuple[str, ...]
    merges_rejected: tuple[str, ...]
    per_collection: dict[str, dict[str, Any]]


def _baseline_or_of_ands(records: list[dict[str, Any]]) -> dict[str, Any]:
    unique = sorted({tuple(sorted(r.items())) for r in records})
    deduped = [dict(items) for items in unique]
    return or_(*[and_(*[eq(k, v) for k, v in r.items()]) for r in deduped])


def _clustered_merge(
    records: list[dict[str, Any]], controller: str, dependent: str
) -> dict[str, Any]:
    """Group by the dependent value; merge controller values into ``in``."""
    groups: dict[Any, list[Any]] = {}
    for record in records:
        groups.setdefault(record[dependent], []).append(record[controller])
    branches = []
    for dependent_value, controller_values in groups.items():
        controller_values = sorted(set(controller_values), key=repr)
        guard = (
            eq(controller, controller_values[0])
            if len(controller_values) == 1
            else in_list(controller, controller_values)
        )
        branches.append(and_(guard, eq(dependent, dependent_value)))
    return or_(*branches)


def _legal_keys(
    model: QueryablesModel, field_names: tuple[str, ...]
) -> set[tuple[tuple[str, Any], ...]]:
    return {
        tuple(sorted(record.items()))
        for record in _full_universe(model, field_names)
        if record_is_legal(model, record)
    }


def build_group_filter(
    group_id: str,
    models: dict[str, QueryablesModel],
    signed_by: dict[str, list[dict[str, Any]]],
    isolated_by: dict[str, list[dict[str, Any]]],
    approved_by: dict[str, list[str]],
    branch_fields: tuple[str, str],
) -> GroupBuildResult:
    """Build one shared filter legal and correct for every member collection.

    Guarantees checked against each member's full cartesian value universe:
      * every signed segment is matched (reachable);
      * no isolated cross combination is matched;
      * nothing schema-illegal under that member is matched.
    The shortest verified candidate wins; every rejected merge is recorded.
    """
    controller, dependent = branch_fields
    field_names = tuple(next(iter(signed_by.values()))[0].keys())

    signed_keys: dict[str, set[tuple[tuple[str, Any], ...]]] = {}
    isolated_keys: dict[str, set[tuple[tuple[str, Any], ...]]] = {}
    union_signed: list[dict[str, Any]] = []
    seen: set[tuple[tuple[str, Any], ...]] = set()

    for collection_id, model in models.items():
        signed = signed_by[collection_id]
        isolated = isolated_by[collection_id]
        for record in signed:
            if tuple(record.keys()) != field_names:
                raise IllegalFilter(
                    f"{collection_id}: inconsistent fields across segments"
                )
            if not record_is_legal(model, record):
                raise IllegalFilter(
                    f"{collection_id}: signed segment {record} is not schema-legal"
                )
            key = _record_key(record)
            if key not in seen:
                seen.add(key)
                union_signed.append(record)
        for record in isolated:
            if record_is_legal(model, record):
                raise IllegalFilter(
                    f"{collection_id}: isolated combo {record} is schema-legal"
                )
        signed_keys[collection_id] = {_record_key(r) for r in signed}
        isolated_keys[collection_id] = {_record_key(r) for r in isolated}

    candidates = [
        (_baseline_or_of_ands(union_signed), ("baseline-or-of-ands",)),
        (
            and_(
                *[
                    in_list(
                        name,
                        sorted({r[name] for r in union_signed}, key=repr),
                    )
                    for name in field_names
                ]
            ),
            ("flat in-merge",),
        ),
        (
            _clustered_merge(union_signed, controller, dependent),
            (f"cluster-by-{dependent}",),
        ),
    ]

    rejected: list[str] = []
    best: GroupBuildResult | None = None
    best_label: tuple[str, ...] = ()

    for flt, label in candidates:
        for collection_id, model in models.items():
            _assert_predicate_legal(model, flt, set(approved_by[collection_id]))

        per_collection: dict[str, dict[str, Any]] = {}
        ok = True
        for collection_id, model in models.items():
            matched = matched_records(model, flt, field_names)
            legal = _legal_keys(model, field_names)
            reachable = signed_keys[collection_id].issubset(matched)
            excludes_isolated = not (
                matched & isolated_keys[collection_id]
            )
            legal_only = matched.issubset(legal)
            per_collection[collection_id] = {
                "signed_reachable": reachable,
                "isolated_excluded": excludes_isolated,
                "matches_only_schema_legal": legal_only,
                "matched_keys": sorted(matched),
            }
            if not (reachable and excludes_isolated and legal_only):
                ok = False

        if not ok:
            rejected.append(label[0])
            continue

        leaves = count_predicates(flt)
        if best is None or leaves < best.leaf_count:
            best = GroupBuildResult(
                group_id=group_id,
                collection_ids=tuple(models),
                filter=flt,
                field_names=field_names,
                leaf_count=leaves,
                merges_applied=label,
                merges_rejected=(),
                per_collection=per_collection,
            )
            best_label = label

    if best is None:
        raise IllegalFilter(f"{group_id}: no verified shared filter exists")

    object.__setattr__(best, "merges_rejected", tuple(rejected))
    if best_label == ("baseline-or-of-ands",):
        object.__setattr__(best, "merges_applied", ())
    return best


def predicate_is_satisfiable(
    model: QueryablesModel, predicate: dict[str, Any]
) -> bool:
    """Whether a predicate can match *some* value inside the declared domain.

    Used to prove independent narrowing predicates do not make a signed branch
    combination unreachable. Narrowing fields are mutually independent, so their
    conjunction is satisfiable exactly when each predicate is satisfiable.
    """
    name = predicate["args"][0]["property"]
    field = model.fields[name]
    op = predicate["op"]
    low, high = field.minimum, field.maximum

    if op == "eq" or op == "in":
        values = (
            predicate["args"][1]
            if op == "in"
            else [predicate["args"][1]]
        )
        return any(
            value_satisfies(model.raw["properties"][name], value, model.raw)
            for value in values
        )
    if op == "gte":
        return high is None or predicate["args"][1] <= high
    if op == "lte":
        return low is None or predicate["args"][1] >= low
    if op == "between":
        lo, hi = predicate["args"][1], predicate["args"][2]
        if lo > hi:
            return False
        return (high is None or lo <= high) and (low is None or hi >= low)
    raise IllegalFilter(f"unsupported op {op}")


def add_independent_narrowing(
    models: dict[str, QueryablesModel],
    field_names: tuple[str, ...],
    narrowing: list[dict[str, Any]],
    approved_by: dict[str, list[str]],
    base_filter: dict[str, Any],
) -> dict[str, Any]:
    """AND independent (non-branch) range/boolean predicates onto a filter.

    Each narrowing predicate must be declared and approved on every member that
    exposes it, its values must lie inside the declared interval, and it must
    remain satisfiable so no signed branch combination becomes unreachable.
    """
    for collection_id, model in models.items():
        approved = set(approved_by[collection_id])
        for predicate in narrowing:
            name = predicate["args"][0]["property"]
            if name in field_names:
                raise IllegalFilter("narrowing field overlaps a branch field")
            _assert_predicate_legal(model, predicate, approved)
            if not predicate_is_satisfiable(model, predicate):
                raise IllegalFilter(
                    f"{collection_id}: narrowing {predicate} is unsatisfiable "
                    "within the declared domain"
                )
    return and_(base_filter, *narrowing)

