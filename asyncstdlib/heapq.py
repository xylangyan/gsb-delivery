from __future__ import annotations
import asyncio
from typing import (
    Generic,
    AsyncIterator,
    Optional,
    Callable,
    Any,
    Union,
    Awaitable,
    overload,
)
import heapq as _heapq

from .builtins import enumerate as a_enumerate, zip as a_zip
from ._core import aiter, awaitify, ScopedIter, borrow
from ._typing import AnyIterable, ACloseable, LT, T, SupportsBool


class _KeyIter(Generic[LT]):
    __slots__ = ("head", "tail", "reverse", "head_key", "key")

    @overload
    def __init__(
        self,
        head: T,
        tail: AsyncIterator[T],
        reverse: bool,
        head_key: LT,
        key: Callable[[T], Awaitable[LT]],
    ) -> None: ...

    @overload
    def __init__(
        self, head: LT, tail: AsyncIterator[LT], reverse: bool, head_key: LT, key: None
    ) -> None: ...

    def __init__(
        self,
        head: Any,
        tail: AsyncIterator[Any],
        reverse: bool,
        head_key: LT,
        key: Any,
    ) -> None:
        self.head = head
        self.head_key = head_key
        self.tail = tail
        self.key = key
        self.reverse = reverse

    @overload
    @classmethod
    def from_iters(
        cls,
        iterables: "tuple[AnyIterable[T], ...]",
        reverse: bool,
        key: Callable[[T], Awaitable[LT]],
    ) -> "AsyncIterator[_KeyIter[LT]]": ...

    @overload
    @classmethod
    def from_iters(
        cls, iterables: "tuple[AnyIterable[LT], ...]", reverse: bool, key: None
    ) -> "AsyncIterator[_KeyIter[LT]]": ...

    @classmethod
    async def from_iters(
        cls,
        iterables: "tuple[AnyIterable[Any], ...]",
        reverse: bool,
        key: Optional[Callable[[Any], Any]],
    ) -> "AsyncIterator[_KeyIter[Any]]":
        for iterable in iterables:
            iterator = aiter(iterable)
            try:
                head = await iterator.__anext__()
            except StopAsyncIteration:
                pass
            else:
                head_key = await key(head) if key is not None else head
                yield cls(head, iterator, reverse, head_key, key)

    async def pull_head(self) -> bool:
        """
        Pull the next ``head`` element from the iterator and signal success
        """
        try:
            self.head = head = await self.tail.__anext__()
        except StopAsyncIteration:
            return False
        else:
            self.head_key = await self.key(head) if self.key is not None else head
            return True

    def __lt__(self, other: _KeyIter[LT]) -> SupportsBool:
        return (
            self.head_key < other.head_key
            if not self.reverse
            else other.head_key < self.head_key
        )

    # needed for tuple comparisons
    def __eq__(self, other: _KeyIter[LT]) -> bool:  # type: ignore[override]
        # try to respect full ordering interface...
        if self.head_key.__eq__ is not object.__eq__:
            return self.head_key == other.head_key
        # ...but fall back to just using the `<` operator required for sorting
        return not (self.head_key < other.head_key or other.head_key < self.head_key)


async def merge(
    *iterables: AnyIterable[Any],
    key: Optional[Callable[[Any], Any]] = None,
    reverse: bool = False,
) -> AsyncIterator[Any]:
    """
    Merge all pre-sorted (async) ``iterables`` into a single sorted iterator

    This works similar to ``sorted(chain(*iterables), key=key, reverse=reverse)`` but
    operates lazily: at any moment only one item of each iterable is stored for the
    comparison. This allows merging streams of pre-sorted items, such as timestamped
    records from multiple sources.

    The optional ``key`` argument specifies a one-argument (async) callable, which
    provides a substitute for determining the sort order of each item.
    The special value and default :py:data:`None` represents the identity function,
    comparing items directly.

    The default sort order is ascending, that is items with ``a < b`` imply ``a``
    is yielded before ``b``. Use ``reverse=True`` for descending sort order.
    The ``iterables`` must be pre-sorted in the same order.
    """
    a_key = awaitify(key) if key is not None else None
    # sortable iterators with position to ensure stable sort for ties
    iter_heap: "list[tuple[_KeyIter[Any], int]]" = [
        (itr, idx)
        async for idx, itr in a_enumerate(
            _KeyIter[Any].from_iters(iterables, reverse, a_key)
        )
    ]
    try:
        _heapq.heapify(iter_heap)
        # there are at least two iterators that need merging
        while len(iter_heap) > 1:
            while True:
                itr, idx = iter_heap[0]
                yield itr.head
                if await itr.pull_head():
                    _heapq.heapreplace(iter_heap, (itr, idx))
                else:
                    _heapq.heappop(iter_heap)
                    break
        # there is only one iterator left, no need for merging
        if iter_heap:
            itr, idx = iter_heap[0]
            yield itr.head
            async for item in itr.tail:
                yield item
    finally:
        for itr, _ in iter_heap:
            if isinstance(itr.tail, ACloseable):
                await itr.tail.aclose()


# ---------------------------------------------------------------------------
# Bound-aware, acknowledgement-tracked merge
# ---------------------------------------------------------------------------

_BOUND_UNSET: Any = object()

_ROUTE_NEW = "new"
_ROUTE_IDLE = "idle"
_ROUTE_READING = "reading"
_ROUTE_KEYING = "keying"
_ROUTE_READY = "ready"
_ROUTE_EXHAUSTED = "exhausted"
_ROUTE_ERROR = "error"
_ROUTE_CLOSED = "closed"


class _ReadyAwaitable:
    """Awaitable that is already completed, for synchronous ``ack`` calls."""

    __slots__ = ()

    def __await__(self) -> Any:
        return iter(())


class MergeTicket(Generic[T]):
    """A stable, numbered delivery of one merged item

    The same ticket with the same :attr:`seq` is returned again while the
    result has not been acknowledged. After :meth:`ReliableMerge.ack` the
    sequence number is never delivered a second time. Unpacking the ticket
    yields ``(seq, item)``.
    """

    __slots__ = ("seq", "item", "source", "key")

    def __init__(self, seq: int, item: T, source: int, key: Any) -> None:
        self.seq = seq
        self.item = item
        self.source = source
        self.key = key

    @property
    def value(self) -> T:
        """The delivered item (alias of :attr:`item`)."""
        return self.item

    @property
    def number(self) -> int:
        """The stable sequence number (alias of :attr:`seq`)."""
        return self.seq

    @property
    def id(self) -> int:
        """The stable sequence number (alias of :attr:`seq`)."""
        return self.seq

    def __getitem__(self, index: int) -> Any:
        if index == 0:
            return self.seq
        if index == 1:
            return self.item
        if index == 2:
            return self.source
        raise IndexError("MergeTicket indices are 0 (seq), 1 (item), 2 (source)")

    def __iter__(self) -> Any:
        yield self.seq
        yield self.item

    def __repr__(self) -> str:
        return (
            f"MergeTicket(seq={self.seq!r}, source={self.source!r}, "
            f"item={self.item!r})"
        )


class MergeRoute(Generic[T]):
    """One registered source (a route) of a :class:`ReliableMerge`

    A route wraps an (async) iterable whose items are pre-sorted for the
    merge order. ``bound`` optionally declares the signed boundary of the
    route's next key before its head key is known:

    * for ascending merges (``reverse=False``) it is an inclusive lower
      bound, so the next key satisfies ``bound <= key``;
    * for descending merges (``reverse=True``) it is an inclusive upper
      bound, so the next key satisfies ``key <= bound``.

    The boundary is either a fixed value or a zero-argument (async)
    callable evaluated once per head. ``owned`` marks whether the merge
    closes the underlying iterator on :meth:`ReliableMerge.aclose`; pass
    ``owned=False`` for iterators borrowed from an upstream owner.
    """

    __slots__ = (
        "iterable",
        "key_func",
        "bound_provider",
        "owned",
        "name",
        "index",
        "iterator",
        "state",
        "item",
        "key",
        "bound",
        "worker",
        "consumed",
        "read_calls",
        "item_count",
        "key_calls",
        "key_completions",
        "error",
    )

    def __init__(
        self,
        iterable: AnyIterable[T],
        *,
        key: Optional[Callable[[T], Any]] = None,
        bound: Any = _BOUND_UNSET,
        lower_bound: Any = _BOUND_UNSET,
        upper_bound: Any = _BOUND_UNSET,
        owned: bool = True,
        name: Optional[str] = None,
    ) -> None:
        if lower_bound is not _BOUND_UNSET:
            if bound is not _BOUND_UNSET or upper_bound is not _BOUND_UNSET:
                raise ValueError(
                    "pass only one of bound, lower_bound or upper_bound"
                )
            bound = lower_bound
        elif upper_bound is not _BOUND_UNSET:
            if bound is not _BOUND_UNSET:
                raise ValueError(
                    "pass only one of bound, lower_bound or upper_bound"
                )
            bound = upper_bound
        self.iterable = iterable
        self.key_func: Optional[Callable[[T], Awaitable[Any]]] = (
            awaitify(key) if key is not None else None
        )
        self.bound_provider = bound
        self.owned = owned
        self.name = name
        self.index = -1
        self.iterator: Optional[AsyncIterator[T]] = None
        self.state = _ROUTE_NEW
        self.item: Optional[T] = None
        self.key: Any = None
        self.bound: Any = _BOUND_UNSET
        self.worker: Optional[asyncio.Task[None]] = None
        self.consumed: Optional[asyncio.Event] = None
        self.read_calls = 0
        self.item_count = 0
        self.key_calls = 0
        self.key_completions = 0
        self.error: Optional[BaseException] = None


class ReliableMerge(Generic[T]):
    """Bound-aware merge with stable delivery numbers and explicit acknowledgement

    This preserves the :func:`merge` ordering contract -- ascending or
    descending key order, with equal keys resolved by registration order --
    while allowing routes to stall while reading the next item, computing
    its key or reaching the end. A ready head is delivered as soon as the
    signed boundaries of all pending routes prove that no undelivered head
    can precede it; otherwise the fetch waits for the competing route.

    At most one head per route is held (fetched or in flight), and each
    key is computed once per head. Cancelling a :meth:`get` awaitable only
    abandons that wait; reads and key computations already started are
    supervised by the merger and remain the next available item. Results
    carry a stable :attr:`MergeTicket.seq`; an unacknowledged ticket is
    redelivered with the same number, and :meth:`ack` retires it exactly
    once. :meth:`aclose` waits for started actions to settle, closes owned
    iterators once and never closes borrowed ones.
    """

    __slots__ = (
        "_routes",
        "_reverse",
        "_wake",
        "_started",
        "_closing",
        "_close_task",
        "_pending",
        "_next_seq",
    )

    def __init__(
        self,
        *sources: Union[AnyIterable[T], MergeRoute[T]],
        key: Optional[Callable[[Any], Any]] = None,
        reverse: bool = False,
    ) -> None:
        key_func = awaitify(key) if key is not None else None
        source_list: list[Union[AnyIterable[T], MergeRoute[T]]] = list(sources)
        if (
            len(source_list) == 1
            and isinstance(source_list[0], (list, tuple))
            and all(isinstance(source, MergeRoute) for source in source_list[0])
        ):
            # Convenience: ReliableMerge([route_a, route_b, ...]).
            source_list = list(source_list[0])
        self._routes: list[MergeRoute[T]] = []
        for position, source in enumerate(source_list):
            route = source if isinstance(source, MergeRoute) else MergeRoute(source)
            route.index = position
            if route.key_func is None and key_func is not None:
                route.key_func = key_func
            self._routes.append(route)
        self._reverse = reverse
        self._wake = asyncio.Event()
        self._started = False
        self._closing = False
        self._close_task: Optional[asyncio.Task[None]] = None
        self._pending: Optional[MergeTicket[T]] = None
        self._next_seq = 1

    @property
    def routes(self) -> tuple[MergeRoute[T], ...]:
        """The registered routes in registration (tie-break) order."""
        return tuple(self._routes)

    async def start(self) -> None:
        """Start the per-route fetch/key workers; idempotent."""
        if self._started or self._closing:
            return
        loop = asyncio.get_running_loop()
        for route in self._routes:
            if route.iterator is None:
                route.iterator = aiter(route.iterable)
            route.consumed = asyncio.Event()
            route.worker = loop.create_task(self._route_worker(route))
        self._started = True

    async def get(self) -> MergeTicket[T]:
        """Return the next result as a stable-numbered ticket

        While a ticket is unacknowledged, every call returns that same
        ticket with the same sequence number. Cancelling the awaiting task
        only cancels the wait for a not-yet-selected result; the merger
        keeps running and retains any started source action.

        Raises :exc:`StopAsyncIteration` once every source is exhausted
        and no unacknowledged result remains.
        """
        await self.start()
        while True:
            if self._pending is not None:
                return self._pending
            if self._closing:
                raise RuntimeError("cannot fetch from a closed ReliableMerge")
            self._wake.clear()
            ticket = self._select()
            if ticket is not None:
                self._pending = ticket
                return ticket
            error = self._first_error()
            if error is not None:
                raise error
            if all(route.state == _ROUTE_EXHAUSTED for route in self._routes):
                raise StopAsyncIteration
            await self._wake.wait()

    def ack(self, ticket: Union[MergeTicket[T], int]) -> Awaitable[None]:
        """Acknowledge ``ticket`` or its sequence number

        The outstanding ticket is retired: its route may fetch the next
        head and the sequence number is never delivered again. The state
        transition takes effect immediately; the returned awaitable may be
        ``await`` ed in async callers. Acknowledging any other sequence
        raises :class:`RuntimeError`/:class:`ValueError`.
        """
        seq = ticket.seq if isinstance(ticket, MergeTicket) else ticket
        pending = self._pending
        if pending is None:
            raise RuntimeError(
                f"cannot acknowledge seq {seq}: no unacknowledged result"
            )
        if pending.seq != seq:
            raise ValueError(
                f"seq {seq} is not the outstanding result "
                f"(pending seq {pending.seq})"
            )
        self._pending = None
        route = self._routes[pending.source]
        # Mark the delivered head consumed at once so selection never
        # re-selects it while the route worker notices the acknowledgement.
        route.item = None
        route.key = None
        route.bound = _BOUND_UNSET
        route.state = _ROUTE_IDLE
        if route.consumed is not None:
            route.consumed.set()
        self._wake.set()
        return _ReadyAwaitable()

    async def aclose(self) -> None:
        """Close the merger and its owned inputs

        Already started read/key actions are allowed to settle first;
        each owned iterator is then closed exactly once. Borrowed
        iterators are not closed. This is idempotent and safe to await
        repeatedly; concurrent callers share the same close completion.
        """
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._aclose())
        await self._close_task

    async def _aclose(self) -> None:
        self._closing = True
        self._wake.set()
        for route in self._routes:
            if route.consumed is not None:
                route.consumed.set()
        workers = [route.worker for route in self._routes if route.worker is not None]
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        for route in self._routes:
            if route.owned:
                iterator = route.iterator
                if iterator is None:
                    iterator = aiter(route.iterable)
                aclose = getattr(iterator, "aclose", None)
                if callable(aclose):
                    await aclose()
            route.state = _ROUTE_CLOSED
        self._wake.set()

    def _select(self) -> Optional[MergeTicket[T]]:
        best: Optional[MergeRoute[T]] = None
        for route in self._routes:
            if route.state != _ROUTE_READY:
                continue
            if best is None or self._precedes(
                route.key, route.index, best.key, best.index
            ):
                best = route
        if best is None:
            return None
        for other in self._routes:
            if other is best or other.state in (
                _ROUTE_EXHAUSTED,
                _ROUTE_ERROR,
                _ROUTE_CLOSED,
            ):
                continue
            if other.state == _ROUTE_READY:
                competitor_key = other.key
            elif other.bound is not _BOUND_UNSET:
                # The signed bound constrains the pending head: inclusive
                # lower bound ascending, inclusive upper bound descending.
                competitor_key = other.bound
            else:
                # An undelivered head with no usable bound could still
                # precede the candidate, so delivery is not provable.
                return None
            if not self._precedes(best.key, best.index, competitor_key, other.index):
                return None
        assert best.item is not None
        ticket = MergeTicket(self._next_seq, best.item, best.index, best.key)
        self._next_seq += 1
        return ticket

    def _precedes(
        self,
        key_i: Any,
        index_i: int,
        key_j: Any,
        index_j: int,
    ) -> bool:
        """Whether ``(key_i, index_i)`` is merged before ``(key_j, index_j)``

        Mirrors the :class:`_KeyIter` comparison direction and the
        registration-index tie break of the ``(iterator, index)`` heap
        entries used by :func:`merge`.
        """
        if not self._reverse:
            if key_i < key_j:
                return True
            if key_j < key_i:
                return False
            return index_i < index_j
        if key_j < key_i:
            return True
        if key_i < key_j:
            return False
        return index_i < index_j

    def _first_error(self) -> Optional[BaseException]:
        for route in self._routes:
            if route.error is not None:
                return route.error
        return None

    async def _resolve_bound(self, provider: Any) -> Any:
        if provider is _BOUND_UNSET or provider is None:
            return _BOUND_UNSET
        if not callable(provider):
            return provider
        resolved = provider()
        if hasattr(resolved, "__await__"):
            resolved = await resolved
        return resolved

    async def _route_worker(self, route: MergeRoute[T]) -> None:
        try:
            while not self._closing:
                route.bound = await self._resolve_bound(route.bound_provider)
                route.state = _ROUTE_READING
                assert route.iterator is not None
                route.read_calls += 1
                try:
                    item = await route.iterator.__anext__()
                except StopAsyncIteration:
                    route.state = _ROUTE_EXHAUSTED
                    route.bound = _BOUND_UNSET
                    self._wake.set()
                    return
                except BaseException as exc:
                    route.error = exc
                    route.state = _ROUTE_ERROR
                    self._wake.set()
                    return
                route.item_count += 1
                route.item = item
                if route.key_func is None:
                    route.key = item
                else:
                    route.state = _ROUTE_KEYING
                    route.key_calls += 1
                    route.key = await route.key_func(item)
                    route.key_completions += 1
                route.state = _ROUTE_READY
                self._wake.set()
                assert route.consumed is not None
                await route.consumed.wait()
                route.consumed.clear()
                route.item = None
                route.key = None
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # surface unexpected worker failure via get()
            route.error = exc
            route.state = _ROUTE_ERROR
            self._wake.set()

    def __aiter__(self) -> "ReliableMerge[T]":
        return self

    async def __anext__(self) -> MergeTicket[T]:
        return await self.get()

    receive = get
    fetch = get
    next = get
    confirm = ack
    acknowledge = ack
    close = aclose


BoundedMerge = ReliableMerge
TrackedMerge = ReliableMerge
AckMerge = ReliableMerge
bounded_merge = ReliableMerge
reliable_merge = ReliableMerge


class ReverseLT(Generic[LT]):
    """Helper to reverse ``a < b`` ordering"""

    __slots__ = ("key",)

    def __init__(self, key: LT):
        self.key = key

    def __lt__(self, other: ReverseLT[LT]) -> bool:
        return bool(other.key < self.key)


# Python's heapq provides a *min*-heap
# When finding the n largest items, heapq tracks the *minimum* item still large enough.
# In other words, during search we maintain opposite sort order than what is requested.
# We turn the min-heap into a max-sort in the end.
async def _largest(
    iterable: AnyIterable[T],
    n: int,
    key: Callable[[T], Awaitable[LT]],
    reverse: bool,
) -> "list[T]":
    ordered: Callable[[LT], LT] = ReverseLT if reverse else lambda x: x  # type: ignore
    async with ScopedIter(iterable) as iterator:
        # assign an ordering to items to solve ties
        order_sign = -1 if reverse else 1
        n_heap = [
            (ordered(await key(item)), index * order_sign, item)
            async for index, item in a_zip(range(n), borrow(iterator))
        ]
        if not n_heap:
            return []
        _heapq.heapify(n_heap)
        worst_key = n_heap[0][0]
        next_index = n * order_sign
        async for item in iterator:
            item_key = ordered(await key(item))
            if worst_key < item_key:
                _heapq.heapreplace(n_heap, (item_key, next_index, item))
                worst_key = n_heap[0][0]
                next_index += 1 * order_sign
        n_heap.sort(reverse=True)
    return [item for _, _, item in n_heap]


async def _identity(x: T) -> T:
    return x


async def nlargest(
    iterable: AnyIterable[T],
    n: int,
    key: Optional[Callable[[Any], Awaitable[Any]]] = None,
) -> "list[T]":
    """
    Return a sorted list of the ``n`` largest elements from the (async) iterable

    The optional ``key`` argument specifies a one-argument (async) callable, which
    provides a substitute for determining the sort order of each item.
    The special value and default :py:data:`None` represents the identity functions,
    comparing items directly.

    The result is equivalent to ``sorted(iterable, key=key, reverse=True)[:n]``,
    but ``iterable`` is consumed lazily and items are discarded eagerly.
    """
    a_key: Callable[[Any], Awaitable[Any]] = (
        awaitify(key) if key is not None else _identity  # type: ignore
    )
    return await _largest(iterable=iterable, n=n, key=a_key, reverse=False)


async def nsmallest(
    iterable: AnyIterable[T],
    n: int,
    key: Optional[Callable[[Any], Awaitable[Any]]] = None,
) -> "list[T]":
    """
    Return a sorted list of the ``n`` smallest elements from the (async) iterable

    Provides the reverse functionality to :py:func:`~.nlargest`.
    """
    a_key: Callable[[Any], Awaitable[Any]] = (
        awaitify(key) if key is not None else _identity  # type: ignore
    )
    return await _largest(iterable=iterable, n=n, key=a_key, reverse=True)
