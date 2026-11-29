import bisect
import typing as tp

from pypeln import utils as pypeln_utils
from pypeln.utils import A, B, T

from ..stage import Stage
from ..worker import ProcessFn, Worker
from .to_stage import to_stage


class Missing(tp.NamedTuple):
    """
    Placeholder value emitted by `pl.task.ordered(stage, stream=True)` in the position of a source element that completed without producing any output (e.g. it was empty or it was dropped/failed upstream). Its `index` attribute holds the source index of the missing position so callers can tell it apart from delivered elements and no later element takes its place.
    """

    index: tp.Tuple[int, ...]


class Ordered(tp.NamedTuple):
    stream: bool = False

    async def __call__(self, worker: Worker, **kwargs):
        if self.stream:
            await self.consume_stream(worker)
        else:
            await self.consume_all(worker)

    async def consume_all(self, worker: Worker):
        elems = []

        async for elem in worker.stage_params.input_queue:
            bisect.insort(elems, elem)

        for _ in range(len(elems)):
            await worker.stage_params.output_queues.put(elems.pop(0))

    async def consume_stream(self, worker: Worker):
        floor: int = 0
        seen: tp.Set[int] = set()
        strays: tp.List[pypeln_utils.Element] = []

        async for elem in worker.stage_params.input_queue:
            slot = elem.index[0] if elem.index else 0

            if slot < floor:
                # arrived after its position was already closed, keep it so it
                # can still be delivered (best effort) at the end
                strays.append(elem)
                continue

            seen.add(slot)

            if slot > floor:
                # positions below `slot` are definitely finished, emit a
                # placeholder for the ones that came up empty
                for missing_slot in range(floor, slot):
                    if missing_slot not in seen:
                        await worker.stage_params.output_queues.put(
                            pypeln_utils.Element(
                                index=(missing_slot,),
                                value=Missing(index=(missing_slot,)),
                            )
                        )

                floor = slot

            await worker.stage_params.output_queues.put(elem)

        for elem in sorted(strays):
            await worker.stage_params.output_queues.put(elem)


@tp.overload
def ordered(
    stage: tp.Union[Stage[A], tp.Iterable[A], tp.AsyncIterable[A]],
    maxsize: int = 0,
    stream: bool = False,
) -> Stage[A]:
    ...


@tp.overload
def ordered(
    maxsize: int = 0,
    stream: bool = False,
) -> pypeln_utils.Partial[Stage[A]]:
    ...


def ordered(
    stage: tp.Union[
        Stage[A], tp.Iterable[A], tp.AsyncIterable[A], pypeln_utils.Undefined
    ] = pypeln_utils.UNDEFINED,
    maxsize: int = 0,
    stream: bool = False,
) -> tp.Union[Stage[A], pypeln_utils.Partial[Stage[A]]]:
    """
    Creates a stage that sorts its elements based on their order of creation on the source iterable(s) of the pipeline.

    ```python
    import pypeln as pl
    import random
    import time

    def slow_squared(x):
        time.sleep(random.random())

        return x ** 2

    stage = range(5)
    stage = pl.process.map(slow_squared, stage, workers = 2)
    stage = pl.process.ordered(stage)

    print(list(stage)) # [0, 1, 4, 9, 16]
    ```

    !!! note
        `ordered` will work even if the previous stages are from different `pypeln` modules, but it may not work if you introduce an itermediate external iterable stage.

    !!! warning
        By default (`stream=False`) this stage will not yield util it accumulates all of the elements from the previous stage, use this only if all elements fit in memory.

    When `stream=True` the stage instead yields each element as soon as all the positions before it are definitely finished, so results come out in source order without waiting for the whole pipeline. Positions are numbered from `0` following the top-level source index. Positions that completed without producing any element (e.g. a `flat_map` that returned an empty iterable or a dropped/failed element) are emitted as a `pl.task.Missing` placeholder holding their source `index`, so callers can tell empty/finished positions apart and no later element takes their place. Elements are emitted in arrival order within the currently open position, so use a single ordered upstream worker (or small buffers that preserve order) if strict ordering inside each position is required; elements that arrive after their position was closed are delivered at the end.

    Arguments:
        stage: A Stage, Iterable, or AsyncIterable.
        maxsize: The maximum number of objects the stage can hold simultaneously, if set to `0` (default) then the stage can grow unbounded.
        stream: If `False` (default) accumulate all elements and sort them at the end (previous behavior, unchanged). If `True` yield elements in source order as soon as their position is reached, emitting `Missing` placeholders for positions that completed without elements.

    Returns:
        If the `stage` parameters is given then this function returns an iterable, else it returns a `Partial`.
    """

    if isinstance(stage, pypeln_utils.Undefined):
        return pypeln_utils.Partial(
            lambda stage: ordered(stage, maxsize=maxsize, stream=stream)
        )

    stage = to_stage(stage, maxsize=maxsize)

    return Stage(
        process_fn=Ordered(stream=stream),
        workers=1,
        maxsize=0,
        timeout=0,
        total_sources=1,
        dependencies=[stage],
        on_start=None,
        on_done=None,
        f_args=[],
    )
