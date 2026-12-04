"""
Station closure receipts (工位收口回单) for the ``thread`` module.

A *station* is one thread worker that owns a local resource (for example a
temporary intake directory together with a run-unique credential).  The
resource is opened in the worker's ``on_start`` callback and returned once by
the optional ``on_close`` callback.

A :class:`ClosureTracker` collects :class:`CloseReceipt` objects.  A receipt is
only published *after* the station's return action (``on_close``) has actually
finished, so a receipt is a real confirmation that the resource was given
back -- never an inference from worker counters or from a stop request.

The feature is opt-in and only targets cooperative Python thread stations and
local resources that can stop inside a short segment; uninterruptible external
calls running inside a worker thread are outside its scope.
"""

import itertools
import queue
import threading
import time
import typing as tp
from dataclasses import dataclass, field

__all__ = [
    "CloseReason",
    "CloseReceipt",
    "ClosureReceipt",
    "StationCloseReceipt",
    "StationLease",
    "ClosureTracker",
    "CloseReceiptTracker",
    "CloseReceiptLog",
    "ClosureRegistry",
    "ReceiptTracker",
    "StationStartupError",
    "coerce_close_tracker",
    "resolve_close_options",
]


class CloseReason:
    """Reason why a station was closed / a receipt was produced.

    String constants are used so receipts compare equal to plain strings and
    remain easy to serialize or assert against.
    """

    #: The processing loop drained its input and the worker finished normally.
    COMPLETED = "completed"
    #: The consumer closed the iteration early (``break`` / generator close).
    CONSUMER_CLOSED = "consumer_closed"
    #: The station's processing function raised an error; the original error
    #: is still propagated to the consumer.
    PROCESSING_ERROR = "processing_error"
    #: ``on_start`` did not return a valid credential/resource; the station was
    #: classified as a startup failure and no resource was registered.
    STARTUP_FAILED = "startup_failed"
    #: The worker was stopped while shutting down (for example because a
    #: sibling station failed or a timeout fired).
    STOPPED = "stopped"
    #: The worker was stopped by the timeout supervisor and is being restarted.
    TIMEOUT = "timeout"
    #: The return action (``on_close``) itself raised.
    CLOSE_FAILED = "close_failed"


class StationStartupError(Exception):
    """Raised (and reported back to the consumer) when a station cannot start
    because its ``on_start`` callback did not hand out a valid credential.

    It is deliberately specific so a startup failure can be told apart from a
    processing error of an already registered station.
    """


@dataclass(frozen=True)
class CloseReceipt:
    """A single station closure receipt (工位收口回单).

    Attributes:
        sequence: Monotonic, tracker-wide receipt number.
        station_index: Real worker index (``worker_info.index``).
        station_name: Real station name when derivable from the credential or
            the ``on_start`` bundle (e.g. ``"A"`` / ``"B"``), else ``None``.
        credential: The run-unique credential/resource bundle that was
            registered by ``on_start`` and returned by ``on_close``.  It is
            ``None`` for :data:`CloseReason.STARTUP_FAILED` records because no
            credential was ever registered.
        reason: One of :class:`CloseReason`.
        error: The original terminal error of the station itself (for example
            the processing exception of a bad station), if any.  The same
            exception object is propagated to the consumer through pypeln's
            normal error channel.
        close_error: Error raised by the return action, if the return attempt
            failed.
        lease_id: Identity of the specific worker generation/lease.  A worker
            restarted after a timeout gets a fresh lease and a fresh receipt.
        timestamp: ``time.time()`` at which the receipt was published, i.e.
            after the return action completed.
    """

    sequence: int
    station_index: int
    reason: str
    credential: tp.Any = None
    station_name: tp.Optional[str] = None
    worker_info: tp.Any = None
    error: tp.Optional[BaseException] = None
    close_error: tp.Optional[BaseException] = None
    lease_id: int = 0
    timestamp: float = field(default_factory=time.time)

    @property
    def station(self) -> tp.Tuple[int, tp.Optional[str]]:
        """The real station identity as ``(index, name)``."""
        return self.station_index, self.station_name

    @property
    def closed_successfully(self) -> bool:
        """``True`` when the registered resource return action did not raise."""
        return self.close_error is None and self.reason != CloseReason.STARTUP_FAILED


# Backwards/naming aliases for the receipt type.
ClosureReceipt = CloseReceipt
StationCloseReceipt = CloseReceipt


@dataclass
class StationLease:
    """Internal registration of one ``on_start`` resource for one worker run."""

    lease_id: int
    station_index: int
    station_name: tp.Optional[str]
    credential: tp.Any
    kwargs: tp.Dict[str, tp.Any]
    worker_info: tp.Any = None
    registered_at: float = field(default_factory=time.time)
    close_requested: threading.Event = field(default_factory=threading.Event)
    closed: threading.Event = field(default_factory=threading.Event)
    reason: tp.Optional[str] = None
    receipt: tp.Optional[CloseReceipt] = None

    def request_close(self, reason: str) -> None:
        self.reason = reason
        self.close_requested.set()

    def mark_closed(self, receipt: CloseReceipt) -> None:
        self.receipt = receipt
        self.closed.set()


_ReceiptSink = tp.Union[
    "ClosureTracker",
    tp.List[CloseReceipt],
    "queue.Queue[CloseReceipt]",
    tp.Callable[[CloseReceipt], None],
    None,
]

_CREDENTIAL_KEYS = ("credential", "credentials", "token", "cred")
_NAME_KEYS = ("station_name", "station", "name")


class ClosureTracker:
    """Thread-safe collector and coordinator for station closure receipts.

    Pass an instance as ``close_receipts=`` (or ``close_tracker=``) to
    :func:`pypeln.thread.map`, :func:`pypeln.thread.filter`,
    :func:`pypeln.thread.flat_map` or :func:`pypeln.thread.each`, together with
    an ``on_close`` callback that performs the actual resource return.

    The tracker keeps every receipt in :attr:`receipts`, exposes
    :meth:`wait_receipt` / :meth:`wait_close_requested` for deterministic
    orchestration, and can additionally fan receipts out to a sink::

        tracker = pl.thread.ClosureTracker()
        stage = pl.thread.map(
            clean, data, workers=2,
            on_start=open_station,
            on_close=close_station,
            close_receipts=tracker,
        )
        list(stage)
        for receipt in tracker.receipts:
            ...

    A plain ``list``, :class:`queue.Queue` or callable may also be passed as
    ``close_receipts``; it is wrapped in a tracker and receives every receipt.
    """

    def __init__(
        self,
        sink: _ReceiptSink = None,
        *,
        credential_key: str = "credential",
    ) -> None:
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._receipts: tp.List[CloseReceipt] = []
        self._startup_failures: tp.List[CloseReceipt] = []
        self._leases: tp.Dict[int, StationLease] = {}
        self._leases_by_station: tp.Dict[int, tp.List[StationLease]] = {}
        self._sequence = itertools.count(1)
        self._lease_sequence = itertools.count(1)
        self.credential_key = credential_key
        self._sink = self._build_sink(sink)

    @staticmethod
    def _build_sink(
        sink: _ReceiptSink,
    ) -> tp.Optional[tp.Callable[[CloseReceipt], None]]:
        if sink is None:
            return None
        if isinstance(sink, ClosureTracker):
            # Nested tracker: forward receipts into it as well.
            return sink._publish  # type: ignore[attr-defined]
        if isinstance(sink, list):
            def _append(receipt: CloseReceipt) -> None:
                sink.append(receipt)

            return _append
        if isinstance(sink, queue.Queue):
            return sink.put
        if callable(sink):
            return sink
        raise TypeError(
            "close_receipts must be a ClosureTracker, list, queue.Queue, "
            f"callable or None, got {type(sink)!r}"
        )

    # ------------------------------------------------------------------
    # Worker-facing API (called from worker threads)
    # ------------------------------------------------------------------

    def register(
        self,
        worker_info: tp.Any,
        kwargs: tp.Dict[str, tp.Any],
    ) -> tp.Optional[StationLease]:
        """Register the resource returned by a worker's ``on_start``.

        Returns the lease when a valid credential/resource bundle was given,
        or ``None`` when initialization produced no usable credential (the
        caller then raises :class:`StationStartupError`).
        """
        kwargs = kwargs or {}
        station_index = int(getattr(worker_info, "index", 0))

        credential = self._resolve_credential(kwargs)
        if credential is None:
            # An empty / credential-less on_start result is a startup failure.
            return None

        station_name = self._resolve_name(kwargs, credential)
        lease = StationLease(
            lease_id=next(self._lease_sequence),
            station_index=station_index,
            station_name=station_name,
            credential=credential,
            kwargs=dict(kwargs),
            worker_info=worker_info,
        )

        with self._condition:
            self._leases[lease.lease_id] = lease
            self._leases_by_station.setdefault(station_index, []).append(lease)
            self._condition.notify_all()

        return lease

    def mark_close_requested(self, lease: StationLease, reason: str) -> None:
        """Mark that the framework has begun closing a registered station.

        This happens *before* ``on_close`` runs, so observers can distinguish
        "close requested" from "resource actually returned" (the latter is
        signalled by the receipt / :attr:`StationLease.closed` event).
        """
        lease.request_close(reason)
        with self._condition:
            self._condition.notify_all()

    def publish_receipt(
        self,
        lease: StationLease,
        *,
        reason: str,
        error: tp.Optional[BaseException] = None,
        close_error: tp.Optional[BaseException] = None,
    ) -> CloseReceipt:
        """Create and publish the receipt for a completed return action."""
        receipt = CloseReceipt(
            sequence=next(self._sequence),
            station_index=lease.station_index,
            station_name=lease.station_name,
            credential=lease.credential,
            worker_info=lease.worker_info,
            reason=reason,
            error=error,
            close_error=close_error,
            lease_id=lease.lease_id,
        )
        lease.mark_closed(receipt)
        self._publish(receipt)
        return receipt

    def record_startup_failure(
        self,
        worker_info: tp.Any,
        error: BaseException,
        *,
        station_name: tp.Optional[str] = None,
        kwargs: tp.Optional[tp.Dict[str, tp.Any]] = None,
    ) -> CloseReceipt:
        """Record a station that failed before a resource could be registered."""
        station_index = int(getattr(worker_info, "index", 0))
        if station_name is None and kwargs:
            station_name = self._resolve_name(kwargs, None)

        receipt = CloseReceipt(
            sequence=next(self._sequence),
            station_index=station_index,
            station_name=station_name,
            credential=None,
            worker_info=worker_info,
            reason=CloseReason.STARTUP_FAILED,
            error=error,
        )
        with self._condition:
            self._startup_failures.append(receipt)
            self._receipts.append(receipt)
            sink = self._sink
        if sink is not None:
            try:
                sink(receipt)
            except Exception:
                # A faulty user sink must not break station shutdown.
                pass
        with self._condition:
            self._condition.notify_all()
        return receipt

    def _publish(self, receipt: CloseReceipt) -> None:
        with self._condition:
            self._receipts.append(receipt)
            sink = self._sink
        if sink is not None:
            try:
                sink(receipt)
            except Exception:
                # Receipt fan-out errors must not mask the real lifecycle.
                pass
        with self._condition:
            self._condition.notify_all()

    # ------------------------------------------------------------------
    # Observer API (used by consumers / acceptance tests)
    # ------------------------------------------------------------------

    @property
    def receipts(self) -> tp.List[CloseReceipt]:
        """A snapshot of all receipts published so far, in publication order."""
        with self._lock:
            return list(self._receipts)

    @property
    def startup_failures(self) -> tp.List[CloseReceipt]:
        """A snapshot of the startup-failure records, listed separately."""
        with self._lock:
            return list(self._startup_failures)

    def leases(self, station_index: tp.Optional[int] = None) -> tp.List[StationLease]:
        with self._lock:
            if station_index is None:
                return list(self._leases.values())
            return list(self._leases_by_station.get(station_index, []))

    def latest_receipt(
        self,
        *,
        station_index: tp.Optional[int] = None,
        station_name: tp.Optional[str] = None,
        reason: tp.Optional[str] = None,
    ) -> tp.Optional[CloseReceipt]:
        for receipt in reversed(self.receipts):
            if station_index is not None and receipt.station_index != station_index:
                continue
            if station_name is not None and receipt.station_name != station_name:
                continue
            if reason is not None and receipt.reason != reason:
                continue
            return receipt
        return None

    def wait_receipt(
        self,
        timeout: tp.Optional[float] = None,
        *,
        station_index: tp.Optional[int] = None,
        station_name: tp.Optional[str] = None,
        reason: tp.Optional[str] = None,
        predicate: tp.Optional[tp.Callable[[CloseReceipt], bool]] = None,
    ) -> CloseReceipt:
        """Wait until a matching receipt is published and return it.

        Raises ``TimeoutError`` if no matching receipt arrives within
        ``timeout`` (``None`` waits forever).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while True:
                for receipt in self._receipts:
                    if self._matches(
                        receipt, station_index, station_name, reason, predicate
                    ):
                        return receipt
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError(
                        "timed out waiting for close receipt "
                        f"(station_index={station_index}, station_name={station_name}, "
                        f"reason={reason})"
                    )
                wait_timeout = remaining if remaining is not None else 0.05
                self._condition.wait(timeout=wait_timeout)

    def wait_close_requested(
        self,
        timeout: tp.Optional[float] = None,
        *,
        station_index: tp.Optional[int] = None,
        station_name: tp.Optional[str] = None,
    ) -> StationLease:
        """Wait until a registered station enters the close-requested state."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while True:
                for lease in self._leases.values():
                    if lease.close_requested.is_set() and self._lease_matches(
                        lease, station_index, station_name
                    ):
                        return lease
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError(
                        "timed out waiting for close request "
                        f"(station_index={station_index}, station_name={station_name})"
                    )
                wait_timeout = remaining if remaining is not None else 0.05
                self._condition.wait(timeout=wait_timeout)

    def wait_closed(
        self,
        timeout: tp.Optional[float] = None,
        *,
        station_index: tp.Optional[int] = None,
        station_name: tp.Optional[str] = None,
    ) -> CloseReceipt:
        """Convenience alias for waiting for a station's closure receipt."""
        return self.wait_receipt(
            timeout,
            station_index=station_index,
            station_name=station_name,
        )

    @staticmethod
    def _matches(
        receipt: CloseReceipt,
        station_index: tp.Optional[int],
        station_name: tp.Optional[str],
        reason: tp.Optional[str],
        predicate: tp.Optional[tp.Callable[[CloseReceipt], bool]],
    ) -> bool:
        if station_index is not None and receipt.station_index != station_index:
            return False
        if station_name is not None and receipt.station_name != station_name:
            return False
        if reason is not None and receipt.reason != reason:
            return False
        if predicate is not None and not predicate(receipt):
            return False
        return True

    @staticmethod
    def _lease_matches(
        lease: StationLease,
        station_index: tp.Optional[int],
        station_name: tp.Optional[str],
    ) -> bool:
        if station_index is not None and lease.station_index != station_index:
            return False
        if station_name is not None and lease.station_name != station_name:
            return False
        return True

    def _resolve_credential(self, kwargs: tp.Dict[str, tp.Any]) -> tp.Any:
        key = self.credential_key
        if key in kwargs and kwargs[key] is not None:
            return kwargs[key]
        for candidate in _CREDENTIAL_KEYS:
            if candidate in kwargs and kwargs[candidate] is not None:
                return kwargs[candidate]
        # A non-empty on_start bundle is itself the resource/credential set.
        if kwargs:
            return dict(kwargs)
        return None

    @staticmethod
    def _resolve_name(
        kwargs: tp.Dict[str, tp.Any], credential: tp.Any
    ) -> tp.Optional[str]:
        for key in _NAME_KEYS:
            value = kwargs.get(key)
            if isinstance(value, str) and value:
                return value
        for attr in ("station_name", "station", "name"):
            value = getattr(credential, attr, None)
            if isinstance(value, str) and value:
                return value
        return None


# Alternative public names for the tracker.
CloseReceiptTracker = ClosureTracker
CloseReceiptLog = ClosureTracker
ClosureRegistry = ClosureTracker
ReceiptTracker = ClosureTracker


def coerce_close_tracker(
    close_receipts: _ReceiptSink = None,
    *,
    credential_key: str = "credential",
) -> tp.Optional[ClosureTracker]:
    """Normalize the various ``close_receipts``/``close_tracker`` inputs.

    Returns ``None`` when no receipt sink was configured (the feature stays
    fully dormant unless ``on_close`` or a sink is given).
    """
    if close_receipts is None:
        return None
    if isinstance(close_receipts, ClosureTracker):
        return close_receipts
    return ClosureTracker(sink=close_receipts, credential_key=credential_key)


def resolve_close_options(
    *,
    on_close: tp.Optional[tp.Callable[..., tp.Any]] = None,
    on_shutdown: tp.Optional[tp.Callable[..., tp.Any]] = None,
    close_receipts: _ReceiptSink = None,
    close_tracker: tp.Optional[ClosureTracker] = None,
    receipts: _ReceiptSink = None,
) -> tp.Tuple[
    tp.Optional[tp.Callable[..., tp.Any]], tp.Optional[ClosureTracker]
]:
    """Resolve the optional closure hook and receipt sink from the various
    supported keyword aliases used by the thread API."""
    close_fn = on_close if on_close is not None else on_shutdown

    sink: _ReceiptSink
    if close_tracker is not None:
        sink = close_tracker
    elif close_receipts is not None:
        sink = close_receipts
    elif receipts is not None:
        sink = receipts
    else:
        sink = None

    tracker = coerce_close_tracker(sink)

    # A bare on_close still enables the guaranteed return path even without a
    # user-visible sink; the worker creates an internal tracker in that case.
    return close_fn, tracker
