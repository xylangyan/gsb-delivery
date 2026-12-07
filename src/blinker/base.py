from __future__ import annotations

import collections.abc as c
import contextvars
import sys
import threading
import typing as t
import weakref
from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property
from inspect import iscoroutinefunction

from ._utilities import make_id
from ._utilities import make_ref
from ._utilities import Symbol

F = t.TypeVar("F", bound=c.Callable[..., t.Any])

ANY = Symbol("ANY")
"""Symbol for "any sender"."""

ANY_ID = 0

#: Per-context, per-signal stack of open mute zones. Keyed by the signal's id so
#: that muting one signal never silences a different signal in the same context.
#: A send is muted only while one of the zones in its own signal's stack is
#: still open globally, which keeps the silence local to the receiver (and the
#: tasks or threads it spawns) instead of muting the whole signal globally.
_mute_stacks: contextvars.ContextVar[dict[int, list[int]] | None] = (
    contextvars.ContextVar("blinker_mute_stacks", default=None)
)
#: The ids of mute blocks that have been entered but not yet exited. A zone id
#: copied into another task's context stops muting as soon as its owning block
#: exits, even if the id lingers in the copied stack.
_live_mute_ids: set[int] = set()
_mute_counter = 0
_mute_counter_lock = threading.Lock()


def _new_mute_id() -> int:
    global _mute_counter

    with _mute_counter_lock:
        _mute_counter += 1
        return _mute_counter


def _signal_is_muted(signal_id: int) -> bool:
    """Whether a send to one signal is silenced in the current context."""
    stacks = _mute_stacks.get()

    if not stacks:
        return False

    stack = stacks.get(signal_id)

    if not stack:
        return False

    return any(mute_id in _live_mute_ids for mute_id in stack)


class ReceiptError(Exception):
    """Raised when a :class:`Receipt` cannot be resumed because a receiver
    registration it previously relied on has been replaced or removed.
    """


class Receipt:
    """A deferred, resumable send captured on a work order.

    A receipt records everything needed to replay one :meth:`Signal.send` or
    :meth:`Signal.send_async` call later, possibly from another task or thread.
    It has one of three modes, fixed when the order is opened:

    ``"drill"``
        The order was opened as a drill (``muted=True``, or inside an active
        :meth:`Signal.muted` block without an explicit mode). Executing it
        never dispatches to receivers and never writes, even after the drill
        has ended; it simply returns the results collected so far.

    ``"real"``
        The order was opened with ``muted=False``. Executing it always
        dispatches to the receivers and returns their actual values, even when
        it is run from inside another drill block. A normal send made from
        within one of its receivers still follows the live drill state of that
        execution context rather than borrowing the real order's mode.

    ``"live"``
        The order was opened with ``muted=None`` outside any drill block. Each
        execution follows the live mute state of its own context, exactly like
        an ordinary send.

    Each execution is bound to the receiver registrations (connections and
    their generation) present when the order first runs. If a receiver fails,
    the order keeps only the return values already produced and can be resumed
    with the same ticket: receivers that already succeeded are never called
    again, receivers connected after the order opened never join it, and a
    pending registration that was disconnected (or disconnected and
    reconnected) fails with :class:`ReceiptError` instead of being silently
    substituted by the new connection.
    """

    def __init__(
        self,
        signal: Signal,
        sender: t.Any | None,
        kwargs: dict[str, t.Any],
        *,
        async_send: bool,
        mode: str,
    ) -> None:
        self.signal = signal
        self.sender = sender
        self.kwargs = kwargs
        self.async_send = async_send
        self.mode = mode
        self.drill = mode == "drill"
        self.results: list[tuple[c.Callable[..., t.Any], t.Any]] = []
        self._done: set[c.Hashable] = set()
        self._registry: dict[c.Hashable, dict[c.Hashable, int]] = {}

    def _is_muted_now(self) -> bool:
        if self.mode == "drill":
            return True

        if self.mode == "real":
            return False

        return _signal_is_muted(id(self.signal))

    def _validate_registrations(self) -> None:
        """Check that every registration still owed a return is unchanged.

        Done receivers are left untouched. A pending registration that was
        disconnected (or disconnected and reconnected) fails rather than being
        silently substituted by a replacement connection.
        """
        for receiver_id, recorded in self._registry.items():
            if receiver_id in self._done:
                continue

            if receiver_id not in self.signal.receivers:
                raise ReceiptError(
                    "A receiver registration recorded on this work order is no "
                    "longer connected; reconnect it before resuming the order."
                )

            for sender_id, generation in recorded.items():
                current = self.signal._connection_generation.get(
                    (receiver_id, sender_id)
                )

                if current != generation:
                    raise ReceiptError(
                        "The receiver registration recorded on this work order "
                        "has been replaced; the new connection cannot take over "
                        "the original order."
                    )

    def _registered_pending_receivers(self) -> list[c.Callable[..., t.Any]]:
        """Resolve live receivers that belong to this order and have not run."""
        registered = set(self._registry)
        return [
            receiver
            for receiver in self.signal.receivers_for(self.sender)
            if make_id(receiver) in registered and make_id(receiver) not in self._done
        ]

    def send(
        self,
        *,
        _async_wrapper: c.Callable[
            [c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]], c.Callable[..., t.Any]
        ]
        | None = None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Execute (or resume) the work order synchronously.

        ``_async_wrapper`` is applied to coroutine receivers, matching
        :meth:`Signal.send`.
        """
        if self._is_muted_now():
            return list(self.results)

        if self._registry:
            self._validate_registrations()
            receivers = self._registered_pending_receivers()

            if not receivers:
                # A completed order is sealed against later connections.
                return list(self.results)
        else:
            receivers = list(self.signal.receivers_for(self.sender))
            self._registry = self.signal._snapshot_generations(receivers, self.sender)

        return self.signal._run_receipt_sync(self, receivers, _async_wrapper)

    async def send_async(
        self,
        *,
        _sync_wrapper: c.Callable[
            [c.Callable[..., t.Any]], c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]
        ]
        | None = None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Execute (or resume) the work order asynchronously.

        ``_sync_wrapper`` is applied to non-coroutine receivers, matching
        :meth:`Signal.send_async`.
        """
        if self._is_muted_now():
            return list(self.results)

        if self._registry:
            self._validate_registrations()
            receivers = self._registered_pending_receivers()

            if not receivers:
                # A completed order is sealed against later connections.
                return list(self.results)
        else:
            receivers = list(self.signal.receivers_for(self.sender))
            self._registry = self.signal._snapshot_generations(receivers, self.sender)

        return await self.signal._run_receipt_async(self, receivers, _sync_wrapper)

    def resume(
        self,
        *,
        _async_wrapper: c.Callable[
            [c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]], c.Callable[..., t.Any]
        ]
        | None = None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Replay only receivers that have not succeeded yet, synchronously."""
        return self.send(_async_wrapper=_async_wrapper)

    async def resume_async(
        self,
        *,
        _sync_wrapper: c.Callable[
            [c.Callable[..., t.Any]], c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]
        ]
        | None = None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Replay only receivers that have not succeeded yet, asynchronously."""
        return await self.send_async(_sync_wrapper=_sync_wrapper)


class Signal:
    """A notification emitter.

    :param doc: The docstring for the signal.
    """

    ANY = ANY
    """An alias for the :data:`~blinker.ANY` sender symbol."""

    set_class: type[set[t.Any]] = set
    """The set class to use for tracking connected receivers and senders.
    Python's ``set`` is unordered. If receivers must be dispatched in the order
    they were connected, an ordered set implementation can be used.

    .. versionadded:: 1.7
    """

    @cached_property
    def receiver_connected(self) -> Signal:
        """Emitted at the end of each :meth:`connect` call.

        The signal sender is the signal instance, and the :meth:`connect`
        arguments are passed through: ``receiver``, ``sender``, and ``weak``.

        .. versionadded:: 1.2
        """
        return Signal(doc="Emitted after a receiver connects.")

    @cached_property
    def receiver_disconnected(self) -> Signal:
        """Emitted at the end of each :meth:`disconnect` call.

        The sender is the signal instance, and the :meth:`disconnect` arguments
        are passed through: ``receiver`` and ``sender``.

        This signal is emitted **only** when :meth:`disconnect` is called
        explicitly. This signal cannot be emitted by an automatic disconnect
        when a weakly referenced receiver or sender goes out of scope, as the
        instance is no longer be available to be used as the sender for this
        signal.

        An alternative approach is available by subscribing to
        :attr:`receiver_connected` and setting up a custom weakref cleanup
        callback on weak receivers and senders.

        .. versionadded:: 1.2
        """
        return Signal(doc="Emitted after a receiver disconnects.")

    def __init__(self, doc: str | None = None) -> None:
        if doc:
            self.__doc__ = doc

        self.receivers: dict[
            t.Any, weakref.ref[c.Callable[..., t.Any]] | c.Callable[..., t.Any]
        ] = {}
        """The map of connected receivers. Useful to quickly check if any
        receivers are connected to the signal: ``if s.receivers:``. The
        structure and data is not part of the public API, but checking its
        boolean value is.
        """

        self._by_receiver: dict[t.Any, set[t.Any]] = defaultdict(self.set_class)
        self._by_sender: dict[t.Any, set[t.Any]] = defaultdict(self.set_class)
        self._weak_senders: dict[t.Any, weakref.ref[t.Any]] = {}
        #: Bumped whenever a receiver/sender connection is made or removed, so a
        #: deferred work order can tell that a registration it is still waiting
        #: on has been replaced rather than merely invoked again.
        self._connection_generation: dict[tuple[t.Any, t.Any], int] = {}

    def connect(self, receiver: F, sender: t.Any = ANY, weak: bool = True) -> F:
        """Connect ``receiver`` to be called when the signal is sent by
        ``sender``.

        :param receiver: The callable to call when :meth:`send` is called with
            the given ``sender``, passing ``sender`` as a positional argument
            along with any extra keyword arguments.
        :param sender: Any object or :data:`ANY`. ``receiver`` will only be
            called when :meth:`send` is called with this sender. If ``ANY``, the
            receiver will be called for any sender. A receiver may be connected
            to multiple senders by calling :meth:`connect` multiple times.
        :param weak: Track the receiver with a :mod:`weakref`. The receiver will
            be automatically disconnected when it is garbage collected. When
            connecting a receiver defined within a function, set to ``False``,
            otherwise it will be disconnected when the function scope ends.
        """
        receiver_id = make_id(receiver)
        sender_id = ANY_ID if sender is ANY else make_id(sender)

        if weak:
            self.receivers[receiver_id] = make_ref(
                receiver, self._make_cleanup_receiver(receiver_id)
            )
        else:
            self.receivers[receiver_id] = receiver

        self._by_sender[sender_id].add(receiver_id)
        self._by_receiver[receiver_id].add(sender_id)
        self._bump_generation(receiver_id, sender_id)

        if sender is not ANY and sender_id not in self._weak_senders:
            # store a cleanup for weakref-able senders
            try:
                self._weak_senders[sender_id] = make_ref(
                    sender, self._make_cleanup_sender(sender_id)
                )
            except TypeError:
                pass

        if "receiver_connected" in self.__dict__ and self.receiver_connected.receivers:
            try:
                self.receiver_connected.send(
                    self, receiver=receiver, sender=sender, weak=weak
                )
            except TypeError:
                # TODO no explanation or test for this
                self.disconnect(receiver, sender)
                raise

        return receiver

    def connect_via(self, sender: t.Any, weak: bool = False) -> c.Callable[[F], F]:
        """Connect the decorated function to be called when the signal is sent
        by ``sender``.

        The decorated function will be called when :meth:`send` is called with
        the given ``sender``, passing ``sender`` as a positional argument along
        with any extra keyword arguments.

        :param sender: Any object or :data:`ANY`. ``receiver`` will only be
            called when :meth:`send` is called with this sender. If ``ANY``, the
            receiver will be called for any sender. A receiver may be connected
            to multiple senders by calling :meth:`connect` multiple times.
        :param weak: Track the receiver with a :mod:`weakref`. The receiver will
            be automatically disconnected when it is garbage collected. When
            connecting a receiver defined within a function, set to ``False``,
            otherwise it will be disconnected when the function scope ends.=

        .. versionadded:: 1.1
        """

        def decorator(fn: F) -> F:
            self.connect(fn, sender, weak)
            return fn

        return decorator

    @contextmanager
    def connected_to(
        self, receiver: c.Callable[..., t.Any], sender: t.Any = ANY
    ) -> c.Generator[None, None, None]:
        """A context manager that temporarily connects ``receiver`` to the
        signal while a ``with`` block executes. When the block exits, the
        receiver is disconnected. Useful for tests.

        :param receiver: The callable to call when :meth:`send` is called with
            the given ``sender``, passing ``sender`` as a positional argument
            along with any extra keyword arguments.
        :param sender: Any object or :data:`ANY`. ``receiver`` will only be
            called when :meth:`send` is called with this sender. If ``ANY``, the
            receiver will be called for any sender.

        .. versionadded:: 1.1
        """
        self.connect(receiver, sender=sender, weak=False)

        try:
            yield None
        finally:
            self.disconnect(receiver)

    @contextmanager
    def muted(self) -> c.Generator[None, None, None]:
        """A context manager that temporarily silences the signal for the
        current receiver only. Sends started inside the block skip their
        receivers until the block exits, while sends started elsewhere (for
        example by another task that did not enter the block) still run their
        receivers normally.

        The silence is carried by the execution context. A task or thread
        spawned inside the block inherits the open block, but once the block
        exits it no longer applies, even to work the spawned task still has in
        flight. A nested ``muted`` block opened by that task has its own
        independent lifetime. Both ordinary :meth:`send` and
        :meth:`send_async` follow the same rule.
        """
        mute_id = _new_mute_id()
        stacks = dict(_mute_stacks.get() or {})
        stack = list(stacks.get(id(self), ()))
        stack.append(mute_id)
        stacks[id(self)] = stack
        token = _mute_stacks.set(stacks)
        _live_mute_ids.add(mute_id)

        try:
            yield None
        finally:
            _live_mute_ids.discard(mute_id)
            _mute_stacks.reset(token)

    def send(
        self,
        sender: t.Any | None = None,
        /,
        *,
        _async_wrapper: c.Callable[
            [c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]], c.Callable[..., t.Any]
        ]
        | None = None,
        **kwargs: t.Any,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Call all receivers that are connected to the given ``sender``
        or :data:`ANY`. Each receiver is called with ``sender`` as a positional
        argument along with any extra keyword arguments. Return a list of
        ``(receiver, return value)`` tuples.

        The order receivers are called is undefined, but can be influenced by
        setting :attr:`set_class`.

        If a receiver raises an exception, that exception will propagate up.
        This makes debugging straightforward, with an assumption that correctly
        implemented receivers will not raise.

        Sends started inside a :meth:`muted` block return an empty list without
        calling any receivers; the block only silences sends in its own
        execution context.

        :param sender: Call receivers connected to this sender, in addition to
            those connected to :data:`ANY`.
        :param _async_wrapper: Will be called on any receivers that are async
            coroutines to turn them into sync callables. For example, could run
            the receiver with an event loop.
        :param kwargs: Extra keyword arguments to pass to each receiver.

        .. versionchanged:: 1.7
            Added the ``_async_wrapper`` argument.

        .. versionchanged:: 1.10
            Muting is scoped to the execution context instead of disabling the
            whole signal globally.
        """
        if _signal_is_muted(id(self)):
            return []

        return self._dispatch_sync(
            list(self.receivers_for(sender)), sender, kwargs, _async_wrapper
        )

    async def send_async(
        self,
        sender: t.Any | None = None,
        /,
        *,
        _sync_wrapper: c.Callable[
            [c.Callable[..., t.Any]], c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]
        ]
        | None = None,
        **kwargs: t.Any,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        """Await all receivers that are connected to the given ``sender``
        or :data:`ANY`. Each receiver is called with ``sender`` as a positional
        argument along with any extra keyword arguments. Return a list of
        ``(receiver, return value)`` tuples.

        The order receivers are called is undefined, but can be influenced by
        setting :attr:`set_class`.

        If a receiver raises an exception, that exception will propagate up.
        This makes debugging straightforward, with an assumption that correctly
        implemented receivers will not raise.

        As with :meth:`send`, a send started inside a :meth:`muted` block in the
        current execution context returns an empty list without calling any
        receivers.

        :param sender: Call receivers connected to this sender, in addition to
            those connected to :data:`ANY`.
        :param _sync_wrapper: Will be called on any receivers that are sync
            callables to turn them into async coroutines. For example,
            could call the receiver in a thread.
        :param kwargs: Extra keyword arguments to pass to each receiver.

        .. versionadded:: 1.7

        .. versionchanged:: 1.10
            Muting is scoped to the execution context instead of disabling the
            whole signal globally.
        """
        if _signal_is_muted(id(self)):
            return []

        return await self._dispatch_async(
            list(self.receivers_for(sender)), sender, kwargs, _sync_wrapper
        )

    def receipt(
        self,
        sender: t.Any | None = None,
        /,
        *,
        muted: bool | None = None,
        **kwargs: t.Any,
    ) -> Receipt:
        """Open a deferred work order for one synchronous :meth:`send`.

        The returned :class:`Receipt` captures the sender and keyword arguments
        so the send can be executed later, for example by an on-call process
        that is not running a drill. Call :meth:`~Receipt.send` to perform it
        and :meth:`~Receipt.resume` to continue it after a receiver failure.

        :param sender: The sender recorded on the work order.
        :param muted: Fix how many real writes the order is allowed to make.
            ``True`` marks an explicit drill order that never dispatches, even
            once the current drill has ended. ``False`` marks a real order that
            always dispatches and returns the receivers' actual values, even if
            it is run from inside another drill block. When ``None`` (the
            default) an order opened inside a live drill is a drill order and an
            order opened elsewhere is a live order whose each execution follows
            the mute state active at execution time, like an ordinary send.
        :param kwargs: Extra keyword arguments recorded on the work order.
        """
        return self._make_receipt(sender, kwargs, muted, async_send=False)

    def prepare(
        self,
        sender: t.Any | None = None,
        /,
        *,
        muted: bool | None = None,
        **kwargs: t.Any,
    ) -> Receipt:
        """Open a deferred work order for one asynchronous :meth:`send_async`.

        Behaves like :meth:`receipt`, but the recorded order is executed with
        :meth:`~Receipt.send_async` and continued with
        :meth:`~Receipt.resume_async`.
        """
        return self._make_receipt(sender, kwargs, muted, async_send=True)

    def _make_receipt(
        self,
        sender: t.Any | None,
        kwargs: dict[str, t.Any],
        muted: bool | None,
        async_send: bool,
    ) -> Receipt:
        if muted is None:
            mode = "drill" if _signal_is_muted(id(self)) else "live"
        elif muted:
            mode = "drill"
        else:
            mode = "real"

        return Receipt(self, sender, kwargs, async_send=async_send, mode=mode)

    def _run_receipt_sync(
        self,
        receipt: Receipt,
        receivers: list[c.Callable[..., t.Any]],
        async_wrapper: c.Callable[
            [c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]], c.Callable[..., t.Any]
        ]
        | None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        for receiver in receivers:
            if iscoroutinefunction(receiver):
                if async_wrapper is None:
                    raise RuntimeError("Cannot send to a coroutine function.")

                result = async_wrapper(receiver)(receipt.sender, **receipt.kwargs)
            else:
                result = receiver(receipt.sender, **receipt.kwargs)

            receipt._done.add(make_id(receiver))
            receipt.results.append((receiver, result))

        return list(receipt.results)

    async def _run_receipt_async(
        self,
        receipt: Receipt,
        receivers: list[c.Callable[..., t.Any]],
        sync_wrapper: c.Callable[
            [c.Callable[..., t.Any]], c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]
        ]
        | None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        for receiver in receivers:
            if not iscoroutinefunction(receiver):
                if sync_wrapper is None:
                    raise RuntimeError("Cannot send to a non-coroutine function.")

                result = await sync_wrapper(receiver)(receipt.sender, **receipt.kwargs)
            else:
                result = await receiver(receipt.sender, **receipt.kwargs)

            receipt._done.add(make_id(receiver))
            receipt.results.append((receiver, result))

        return list(receipt.results)

    def _snapshot_generations(
        self,
        receivers: list[c.Callable[..., t.Any]],
        sender: t.Any | None,
    ) -> dict[c.Hashable, dict[c.Hashable, int]]:
        """Record the current connection generation of each receiver/sender pair
        that a work order is about to dispatch to.
        """
        sender_id = make_id(sender)
        snapshot: dict[c.Hashable, dict[c.Hashable, int]] = {}

        for receiver in receivers:
            receiver_id = make_id(receiver)
            recorded: dict[c.Hashable, int] = {}

            for connected_sender_id in self._by_receiver.get(receiver_id, ()):
                if connected_sender_id == ANY_ID or connected_sender_id == sender_id:
                    recorded[connected_sender_id] = self._connection_generation[
                        (receiver_id, connected_sender_id)
                    ]

            snapshot[receiver_id] = recorded

        return snapshot

    def _dispatch_sync(
        self,
        receivers: list[c.Callable[..., t.Any]],
        sender: t.Any | None,
        kwargs: dict[str, t.Any],
        async_wrapper: c.Callable[
            [c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]], c.Callable[..., t.Any]
        ]
        | None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        results = []

        for receiver in receivers:
            if iscoroutinefunction(receiver):
                if async_wrapper is None:
                    raise RuntimeError("Cannot send to a coroutine function.")

                result = async_wrapper(receiver)(sender, **kwargs)
            else:
                result = receiver(sender, **kwargs)

            results.append((receiver, result))

        return results

    async def _dispatch_async(
        self,
        receivers: list[c.Callable[..., t.Any]],
        sender: t.Any | None,
        kwargs: dict[str, t.Any],
        sync_wrapper: c.Callable[
            [c.Callable[..., t.Any]], c.Callable[..., c.Coroutine[t.Any, t.Any, t.Any]]
        ]
        | None,
    ) -> list[tuple[c.Callable[..., t.Any], t.Any]]:
        results = []

        for receiver in receivers:
            if not iscoroutinefunction(receiver):
                if sync_wrapper is None:
                    raise RuntimeError("Cannot send to a non-coroutine function.")

                result = await sync_wrapper(receiver)(sender, **kwargs)
            else:
                result = await receiver(sender, **kwargs)

            results.append((receiver, result))

        return results

    def has_receivers_for(self, sender: t.Any) -> bool:
        """Check if there is at least one receiver that will be called with the
        given ``sender``. A receiver connected to :data:`ANY` will always be
        called, regardless of sender. Does not check if weakly referenced
        receivers are still live. See :meth:`receivers_for` for a stronger
        search.

        :param sender: Check for receivers connected to this sender, in addition
            to those connected to :data:`ANY`.
        """
        if not self.receivers:
            return False

        if self._by_sender[ANY_ID]:
            return True

        if sender is ANY:
            return False

        return make_id(sender) in self._by_sender

    def receivers_for(
        self, sender: t.Any
    ) -> c.Generator[c.Callable[..., t.Any], None, None]:
        """Yield each receiver to be called for ``sender``, in addition to those
        to be called for :data:`ANY`. Weakly referenced receivers that are not
        live will be disconnected and skipped.

        :param sender: Yield receivers connected to this sender, in addition
            to those connected to :data:`ANY`.
        """
        # TODO: test receivers_for(ANY)
        if not self.receivers:
            return

        sender_id = make_id(sender)

        if sender_id in self._by_sender:
            ids = self._by_sender[ANY_ID] | self._by_sender[sender_id]
        else:
            ids = self._by_sender[ANY_ID].copy()

        for receiver_id in ids:
            receiver = self.receivers.get(receiver_id)

            if receiver is None:
                continue

            if isinstance(receiver, weakref.ref):
                strong = receiver()

                if strong is None:
                    self._disconnect(receiver_id, ANY_ID)
                    continue

                yield strong
            else:
                yield receiver

    def disconnect(self, receiver: c.Callable[..., t.Any], sender: t.Any = ANY) -> None:
        """Disconnect ``receiver`` from being called when the signal is sent by
        ``sender``.

        :param receiver: A connected receiver callable.
        :param sender: Disconnect from only this sender. By default, disconnect
            from all senders.
        """
        sender_id: c.Hashable

        if sender is ANY:
            sender_id = ANY_ID
        else:
            sender_id = make_id(sender)

        receiver_id = make_id(receiver)
        self._disconnect(receiver_id, sender_id)

        if (
            "receiver_disconnected" in self.__dict__
            and self.receiver_disconnected.receivers
        ):
            self.receiver_disconnected.send(self, receiver=receiver, sender=sender)

    def _bump_generation(self, receiver_id: t.Any, sender_id: t.Any) -> None:
        key = (receiver_id, sender_id)
        self._connection_generation[key] = self._connection_generation.get(key, 0) + 1

    def _disconnect(self, receiver_id: c.Hashable, sender_id: c.Hashable) -> None:
        if sender_id == ANY_ID:
            connected_senders = self._by_receiver.pop(receiver_id, None)

            if connected_senders is not None:
                for connected_sender_id in connected_senders:
                    self._by_sender[connected_sender_id].discard(receiver_id)
                    self._bump_generation(receiver_id, connected_sender_id)

            self.receivers.pop(receiver_id, None)
        else:
            self._by_sender[sender_id].discard(receiver_id)
            self._by_receiver[receiver_id].discard(sender_id)
            self._bump_generation(receiver_id, sender_id)

    def _make_cleanup_receiver(
        self, receiver_id: c.Hashable
    ) -> c.Callable[[weakref.ref[c.Callable[..., t.Any]]], None]:
        """Create a callback function to disconnect a weakly referenced
        receiver when it is garbage collected.
        """

        def cleanup(ref: weakref.ref[c.Callable[..., t.Any]]) -> None:
            # If the interpreter is shutting down, disconnecting can result in a
            # weird ignored exception. Don't call it in that case.
            if not sys.is_finalizing():
                self._disconnect(receiver_id, ANY_ID)

        return cleanup

    def _make_cleanup_sender(
        self, sender_id: c.Hashable
    ) -> c.Callable[[weakref.ref[t.Any]], None]:
        """Create a callback function to disconnect all receivers for a weakly
        referenced sender when it is garbage collected.
        """
        assert sender_id != ANY_ID

        def cleanup(ref: weakref.ref[t.Any]) -> None:
            self._weak_senders.pop(sender_id, None)

            for receiver_id in self._by_sender.pop(sender_id, ()):
                self._by_receiver[receiver_id].discard(sender_id)

        return cleanup

    def _cleanup_bookkeeping(self) -> None:
        """Prune unused sender/receiver bookkeeping. Not threadsafe.

        Connecting & disconnecting leaves behind a small amount of bookkeeping
        data. Typical workloads using Blinker, for example in most web apps,
        Flask, CLI scripts, etc., are not adversely affected by this
        bookkeeping.

        With a long-running process performing dynamic signal routing with high
        volume, e.g. connecting to function closures, senders are all unique
        object instances. Doing all of this over and over may cause memory usage
        to grow due to extraneous bookkeeping. (An empty ``set`` for each stale
        sender/receiver pair.)

        This method will prune that bookkeeping away, with the caveat that such
        pruning is not threadsafe. The risk is that cleanup of a fully
        disconnected receiver/sender pair occurs while another thread is
        connecting that same pair. If you are in the highly dynamic, unique
        receiver/sender situation that has lead you to this method, that failure
        mode is perhaps not a big deal for you.
        """
        for mapping in (self._by_sender, self._by_receiver):
            for ident, bucket in list(mapping.items()):
                if not bucket:
                    mapping.pop(ident, None)

        for receiver_id, sender_id in list(self._connection_generation):
            if sender_id not in self._by_receiver.get(receiver_id, ()):
                self._connection_generation.pop((receiver_id, sender_id), None)

    def _clear_state(self) -> None:
        """Disconnect all receivers and senders. Useful for tests."""
        self._weak_senders.clear()
        self.receivers.clear()
        self._by_sender.clear()
        self._by_receiver.clear()
        self._connection_generation.clear()


class NamedSignal(Signal):
    """A named generic notification emitter. The name is not used by the signal
    itself, but matches the key in the :class:`Namespace` that it belongs to.

    :param name: The name of the signal within the namespace.
    :param doc: The docstring for the signal.
    """

    def __init__(self, name: str, doc: str | None = None) -> None:
        super().__init__(doc)

        #: The name of this signal.
        self.name: str = name

    def __repr__(self) -> str:
        base = super().__repr__()
        return f"{base[:-1]}; {self.name!r}>"  # noqa: E702


class Namespace(dict[str, NamedSignal]):
    """A dict mapping names to signals."""

    def signal(self, name: str, doc: str | None = None) -> NamedSignal:
        """Return the :class:`NamedSignal` for the given ``name``, creating it
        if required. Repeated calls with the same name return the same signal.

        :param name: The name of the signal.
        :param doc: The docstring of the signal.
        """
        if name not in self:
            self[name] = NamedSignal(name, doc)

        return self[name]


class _PNamespaceSignal(t.Protocol):
    def __call__(self, name: str, doc: str | None = None) -> NamedSignal: ...


default_namespace: Namespace = Namespace()
"""A default :class:`Namespace` for creating named signals. :func:`signal`
creates a :class:`NamedSignal` in this namespace.
"""

signal: _PNamespaceSignal = default_namespace.signal
"""Return a :class:`NamedSignal` in :data:`default_namespace` with the given
``name``, creating it if required. Repeated calls with the same name return the
same signal.
"""
