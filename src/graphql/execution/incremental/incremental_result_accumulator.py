"""Accumulate incremental execution results on the client.

While :mod:`graphql.execution.incremental` publishes incremental results on the
server, this module accumulates those results on the client. It keeps the data
received so far, tracks which incremental results are still pending, and turns
the response into a complete :class:`~graphql.ExecutionResult` once all parts
have been delivered.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any, NamedTuple

from ...error import GraphQLError
from ..types import (
    CompletedResult,
    ExecutionResult,
    IncrementalDeferResult,
    IncrementalStreamResult,
    PendingResult,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, Iterable

    from ..types import IncrementalResult

__all__ = [
    "IncrementalResultAccumulator",
    "IncrementalResultEvent",
    "accumulate_incremental_results",
]


class IncrementalResultEvent(NamedTuple):
    """An event recorded while accumulating incremental results.

    Events are recorded in the order in which the results were announced,
    completed, or failed, so that consumers can tell which region of the
    response was confirmed first.
    """

    kind: str
    """Either ``pending``, ``completed``, or ``failed``."""

    id: str
    """Identifier of the pending, completed, or failed result."""

    path: list[str | int]
    """Path of the pending, completed, or failed result."""

    label: str | None = None
    """Label of the directive which produced the result, if any."""

    errors: list[GraphQLError] | None = None
    """Errors which caused the result to fail, if any."""


class IncrementalResultAccumulator:
    """Accumulate incremental execution results into a complete result.

    A client receiving a GraphQL incremental delivery response feeds every
    payload of the response into an accumulator, starting with the initial
    result. The accumulator keeps the data and errors received so far,
    together with the incremental results that are still pending, and returns
    a complete :class:`~graphql.ExecutionResult` once the server declared the
    end of the response and no pending result is missing anymore.

    Empty keep-alive frames which share the transport with the GraphQL results
    are ignored. They carry neither GraphQL data nor an end declaration, so
    they can neither announce nor complete incremental work on their own.

    A pending result which completes with errors is recorded as failed but
    stays missing: its part of the data was not delivered and must not be
    mistaken for a valid empty region. It can still be filled in by a later
    result carrying the same id, for example the result of a follow-up query.

    The data and errors received so far can be read at any time through
    :attr:`data`, :attr:`errors`, and :meth:`to_execution_result`, even before
    the response is complete. This allows a consumer to display the regions
    that are already confirmed, while retaining its previous complete result
    until :attr:`result` provides a new complete one.

    For internal use only.

    :meta private:
    """

    __slots__ = (
        "_completed",
        "_data",
        "_delivered",
        "_ended",
        "_errors",
        "_events",
        "_extensions",
        "_failed",
        "_has_next",
        "_pending",
        "_result",
        "_source",
        "_source_mismatch",
        "_started",
    )

    def __init__(self, initial_result: Any = None) -> None:
        """Initialize the accumulator, optionally with the initial result."""
        self._data: dict[str, Any] | None = None
        self._errors: list[GraphQLError] | None = None
        self._extensions: dict[str, Any] | None = None
        self._pending: dict[str, PendingResult] = {}
        self._completed: dict[str, CompletedResult] = {}
        self._failed: dict[str, list[GraphQLError]] = {}
        self._delivered: set[str] = set()
        self._events: list[IncrementalResultEvent] = []
        self._has_next = True
        self._ended = False
        self._started = False
        self._result: ExecutionResult | None = None
        self._source: str | None = None
        self._source_mismatch = False
        if initial_result is not None:
            self.add(initial_result)

    @property
    def data(self) -> dict[str, Any] | None:
        """Get a copy of the accumulated data, or None."""
        data = self._data
        return None if data is None else deepcopy(data)

    @property
    def errors(self) -> list[GraphQLError] | None:
        """Get a copy of the accumulated errors, or None."""
        errors = self._errors
        return None if errors is None else list(errors)

    @property
    def extensions(self) -> dict[str, Any] | None:
        """Get a copy of the accumulated extensions, or None."""
        extensions = self._extensions
        return None if extensions is None else deepcopy(extensions)

    @property
    def pending(self) -> list[PendingResult]:
        """Get the announced incremental results that are still missing."""
        return list(self._pending.values())

    @property
    def missing(self) -> list[PendingResult]:
        """Get the incremental results whose data is still missing."""
        return list(self._pending.values())

    @property
    def completed(self) -> list[CompletedResult]:
        """Get the successfully completed incremental results, in order."""
        return list(self._completed.values())

    @property
    def failed(self) -> list[CompletedResult]:
        """Get the failed incremental results, in order.

        The data of these results is still missing, so they also remain listed
        in :attr:`missing` until a later result fills them in.
        """
        return [CompletedResult(id_, errors) for id_, errors in self._failed.items()]

    @property
    def events(self) -> list[IncrementalResultEvent]:
        """Get the recorded events in the order in which they occurred."""
        return list(self._events)

    @property
    def source(self) -> str | None:
        """Get the source version id of the accumulated result, if any."""
        return self._source

    @property
    def source_mismatch(self) -> bool:
        """Indicate whether a result with a different source version arrived."""
        return self._source_mismatch

    @property
    def has_next(self) -> bool:
        """Indicate whether the server declared that more payloads may follow."""
        return self._has_next

    @property
    def hasNext(self) -> bool:  # noqa: N802
        """Indicate whether the server declared that more payloads may follow."""
        return self._has_next

    @property
    def ended(self) -> bool:
        """Indicate whether the server declared the end of the response."""
        return self._ended

    @property
    def is_complete(self) -> bool:
        """Indicate whether the accumulated result is complete and readable."""
        return self._ended and not self._pending

    @property
    def result(self) -> ExecutionResult | None:
        """Get the last complete accumulated result, if one exists.

        A complete result stays available while a newer version of the data is
        still pending, so that a consumer can keep displaying the last complete
        version. Use :attr:`is_complete` to check whether this result reflects
        the current state of the response.
        """
        result = self._result
        if self.is_complete and (
            result is None
            or result.data != self._data
            or result.errors != self._errors
            or result.extensions != self._extensions
        ):
            result = self._result = ExecutionResult(
                self.data, self.errors, self.extensions
            )
        return result

    def to_execution_result(self) -> ExecutionResult:
        """Build an execution result from the currently accumulated state.

        The result can be used to display the data and errors received so far,
        even when the response is not complete yet. Its data may still be
        missing some pending regions.

        :returns: An execution result with the currently accumulated state.

        >>> from graphql import IncrementalResultAccumulator
        >>> accumulator = IncrementalResultAccumulator()
        >>> accumulator.to_execution_result().data is None
        True
        """
        return ExecutionResult(self.data, self.errors, self.extensions)

    def add(self, result: Any) -> ExecutionResult | None:
        """Add an incremental execution result.

        Accepts an initial or subsequent incremental execution result, or an
        already decoded payload mapping.

        :param result: The incremental result or decoded payload to add.
        :returns: The accumulated execution result once it is complete and
            readable, or ``None`` when more payloads or missing results are
            required.

        >>> from graphql import IncrementalResultAccumulator
        >>> accumulator = IncrementalResultAccumulator()
        >>> accumulator.add({"data": {"greeting": "Hello"}, "hasNext": False})
        ExecutionResult(data={'greeting': 'Hello'}, errors=None)
        """
        payload = _normalize_payload(result)

        if not payload.has_graphql_data:
            if payload.declares_end and not payload.has_next:
                # An explicit end declaration without any GraphQL data still
                # ends the response, unless announced results are missing.
                self._has_next = False
                self._ended = True
                return self.result
            # An empty keep-alive frame carries no GraphQL data and no end
            # declaration. It must not announce or complete any work.
            return None

        self._started = True

        source = payload.source
        if source is not None:
            if self._source is None:
                self._source = source
            elif source != self._source:
                # Results from a different source version must not be mixed
                # into the accumulated data.
                self._source_mismatch = True
                return None

        if payload.data is not None:
            self._merge_base_data(payload.data)
        if payload.errors:
            self._add_errors(payload.errors)
        if payload.extensions is not None:
            self._merge_extensions(payload.extensions)

        for pending_result in payload.pending:
            self._announce_pending(pending_result)

        for patch in payload.incremental:
            self._apply_incremental(patch)

        for completed_result in payload.completed:
            self._apply_completed(completed_result)

        if payload.declares_end:
            self._has_next = payload.has_next
            if not payload.has_next:
                self._ended = True

        if not self.is_complete:
            return None
        return self.result

    def _announce_pending(self, pending_result: PendingResult) -> None:
        """Announce a pending result, keeping the first announcement."""
        id_ = pending_result.id
        previous = self._pending.get(id_)
        if previous is not None:
            # Keep the originally announced path, but allow a later result to
            # supply missing metadata such as the label.
            if previous.label is None and pending_result.label is not None:
                previous.label = pending_result.label
            return
        self._pending[id_] = pending_result
        self._events.append(
            IncrementalResultEvent(
                "pending",
                id_,
                list(pending_result.path),
                pending_result.label,
            )
        )

    def _merge_base_data(self, data: Mapping[str, Any]) -> None:
        """Merge a payload's data into the accumulated data.

        Lists are replaced rather than appended, because a base payload carries
        the complete value of a field. This keeps unchanged regions from being
        duplicated when a follow-up result repeats them.
        """
        if self._data is None:
            self._data = deepcopy(dict(data))
        else:
            _merge_data(self._data, data)

    def _merge_extensions(self, extensions: Mapping[str, Any]) -> None:
        """Merge a payload's extensions into the accumulated extensions."""
        if self._extensions is None:
            self._extensions = deepcopy(dict(extensions))
        else:
            _merge_data(self._extensions, extensions)

    def _apply_incremental(self, patch: IncrementalResult) -> None:
        """Apply a delivered incremental payload at its pending path."""
        pending_result = self._pending.get(patch.id)
        if pending_result is None:
            return
        errors = patch.errors
        if errors:
            # The patch carries errors, so the region was not delivered
            # successfully. Do not merge its (possibly null) data into the
            # accumulated result, because that would make the missing region
            # look like a valid empty or null region. Keep it pending until a
            # later successful delivery fills it in.
            self._failed[patch.id] = errors
            self._completed.pop(patch.id, None)
            self._add_errors(errors)
            self._events.append(
                IncrementalResultEvent(
                    "failed",
                    patch.id,
                    list(pending_result.path),
                    pending_result.label,
                    list(errors),
                )
            )
            return
        failed_errors = self._failed.pop(patch.id, None)
        if failed_errors:
            # A successful retry supersedes the earlier failure.
            self._remove_errors(failed_errors)
        self._delivered.add(patch.id)
        if isinstance(patch, IncrementalStreamResult):
            self._apply_stream(pending_result, patch)
        else:
            self._apply_defer(pending_result, patch)

    def _apply_defer(
        self, pending_result: PendingResult, patch: IncrementalDeferResult
    ) -> None:
        """Merge a deferred payload at its pending path."""
        if patch.data:
            container = self._get_container(
                [*pending_result.path, *(patch.sub_path or [])],
                create_list=False,
            )
            if isinstance(container, dict):
                _merge_data(container, patch.data)
        if patch.errors:
            self._add_errors(patch.errors)

    def _apply_stream(
        self, pending_result: PendingResult, patch: IncrementalStreamResult
    ) -> None:
        """Append streamed items at the pending path."""
        if patch.items:
            container = self._get_container(
                [*pending_result.path, *(patch.sub_path or [])],
                create_list=True,
            )
            if isinstance(container, list):
                container.extend(deepcopy(patch.items))
        if patch.errors:
            self._add_errors(patch.errors)

    def _apply_completed(self, completed_result: CompletedResult) -> None:
        """Apply a completed result, keeping failed results missing."""
        id_ = completed_result.id
        errors = completed_result.errors
        pending_result = self._pending.get(id_)

        if errors:
            if pending_result is None:
                # A failure for a result that is not pending cannot change the
                # accumulated state.
                return
            # The result failed and its data was not delivered. Record the
            # failure, but keep the result pending: an empty object must not
            # make the missing region look like a valid empty one.
            self._failed[id_] = errors
            self._completed.pop(id_, None)
            self._add_errors(errors)
            self._events.append(
                IncrementalResultEvent(
                    "failed",
                    id_,
                    list(pending_result.path),
                    pending_result.label,
                    list(errors),
                )
            )
            return

        if pending_result is None:
            # Only announced results can complete. A completion for an unknown
            # id must not release or complete anything on its own.
            return

        if id_ in self._failed:
            # A completion without a successful delivery cannot clear a
            # failure. The region stays missing until it is delivered.
            return

        if id_ not in self._delivered:
            # A completion without a delivered payload did not provide the
            # promised data. Keep it pending instead of treating it as a valid
            # empty region. Without an explicit error, it remains silently
            # missing rather than failed.
            return

        self._pending.pop(id_)
        self._delivered.discard(id_)
        self._completed[id_] = completed_result
        self._events.append(
            IncrementalResultEvent(
                "completed",
                id_,
                list(pending_result.path),
                pending_result.label,
            )
        )

    def _get_container(self, path: Iterable[str | int], create_list: bool) -> Any:
        """Get or create the container at the given path.

        Containers are only created when there is a value to store, so that a
        failed result cannot materialize an empty region.
        """
        if self._data is None:
            self._data = {}
        container: Any = self._data
        keys = list(path)
        for index, key in enumerate(keys):
            last = index == len(keys) - 1
            if isinstance(container, list):
                position = int(key)
                while len(container) <= position:
                    container.append(None)
                child = container[position]
                if child is None:
                    child = container[position] = [] if last and create_list else {}
                container = child
            elif isinstance(container, dict):
                child = container.get(key)
                if child is None:
                    child = container[key] = [] if last and create_list else {}
                container = child
            else:
                return None
        return container

    def _add_errors(self, errors: Iterable[GraphQLError]) -> None:
        """Add the given errors to the accumulated errors, avoiding duplicates."""
        if self._errors is None:
            self._errors = []
        known = {_error_key(error) for error in self._errors}
        for error in errors:
            key = _error_key(error)
            if key not in known:
                self._errors.append(error)
                known.add(key)

    def _remove_errors(self, errors: Iterable[GraphQLError]) -> None:
        """Remove the given errors from the accumulated errors again."""
        current = self._errors
        if current is None:
            return
        removed = {_error_key(error) for error in errors}
        remaining = [error for error in current if _error_key(error) not in removed]
        self._errors = remaining or None


class _Payload:
    """A normalized incremental payload."""

    __slots__ = (
        "completed",
        "data",
        "declares_end",
        "errors",
        "extensions",
        "has_graphql_data",
        "has_next",
        "incremental",
        "pending",
        "source",
    )

    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None
        self.errors: list[GraphQLError] | None = None
        self.extensions: dict[str, Any] | None = None
        self.pending: list[PendingResult] = []
        self.incremental: list[IncrementalResult] = []
        self.completed: list[CompletedResult] = []
        self.has_next = True
        self.declares_end = False
        self.has_graphql_data = False
        self.source: str | None = None


def _normalize_payload(result: Any) -> _Payload:
    """Normalize an incremental result object or a decoded payload mapping."""
    payload = _Payload()

    if isinstance(result, Mapping):
        payload.data = _as_optional_dict(result.get("data"))
        payload.errors = _normalize_errors(result.get("errors"))
        payload.extensions = _as_optional_dict(result.get("extensions"))
        payload.source = _get_source_id(result)
        payload.pending = [
            PendingResult(
                item["id"],
                list(item.get("path", [])),
                item.get("label"),
            )
            for item in result.get("pending") or ()
        ]
        payload.incremental = _normalize_incremental(result.get("incremental"))
        payload.completed = [
            CompletedResult(item["id"], _normalize_errors(item.get("errors")))
            for item in result.get("completed") or ()
        ]
        if "hasNext" in result:
            payload.declares_end = True
            payload.has_next = bool(result["hasNext"])
        elif "has_next" in result:
            payload.declares_end = True
            payload.has_next = bool(result["has_next"])
    else:
        payload.data = _as_optional_dict(getattr(result, "data", None))
        payload.errors = _normalize_errors(getattr(result, "errors", None))
        payload.extensions = _as_optional_dict(getattr(result, "extensions", None))
        payload.source = _get_source_id(getattr(result, "extensions", None))
        payload.pending = list(getattr(result, "pending", None) or ())
        payload.incremental = list(getattr(result, "incremental", None) or ())
        payload.completed = list(getattr(result, "completed", None) or ())
        # Result objects always declare the end of the response in their
        # has_next attribute, which is part of their formatted representation.
        payload.declares_end = True
        payload.has_next = bool(getattr(result, "has_next", True))

    payload.has_graphql_data = bool(
        payload.data is not None
        or payload.errors
        or payload.pending
        or payload.incremental
        or payload.completed
    )
    return payload


def _get_source_id(extensions: Any) -> str | None:
    """Get the source version id from the given extensions, if any."""
    if not isinstance(extensions, Mapping):
        return None
    source = extensions.get("source")
    if source is None:
        source = extensions.get("sourceId")
    if source is None:
        source = extensions.get("source_id")
    if source is None:
        source = extensions.get("dayClose")
    return source if isinstance(source, str) else None


def _as_optional_dict(value: Any) -> dict[str, Any] | None:
    """Return the given value if it is a mapping, or None."""
    return value if isinstance(value, dict) else None


def _normalize_errors(errors: Any) -> list[GraphQLError] | None:
    """Normalize GraphQL errors or formatted error mappings."""
    if not errors:
        return None
    normalized: list[GraphQLError] = []
    for error in errors:
        if isinstance(error, GraphQLError):
            normalized.append(error)
        else:
            normalized.append(
                GraphQLError(
                    error.get("message", ""),
                    path=error.get("path"),
                    extensions=error.get("extensions"),
                )
            )
    return normalized


def _normalize_incremental(incremental: Any) -> list[IncrementalResult]:
    """Normalize incremental result objects or formatted result mappings."""
    if not incremental:
        return []
    normalized: list[IncrementalResult] = []
    for item in incremental:
        if isinstance(item, (IncrementalDeferResult, IncrementalStreamResult)):
            normalized.append(item)
        elif "items" in item:
            normalized.append(
                IncrementalStreamResult(
                    items=list(item["items"]),
                    id=item["id"],
                    sub_path=item.get("subPath"),
                    errors=_normalize_errors(item.get("errors")),
                    extensions=item.get("extensions"),
                )
            )
        else:
            normalized.append(
                IncrementalDeferResult(
                    data=item.get("data") or {},
                    id=item["id"],
                    sub_path=item.get("subPath"),
                    errors=_normalize_errors(item.get("errors")),
                    extensions=item.get("extensions"),
                )
            )
    return normalized


def _merge_data(data: dict[str, Any], patch: Mapping[str, Any]) -> None:
    """Recursively merge the given patch into the data mapping.

    Mappings are merged, whereas all other values, including lists, replace the
    current value. This makes repeated delivery of an unchanged region
    idempotent instead of duplicating its contents.
    """
    for key, value in patch.items():
        current = data.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            _merge_data(current, value)
        else:
            data[key] = deepcopy(value)


def _error_key(error: GraphQLError) -> tuple[str, tuple[str | int, ...]]:
    """Get a key that identifies an error by its message and path."""
    return error.message, tuple(error.path or ())


async def accumulate_incremental_results(
    results: AsyncIterable[Any] | Iterable[Any],
) -> AsyncIterable[ExecutionResult]:
    """Accumulate a stream of incremental results into complete results.

    The given stream must contain all payloads of the response, including the
    initial payload and any keep-alive frames.

    :param results: An async or sync iterable of incremental results.
    :returns: An async iterable of complete execution results.

    >>> import asyncio
    >>> from graphql import accumulate_incremental_results
    >>> async def collect():
    ...     return [
    ...         result
    ...         async for result in accumulate_incremental_results(
    ...             [{"data": {"greeting": "Hello"}, "hasNext": False}]
    ...         )
    ...     ]
    >>> asyncio.run(collect())
    [ExecutionResult(data={'greeting': 'Hello'}, errors=None)]
    """
    accumulator = IncrementalResultAccumulator()
    async for result in _aiter(results):
        complete_result = accumulator.add(result)
        if complete_result is not None:
            yield complete_result


async def _aiter(values: AsyncIterable[Any] | Iterable[Any]) -> AsyncIterable[Any]:
    """Iterate over an async or a sync iterable."""
    if hasattr(values, "__aiter__"):
        async for value in values:
            yield value
    else:
        for value in values:
            yield value
