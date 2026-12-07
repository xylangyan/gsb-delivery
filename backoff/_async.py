# coding:utf-8
import datetime
import functools
import asyncio
from datetime import timedelta

from backoff._common import (_init_wait_gen, _maybe_call, _next_wait)


def _ensure_coroutine(coro_or_func):
    if asyncio.iscoroutinefunction(coro_or_func):
        return coro_or_func
    else:
        @functools.wraps(coro_or_func)
        async def f(*args, **kwargs):
            return coro_or_func(*args, **kwargs)
        return f


def _ensure_coroutines(coros_or_funcs):
    return [_ensure_coroutine(f) for f in coros_or_funcs]


async def _call_handlers(handlers,
                         *,
                         target, args, kwargs, tries, elapsed,
                         **extra):
    record = extra.pop('audit_record', None)
    event_kind = extra.pop('audit_event', None)
    details = {
        'target': target,
        'args': args,
        'kwargs': kwargs,
        'tries': tries,
        'elapsed': elapsed,
    }
    details.update(extra)
    for index, handler in enumerate(handlers):
        event = None
        if record is not None:
            event = record.begin_handler(event_kind, handler, index, details)
        try:
            await handler(details)
        except BaseException as error:
            if record is not None:
                cancelled = isinstance(error, asyncio.CancelledError)
                record.end_handler(
                    event, 'cancelled' if cancelled else 'raised',
                    details, error,
                )
                record.finish(
                    'cancelled' if cancelled else 'raised',
                    error=error, stopped_at=event.entry.label,
                    reason=('handler-cancelled' if cancelled
                            else 'handler-raised'),
                    boundary=details,
                )
            raise
        else:
            if record is not None:
                record.end_handler(event, 'returned', details)


def retry_predicate(target, wait_gen, predicate,
                    *,
                    max_tries, max_time, jitter,
                    on_success, on_backoff, on_giveup,
                    wait_gen_kwargs, audit=None):
    on_success = _ensure_coroutines(on_success)
    on_backoff = _ensure_coroutines(on_backoff)
    on_giveup = _ensure_coroutines(on_giveup)

    # Easy to implement, please report if you need this.
    assert not asyncio.iscoroutinefunction(max_tries)
    assert not asyncio.iscoroutinefunction(jitter)

    assert asyncio.iscoroutinefunction(target)

    @functools.wraps(target)
    async def retry(*args, **kwargs):

        # update variables from outer function args
        max_tries_value = _maybe_call(max_tries)
        max_time_value = _maybe_call(max_time)

        record = audit.begin_call(target, args, kwargs) if audit is not None else None
        final_reason = None
        tries = 0
        start = datetime.datetime.now()
        wait = _init_wait_gen(wait_gen, wait_gen_kwargs)
        while True:
            tries += 1
            elapsed = timedelta.total_seconds(datetime.datetime.now() - start)
            details = {
                "target": target,
                "args": args,
                "kwargs": kwargs,
                "tries": tries,
                "elapsed": elapsed,
            }

            try:
                ret = await target(*args, **kwargs)
            except BaseException as error:
                if record is not None:
                    cancelled = isinstance(error, asyncio.CancelledError)
                    record.finish(
                        'cancelled' if cancelled else 'raised',
                        error=error, stopped_at='target',
                        reason=('target-cancelled' if cancelled
                                else 'target-raised'),
                    )
                raise
            if record is not None:
                record.observe_return(ret)

            try:
                should_retry = predicate(ret)
            except BaseException as error:
                if record is not None:
                    cancelled = isinstance(error, asyncio.CancelledError)
                    record.finish(
                        'cancelled' if cancelled else 'raised',
                        error=error, stopped_at='predicate',
                        reason=('predicate-cancelled' if cancelled
                                else 'predicate-raised'),
                    )
                raise

            if should_retry:
                max_tries_exceeded = (tries == max_tries_value)
                max_time_exceeded = (max_time_value is not None and
                                     elapsed >= max_time_value)

                if max_tries_exceeded or max_time_exceeded:
                    await _call_handlers(
                        on_giveup, **details, value=ret,
                        audit_record=record, audit_event='on_giveup',
                    )
                    reason = 'max-tries' if max_tries_exceeded else 'max-time'
                    final_reason = reason
                    break

                try:
                    seconds = _next_wait(wait, ret, jitter, elapsed,
                                         max_time_value)
                except StopIteration:
                    await _call_handlers(
                        on_giveup, **details, value=ret,
                        audit_record=record, audit_event='on_giveup',
                    )
                    final_reason = 'wait-exhausted'
                    break

                await _call_handlers(
                    on_backoff, **details, value=ret, wait=seconds,
                    audit_record=record, audit_event='on_backoff',
                )

                # Note: there is no convenient way to pass explicit event
                # loop to decorator, so here we assume that either default
                # thread event loop is set and correct (it mostly is
                # by default), or Python >= 3.5.3 or Python >= 3.6 is used
                # where loop.get_event_loop() in coroutine guaranteed to
                # return correct value.
                # See for details:
                #   <https://groups.google.com/forum/#!topic/python-tulip/yF9C-rFpiKk>
                #   <https://bugs.python.org/issue28613>
                try:
                    await asyncio.sleep(seconds)
                except BaseException as error:
                    if record is not None:
                        cancelled = isinstance(error, asyncio.CancelledError)
                        record.finish(
                            'cancelled' if cancelled else 'raised',
                            error=error, stopped_at='wait',
                            reason=('wait-cancelled' if cancelled
                                    else 'wait-raised'),
                        )
                    raise
                continue
            else:
                await _call_handlers(
                    on_success, **details, value=ret,
                    audit_record=record, audit_event='on_success',
                )
                final_reason = 'succeeded'
                break

        if record is not None:
            record.finish(
                'returned', result=ret, stopped_at='return',
                reason=final_reason,
            )
        return ret

    return retry


def retry_exception(target, wait_gen, exception,
                    *,
                    max_tries, max_time, jitter, giveup,
                    on_success, on_backoff, on_giveup, raise_on_giveup,
                    wait_gen_kwargs):
    on_success = _ensure_coroutines(on_success)
    on_backoff = _ensure_coroutines(on_backoff)
    on_giveup = _ensure_coroutines(on_giveup)
    giveup = _ensure_coroutine(giveup)

    # Easy to implement, please report if you need this.
    assert not asyncio.iscoroutinefunction(max_tries)
    assert not asyncio.iscoroutinefunction(jitter)

    @functools.wraps(target)
    async def retry(*args, **kwargs):

        max_tries_value = _maybe_call(max_tries)
        max_time_value = _maybe_call(max_time)

        tries = 0
        start = datetime.datetime.now()
        wait = _init_wait_gen(wait_gen, wait_gen_kwargs)
        while True:
            tries += 1
            elapsed = timedelta.total_seconds(datetime.datetime.now() - start)
            details = {
                "target": target,
                "args": args,
                "kwargs": kwargs,
                "tries": tries,
                "elapsed": elapsed,
            }

            try:
                ret = await target(*args, **kwargs)
            except exception as e:
                giveup_result = await giveup(e)
                max_tries_exceeded = (tries == max_tries_value)
                max_time_exceeded = (max_time_value is not None and
                                     elapsed >= max_time_value)

                if giveup_result or max_tries_exceeded or max_time_exceeded:
                    await _call_handlers(on_giveup, **details, exception=e)
                    if raise_on_giveup:
                        raise
                    return None

                try:
                    seconds = _next_wait(wait, e, jitter, elapsed,
                                         max_time_value)
                except StopIteration:
                    await _call_handlers(on_giveup, **details, exception=e)
                    raise e

                await _call_handlers(on_backoff, **details, wait=seconds,
                                     exception=e)

                # Note: there is no convenient way to pass explicit event
                # loop to decorator, so here we assume that either default
                # thread event loop is set and correct (it mostly is
                # by default), or Python >= 3.5.3 or Python >= 3.6 is used
                # where loop.get_event_loop() in coroutine guaranteed to
                # return correct value.
                # See for details:
                #   <https://groups.google.com/forum/#!topic/python-tulip/yF9C-rFpiKk>
                #   <https://bugs.python.org/issue28613>
                await asyncio.sleep(seconds)
            else:
                await _call_handlers(on_success, **details)

                return ret
    return retry
