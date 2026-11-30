"""Optional query sessions with versioned vocabularies and reuse.

This module implements an opt-in query session that can be shared
across any number of ``search()`` calls.  A session provides two
things:

* A versioned, read-only view of one or more external vocabularies,
  exposed through a read port (``session.reader``).  Each search pins
  exactly one generation of the vocabularies for its entire duration,
  including any nested searches it triggers, even if the vocabularies
  are updated concurrently by another thread.
* Memoization for functions the registrant has explicitly declared as
  reusable.  A cached result is reused only when every vocabulary
  entry that was actually read while computing it -- including keys
  that were missing at the time -- is identical in the generation
  pinned by the current search.

Functions that are not declared reusable always run per actual
evaluation, so declaring an outer function as reusable never swallows
a real call (for example an audit) made by a non-reusable function
inside it: such a result is simply not cached.
"""

import threading

from collections import namedtuple
from contextlib import contextmanager
from numbers import Number

from jmespath.compat import string_type


#: Fingerprint recorded for a key that was absent from a vocabulary.
#: Real values never fingerprint to this shape.
MISSING = ('jmespath.session', 'missing')

#: Record of one real read through the session's read port.
AccessRecord = namedtuple('AccessRecord',
                          ['vocabulary', 'key', 'version', 'found'])


def _fingerprint(value):
    """Return a hashable, canonical fingerprint of ``value``.

    Dictionaries are canonicalized so that key order does not matter,
    and booleans are kept distinct from the numbers 0 and 1 (unlike
    Python's ``==``), matching JMESPath equality semantics.
    """
    if value is None:
        return ('null',)
    if isinstance(value, bool):
        return ('bool', value)
    if isinstance(value, Number):
        return ('number', value)
    if isinstance(value, string_type):
        return ('string', value)
    if isinstance(value, (list, tuple)):
        return ('array', tuple(_fingerprint(item) for item in value))
    if isinstance(value, dict):
        items = [(_fingerprint(key), _fingerprint(item))
                 for key, item in value.items()]
        items.sort(key=repr)
        return ('object', tuple(items))
    return ('opaque', type(value).__name__, repr(value))


class _Frame(object):
    """Tracks what one reusable function evaluation depends on."""
    __slots__ = ('accesses', 'uses_unreusable')

    def __init__(self):
        # Maps (vocabulary, key) -> fingerprint of the value read,
        # or MISSING if the key was absent.
        self.accesses = {}
        # True if a non-reusable function ran within the dynamic
        # extent of this evaluation.
        self.uses_unreusable = False


class _CacheEntry(object):
    __slots__ = ('version', 'accesses', 'result')

    def __init__(self, version, accesses, result):
        self.version = version
        self.accesses = accesses
        self.result = result


class ReadPort(object):
    """Read-only access to a session's vocabularies.

    Reads are served from the generation pinned by the enclosing
    search and are recorded so that cached results can later be
    validated against newer generations.
    """

    def __init__(self, session):
        self._session = session

    def get(self, key, default=None, vocabulary='default'):
        """Read ``key`` from ``vocabulary``, or ``default`` if absent."""
        return self._session.read(key, default=default,
                                  vocabulary=vocabulary)

    def __getitem__(self, key):
        sentinel = object()
        value = self._session.read(key, default=sentinel)
        if value is sentinel:
            raise KeyError(key)
        return value


class QuerySession(object):
    """An optional session shared across multiple searches.

    :param vocabularies: Optional mapping of vocabulary name to an
        initial mapping of entries.
    :param reusable_functions: Names of functions whose results may be
        reused when their recorded vocabulary accesses are unchanged.
    """

    def __init__(self, vocabularies=None, reusable_functions=()):
        self._lock = threading.RLock()
        self._tls = threading.local()
        self._reusable = set(reusable_functions)
        initial = {}
        if vocabularies:
            for name, mapping in vocabularies.items():
                initial[name] = dict(mapping)
        self._version = 0
        self._generations = {0: initial}
        self._pin_counts = {0: 0}
        self._cache = {}
        self._call_counts = {}
        self._cache_hits = 0
        self._access_log = []
        #: The read port through which reusable functions should
        #: access vocabulary entries.
        self.reader = ReadPort(self)

    @property
    def version(self):
        """The current (latest) vocabulary generation."""
        with self._lock:
            return self._version

    @property
    def call_counts(self):
        """Real evaluation counts per function name.

        Cache hits and calls skipped by short-circuit evaluation are
        not counted.
        """
        with self._lock:
            return dict(self._call_counts)

    @property
    def cache_hits(self):
        """Number of reusable function calls served from the cache."""
        with self._lock:
            return self._cache_hits

    @property
    def access_log(self):
        """List of AccessRecords for real reads through the read port."""
        with self._lock:
            return list(self._access_log)

    def reset_stats(self):
        with self._lock:
            self._call_counts = {}
            self._cache_hits = 0
            self._access_log = []

    def declare_reusable(self, *function_names):
        """Declare additional functions as reusable."""
        self._reusable.update(function_names)

    def set_vocabulary(self, mapping, vocabulary='default'):
        """Replace a vocabulary, publishing a new generation."""
        with self._lock:
            self._publish(vocabulary, dict(mapping))

    def update_vocabulary(self, updates=None, vocabulary='default',
                          **entries):
        """Merge entries into a vocabulary, publishing a new generation."""
        merged = dict(updates) if updates else {}
        merged.update(entries)
        with self._lock:
            current = dict(self._generations[self._version].get(
                vocabulary, {}))
            current.update(merged)
            self._publish(vocabulary, current)

    def _publish(self, vocabulary, mapping):
        # Caller must hold the lock.
        snapshot = dict(self._generations[self._version])
        snapshot[vocabulary] = mapping
        self._version += 1
        self._generations[self._version] = snapshot
        self._pin_counts[self._version] = 0

    def read(self, key, default=None, vocabulary='default'):
        """Read one entry from the pinned generation.

        This is what the session's read port delegates to; reusable
        functions should prefer ``session.reader.get(...)``.
        """
        version = self._current_version()
        with self._lock:
            mapping = self._generations[version].get(vocabulary, {})
            found = key in mapping
            value = mapping[key] if found else default
            self._access_log.append(
                AccessRecord(vocabulary, key, version, found))
        frames = self._frames()
        if frames:
            frames[-1].accesses[(vocabulary, key)] = (
                _fingerprint(value) if found else MISSING)
        return value

    @contextmanager
    def search_context(self):
        """Pin one vocabulary generation for the duration of a search.

        Nested searches in the same thread reuse the outermost pinned
        generation, so a single search (including nested ones) always
        sees exactly one generation.
        """
        stack = self._pin_stack()
        if stack:
            yield stack[-1]
            return
        with self._lock:
            version = self._version
            self._pin_counts[version] += 1
        stack.append(version)
        try:
            yield version
        finally:
            stack.pop()
            with self._lock:
                self._pin_counts[version] -= 1
                if (self._pin_counts[version] == 0 and
                        version != self._version):
                    del self._pin_counts[version]
                    self._generations.pop(version, None)

    def call_function(self, functions, function_name, resolved_args):
        """Invoke a function, reusing cached results when valid.

        Called by the interpreter for every function invocation when a
        session is installed via ``Options(session=...)``.
        """
        if function_name not in self._reusable:
            self._note_real_call(function_name)
            self._mark_unreusable()
            return functions.call_function(function_name, resolved_args)
        cache_key = (function_name, _fingerprint(list(resolved_args)))
        version = self._current_version()
        entry = self._lookup_cache(cache_key, version)
        if entry is not None:
            with self._lock:
                self._cache_hits += 1
            self._merge_accesses(entry.accesses)
            return entry.result
        frame = _Frame()
        frames = self._frames()
        frames.append(frame)
        try:
            result = functions.call_function(function_name, resolved_args)
        finally:
            frames.pop()
        self._note_real_call(function_name)
        if not frame.uses_unreusable:
            self._store_cache(cache_key, version, frame.accesses, result)
        self._merge_frame(frame)
        return result

    def _lookup_cache(self, cache_key, version):
        with self._lock:
            entries = self._cache.get(cache_key)
            if not entries:
                return None
            snapshot = self._generations[version]
            for entry in entries:
                if self._is_valid(entry, snapshot):
                    return entry
        return None

    def _is_valid(self, entry, snapshot):
        # An entry is reusable iff every entry it actually accessed
        # (including keys that were missing at the time) is identical
        # in the generation being queried.
        for (vocabulary, key), expected in entry.accesses.items():
            mapping = snapshot.get(vocabulary, {})
            if expected is MISSING:
                if key in mapping:
                    return False
            elif key not in mapping:
                return False
            elif _fingerprint(mapping[key]) != expected:
                return False
        return True

    def _store_cache(self, cache_key, version, accesses, result):
        entry = _CacheEntry(version, dict(accesses), result)
        with self._lock:
            entries = self._cache.setdefault(cache_key, [])
            for i, existing in enumerate(entries):
                if existing.version == version:
                    entries[i] = entry
                    return
            entries.append(entry)

    def _note_real_call(self, function_name):
        with self._lock:
            self._call_counts[function_name] = (
                self._call_counts.get(function_name, 0) + 1)

    def _mark_unreusable(self):
        frames = self._frames()
        if frames:
            frames[-1].uses_unreusable = True

    def _merge_accesses(self, accesses):
        frames = self._frames()
        if frames:
            frames[-1].accesses.update(accesses)

    def _merge_frame(self, frame):
        frames = self._frames()
        if frames:
            parent = frames[-1]
            parent.accesses.update(frame.accesses)
            parent.uses_unreusable = (
                parent.uses_unreusable or frame.uses_unreusable)

    def _current_version(self):
        stack = self._pin_stack()
        if stack:
            return stack[-1]
        with self._lock:
            return self._version

    def _pin_stack(self):
        try:
            return self._tls.pin_stack
        except AttributeError:
            self._tls.pin_stack = []
            return self._tls.pin_stack

    def _frames(self):
        try:
            return self._tls.frames
        except AttributeError:
            self._tls.frames = []
            return self._tls.frames
