import asyncio
import sys
import time
import traceback
import typing as tp

from pypeln import utils as pypeln_utils

from . import utils

T = tp.TypeVar("T")


PipelineException = pypeln_utils.PipelineException


class IterableQueue(asyncio.Queue, tp.Generic[T], tp.Iterable[T]):
    def __init__(self, maxsize: int = 0, total_sources: int = 1):
        super().__init__(maxsize=maxsize)

        self.namespace = utils.Namespace(
            remaining=total_sources, exception=False, force_stop=False
        )
        self.exception_queue: asyncio.Queue[PipelineException] = asyncio.Queue(
            maxsize=1
        )

    def _wakeup_next(self, waiters):
        # `asyncio.Queue` wakes waiters with `future.set_result(...)` which is
        # not thread safe: when the queue is drained from a consumer thread
        # (e.g. via `__iter__`/`_get_nowait`) the wakeup is scheduled with
        # `call_soon` instead of `call_soon_threadsafe`, so it does not
        # interrupt the loop's `select` and can get lost once the loop is
        # idle, leaving producers blocked on `put` forever. Schedule the
        # wakeup on the queue's loop instead when called from another thread.
        loop = getattr(self, "_loop", None)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop is None or running_loop is loop:
            return super()._wakeup_next(waiters)

        while waiters:
            waiter = waiters.popleft()

            if not waiter.done():
                try:
                    loop.call_soon_threadsafe(self._set_result_if_pending, waiter)
                except RuntimeError:
                    # loop is already closed, wake it directly as a fallback
                    self._set_result_if_pending(waiter)

                return

    @staticmethod
    def _set_result_if_pending(waiter):
        if not waiter.done():
            waiter.set_result(None)

    async def get(self) -> tp.Awaitable[T]:
        while True:
            # with self.namespace:
            has_exception = self.namespace.exception

            if has_exception:
                exception, trace = await self.exception_queue.get()

                try:
                    exception = exception(f"\n\n{trace}")
                except:
                    exception = Exception(f"\n\nOriginal: {exception}\n\n{trace}")

                raise exception

            x = await super().get()

            if isinstance(x, pypeln_utils.Done):
                self.namespace.remaining -= 1

            return x

    def _get_nowait(self) -> T:
        while True:
            # with self.namespace:
            has_exception = self.namespace.exception

            if has_exception:
                exception, trace = self.exception_queue.get_nowait()

                try:
                    exception = exception(f"\n\n{trace}")
                except:
                    exception = Exception(f"\n\nOriginal: {exception}\n\n{trace}")

                raise exception

            x = super().get_nowait()

            if isinstance(x, pypeln_utils.Continue):
                continue
            elif isinstance(x, pypeln_utils.Done):
                self.namespace.remaining -= 1
                continue

            return x

    def __iter__(self) -> tp.Iterator[T]:
        while not self.is_done():
            try:
                x = self._get_nowait()
            except asyncio.QueueEmpty:
                time.sleep(pypeln_utils.TIMEOUT)
                continue

            yield x

    async def __aiter__(self) -> tp.AsyncIterator[T]:
        while not self.is_done():
            x = await self.get()

            if isinstance(x, pypeln_utils.Continue):
                continue
            elif isinstance(x, pypeln_utils.Done):
                self.namespace.remaining -= 1
                continue

            yield x

    def is_done(self):
        # an excepted queue is never done: consumers must still call `get`
        # so the exception is raised to them instead of being swallowed
        return not self.namespace.exception and (
            self.namespace.force_stop
            or (self.namespace.remaining <= 0 and self.empty())
        )

    async def worker_done(self):
        await self.put(pypeln_utils.DONE)

    def worker_done_nowait(self):
        self.put_nowait(pypeln_utils.DONE)

    async def stop(self):
        self.namespace.remaining = 0
        await self.put(pypeln_utils.CONTINUE)

    def stop_nowait(self):
        self.namespace.remaining = 0
        self.put_nowait(pypeln_utils.CONTINUE)

    def release(self):
        """
        Detaches the queue from its producers when its consumer is cancelled: the buffered but unused data is discarded and any producer blocked on `put` (or putting later on through an already taken snapshot of the queue list) is released as if the put had succeeded, since the data can no longer be confirmed anyway.
        """
        self.namespace.force_stop = True
        self.namespace.remaining = 0

        # puts on a released queue never block again, they are absorbed
        self._maxsize = 0

        # discard this queue's own buffered data, waking one putter per slot
        while True:
            try:
                self.get_nowait()
            except asyncio.QueueEmpty:
                break

        # wake any remaining putters so their puts complete on the dead queue
        while self._putters:
            self._wakeup_next(self._putters)

        # wake getters, the queue can no longer be full
        self.put_nowait(pypeln_utils.CONTINUE)

    async def kill(self):
        self.namespace.force_stop = True
        await self.put(pypeln_utils.CONTINUE)

    def kill_nowait(self):
        self.namespace.force_stop = True
        self.put_nowait(pypeln_utils.CONTINUE)

    async def raise_exception(self, exception: BaseException):
        pypeline_exception = self.get_pipeline_exception(exception)

        self.namespace.exception = True
        await self.exception_queue.put(pypeline_exception)
        await self.put(pypeln_utils.CONTINUE)

    def raise_exception_nowait(self, exception: BaseException):
        pypeline_exception = self.get_pipeline_exception(exception)

        self.namespace.exception = True
        self.exception_queue.put_nowait(pypeline_exception)
        self.put_nowait(pypeln_utils.CONTINUE)

    def get_pipeline_exception(self, exception: BaseException) -> PipelineException:
        if isinstance(exception, PipelineException):
            return exception

        exception_type, _exception, _traceback = sys.exc_info()
        trace = "".join(
            traceback.format_exception(exception_type, _exception, _traceback)
        )

        trace = f"{exception.args}\n\n{trace}"

        return PipelineException(exception_type, trace)


class OutputQueues(tp.List[IterableQueue[T]], tp.Generic[T]):
    """
    List of queues that broadcast incoming elements to all of them. Iteration is done over a snapshot of the list so that queues can be safely detached (e.g. by `pypeln.task.fork` when one of its consumers is cancelled) while a broadcast is in progress without making the remaining queues skip elements.
    """

    async def put(self, x: T):
        for queue in list(self):
            await queue.put(x)

    def put_nowait(self, x: T):
        for queue in list(self):
            queue.put_nowait(x)

    async def worker_done(self):
        for queue in list(self):
            await queue.worker_done()

    def worker_done_nowait(self):
        for queue in list(self):
            queue.worker_done_nowait()

    async def stop(self):
        for queue in list(self):
            await queue.stop()

    def stop_nowait(self):
        for queue in list(self):
            queue.stop_nowait()

    async def kill(self):
        for queue in list(self):
            await queue.kill()

    def kill_nowait(self):
        for queue in list(self):
            queue.kill_nowait()
