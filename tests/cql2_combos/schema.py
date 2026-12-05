"""Targeted JSON-Schema (draft-07) introspection for archived STAC Queryables.

Only the constructs that the local Queryables stand-ins actually use are
evaluated: ``$ref`` (local ``#/$defs`` and opaque remote refs), ``allOf`` with
``if``/``then``, ``properties``, ``required``, ``enum``/``const``, ``type``
(including the nullable ``["number", "null"]`` form), ``minimum``/``maximum``
and the boolean ``additionalProperties`` flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FieldDomain:
    name: str
    json_types: tuple[str, ...]
    enum: tuple[Any, ...]
    required: bool
    nullable: bool
    minimum: float | None
    maximum: float | None


@dataclass(frozen=True)
class Branch:
    """One ``if``/``then`` conditional declared in ``allOf``."""

    if_properties: dict[str, Any]
    if_required: tuple[str, ...]
    then_properties: dict[str, Any]
    then_required: tuple[str, ...]


@dataclass(frozen=True)
class QueryablesModel:
    collection_id: str
    raw: dict[str, Any]
    additional_properties: bool
    required: tuple[str, ...]
    fields: dict[str, FieldDomain] = field(default_factory=dict)
    branches: tuple[Branch, ...] = ()

    def declared_field_names(self) -> tuple[str, ...]:
        return tuple(self.fields)


def _resolve(node: Any, root: dict[str, Any]) -> Any:
    """Resolve a node, following local ``$ref`` chains. Remote refs are opaque."""
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 50:
        ref = node["$ref"]
        if ref.startswith("#/$defs/"):
            node = root["$defs"][ref[len("#/$defs/") :]]
        elif ref == "#":
            node = root
        else:
            # Remote STAC-core refs (e.g. item id) carry no extra local
            # constraint for the fields the work order filters on.
            return {}
        seen += 1
    return node


def _json_types(node: dict[str, Any]) -> tuple[str, ...]:
    declared = node.get("type")
    if declared is None:
        return ()
    if isinstance(declared, str):
        return (declared,)
    return tuple(declared)


def _value_matches_type(value: Any, json_type: str) -> bool:
    if json_type == "null":
        return value is None
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if json_type == "string":
        return isinstance(value, str)
    if json_type in ("array", "object"):
        return isinstance(value, (list, dict))
    return True


def value_satisfies(node: Any, value: Any, root: dict[str, Any]) -> bool:
    """Whether a single scalar value satisfies one property subschema."""
    node = _resolve(node, root)
    if not isinstance(node, dict):
        return True

    types = _json_types(node)
    if types and not any(_value_matches_type(value, t) for t in types):
        return False

    if "const" in node and value != node["const"]:
        return False
    if "enum" in node and value not in node["enum"]:
        return False

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in node and value < node["minimum"]:
            return False
        if "maximum" in node and value > node["maximum"]:
            return False

    return True


def _record_passes(
    properties: dict[str, Any],
    required: tuple[str, ...],
    record: dict[str, Any],
    root: dict[str, Any],
) -> bool:
    for name in required:
        if name not in record:
            return False
    for name, subschema in properties.items():
        if name in record and not value_satisfies(subschema, record[name], root):
            return False
    return True


def build_model(collection_id: str, raw: dict[str, Any]) -> QueryablesModel:
    root = raw
    required = tuple(raw.get("required", ()))
    fields: dict[str, FieldDomain] = {}
    for name, raw_node in raw.get("properties", {}).items():
        node = _resolve(raw_node, root)
        types = _json_types(node)
        enum_values = tuple(node["enum"]) if "enum" in node else ()
        fields[name] = FieldDomain(
            name=name,
            json_types=types,
            enum=enum_values,
            required=name in required,
            nullable="null" in types,
            minimum=node.get("minimum"),
            maximum=node.get("maximum"),
        )

    branches: list[Branch] = []
    for clause in raw.get("allOf", []):
        if "if" not in clause:
            continue
        if_node = clause["if"]
        then_node = clause.get("then", {})
        branches.append(
            Branch(
                if_properties=if_node.get("properties", {}),
                if_required=tuple(if_node.get("required", ())),
                then_properties=then_node.get("properties", {}),
                then_required=tuple(then_node.get("required", ())),
            )
        )

    return QueryablesModel(
        collection_id=collection_id,
        raw=root,
        additional_properties=bool(raw.get("additionalProperties", True)),
        required=required,
        fields=fields,
        branches=tuple(branches),
    )


def record_is_legal(model: QueryablesModel, record: dict[str, Any]) -> bool:
    """Classify one full property assignment against the declared schema."""
    root = model.raw

    if not model.additional_properties:
        if any(name not in model.fields for name in record):
            return False

    for name, value in record.items():
        node = root["properties"].get(name, {})
        if not value_satisfies(node, value, root):
            return False

    for branch in model.branches:
        if _record_passes(
            branch.if_properties, branch.if_required, record, root
        ) and not _record_passes(
            branch.then_properties, branch.then_required, record, root
        ):
            return False

    return True
