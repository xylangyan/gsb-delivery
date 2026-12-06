# SPDX-FileCopyrightText: 2022 Hynek Schlawack <hs@ox.cx>
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import datetime as dt
import random
import sys
import warnings

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass, replace
from functools import wraps
from inspect import (
    isasyncgenfunction,
    iscoroutinefunction,
    isgeneratorfunction,
)
from types import TracebackType
from typing import (
    ParamSpec,
    TypeAlias,
    TypedDict,
    TypeVar,
    cast,
)

import tenacity as _t

from ._config import CONFIG, _Config, _Testing
from .exceptions import TryAgain
from .instrumentation._data import RetryDetails, guess_name


try:
    from sniffio import current_async_library
except ImportError:  # pragma: no cover -- we always have sniffio in tests

    def current_async_library() -> str:
        return "asyncio"


async def _smart_sleep(delay: float) -> None:
    io = current_async_library()

    match io:
        case "asyncio":
            import asyncio

            await asyncio.sleep(delay)
        case "trio":
            import trio

            await trio.sleep(delay)
        case _:  # pragma: no cover
            msg = f"Unknown async library: {io!r}"
            raise RuntimeError(msg)


T = TypeVar("T")
P = ParamSpec("P")
BackoffHook: TypeAlias = Callable[[BaseException], bool | float | dt.timedelta]
ExcOrBackoffHook: TypeAlias = (
    type[BaseException] | tuple[type[BaseException], ...] | BackoffHook
)

# Attribute used to store custom backoff in RetryCallState
_CUSTOM_BACKOFF_ATTR = "_stamina_custom_backoff"


class _TenacityBackoffCallbackAdapter:
    """
    Custom Tenacity retry "predicate" that uses a hook to decide whether to
    retry and additionally allows storing custom backoff values by
    piggy-backing on top of Tenacity's RetryCallState.
    """

    __slots__ = ("_backoff_hook",)

    def __init__(self, backoff_hook: BackoffHook):
        self._backoff_hook = backoff_hook

    def __call__(self, retry_state: _t.RetryCallState) -> bool:
        """
        Evaluate the backoff hook and store the custom backoff if one is
        returned.
        """
        if (exc := retry_state.outcome.exception()) is None:
            return False

        result = self._backoff_hook(exc)

        if result is None:
            warnings.warn(
                (
                    f"Backoff hook {self._backoff_hook!r} returned None. "
                    "Backoff hooks must return a bool or a float or a timedelta. "
                    "This will be an error in a future version."
                ),
                # Since we get called from Tenacity and not from user code, the
                # stack is meaningless.
                stacklevel=1,
            )
            return False

        if isinstance(result, bool):
            return result

        if isinstance(result, dt.timedelta):
            result = result.total_seconds()

        # Naughty but better than global state. This gets picked up when
        # deciding the next backoff.
        setattr(retry_state, _CUSTOM_BACKOFF_ATTR, result)

        return True


def retry_context(
    on: ExcOrBackoffHook,
    attempts: int | None = 10,
    timeout: float | dt.timedelta | None = 45.0,
    wait_initial: float | dt.timedelta = 0.1,
    wait_max: float | dt.timedelta = 5.0,
    wait_jitter: float | dt.timedelta = 1.0,
    wait_exp_base: float = 2,
    *,
    name: str = "<context block>",
) -> _RetryContextIterator:
    """
    Iterator that yields context managers that can be used to retry code
    blocks.

    Arguments have the same meaning as for [`stamina.retry()`][stamina.retry].

    *name* identifies this operation in retry instrumentation, including the
    Prometheus callable label. Use a stable name rather than per-request IDs.

    !!! version-added "Added in 23.1.0"

    !!! version-added "Added in 23.3.0"
        [Trio](https://trio.readthedocs.io/) support.

    !!! version-added "Added in 26.2.0"
        The *name* parameter.
    """

    return _RetryContextIterator.from_params(
        on=on,
        attempts=attempts,
        timeout=timeout,
        wait_initial=wait_initial,
        wait_max=wait_max,
        wait_jitter=wait_jitter,
        wait_exp_base=wait_exp_base,
        name=name,
        args=(),
        kw={},
    )


class Attempt:
    """
    A context manager that can be used to retry code blocks.

    Instances are yielded by the
    [`stamina.retry_context()`][stamina.retry_context] iterator.

    !!! version-added "Added in 23.2.0"
    """

    __slots__ = ("_next_wait_fn", "_t_attempt")

    _t_attempt: _t.AttemptManager

    def __init__(
        self,
        attempt: _t.AttemptManager,
        next_wait_fn: Callable[[int], float] | None,
    ):
        self._t_attempt = attempt
        self._next_wait_fn = next_wait_fn

    def __repr__(self) -> str:
        return f"<Attempt num={self.num}, next_wait={float(self.next_wait)}>"

    @property
    def num(self) -> int:
        """
        The number of the current attempt.
        """
        return self._t_attempt.retry_state.attempt_number  # type: ignore[no-any-return]

    @property
    def next_wait(self) -> float:
        """
        The number of seconds of backoff before the *next* attempt if *this*
        attempt fails.

        !!! warning
            This value does **not** include a possible random jitter and is
            therefore just a *lower bound* of the actual value.

        !!! version-added "Added in 24.3.0"

        !!! version-changed "Changed in 25.2.0"
            Fixed off-by-one error when passing the attempt number to the
            `next_wait_fn`.
        """
        return (
            # The next wait time is computed based on the current attempt number.
            self._next_wait_fn(self._t_attempt.retry_state.attempt_number)
            if self._next_wait_fn
            else 0.0
        )

    def __enter__(self) -> None:
        return self._t_attempt.__enter__()  # type: ignore[no-any-return]

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        if isinstance(exc_value, _t.TryAgain) and traceback is not None:
            _warn_tenacity_try_again(traceback)

        return self._t_attempt.__exit__(  # type: ignore[no-any-return]
            exc_type, exc_value, traceback
        )


def _warn_tenacity_try_again(tb: TracebackType) -> None:
    """
    Warn that raising Tenacity's TryAgain is deprecated.
    """
    # Apply best effort to get the actual line number that raised it.
    while tb.tb_next is not None:
        tb = tb.tb_next

    module_globals = tb.tb_frame.f_globals

    warnings.warn_explicit(
        "Raising tenacity.TryAgain to force a retry is deprecated and will "
        "stop working in a future version. Raise "
        "stamina.exceptions.TryAgain instead.",
        DeprecationWarning,
        filename=tb.tb_frame.f_code.co_filename,
        lineno=tb.tb_lineno,
        module=module_globals.get("__name__"),
        registry=module_globals.setdefault("__warningregistry__", {}),
    )


class RetryKWs(TypedDict):
    attempts: int | None
    timeout: float | dt.timedelta | None
    wait_initial: float | dt.timedelta
    wait_max: float | dt.timedelta
    wait_jitter: float | dt.timedelta
    wait_exp_base: float
    name: str


class BaseRetryingCaller:
    """
    Simple base class that transforms retry parameters into a dictionary that
    can be `**`-passed into `retry_context`.
    """

    __slots__ = ("_context_kws",)

    _context_kws: RetryKWs

    def __init__(
        self,
        attempts: int | None = 10,
        timeout: float | dt.timedelta | None = 45.0,
        wait_initial: float | dt.timedelta = 0.1,
        wait_max: float | dt.timedelta = 5.0,
        wait_jitter: float | dt.timedelta = 1.0,
        wait_exp_base: float = 2,
        *,
        name: str = "<context block>",
    ):
        self._context_kws = {
            "attempts": attempts,
            "timeout": timeout,
            "wait_initial": wait_initial,
            "wait_max": wait_max,
            "wait_jitter": wait_jitter,
            "wait_exp_base": wait_exp_base,
            "name": name,
        }

    def __repr__(self) -> str:
        kws = ", ".join(
            f"{k}={self._context_kws[k]!r}"  # type: ignore[literal-required]
            for k in sorted(self._context_kws)
            if k != "on"
            and not (
                k == "name" and self._context_kws["name"] == "<context block>"
            )
        )
        return f"<{self.__class__.__name__}({kws})>"


class RetryingCaller(BaseRetryingCaller):
    """
    Call your callables with retries.

    Arguments have the same meaning as for [`stamina.retry()`][stamina.retry].

    For example:

    ```python
    def do_something_with_url(url, some_kw):
        resp = httpx2.get(url).raise_for_status()
        ...

    rc = stamina.RetryingCaller(attempts=5)

    rc(
        httpx2.HTTPError,
        do_something_with_url,
        "https://httpbin.org/status/404",
        some_kw=42,
    )

    # Equivalent:
    bound_rc = rc.on(httpx2.HTTPError)

    bound_rc(do_something_with_url, "https://httpbin.org/status/404", some_kw=42)
    ```

    Both calls to `rc` and `bound_rc` run

    ```python
    do_something_with_url("https://httpbin.org/status/404", some_kw=42)
    ```

    and retry on [`httpx2.HTTPError`][].

    *name* identifies the operation in retry instrumentation, as in
    [`retry_context()`][stamina.retry_context]. It also applies to callers
    bound with [`on()`][stamina.RetryingCaller.on] and defaults to
    `<context block>`.

    Tip:
        Instances of `RetryingCaller` may be reused because they internally
        create a new [`retry_context()`][stamina.retry_context] iterator on
        each call.

    !!! version-added "Added in 24.2.0"

    !!! version-added "Added in 26.2.0"
        The *name* parameter.
    """

    def __call__(
        self,
        on: ExcOrBackoffHook,
        callable_: Callable[P, T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """
        Call `callable_(*args, **kwargs)` with retries if *on* is raised.

        Args:
            on: Exception(s) to retry on.

            callable_: Callable to call.

            args: Positional arguments to pass to *callable_*.

            kwargs: Keyword arguments to pass to *callable_*.
        """
        for attempt in retry_context(on, **self._context_kws):
            with attempt:
                return callable_(*args, **kwargs)

        raise AssertionError("unreachable")  # noqa: EM101

    def on(self, on: ExcOrBackoffHook, /) -> BoundRetryingCaller:
        """
        Create a new instance of
        [`BoundRetryingCaller`][stamina.BoundRetryingCaller] with the same
        parameters, but bound to a specific exception type.

        !!! version-added "Added in 24.2.0"
        """
        # This should be a `functools.partial`, but unfortunately it's
        # impossible to provide a nicely typed API with it, so we use a
        # separate class.
        return BoundRetryingCaller(self, on)


class BoundRetryingCaller:
    """
    Same as [`RetryingCaller`][stamina.RetryingCaller], but pre-bound to a
    specific exception type.

    Caution:
        Returned by [`RetryingCaller.on()`][stamina.RetryingCaller.on] -- do
        not instantiate directly.

    !!! version-added "Added in 24.2.0"
    """

    __slots__ = ("_caller", "_on")

    _caller: RetryingCaller
    _on: ExcOrBackoffHook

    def __init__(
        self,
        caller: RetryingCaller,
        on: ExcOrBackoffHook,
    ):
        self._caller = caller
        self._on = on

    def __repr__(self) -> str:
        return (
            f"<BoundRetryingCaller({guess_name(self._on)}, {self._caller!r})>"
        )

    def __call__(
        self, callable_: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """
        Same as [`RetryingCaller.__call__()`][stamina.RetryingCaller.__call__],
        except retry on the exception that is bound to this instance.
        """
        return self._caller(self._on, callable_, *args, **kwargs)


class AsyncRetryingCaller(BaseRetryingCaller):
    """
    Same as [`RetryingCaller`][stamina.RetryingCaller], but for async
    callables.

    !!! version-added "Added in 24.2.0"

    !!! version-added "Added in 26.2.0"
        The *name* parameter.
    """

    async def __call__(
        self,
        on: ExcOrBackoffHook,
        callable_: Callable[P, Awaitable[T]],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """
        Same as [`RetryingCaller.__call__()`][stamina.RetryingCaller.__call__],
        but *callable_* is awaited.
        """
        async for attempt in retry_context(on, **self._context_kws):
            with attempt:
                return await callable_(*args, **kwargs)

        raise AssertionError("unreachable")  # noqa: EM101

    def on(self, on: ExcOrBackoffHook, /) -> BoundAsyncRetryingCaller:
        """
        Create a new instance of
        [`BoundAsyncRetryingCaller`][stamina.BoundAsyncRetryingCaller] with the
        same parameters, but bound to a specific exception type.

        !!! version-added "Added in 24.2.0"
        """
        return BoundAsyncRetryingCaller(self, on)


class BoundAsyncRetryingCaller:
    """
    Same as [`BoundRetryingCaller`][stamina.BoundRetryingCaller], but for
    async callables.

    Caution:
        Returned by [`AsyncRetryingCaller.on()`][stamina.AsyncRetryingCaller.on]
        -- do not instantiate directly.

    !!! version-added "Added in 24.2.0"
    """

    __slots__ = ("_caller", "_on")

    _caller: AsyncRetryingCaller
    _on: ExcOrBackoffHook

    def __init__(
        self,
        caller: AsyncRetryingCaller,
        on: ExcOrBackoffHook,
    ):
        self._caller = caller
        self._on = on

    def __repr__(self) -> str:
        return f"<BoundAsyncRetryingCaller({guess_name(self._on)}, {self._caller!r})>"

    async def __call__(
        self,
        callable_: Callable[P, Awaitable[T]],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """
        Same as
        [`AsyncRetryingCaller.__call__()`][stamina.AsyncRetryingCaller.__call__],
        except retry on the exception that is bound to this instance.
        """
        return await self._caller(self._on, callable_, *args, **kwargs)


_STOP_NO_RETRY = _t.stop_after_attempt(1)
_RETRY_ON_TRY_AGAIN = _t.retry_if_exception_type(TryAgain)


class _LazyNoAsyncRetry:
    """
    Allows us a free null object pattern using non-retries and avoid None.
    """

    __slots__ = ()

    def __aiter__(self) -> _t.AsyncRetrying:
        return _t.AsyncRetrying(
            reraise=True, stop=_STOP_NO_RETRY, sleep=_smart_sleep
        ).__aiter__()


_LAZY_NO_ASYNC_RETRY = _LazyNoAsyncRetry()


@dataclass
class _RetryContextIterator:
    __slots__ = (
        "_args",
        "_attempts",
        "_kw",
        "_name",
        "_observers",
        "_t_a_retrying",
        "_t_kw",
        "_wait_exp_base",
        "_wait_initial",
        "_wait_jitter",
        "_wait_max",
    )
    _t_kw: dict[str, object]
    _t_a_retrying: _t.AsyncRetrying
    _observers: _Observers | None
    _name: str
    _args: tuple[object, ...]
    _kw: dict[str, object]

    _attempts: int | None
    _wait_jitter: float
    _wait_initial: float
    _wait_max: float
    _wait_exp_base: float

    @classmethod
    def from_params(
        cls,
        on: ExcOrBackoffHook,
        attempts: int | None,
        timeout: float | dt.timedelta | None,
        wait_initial: float | dt.timedelta,
        wait_max: float | dt.timedelta,
        wait_jitter: float | dt.timedelta,
        wait_exp_base: float,
        name: str,
        args: tuple[object, ...],
        kw: dict[str, object],
    ) -> _RetryContextIterator:
        if (
            isinstance(on, type) and issubclass(on, BaseException)
        ) or isinstance(on, tuple):
            _retry = _t.retry_if_exception_type(on)
        else:
            _retry = _TenacityBackoffCallbackAdapter(cast(BackoffHook, on))

        if isinstance(wait_initial, dt.timedelta):
            wait_initial = wait_initial.total_seconds()

        if isinstance(wait_max, dt.timedelta):
            wait_max = wait_max.total_seconds()

        if isinstance(wait_jitter, dt.timedelta):
            wait_jitter = wait_jitter.total_seconds()

        if isinstance(timeout, dt.timedelta):
            timeout = timeout.total_seconds()

        if timeout == 0:
            warnings.warn(
                "timeout=0 means no retries will be attempted. "
                "Use timeout=None to deactivate the timeout.",
                stacklevel=3,
            )

        inst = cls(
            _name=name,
            _args=args,
            _kw=kw,
            _attempts=attempts,
            _wait_jitter=wait_jitter,
            _wait_initial=wait_initial,
            _wait_max=wait_max,
            _wait_exp_base=wait_exp_base,
            _t_kw={
                # TryAgain forces a retry, whatever *on* says.
                "retry": _t.retry_any(_RETRY_ON_TRY_AGAIN, _retry),
                "stop": _make_stop(
                    attempts=attempts,
                    timeout=timeout,
                ),
                "reraise": True,
            },
            _t_a_retrying=_LAZY_NO_ASYNC_RETRY,
            _observers=None,
        )

        inst._t_kw["wait"] = inst._jittered_backoff_for_rcs

        return inst

    def with_name(
        self, name: str, args: tuple[object, ...], kw: dict[str, object]
    ) -> _RetryContextIterator:
        """
        Recreate ourselves with a new name and arguments.
        """
        return replace(self, _name=name, _args=args, _kw=kw)

    def _apply_maybe_test_mode_to_tenacity_kw(
        self, testing: _Testing | None
    ) -> dict[str, object]:
        if testing is None:
            return self._t_kw

        t_kw = self._t_kw.copy()

        t_kw["stop"] = _t.stop_after_attempt(
            testing.get_attempts(self._attempts)
        )

        return t_kw

    def __iter__(self) -> Iterator[Attempt]:
        try:
            yield from self._iter_attempts()
        except TryAgain as e:
            if e.__cause__ is None:
                raise

            cause = e.__cause__
        else:
            return

        # Out of attempts: raise what TryAgain was raised from. We do it
        # outside of the except block, so Python doesn't make TryAgain its
        # context.
        raise cause

    def _iter_attempts(self) -> Iterator[Attempt]:
        if not CONFIG.is_active:
            for r in _t.Retrying(reraise=True, stop=_STOP_NO_RETRY):
                yield Attempt(r, None)

            return

        before_attempt, before_sleep, observers = _make_hook_callbacks(
            self._name, CONFIG, self._args, self._kw
        )

        try:
            for r in _t.Retrying(
                before=before_attempt,
                before_sleep=before_sleep,
                **self._apply_maybe_test_mode_to_tenacity_kw(CONFIG.testing),
            ):
                yield Attempt(r, self._backoff_for_attempt_number)
        except BaseException as exc:
            # The iteration ended between scheduling a retry and attempting
            # it, so before_attempt didn't get to close the window.
            observers.close(primary=exc)
            raise
        else:
            observers.close()

    def __aiter__(self) -> AsyncIterator[Attempt]:
        self._observers = None

        if CONFIG.is_active:
            before_attempt, before_sleep, observers = (
                _make_async_hook_callbacks(
                    self._name, CONFIG, self._args, self._kw
                )
            )
            self._observers = observers
            self._t_a_retrying = _t.AsyncRetrying(
                sleep=_smart_sleep,
                before=before_attempt,
                before_sleep=before_sleep,
                **self._apply_maybe_test_mode_to_tenacity_kw(CONFIG.testing),
            )

        self._t_a_retrying = self._t_a_retrying.__aiter__()

        return self

    async def __anext__(self) -> Attempt:
        try:
            t_attempt = await self._t_a_retrying.__anext__()
        except TryAgain as e:
            if e.__cause__ is None:
                await self._close_observers_on_error(e)
                raise

            cause = e.__cause__
        except BaseException as exc:
            await self._close_observers_on_error(exc)
            raise
        else:
            return Attempt(t_attempt, self._backoff_for_attempt_number)

        # Same as in __iter__.
        await self._close_observers_on_error(cause)
        raise cause

    async def _close_observers_on_error(self, exc: BaseException) -> None:
        """
        Close a retry window that outlived its iteration.

        Errors from exiting observers stay diagnosable, but *exc* remains the
        exception that the caller actually receives.
        """
        observers = self._observers

        if observers is not None:
            await observers.aclose(
                (type(exc), exc, exc.__traceback__), primary=exc
            )

    async def aclose(self, primary: BaseException | None = None) -> None:
        """
        Close the current retry window without starting another iteration.

        Only does work if the iteration stopped between a scheduled retry and
        its `before_attempt` callback.
        """
        observers = self._observers

        if observers is not None:
            await observers.aclose(primary=primary)

    def _backoff_for_attempt_number(self, num: int) -> float:
        """
        Compute a jitter-less lower bound for backoff number *num*.

        *num* is 1-based.
        """
        return _compute_backoff(
            num, self._wait_max, self._wait_initial, self._wait_exp_base, 0
        )

    def _jittered_backoff_for_rcs(self, rcs: _t.RetryCallState) -> float:
        """
        Compute the backoff for *rcs*.

        If a custom backoff was provided by a backoff hook, use it. Otherwise,
        use exponential backoff, or the jittered *after* of a TryAgain if
        that's longer.
        """
        if (
            custom_backoff := getattr(rcs, _CUSTOM_BACKOFF_ATTR, None)
        ) is not None:
            delattr(rcs, _CUSTOM_BACKOFF_ATTR)

            if CONFIG.testing is not None:
                return 0.0

            return cast(float, custom_backoff)

        backoff = _compute_backoff(
            rcs.attempt_number,
            self._wait_max,
            self._wait_initial,
            self._wait_exp_base,
            self._wait_jitter,
        )

        exc = rcs.outcome.exception()
        if (
            CONFIG.testing is None
            and isinstance(exc, TryAgain)
            and exc.after is not None
        ):
            return max(
                backoff,
                _seconds_until(exc.after) + _jitter(self._wait_jitter),
            )

        return backoff


def _seconds_until(after: float | dt.timedelta | dt.datetime) -> float:
    """
    Convert *after* of a TryAgain into seconds from now.
    """
    if isinstance(after, dt.datetime):
        return (after - dt.datetime.now(dt.UTC)).total_seconds()

    if isinstance(after, dt.timedelta):
        return after.total_seconds()

    return after


def _jitter(max_jitter: float) -> float:
    """
    Return a random jitter between 0 and *max_jitter*.
    """
    return random.uniform(0, max_jitter) if max_jitter else 0  # noqa: S311


def _compute_backoff(
    num: int,
    max_backoff: float,
    initial: float,
    exp_base: float,
    max_jitter: float,
) -> float:
    """
    If not in testing mode, compute the backoff for attempt *num* with the
    given parameters and clamp it to *max_backoff*.
    """
    if CONFIG.testing is not None:
        return 0.0

    try:
        return min(
            max_backoff,
            initial * (exp_base ** (num - 1)) + _jitter(max_jitter),
        )
    except OverflowError:
        return max_backoff


class _EnteredObserver:
    """
    An entered context manager and whether it must be exited asynchronously.
    """

    __slots__ = ("cm", "is_async")

    def __init__(self, cm: object, is_async: bool) -> None:
        self.cm = cm
        self.is_async = is_async


def _add_close_notes(
    primary: BaseException, errors: list[BaseException]
) -> None:
    """
    Keep *primary* primary, but make errors from closing diagnosable.
    """
    for error in errors:
        primary.add_note(f"An observer failed to exit: {error!r}")


def _is_cancellation(exc: BaseException) -> bool:
    """
    Return whether *exc* is asyncio's or trio's cancellation exception.

    Checked by name to stay independent of the active async library and of
    optional imports.
    """
    return any(
        cls.__name__ in {"Cancelled", "CancelledError"}
        for cls in type(exc).__mro__
    )


async def _await_shielded(
    awaitable: Awaitable[None],
) -> BaseException | None:
    """
    Await *awaitable* even if the current task is canceled again meanwhile.

    Returns the latest cancellation, if any, so that a caller that was closing
    on its own can still deliver it once closing is done. Returns None if the
    close finished without a new cancellation.
    """
    async def run() -> None:
        await awaitable

    io = current_async_library()

    match io:
        case "asyncio":
            import asyncio

            task = asyncio.ensure_future(run())
            latest: BaseException | None = None

            while True:
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    if task.done():
                        task.result()
                        # The close finished, but we were canceled while
                        # waiting for it. Deliver the cancellation afterwards.
                        return exc

                    # A new cancellation arrived. The close keeps running;
                    # remember the first one and keep waiting for the close to
                    # finish. Further cancellations are absorbed.
                    if latest is None:
                        latest = exc
                    current = asyncio.current_task()
                    if current is not None:
                        current.uncancel()
                    continue
                else:
                    return latest
        case "trio":
            import trio

            with trio.CancelScope(shield=True):
                await run()

            # A delivered cancellation is re-raised by trio's own machinery
            # once we leave the shield. Don't try to capture it here.
            return None
        case _:  # pragma: no cover
            msg = f"Unknown async library: {io!r}"
            raise RuntimeError(msg)


class _Observers:
    """
    The window in which context managers returned by on-retry hooks are open.

    Context managers are entered in hook order and exited in reverse order.
    Closing is best-effort: an error from one observer doesn't keep the
    remaining ones open.

    One instance is used per run of a retry context iterator, so windows of
    concurrent runs -- even those sharing the same configuration -- are
    independent.
    """

    __slots__ = ("_entered",)

    def __init__(self) -> None:
        self._entered: list[_EnteredObserver] = []

    def _close_sync(
        self, exc_info: tuple[object, ...]
    ) -> list[BaseException]:
        errors = []

        while self._entered:
            entry = self._entered.pop()

            if entry.is_async:  # pragma: no cover -- never on a sync path
                continue

            try:
                entry.cm.__exit__(  # type: ignore[attr-defined]
                    *exc_info
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        return errors

    def enter(
        self, details: RetryDetails, hooks: tuple[object, ...]
    ) -> None:
        """
        Call the hooks and enter the returned synchronous context managers.
        """
        try:
            for hook in hooks:
                maybe_cm = hook(details)  # type: ignore[operator]

                if isinstance(maybe_cm, AbstractContextManager):
                    maybe_cm.__enter__()
                    self._entered.append(_EnteredObserver(maybe_cm, False))
        except BaseException as exc:
            errors = self._close_sync(sys.exc_info())
            _add_close_notes(exc, errors)
            raise

    def close(
        self,
        exc_info: tuple[object, ...] = (None, None, None),
        primary: BaseException | None = None,
    ) -> None:
        """
        Exit all entered observers in reverse order.

        If *primary* is passed, it was the exception that caused the cleanup
        and remains the exception that propagates. Errors from exiting are
        only attached to it as notes.
        """
        errors = self._close_sync(exc_info)

        if not errors:
            return

        if primary is not None:
            _add_close_notes(primary, errors)
        else:
            raise errors[0]

    async def _close_async(
        self, exc_info: tuple[object, ...]
    ) -> tuple[list[BaseException], BaseException | None]:
        """
        Exit all entered observers and report close errors and any external
        cancellation that arrived while closing.
        """
        errors = []
        cancelled: BaseException | None = None

        while self._entered:
            entry = self._entered.pop()

            try:
                if entry.is_async:
                    aexit = cast(
                        AbstractAsyncContextManager[None], entry.cm
                    ).__aexit__
                    new_cancel = await _await_shielded(
                        aexit(*exc_info)  # type: ignore[arg-type]
                    )
                    if new_cancel is not None:
                        cancelled = new_cancel
                else:
                    entry.cm.__exit__(  # type: ignore[attr-defined]
                        *exc_info
                    )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        return errors, cancelled

    async def aenter(
        self, details: RetryDetails, hooks: tuple[object, ...]
    ) -> None:
        """
        Call the hooks and enter their synchronous or asynchronous context
        managers.

        Entered observers are owned as soon as they are entered, so a
        cancellation during *any* later hook or `__aenter__` still exits the
        ones that already entered.
        """
        try:
            for hook in hooks:
                maybe_cm = hook(details)  # type: ignore[operator]

                if isinstance(maybe_cm, AbstractAsyncContextManager):
                    await maybe_cm.__aenter__()
                    self._entered.append(_EnteredObserver(maybe_cm, True))
                elif isinstance(maybe_cm, AbstractContextManager):
                    maybe_cm.__enter__()
                    self._entered.append(_EnteredObserver(maybe_cm, False))
        except BaseException as exc:
            # The exception cut the entry short; exit everything that entered.
            errors, cancelled = await self._close_async(sys.exc_info())

            if cancelled is not None:
                # The entry was canceled. Now that everything is closed,
                # deliver the cancellation as the primary exception.
                _add_close_notes(cancelled, errors)
                raise cancelled from exc

            if _is_cancellation(exc) and errors:
                # A cancellation already interrupted entry; now everything is
                # closed, so the caller must receive it rather than an error
                # caused by exiting observers.
                _add_close_notes(exc, errors)
                raise

            _add_close_notes(exc, errors)
            raise

    async def aclose(
        self,
        exc_info: tuple[object, ...] = (None, None, None),
        primary: BaseException | None = None,
    ) -> None:
        """
        Exit all entered observers in reverse order, awaiting async ones.

        See [`close()`][stamina._core._Observers.close] for *primary*.
        """
        errors, cancelled = await self._close_async(exc_info)

        if cancelled is not None:
            # We were closing normally, but were canceled meanwhile. Closing
            # still finished; now deliver the cancellation -- it outranks the
            # previous attempt's failure that motivated the retry.
            _add_close_notes(cancelled, errors)
            raise cancelled

        if not errors:
            return

        if primary is not None:
            _add_close_notes(primary, errors)
        else:
            raise errors[0]


def _make_details(
    name: str,
    rcs: _t.RetryCallState,
    config: _Config,
    args: tuple[object, ...],
    kw: dict[str, object],
    last_idle_for: float,
) -> RetryDetails:
    wait_for = rcs.idle_for - last_idle_for

    details = RetryDetails(
        name=name,
        retry_num=rcs.attempt_number,
        wait_for=wait_for,
        waited_so_far=rcs.idle_for - wait_for,
        caused_by=rcs.outcome.exception(),
        args=args,
        kwargs=kw,
    )

    process_details = config.process_details
    if process_details is not None:
        details = process_details(details)

    return details


def _make_hook_callbacks(
    name: str,
    config: _Config,
    args: tuple[object, ...],
    kw: dict[str, object],
) -> tuple[
    Callable[[_t.RetryCallState], None],
    Callable[[_t.RetryCallState], None],
    _Observers,
]:
    """
    Create the `before_attempt` and `before_sleep` callbacks for one retry run.
    `before_sleep` runs our `RetryHook`s with the necessary arguments.

    If a hook returns a context manager, `before_sleep` enters it when the
    retry is scheduled and `before_attempt` exits it right before the retry is
    attempted.

    The returned `_Observers` owns everything that was entered during this run.
    Callers are responsible for closing it if the run ends before the next
    attempt's `before_attempt` gets to run.
    """

    observers = _Observers()
    last_idle_for = 0.0
    cause: BaseException | None = None

    def before_attempt(_: _t.RetryCallState) -> None:
        observers.close(primary=cause)

    def before_sleep(rcs: _t.RetryCallState) -> None:
        nonlocal last_idle_for, cause

        cause = rcs.outcome.exception() if rcs.outcome is not None else None

        details = _make_details(name, rcs, config, args, kw, last_idle_for)

        observers.enter(details, config.on_retry)

        last_idle_for = rcs.idle_for

    return before_attempt, before_sleep, observers


def _make_async_hook_callbacks(
    name: str,
    config: _Config,
    args: tuple[object, ...],
    kw: dict[str, object],
) -> tuple[
    Callable[[_t.RetryCallState], Awaitable[None]],
    Callable[[_t.RetryCallState], Awaitable[None]],
    _Observers,
]:
    """
    Async variant of `_make_hook_callbacks`.

    Unlike the sync variant, it also enters context managers that are
    asynchronous.
    """
    observers = _Observers()
    last_idle_for = 0.0
    cause: BaseException | None = None

    async def before_attempt(_: _t.RetryCallState) -> None:
        await observers.aclose(primary=cause)

    async def before_sleep(rcs: _t.RetryCallState) -> None:
        nonlocal last_idle_for, cause

        cause = rcs.outcome.exception() if rcs.outcome is not None else None

        details = _make_details(name, rcs, config, args, kw, last_idle_for)

        await observers.aenter(details, config.on_retry)

        last_idle_for = rcs.idle_for

    return before_attempt, before_sleep, observers


_EMPTY = object()


class _AsyncGenIterator:
    """
    Drive a retried async generator without losing a cancellation that arrives
    while stamina waits for the next attempt.

    If the caller cancels `__anext__` during backoff, the cancellation is
    captured, the retry window and the wrapped generator are closed, and only
    then it is re-raised. A result of the abandoned iteration is never yielded.
    """

    __slots__ = (
        "_agen",
        "_args",
        "_attempt",
        "_cw",
        "_gen",
        "_kw",
    )

    def __init__(
        self,
        retry_ctx: _RetryContextIterator,
        wrapped: Callable[..., AsyncIterator[object]],
        args: tuple[object, ...],
        kw: dict[str, object],
    ) -> None:
        self._cw = retry_ctx.__aiter__()
        self._gen = wrapped
        self._args = args
        self._kw = kw
        self._attempt: Attempt | None = None
        self._agen: AsyncIterator[object] | None = None

    def __aiter__(self) -> _AsyncGenIterator:
        return self

    async def _current_agen(
        self,
    ) -> tuple[AsyncIterator[object], bool]:
        """
        Return the wrapped generator of the open attempt, starting one if
        necessary.

        Retried generator functions are restarted from scratch, just like
        retried regular calls. The second item says whether the generator was
        just started; its first await must then be `__anext__`.
        """
        while True:
            if self._attempt is None:
                try:
                    self._attempt = await self._cw.__anext__()
                except StopAsyncIteration:
                    raise
                except BaseException as exc:
                    await self._cw.aclose(primary=exc)
                    raise

                self._attempt.__enter__()
                self._agen = cast(
                    AsyncIterator[object], self._gen(*self._args, **self._kw)
                )

                return self._agen, True

            return cast(AsyncIterator[object], self._agen), False

    async def _run(
        self, op: Callable[[AsyncIterator[object]], Awaitable[object]]
    ) -> object:
        """
        Run *op* on the current generator, retrying until it produces a result.

        If the error is retryable, the attempt is exited -- which records the
        outcome for tenacity -- and the next attempt starts a fresh generator.
        """
        while True:
            try:
                agen, fresh = await self._current_agen()
            except BaseException as exc:
                if _is_cancellation(exc):
                    await self.aclose(
                        (type(exc), exc, exc.__traceback__), primary=exc
                    )
                raise

            call: Callable[[], Awaitable[object]]

            if fresh:
                # A restarted generator always begins with its first item,
                # even if the caller asked for asend() or athrow().
                call = agen.__anext__
            else:
                call = lambda: op(agen)  # noqa: B023

            try:
                return await call()
            except StopAsyncIteration:
                return _EMPTY
            except BaseException as exc:
                # Close the generator first. A cancellation here must not
                # interrupt the rest of stamina's cleanup.
                agen_to_close, self._agen = self._agen, None
                attempt, self._attempt = self._attempt, None

                if agen_to_close is not None:
                    try:
                        await agen_to_close.aclose()
                    except BaseException as close_exc:  # noqa: BLE001
                        if not _is_cancellation(close_exc):
                            _add_close_notes(exc, [close_exc])

                if attempt is not None:
                    # Record success/failure for the retry machinery. For
                    # `on`/`TryAgain` failures this returns True and we loop
                    # into the next attempt.
                    handled = attempt.__exit__(
                        type(exc), exc, exc.__traceback__
                    )
                else:  # pragma: no cover
                    handled = False

                if not handled:
                    if _is_cancellation(exc):
                        await self.aclose(
                            (type(exc), exc, exc.__traceback__), primary=exc
                        )
                    raise

    async def __anext__(self) -> object:
        item = await self._run(lambda agen: agen.__anext__())

        if item is _EMPTY:
            raise StopAsyncIteration

        return item

    async def asend(self, value: object) -> object:
        item = await self._run(
            lambda agen: agen.asend(value)  # type: ignore[attr-defined]
        )

        if item is _EMPTY:
            raise StopAsyncIteration

        return item

    async def athrow(self, typ: object, *args: object) -> object:
        item = await self._run(
            lambda agen: agen.athrow(typ, *args)  # type: ignore[attr-defined]
        )

        if item is _EMPTY:
            raise StopAsyncIteration

        return item

    async def aclose(
        self,
        exc_info: tuple[object, ...] = (None, None, None),
        primary: BaseException | None = None,
    ) -> None:
        """
        Close the retry context and the wrapped generator.

        *primary* is the exception that caused us to close and remains the one
        that the caller receives. Errors from closing are attached to it.
        """
        agen, self._agen = self._agen, None
        if agen is not None:
            try:
                await agen.aclose()
            except BaseException as exc:  # noqa: BLE001
                if primary is not None:
                    if not _is_cancellation(exc):
                        _add_close_notes(primary, [exc])
                elif not _is_cancellation(exc):
                    raise

        attempt, self._attempt = self._attempt, None
        if attempt is not None:
            attempt.__exit__(*exc_info)  # type: ignore[arg-type]

        # If we're between attempts, stamina is sleeping with the observer
        # window open; closing the retry context closes it.
        try:
            await self._cw.aclose(primary=primary)
        except BaseException as exc:  # noqa: BLE001
            if primary is not None and _is_cancellation(exc):
                # The outer caller re-raises *primary*; don't shadow it with
                # the cancellation it just delivered.
                pass
            elif primary is not None:
                _add_close_notes(primary, [exc])
            else:
                raise


def _make_stop(*, attempts: int | None, timeout: float | None) -> _t.stop_base:
    """
    Combine *attempts* and *timeout* into one stop condition.

    *timeout* also stops if the upcoming backoff would end after it.
    """
    stops = []

    if attempts is not None:
        stops.append(_t.stop_after_attempt(attempts))

    if timeout is not None:
        stops.append(_t.stop_before_delay(timeout))

    if not stops:
        return _t.stop_never

    return _t.stop_any(*stops)


def retry(  # noqa: C901
    *,
    on: ExcOrBackoffHook,
    attempts: int | None = 10,
    timeout: float | dt.timedelta | None = 45.0,
    wait_initial: float | dt.timedelta = 0.1,
    wait_max: float | dt.timedelta = 5.0,
    wait_jitter: float | dt.timedelta = 1.0,
    wait_exp_base: float = 2,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    r"""
    Retry if one of configured exceptions are raised.

    The backoff delays between retries grow exponentially plus a random jitter.

    The backoff for retry attempt number *attempt* is computed as:

    <!-- keep in-sync with docs/motivation.md -->
    $$
    min(wait\_max, wait\_initial * wait\_exp\_base^{attempt - 1} + random(0,
    wait\_jitter))
    $$

    Since $x^0$ is always 1, the first backoff is within the interval
    $[wait\_initial,wait\_initial+wait\_jitter]$. Thus, with default values
    between 0.1 and 1.1 seconds.

    If all retries fail, the *last* exception is let through.

    All float-based time parameters are in seconds.

    Generators are restarted from the beginning on each retry.

    !!! note
        Being able to [`asend()`][agen.asend] and [`athrow()`][agen.athrow]
        into wrapped async generators introduced nontrivial complexity in the
        implementation and is therefore **provisional**. If supporting these
        features causes problems, they may be removed again in a future
        version.

    !!! warning
        It is possible to get unbounded retries by passing `None` for
        *attempts* (= infinite attempts) and *timeout* (= no timeout).

    Args:
        on:
            An Exception or a tuple of Exceptions on which the decorated
            callable will be retried.

            You can also pass a *backoff hook* in the form of a callable that
            takes an exception and returns a bool which decides whether the
            exception should be retried -- True meaning yes.

            This allows more fine-grained control over when to retry. For
            example, to only retry on HTTP errors in the 500s range that
            indicate server errors, but not those in the 400s which indicate a
            client error.

            For even more control, the hook may return a float or a
            [`datetime.timedelta`][] to specify a custom backoff that
            overrides the default backoff. This is useful when the error
            carries information like a
            [`Retry-After`](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Retry-After)
            header. A custom backoff is not part of the exponential backoff
            machinery so none of the other backoff parameters apply to it.

            There is no default for the *on* parameter -- you *must* pass *on*
            explicitly.

        attempts:
            Maximum total number of attempts. Can be combined with *timeout*.
            `None` means *no* limit to attempts.

        timeout:
            Maximum total time for all retries. If a backoff would end after
            it, *stamina* gives up right away instead of waiting. Can be
            combined with *attempts*. `None` means *no* timeout.

        wait_initial: Minimum backoff before the *first* retry.

        wait_max: Maximum backoff time between retries at any time.

        wait_jitter:
            Maximum *jitter* that is added to retry back-off delays (the actual
            jitter added is a random number between 0 and *wait_jitter*)

        wait_exp_base: The exponential base used to compute the retry backoff.

    !!! version-changed "Changed in 23.1.0"
        All time-related parameters can now be specified as a
        [`datetime.timedelta`][].

    !!! version-added "Added in 23.3.0"
        [Trio](https://trio.readthedocs.io/) support.

    !!! version-added "Added in 24.3.0"
        *on* can be a callable now.

    !!! version-added "Added in 25.2.0"
        Generator functions and async generator functions are now retried,
        too.

    !!! version-added "Added in 25.2.0"
        An *on* backoff hook can now return a float or a
        [`datetime.timedelta`][] to specify a custom backoff that overrides
        the default backoff.

    !!! version-changed "Changed in 26.2.0"
        The type hints of *on* now accept subclasses of [`BaseException`][],
        and backoff hooks are typed to receive a [`BaseException`][]. This
        matches the runtime behavior.

    !!! version-changed "Changed in 26.2.0"
        If a backoff would end after *timeout*, *stamina* gives up right away.
        Before, it waited past *timeout* and attempted once more.
    """
    retry_ctx = _RetryContextIterator.from_params(
        on=on,
        attempts=attempts,
        timeout=timeout,
        wait_initial=wait_initial,
        wait_max=wait_max,
        wait_jitter=wait_jitter,
        wait_exp_base=wait_exp_base,
        name="<unknown>",
        args=(),
        kw={},
    )

    def retry_decorator(wrapped: Callable[P, T]) -> Callable[P, T]:  # noqa: C901
        name = guess_name(wrapped)

        if isgeneratorfunction(wrapped):

            @wraps(wrapped)
            def sync_gen_inner(*args: P.args, **kw: P.kwargs) -> T:  # type: ignore[misc]
                for attempt in retry_ctx.with_name(name, args, kw):
                    with attempt:
                        return (yield from wrapped(*args, **kw))

            return sync_gen_inner

        if isasyncgenfunction(wrapped):

            @wraps(wrapped)
            async def async_gen_inner(*args: P.args, **kw: P.kwargs) -> T:  # type: ignore[misc]
                inner_gen = _AsyncGenIterator(
                    retry_ctx.with_name(name, args, kw), wrapped, args, kw
                )

                finished = False

                try:
                    item = await inner_gen.__anext__()

                    while True:
                        try:
                            to_send = yield item
                        except GeneratorExit:
                            raise
                        except BaseException as thrown:  # noqa: BLE001
                            item = await inner_gen.athrow(thrown)
                        else:
                            if to_send is None:
                                item = await inner_gen.__anext__()
                            else:
                                item = await inner_gen.asend(to_send)
                except StopAsyncIteration:
                    finished = True
                    return
                except BaseException as exc:
                    # Whoever stops consuming us -- normally GeneratorExit or
                    # a cancellation during the backoff -- must not leave the
                    # inner iterator's observer window open.
                    await inner_gen.aclose(
                        (type(exc), exc, exc.__traceback__), primary=exc
                    )
                    raise
                finally:
                    if finished:
                        await inner_gen.aclose()

            return async_gen_inner

        if not iscoroutinefunction(wrapped):

            @wraps(wrapped)  # noqa: RET503
            def sync_inner(*args: P.args, **kw: P.kwargs) -> T:  # type: ignore[return]
                for attempt in retry_ctx.with_name(name, args, kw):
                    with attempt:
                        return wrapped(*args, **kw)

            return sync_inner

        @wraps(wrapped)  # noqa: RET503
        async def async_inner(*args: P.args, **kw: P.kwargs) -> T:  # type: ignore[return]
            async for attempt in retry_ctx.with_name(name, args, kw):
                with attempt:
                    return await wrapped(*args, **kw)  # type: ignore[no-any-return]

        return async_inner  # type: ignore[return-value]

    return retry_decorator
