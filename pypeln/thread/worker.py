import threading
import time
import typing as tp
from dataclasses import dataclass, field

import stopit

from pypeln import utils as pypeln_utils

from . import utils
from .close_receipt import (
    CloseReason,
    ClosureTracker,
    StationLease,
    StationStartupError,
)
from .queue import IterableQueue, OutputQueues

WorkerConstructor = tp.Callable[[int, "StageParams", IterableQueue], "Worker"]
Kwargs = tp.Dict[str, tp.Any]
T = tp.TypeVar("T")


class ProcessFn(pypeln_utils.Protocol):
    def __call__(self, worker: "Worker", **kwargs):
        ...


class StageParams(tp.NamedTuple):
    input_queue: IterableQueue
    output_queues: OutputQueues
    namespace: utils.Namespace

    @classmethod
    def create(
        cls, input_queue: IterableQueue, output_queues: OutputQueues, total_workers: int
    ) -> "StageParams":
        return cls(
            namespace=utils.Namespace(active_workers=total_workers),
            input_queue=input_queue,
            output_queues=output_queues,
        )

    def worker_done(self):
        with self.namespace:
            self.namespace.active_workers -= 1


class WorkerInfo(tp.NamedTuple):
    index: int


@dataclass
class Worker(tp.Generic[T]):
    process_fn: ProcessFn
    index: int
    timeout: float
    stage_params: StageParams
    main_queue: IterableQueue
    on_start: tp.Optional[tp.Callable[..., Kwargs]]
    on_done: tp.Optional[tp.Callable[..., Kwargs]]
    f_args: tp.List[str]
    namespace: utils.Namespace = field(
        default_factory=lambda: utils.Namespace(done=False, task_start_time=None)
    )
    process: tp.Optional[threading.Thread] = None
    on_close: tp.Optional[tp.Callable[..., Kwargs]] = None
    close_tracker: tp.Optional[ClosureTracker] = None

    def __post_init__(self):
        self._stop_reason: tp.Optional[str] = None
        self._in_cleanup = False
        self._terminal = False

    def __call__(self):
        # Each thread generation (a timeout restart creates a new one) starts
        # with a fresh terminal-phase state.
        self._terminal = False
        self._in_cleanup = False

        worker_info = WorkerInfo(index=self.index)

        on_start_args: tp.List[str] = (
            pypeln_utils.function_args(self.on_start) if self.on_start else []
        )
        on_done_args: tp.List[str] = (
            pypeln_utils.function_args(self.on_done) if self.on_done else []
        )
        on_close_args: tp.List[str] = (
            pypeln_utils.function_args(self.on_close) if self.on_close else []
        )

        tracker = self.close_tracker
        if tracker is None and self.on_close is not None:
            # Direct Worker usage with an on_close but no explicit tracker still
            # gets the guaranteed exactly-once return path.
            tracker = ClosureTracker()

        kwargs: Kwargs = {}
        lease: tp.Optional[StationLease] = None
        phase = "startup"
        terminal_reason = CloseReason.COMPLETED
        terminal_error: tp.Optional[BaseException] = None

        try:
            if self.on_start is not None:
                on_start_kwargs = dict(worker_info=worker_info)
                kwargs = self.on_start(
                    **{
                        key: value
                        for key, value in on_start_kwargs.items()
                        if key in on_start_args
                    }
                )
            else:
                kwargs = {}

            if kwargs is None:
                kwargs = {}

            if not isinstance(kwargs, dict):
                raise StationStartupError(
                    f"worker {self.index} on_start must return a dict of resources, "
                    f"got {type(kwargs).__name__}"
                )

            # Register the raw on_start resource bundle before the framework
            # injects ``worker_info`` for dependency injection, otherwise an
            # empty/credential-less bundle could look like a valid resource.
            if tracker is not None:
                lease = tracker.register(worker_info, kwargs)
                if lease is None:
                    raise StationStartupError(
                        f"station {self.index} ({worker_info}) on_start did not return "
                        "a valid credential/resource; classified as a startup failure"
                    )

            kwargs.setdefault("worker_info", worker_info)

            phase = "processing"

            self.process_fn(
                self,
                **{key: value for key, value in kwargs.items() if key in self.f_args},
            )

            self.stage_params.worker_done()

            if self.on_done is not None:
                kwargs.setdefault(
                    "stage_status",
                    StageStatus(
                        namespace=self.stage_params.namespace,
                    ),
                )

                self.on_done(
                    **{
                        key: value
                        for key, value in kwargs.items()
                        if key in on_done_args
                    }
                )

            self.stage_params.output_queues.worker_done()

        except pypeln_utils.StopThreadException:
            self._terminal = True
            terminal_reason = self._stop_reason or CloseReason.STOPPED
        except BaseException as e:
            self._terminal = True
            terminal_error = e
            if phase == "startup" and tracker is not None:
                terminal_reason = CloseReason.STARTUP_FAILED
                tracker.record_startup_failure(
                    worker_info,
                    e,
                    kwargs=kwargs if isinstance(kwargs, dict) else None,
                )
            else:
                terminal_reason = CloseReason.PROCESSING_ERROR

            try:
                self.main_queue.raise_exception(e)
                time.sleep(0.001)
            except pypeln_utils.StopThreadException:
                pass
        finally:
            # Flag the terminal cleanup so an async stop requested concurrently
            # cannot interrupt the guaranteed resource return + receipt.
            self._in_cleanup = True
            self.namespace.done = True

            if lease is not None and tracker is not None:
                try:
                    self._close_station(
                        tracker=tracker,
                        lease=lease,
                        kwargs=kwargs,
                        worker_info=worker_info,
                        on_close_args=on_close_args,
                        reason=terminal_reason,
                        error=terminal_error,
                    )
                except BaseException:
                    # The receipt/return path must never take the worker thread
                    # down before the supervisor observes it finishing.
                    pass

    def _close_station(
        self,
        *,
        tracker: ClosureTracker,
        lease: StationLease,
        kwargs: Kwargs,
        worker_info: WorkerInfo,
        on_close_args: tp.List[str],
        reason: str,
        error: tp.Optional[BaseException],
    ) -> None:
        # "Close requested" is observable before the return action runs; the
        # receipt (and the lease closed event) only happens after it returns.
        tracker.mark_close_requested(lease, reason)

        close_error: tp.Optional[BaseException] = None
        try:
            if self.on_close is not None:
                close_kwargs = dict(kwargs)
                close_kwargs.setdefault("worker_info", worker_info)
                close_kwargs["close_reason"] = reason

                self.on_close(
                    **{
                        key: value
                        for key, value in close_kwargs.items()
                        if key in on_close_args
                    }
                )
        except BaseException as e:
            close_error = e
            try:
                self.main_queue.raise_exception(e)
                time.sleep(0.001)
            except pypeln_utils.StopThreadException:
                pass

        tracker.publish_receipt(
            lease,
            reason=reason,
            error=error,
            close_error=close_error,
        )

    def start(self):
        [self.process] = start_workers(self)

    def stop(self, reason: tp.Optional[str] = None):
        if self.process is None:
            return

        self.namespace.task_start_time = None

        if reason is not None:
            self._stop_reason = reason

        if not self.process.is_alive():
            return

        # The worker has already entered its own terminal path (error or stop
        # unwinding) and will run the guaranteed cleanup.  Do not inject a
        # redundant async exception into its return action.
        if self._terminal or self._in_cleanup:
            return

        stopit.async_raise(
            self.process.ident,
            pypeln_utils.StopThreadException,
        )

    def done(self):
        self.namespace.done = True

    def did_timeout(self):
        return (
            self.timeout
            and not self.namespace.done
            and self.namespace.task_start_time is not None
            and (time.time() - self.namespace.task_start_time > self.timeout)
        )

    @dataclass
    class MeasureTaskTime:
        worker: "Worker"

        def __enter__(self):
            self.worker.namespace.task_start_time = time.time()

        def __exit__(self, *args):
            self.worker.namespace.task_start_time = None

    def measure_task_time(self):
        return self.MeasureTaskTime(self)


class Applicable(pypeln_utils.Protocol):
    def apply(self, worker: "Worker", elem: tp.Any, **kwargs):
        ...


class ApplyProcess(ProcessFn, Applicable):
    def __call__(self, worker: Worker, **kwargs):
        for elem in worker.stage_params.input_queue:
            with worker.measure_task_time():
                self.apply(worker, elem, **kwargs)


class StageStatus:
    """
    Object passed to various `on_done` callbacks. It contains information about the stage in case book keeping is needed.
    """

    def __init__(self, namespace):
        self._namespace = namespace

    @property
    def done(self) -> bool:
        """
        `bool` : `True` if all workers finished.
        """
        return self._namespace.active_workers == 0

    @property
    def active_workers(self):
        """
        `int` : Number of active workers.
        """
        return self._namespace.active_workers

    def __str__(self):
        return (
            f"StageStatus(done = {self.done}, active_workers = {self.active_workers})"
        )


# ----------------------------------------------------------------
# create_daemon_workers
# ----------------------------------------------------------------


def start_workers(
    target: tp.Callable,
    n_workers: int = 1,
    args: tp.Tuple[tp.Any, ...] = tuple(),
    kwargs: tp.Optional[tp.Dict[tp.Any, tp.Any]] = None,
    use_threads: bool = True,
) -> tp.List[threading.Thread]:
    if kwargs is None:
        kwargs = {}

    workers = []

    for _ in range(n_workers):
        t = threading.Thread(target=target, args=args, kwargs=kwargs)
        t.daemon = True
        t.start()
        workers.append(t)

    return workers
