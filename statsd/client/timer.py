import functools
from contextvars import ContextVar
from inspect import iscoroutinefunction
from threading import RLock
from time import perf_counter as time_now


_active_timers = ContextVar('statsd_active_timers', default=())
_lexical_timers = ContextVar('statsd_lexical_timers', default=())
_state_lock = RLock()


class _Auto:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.name


AUTO_PARENT = _Auto('AUTO_PARENT')


def safe_wraps(wrapper, *args, **kwargs):
    """Safely wraps partial functions."""
    while isinstance(wrapper, functools.partial):
        wrapper = wrapper.func
    return functools.wraps(wrapper, *args, **kwargs)


class Timer:
    """A context manager/decorator for statsd.timing().

    Timers can form a tree based on the context in which they are started. A
    timer in a tree reports two readings: its total duration, and its wait
    time, the part of the duration not occupied by any timer below it. When
    nested timers overlap, the overlap is counted once.

    A parent's readings are fixed when the parent stops. Descendants that stop
    later are clipped to the parent's real end and cannot change readings that
    have already been recorded. Cancellation and exceptions stop the timer at
    the moment they occur.

    Timers that are not part of a tree keep the original behavior and report
    only their total duration.
    """

    def __init__(self, client, stat, rate=1, wait_stat=None,
                 report_wait=True, parent=AUTO_PARENT,
                 include_wait=True, root=False):
        self.client = client
        self.stat = stat
        self.rate = rate
        self.wait_stat = wait_stat or '{}.wait'.format(stat)
        self._report_wait = bool(report_wait and include_wait)

        if root:
            parent = None
        if (parent is not AUTO_PARENT and parent is not None
                and not hasattr(parent, '_start_time')):
            parent = AUTO_PARENT
        self._parent_spec = parent

        self.ms = None
        self._wait_ms = None
        self._sent = False
        self._start_time = None
        self._end_time = None
        self._parent = None
        self._children = []
        self._closed = True

    @property
    def total(self):
        """The recorded total time in milliseconds."""
        return self.ms

    @property
    def total_ms(self):
        """Alias for :attr:`total`."""
        return self.ms

    @property
    def wait_ms(self):
        """The recorded wait time in milliseconds."""
        return self._wait_ms

    @wait_ms.setter
    def wait_ms(self, value):
        self._wait_ms = value

    @property
    def wait(self):
        """Alias for :attr:`wait_ms`."""
        return self._wait_ms

    @property
    def idle(self):
        """Alias for :attr:`wait_ms`."""
        return self._wait_ms

    @property
    def idle_ms(self):
        """Alias for :attr:`wait_ms`."""
        return self._wait_ms

    @property
    def exclusive_ms(self):
        """Alias for :attr:`wait_ms`."""
        return self._wait_ms

    @property
    def start_time(self):
        """The monotonic time at which this timer started."""
        return self._start_time

    @property
    def end_time(self):
        """The monotonic time at which this timer ended."""
        return self._end_time

    @property
    def parent(self):
        """The timer this one is currently attached to, if any."""
        return self._parent

    @property
    def children(self):
        """The timers directly attached to this one."""
        return tuple(self._children)

    @property
    def context(self):
        """The context represented by this timer."""
        return self

    def child(self, stat, rate=None, wait_stat=None, report_wait=True):
        """Create a timer from this timer's context.

        The new timer attaches to this timer if it is still open, otherwise to
        its nearest open ancestor. If every ancestor has ended, the new timer
        starts independently. Work launched from a closed context therefore
        contributes to a still-open ancestor without changing a reading that
        has already been recorded.
        """
        parent = self._open_ancestor(self)
        if rate is None:
            rate = self.rate
        return self.client.timer(
            stat, rate=rate, wait_stat=wait_stat,
            report_wait=report_wait, parent=parent,
        )

    timer = child

    def __call__(self, f):
        """Thread-safe timing function decorator.

        Each invocation gets its own timer, so concurrent and recursive calls
        nest correctly instead of sharing mutable timing state.
        """
        if iscoroutinefunction(f):
            @safe_wraps(f)
            async def _async_wrapped(*args, **kwargs):
                timer = self._copy()
                timer.start()
                try:
                    return await f(*args, **kwargs)
                finally:
                    timer.stop()
            return _async_wrapped

        @safe_wraps(f)
        def _wrapped(*args, **kwargs):
            timer = self._copy()
            timer.start()
            try:
                return f(*args, **kwargs)
            finally:
                timer.stop()
        return _wrapped

    def _copy(self):
        return self.__class__(
            self.client, self.stat, self.rate,
            wait_stat=self.wait_stat, report_wait=self._report_wait,
            parent=self._parent_spec,
        )

    def __enter__(self):
        with _state_lock:
            self._lexical_token = _lexical_timers.set(
                _lexical_timers.get() + (self,)
            )
        return self.start()

    def __exit__(self, typ, value, tb):
        try:
            self.stop()
        finally:
            token = getattr(self, '_lexical_token', None)
            if token is not None:
                _lexical_timers.reset(token)
                self._lexical_token = None

    def start(self):
        with _state_lock:
            if not self._closed:
                self._deactivate()
            self._detach()

            self.ms = None
            self._wait_ms = None
            self._sent = False
            self._start_time = time_now()
            self._end_time = None
            self._parent = None
            self._children = []
            self._closed = False

            active = tuple(
                timer for timer in _active_timers.get()
                if not timer._closed and timer is not self
            )
            parent = self._parent_spec
            if parent is AUTO_PARENT:
                parent = self._lexical_parent(active)
            else:
                parent = self._open_ancestor(parent)
            if (parent is not None
                    and (parent is self or parent.client is not self.client)):
                parent = None
            if parent is not None:
                self._parent = parent
                parent._children.append(self)
            _active_timers.set(active + (self,))
        return self

    def _lexical_parent(self, active):
        for timer in reversed(_lexical_timers.get()):
            if (not timer._closed
                    and timer is not self
                    and timer.client is self.client):
                return timer
        return next(
            (timer for timer in reversed(active)
             if timer.client is self.client),
            None,
        )

    @staticmethod
    def _open_ancestor(timer):
        while timer is not None and timer._closed:
            timer = timer._parent
        return timer

    def stop(self, send=True):
        if self._start_time is None:
            raise RuntimeError('Timer has not started.')

        with _state_lock:
            if self._end_time is None:
                self._end_time = time_now()
                self._closed = True
                dt = self._end_time - self._start_time
                self.ms = 1000.0 * dt  # Convert to milliseconds.
                self._wait_ms = 1000.0 * (
                    dt - self._child_span(self._end_time)
                )
                self._deactivate()
            should_send = send and not self._sent

        if should_send:
            self.send()
        return self

    def cancel(self, send=True):
        """Stop now, preserving the timer's real end boundary."""
        return self.stop(send=send)

    abort = cancel

    def _detach(self):
        if self._parent is not None:
            self._parent._children = [
                child for child in self._parent._children
                if child is not self
            ]
            self._parent = None

    def _deactivate(self):
        active = _active_timers.get()
        if self in active:
            _active_timers.set(tuple(t for t in active if t is not self))

    def _child_span(self, end_time):
        """Return the union of descendant intervals, clipped to this one."""
        intervals = []
        pending = list(self._children)
        seen = set()

        while pending:
            child = pending.pop()
            if id(child) in seen:
                continue
            seen.add(id(child))

            if child._start_time is None:
                continue
            child_end = child._end_time
            if child_end is None:
                child_end = end_time
            start = max(self._start_time, child._start_time)
            end = min(end_time, child_end)
            if end >= start:
                intervals.append((start, end))
            pending.extend(child._children)

        if not intervals:
            return 0.0

        intervals.sort()
        span = 0.0
        current_start, current_end = intervals[0]
        for start, end in intervals[1:]:
            if start > current_end:
                span += current_end - current_start
                current_start, current_end = start, end
            elif end > current_end:
                current_end = end
        span += current_end - current_start
        return span

    def _reporting_wait(self):
        return self._report_wait

    def send(self):
        if self.ms is None:
            raise RuntimeError('No data recorded.')
        if self._sent:
            raise RuntimeError('Already sent data.')
        self._sent = True
        self.client.timing(self.stat, self.ms, self.rate)
        if self._wait_ms is not None and self._reporting_wait():
            self.client.timing(self.wait_stat, self._wait_ms, self.rate)
