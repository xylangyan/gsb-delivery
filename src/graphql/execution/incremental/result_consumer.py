"""Consume incremental GraphQL results on the client side.

Incremental payload identifiers are only unique within a single operation.
Two operations may therefore both announce a pending result with the id ``"0"``,
at the same response path, while referring to completely different data.  The
consumer in this module keeps one state per operation, so a payload can only
update the operation that actually produced it.

The state also keeps response paths in their original response order.  A page
may sort the data for presentation, but that sort must not change where a
payload is applied; ownership is always determined by the response path, never
by the position of an item in a sorted view.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Collection, Iterator, Sequence
from copy import deepcopy
from typing import TYPE_CHECKING, Any, NamedTuple

from ...error import GraphQLError
from ...pyutils import Undefined
from ..types import (
    CompletedResult,
    ExecutionResult,
    ExperimentalIncrementalExecutionResults,
    IncrementalDeferResult,
    IncrementalStreamResult,
    InitialIncrementalExecutionResult,
    PendingResult,
    SubsequentIncrementalExecutionResult,
)

if TYPE_CHECKING:
    from ...pyutils import UndefinedType

__all__ = [
    "MISSING",
    "PENDING",
    "IncrementalResultConsumer",
    "IncrementalResultState",
    "IncrementalUpdate",
    "OperationState",
    "PageState",
    "Receipt",
    "ResultConsumer",
    "ResultState",
    "consume_incremental_result",
    "consume_incremental_results",
    "open_incremental_result_state",
    "open_page_state",
]


class _PendingValue:
    """Sentinel returned for a value that has been announced but not delivered."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "PENDING"

    def __bool__(self) -> bool:
        return False


PENDING = _PendingValue()
"""Sentinel marking a response position whose value is still pending."""

MISSING: UndefinedType = Undefined
"""Sentinel marking a response position that does not exist."""

PathKey = tuple[str | int, ...]
Path = list[str | int]

_ORDER_KEYS = (
    "id",
    "orderId",
    "order_id",
    "orderNumber",
    "order_number",
    "number",
    "code",
)


class Receipt(NamedTuple):
    """The position of an update inside the received result.

    ``payload_index`` is ``0`` for the initial result and counts subsequent
    payloads from ``1``.  ``incremental_index`` is the position inside that
    payload's ``incremental`` list, or ``None`` for data outside that list.
    ``field`` identifies the kind of update that carried it.

    >>> Receipt(1, 0, "defer")
    Receipt(payload_index=1, incremental_index=0, field='defer')
    """

    payload_index: int
    """Number of the received payload, counting from zero."""
    incremental_index: int | None = None
    """Position inside the payload's ``incremental`` list, if any."""
    field: str = "incremental"
    """Kind of update that carried the received data."""


class IncrementalUpdate:
    """A single effective update to an incremental result.

    An update records where the data came from as well as where it was applied.
    ``operation_id`` and ``path`` identify the owning operation and the original
    response path.  ``payload_index`` and ``incremental_index`` identify the
    received payload that carried the update: the initial result has payload
    index ``0``, subsequent payloads are numbered from ``1``, and
    ``incremental_index`` is the position inside that payload's ``incremental``
    list (or ``None`` for data outside that list).

    :param operation_id: Identifier of the operation that produced the payload.
    :param path: Absolute response path where the update was applied.
    :param applied_path: Path where the update was written after resolving the
        order that owns the response position.
    :param sub_path: Path relative to the pending result, if the payload had one.
    :param order_id: Stable order identifier at or above the updated path.
    :param payload_index: Index of the received payload that carried the update.
    :param incremental_index: Index inside the payload's ``incremental`` list.
    :param kind: Kind of update (``"defer"``, ``"stream"``, or ``"error"``).
    :param payload: The received incremental payload object.
    :param data: The data carried by the update.
    :param errors: The errors carried by the update.
    :param applied: Whether the update could be applied to this operation.

    >>> from graphql import IncrementalUpdate
    >>> update = IncrementalUpdate("A", ["orders", 0], order_id="A")
    >>> update.path, update.order_id, update.receipt.field
    (['orders', 0], 'A', 'defer')
    """

    __slots__ = (
        "applied",
        "applied_path",
        "data",
        "errors",
        "incremental_index",
        "kind",
        "operation_id",
        "order_id",
        "path",
        "payload",
        "payload_index",
        "sub_path",
    )

    operation_id: str
    """Identifier of the operation that produced the update."""
    path: Path
    """Original response path where the update belongs."""
    applied_path: Path
    """Path where the update was actually written."""
    sub_path: Path | None
    """Path relative to the pending result, if the payload had one."""
    order_id: str | int | None
    """Stable order identifier at or above the updated path."""
    payload_index: int
    """Number of the received payload that carried the update."""
    incremental_index: int | None
    """Position inside the received payload's ``incremental`` list."""
    kind: str
    """Kind of update that produced this record."""
    payload: Any
    """The received payload object that carried the update."""
    data: dict[str, Any] | None
    """The data carried by the update."""
    errors: list[GraphQLError] | None
    """The errors carried by the update."""
    applied: bool
    """Whether the update could be applied to this operation."""

    def __init__(
        self,
        operation_id: str,
        path: Sequence[str | int],
        *,
        applied_path: Sequence[str | int] | None = None,
        sub_path: Sequence[str | int] | None = None,
        order_id: str | int | None = None,
        payload_index: int = 0,
        incremental_index: int | None = None,
        kind: str = "defer",
        payload: Any = None,
        data: dict[str, Any] | None = None,
        errors: list[GraphQLError] | None = None,
        applied: bool = True,
    ) -> None:
        self.operation_id = operation_id
        self.path = list(path)
        self.applied_path = list(path) if applied_path is None else list(applied_path)
        self.sub_path = None if sub_path is None else list(sub_path)
        self.order_id = order_id
        self.payload_index = payload_index
        self.incremental_index = incremental_index
        self.kind = kind
        self.payload = payload
        self.data = data
        self.errors = errors
        self.applied = applied

    @property
    def operation(self) -> str:
        """Alias for :attr:`operation_id`.

        :meta private:
        """
        return self.operation_id

    @property
    def response_path(self) -> Path:
        """Get the original response path as a new list.

        :meta private:
        """
        return list(self.path)

    @property
    def location(self) -> Path:
        """Get the path where the update was actually applied.

        :meta private:
        """
        return list(self.applied_path)

    @property
    def order(self) -> str | int | None:
        """Alias for :attr:`order_id`.

        :meta private:
        """
        return self.order_id

    @property
    def item(self) -> str | int | None:
        """Alias for :attr:`order_id`.

        :meta private:
        """
        return self.order_id

    @property
    def receipt(self) -> Receipt:
        """Get the position of the received payload that carried this update.

        :meta private:
        """
        return Receipt(self.payload_index, self.incremental_index, self.kind)

    @property
    def received(self) -> Any:
        """Get the received payload object that carried this update.

        :meta private:
        """
        return self.payload

    @property
    def receipt_path(self) -> tuple[int, int | None]:
        """Alias for :attr:`Receipt.payload_index` and ``incremental_index``.

        :meta private:
        """
        return self.payload_index, self.incremental_index

    @property
    def receipt_index(self) -> tuple[int, int | None]:
        """Alias for :attr:`receipt_path`.

        :meta private:
        """
        return self.receipt_path

    @property
    def source(self) -> tuple[int, int | None]:
        """Alias for :attr:`receipt_path`.

        :meta private:
        """
        return self.receipt_path

    def to_dict(self) -> dict[str, Any]:
        """Get a JSON-friendly representation of the update.

        :meta private:
        """
        return {
            "operation": self.operation_id,
            "path": self.response_path,
            "appliedPath": self.location,
            "subPath": None if self.sub_path is None else list(self.sub_path),
            "order": self.order_id,
            "receipt": self.receipt,
            "kind": self.kind,
            "applied": self.applied,
        }

    def __repr__(self) -> str:
        name = self.__class__.__name__
        args = [
            f"operation_id={self.operation_id!r}",
            f"path={self.path!r}",
        ]
        if self.order_id is not None:
            args.append(f"order_id={self.order_id!r}")
        if self.incremental_index is not None:
            args.append(f"receipt=({self.payload_index}, {self.incremental_index})")
        else:
            args.append(f"payload_index={self.payload_index}")
        return f"{name}({', '.join(args)})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, self.__class__):
            return all(
                getattr(self, name) == getattr(other, name) for name in self.__slots__
            )
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(
            (
                self.operation_id,
                tuple(self.path),
                None if self.sub_path is None else tuple(self.sub_path),
                self.order_id,
                self.payload_index,
                self.incremental_index,
                self.kind,
            )
        )


class IncrementalResultState:
    """The open incremental result state for one operation.

    Each state owns its own pending identifiers, data, errors, and update log.
    Identifiers are therefore never shared with another operation, even when
    both operations use the same pending id.

    :param operation_id: Identifier of the operation represented by this state.

    >>> from graphql.execution.incremental import IncrementalResultState
    >>> state = IncrementalResultState("A")
    >>> state.apply({"data": {"orders": []}, "hasNext": False})
    []
    >>> state.data
    {'orders': []}
    """

    operation_id: str
    """Identifier of the operation represented by this state."""
    data: dict[str, Any] | None
    """The data received so far for this operation."""
    extensions: dict[str, Any]
    """Extension fields received for this operation."""
    errors: list[GraphQLError]
    """The errors received for this operation."""
    updates: list[IncrementalUpdate]
    """The effective updates applied to this operation."""
    events: list[IncrementalUpdate]
    """All payload events observed for this operation."""
    orphaned: list[IncrementalUpdate]
    """Payloads whose pending id was not announced by this operation."""

    def __init__(self, operation_id: str) -> None:
        self.operation_id = operation_id
        self.data = None
        self.extensions = {}
        self.errors = []
        self.errors_by_path: dict[PathKey, list[GraphQLError]] = {}
        self.updates = []
        self.events = []
        self.orphaned = []
        self._pending: dict[str, PendingResult] = {}
        self._pending_order: list[str] = []
        self._path_owners: dict[PathKey, str | int | None] = {}
        self._owner_paths: dict[str | int, Path] = {}
        self._stream_cursors: dict[str, int] = {}
        self._payload_index = 0
        self._has_next = False
        self._initialized = False
        self._closed = False
        self._finished = False
        self._original_result: ExecutionResult | None = None

    @property
    def closed(self) -> bool:
        """Whether this page state has been explicitly closed.

        :meta private:
        """
        return self._closed

    @property
    def finished(self) -> bool:
        """Whether the server announced that no more payloads will follow.

        :meta private:
        """
        return self._finished

    @property
    def is_open(self) -> bool:
        """Whether this state still accepts updates.

        :meta private:
        """
        return not self._closed and not self._finished

    @property
    def has_next(self) -> bool:
        """Whether more incremental payloads are expected.

        :meta private:
        """
        return self._has_next

    @property
    def initialized(self) -> bool:
        """Whether an initial result has been applied.

        :meta private:
        """
        return self._initialized

    @property
    def original_result(self) -> ExecutionResult | None:
        """Get the original non-incremental result, if this was a normal query.

        :meta private:
        """
        return self._original_result

    @property
    def pending(self) -> list[PendingResult]:
        """Get the still pending incremental payloads in announcement order.

        :meta private:
        """
        return [self._pending[id_] for id_ in self._pending_order]

    @property
    def pending_by_id(self) -> dict[str, PendingResult]:
        """Get the still pending incremental payloads keyed by id.

        :meta private:
        """
        return dict(self._pending)

    @property
    def pending_ids(self) -> list[str]:
        """Get the ids of the still pending incremental payloads.

        :meta private:
        """
        return list(self._pending_order)

    @property
    def pending_paths(self) -> list[Path]:
        """Get the response paths of the still pending incremental payloads.

        :meta private:
        """
        return [list(pending.path) for pending in self.pending]

    @property
    def completed_ids(self) -> list[str]:
        """Get the ids of incremental payloads that have completed.

        :meta private:
        """
        completed: list[str] = []
        for event in self.events:
            if event.kind == "completed" and event.payload is not None:
                id_ = getattr(event.payload, "id", None)
                if id_ is not None and id_ not in completed:
                    completed.append(id_)
        return completed

    @property
    def result(self) -> ExecutionResult:
        """Get the current result as an ordinary execution result.

        :meta private:
        """
        return ExecutionResult(
            self.data,
            list(self.errors) or None,
            self.extensions or None,
        )

    @property
    def execution_result(self) -> ExecutionResult:
        """Alias for :attr:`result`.

        :meta private:
        """
        return self.result

    def __getitem__(self, path: str | int | Sequence[str | int]) -> Any:
        return self.get(path)

    def __contains__(self, path: object) -> bool:
        if not isinstance(path, (str, int, list, tuple)):
            return False
        return self.get(path) is not MISSING  # type: ignore[arg-type]

    def __repr__(self) -> str:
        name = self.__class__.__name__
        return (
            f"{name}(operation_id={self.operation_id!r},"
            f" data={self.data!r}, pending={self.pending_paths!r},"
            f" closed={self.closed!r}, finished={self.finished!r})"
        )

    def close(self) -> None:
        """Close this page state.

        Payloads received after closing are ignored for this state.  Other page
        states are not affected.
        :meta private:

        """
        self._closed = True

    def reopen(self) -> IncrementalResultState:
        """Reopen a finished but not explicitly closed page state.

        :meta private:
        """
        if not self._closed:
            self._finished = False
        return self

    def get(self, path: str | int | Sequence[str | int]) -> Any:
        """Get the value at the given response path.

        A position that has been announced by a pending result but not yet
        delivered returns the :data:`PENDING` sentinel.  A position that does not
        exist returns :data:`MISSING`.
        :meta private:

        """
        normalized = self._normalize_path(path)
        if self.data is not None:
            value = self._get_at_path(self.data, normalized)
            if value is not MISSING:
                return value
        if self.is_pending(normalized):
            return PENDING
        return MISSING

    def query(self, path: str | int | Sequence[str | int]) -> Any:
        """Alias for :meth:`get`, used by pages to query a response position.

        :meta private:
        """
        return self.get(path)

    def at(self, path: str | int | Sequence[str | int]) -> Any:
        """Alias for :meth:`get`.

        :meta private:
        """
        return self.get(path)

    def value_at(self, path: str | int | Sequence[str | int]) -> Any:
        """Alias for :meth:`get`.

        :meta private:
        """
        return self.get(path)

    def is_pending(self, path: str | int | Sequence[str | int]) -> bool:
        """Check whether the given path is at or below a pending result.

        :meta private:
        """
        normalized = self._normalize_path(path)
        if any(
            normalized[: len(pending_path)] == pending_path
            for pending_path in (
                tuple(pending.path) for pending in self._pending.values()
            )
        ):
            return True
        return any(
            normalized[: len(pending_path)] == pending_path
            for pending_path in (
                tuple(self._resolve_update_path(list(pending.path), None))
                for pending in self._pending.values()
            )
        )

    def pending_at(self, path: str | int | Sequence[str | int]) -> PendingResult | None:
        """Get the pending result responsible for the given path, if any.

        :meta private:
        """
        normalized = self._normalize_path(path)
        best: PendingResult | None = None
        best_length = -1
        for pending in self._pending.values():
            pending_path = tuple(pending.path)
            if (
                normalized[: len(pending_path)] == pending_path
                and len(pending_path) > best_length
            ):
                best = pending
                best_length = len(pending_path)
        return best

    def is_finished(self) -> bool:
        """Check whether no further payloads are expected for this operation.

        :meta private:
        """
        return self._finished

    def is_closed(self) -> bool:
        """Check whether this state was explicitly closed.

        :meta private:
        """
        return self._closed

    def errors_at(self, path: str | int | Sequence[str | int]) -> list[GraphQLError]:
        """Get the errors reported at or below the given response path.

        :meta private:
        """
        normalized = self._normalize_path(path)
        found: list[GraphQLError] = []
        for error in self.errors:
            error_path = tuple(error.path or ())
            if error_path[: len(normalized)] == normalized and error not in found:
                found.append(error)
        return found

    def errors_for_order(self, order_id: str | int) -> list[GraphQLError]:
        """Get the errors reported for one order identifier.

        :meta private:
        """
        path = self.path_of_order(order_id)
        return [] if path is None else self.errors_at(path)

    def path_of_order(self, order_id: str | int) -> Path | None:
        """Find the original response path of an order by its stable identifier.

        :meta private:
        """
        return self._find_order_path(self.data, (), order_id)

    def order_id_at(self, path: str | int | Sequence[str | int]) -> str | int | None:
        """Get the stable order identifier at or above the given response path.

        :meta private:
        """
        normalized = self._normalize_path(path)
        found = self._find_order_id(self.data, normalized)
        if found is None:
            for key in reversed(normalized):
                if isinstance(key, int):
                    return key
        return found

    def _resolve_update_path(
        self, path: Sequence[str | int], order_id: str | int | None
    ) -> Path:
        """Resolve an update to the order that owns the response position.

        The response path is authoritative even if the visible data has been
        reordered.  The order identifiers from the last response layout are
        recorded per response position, so the update is written to the order
        that was originally at that path, never to whatever now happens to be
        displayed there.
        :meta private:

        """
        resolved = list(path)
        if not resolved:
            return resolved
        owner = self._path_owners.get(tuple(resolved))
        if owner is None:
            owner = order_id
        if owner is None:
            return resolved
        found = self._find_order_path(self.data, (), owner)
        if found is None:
            return resolved
        original_path = self._owner_paths.get(owner)
        if (
            original_path is not None
            and resolved[: len(original_path)] == original_path
        ):
            return [*found, *resolved[len(original_path) :]]
        return found

    def _remember_owner(self, path: Sequence[str | int]) -> None:
        """Remember which order originally owned a response position.

        :meta private:
        """
        normalized = self._normalize_path(path)
        order_id = self._find_order_id(self.data, normalized)
        if order_id is None:
            return
        key = tuple(normalized)
        self._path_owners.setdefault(key, order_id)
        original_path = self._owner_paths.get(order_id)
        if original_path is None:
            owner_path = list(normalized)
            while owner_path:
                if self._find_order_id(self.data, owner_path) != order_id:
                    break
                owner_path.pop()
            self._owner_paths[order_id] = list(normalized[: len(owner_path) + 1])
        parent = list(normalized[:-1])
        while parent:
            parent_order = self._find_order_id(self.data, parent)
            if parent_order is not None:
                self._path_owners.setdefault(tuple(parent), parent_order)
                self._owner_paths.setdefault(parent_order, list(parent))
            parent.pop()

    def _record_order_owners(self, root: Any) -> None:
        """Record order identifiers for all paths in the initial data.

        :meta private:
        """
        if not isinstance(root, (dict, list)):
            return

        def walk(value: Any, path: Path) -> None:
            if isinstance(value, dict):
                for order_key in _ORDER_KEYS:
                    order_value = value.get(order_key)
                    if isinstance(order_value, (str, int)):
                        self._path_owners[tuple(path)] = order_value
                        self._owner_paths.setdefault(order_value, list(path))
                        break
                for key, child in value.items():
                    walk(child, [*path, key])
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    walk(child, [*path, index])

        walk(root, [])

    def apply(self, result: Any) -> list[IncrementalUpdate]:
        """Apply an initial or subsequent result to this state.

        :meta private:
        """
        return self.apply_result(result)

    def consume(self, result: Any) -> list[IncrementalUpdate]:
        """Alias for :meth:`apply_result`.

        :meta private:
        """
        return self.apply_result(result)

    def update(self, result: Any) -> list[IncrementalUpdate]:
        """Alias for :meth:`apply_result`.

        :meta private:
        """
        return self.apply_result(result)

    def apply_result(self, result: Any) -> list[IncrementalUpdate]:
        """Apply an initial or subsequent result to this state.

        Both the execution result objects and their formatted JSON
        dictionaries are accepted.  Updates are only applied to this state;
        pending ids are looked up exclusively in this operation.

        :param result: An execution result, an incremental result, or a
            formatted dictionary representing one.
        :returns: The effective updates produced by the result.
        :meta private:

        """
        if self._closed:
            return []
        if isinstance(result, ExperimentalIncrementalExecutionResults):
            return self.apply_initial(result.initial_result)
        if self._is_subsequent_result(result):
            return self.apply_subsequent(result)
        return self.apply_initial(result)

    def apply_initial_result(self, result: Any) -> list[IncrementalUpdate]:
        """Alias for :meth:`apply_initial`.

        :meta private:
        """
        return self.apply_initial(result)

    def apply_subsequent_result(self, result: Any) -> list[IncrementalUpdate]:
        """Alias for :meth:`apply_subsequent`.

        :meta private:
        """
        return self.apply_subsequent(result)

    def apply_initial(self, result: Any) -> list[IncrementalUpdate]:
        """Apply an initial result to this state.

        :meta private:
        """
        if self._closed:
            return []
        self._reset()
        self._initialized = True
        self._payload_index = 0
        self._has_next = bool(
            self._get_field(result, "has_next", "hasNext", default=False)
        )

        data = self._get_field(result, "data", default=None)
        self.data = None if data is None else deepcopy(data)
        self._path_owners = {}
        self._record_order_owners(self.data)
        extensions = self._get_field(result, "extensions", default=None)
        self.extensions = extensions if isinstance(extensions, dict) else {}
        self._add_errors(self._get_errors(result))
        if isinstance(result, ExecutionResult):
            self._original_result = result

        for raw_pending in self._get_field(result, "pending", default=None) or []:
            self._announce_pending(raw_pending, payload_index=0)

        if not self._has_next:
            self._finished = True

        self.events.append(
            IncrementalUpdate(
                self.operation_id,
                (),
                payload_index=0,
                kind="initial",
                payload=result,
                data=self.data,
            )
        )
        return []

    def apply_subsequent(self, result: Any) -> list[IncrementalUpdate]:
        """Apply a subsequent incremental result to this state.

        :meta private:
        """
        if self._closed or self._finished:
            return []
        if not self._initialized:
            self._initialized = True
        self._payload_index += 1
        payload_index = self._payload_index
        updates: list[IncrementalUpdate] = []

        for raw_pending in self._get_field(result, "pending", default=None) or []:
            self._announce_pending(raw_pending, payload_index=payload_index)

        for index, raw_incremental in enumerate(
            self._get_field(result, "incremental", default=None) or []
        ):
            self._apply_incremental(
                raw_incremental,
                payload_index=payload_index,
                incremental_index=index,
                updates=updates,
            )

        for raw_completed in self._get_field(result, "completed", default=None) or []:
            self._complete_pending(
                raw_completed, payload_index=payload_index, updates=updates
            )

        top_level_errors = self._get_errors(result)
        if top_level_errors:
            self._add_errors(top_level_errors)
            update = IncrementalUpdate(
                self.operation_id,
                (),
                payload_index=payload_index,
                kind="error",
                payload=result,
                errors=top_level_errors,
            )
            self.updates.append(update)
            updates.append(update)

        extensions = self._get_field(result, "extensions", default=None)
        if isinstance(extensions, dict):
            self.extensions.update(extensions)

        self._has_next = bool(
            self._get_field(result, "has_next", "hasNext", default=False)
        )
        if not self._has_next:
            self._finished = True

        self.events.append(
            IncrementalUpdate(
                self.operation_id,
                (),
                payload_index=payload_index,
                kind="subsequent",
                payload=result,
            )
        )
        return updates

    def _reset(self) -> None:
        self.data = None
        self.extensions: dict[str, Any] = {}
        self.errors = []
        self.errors_by_path = {}
        self.updates = []
        self.events = []
        self.orphaned = []
        self._pending = {}
        self._pending_order = []
        self._path_owners = {}
        self._owner_paths = {}
        self._stream_cursors = {}
        self._payload_index = 0
        self._has_next = False
        self._finished = False
        self._original_result = None

    def _announce_pending(self, raw_pending: Any, *, payload_index: int) -> None:
        pending = self._to_pending_result(raw_pending)
        id_ = pending.id
        if id_ not in self._pending:
            self._pending_order.append(id_)
        self._pending[id_] = pending
        self._remember_owner(pending.path)
        self.events.append(
            IncrementalUpdate(
                self.operation_id,
                pending.path,
                payload_index=payload_index,
                kind="pending",
                payload=pending,
            )
        )

    def _complete_pending(
        self,
        raw_completed: Any,
        *,
        payload_index: int,
        updates: list[IncrementalUpdate],
    ) -> None:
        completed = self._to_completed_result(raw_completed)
        id_ = completed.id
        pending = self._pending.pop(id_, None)
        if id_ in self._pending_order:
            self._pending_order.remove(id_)
        if pending is None:
            return

        errors = [
            self._locate_error(error, pending.path)
            for error in self._to_errors(completed.errors)
        ]
        self._add_errors(errors, pending.path)

        completed_order_id = self._path_owners.get(tuple(pending.path))
        if completed_order_id is None:
            completed_order_id = self.order_id_at(pending.path)
        update = IncrementalUpdate(
            self.operation_id,
            pending.path,
            applied_path=self._resolve_update_path(pending.path, completed_order_id),
            order_id=completed_order_id,
            payload_index=payload_index,
            kind="completed",
            payload=completed,
            errors=errors or None,
        )
        self.updates.append(update)
        updates.append(update)

    def _apply_incremental(
        self,
        raw_incremental: Any,
        *,
        payload_index: int,
        incremental_index: int,
        updates: list[IncrementalUpdate],
    ) -> None:
        if self._is_stream_result(raw_incremental):
            self._apply_stream(
                raw_incremental,
                payload_index=payload_index,
                incremental_index=incremental_index,
                updates=updates,
            )
        else:
            self._apply_defer(
                raw_incremental,
                payload_index=payload_index,
                incremental_index=incremental_index,
                updates=updates,
            )

    def _apply_defer(
        self,
        raw_result: Any,
        *,
        payload_index: int,
        incremental_index: int,
        updates: list[IncrementalUpdate],
    ) -> None:
        id_ = str(self._get_field(raw_result, "id"))
        pending = self._pending.get(id_)
        if pending is None:
            self._record_orphan(
                raw_result, payload_index, incremental_index, kind="defer"
            )
            return

        sub_path = self._get_field(raw_result, "sub_path", "subPath", default=None)
        path = [*pending.path, *(sub_path or [])]
        data = self._get_field(raw_result, "data", default=None)
        errors = [
            self._locate_error(error, path)
            for error in self._to_errors(self._get_field(raw_result, "errors"))
        ]

        order_id = self._path_owners.get(tuple(path))
        if order_id is None:
            order_id = self.order_id_at(path)
        applied_path = self._resolve_update_path(path, order_id)
        if data is not None:
            if self.data is None:
                self.data = {}
            self.data = self._set_value(self.data, applied_path, data)

        self._add_errors(errors, path)

        update = IncrementalUpdate(
            self.operation_id,
            path,
            applied_path=applied_path,
            sub_path=sub_path,
            order_id=order_id,
            payload_index=payload_index,
            incremental_index=incremental_index,
            kind="defer",
            payload=raw_result,
            data=data,
            errors=errors or None,
        )
        self.updates.append(update)
        updates.append(update)

    def _apply_stream(
        self,
        raw_result: Any,
        *,
        payload_index: int,
        incremental_index: int,
        updates: list[IncrementalUpdate],
    ) -> None:
        id_ = str(self._get_field(raw_result, "id"))
        pending = self._pending.get(id_)
        if pending is None:
            self._record_orphan(
                raw_result, payload_index, incremental_index, kind="stream"
            )
            return

        items = self._get_field(raw_result, "items", default=None) or []
        sub_path = self._get_field(raw_result, "sub_path", "subPath", default=None)
        if self.data is None:
            self.data = {}

        target = self._get_at_path(self.data, pending.path)
        if not isinstance(target, list):
            target = []
            self.data = self._set_value(self.data, pending.path, target)

        if sub_path:
            start = next((key for key in reversed(sub_path) if isinstance(key, int)), 0)
        else:
            start = self._stream_cursors.get(id_, len(target))

        errors = self._to_errors(self._get_field(raw_result, "errors"))
        errors_by_index: dict[int, list[GraphQLError]] = {}
        unattached: list[GraphQLError] = []
        pending_length = len(pending.path)
        for error in errors:
            error_path = tuple(error.path or ())
            if (
                len(error_path) > pending_length
                and error_path[:pending_length] == tuple(pending.path)
                and isinstance(error_path[pending_length], int)
            ):
                index = error_path[pending_length]
                errors_by_index.setdefault(index, []).append(error)
            else:
                unattached.append(error)

        for offset, item in enumerate(items):
            index = start + offset
            item_path = [*pending.path, index]
            self.data = self._set_value(self.data, item_path, item)
            item_errors = [
                self._locate_error(error, item_path)
                for error in errors_by_index.get(index, [])
            ]
            self._add_errors(item_errors, item_path)
            update = IncrementalUpdate(
                self.operation_id,
                item_path,
                order_id=self.order_id_at(item_path),
                payload_index=payload_index,
                incremental_index=incremental_index,
                kind="stream",
                payload=raw_result,
                data=item if isinstance(item, dict) else None,
                errors=item_errors or None,
            )
            self.updates.append(update)
            updates.append(update)

        self._stream_cursors[id_] = max(
            self._stream_cursors.get(id_, 0), start + len(items)
        )

        if unattached:
            located = [self._locate_error(error, pending.path) for error in unattached]
            self._add_errors(located, pending.path)
            update = IncrementalUpdate(
                self.operation_id,
                pending.path,
                order_id=self.order_id_at(pending.path),
                payload_index=payload_index,
                incremental_index=incremental_index,
                kind="error",
                payload=raw_result,
                errors=located,
            )
            self.updates.append(update)
            updates.append(update)

    def _record_orphan(
        self,
        raw_result: Any,
        payload_index: int,
        incremental_index: int,
        *,
        kind: str,
    ) -> None:
        update = IncrementalUpdate(
            self.operation_id,
            (),
            payload_index=payload_index,
            incremental_index=incremental_index,
            kind=kind,
            payload=raw_result,
            applied=False,
        )
        self.orphaned.append(update)
        self.events.append(update)

    def _add_errors(
        self, errors: Collection[GraphQLError], path: Sequence[str | int] = ()
    ) -> None:
        if not errors:
            return
        key = tuple(path)
        bucket = self.errors_by_path.setdefault(key, [])
        for error in errors:
            if error not in self.errors:
                self.errors.append(error)
            if error not in bucket:
                bucket.append(error)

    @staticmethod
    def _locate_error(
        error: GraphQLError, base_path: Sequence[str | int]
    ) -> GraphQLError:
        if not base_path:
            return error
        if not error.path:
            error_path: list[str | int] = list(base_path)
        elif tuple(error.path[: len(base_path)]) == tuple(base_path):
            return error
        elif len(base_path) > 1 and error.path[0] == base_path[-1]:
            error_path = [*base_path[:-1], *error.path]
        else:
            error_path = [*base_path, *error.path]
        return GraphQLError(
            error.message,
            nodes=error.nodes,
            source=error.source,
            positions=error.positions,
            path=error_path,
            original_error=error.original_error,
            extensions=error.extensions,
        )

    @classmethod
    def _to_pending_result(cls, value: Any) -> PendingResult:
        if isinstance(value, PendingResult):
            return value
        if isinstance(value, dict):
            return PendingResult(
                str(value.get("id")),
                list(value.get("path") or []),
                value.get("label"),
            )
        return PendingResult(
            str(value.id),
            list(getattr(value, "path", ()) or ()),
            getattr(value, "label", None),
        )

    @classmethod
    def _to_completed_result(cls, value: Any) -> CompletedResult:
        if isinstance(value, CompletedResult):
            return value
        if isinstance(value, dict):
            return CompletedResult(
                str(value.get("id")), cls._to_errors(value.get("errors"))
            )
        return CompletedResult(
            str(value.id), cls._to_errors(getattr(value, "errors", None))
        )

    @classmethod
    def _get_errors(cls, result: Any) -> list[GraphQLError]:
        return cls._to_errors(cls._get_field(result, "errors"))

    @classmethod
    def _to_errors(cls, value: Any) -> list[GraphQLError]:
        if not value:
            return []
        return [cls._to_graphql_error(error) for error in value]

    @staticmethod
    def _to_graphql_error(value: Any) -> GraphQLError:
        if isinstance(value, GraphQLError):
            return value
        if isinstance(value, dict):
            return GraphQLError(
                value.get("message", ""),
                path=value.get("path"),
                extensions=value.get("extensions"),
            )
        return GraphQLError(str(value))

    @staticmethod
    def _is_subsequent_result(result: Any) -> bool:
        if isinstance(result, (InitialIncrementalExecutionResult, ExecutionResult)):
            return False
        if isinstance(result, SubsequentIncrementalExecutionResult):
            return True
        if isinstance(result, dict):
            return "incremental" in result or "completed" in result
        return hasattr(result, "incremental") or hasattr(result, "completed")

    @staticmethod
    def _is_stream_result(result: Any) -> bool:
        if isinstance(result, IncrementalStreamResult):
            return True
        if isinstance(result, IncrementalDeferResult):
            return False
        if isinstance(result, dict):
            return "items" in result
        return hasattr(result, "items")

    @classmethod
    def _get_field(cls, value: Any, *names: str, default: Any = None) -> Any:
        for name in names:
            if isinstance(value, dict):
                if name in value:
                    return value[name]
            elif hasattr(value, name):
                return getattr(value, name)
        return default

    @staticmethod
    def _normalize_path(path: str | int | Sequence[str | int]) -> PathKey:
        if isinstance(path, (str, int)):
            return (path,)
        return tuple(path)

    @classmethod
    def _get_at_path(cls, root: Any, path: Sequence[str | int]) -> Any:
        value = root
        for key in path:
            if (isinstance(value, dict) and key in value) or (
                isinstance(value, list)
                and isinstance(key, int)
                and 0 <= key < len(value)
            ):
                value = value[key]
            else:
                return MISSING
        return value

    @classmethod
    def _set_value(cls, root: Any, path: Sequence[str | int], value: Any) -> Any:
        if not path:
            return cls._merge_value(root, value)
        key = path[0]
        rest = path[1:]
        if isinstance(key, int):
            items = list(root) if isinstance(root, list) else []
            while len(items) <= key:
                items.append(None)
            current = items[key]
            child = cls._empty(rest) if current is None else current
            items[key] = (
                cls._set_value(child, rest, value)
                if rest
                else cls._merge_value(child, value)
            )
            return items
        mapping = dict(root) if isinstance(root, dict) else {}
        child = mapping.get(key, cls._empty(rest))
        mapping[key] = (
            cls._set_value(child, rest, value)
            if rest
            else cls._merge_value(child, value)
        )
        return mapping

    @staticmethod
    def _empty(path: Sequence[str | int]) -> Any:
        return [] if path and isinstance(path[0], int) else {}

    @classmethod
    def _merge_value(cls, current: Any, value: Any) -> Any:
        if value is MISSING:
            return current
        if isinstance(current, dict) and isinstance(value, dict):
            result = dict(current)
            for key, item in value.items():
                result[key] = cls._merge_value(result.get(key, MISSING), item)
            return result
        if isinstance(current, list) and isinstance(value, list):
            result = list(current)
            for index, item in enumerate(value):
                while len(result) <= index:
                    result.append(None)
                result[index] = cls._merge_value(result[index], item)
            return result
        return deepcopy(value)

    @classmethod
    def _find_order_id(cls, root: Any, path: Sequence[str | int]) -> str | int | None:
        value = root
        found: str | int | None = None
        for key in path:
            if isinstance(value, dict):
                for order_key in _ORDER_KEYS:
                    order_value = value.get(order_key)
                    if isinstance(order_value, (str, int)):
                        found = order_value
                        break
                value = value.get(key, MISSING)
            elif isinstance(value, list) and isinstance(key, int) and key < len(value):
                value = value[key]
            else:
                return found
        if isinstance(value, dict):
            for order_key in _ORDER_KEYS:
                order_value = value.get(order_key)
                if isinstance(order_value, (str, int)):
                    return order_value
        return found

    @classmethod
    def _find_order_path(
        cls, root: Any, path: PathKey, order_id: str | int
    ) -> Path | None:
        if isinstance(root, dict):
            for order_key in _ORDER_KEYS:
                if root.get(order_key) == order_id:
                    return list(path)
            for key, value in root.items():
                found = cls._find_order_path(value, (*path, key), order_id)
                if found is not None:
                    return found
        elif isinstance(root, list):
            for index, value in enumerate(root):
                found = cls._find_order_path(value, (*path, index), order_id)
                if found is not None:
                    return found
        return None


class IncrementalResultConsumer:
    """Consume results for several operations with isolated page states.

    A single consumer can be shared by multiple pages.  Every page opens its own
    state, and every payload is routed to the state of the operation that
    produced it.  Pending ids are never compared across operations.

    >>> consumer = IncrementalResultConsumer()
    >>> page_a = consumer.open("A")
    >>> page_b = consumer.open("B")
    >>> page_a.operation_id, page_b.operation_id
    ('A', 'B')
    """

    def __init__(self) -> None:
        self._states: dict[str, IncrementalResultState] = {}

    @property
    def states(self) -> dict[str, IncrementalResultState]:
        """Get the open page states keyed by operation id.

        :meta private:
        """
        return dict(self._states)

    def __contains__(self, operation_id: object) -> bool:
        return operation_id in self._states

    def __getitem__(self, operation_id: str) -> IncrementalResultState:
        return self.state(operation_id)

    def __iter__(self) -> Iterator[str]:
        return iter(self._states)

    def __len__(self) -> int:
        return len(self._states)

    def open(
        self, operation_id: str, *, replace: bool = False
    ) -> IncrementalResultState:
        """Open and return the page state for the given operation.

        Opening an already open state returns the existing state.  A closed
        state is replaced.  Pass ``replace=True`` to explicitly reset a state.
        :meta private:

        """
        state = self._states.get(operation_id)
        if state is None or replace or state.closed:
            state = IncrementalResultState(operation_id)
            self._states[operation_id] = state
        return state

    def open_state(
        self, operation_id: str, *, replace: bool = False
    ) -> IncrementalResultState:
        """Alias for :meth:`open`.

        :meta private:
        """
        return self.open(operation_id, replace=replace)

    def state(self, operation_id: str) -> IncrementalResultState:
        """Get the page state for the given operation, opening it if needed.

        :meta private:
        """
        return self.open(operation_id)

    def page(self, operation_id: str) -> IncrementalResultState:
        """Alias for :meth:`state`.

        :meta private:
        """
        return self.state(operation_id)

    def get(self, operation_id: str) -> IncrementalResultState:
        """Alias for :meth:`state`.

        :meta private:
        """
        return self.state(operation_id)

    def consume(self, operation_id: Any, result: Any = None) -> IncrementalResultState:
        """Apply a result to the state of the operation that produced it.

        :param operation_id: Identifier of the operation the result belongs to.
            The two arguments may also be passed in reverse order.
        :param result: The initial or subsequent incremental result to consume.
        :returns: The updated page state.
        :meta private:

        """
        if not isinstance(operation_id, str) and isinstance(result, str):
            operation_id, result = result, operation_id
        operation_id = str(operation_id)
        state = self.open(operation_id)
        state.apply_result(result)
        return state

    def apply(self, operation_id: Any, result: Any = None) -> IncrementalResultState:
        """Alias for :meth:`consume`.

        :meta private:
        """
        return self.consume(operation_id, result)

    def consume_result(
        self, operation_id: Any, result: Any = None
    ) -> IncrementalResultState:
        """Alias for :meth:`consume`.

        :meta private:
        """
        return self.consume(operation_id, result)

    def apply_result(
        self, operation_id: Any, result: Any = None
    ) -> IncrementalResultState:
        """Alias for :meth:`consume`.

        :meta private:
        """
        return self.consume(operation_id, result)

    async def consume_stream(
        self, operation_id: str, results: Any
    ) -> IncrementalResultState:
        """Consume an initial result and all following incremental payloads.

        :meta private:
        """
        state = self.open(operation_id)
        if isinstance(results, ExperimentalIncrementalExecutionResults):
            state.apply_initial(results.initial_result)
            async for payload in results.subsequent_results:
                if not state.is_open:
                    break
                state.apply_subsequent(payload)
        elif isinstance(results, AsyncIterable):
            async for payload in results:
                if not state.is_open:
                    break
                state.apply_result(payload)
        else:
            state.apply_result(results)
        return state

    def close(self, operation_id: str) -> None:
        """Close the page state for one operation without affecting the others.

        :meta private:
        """
        state = self._states.get(operation_id)
        if state is not None:
            state.close()

    def discard(self, operation_id: str) -> IncrementalResultState | None:
        """Remove and return the page state for the given operation.

        :meta private:
        """
        return self._states.pop(operation_id, None)


ResultConsumer = IncrementalResultConsumer
ResultState = IncrementalResultState
OperationState = IncrementalResultState
PageState = IncrementalResultState


def open_incremental_result_state(
    operation_id: str,
    *,
    consumer: IncrementalResultConsumer | None = None,
) -> IncrementalResultState:
    """Open the incremental result state for one operation.

    :param operation_id: Identifier of the operation to open.
    :param consumer: Consumer that owns the state.  A new consumer is created
        when none is supplied.
    :returns: The open state for the operation.

    >>> open_incremental_result_state("A").operation_id
    'A'
    """
    if consumer is None:
        consumer = IncrementalResultConsumer()
    return consumer.open(operation_id)


def consume_incremental_result(
    operation_id: Any,
    result: Any = None,
    *,
    consumer: IncrementalResultConsumer | None = None,
) -> IncrementalResultState:
    """Apply a result to the state of the operation that produced it.

    :param operation_id: Identifier of the operation the result belongs to.
    :param result: The initial or subsequent incremental result to consume.
    :param consumer: Consumer that owns the state.  A new consumer is created
        when none is supplied.
    :returns: The updated state for the operation.

    >>> consume_incremental_result("A", {"data": {}, "hasNext": False}).data
    {}
    """
    if consumer is None:
        consumer = IncrementalResultConsumer()
    return consumer.consume(operation_id, result)


async def consume_incremental_results(
    operation_id: str,
    results: Any,
    *,
    consumer: IncrementalResultConsumer | None = None,
) -> IncrementalResultState:
    """Consume an initial result and all following incremental payloads.

    :param operation_id: Identifier of the operation the results belong to.
    :param results: An ``ExperimentalIncrementalExecutionResults`` object, an
        async iterable of payloads, or a single execution result.
    :param consumer: Consumer that owns the state.  A new consumer is created
        when none is supplied.
    :returns: The updated state for the operation.

    >>> import asyncio
    >>> from graphql import ExecutionResult
    >>> asyncio.run(
    ...     consume_incremental_results("A", ExecutionResult({"greeting": "Hello"}))
    ... ).data
    {'greeting': 'Hello'}
    """
    if consumer is None:
        consumer = IncrementalResultConsumer()
    return await consumer.consume_stream(operation_id, results)


open_page_state = open_incremental_result_state
"""Alias for :func:`open_incremental_result_state`."""
