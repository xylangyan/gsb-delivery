###############################################################################
# Reusable ProcessPoolExecutor
#
# author: Thomas Moreau and Olivier Grisel
#

from __future__ import annotations

import time
import warnings
import threading
import multiprocessing as mp

from .process_executor import ProcessPoolExecutor, EXTRA_QUEUED_CALLS
from .backend.context import cpu_count
from .backend import get_context

__all__ = ["get_reusable_executor"]


class _ExecutorStorage(threading.local):
    """Cache a thread-local executor"""

    executor: _ReusablePoolExecutor | None = None
    executor_key: tuple | None = None
    executor_initargs: tuple | None = None


# Lock for id management:
_executor_lock = threading.RLock()
_next_executor_id = 0

# Thread-local executor storage:
_executor_storage = _ExecutorStorage()


# Immutable types that can be embedded as is in a configuration spec.
_ATOMIC_TYPES = (type(None), bool, int, float, complex, str, bytes)

# Private marker used in configuration specs to refer to an already seen
# container. As it is private to this module, user-provided objects cannot
# collide with it.
_SHARED_CONTAINER = object()


def _config_spec(obj, memo):
    """Build a canonical fingerprint of a configuration object graph.

    Plain-data containers are replaced by ``(type, index, items)`` tuples
    where ``index`` identifies each distinct container, so that two graphs
    only have equal specs when they hold equal contents *and* share
    containers in the same places (same aliasing structure). Any other
    object is embedded as is and compared with ``==`` later on. The
    resulting spec only contains immutable containers and is therefore safe
    to keep as a reference key.
    """
    obj_type = type(obj)
    if obj_type in _ATOMIC_TYPES:
        return obj
    if obj_type is list or obj_type is tuple:
        obj_id = id(obj)
        if obj_id in memo:
            return (_SHARED_CONTAINER, memo[obj_id])
        memo[obj_id] = index = len(memo)
        return (
            obj_type,
            index,
            tuple(_config_spec(item, memo) for item in obj),
        )
    if obj_type is dict:
        obj_id = id(obj)
        if obj_id in memo:
            return (_SHARED_CONTAINER, memo[obj_id])
        memo[obj_id] = index = len(memo)
        items = sorted(obj.items(), key=lambda item: repr(item[0]))
        return (
            obj_type,
            index,
            tuple(
                (_config_spec(key, memo), _config_spec(value, memo))
                for key, value in items
            ),
        )
    return obj


def _same_config_graph(new, old, memo=None, reverse_memo=None):
    """Tell whether two config graphs are identical, sharing included.

    This is a fast path for the common case of a configuration being
    resubmitted unchanged: containers are compared by identity so that
    large shared structures are not inspected again. Atoms fall back to
    ``==``. The two ``memo`` dicts map already visited containers of one
    graph to their counterpart in the other graph, so that both graphs
    are guaranteed to exhibit the same aliasing structure.
    """
    if memo is None:
        memo, reverse_memo = {}, {}
    new_type = type(new)
    if new_type is not type(old):
        return False
    if new_type is list or new_type is tuple or new_type is dict:
        old_id = id(old)
        if old_id in memo:
            # The reference graph shares this container with an already
            # visited position: the new graph must share it in the exact
            # same way for the aliasing structures to match.
            return memo[old_id] is new
        new_id = id(new)
        if new_id in reverse_memo:
            # Symmetrically, a container shared by the new graph must be
            # shared by the reference graph in the same places.
            return reverse_memo[new_id] is old
        memo[old_id] = new
        reverse_memo[new_id] = old
        if new is old:
            return True
        if new_type is dict:
            if len(new) != len(old):
                return False
            new_items = list(new.items())
            old_items = list(old.items())
            if [key for key, _ in new_items] != [
                key for key, _ in old_items
            ]:
                return False
            return all(
                _same_config_graph(new_value, old_value, memo, reverse_memo)
                for (_, new_value), (_, old_value) in zip(
                    new_items, old_items
                )
            )
        if len(new) != len(old):
            return False
        return all(
            _same_config_graph(new_item, old_item, memo, reverse_memo)
            for new_item, old_item in zip(new, old)
        )
    return new is old or new == old


def _env_key(env):
    # Turn the environment overrides into an immutable, order-insensitive
    # key so that later mutations of the dict passed by the caller cannot
    # corrupt the stored key.
    if env is None:
        return None
    return tuple(sorted(env.items(), key=repr))


def _cheap_config_key(kwargs):
    return (
        kwargs["context"],
        kwargs["timeout"],
        kwargs["job_reducers"],
        kwargs["result_reducers"],
        kwargs["initializer"],
        _env_key(kwargs["env"]),
    )


def _config_matches(kwargs, storage):
    """Tell whether the requested config matches the stored executor's."""
    key = storage.executor_key
    if key is None:
        return False
    if _cheap_config_key(kwargs) != key[0]:
        return False
    initargs = kwargs["initargs"]
    try:
        if _same_config_graph(initargs, storage.executor_initargs):
            return True
    except Exception:
        # Some user objects raise when compared: fall back to the
        # canonical spec comparison below.
        pass
    return _config_spec(initargs, {}) == key[1]


def _get_next_executor_id():
    """Ensure that each successive executor instance has a unique, monotonic id.

    The purpose of this monotonic id is to help debug and test automated
    instance creation.
    """
    global _next_executor_id
    with _executor_lock:
        executor_id = _next_executor_id
        _next_executor_id += 1
        return executor_id


def get_reusable_executor(
    max_workers=None,
    context=None,
    timeout=10,
    kill_workers=False,
    reuse="auto",
    job_reducers=None,
    result_reducers=None,
    initializer=None,
    initargs=(),
    env=None,
):
    """Return the current ReusableExecutor instance for the current thread.

    Start a new instance if it has not been started already or if the previous
    instance was left in a broken state.

    If the previous instance does not have the requested number of workers, the
    executor is dynamically resized to adjust the number of workers prior to
    returning.

    Reusing an instance (per thread) spares the overhead of starting new
    worker processes and importing common python packages each time.

    ``max_workers`` controls the maximum number of tasks that can be running in
    parallel in worker processes. By default this is set to the number of
    CPUs on the host.

    Setting ``timeout`` (in seconds) makes idle workers automatically shutdown
    so as to release system resources. New workers are respawn upon submission
    of new tasks so that ``max_workers`` are available to accept the newly
    submitted tasks. Setting ``timeout`` to around 100 times the time required
    to spawn new processes and import packages in them (on the order of 100ms)
    ensures that the overhead of spawning workers is negligible.

    Setting ``kill_workers=True`` makes it possible to forcibly interrupt
    previously spawned jobs to get a new instance of the reusable executor
    with new constructor argument values.

    The ``job_reducers`` and ``result_reducers`` are used to customize the
    pickling of tasks and results send to the executor.

    When provided, the ``initializer`` is run first in newly spawned
    processes with argument ``initargs``.

    The environment variable in the child process are a copy of the values in
    the main process. One can provide a dict ``{ENV: VAL}`` where ``ENV`` and
    ``VAL`` are string literals to overwrite the environment variable ``ENV``
    in the child processes to value ``VAL``. The environment variables are set
    in the children before any module is loaded. This only works with the
    ``loky`` context.
    """
    _executor, _ = _ReusablePoolExecutor.get_reusable_executor(
        max_workers=max_workers,
        context=context,
        timeout=timeout,
        kill_workers=kill_workers,
        reuse=reuse,
        job_reducers=job_reducers,
        result_reducers=result_reducers,
        initializer=initializer,
        initargs=initargs,
        env=env,
    )
    return _executor


class _ReusablePoolExecutor(ProcessPoolExecutor):
    def __init__(
        self,
        max_workers=None,
        context=None,
        timeout=None,
        executor_id=0,
        job_reducers=None,
        result_reducers=None,
        initializer=None,
        initargs=(),
        env=None,
    ):
        super().__init__(
            max_workers=max_workers,
            context=context,
            timeout=timeout,
            job_reducers=job_reducers,
            result_reducers=result_reducers,
            initializer=initializer,
            initargs=initargs,
            env=env,
        )
        self.executor_id = executor_id

    @classmethod
    def get_reusable_executor(
        cls,
        max_workers=None,
        context=None,
        timeout=10,
        kill_workers=False,
        reuse="auto",
        job_reducers=None,
        result_reducers=None,
        initializer=None,
        initargs=(),
        env=None,
    ):
        executor = _executor_storage.executor

        if max_workers is None:
            if reuse is True and executor is not None:
                max_workers = executor._max_workers
            else:
                max_workers = cpu_count()
        elif max_workers <= 0:
            raise ValueError(
                f"max_workers must be greater than 0, got {max_workers}."
            )

        if isinstance(context, str):
            context = get_context(context)
        if context is not None and context.get_start_method() == "fork":
            raise ValueError(
                "Cannot use reusable executor with the 'fork' context"
            )

        kwargs = dict(
            context=context,
            timeout=timeout,
            job_reducers=job_reducers,
            result_reducers=result_reducers,
            initializer=initializer,
            initargs=initargs,
            env=env,
        )
        if executor is None:
            is_reused = False
            mp.util.debug(f"Create a executor with max_workers={max_workers}.")
            executor_id = _get_next_executor_id()
            _executor_storage.executor_key = (
                _cheap_config_key(kwargs),
                _config_spec(kwargs["initargs"], {}),
            )
            _executor_storage.executor_initargs = kwargs["initargs"]
            _executor_storage.executor = executor = cls(
                max_workers=max_workers,
                executor_id=executor_id,
                **kwargs,
            )
        else:
            if reuse == "auto":
                reuse = _config_matches(kwargs, _executor_storage)
            if (
                executor._flags.broken
                or executor._flags.shutdown
                or not reuse
                or executor.queue_size < max_workers
            ):
                if executor._flags.broken:
                    reason = "broken"
                elif executor._flags.shutdown:
                    reason = "shutdown"
                elif executor.queue_size < max_workers:
                    # Do not reuse the executor if the queue size is too
                    # small as this would lead to limited parallelism.
                    reason = "queue size is too small"
                else:
                    reason = "arguments have changed"
                mp.util.debug(
                    "Creating a new executor with max_workers="
                    f"{max_workers} as the previous instance cannot be "
                    f"reused ({reason})."
                )
                executor.shutdown(wait=True, kill_workers=kill_workers)
                _executor_storage.executor = None
                _executor_storage.executor_key = None
                _executor_storage.executor_initargs = None
                return cls.get_reusable_executor(
                    max_workers=max_workers, **kwargs
                )
            else:
                mp.util.debug(
                    "Reusing existing executor with "
                    f"max_workers={executor._max_workers}."
                )
                is_reused = True
                executor._resize(max_workers)

        return executor, is_reused

    def _resize(self, max_workers):
        if max_workers is None:
            raise ValueError("Trying to resize with max_workers=None")
        elif max_workers == self._max_workers:
            return

        if self._executor_manager_thread is None:
            # If the executor_manager_thread has not been started
            # then no processes have been spawned and we can just
            # update _max_workers and return
            self._max_workers = max_workers
            return

        self._wait_job_completion()

        # Some process might have returned due to timeout so check how many
        # children are still alive. Use the _process_management_lock to
        # ensure that no process are spawned or timeout during the resize.
        with self._processes_management_lock:
            processes = list(self._processes.values())
            nb_children_alive = sum(p.is_alive() for p in processes)
            self._max_workers = max_workers
            for _ in range(max_workers, nb_children_alive):
                self._call_queue.put(None)
        while len(self._processes) > max_workers and not self._flags.broken:
            time.sleep(1e-3)

        self._adjust_process_count()
        processes = list(self._processes.values())
        while not all(p.is_alive() for p in processes):
            time.sleep(1e-3)

    def _wait_job_completion(self):
        """Wait for the cache to be empty before resizing the pool."""
        # Issue a warning to the user about the bad effect of this usage.
        if self._pending_work_items:
            warnings.warn(
                "Trying to resize an executor with running jobs: "
                "waiting for jobs completion before resizing.",
                UserWarning,
            )
            mp.util.debug(
                f"Executor {self.executor_id} waiting for jobs completion "
                "before resizing"
            )
        # Wait for the completion of the jobs
        while self._pending_work_items:
            time.sleep(1e-3)

    def _setup_queues(self, job_reducers, result_reducers):
        # As this executor can be resized, use a large queue size to avoid
        # underestimating capacity and introducing overhead
        # Also handle the case where the user set max_workers to a value larger
        # than cpu_count(), to avoid limiting the number of parallel jobs.

        min_queue_size = max(cpu_count(), self._max_workers)
        self.queue_size = 2 * min_queue_size + EXTRA_QUEUED_CALLS
        super()._setup_queues(
            job_reducers, result_reducers, queue_size=self.queue_size
        )
