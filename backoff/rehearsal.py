# coding:utf-8
"""Offline what-if rehearsal of backoff retry plans.

This module replays :func:`backoff.on_predicate` / :func:`backoff.on_exception`
jobs against *scripted* fake interfaces and a virtual clock, so that a batch of
nightly collection jobs can be validated before it is sent to the real
machines. Nothing here ever sleeps for real or touches the network.

The first attempt of every job always starts at its registered start time:
rehearsal never postpones an already scheduled start. Only the waits emitted by
the backoff wait generator may be remapped, and then exclusively through one of
the short fixed tables handed to the whole batch. A table key may be either a
plain original wait value (applied to every wait class) or a
``(wait_class, original_wait)`` tuple (applied to that class only). Every job
sharing a wait class and an original wait value is therefore transformed by the
same entry.

Slots model the receiving unit's rule that a single device only exposes a few
collection windows per UTC period. Running an attempt occupies a slot for the
half-open interval ``[start, end)``; waiting between attempts occupies
nothing. Conflicts are therefore reported only for jobs whose actual running
intervals intersect on the same device.
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from backoff._common import _init_wait_gen, _maybe_call, _next_wait


# Public result containers --------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    """A single simulated invocation of a job's target function."""

    tries: int
    start: float
    duration: float
    end: float
    outcome: str  # "success" | "retry" | "giveup"
    value: Any = None
    exception: Optional[BaseException] = None
    # Wait the library would actually sleep for this attempt, i.e. the wait
    # generator value after jitter and the max_time clamp but before the
    # batch table is applied.
    original_wait: Optional[float] = None
    # Wait actually used in this replay after the batch table mapping.
    wait: Optional[float] = None


@dataclass(frozen=True)
class JobResult:
    """Outcome of replaying one job under a given wait table."""

    job_id: str
    device_id: str
    outcome: str  # "success" | "giveup"
    start: float
    end: float
    attempts: Tuple[Attempt, ...]
    original_waits: Tuple[float, ...]
    waits: Tuple[float, ...]
    wait_class: Optional[str]
    value: Any = None
    exception: Optional[BaseException] = None
    raise_on_giveup: bool = True

    @property
    def running_intervals(self) -> Tuple[Tuple[float, float], ...]:
        """Half-open ``[start, end)`` intervals of the actual attempts."""
        return tuple((a.start, a.end) for a in self.attempts)


@dataclass(frozen=True)
class Conflict:
    """Two attempts of different jobs overlapping on the same device."""

    device_id: str
    job_id: str
    other_job_id: str
    interval: Tuple[float, float]
    other_interval: Tuple[float, float]
    overlap: Tuple[float, float]


@dataclass(frozen=True)
class RehearsalReport:
    """The result of replaying the whole batch under one wait table."""

    table: Dict[Any, float]
    changed: Dict[Any, Tuple[float, float]]
    change_count: int
    success: bool
    results: Tuple[JobResult, ...]
    conflicts: Tuple[Conflict, ...]


# Scripted fake interface ----------------------------------------------------


@dataclass
class ScriptedCall:
    """One scripted invocation: its running duration and its outcome.

    ``value`` is returned for a predicate job or used as a plain successful
    return for an exception job. ``exception`` is raised instead when set.
    """

    duration: float
    value: Any = None
    exception: Optional[BaseException] = None


class ScriptedInterface:
    """A deterministic stand-in for the real collection endpoint.

    Each call pops the next scripted response, advances the virtual clock by
    the scripted running time, and never performs any real I/O or sleeping.
    """

    def __init__(self, calls: Sequence[ScriptedCall]):
        if not calls:
            raise ValueError("a scripted interface needs at least one call")
        self._script = list(calls)
        self._calls = list(calls)
        self.calls: List[ScriptedCall] = []

    def reset(self) -> None:
        """Restore every scripted response so the job can be replayed again.

        Each candidate wait table triggers a fresh replay, so the interface
        is re-armed to its original script before every run.
        """
        self._calls = list(self._script)
        self.calls = []

    def __call__(self) -> Any:
        if not self._calls:
            raise StopIteration("scripted interface has no response left")
        script = self._calls.pop(0)
        self.calls.append(script)
        clock.advance(script.duration)
        if script.exception is not None:
            raise script.exception
        return script.value


# Virtual clock --------------------------------------------------------------


class VirtualClock:
    """Monotonic, explicitly advanced clock. Time never passes on its own."""

    def __init__(self) -> None:
        self.now = 0.0

    def reset(self, now: float = 0.0) -> None:
        self.now = float(now)

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("the virtual clock cannot move backwards")
        self.now += float(seconds)


# Shared clock instance. Every replay resets it to the job's registered start,
# so no real time is ever spent waiting.
clock = VirtualClock()


# Job specification ----------------------------------------------------------


@dataclass
class Job:
    """A retryable collection job to rehearse.

    Args mirror the :func:`backoff.on_predicate` / :func:`backoff.on_exception`
    parameters so the replay follows the same retry rules.
    """

    job_id: str
    device_id: str
    start: float
    interface: ScriptedInterface
    mode: str  # "predicate" | "exception"
    wait_gen: Callable[..., Any]
    predicate: Optional[Callable[[Any], bool]] = None
    exception: Union[type, Tuple[type, ...], None] = None
    giveup: Optional[Callable[[BaseException], bool]] = None
    max_tries: Optional[int] = None
    max_time: Optional[float] = None
    jitter: Optional[Callable[[float], float]] = None
    raise_on_giveup: bool = True
    wait_class: Optional[str] = None
    wait_gen_kwargs: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in ("predicate", "exception"):
            raise ValueError("mode must be 'predicate' or 'exception'")
        if self.mode == "predicate" and self.predicate is None:
            self.predicate = lambda value: not value
        if self.mode == "exception" and self.exception is None:
            raise ValueError("exception jobs require an exception type")
        if self.giveup is None:
            self.giveup = lambda error: False


# Wait table handling --------------------------------------------------------


def _lookup_wait(
    table: Dict[Any, float], wait_class: Optional[str], original: float
) -> float:
    scoped = (wait_class, original)
    if scoped in table:
        return table[scoped]
    return table.get(original, original)


def _changes_from_results(
    results: Sequence["JobResult"],
) -> Dict[Any, Tuple[float, float]]:
    """Collect the distinct table entries that actually changed a wait.

    Keyed by ``(wait_class, original_wait)`` so every job sharing a wait class
    and an original value contributes at most one changed entry, mirroring the
    fixed-mapping rule.
    """
    changed: Dict[Any, Tuple[float, float]] = {}
    for result in results:
        for original, applied in zip(result.original_waits, result.waits):
            if applied != original:
                changed.setdefault(
                    (result.wait_class, original), (original, applied)
                )
    return changed


# Core replay ---------------------------------------------------------------


def replay_job(job: Job, table: Dict[Any, float]) -> JobResult:
    """Replay one job against the virtual clock and one wait table.

    The loop mirrors ``backoff._sync.retry_predicate`` /
    ``retry_exception``: elapsed time is measured at the start of each attempt,
    ``_next_wait`` applies jitter and the ``max_time`` clamp exactly as the
    library does, and only afterwards is the resulting wait item remapped
    through the batch table.
    """
    clock.reset(job.start)
    job.interface.reset()
    max_tries_value = _maybe_call(job.max_tries)
    max_time_value = _maybe_call(job.max_time)

    wait = _init_wait_gen(job.wait_gen, job.wait_gen_kwargs)
    attempts: List[Attempt] = []
    original_waits: List[float] = []
    applied_waits: List[float] = []

    tries = 0
    start_clock = job.start
    outcome = "giveup"
    final_value: Any = None
    final_exception: Optional[BaseException] = None

    while True:
        tries += 1
        attempt_start = clock.now
        elapsed = attempt_start - start_clock

        if job.mode == "predicate":
            ret = job.interface()
            attempt_end = clock.now
            duration = attempt_end - attempt_start
            final_value = ret

            if not job.predicate(ret):
                attempts.append(Attempt(tries, attempt_start,
                                        duration, attempt_end,
                                        "success", value=ret))
                outcome = "success"
                break

            exceeded = ((max_tries_value is not None
                         and tries == max_tries_value)
                        or (max_time_value is not None
                            and elapsed >= max_time_value))
            if exceeded:
                attempts.append(Attempt(tries, attempt_start,
                                        duration, attempt_end,
                                        "giveup", value=ret))
                break

            try:
                seconds = _next_wait(wait, ret, job.jitter, elapsed,
                                     max_time_value)
            except StopIteration:
                attempts.append(Attempt(tries, attempt_start,
                                        duration, attempt_end,
                                        "giveup", value=ret))
                break

            applied = _lookup_wait(table, job.wait_class, seconds)
            original_waits.append(seconds)
            applied_waits.append(applied)
            attempts.append(Attempt(tries, attempt_start,
                                    duration, attempt_end,
                                    "retry", value=ret,
                                    original_wait=seconds, wait=applied))
            clock.advance(applied)

        else:  # exception mode
            try:
                ret = job.interface()
            except job.exception as error:  # type: ignore[misc]
                attempt_end = clock.now
                duration = attempt_end - attempt_start
                final_exception = error

                must_giveup = (
                    bool(job.giveup(error))
                    or (max_tries_value is not None
                        and tries == max_tries_value)
                    or (max_time_value is not None
                        and elapsed >= max_time_value)
                )
                if must_giveup:
                    attempts.append(Attempt(tries, attempt_start,
                                            duration, attempt_end, "giveup",
                                            exception=error))
                    break

                try:
                    seconds = _next_wait(wait, error, job.jitter, elapsed,
                                         max_time_value)
                except StopIteration:
                    attempts.append(Attempt(tries, attempt_start,
                                            duration, attempt_end, "giveup",
                                            exception=error))
                    break

                applied = _lookup_wait(table, job.wait_class, seconds)
                original_waits.append(seconds)
                applied_waits.append(applied)
                attempts.append(Attempt(tries, attempt_start,
                                        duration, attempt_end,
                                        "retry", exception=error,
                                        original_wait=seconds, wait=applied))
                clock.advance(applied)
            else:
                attempt_end = clock.now
                duration = attempt_end - attempt_start
                final_value = ret
                attempts.append(Attempt(tries, attempt_start,
                                        duration, attempt_end,
                                        "success", value=ret))
                outcome = "success"
                break

    return JobResult(
        job_id=job.job_id,
        device_id=job.device_id,
        outcome=outcome,
        start=attempts[0].start,
        end=attempts[-1].end,
        attempts=tuple(attempts),
        original_waits=tuple(original_waits),
        waits=tuple(applied_waits),
        wait_class=job.wait_class,
        value=final_value,
        exception=final_exception,
        raise_on_giveup=job.raise_on_giveup,
    )


# Slot conflict detection ----------------------------------------------------


def _intersects(left: Tuple[float, float],
                right: Tuple[float, float]) -> Optional[Tuple[float, float]]:
    start = max(left[0], right[0])
    end = min(left[1], right[1])
    if start < end:  # half-open: touching at an endpoint is not an overlap
        return start, end
    return None


def find_conflicts(results: Sequence[JobResult]) -> Tuple[Conflict, ...]:
    """Return slot conflicts, only between actually intersecting runs.

    Jobs on different devices never conflict and waiting intervals are simply
    not part of any running interval, so they can never produce a record.
    """
    by_device: Dict[str, List[JobResult]] = {}
    for result in results:
        by_device.setdefault(result.device_id, []).append(result)

    conflicts: List[Conflict] = []
    for device_id, device_results in by_device.items():
        for index, result in enumerate(device_results):
            for other in device_results[index + 1:]:
                for interval in result.running_intervals:
                    for other_interval in other.running_intervals:
                        overlap = _intersects(interval, other_interval)
                        if overlap is None:
                            continue
                        conflicts.append(Conflict(
                            device_id=device_id,
                            job_id=result.job_id,
                            other_job_id=other.job_id,
                            interval=interval,
                            other_interval=other_interval,
                            overlap=overlap,
                        ))
    return tuple(conflicts)


# Batch planning -------------------------------------------------------------


def plan_batch(
    jobs: Sequence[Job],
    wait_tables: Optional[Sequence[Dict[Any, float]]] = None,
) -> Optional[RehearsalReport]:
    """Find the least-changed fixed wait table that lets every job finish.

    The identity table (change nothing) is always tried first, followed by the
    supplied short tables in order. A table is feasible only when every job
    succeeds and no slot conflict remains. Among feasible tables, the one
    changing the fewest original wait values wins; ties keep the earlier table.
    Returns ``None`` when no table can deliver the whole batch.

    Every replay independently resets the clock to the job's registered start,
    so the trial run never postpones an already scheduled start.
    """
    candidates: List[Dict[Any, float]] = [{}]
    if wait_tables:
        candidates.extend(dict(table) for table in wait_tables)

    feasible: List[RehearsalReport] = []
    for table in candidates:
        results = tuple(replay_job(job, table) for job in jobs)
        conflicts = find_conflicts(results)
        all_succeeded = all(result.outcome == "success" for result in results)
        if not all_succeeded or conflicts:
            continue
        changed = _changes_from_results(results)
        feasible.append(RehearsalReport(
            table=dict(table),
            changed=changed,
            change_count=len(changed),
            success=True,
            results=results,
            conflicts=(),
        ))

    if not feasible:
        return None
    return min(feasible, key=lambda report: report.change_count)


def rehearse(
    jobs: Sequence[Job],
    table: Optional[Dict[Any, float]] = None,
) -> RehearsalReport:
    """Replay the whole batch under one explicit wait table.

    Unlike :func:`plan_batch`, this always returns a report, including giveups
    and conflicts, which is useful for inspecting why a candidate table cannot
    be used.
    """
    chosen = dict(table or {})
    results = tuple(replay_job(job, chosen) for job in jobs)
    conflicts = find_conflicts(results)
    changed = _changes_from_results(results)
    return RehearsalReport(
        table=chosen,
        changed=changed,
        change_count=len(changed),
        success=all(result.outcome == "success" for result in results)
        and not conflicts,
        results=results,
        conflicts=conflicts,
    )
