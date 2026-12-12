"""GraphQL receipt schema and resolvers for the inventory import samples.

The receipt schema carries the three aliased list responses used by the
regression samples. The resolvers are deliberately simple, so that the samples
focus on the execution behavior of the library:

* ``items`` returns an empty ``[Item!]`` list for ``kind == "A"``,
* for ``kind == "B"`` it returns one item whose SKU lookup fails,
* ``maybe`` returns a nullable-item ``[Item]`` list whose first item fails the
  same way and whose second item is valid with a ``None`` note.
"""

from __future__ import annotations

from typing import Any

from graphql import ExecutionResult, GraphQLSchema, build_schema, execute_sync, parse

__all__ = [
    "FAILURE",
    "INVALID_FIELD_RECEIPT",
    "RECEIPT_A_B_C",
    "RECEIPT_C_B_A",
    "VALID_B_NULLABLE_SKU",
    "execute_receipt",
    "fail_item",
    "receipt_schema",
    "value_field_resolver",
]

FAILURE = "same failure"
"""The single message shared by the two failing item lookups."""

receipt_schema: GraphQLSchema = build_schema(
    """
    type Item {
      sku: String!
      id: String
      note: String
    }

    input ItemInput {
      sku: String
      id: String
      note: String
    }

    type Query {
      items(kind: String!): [Item!]
      maybe(kind: String!): [Item]
      accept(list: [ItemInput]): String
    }
    """
)


def fail_item(_item: Any, _info: Any) -> None:
    """Resolver for the SKU of the deliberately failing first item."""
    raise RuntimeError(FAILURE)


def value_field_resolver(source: Any, info: Any, **args: Any) -> Any:
    """Resolve mapping entries, calling functions the way resolvers do."""
    value = source[info.field_name]
    return value(source, info, **args) if callable(value) else value


def _resolve_items(_root: Any, _info: Any, kind: str) -> list[dict[str, Any]]:
    if kind == "A":
        return []
    if kind == "B":
        return [{"sku": fail_item, "id": "S11", "note": "old"}]
    return []


def _resolve_maybe(_root: Any, _info: Any, kind: str) -> list[dict[str, Any]]:  # noqa: ARG001
    return [
        {"sku": fail_item, "id": "S11", "note": "old"},
        {"sku": "S12", "id": "S12", "note": None},
    ]


def _resolve_accept(_root: Any, _info: Any, list: Any) -> str:  # noqa: A002
    return repr(list)


receipt_root = {
    "items": _resolve_items,
    "maybe": _resolve_maybe,
    "accept": _resolve_accept,
}


def execute_receipt(query: str, root: Any = None) -> ExecutionResult:
    """Execute one GraphQL receipt with the sample resolvers."""
    return execute_sync(
        receipt_schema,
        parse(query),
        receipt_root if root is None else root,
        field_resolver=value_field_resolver,
    )


RECEIPT_A_B_C = """
{
  A: items(kind: "A") { sku }
  B: items(kind: "B") { sku }
  C: maybe(kind: "C") { sku note }
}
"""

RECEIPT_C_B_A = """
{
  C: maybe(kind: "C") { sku note }
  B: items(kind: "B") { sku }
  A: items(kind: "A") { sku }
}
"""

VALID_B_NULLABLE_SKU = '{ accept(list: [{sku: null}]) }'

INVALID_FIELD_RECEIPT = """
{
  B: items(kind: "B") { sku }
  A: items(kind: "A") { nope }
}
"""
