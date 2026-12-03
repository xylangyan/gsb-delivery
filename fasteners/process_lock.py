# -*- coding: utf-8 -*-

# Copyright 2011 OpenStack Foundation.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from contextlib import contextmanager
import errno
import functools
import itertools
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable
from typing import Optional
from typing import Union

from fasteners import _utils
from fasteners.process_mechanism import _interprocess_mechanism
from fasteners.process_mechanism import _interprocess_reader_writer_mechanism

LOG = logging.getLogger(__name__)

_POSIX = os.name == 'posix'


def _ensure_tree(path):
    """Create a directory (and any ancestor directories required).

    :param path: Directory to create
    """
    try:
        os.makedirs(path)
    except OSError as e:
        if e.errno == errno.EEXIST:
            if not os.path.isdir(path):
                raise
            else:
                return False
        elif e.errno == errno.EISDIR:
            return False
        else:
            raise
    else:
        return True


def _inode_key(path):
    """Return the (device, inode) identity of `path`, if it exists.

    Hard links resolve to the same key. Following the link is intentional:
    the lock is on the file, not on the directory entry.
    """
    try:
        st = os.stat(path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise
    return (st.st_dev, st.st_ino)


class SharedReadReleaseReceipt:
    """The receipt returned when a shared-read credential is released.

    A shared read credential is refcounted per real lock-file inode inside a
    process. The receipt says whether this call actually released a hold,
    whether it was the final hold for that inode (and therefore whether the
    OS shared lock was relinquished), and how many holds remain.
    """

    def __init__(self, credential, released, last, remaining,
                 already_released=False, status=None, error=None):
        self.credential = credential
        self.released = released
        self.last = last
        self.remaining = remaining
        self.already_released = already_released
        self.status = status
        self.error = error

    @property
    def ok(self):
        return self.released

    def __bool__(self):
        return self.released

    def __repr__(self):
        return ("%s(released=%r, last=%r, remaining=%r, status=%r)"
                % (self.__class__.__name__, self.released, self.last,
                   self.remaining, self.status))


class SharedReadDenialReceipt:
    """Falsy receipt returned when a shared read hold was not granted."""

    def __init__(self, path, reason='shared-read-denied', blocking=True,
                 error=None):
        self.path = path
        self.reason = reason
        self.status = reason
        self.blocking = blocking
        self.error = error

    @property
    def acquired(self):
        return False

    @property
    def released(self):
        return False

    @property
    def last(self):
        return False

    @property
    def ok(self):
        return False

    def release(self):
        return SharedReadReleaseReceipt(
            None, released=False, last=False, remaining=0,
            already_released=True, status='nothing-to-release')

    close = release

    def __bool__(self):
        return False

    def __repr__(self):
        return "%s(path=%r, reason=%r)" % (
            self.__class__.__name__, self.path, self.reason)


class SharedReadCredential:
    """A per-acquisition holding credential for an in-process shared read.

    Credentials are independent of each other even when they were acquired
    through different hard links to the same lock file. Releasing one only
    decrements that inode's shared-read refcount; the OS (fasteners POSIX)
    shared lock is held until the final credential for that inode is released.

    A credential is also a context manager and `bool()` reports whether it is
    still an active hold.
    """

    def __init__(self, registry, entry, path, sequence, logger):
        self._registry = registry
        self._entry = entry
        self._path = path
        self._sequence = sequence
        self._logger = logger
        self._released = False
        self.status = 'held'

    @property
    def path(self):
        return self._path

    @property
    def inode(self):
        return self._entry.key

    @property
    def sequence(self):
        return self._sequence

    @property
    def released(self):
        return self._released

    def release(self):
        """Release this hold, returning a `SharedReadReleaseReceipt`.

        Calling this more than once is safe and does not affect any other
        credential (including one on the same inode).
        """
        return self._registry.release_credential(self)

    def close(self):
        return self.release()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

    def __bool__(self):
        return not self._released

    def __repr__(self):
        return ("%s(sequence=%r, path=%r, active=%r)"
                % (self.__class__.__name__, self._sequence, self._path,
                   not self._released))


class _SharedReadEntry:
    """Per-inode state shared by all in-process shared readers and writers."""

    __slots__ = ('key', 'path', 'guard', 'readers', 'writer', 'logger')

    def __init__(self, key, path, guard, logger):
        self.key = key
        self.path = path
        self.guard = guard
        self.readers = 0
        self.writer = False
        self.logger = logger


class _WritePermit:
    """A local write gate permit.

    `entry` is the per-inode registry entry (None when the gate needed no
    bookkeeping). `guard` is an already-open file handle owned by the permit
    when the caller had not opened one yet; the caller adopts it.
    """

    __slots__ = ('entry', 'guard')

    def __init__(self, entry, guard=None):
        self.entry = entry
        self.guard = guard


class _SharedReadRegistry:
    """Process-wide shared-read registry keyed by real lock-file inode.

    POSIX record locks are associated with a process, not with a file object.
    Two fds opened in one process therefore do not give two independent
    reader locks, and closing/unlocking any one of them can drop all of the
    process's locks on that inode. To make per-acquisition credentials real,
    this registry keeps at most one guard fd (and one OS shared lock) per
    inode, and refcounts all in-process holds. The guard is only unlocked and
    closed when the last credential leaves.

    The registry also gates same-process write attempts: while any shared-read
    credential exists for an inode, a non-blocking local write is denied
    instead of silently replacing the process's shared lock.
    """

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._entries = {}
        self._sequence = itertools.count()

    def acquire_read(self, path, blocking=True, delay=0.01, max_delay=0.1,
                     timeout=None, sleep_func=time.sleep, logger=LOG):
        if not _POSIX:
            raise NotImplementedError(
                "in-process shared read credentials are only supported on "
                "POSIX systems")
        watch = _utils.StopWatch(duration=timeout)
        watch.start()
        attempts = 0
        while True:
            attempts += 1
            with self._cond:
                key = _inode_key(path)
                entry = self._entries.get(key) if key is not None else None
                if entry is not None:
                    if entry.writer:
                        if not blocking or watch.expired():
                            return None
                        self._cond.wait(watch.leftover())
                        continue
                    entry.readers += 1
                    credential = SharedReadCredential(
                        self, entry, path, next(self._sequence), logger)
                    logger.log(_utils.BLATHER,
                               "Acquired shared read credential %s on `%s`"
                               " (inode %s, %s holds)",
                               credential.sequence, path, entry.key,
                               entry.readers)
                    return credential

                guard = None
                try:
                    basedir = os.path.dirname(path)
                    if basedir:
                        made_basedir = _ensure_tree(basedir)
                        if made_basedir:
                            logger.log(_utils.BLATHER,
                                       'Created lock base path `%s`', basedir)
                    guard = _interprocess_reader_writer_mechanism.get_handle(
                        path)
                    st = os.fstat(guard.fileno())
                    key = (st.st_dev, st.st_ino)
                    # No entry could exist here: the registry lock is held and
                    # the stat above found no file (or this is the first local
                    # entry). Still re-check so a future refactor stays safe.
                    entry = self._entries.get(key)
                    if entry is not None:
                        if entry.writer:
                            _interprocess_reader_writer_mechanism.close_handle(
                                guard)
                            guard = None
                            if not blocking or watch.expired():
                                return None
                            self._cond.wait(watch.leftover())
                            continue
                        entry.readers += 1
                        credential = SharedReadCredential(
                            self, entry, path, next(self._sequence), logger)
                        logger.log(_utils.BLATHER,
                                   "Acquired shared read credential %s on"
                                   " `%s` (inode %s, %s holds)",
                                   credential.sequence, path, entry.key,
                                   entry.readers)
                        return credential
                    gotten = _interprocess_reader_writer_mechanism.trylock(
                        guard, exclusive=False)
                except Exception:
                    if guard is not None:
                        try:
                            _interprocess_reader_writer_mechanism.close_handle(
                                guard)
                        except Exception:
                            pass
                    raise

                if gotten:
                    entry = _SharedReadEntry(key, path, guard, logger)
                    entry.readers = 1
                    self._entries[key] = entry
                    credential = SharedReadCredential(
                        self, entry, path, next(self._sequence), logger)
                    logger.log(_utils.BLATHER,
                               "Acquired first shared read credential %s on"
                               " `%s` (inode %s)",
                               credential.sequence, path, entry.key)
                    return credential

                _interprocess_reader_writer_mechanism.close_handle(guard)
                guard = None
                if not blocking or watch.expired():
                    return None

            maybe_delay = min(attempts * delay, max_delay)
            maybe_delay = max(0.0, maybe_delay)
            leftover = watch.leftover()
            if leftover is not None and leftover < maybe_delay:
                maybe_delay = leftover
            sleep_func(maybe_delay)

    def release_credential(self, credential):
        entry = credential._entry
        logger = credential._logger
        with self._cond:
            if credential._released:
                remaining = 0
                current = self._entries.get(entry.key)
                if current is entry:
                    remaining = entry.readers
                receipt = SharedReadReleaseReceipt(
                    credential, released=False, last=False,
                    remaining=remaining, already_released=True,
                    status='already-released')
                logger.log(_utils.BLATHER,
                           "Shared read credential %s was already released"
                           " (inode %s, %s holds remain)",
                           credential.sequence, entry.key, remaining)
                return receipt

            credential._released = True
            credential.status = 'released'
            entry.readers -= 1
            last = entry.readers == 0
            error = None
            if last:
                credential.status = 'last-released'
                guard = entry.guard
                entry.guard = None
                if guard is not None:
                    try:
                        _interprocess_reader_writer_mechanism.unlock(guard)
                    except Exception as e:
                        error = e
                        logger.exception("Could not unlock shared read guard"
                                         " on `%s`", entry.path)
                    try:
                        _interprocess_reader_writer_mechanism.close_handle(
                            guard)
                    except Exception as e:
                        if error is None:
                            error = e
                        logger.exception("Could not close shared read guard"
                                         " on `%s`", entry.path)
                if not entry.writer:
                    current = self._entries.get(entry.key)
                    if current is entry:
                        del self._entries[entry.key]
                self._cond.notify_all()
            remaining = entry.readers
            if remaining < 0:
                remaining = 0
            status = 'last-reader-released' if last else 'reader-released'
            receipt = SharedReadReleaseReceipt(
                credential, released=True, last=last,
                remaining=remaining, status=status, error=error)
            logger.log(_utils.BLATHER,
                       "Released shared read credential %s on `%s` (inode"
                       " %s, last=%s, %s holds remain)",
                       credential.sequence, entry.path, entry.key, last,
                       remaining)
            return receipt

    def acquire_write_permit(self, path, blocking=True, delay=0.01,
                             max_delay=0.1, timeout=None,
                             sleep_func=time.sleep, logger=LOG):
        """Get permission for a local write before opening any extra fd.

        Returns a `(permit, reason)` pair. `permit` is a `_WritePermit` when
        the write may proceed. On denial `permit` is `None` and `reason` is
        `'shared-read-held'` (in-process shared readers still hold the inode)
        or `'local-writer-held'` (another in-process writer already holds the
        local gate). If the lock file did not exist yet, the permit carries
        an already-open `guard` handle which the caller must adopt as its
        lockfile, so file creation is serialized with shared read acquisition.
        """
        if not _POSIX:
            raise NotImplementedError(
                "in-process shared read credentials are only supported on "
                "POSIX systems")
        basedir = os.path.dirname(path)
        if basedir:
            made_basedir = _ensure_tree(basedir)
            if made_basedir:
                logger.log(_utils.BLATHER,
                           'Created lock base path `%s`', basedir)
        watch = _utils.StopWatch(duration=timeout)
        watch.start()
        attempts = 0
        while True:
            attempts += 1
            with self._cond:
                key = _inode_key(path)
                entry = self._entries.get(key) if key is not None else None
                if entry is not None:
                    if not entry.writer and entry.readers == 0:
                        entry.writer = True
                        return _WritePermit(entry), None
                    if not blocking or watch.expired():
                        reason = ('shared-read-held' if entry.readers
                                  else 'local-writer-held')
                        return None, reason
                    self._cond.wait(watch.leftover())
                    continue

                if key is not None:
                    entry = _SharedReadEntry(key, path, None, logger)
                    entry.writer = True
                    self._entries[key] = entry
                    return _WritePermit(entry), None

                guard = _interprocess_reader_writer_mechanism.get_handle(path)
                st = os.fstat(guard.fileno())
                key = (st.st_dev, st.st_ino)
                entry = self._entries.get(key)
                if entry is not None:
                    _interprocess_reader_writer_mechanism.close_handle(guard)
                    if not entry.writer and entry.readers == 0:
                        entry.writer = True
                        return _WritePermit(entry), None
                    if not blocking or watch.expired():
                        reason = ('shared-read-held' if entry.readers
                                  else 'local-writer-held')
                        return None, reason
                    self._cond.wait(watch.leftover())
                    continue
                entry = _SharedReadEntry(key, path, None, logger)
                entry.writer = True
                self._entries[key] = entry
                return _WritePermit(entry, guard), None

            maybe_delay = min(attempts * delay, max_delay)
            maybe_delay = max(0.0, maybe_delay)
            leftover = watch.leftover()
            if leftover is not None and leftover < maybe_delay:
                maybe_delay = leftover
            sleep_func(maybe_delay)

    def release_write_permit(self, permit):
        if permit is None:
            return
        entry = permit.entry
        if entry is None:
            return
        with self._cond:
            entry.writer = False
            if entry.readers == 0:
                current = self._entries.get(entry.key)
                if current is entry:
                    del self._entries[entry.key]
            self._cond.notify_all()

    def state_for(self, path):
        key = _inode_key(path)
        with self._cond:
            entry = self._entries.get(key) if key is not None else None
            if entry is None:
                return {'path': path, 'inode': key, 'readers': 0,
                        'writer': False}
            return {'path': path, 'inode': key, 'readers': entry.readers,
                    'writer': entry.writer}


_shared_read_registry = _SharedReadRegistry()


class WriteAttemptReceipt:
    """Receipt describing the outcome of an (exclusive) write attempt.

    It is falsy when permission was not granted. `reason` distinguishes the
    same-process shared-reader gate from ordinary OS/external contention.
    """

    def __init__(self, acquired, reason=None, status=None, path=None,
                 error=None):
        self.acquired = acquired
        self.granted = acquired
        self.reason = reason
        self.status = status or ('granted' if acquired else 'denied')
        self.path = path
        self.error = error

    def __bool__(self):
        return bool(self.acquired)

    def __repr__(self):
        return ("%s(acquired=%r, reason=%r, status=%r)"
                % (self.__class__.__name__, self.acquired, self.reason,
                   self.status))


class InterProcessLock:
    """An interprocess lock."""

    MAX_DELAY = 0.1  # For backwards compatibility
    DELAY_INCREMENT = 0.01  # For backwards compatibility

    def __init__(self,
                 path: Union[Path, str],
                 sleep_func: Callable[[float], None] = time.sleep,
                 logger: Optional[logging.Logger] = None):
        """
        args:
            path:
                Path to the file that will be used for locking.
            sleep_func:
                Optional function to use for sleeping.
            logger:
                Optional logger to use for logging.
        """
        self.lockfile = None
        self.path = _utils.canonicalize_path(path)
        self.acquired = False
        self.sleep_func = sleep_func
        self.logger = _utils.pick_first_not_none(logger, LOG)

    def _try_acquire(self, blocking, watch):
        try:
            self.trylock()
        except (IOError, OSError) as e:
            if e.errno in (errno.EACCES, errno.EAGAIN):
                if not blocking or watch.expired():
                    return False
                else:
                    raise _utils.RetryAgain()
            else:
                raise threading.ThreadError("Unable to acquire lock on"
                                            " `%(path)s` due to"
                                            " %(exception)s" %
                                            {
                                                'path': self.path,
                                                'exception': e,
                                            })
        else:
            return True

    def _do_open(self):
        basedir = os.path.dirname(self.path)
        if basedir:
            made_basedir = _ensure_tree(basedir)
            if made_basedir:
                self.logger.log(_utils.BLATHER,
                                'Created lock base path `%s`', basedir)
        # Open in append mode so we don't overwrite any potential contents of
        # the target file. This eliminates the possibility of an attacker
        # creating a symlink to an important file in our lock path.
        if self.lockfile is None or self.lockfile.closed:
            self.lockfile = open(self.path, 'a')

    def acquire(self,
                blocking: bool = True,
                delay: float = 0.01,
                max_delay: float = 0.1,
                timeout: Optional[float] = None) -> bool:
        """Attempt to acquire the lock.

        Args:
            blocking:
                Whether to wait to try to acquire the lock.
            delay:
                When `blocking`, starting delay as well as the delay increment
                (in seconds).
            max_delay:
                When `blocking` the maximum delay in between attempts to
                acquire (in seconds).
            timeout:
                When `blocking`, maximal waiting time (in seconds).

        Returns:
            whether or not the acquisition succeeded
        """
        if delay < 0:
            raise ValueError("Delay must be greater than or equal to zero")
        if timeout is not None and timeout < 0:
            raise ValueError("Timeout must be greater than or equal to zero")
        if delay >= max_delay:
            max_delay = delay
        self._do_open()
        watch = _utils.StopWatch(duration=timeout)
        r = _utils.Retry(delay, max_delay,
                         sleep_func=self.sleep_func, watch=watch)
        with watch:
            gotten = r(self._try_acquire, blocking, watch)
        if not gotten:
            return False
        else:
            self.acquired = True
            self.logger.log(_utils.BLATHER,
                            "Acquired file lock `%s` after waiting %0.3fs [%s"
                            " attempts were required]", self.path,
                            watch.elapsed(), r.attempts)
            return True

    def _do_close(self):
        if self.lockfile is not None:
            self.lockfile.close()
            self.lockfile = None

    def __enter__(self):
        gotten = self.acquire()
        if not gotten:
            # This shouldn't happen, but just in case...
            raise threading.ThreadError("Unable to acquire a file lock"
                                        " on `%s` (when used as a"
                                        " context manager)" % self.path)
        return self

    def release(self):
        """Release the previously acquired lock."""
        if not self.acquired:
            raise threading.ThreadError("Unable to release an unacquired lock")
        try:
            self.unlock()
        except Exception as e:
            msg = "Could not unlock the acquired lock opened on `%s`", self.path
            self.logger.exception(msg)
            raise threading.ThreadError(msg) from e
        else:
            self.acquired = False
            try:
                self._do_close()
            except IOError:
                self.logger.exception("Could not close the file handle"
                                      " opened on `%s`", self.path)
            else:
                self.logger.log(_utils.BLATHER,
                                "Unlocked and closed file lock open on"
                                " `%s`", self.path)

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

    def exists(self):
        return os.path.exists(self.path)

    def trylock(self):
        # Internal hook; the public name is kept for backwards compatibility.
        # Call acquire(blocking=False) for a non-blocking acquisition instead.
        # This only attempts the OS lock on an already-open lockfile: acquire()
        # opens the file, handles contention and updates self.acquired, while
        # release() unlocks and closes it. Calling this hook directly bypasses
        # that lifecycle and does not return an acquisition-success boolean.
        _interprocess_mechanism.trylock(self.lockfile)

    def unlock(self):
        _interprocess_mechanism.unlock(self.lockfile)


class InterProcessReaderWriterLock:
    """An interprocess readers writer lock."""

    MAX_DELAY = 0.1  # for backwards compatibility
    DELAY_INCREMENT = 0.01  # for backwards compatibility

    def __init__(self,
                 path: Union[Path, str],
                 sleep_func: Callable[[float], None] = time.sleep,
                 logger: Optional[logging.Logger] = None):
        """
        Args:
            path:
                Path to the file that will be used for locking.
            sleep_func:
                Optional function to use for sleeping.
            logger:
                Optional logger to use for logging.
        """
        self.lockfile = None
        self.path = _utils.canonicalize_path(path)
        self.sleep_func = sleep_func
        self.logger = _utils.pick_first_not_none(logger, LOG)
        self._write_permit = None
        self.last_write_attempt = None

    def acquire_shared_read(self,
                            blocking: bool = True,
                            delay: float = 0.01,
                            max_delay: float = 0.1,
                            timeout: float = None):
        """Acquire an in-process shared read credential.

        Unlike `acquire_read_lock`, each call returns an independent holding
        credential (or a falsy denial receipt). All credentials that resolve
        to the same real lock-file inode share one OS shared lock, which is
        only released when the last credential for that inode is released.

        This is an opt-in POSIX-only facility. Every in-process user of the
        same lock file must use this entry point; the lock file must not be
        renamed or replaced while credentials are held. The existing single
        holder (`InterProcessReaderWriterLock.read_lock`) and external
        process usage remain available.

        Args:
            blocking:
                Whether to wait for a same-process writer to finish.
            delay:
                Starting delay between local retries (seconds).
            max_delay:
                Maximum delay between local retries (seconds).
            timeout:
                Maximal waiting time (seconds) when blocking.

        Returns:
            `SharedReadCredential` on success, or a falsy receipt describing
            why the hold was not permitted.
        """
        if delay < 0:
            raise ValueError("Delay must be greater than or equal to zero")
        if timeout is not None and timeout < 0:
            raise ValueError("Timeout must be greater than or equal to zero")
        if delay >= max_delay:
            max_delay = delay
        credential = _shared_read_registry.acquire_read(
            self.path, blocking=blocking, delay=delay, max_delay=max_delay,
            timeout=timeout, sleep_func=self.sleep_func, logger=self.logger)
        if credential is None:
            reason = 'shared-read-denied'
            if not _POSIX:
                reason = 'unsupported-platform'
            return SharedReadDenialReceipt(self.path, reason=reason,
                                           blocking=blocking)
        return credential

    acquire_shared_read_lock = acquire_shared_read

    def release_shared_read(self, credential):
        """Release a credential returned by `acquire_shared_read`.

        Accepts a denial receipt too: releasing something that was never
        granted is a no-op receipt, not an error.
        """
        release = getattr(credential, 'release', None)
        if release is None:
            raise TypeError("expected a shared read credential or denial"
                            " receipt, got %r" % (credential,))
        return release()

    release_shared_read_lock = release_shared_read

    def shared_read_state(self):
        """Describe in-process shared read state for this lock's real inode.

        This is an in-process view only. It cannot prove that an external
        writer is blocked; use a real separate process for that. Returns a
        dict with `path`, `inode`, `readers` and `writer` (or `None` when the
        lock file does not exist yet).
        """
        return _shared_read_registry.state_for(self.path)

    @contextmanager
    def shared_read_lock(self, delay=0.01, max_delay=0.1):
        """Context manager yielding a shared read credential."""
        credential = self.acquire_shared_read(
            blocking=True, delay=delay, max_delay=max_delay, timeout=None)
        if not credential:
            raise threading.ThreadError(
                "Unable to acquire a shared read credential on `%s`"
                % self.path)
        try:
            yield credential
        finally:
            credential.release()

    @contextmanager
    def read_lock(self, delay=0.01, max_delay=0.1):
        """Context manager that grans a read lock"""

        self.acquire_read_lock(blocking=True, delay=delay,
                               max_delay=max_delay, timeout=None)
        try:
            yield
        finally:
            self.release_read_lock()

    @contextmanager
    def write_lock(self, delay=0.01, max_delay=0.1):
        """Context manager that grans a write lock"""

        gotten = self.acquire_write_lock(blocking=True, delay=delay,
                                         max_delay=max_delay, timeout=None)

        if not gotten:
            # This shouldn't happen, but just in case...
            raise threading.ThreadError("Unable to acquire a file lock"
                                        " on `%s` (when used as a"
                                        " context manager)" % self.path)
        try:
            yield
        finally:
            self.release_write_lock()

    def _try_acquire(self, blocking, watch, exclusive):
        try:
            gotten = _interprocess_reader_writer_mechanism.trylock(self.lockfile, exclusive)
        except Exception as e:
            raise threading.ThreadError(
                "Unable to acquire lock on {} due to {}!".format(self.path, e))

        if gotten:
            return True

        if not blocking or watch.expired():
            return False

        raise _utils.RetryAgain()

    def _do_open(self):
        basedir = os.path.dirname(self.path)
        if basedir:
            made_basedir = _ensure_tree(basedir)
            if made_basedir:
                self.logger.log(_utils.BLATHER,
                                'Created lock base path `%s`', basedir)
        if self.lockfile is None:
            self.lockfile = _interprocess_reader_writer_mechanism.get_handle(self.path)

    def acquire_read_lock(self,
                          blocking: bool = True,
                          delay: float = 0.01,
                          max_delay: float = 0.1,
                          timeout: float = None) -> bool:
        """Attempt to acquire a reader's lock.

        Args:
            blocking:
                Whether to wait to try to acquire the lock.
            delay:
                When `blocking`, starting delay as well as the delay increment
                (in seconds).
            max_delay:
                When `blocking` the maximum delay in between attempts to
                acquire (in seconds).
            timeout:
                When `blocking`, maximal waiting time (in seconds).

        Returns:
            whether or not the acquisition succeeded
        """
        return self._acquire(blocking, delay, max_delay, timeout, exclusive=False)

    def acquire_write_lock(self,
                           blocking: bool = True,
                           delay: float = 0.01,
                           max_delay: float = 0.1,
                           timeout: float = None) -> bool:
        """Attempt to acquire a writer's lock.

        Args:
            blocking:
                Whether to wait to try to acquire the lock.
            delay:
                When `blocking`, starting delay as well as the delay increment
                (in seconds).
            max_delay:
                When `blocking` the maximum delay in between attempts to
                acquire (in seconds).
            timeout:
                When `blocking`, maximal waiting time (in seconds).

        Returns:
            whether or not the acquisition succeeded
        """
        return self._acquire(blocking, delay, max_delay, timeout, exclusive=True)

    def _acquire(self, blocking=True,
                 delay=0.01, max_delay=0.1,
                 timeout=None, exclusive=True):

        if delay < 0:
            raise ValueError("Delay must be greater than or equal to zero")
        if timeout is not None and timeout < 0:
            raise ValueError("Timeout must be greater than or equal to zero")
        if delay >= max_delay:
            max_delay = delay
        permit = None
        if exclusive and _POSIX:
            permit, deny_reason = _shared_read_registry.acquire_write_permit(
                self.path, blocking=blocking, delay=delay,
                max_delay=max_delay, timeout=timeout,
                sleep_func=self.sleep_func, logger=self.logger)
            if permit is None:
                self.logger.log(_utils.BLATHER,
                                "Writer lock on `%s` not granted: %s",
                                self.path, deny_reason)
                self.last_write_attempt = WriteAttemptReceipt(
                    False, reason=deny_reason, path=self.path)
                return False
            if permit.guard is not None:
                if self.lockfile is None:
                    self.lockfile = permit.guard
                else:
                    _interprocess_reader_writer_mechanism.close_handle(
                        permit.guard)
        try:
            if self.lockfile is None:
                self._do_open()
            watch = _utils.StopWatch(duration=timeout)
            r = _utils.Retry(delay, max_delay,
                             sleep_func=self.sleep_func, watch=watch)
            with watch:
                gotten = r(self._try_acquire, blocking, watch, exclusive)
            if not gotten:
                if permit is not None:
                    _shared_read_registry.release_write_permit(permit)
                self.last_write_attempt = WriteAttemptReceipt(
                    False, reason='lock-not-available', path=self.path)
                return False
            else:
                self._write_permit = permit
                self.last_write_attempt = WriteAttemptReceipt(
                    True, reason='acquired', path=self.path)
                self.logger.log(_utils.BLATHER,
                                "Acquired file lock `%s` after waiting %0.3fs"
                                " [%s attempts were required]", self.path,
                                watch.elapsed(), r.attempts)
                return True
        except BaseException:
            if permit is not None:
                _shared_read_registry.release_write_permit(permit)
            raise

    def _do_close(self):
        if self.lockfile is not None:
            _interprocess_reader_writer_mechanism.close_handle(self.lockfile)
            self.lockfile = None

    def release_write_lock(self):
        """Release the writer's lock."""
        if _POSIX and self._write_permit is None:
            # No local write gate permit means this handle never acquired
            # the writer lock; unlocking would target an unheld fd (and on
            # POSIX could drop this process's shared read guard locks).
            self.logger.log(_utils.BLATHER,
                            "Refusing to release writer lock on `%s`: this"
                            " process handle does not hold it", self.path)
            return
        try:
            _interprocess_reader_writer_mechanism.unlock(self.lockfile)
        except IOError:
            self.logger.exception("Could not unlock the acquired lock opened"
                                  " on `%s`", self.path)
        else:
            try:
                self._do_close()
            except IOError:
                self.logger.exception("Could not close the file handle"
                                      " opened on `%s`", self.path)
            else:
                self.logger.log(_utils.BLATHER,
                                "Unlocked and closed file lock open on"
                                " `%s`", self.path)
        finally:
            permit, self._write_permit = self._write_permit, None
            _shared_read_registry.release_write_permit(permit)

    def release_read_lock(self):
        """Release the reader's lock."""
        try:
            _interprocess_reader_writer_mechanism.unlock(self.lockfile)
        except IOError:
            self.logger.exception("Could not unlock the acquired lock opened"
                                  " on `%s`", self.path)
        else:
            try:
                self._do_close()
            except IOError:
                self.logger.exception("Could not close the file handle"
                                      " opened on `%s`", self.path)
            else:
                self.logger.log(_utils.BLATHER,
                                "Unlocked and closed file lock open on"
                                " `%s`", self.path)


def interprocess_write_locked(path: Union[Path, str]):
    """Acquires & releases an interprocess  **write** lock around the call into
    the decorated function

    Args:
        path: Path to the file used for locking.
    """
    lock = InterProcessReaderWriterLock(path)

    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            with lock.write_lock():
                return f(*args, **kwargs)

        return wrapper

    return decorator


def interprocess_read_locked(path: Union[Path, str]):
    """Acquires & releases an interprocess **read** lock around the call into
    the decorated function

    Args:
        path: Path to the file used for locking.
    """
    lock = InterProcessReaderWriterLock(path)

    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            with lock.read_lock():
                return f(*args, **kwargs)

        return wrapper

    return decorator


def interprocess_locked(path: Union[Path, str]):
    """Acquires & releases an interprocess lock around the call to the
    decorated function.

    Args:
        path: Path to the file used for locking.
   """
    lock = InterProcessLock(path)

    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            with lock:
                return f(*args, **kwargs)

        return wrapper

    return decorator
