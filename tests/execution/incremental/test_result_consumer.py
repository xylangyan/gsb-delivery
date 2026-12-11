"""Unit tests for the incremental result consumer."""

from __future__ import annotations

from asyncio import sleep

import pytest

from graphql import (
    GraphQLDeferDirective,
    GraphQLField,
    GraphQLList,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    experimental_execute_incrementally,
    parse,
    specified_directives,
)
from graphql.execution import (
    CompletedResult,
    ExecutionResult,
    ExperimentalIncrementalExecutionResults,
    InitialIncrementalExecutionResult,
    PendingResult,
    SubsequentIncrementalExecutionResult,
)
from graphql.execution.incremental import (
    PENDING,
    IncrementalResultConsumer,
    IncrementalResultState,
    Receipt,
)
from graphql.pyutils import Undefined, is_awaitable

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def open_page(consumer: IncrementalResultConsumer, operation_id: str):
    return consumer.open(operation_id)


def initial_result(
    data: dict,
    pending: list,
    *,
    has_next: bool = True,
) -> InitialIncrementalExecutionResult:
    return InitialIncrementalExecutionResult(
        data=data,
        pending=pending,
        has_next=has_next,
    )


def subsequent_result(
    *,
    incremental: list | None = None,
    completed: list | None = None,
    pending: list | None = None,
    has_next: bool = False,
) -> SubsequentIncrementalExecutionResult:
    return SubsequentIncrementalExecutionResult(
        has_next=has_next,
        pending=pending,
        incremental=incremental,
        completed=completed,
    )


def describe_incremental_result_consumer():
    def opens_a_state_per_operation():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")

        assert isinstance(page_a, IncrementalResultState)
        assert page_a is not page_b
        assert consumer.states == {"A": page_a, "B": page_b}
        assert consumer.consume("A", ExecutionResult({"a": 1})) is page_a

    def keeps_pending_ids_scoped_to_their_operation():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")
        page_a.apply(
            initial_result(
                {"orders": [{"id": "A", "amount": 10}]},
                [PendingResult("0", ["orders", 0])],
            )
        )
        page_b.apply(
            initial_result(
                {"orders": [{"id": "B", "amount": 20}]},
                [PendingResult("0", ["orders", 0])],
            )
        )

        page_b.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address B"}}],
                completed=[CompletedResult("0")],
            )
        )

        assert page_b.data == {
            "orders": [{"id": "B", "amount": 20, "address": "address B"}]
        }
        assert page_a.data == {"orders": [{"id": "A", "amount": 10}]}
        assert page_a.get(["orders", 0, "address"]) is PENDING
        assert page_b.get(["orders", 0, "address"]) == "address B"

    def applies_an_update_by_path_not_by_visible_position():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_a.apply(
            initial_result(
                {"orders": [{"id": "A", "amount": 10}, {"id": "B", "amount": 20}]},
                [
                    PendingResult("0", ["orders", 0]),
                    PendingResult("1", ["orders", 1]),
                ],
            )
        )

        # The page is displayed sorted by amount, so the visible first item is B.
        visible = sorted(page_a.data["orders"], key=lambda order: order["amount"])
        assert visible[0]["id"] == "A"
        assert page_a.at(["orders", 1, "id"]) == "B"

        # The update belongs to B (response path ["orders", 1]) regardless of
        # the sorted order.
        page_a.apply(
            subsequent_result(
                incremental=[{"id": "1", "data": {"address": "address B"}}],
                completed=[CompletedResult("1")],
            )
        )

        assert page_a.data == {
            "orders": [
                {"id": "A", "amount": 10},
                {"id": "B", "amount": 20, "address": "address B"},
            ]
        }
        assert page_a.get(["orders", 0, "address"]) is PENDING
        assert page_a.path_of_order("B") == ["orders", 1]

    def keeps_two_operations_independent_when_one_closes():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")
        page_a.apply(
            initial_result(
                {"orders": [{"id": "A"}]},
                [PendingResult("0", ["orders", 0])],
            )
        )
        page_b.apply(
            initial_result(
                {"orders": [{"id": "B"}]},
                [PendingResult("0", ["orders", 0])],
            )
        )

        consumer.close("B")
        assert page_b.closed
        assert not page_a.closed

        page_b.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "too late"}}],
            )
        )
        page_a.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address A"}}],
                completed=[CompletedResult("0")],
            )
        )

        assert page_b.data == {"orders": [{"id": "B"}]}
        assert page_b.errors == []
        assert page_a.data == {"orders": [{"id": "A", "address": "address A"}]}

    def lets_one_operation_finish_without_affecting_another():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")
        page_a.apply(
            initial_result(
                {"orders": [{"id": "A"}]},
                [PendingResult("0", ["orders", 0])],
            )
        )
        page_b.apply(
            initial_result(
                {"orders": [{"id": "B"}]},
                [PendingResult("0", ["orders", 0])],
            )
        )

        page_b.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address B"}}],
                completed=[CompletedResult("0")],
                has_next=False,
            )
        )
        assert page_b.finished

        page_a.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address A"}}],
                completed=[CompletedResult("0")],
                has_next=False,
            )
        )

        assert page_b.data == {"orders": [{"id": "B", "address": "address B"}]}
        assert page_a.data == {"orders": [{"id": "A", "address": "address A"}]}

    def waits_for_a_pending_address_before_answering_queries():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            initial_result(
                {"orders": [{"id": "A"}]},
                [PendingResult("0", ["orders", 0])],
            )
        )
        page.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"id": "C"}}],
                completed=[CompletedResult("0")],
                pending=[PendingResult("1", ["orders", 0, "address"])],
                has_next=True,
            )
        )

        assert page.get(["orders", 0, "id"]) == "C"
        assert page.get(["orders", 0, "address"]) is PENDING
        assert page.query(["orders", 0, "address"]) is PENDING
        assert page.pending_ids == ["1"]

        page.apply(
            subsequent_result(
                incremental=[{"id": "1", "data": "address C"}],
                completed=[CompletedResult("1")],
            )
        )

        assert page.get(["orders", 0, "address"]) == "address C"
        assert page.pending_ids == []

    def appends_a_later_order_at_its_own_response_path():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            initial_result(
                {"orders": [{"id": "A", "address": {"city": "A city"}}]},
                [],
            )
        )
        page.apply(
            subsequent_result(
                pending=[PendingResult("1", ["orders", 1])],
                incremental=[{"id": "1", "data": {"id": "C", "amount": 30}}],
                has_next=True,
            )
        )
        page.apply(
            subsequent_result(
                pending=[PendingResult("2", ["orders", 1, "address"])],
                has_next=True,
            )
        )

        assert page.get(["orders", 1, "id"]) == "C"
        assert page.get(["orders", 1, "address"]) is PENDING
        assert page.get(["orders", 0, "address"]) == {"city": "A city"}

        page.apply(
            subsequent_result(
                incremental=[{"id": "2", "data": {"city": "C city"}}],
                completed=[CompletedResult("2")],
                has_next=False,
            )
        )

        assert page.data == {
            "orders": [
                {"id": "A", "address": {"city": "A city"}},
                {"id": "C", "amount": 30, "address": {"city": "C city"}},
            ]
        }

    def reports_a_required_address_error_only_on_the_affected_order():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")
        page_a.apply(
            initial_result(
                {
                    "orders": [
                        {"id": "A", "address": {"city": "A city"}},
                        {"id": "B", "address": {"city": "B city"}},
                    ]
                },
                [],
                has_next=False,
            )
        )
        page_b.apply(
            initial_result(
                {"orders": [{"id": "B", "address": {"city": "B city"}}]},
                [PendingResult("0", ["orders", 0])],
            )
        )

        page_b.apply(
            subsequent_result(
                incremental=[
                    {
                        "id": "0",
                        "data": {"address": None},
                        "errors": [
                            {
                                "message": "address.street is required",
                                "path": ["address", "street"],
                            }
                        ],
                    }
                ],
                completed=[CompletedResult("0")],
            )
        )

        assert page_a.errors == []
        assert page_a.get(["orders", 0, "address"]) == {"city": "A city"}
        assert page_b.data == {"orders": [{"id": "B", "address": None}]}
        (error,) = page_b.errors
        assert error.path == ["orders", 0, "address", "street"]
        assert page_b.errors_at(["orders", 0]) == [error]
        assert page_b.errors_for_order("B") == [error]
        assert page_b.errors_for_order("A") == []

    def accepts_errors_with_absolute_paths():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            initial_result(
                {"orders": [{"id": "B"}]}, [PendingResult("0", ["orders", 0])]
            )
        )

        page.apply(
            subsequent_result(
                incremental=[
                    {
                        "id": "0",
                        "data": {"address": None},
                        "errors": [
                            {
                                "message": "address is required",
                                "path": ["orders", 0, "address"],
                            }
                        ],
                    }
                ],
            )
        )

        (error,) = page.errors
        assert error.path == ["orders", 0, "address"]
        assert page.errors_at(["orders", 0]) == [error]

    def records_provenance_for_every_effective_update():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            initial_result(
                {"orders": [{"id": "A"}, {"id": "C"}]},
                [
                    PendingResult("0", ["orders", 0]),
                    PendingResult("1", ["orders", 1]),
                ],
            )
        )
        page.apply(
            subsequent_result(
                pending=[PendingResult("2", ["orders", 1])],
                incremental=[
                    {"id": "0", "data": {"address": "address A"}},
                    {"id": "1", "data": {"address": "address C"}},
                ],
                completed=[CompletedResult("0"), CompletedResult("1")],
                has_next=True,
            )
        )
        page.apply(
            subsequent_result(
                incremental=[{"id": "2", "data": {"note": "C note"}}],
                completed=[CompletedResult("2")],
            )
        )

        assert [update.operation_id for update in page.updates] == [
            "A",
            "A",
            "A",
            "A",
            "A",
            "A",
        ]
        assert [(update.path, update.order_id) for update in page.updates] == [
            (["orders", 0], "A"),
            (["orders", 1], "C"),
            (["orders", 0], "A"),
            (["orders", 1], "C"),
            (["orders", 1], "C"),
            (["orders", 1], "C"),
        ]
        assert [update.receipt_path for update in page.updates] == [
            (1, 0),
            (1, 1),
            (1, None),
            (1, None),
            (2, 0),
            (2, None),
        ]
        assert page.updates[0].payload is not None
        assert page.updates[0].data == {"address": "address A"}
        assert page.updates[0].to_dict() == {
            "operation": "A",
            "path": ["orders", 0],
            "appliedPath": ["orders", 0],
            "subPath": None,
            "order": "A",
            "receipt": Receipt(1, 0, "defer"),
            "kind": "defer",
            "applied": True,
        }
        assert page.updates[0].receipt == Receipt(1, 0, "defer")

    def leaves_values_alone_when_a_stream_delivers_new_items():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            initial_result(
                {"orders": [{"id": "A"}, {"id": "C"}]},
                [],
                has_next=False,
            )
        )

        assert page.get(["orders", 0]) == {"id": "A"}
        assert page.get(["orders", 1]) == {"id": "C"}
        assert page.get(["orders", 2]) is Undefined

    def records_unmatched_payloads_without_corrupting_a_page():
        consumer = IncrementalResultConsumer()
        page_a = consumer.open("A")
        page_b = consumer.open("B")
        page_a.apply(
            initial_result(
                {"orders": [{"id": "A"}]}, [PendingResult("0", ["orders", 0])]
            )
        )
        page_b.apply(
            initial_result(
                {"orders": [{"id": "B"}]}, [PendingResult("0", ["orders", 0])]
            )
        )

        page_a.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address A"}}],
            )
        )
        page_b.apply(
            subsequent_result(
                incremental=[{"id": "0", "data": {"address": "address B"}}],
            )
        )

        assert page_a.data == {"orders": [{"id": "A", "address": "address A"}]}
        assert page_b.data == {"orders": [{"id": "B", "address": "address B"}]}

    def keeps_a_normal_query_result_unchanged():
        consumer = IncrementalResultConsumer()
        page = consumer.open("normal")
        original = ExecutionResult({"orders": [{"id": "A", "amount": 10}]})

        page.apply(original)

        assert page.data == original.data
        assert page.result == original
        assert page.original_result is original
        assert page.pending == []
        assert page.finished
        assert page.updates == []

    def accepts_formatted_payloads():
        consumer = IncrementalResultConsumer()
        page = consumer.open("A")
        page.apply(
            {
                "data": {"orders": [{"id": "A"}]},
                "pending": [{"id": "0", "path": ["orders", 0]}],
                "hasNext": True,
            }
        )
        page.apply(
            {
                "incremental": [
                    {
                        "id": "0",
                        "data": {"address": "address A"},
                        "errors": [{"message": "warning", "path": ["address"]}],
                    }
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            }
        )

        assert page.data == {"orders": [{"id": "A", "address": "address A"}]}
        (error,) = page.errors
        assert error.path == ["orders", 0, "address"]
        assert page.get(["orders", 0, "address"]) == "address A"

    async def consumes_real_executions_independently():
        async def resolve_address(source, _info):
            await sleep(0.01)
            return f"address {source['id']}"

        order_type = GraphQLObjectType(
            "Order",
            {
                "id": GraphQLField(GraphQLString),
                "address": GraphQLField(GraphQLString, resolve=resolve_address),
            },
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"orders": GraphQLField(GraphQLList(order_type))},
            ),
            directives=[*specified_directives, GraphQLDeferDirective],
        )
        document = parse("{ orders { id ... @defer { address } } }")
        page_a = IncrementalResultConsumer().open("A")
        page_b = IncrementalResultConsumer().open("B")

        result_a = experimental_execute_incrementally(
            schema, document, {"orders": [{"id": "A"}]}
        )
        result_b = experimental_execute_incrementally(
            schema, document, {"orders": [{"id": "B"}]}
        )
        if is_awaitable(result_a):
            result_a = await result_a
        if is_awaitable(result_b):
            result_b = await result_b
        assert isinstance(result_a, ExperimentalIncrementalExecutionResults)

        page_a.apply(result_a.initial_result)
        page_b.apply(result_b.initial_result)
        assert page_a.pending_ids == ["0"]
        assert page_b.pending_ids == ["0"]

        page_b.apply(await anext(result_b.subsequent_results))
        page_a.apply(await anext(result_a.subsequent_results))

        assert page_a.data == {"orders": [{"id": "A", "address": "address A"}]}
        assert page_b.data == {"orders": [{"id": "B", "address": "address B"}]}
        assert page_a.get(["orders", 0, "address"]) == "address A"
        assert page_b.get(["orders", 0, "address"]) == "address B"
