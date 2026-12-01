import asyncio
import functools
import typing as tp
from dataclasses import dataclass

from pypeln import utils as pypeln_utils
from pypeln.utils import A, B, T

from ..stage import Stage
from ..worker import ApplyProcess, ProcessFn, Worker
from .to_stage import to_stage


class FlatMapFn(pypeln_utils.Protocol):
    def __call__(
        self, A, **kwargs
    ) -> tp.Union[tp.Iterable[B], tp.AsyncIterable[B], tp.Awaitable[tp.Iterable]]:
        ...


@dataclass
class FlatMap(ApplyProcess):
    f: FlatMapFn
    handoff: tp.Optional[tp.Any] = None

    async def apply(self, worker: Worker, elem: tp.Any, **kwargs):
        if "element_index" in worker.f_args:
            kwargs["element_index"] = elem.index

        handoff = self.handoff
        order_id = handoff.start_order(elem.value) if handoff is not None else None

        try:
            ys: tp.Union[
                tp.Iterable[pypeln_utils.Element],
                tp.AsyncIterable[pypeln_utils.Element],
                tp.Awaitable[tp.Iterable],
            ] = self.f(elem.value, **kwargs)

            if isinstance(ys, tp.AsyncIterable):
                i = 0
                async for y in ys:
                    elem_y = pypeln_utils.Element(index=elem.index + (i,), value=y)
                    if handoff is not None:
                        line_no = handoff.extract_line_no(
                            y, fallback=elem_y.index[-1] if elem_y.index else i
                        )
                        handoff.note_produced(order_id, line_no, y, elem_y.index)
                    await worker.stage_params.output_queues.put(elem_y)
                    i += 1
            else:
                if isinstance(ys, tp.Awaitable):
                    ys = await ys

                for i, y in enumerate(ys):
                    elem_y = pypeln_utils.Element(index=elem.index + (i,), value=y)
                    if handoff is not None:
                        line_no = handoff.extract_line_no(
                            y, fallback=elem_y.index[-1] if elem_y.index else i
                        )
                        handoff.note_produced(order_id, line_no, y, elem_y.index)
                    await worker.stage_params.output_queues.put(elem_y)
        except asyncio.CancelledError:
            if handoff is not None:
                handoff.note_source_cancelled(order_id)
            raise
        except BaseException as exc:
            if handoff is not None:
                handoff.note_source_failed(order_id, exc)
            raise
        else:
            if handoff is not None:
                handoff.note_source_finished(order_id)


@tp.overload
def flat_map(
    f: FlatMapFn,
    stage: tp.Union[Stage[A], tp.Iterable[A], tp.AsyncIterable[A]],
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    handoff: tp.Optional[tp.Any] = None,
) -> Stage[B]:
    ...


@tp.overload
def flat_map(
    f: FlatMapFn,
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    handoff: tp.Optional[tp.Any] = None,
) -> pypeln_utils.Partial[Stage[B]]:
    ...


def flat_map(
    f: FlatMapFn,
    stage: tp.Union[
        Stage[A], tp.Iterable[A], tp.AsyncIterable[A], pypeln_utils.Undefined
    ] = pypeln_utils.UNDEFINED,
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    handoff: tp.Optional[tp.Any] = None,
    ledger: tp.Optional[tp.Any] = None,
    view: tp.Optional[tp.Any] = None,
) -> tp.Union[Stage[B], pypeln_utils.Partial[Stage[B]]]:
    """
    Creates a stage that maps a function `f` over the data, however unlike `pypeln.process.map` in this case `f` returns an iterable. As its name implies, `flat_map` will flatten out these iterables so the resulting stage just contains their elements.

    ```python
    import pypeln as pl
    import time
    from random import random

    def slow_integer_pair(x):
        time.sleep(random()) # <= some slow computation

        if x == 0:
            yield x
        else:
            yield x
            yield -x

    data = range(10) # [0, 1, 2, ..., 9]
    stage = pl.process.flat_map(slow_integer_pair, data, workers=3, maxsize=4)

    list(stage) # e.g. [2, -2, 3, -3, 0, 1, -1, 6, -6, 4, -4, ...]
    ```

    !!! note
        Because of concurrency order is not guaranteed.

    `flat_map` is a more general operation, you can actually implement `pypeln.process.map` and `pypeln.process.filter` with it, for example:

    ```python
    import pypeln as pl

    pl.process.map(f, stage) = pl.process.flat_map(lambda x: [f(x)], stage)
    pl.process.filter(f, stage) = pl.process.flat_map(lambda x: [x] if f(x) else [], stage)
    ```

    Using `flat_map` with a generator function is very useful as e.g. you are able to filter out unwanted elements when there are exceptions, missing data, etc.

    Arguments:
        f: A function with signature `f(x) -> iterable`. `f` can accept additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        stage: A Stage, Iterable or AsyncIterable.
        workers: The number of workers the stage should contain.
        maxsize: The maximum number of objects the stage can hold simultaneously, if set to `0` (default) then the stage can grow unbounded.
        timeout: Seconds before stoping the worker if its current task is not yet completed. Defaults to `0` which means its unbounded.
        on_start: A function with signature `on_start(worker_info?) -> kwargs?`, where `kwargs` can be a `dict` of keyword arguments that can be consumed by `f` and `on_done`. `on_start` can accept additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        on_done: A function with signature `on_done(stage_status?)`. This function is executed once per worker when the worker finishes. `on_done` can accept additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        handoff: Optional `pypeln.task.HandoffLedger` (also available as `HandoffView`) that enables the handoff view. When given, the stage records a receipt per stable source order id and a handoff record per original line number, distinguishing zero-row completion, reader failure (with the rows already handed downstream) and early-consumer cancellation (rows still queued are not counted as delivered). When omitted (the default) `flat_map` behaves exactly as before and yields the flattened values. `ledger` and `view` are accepted as alternative keyword names for the same object.

    Returns:
        Returns a `Stage` if the `stage` parameters is given, else it returns a `Partial`.
    """

    if handoff is None:
        handoff = ledger if ledger is not None else view

    if isinstance(stage, pypeln_utils.Undefined):
        return pypeln_utils.Partial(
            lambda stage: flat_map(
                f,
                stage=stage,
                workers=workers,
                maxsize=maxsize,
                timeout=timeout,
                on_start=on_start,
                on_done=on_done,
                handoff=handoff,
            )
        )

    stage = to_stage(stage, maxsize=maxsize)

    return Stage(
        process_fn=FlatMap(f, handoff=handoff),
        workers=workers,
        maxsize=maxsize,
        timeout=timeout,
        total_sources=1,
        dependencies=[stage],
        on_start=on_start,
        on_done=on_done,
        f_args=pypeln_utils.function_args(f),
        handoff=handoff,
    )
