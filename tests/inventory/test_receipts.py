"""Regression samples for the GraphQL receipt and its three aliased responses.

The receipt carries three aliased list responses:

* ``A`` is an empty ``[Item!]`` response and confirms an empty list,
* ``B`` is a ``[Item!]`` response whose first item cannot produce a SKU,
* ``C`` is a nullable-item ``[Item]`` response whose first item fails the same
  way, while its second item is valid and carries a business ``None`` note.

Both failures share one message; the alias and the actual list index stay
inspectable in the error path and are returned in query order.
"""

from __future__ import annotations

from typing import Any

from graphql import ExecutionResult, default_harness, graphql_sync

from .model import build_invalid_field_receipt
from .receipts import (
    FAILURE,
    INVALID_FIELD_RECEIPT,
    RECEIPT_A_B_C,
    RECEIPT_C_B_A,
    VALID_B_NULLABLE_SKU,
    execute_receipt,
    receipt_schema as schema,
    value_field_resolver,
)


def describe_aliased_receipt():
    def confirms_a_to_an_empty_list():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.data == {
            "A": [],
            "B": None,
            "C": [None, {"sku": "S12", "note": None}],
        }

    def declares_b_as_non_null_item_list():
        query_type = schema.query_type
        assert query_type is not None
        field = query_type.fields["items"]
        assert str(field.type) == "[Item!]"

    def declares_c_as_nullable_item_list():
        query_type = schema.query_type
        assert query_type is not None
        field = query_type.fields["maybe"]
        assert str(field.type) == "[Item]"

    def fails_the_first_item_sku_for_b():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.data is not None
        # B is a non-null item list, so one failed item nulls the whole field.
        assert result.data["B"] is None

    def keeps_the_second_c_item_valid_with_a_null_note():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.data is not None
        assert result.data["C"] == [None, {"sku": "S12", "note": None}]

    def reports_two_identical_messages():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.errors is not None
        assert [error.message for error in result.errors] == [FAILURE, FAILURE]

    def exposes_alias_and_actual_index_of_both_errors():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.errors is not None
        for error in result.errors:
            assert error.path is not None
            assert error.path[0] in {"B", "C"}
            assert error.path[1] == 0
            assert error.path[2] == "sku"

    def keeps_the_alias_in_the_error_path():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.errors is not None
        assert [error.path for error in result.errors] == [
            ["B", 0, "sku"],
            ["C", 0, "sku"],
        ]

    def returns_errors_in_query_order():
        result = execute_receipt(RECEIPT_A_B_C)
        assert result.errors is not None
        assert [error.path[0] for error in result.errors] == ["B", "C"]

    def returns_errors_in_reversed_query_order_too():
        result = execute_receipt(RECEIPT_C_B_A)
        assert result.errors is not None
        assert [error.path[0] for error in result.errors] == ["C", "B"]
        assert [error.message for error in result.errors] == [FAILURE, FAILURE]


def describe_nullable_sku_input():
    def accepts_one_valid_incoming_object_with_a_null_sku():
        result = execute_receipt(VALID_B_NULLABLE_SKU)
        assert result.data == {"accept": "[{'sku': None}]"}
        assert result.errors is None

    def treats_it_as_a_list_of_one():
        result = execute_receipt(VALID_B_NULLABLE_SKU)
        assert result.data is not None
        assert result.data["accept"] == "[{'sku': None}]"


def describe_invalid_field_receipt():
    def is_rejected_before_execution():
        # Validation rejects the receipt before execution starts, so the
        # second response never publishes anything.
        result = graphql_sync(
            schema,
            INVALID_FIELD_RECEIPT,
            root_value={"items": lambda *_args, **_kwargs: []},
            field_resolver=value_field_resolver,
        )
        assert result.data is None
        assert result.errors
        assert "Cannot query field 'nope'" in result.errors[0].message

    def publishes_no_list():
        record = build_invalid_field_receipt()
        assert record.rejected is True
        assert record.published_list is None
        assert record.errors[0].field_name == "nope"

    def records_only_the_rejection():
        record = build_invalid_field_receipt()
        assert record.rejected is True
        assert record.errors


def describe_execution_is_not_started_for_rejected_receipts():
    def does_not_call_execute_for_an_invalid_field():
        executed: list[bool] = []

        def execute_spy(*args: Any, **kwargs: Any) -> Any:
            executed.append(True)
            return default_harness.execute(*args, **kwargs)

        result: ExecutionResult = graphql_sync(
            schema,
            INVALID_FIELD_RECEIPT,
            root_value={"items": lambda *_args, **_kwargs: []},
            field_resolver=value_field_resolver,
            harness=default_harness._replace(execute=execute_spy),
        )
        assert result.data is None
        assert result.errors
        assert executed == []

    def does_call_execute_for_a_valid_receipt():
        executed: list[bool] = []

        def execute_spy(*args: Any, **kwargs: Any) -> Any:
            executed.append(True)
            return default_harness.execute(*args, **kwargs)

        result = graphql_sync(
            schema,
            '{ A: items(kind: "A") { sku } }',
            root_value={"items": lambda *_args, **_kwargs: []},
            field_resolver=value_field_resolver,
            harness=default_harness._replace(execute=execute_spy),
        )
        assert result.data == {"A": []}
        assert executed == [True]
