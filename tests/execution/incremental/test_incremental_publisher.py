"""Unit tests for the incremental publisher.

These tests cover defensive seams of the incremental publisher that are not
reachable via the defer/stream test suites.
"""

from __future__ import annotations

from asyncio import CancelledError
from typing import TYPE_CHECKING

import pytest

from graphql.error import GraphQLError
from graphql.execution import (
    ExperimentalIncrementalExecutionResults,
    experimental_execute_incrementally,
)
from graphql.execution.incremental import IncrementalPublisher
from graphql.execution.incremental.incremental_executor import (
    DeliveryGroup,
    ExecutionGroupValue,
)
from graphql.execution.incremental.incremental_publisher import ensure_graphql_error
from graphql.execution.incremental.work_queue import (
    GroupFailureEvent,
    GroupSuccessEvent,
    GroupValuesEvent,
)
from graphql.language import parse
from graphql.pyutils import AbortController, Path
from graphql.utilities import build_schema

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from graphql.execution.incremental import WorkQueueEvent

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeWorkQueue:
    """A fake work queue whose events end without a termination event."""

    def __init__(self) -> None:
        self.cancelled = False

    async def events(self) -> AsyncIterator[Sequence[WorkQueueEvent]]:
        return
        yield []  # pragma: no cover

    async def cancel(self, _reason: BaseException | None = None) -> None:
        self.cancelled = True


class FakeContext:
    """A fake incremental publisher context."""

    def __init__(self) -> None:
        self.abort_signal = None
        self.cancelled = False
        self.hook_run = False

    def abort_error(self) -> Exception:
        return RuntimeError("aborted")  # pragma: no cover

    async def cancel_incremental_work(
        self, _reason: BaseException | None = None
    ) -> None:
        self.cancelled = True

    def run_async_work_finished_hook(self) -> None:
        self.hook_run = True


def make_publisher_with_two_groups():
    path = Path(None, "x", "X")
    start = DeliveryGroup(path, "start", None)
    confirm = DeliveryGroup(path, "confirm", None)
    publisher = IncrementalPublisher()
    pending = publisher._to_pending_results([start, confirm], [])  # noqa: SLF001
    return publisher, start, confirm, pending


def group_values(group, data):
    return GroupValuesEvent(
        group, [ExecutionGroupValue([group], [group.path.key], data, None)]
    )


def describe_incremental_publisher():
    async def stops_when_the_work_queue_ends_without_termination():
        work_queue = FakeWorkQueue()
        context = FakeContext()
        publisher = IncrementalPublisher()
        results = [
            result
            async for result in publisher._subscribe(  # noqa: SLF001
                work_queue,  # type: ignore[arg-type]
                context,  # type: ignore[arg-type]
            )
        ]
        assert results == []
        assert work_queue.cancelled
        assert context.cancelled
        assert context.hook_run

    async def stops_when_work_queue_ends_without_termination_with_abort_signal():
        work_queue = FakeWorkQueue()
        context = FakeContext()
        context.abort_signal = AbortController().signal  # type: ignore[assignment]
        publisher = IncrementalPublisher()
        results = [
            result
            async for result in publisher._subscribe(  # noqa: SLF001
                work_queue,  # type: ignore[arg-type]
                context,  # type: ignore[arg-type]
            )
        ]
        assert results == []
        assert work_queue.cancelled
        assert context.cancelled
        assert context.hook_run

    async def builds_the_path_list_once_for_defers_at_the_same_path():
        schema = build_schema("""
            type A { b: String, c: String }
            type Query { a: A }
            """)
        document = parse("""
            {
              a {
                ... @defer(label: "B") { b }
                ... @defer(label: "C") { c }
              }
            }
            """)

        result = experimental_execute_incrementally(
            schema, document, {"a": {"b": "b", "c": "c"}}
        )

        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        pending = result.initial_result.pending
        assert [(item.path, item.label) for item in pending] == [
            (["a"], "B"),
            (["a"], "C"),
        ]
        assert pending[0].path is pending[1].path
        await result.subsequent_results.aclose()

    def describe_terminal_successful_completions():
        def a_successful_confirmation_is_not_demoted_by_a_repeated_start():
            publisher, start, confirm, pending = make_publisher_with_two_groups()
            assert [item.label for item in pending] == ["start", "confirm"]

            started = publisher._handle_batch(  # noqa: SLF001
                [group_values(start, {"start": "s"}), GroupSuccessEvent(start, [], [])]
            )
            assert started.formatted == {
                "hasNext": True,
                "incremental": [{"data": {"start": "s"}, "id": "0"}],
                "completed": [{"id": "0"}],
            }

            confirmed = publisher._handle_batch(  # noqa: SLF001
                [
                    group_values(confirm, {"confirm": "c"}),
                    GroupSuccessEvent(confirm, [], []),
                ]
            )
            assert confirmed.formatted == {
                "hasNext": True,
                "incremental": [{"data": {"confirm": "c"}, "id": "1"}],
                "completed": [{"id": "1"}],
            }

            # The upstream re-sends the start notification. The successful
            # confirmation must stay confirmed and must not be announced or
            # delivered again.
            repeated = publisher._handle_batch(  # noqa: SLF001
                [group_values(start, {"start": "s"}), GroupSuccessEvent(start, [], [])]
            )
            assert repeated.formatted == {"hasNext": True}

        def a_failed_confirmation_can_be_retried_exactly_once():
            publisher, _start, confirm, _pending = make_publisher_with_two_groups()
            error = RuntimeError("detail failed")

            failed = publisher._handle_batch(  # noqa: SLF001
                [GroupFailureEvent(confirm, error)]
            )
            assert failed.formatted == {
                "hasNext": True,
                "completed": [
                    {"id": "1", "errors": [{"message": "detail failed"}]}
                ],
            }

            # Re-sending the same confirmation succeeds and creates exactly one
            # new formal confirmation.
            resent = publisher._handle_batch(  # noqa: SLF001
                [
                    group_values(confirm, {"confirm": "c"}),
                    GroupSuccessEvent(confirm, [], []),
                ]
            )
            assert resent.formatted == {
                "hasNext": True,
                "incremental": [{"data": {"confirm": "c"}, "id": "2"}],
                "completed": [{"id": "2"}],
            }

            # A further replay of the successful confirmation adds nothing, so
            # the formal fact is not duplicated.
            replayed = publisher._handle_batch(  # noqa: SLF001
                [
                    group_values(confirm, {"confirm": "c"}),
                    GroupSuccessEvent(confirm, [], []),
                ]
            )
            assert replayed.formatted == {"hasNext": True}

        def independent_publishers_do_not_share_delivery_ids():
            first_publisher, first_start, _first_confirm, first_pending = (
                make_publisher_with_two_groups()
            )
            second_publisher, second_start, _second_confirm, second_pending = (
                make_publisher_with_two_groups()
            )

            # Both subscriptions start numbering their own pending results at 0.
            assert [item.id for item in first_pending] == ["0", "1"]
            assert [item.id for item in second_pending] == ["0", "1"]

            # Completing a node in one subscription must not affect the other
            # subscription, even though the delivery ids match.
            first_publisher._handle_batch(  # noqa: SLF001
                [
                    group_values(first_start, {"start": "s"}),
                    GroupSuccessEvent(first_start, [], []),
                ]
            )
            second_result = second_publisher._handle_batch(  # noqa: SLF001
                [
                    group_values(second_start, {"start": "s"}),
                    GroupSuccessEvent(second_start, [], []),
                ]
            )
            assert second_result.formatted == {
                "hasNext": True,
                "incremental": [{"data": {"start": "s"}, "id": "0"}],
                "completed": [{"id": "0"}],
            }

    def describe_ensure_graphql_error():
        def passes_graphql_errors_through():
            error = GraphQLError("test")
            assert ensure_graphql_error(error) is error

        def locates_plain_exceptions():
            error = RuntimeError("test")
            graphql_error = ensure_graphql_error(error)
            assert isinstance(graphql_error, GraphQLError)
            assert graphql_error.message == "test"
            assert graphql_error.original_error is error

        def converts_base_exceptions():
            error: BaseException = CancelledError()
            graphql_error = ensure_graphql_error(error)
            assert isinstance(graphql_error, GraphQLError)
            assert graphql_error.message == "CancelledError()"
