import asyncio
import threading
import typing as tp
from dataclasses import dataclass

from pypeln import utils as pypeln_utils
from pypeln.utils import A

from .. import utils
from ..queue import IterableQueue, OutputQueues
from ..stage import Stage
from ..worker import Worker
from .to_stage import to_stage


def _close_queue(queue: IterableQueue):
    queue.namespace.remaining = 0

    try:
        queue.put_nowait(pypeln_utils.CONTINUE)
    except asyncio.QueueFull:
        pass


def _raise_exception(queue: IterableQueue, pipeline_exception):
    queue.namespace.exception = True
    queue.namespace.remaining = 0

    try:
        queue.exception_queue.put_nowait(pipeline_exception)
    except asyncio.QueueFull:
        pass

    try:
        queue.put_nowait(pypeln_utils.CONTINUE)
    except asyncio.QueueFull:
        pass


class ForkContext:
    """
    Holds the state shared by all the branches created by `fork`. The source stage is built only once, lazily, the first time any branch is consumed, and it is never rebuilt afterwards: branches that subscribe late (or re-subscribe after being cancelled) only receive the elements emitted from that handoff point on.
    """

    def __init__(self, stage: Stage, maxsizes: tp.List[int]):
        self.stage = stage
        self.maxsizes = maxsizes
        self.lock = threading.Lock()

        # one pre-created queue per branch, they receive every element from
        # the start (bounded by their own maxsize) even if the branch is
        # consumed later, so no data is dropped before it is confirmed
        self.queues: tp.List[tp.Optional[IterableQueue]] = [
            IterableQueue(maxsize=maxsize, total_sources=1) for maxsize in maxsizes
        ]

        self.started = False
        self.finished = False
        self.pipeline_exception: tp.Optional[pypeln_utils.PipelineException] = None
        self.output_queues: OutputQueues = OutputQueues([])
        self.workers: tp.List[Worker] = []
        self.sink: tp.Optional[IterableQueue] = None

    def subscribe(self, branch: int) -> IterableQueue:
        with self.lock:
            if not self.started:
                self._start_locked()

            if self.finished:
                # the shared pipeline is already over, late subscribers get an
                # empty (or failed) queue instead of replaying it
                queue = IterableQueue(
                    maxsize=self.maxsizes[branch], total_sources=1
                )

                if self.pipeline_exception is not None:
                    _raise_exception(queue, self.pipeline_exception)
                else:
                    _close_queue(queue)

                return queue

            if self.queues[branch] is not None:
                # first subscription of this branch, hand over its pre-created queue
                queue = self.queues[branch]
                self.queues[branch] = None
                return queue

            # re-subscription after a cancellation: the branch only sees the
            # elements emitted from this handoff point on
            queue = IterableQueue(maxsize=self.maxsizes[branch], total_sources=1)
            self.output_queues.append(queue)

            return queue

    def unsubscribe(self, queue: IterableQueue):
        with self.lock:
            if queue in self.output_queues:
                self.output_queues.remove(queue)

        # release only this branch's own buffered but unused data, other
        # branches keep their own copies
        queue.release()

    def _start_locked(self):
        self.started = True

        utils.get_running_loop()

        self.sink = IterableQueue(maxsize=0, total_sources=1)

        seed = IterableQueue(maxsize=0, total_sources=1)
        built: tp.Dict[Stage, OutputQueues] = {}
        self.workers = list(self.stage.build(built, seed, self.sink))

        # adopt the broadcast list the workers hold and replace the seed with
        # the pre-created branch queues
        self.output_queues = built[self.stage]
        self.output_queues.remove(seed)
        self.output_queues.extend(
            queue for queue in self.queues if queue is not None
        )

        for worker in self.workers:
            worker.start()

        utils.run_coroutine_in_loop(self._watch)

    async def _watch(self):
        try:
            while not all(worker.is_done for worker in self.workers):
                if self.sink.namespace.exception:
                    break

                await asyncio.sleep(pypeln_utils.TIMEOUT)

            if self.sink.namespace.exception:
                self.pipeline_exception = await self.sink.exception_queue.get()

            with self.lock:
                self.finished = True
                queues = list(self.output_queues)
                self.output_queues.clear()

            if self.pipeline_exception is not None:
                for queue in queues:
                    _raise_exception(queue, self.pipeline_exception)

                # the shared pipeline failed, stop its workers so none of
                # them is left blocked on a queue nobody will drain
                for worker in self.workers:
                    worker.stop()
            else:
                for queue in queues:
                    _close_queue(queue)
        except asyncio.CancelledError:
            pass


@dataclass
class ForkPump:
    """
    `ProcessFn` of every branch stage created by `fork`. It forwards the elements of its subscribed queue to the rest of the branch's pipeline and detaches the queue from the shared pipeline when the branch's consumer finishes or is cancelled.
    """

    context: ForkContext
    branch: int

    async def __call__(self, worker: Worker, **kwargs):
        queue = self.context.subscribe(self.branch)

        try:
            async for elem in queue:
                await worker.stage_params.output_queues.put(elem)
        finally:
            self.context.unsubscribe(queue)


@tp.overload
def fork(
    stage: tp.Union[Stage[A], tp.Iterable[A], tp.AsyncIterable[A]],
    branches: int = 2,
    maxsize: tp.Union[int, tp.Sequence[int]] = 0,
) -> tp.Tuple[Stage[A], ...]:
    ...


@tp.overload
def fork(
    branches: int = 2,
    maxsize: tp.Union[int, tp.Sequence[int]] = 0,
) -> pypeln_utils.Partial[tp.Tuple[Stage[A], ...]]:
    ...


def fork(
    stage: tp.Union[
        Stage[A], tp.Iterable[A], tp.AsyncIterable[A], pypeln_utils.Undefined
    ] = pypeln_utils.UNDEFINED,
    branches: int = 2,
    maxsize: tp.Union[int, tp.Sequence[int]] = 0,
) -> tp.Union[tp.Tuple[Stage[A], ...], pypeln_utils.Partial[tp.Tuple[Stage[A], ...]]]:
    """
    Splits a stage into several branches that share a single run of the pipeline, so the same elements can be consumed independently by more than one caller. Each branch is a regular `pl.task.Stage` that yields every element emitted by the source stage and can be composed further (e.g. with `pl.task.map`, `pl.task.flat_map` or `pl.task.ordered`).

    ```python
    import pypeln as pl

    stage = pl.task.map(slow_fn, data, workers=4)
    proofs, catalog = pl.task.fork(stage, branches=2, maxsize=4)

    # each caller consumes its own branch, e.g. on interleaved iterators
    proofs = pl.task.ordered(proofs, stream=True)
    catalog = pl.task.ordered(catalog, stream=True)
    ```

    The shared pipeline starts the first time any branch is consumed and is never restarted:

    * Every branch gets its own queue with its own `maxsize` limit, so a slow caller only exerts backpressure through its own buffer and a cancelled caller only releases its own unused data; the remaining callers keep receiving every element.
    * If a branch is consumed again after being cancelled, the new subscription only receives the elements emitted from that handoff point on, the pipeline is not rewound and the other callers do not receive anything again.
    * Branches that are never consumed keep their (small) buffer full and eventually block the shared pipeline, mirroring the fact that unconfirmed data cannot be dropped; always consume or close every branch.

    Arguments:
        stage: A Stage, Iterable or AsyncIterable.
        branches: The number of branches (independent output stages) to create.
        maxsize: The maximum number of objects each branch can hold simultaneously. Either a single integer used by all branches or a sequence with one value per branch. If set to `0` (default) the branches can grow unbounded.

    Returns:
        If the `stage` parameter is given then this function returns a tuple with one `Stage` per branch, else it returns a `Partial`.
    """

    if isinstance(stage, pypeln_utils.Undefined):
        return pypeln_utils.Partial(
            lambda stage: fork(stage, branches=branches, maxsize=maxsize)
        )

    if branches < 1:
        raise ValueError(f"branches must be at least 1, got {branches}")

    if isinstance(maxsize, int):
        maxsizes = [maxsize] * branches
    else:
        maxsizes = list(maxsize)

        if len(maxsizes) != branches:
            raise ValueError(
                f"expected {branches} maxsize values, got {len(maxsizes)}"
            )

    stage = to_stage(stage, maxsize=0)
    context = ForkContext(stage=stage, maxsizes=maxsizes)

    return tuple(
        Stage(
            process_fn=ForkPump(context=context, branch=branch),
            workers=1,
            maxsize=maxsizes[branch],
            timeout=0,
            total_sources=1,
            dependencies=[],
            on_start=None,
            on_done=None,
            f_args=[],
        )
        for branch in range(branches)
    )
