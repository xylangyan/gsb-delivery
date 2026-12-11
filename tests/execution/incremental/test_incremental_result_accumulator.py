"""Tests for the incremental result accumulator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

import pytest

from graphql import build_schema, parse
from graphql.error import GraphQLError
from graphql.execution import experimental_execute_incrementally
from graphql.execution.incremental import (
    IncrementalResultAccumulator,
    accumulate_incremental_results,
)
from graphql.execution.types import (
    CompletedResult,
    ExperimentalIncrementalExecutionResults,
    IncrementalDeferResult,
    IncrementalStreamResult,
    InitialIncrementalExecutionResult,
    PendingResult,
    SubsequentIncrementalExecutionResult,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def initial_result(
    data=None, pending=None, has_next=True
) -> InitialIncrementalExecutionResult:
    return InitialIncrementalExecutionResult(data, pending=pending, has_next=has_next)


def subsequent_result(
    incremental=None, completed=None, pending=None, has_next=True
) -> SubsequentIncrementalExecutionResult:
    return SubsequentIncrementalExecutionResult(
        has_next=has_next,
        pending=pending,
        incremental=incremental,
        completed=completed,
    )


def describe_incremental_result_accumulator():
    def ignores_keep_alive_frames_without_graphql_data():
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"a": {"id": "A"}},
                [PendingResult("0", ["a"], "A"), PendingResult("1", [], "B")],
            )
        )

        assert accumulator.add(subsequent_result()) is None
        assert accumulator.has_next
        assert not accumulator.ended
        assert accumulator.missing == [
            PendingResult("0", ["a"], "A"),
            PendingResult("1", [], "B"),
        ]
        assert accumulator.data == {"a": {"id": "A"}}

    def exposes_the_confirmed_region_before_the_result_is_complete():
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"a": {"id": "A"}},
                [PendingResult("0", ["a"], "A"), PendingResult("1", [], "B")],
            )
        )

        accumulator.add(
            subsequent_result(
                incremental=[IncrementalDeferResult({"name": "A"}, "0")],
                completed=[CompletedResult("0")],
            )
        )

        assert accumulator.result is None
        assert accumulator.data == {"a": {"id": "A", "name": "A"}}
        assert accumulator.missing == [PendingResult("1", [], "B")]

    def keeps_a_failed_result_missing_instead_of_creating_an_empty_region():
        error = GraphQLError("B failed", path=["b", "value"])
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"a": {"id": "A"}},
                [PendingResult("0", ["a"], "A"), PendingResult("1", [], "B")],
            )
        )

        accumulator.add(
            subsequent_result(
                completed=[CompletedResult("0"), CompletedResult("1", [error])],
                has_next=False,
            )
        )

        assert accumulator.ended
        assert not accumulator.is_complete
        assert accumulator.result is None
        assert accumulator.missing == [
            PendingResult("0", ["a"], "A"),
            PendingResult("1", [], "B"),
        ]
        assert accumulator.failed == [CompletedResult("1", [error])]
        assert accumulator.errors == [error]
        # A failed result must not materialize an empty object for its region.
        assert accumulator.data == {"a": {"id": "A"}}

    def records_events_in_the_order_in_which_regions_are_confirmed():
        error = GraphQLError("B failed")
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"a": {"id": "A"}},
                [PendingResult("0", ["a"], "A"), PendingResult("1", [], "B")],
            )
        )
        accumulator.add(subsequent_result())
        accumulator.add(
            subsequent_result(
                incremental=[IncrementalDeferResult({"name": "A"}, "0")],
                completed=[CompletedResult("0")],
            )
        )
        accumulator.add(
            subsequent_result(completed=[CompletedResult("1", [error])], has_next=False)
        )

        assert [event.kind for event in accumulator.events] == [
            "pending",
            "pending",
            "completed",
            "failed",
        ]
        assert [(event.id, event.path) for event in accumulator.events] == [
            ("0", ["a"]),
            ("1", []),
            ("0", ["a"]),
            ("1", []),
        ]

    def allows_a_follow_up_result_to_fill_in_a_failed_region():
        error = GraphQLError("B failed")
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"a": {"id": "A"}},
                [PendingResult("1", [], "B")],
            )
        )
        accumulator.add(
            subsequent_result(completed=[CompletedResult("1", [error])], has_next=False)
        )

        result = accumulator.add(
            subsequent_result(
                incremental=[IncrementalDeferResult({"b": {"id": "B"}}, "1")],
                completed=[CompletedResult("1")],
                has_next=False,
            )
        )

        assert result is not None
        assert result.data == {"a": {"id": "A"}, "b": {"id": "B"}}
        assert result.errors is None
        assert accumulator.pending == []
        assert accumulator.failed == []

    def does_not_duplicate_unchanged_regions_from_a_follow_up_query():
        accumulator = IncrementalResultAccumulator(
            initial_result(
                {"regions": [{"id": "A"}], "a": {"id": "A"}},
                [PendingResult("1", ["regions"], "B")],
            )
        )

        result = accumulator.add(
            subsequent_result(
                incremental=[IncrementalStreamResult([{"id": "B"}], "1")],
                completed=[CompletedResult("1")],
                has_next=False,
            )
        )

        assert result is not None
        assert result.data == {"regions": [{"id": "A"}, {"id": "B"}], "a": {"id": "A"}}

    def keeps_the_last_complete_result_until_a_new_one_is_complete():
        accumulator = IncrementalResultAccumulator(
            initial_result({"a": {"id": "A"}}, [PendingResult("1", [], "B")])
        )
        first = accumulator.add(
            subsequent_result(
                incremental=[IncrementalDeferResult({"b": {"id": "B"}}, "1")],
                completed=[CompletedResult("1")],
                has_next=False,
            )
        )
        assert first is not None
        assert first.data == {"a": {"id": "A"}, "b": {"id": "B"}}

        accumulator.add(
            subsequent_result(completed=[CompletedResult("1", [GraphQLError("bad")])])
        )
        assert accumulator.result is first
        assert accumulator.data == {"a": {"id": "A"}, "b": {"id": "B"}}

    def ends_without_data_when_the_server_declares_the_end():
        accumulator = IncrementalResultAccumulator(
            initial_result({"a": {"id": "A"}}, [PendingResult("1", [], "B")])
        )

        assert accumulator.add(subsequent_result(has_next=False)) is None
        assert accumulator.ended
        assert not accumulator.is_complete
        assert accumulator.data == {"a": {"id": "A"}}
        assert accumulator.missing == [PendingResult("1", [], "B")]

    def accumulates_a_response_stream_into_a_complete_result():
        async def results():
            yield initial_result({"a": {"id": "A"}}, [PendingResult("1", [], "B")])
            yield subsequent_result()
            yield subsequent_result(
                incremental=[IncrementalDeferResult({"b": {"id": "B"}}, "1")],
                completed=[CompletedResult("1")],
                has_next=False,
            )

        async def collect():
            return [
                result async for result in accumulate_incremental_results(results())
            ]

        complete_results = asyncio.run(collect())
        assert len(complete_results) == 1
        assert complete_results[0].data == {"a": {"id": "A"}, "b": {"id": "B"}}


def describe_incremental_result_accumulator_with_execution():
    async def accumulates_a_successful_deferred_fragment():
        schema = build_schema("""
            type Query { board: Board }
            type Board { a: A, b: B }
            type A { id: String, name: String }
            type B { id: String, value: Int }
            """)
        document = parse("""
            {
              board {
                a { id name }
                ... @defer(label: "B") { b { id value } }
              }
            }
            """)
        execution_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "board": {
                    "a": {"id": "A", "name": "Alpha"},
                    "b": {"id": "B", "value": 2},
                }
            },
        )
        if isinstance(execution_result, Awaitable):
            execution_result = await execution_result
        assert isinstance(execution_result, ExperimentalIncrementalExecutionResults)

        accumulator = IncrementalResultAccumulator(execution_result.initial_result)
        assert accumulator.data == {"board": {"a": {"id": "A", "name": "Alpha"}}}
        assert accumulator.missing == [PendingResult("0", ["board"], "B")]

        complete_results = []
        async for patch in execution_result.subsequent_results:
            result = accumulator.add(patch)
            if result is not None:
                complete_results.append(result)

        assert len(complete_results) == 1
        assert complete_results[0].data == {
            "board": {
                "a": {"id": "A", "name": "Alpha"},
                "b": {"id": "B", "value": 2},
            }
        }
        assert complete_results[0].errors is None

    async def keeps_a_failed_deferred_fragment_missing():
        schema = build_schema("""
            type Query { board: Board }
            type Board { a: A, b: B }
            type A { id: String, name: String }
            type B { id: String, value: Int! }
            """)
        document = parse("""
            {
              board {
                a { id name }
                ... @defer(label: "B") { b { id value } }
              }
            }
            """)
        execution_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "board": {
                    "a": {"id": "A", "name": "Alpha"},
                    "b": {"id": "B", "value": None},
                }
            },
        )
        if isinstance(execution_result, Awaitable):
            execution_result = await execution_result
        assert isinstance(execution_result, ExperimentalIncrementalExecutionResults)

        accumulator = IncrementalResultAccumulator(execution_result.initial_result)
        async for patch in execution_result.subsequent_results:
            result = accumulator.add(patch)
            assert result is None

        assert accumulator.ended
        assert not accumulator.is_complete
        assert accumulator.data == {"board": {"a": {"id": "A", "name": "Alpha"}}}
        assert accumulator.missing == [PendingResult("0", ["board"], "B")]
        failed = accumulator.failed
        assert len(failed) == 1
        assert failed[0].id == "0"
        assert failed[0].errors
        assert (
            failed[0]
            .errors[0]
            .message.startswith("Cannot return null for non-nullable field B.value.")
        )
