from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from functools import wraps
from inspect import getattr_static
from typing import Any

from pyee import EventEmitter


@dataclass
class Handler:
    """
    An event name and its associated method.
    """

    event: str
    method: Callable


class Handlers:
    """
    A collection of handlers. Handlers from all evented classes are collected by the
    `on` decorator, and are then taken in the `evented` decorator.

    """

    def __init__(self) -> None:
        self._handlers: list[Handler] = []

    def append(self, handler) -> None:
        self._handlers.append(handler)

    def __iter__(self) -> Iterator[Handler]:
        return iter(self._handlers)

    def reset(self):
        self._handlers = []

    def take(self, cls: type) -> list[Handler]:
        """
        Collect pending handlers belonging to the specified class, remove them from
        pending handlers, and return them.
        """

        # Get all the expected members of the class
        members = list(vars(cls).values())
        # Seen method IDs
        method_ids = set()
        while members:
            # Grab a member
            member = members.pop()
            if id(member) in method_ids:
                # If we've seen the member before, continue. This can happen if
                # we encounter an alias or cyclic __wrapped__ link.
                continue

            method_ids.add(id(member))

            # @on may have received the function beneath a descriptor or a
            # functools.wraps wrapper. Inspect these links without binding
            # descriptors or executing user-defined attribute access.
            if isinstance(member, (staticmethod, classmethod)):
                members.append(member.__func__)

            # The method is expected to be wrapped, so grab that wrapped method
            wrapped = getattr_static(member, "__wrapped__", None)
            if wrapped is not None:
                members.append(wrapped)

        handlers = []
        remaining = []

        # Remove handlers for taken methods, respecting identity. Identity matters
        # because methods on different classes may have the same name.
        for handler in self._handlers:
            if id(handler.method) in method_ids:
                handlers.append(handler)
            else:
                remaining.append(handler)

        self._handlers = remaining

        return handlers


HANDLERS = Handlers()


def on(event: str) -> Callable[[Callable], Callable]:
    """
    Register an event handler on an evented class. See the `evented` class
    decorator for a full example.

    Args:
        event: Event name the decorated method handles.

    Returns:
        A decorator that records the method for `evented` and returns the
            method unchanged.
    """

    def decorator(method: Callable) -> Callable:
        HANDLERS.append(Handler(event=event, method=method))
        return method

    return decorator


def _bind(self: Any, method: Any) -> Any:
    @wraps(method)
    def bound(*args, **kwargs) -> Any:
        return method(self, *args, **kwargs)

    return bound


@dataclass
class _Registration:
    event: str
    callback: Callable[..., Any]
    emitter: EventEmitter


class _RegistrationSession:
    """
    The declarative callbacks registered while one instance is constructed.

    Each wrapped ``__init__`` level joins the session owned by the outermost
    wrapper of the construction chain. Every framework-owned binding is
    recorded together with the exact callable used as the emitter key, so the
    declarations can be handed over to the instance's final emitter or rolled
    back after a failed construction without touching observers that user code
    or external callers registered directly.
    """

    def __init__(self) -> None:
        self.registrations: list[_Registration] = []

    def add_level(
        self, emitter: EventEmitter, instance: Any, handlers: list[Handler]
    ) -> None:
        for handler in handlers:
            callback = _bind(instance, handler.method)
            emitter.on(handler.event, callback)
            self.registrations.append(
                _Registration(event=handler.event, callback=callback, emitter=emitter)
            )

    def rollback(self) -> None:
        """Remove every framework-owned callback added for this construction."""
        for registration in reversed(self.registrations):
            with suppress(Exception):
                registration.emitter.remove_listener(
                    registration.event, registration.callback
                )

    def handoff(self, final_emitter: EventEmitter) -> None:
        """Move all declarative callbacks onto the final emitter in order.

        Bindings are detached from the emitters they were registered on during
        construction and then re-registered on the final emitter in collection
        order. The wrapped ``__init__`` chain registers parent levels before
        child levels, so this yields parent-first, child-second ordering and
        leaves exactly one binding per declaration on the final emitter.
        """
        for registration in self.registrations:
            with suppress(Exception):
                registration.emitter.remove_listener(
                    registration.event, registration.callback
                )

        for registration in self.registrations:
            final_emitter.on(registration.event, registration.callback)
            registration.emitter = final_emitter


# Construction sessions keyed by ``id(instance)``. The outermost wrapped
# ``__init__`` creates and owns the session; nested wrappers for parent
# classes join it. Entries are always removed when construction finishes.
_SESSIONS: dict[int, _RegistrationSession] = {}


def evented[Cls: type[Any]](cls: Cls) -> Cls:
    """
    Configure an evented class.

    Evented classes are classes which use an EventEmitter to call instance
    methods during runtime. To achieve this without this helper, you would
    instantiate an `EventEmitter` in the `__init__` method and then call
    `event_emitter.on` for every method on `self`.

    This decorator and the `on` function help make things look a little nicer
    by defining the event handler on the method in the class and then adding
    the `__init__` hook in a wrapper:

    ```py
    from pyee.cls import evented, on

    @evented
    class Evented:
        @on("event")
        def event_handler(self, *args, **kwargs):
            print(self, args, kwargs)

    evented_obj = Evented()

    evented_obj.event_emitter.emit(
        "event", "hello world", numbers=[1, 2, 3]
    )
    ```

    The `__init__` wrapper will create a `self.event_emitter: EventEmitter`
    automatically but you can also define your own event_emitter inside your
    class's unwrapped `__init__` method. For example, to use this
    decorator with a `TwistedEventEmitter`::

    ```py
    @evented
    class Evented:
        def __init__(self):
            self.event_emitter = TwistedEventEmitter()

        @on("event")
        async def event_handler(self, *args, **kwargs):
            await self.some_async_action(*args, **kwargs)
    ```

    Each decorated class level registers its `on` methods on the
    `self.event_emitter` that exists when that level's `__init__` wrapper
    finishes. Parent levels therefore already listen on the emitter produced by
    parent construction while the child's `__init__` body runs, so events the
    child explicitly emits to that temporary emitter are handled during
    construction. If the child reassigns `self.event_emitter` before
    construction completes, the parent declarations and the child declarations
    are handed over to the instance's final emitter in parent-first,
    child-second order, exactly once per declaration. Observers registered
    directly on an emitter by user constructors or external callers stay on
    the emitter they were added to and are never moved or removed; if
    construction raises, the declarative callbacks added for that unfinished
    instance are rolled back from every emitter they touched.

    Args:
        cls: Class to configure. `__init__` is wrapped so each instance
            registers the methods marked with `on`.

    Returns:
        The same class, after `__init__` is wrapped.
    """
    handlers = HANDLERS.take(cls)

    og_init: Callable = cls.__init__

    @wraps(cls.__init__)
    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        existing_session = _SESSIONS.get(id(self))
        if existing_session is None:
            session = _RegistrationSession()
            _SESSIONS[id(self)] = session
            outermost = True
        else:
            session = existing_session
            outermost = False

        try:
            og_init(self, *args, **kwargs)
            emitter = getattr(self, "event_emitter", None)
            if emitter is None:
                emitter = EventEmitter()
                self.event_emitter = emitter

            # Register this level's declarations on the emitter that exists at
            # this point in the construction chain. Parent levels register
            # before the child's user ``__init__`` body runs, so events the
            # child emits to the temporary emitter are already handled.
            session.add_level(emitter, self, handlers)
        except BaseException:
            if outermost:
                session.rollback()
                _SESSIONS.pop(id(self), None)
            raise

        if outermost:
            try:
                # The child may have replaced ``self.event_emitter`` after the
                # parent level registered on the temporary emitter. Hand the
                # whole declaration set over to the instance's final emitter,
                # preserving parent-first ordering.
                session.handoff(self.event_emitter)
            except BaseException:
                session.rollback()
                raise
            finally:
                _SESSIONS.pop(id(self), None)

    cls.__init__ = init

    return cls
