import functools
import typing as tp
from dataclasses import dataclass

from pypeln import utils as pypeln_utils
from pypeln.utils import A, B, T

from ..close_receipt import ClosureTracker, resolve_close_options
from ..stage import Stage
from ..worker import ApplyProcess, ProcessFn, Worker
from .to_stage import to_stage


class MapFn(pypeln_utils.Protocol):
    def __call__(self, A, **kwargs) -> B:
        ...


@dataclass
class Map(ApplyProcess):
    f: MapFn

    def apply(self, worker: Worker, elem: tp.Any, **kwargs):
        if "element_index" in worker.f_args:
            kwargs["element_index"] = elem.index

        y = self.f(elem.value, **kwargs)
        worker.stage_params.output_queues.put(elem.set(y))


@tp.overload
def map(
    f: MapFn,
    stage: tp.Union[Stage[A], tp.Iterable[A]],
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    on_close: tp.Callable = None,
    close_receipts: tp.Any = None,
    close_tracker: tp.Optional[ClosureTracker] = None,
    receipts: tp.Any = None,
    on_shutdown: tp.Callable = None,
) -> Stage[B]:
    ...


@tp.overload
def map(
    f: MapFn,
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    on_close: tp.Callable = None,
    close_receipts: tp.Any = None,
    close_tracker: tp.Optional[ClosureTracker] = None,
    receipts: tp.Any = None,
    on_shutdown: tp.Callable = None,
) -> pypeln_utils.Partial[Stage[B]]:
    ...


def map(
    f: MapFn,
    stage: tp.Union[
        Stage[A], tp.Iterable[A], pypeln_utils.Undefined
    ] = pypeln_utils.UNDEFINED,
    workers: int = 1,
    maxsize: int = 0,
    timeout: float = 0,
    on_start: tp.Callable = None,
    on_done: tp.Callable = None,
    on_close: tp.Callable = None,
    close_receipts: tp.Any = None,
    close_tracker: tp.Optional[ClosureTracker] = None,
    receipts: tp.Any = None,
    on_shutdown: tp.Callable = None,
) -> tp.Union[Stage[B], pypeln_utils.Partial[Stage[B]]]:
    """
    Creates a stage that maps a function `f` over the data. Its intended to behave like python's built-in `map` function but with the added concurrency.

    ```python
    import pypeln as pl
    import time
    from random import random

    def slow_add1(x):
        time.sleep(random()) # <= some slow computation
        return x + 1

    data = range(10) # [0, 1, 2, ..., 9]
    stage = pl.thread.map(slow_add1, data, workers=3, maxsize=4)

    data = list(stage) # e.g. [2, 1, 5, 6, 3, 4, 7, 8, 9, 10]
    ```

    !!! note
        Because of concurrency order is not guaranteed.

    Arguments:
        f: A function with the signature `f(x) -> y`. `f` can accept special additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        stage: A Stage or Iterable.
        workers: The number of workers the stage should contain.
        maxsize: The maximum number of objects the stage can hold simultaneously, if set to `0` (default) then the stage can grow unbounded.
        timeout: Seconds before stoping the worker if its current task is not yet completed. Defaults to `0` which means its unbounded.
        on_start: A function with signature `on_start(worker_info?) -> kwargs?`, where `kwargs` can be a `dict` of keyword arguments that can be consumed by `f` and `on_done`. `on_start` can accept additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        on_done: A function with signature `on_done(stage_status?)`. This function is executed once per worker when the worker finishes. `on_done` can accept additional arguments by name as described in [Advanced Usage](https://cgarciae.github.io/pypeln/advanced/#dependency-injection).
        on_close: Optional guaranteed station return callback with signature `on_close(..., worker_info?, close_reason?)`. It is invoked exactly once per worker that successfully returned a resource from `on_start`, on normal completion, processing error and consumer early close. Any `on_start` kwargs (e.g. the unique `credential` and local `directory`) are injected by name. A closure receipt is published only after this callback returns.
        close_receipts: Optional receipt sink: a `pl.thread.ClosureTracker`, a `list` (receipts are appended), a `queue.Queue`, or a callable receiving each `CloseReceipt`. Use the tracker's `wait_receipt` / `receipts` to confirm which real stations have actually returned their resources. Aliases: `close_tracker`, `receipts`.
        on_shutdown: Alias for `on_close`.

    Returns:
        Returns a `Stage` if the `stage` parameters is given, else it returns a `Partial`.
    """

    close_fn, tracker = resolve_close_options(
        on_close=on_close,
        on_shutdown=on_shutdown,
        close_receipts=close_receipts,
        close_tracker=close_tracker,
        receipts=receipts,
    )

    if isinstance(stage, pypeln_utils.Undefined):
        return pypeln_utils.Partial(
            lambda stage: map(
                f,
                stage=stage,
                workers=workers,
                maxsize=maxsize,
                timeout=timeout,
                on_start=on_start,
                on_done=on_done,
                on_close=close_fn,
                close_receipts=tracker if tracker is not None else close_receipts,
            )
        )

    stage = to_stage(stage, maxsize=maxsize)

    return Stage(
        process_fn=Map(f),
        workers=workers,
        maxsize=maxsize,
        timeout=timeout,
        total_sources=stage.workers,
        dependencies=[stage],
        on_start=on_start,
        on_done=on_done,
        f_args=pypeln_utils.function_args(f),
        on_close=close_fn,
        close_tracker=tracker,
    )
