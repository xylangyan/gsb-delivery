"""Spool-and-commit USTAR writer fed by read-once unidirectional byte streams.

The regular :class:`~libarchive.write.ArchiveWrite` interface pushes entry
headers and data straight into libarchive, so it has to know the final member
length up front and cannot take data back.  This module implements a safer
protocol for producers that only hand over a read-once stream of bytes:

* every member is fully spooled to a temporary file *before* anything is
  promised to the real archive volume, so the true length is known only once
  the source stream has genuinely ended;
* a single background committer thread feeds a native libarchive USTAR
  writer configured with 512-byte records, and every output record is
  acknowledged by the sink before the member is reported as committed;
* admission control bounds the live spool to one member larger than
  :data:`SMALL_SPOOL_LIMIT` plus at most :data:`SMALL_SPOOL_LIMIT` worth of
  other members, so a stalled source stream never grows the spool without
  limit;
* a lost output acknowledgement on a seekable sink truncates the volume back
  to the last confirmed member boundary and reopens a fresh libarchive
  writer there, isolating the failed member while the previously confirmed
  members, the following members and the final close stay valid.

Input stream contract (see :class:`InputStream` for a ready-made implementation):

* ``read(n)`` returns a non-empty ``bytes`` chunk, or ``b""`` when the stream
  is temporarily empty (the writer waits and retries; this never ends the
  member);
* genuine end of input is signalled by raising :class:`EOFError`;
* any other exception is the source's own error and is propagated unchanged
  as the cause of an :class:`InputStreamError`.
"""

from contextlib import contextmanager
import hashlib
import os
import queue
import shutil
import tempfile
import threading
import time

from .entry import ArchiveEntry, FileType
from .ffi import write_data, write_finish_entry, write_header
from .write import custom_writer


MiB = 1024 * 1024

#: Members larger than this are treated as the single "big" spool member.
SMALL_SPOOL_LIMIT = 24 * MiB

#: Hard ceiling for a single member spool, matching the 512 MiB requirement.
BIG_MEMBER_LIMIT = 512 * MiB

#: USTAR records are 512 bytes; using this as the libarchive block size makes
#: every member boundary visible in the sink right after write_finish_entry.
TAR_RECORD_SIZE = 512

#: Size of the chunks read back from spool files and handed to write_data.
SPOOL_READ_SIZE = MiB

#: Polling interval, in seconds, when an input stream reports no data.
NO_DATA_POLL_INTERVAL = 0.02


class SpoolWriterError(Exception):
    """Base class for the errors raised by the spooling writer."""


class StreamNoData(SpoolWriterError):
    """The stream kept reporting no data past the configured timeout."""


class StreamEnded(SpoolWriterError):
    """The source stream ended before the member could be completed.

    Attributes:
        pathname: the member being written.
        received: number of bytes actually produced by the source.
        expected: number of bytes announced for the member.
    """

    def __init__(self, pathname, received, expected):
        self.pathname = pathname
        self.received = received
        self.expected = expected
        super().__init__(
            f"stream for {pathname!r} ended after {received} bytes, "
            f"expected {expected}"
        )


class ShortStream(StreamEnded):
    """The source ended before the announced number of bytes was received."""


class LongStream(StreamEnded):
    """The source produced more bytes than the announced member length."""


class InputStreamError(SpoolWriterError):
    """The source stream raised its own error.

    The original exception is preserved unchanged as ``self.__cause__`` and
    is also available as :attr:`original`.
    """

    def __init__(self, pathname, original):
        self.pathname = pathname
        self.original = original
        super().__init__(
            f"stream for {pathname!r} failed: "
            f"{type(original).__name__}: {original}"
        )


class OutputAckError(SpoolWriterError):
    """The output sink did not acknowledge a block exactly as sent.

    Attributes:
        offset: confirmed volume position before the unacknowledged block.
        expected: number of bytes handed to the sink.
        received_ack: value actually returned by ``sink.write``, if any.
        original: exception raised by the sink, if any.
    """

    def __init__(self, offset, expected, received_ack, original=None):
        self.offset = offset
        self.expected = expected
        self.received_ack = received_ack
        self.original = original
        if original is not None:
            msg = (
                f"sink raised {type(original).__name__}: {original} "
                f"at volume offset {offset}"
            )
        else:
            msg = (
                f"sink acknowledged {received_ack} bytes out of {expected} "
                f"at volume offset {offset}"
            )
        super().__init__(msg)


class Receipt:
    """Confirmation that a member has been fully acknowledged by the sink.

    Attributes:
        pathname: archive path of the member.
        size: number of payload bytes, measured from the real source stream.
        offset: volume position of the first USTAR header record.
        data_offset: volume position where the payload starts.
        end_offset: volume position right after the member's padding, i.e.
            the position at which the next member starts.
    """

    __slots__ = ('pathname', 'size', 'offset', 'data_offset', 'end_offset')

    def __init__(self, pathname, size, offset, data_offset, end_offset):
        self.pathname = pathname
        self.size = size
        self.data_offset = data_offset
        self.offset = offset
        self.end_offset = end_offset

    def __repr__(self):
        return (
            f"Receipt(pathname={self.pathname!r}, size={self.size}, "
            f"offset={self.offset}, data_offset={self.data_offset}, "
            f"end_offset={self.end_offset})"
        )


class InputStream:
    """Thread-safe, read-once byte stream built on a bounded queue.

    Producers call :meth:`push` to deliver chunks and :meth:`end` to close
    the stream (optionally carrying the source's own error).  The writer
    side calls :meth:`read`, which returns ``b""`` while the queue is
    temporarily empty and raises :class:`EOFError` once the stream ended.
    """

    _END = object()

    def __init__(self, max_queue=8, read_timeout=0.05):
        self._queue = queue.Queue(maxsize=max_queue)
        self._read_timeout = read_timeout
        self._ended = False
        self._error = None

    @property
    def ended(self):
        return self._ended

    def push(self, data):
        if not data:
            return
        if self._ended:
            raise ValueError("cannot push to an ended stream")
        self._queue.put(bytes(data))

    def end(self, error=None):
        if self._ended:
            return
        self._ended = True
        self._error = error
        self._queue.put(self._END)

    def read(self, size=-1):
        try:
            item = self._queue.get(timeout=self._read_timeout)
        except queue.Empty:
            return b""
        if item is self._END:
            # Keep the sentinel visible to any repeated reader.
            self._queue.put(self._END)
            if self._error is not None:
                raise self._error
            raise EOFError("input stream ended")
        return item


def iterable_stream(iterable):
    """Adapt a chunk iterable into an :class:`InputStream`-like object.

    The iterable is consumed lazily from a background thread; exhaustion
    becomes :class:`EOFError`, an exception becomes the source error.
    """
    stream = InputStream()

    def pump():
        try:
            for chunk in iterable:
                stream.push(chunk)
            stream.end()
        except Exception as exc:  # noqa: BLE001 - forwarded verbatim
            stream.end(error=exc)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    return stream


class _PendingMember:

    __slots__ = (
        'pathname', 'spool_path', 'size', 'entry_attributes',
        'event', 'receipt', 'error',
    )

    def __init__(self, pathname, spool_path, size, entry_attributes):
        self.pathname = pathname
        self.spool_path = spool_path
        self.size = size
        self.entry_attributes = entry_attributes
        self.event = threading.Event()
        self.receipt = None
        self.error = None


class FileSink:
    """Sink writing the real archive volume to a regular file.

    libarchive emits 512-byte records, so writing each one straight to the
    OS would spend most of the time in syscalls.  Records are buffered in
    process memory and flushed in chunks of ``buffer_size`` bytes; the
    logical position returned to the writer still advances per record.
    The file supports :meth:`truncate`, which lets the writer discard an
    unacknowledged member and keep the volume structurally valid.
    """

    def __init__(self, path, buffer_size=MiB):
        self.path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        self._buffer = bytearray()
        self._buffer_size = buffer_size
        self._physical = 0
        self._position = 0

    @property
    def position(self):
        return self._position

    def _flush(self):
        if not self._buffer:
            return
        data = self._buffer
        written = 0
        while written < len(data):
            count = os.write(self._fd, data[written:])
            if count == 0:  # pragma: no cover - regular files do not do this
                raise OSError("short write to archive volume")
            written += count
        self._physical += written
        self._buffer = bytearray()

    def write(self, data):
        self._buffer.extend(data)
        self._position += len(data)
        if len(self._buffer) >= self._buffer_size:
            self._flush()
        return len(data)

    def truncate(self, offset):
        # Persist pending bytes first so ftruncate works from an accurate
        # on-disk length, then roll the file (and our logical position) back.
        self._flush()
        if offset < self._physical:
            os.ftruncate(self._fd, offset)
            self._physical = offset
        os.lseek(self._fd, offset, os.SEEK_SET)
        self._physical = offset
        self._position = offset

    def flush(self):
        self._flush()
        os.fsync(self._fd)

    def close(self):
        if self._fd is not None:
            self._flush()
            os.close(self._fd)
            self._fd = None


class MemorySink:
    """In-memory sink, mainly useful for tests.

    Set :attr:`fail_next_ack` to make the next :meth:`write` call save the
    block (it stays in the buffer) but return a wrong acknowledgement,
    simulating a lost receipt.
    """

    def __init__(self):
        self.data = bytearray()
        self.position = 0
        self.fail_next_ack = False

    def write(self, data):
        self.data.extend(data)
        self.position += len(data)
        if self.fail_next_ack:
            self.fail_next_ack = False
            return 0
        return len(data)

    def truncate(self, offset):
        del self.data[offset:]
        self.position = offset

    def close(self):
        pass

    def getvalue(self):
        return bytes(self.data)


class SpoolingArchiveWriter:
    """Stream members into a USTAR volume with spooling and acknowledgements.

    Args:
        sink: object with ``write(bytes) -> int`` (must return the number of
            accepted bytes), an optional ``truncate(offset)`` for recovery
            from a lost acknowledgement and an optional ``close()``.
        format_name: libarchive write format, defaults to ``'ustar'``.
        spool_dir: directory holding the temporary member spools.
        nodata_timeout: if given, seconds without any data after which
            :class:`StreamNoData` is raised; ``None`` means retry forever.
        on_no_data: optional callback invoked (with the pathname) every time
            the source stream temporarily returns no data.
    """

    def __init__(
        self, sink, format_name='ustar', *, spool_dir=None,
        nodata_timeout=None, on_no_data=None, header_codec='utf-8',
    ):
        self._sink = sink
        self._format_name = format_name
        self._nodata_timeout = nodata_timeout
        self._on_no_data = on_no_data
        self._header_codec = header_codec

        self._spool_dir = tempfile.mkdtemp(prefix='libarchive-spool-',
                                           dir=spool_dir)
        self._lock = threading.Lock()
        self._admission = threading.Condition(self._lock)
        self._queue = queue.Queue()

        # Admission state, guarded by self._lock.
        self._big_active = False
        self._small_bytes = 0
        self._spool_bytes_current = 0
        self._spool_bytes_max = 0

        # Committer state, only touched by the committer thread.
        self._out_pos = 0
        self._member_start = None
        self._commit_error = None
        self._archive_cm = None
        self._archive = None

        self._fatal = None
        self._closed = False
        self._receipts = []
        self.stats = {
            'members_offered': 0,
            'members_committed': 0,
            'members_rejected': 0,
            'nodata_events': 0,
            'ack_failures': 0,
            'spool_bytes_max': 0,
        }

        self._committer = threading.Thread(
            target=self._run_committer, name='libarchive-spool-committer'
        )
        self._committer.start()

    # -- lifecycle ----------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        """Wait for every queued member, close the archive and the sink."""
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._committer.join()
        try:
            if self._fatal is not None:
                raise self._fatal
        finally:
            shutil.rmtree(self._spool_dir, ignore_errors=True)

    @property
    def receipts(self):
        """Confirmed member receipts, in the order they reached the sink."""
        return list(self._receipts)

    @property
    def spool_directory(self):
        return self._spool_dir

    def spool_bytes(self):
        """Total bytes currently held in spool files."""
        with self._lock:
            return self._spool_bytes_current

    # -- producer side ------------------------------------------------------

    def add_stream(self, pathname, stream, size, permission=0o644,
                   **entry_attributes):
        """Spool one member and block until it is acknowledged or rejected.

        Returns:
            Receipt: the confirmed :class:`Receipt` once every byte of the
            member has been acknowledged by the sink.

        Raises:
            ShortStream: the source ended before ``size`` bytes arrived.
            LongStream: the source produced more than ``size`` bytes.
            InputStreamError: the source raised its own error.
            StreamNoData: ``nodata_timeout`` elapsed without data.
            OutputAckError: the sink did not acknowledge the member.
        """
        if size < 0:
            raise ValueError("member size must be non-negative")
        if size > BIG_MEMBER_LIMIT:
            raise ValueError(
                f"member {pathname!r} is larger than the "
                f"{BIG_MEMBER_LIMIT}-byte spool limit"
            )
        if self._closed:
            raise SpoolWriterError("the writer is already closed")
        if self._fatal is not None:
            raise self._fatal

        with self._lock:
            self.stats['members_offered'] += 1
            self._acquire_admission(size)

        spool_path = None
        try:
            fd, spool_path = tempfile.mkstemp(
                prefix='member-', dir=self._spool_dir
            )
            try:
                self._spool_data(pathname, stream, size, fd)
            except Exception:
                with self._lock:
                    self.stats['members_rejected'] += 1
                raise
            finally:
                os.close(fd)

            if self._fatal is not None:
                raise self._fatal

            pending = _PendingMember(
                pathname, spool_path, size,
                {'perm': permission, **entry_attributes},
            )
            spool_path = None
            self._queue.put(pending)
            while not pending.event.wait(0.1):
                if self._fatal is not None:
                    raise self._fatal
            if pending.error is not None:
                raise pending.error
            self._receipts.append(pending.receipt)
            return pending.receipt
        finally:
            if spool_path is not None:
                self._delete_spool(spool_path)
            self._release_admission(size)

    def _acquire_admission(self, size):
        # The two gates are independent: big members are serialized (at most
        # one at a time), while small members may always fill the 24 MiB
        # slack, even while a big member is still spooling.  This keeps the
        # live spool at one big member plus at most SMALL_SPOOL_LIMIT.
        condition = self._admission
        if size > SMALL_SPOOL_LIMIT:
            while self._big_active:
                condition.wait()
            self._big_active = True
        else:
            while self._small_bytes + size > SMALL_SPOOL_LIMIT:
                condition.wait()
            self._small_bytes += size

    def _release_admission(self, size):
        with self._admission:
            if size > SMALL_SPOOL_LIMIT:
                self._big_active = False
            else:
                self._small_bytes -= size
            self._admission.notify_all()

    def _spool_data(self, pathname, stream, size, fd):
        # The member is only complete once the source *genuinely* ends: the
        # announced byte count alone is not enough, since a source could
        # still overshoot or stay open.  Empty reads are temporary no-data
        # signals and are retried without counting as end of input.
        received = 0
        idle_since = None
        while True:
            try:
                chunk = stream.read(size - received if received < size else -1)
            except EOFError:
                if received < size:
                    raise ShortStream(pathname, received, size)
                return received
            except Exception as exc:
                raise InputStreamError(pathname, exc) from exc

            if not chunk:
                with self._lock:
                    self.stats['nodata_events'] += 1
                if self._on_no_data is not None:
                    self._on_no_data(pathname)
                if self._nodata_timeout is None:
                    idle_since = None
                else:
                    now = time.monotonic()
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since > self._nodata_timeout:
                        raise StreamNoData(
                            f"no data for {pathname!r} in "
                            f"{self._nodata_timeout} seconds"
                        )
                time.sleep(NO_DATA_POLL_INTERVAL)
                continue
            idle_since = None

            if received + len(chunk) > size:
                keep = size - received
                if keep:
                    os.write(fd, chunk[:keep])
                    self._account_spool(keep)
                raise LongStream(pathname, size, size)

            os.write(fd, chunk)
            received += len(chunk)
            self._account_spool(len(chunk))

    def _account_spool(self, delta):
        with self._lock:
            self._spool_bytes_current += delta
            if self._spool_bytes_current > self._spool_bytes_max:
                self._spool_bytes_max = self._spool_bytes_current
                self.stats['spool_bytes_max'] = self._spool_bytes_max

    def _delete_spool(self, spool_path):
        try:
            size = os.path.getsize(spool_path)
        except OSError:
            size = 0
        try:
            os.unlink(spool_path)
        except OSError:
            pass
        with self._lock:
            self._spool_bytes_current = max(
                0, self._spool_bytes_current - size
            )

    # -- committer side -----------------------------------------------------

    def _sink_write(self, data):
        # Called through libarchive's ctypes write callback: exceptions must
        # not escape, so a failure is stashed and signalled by returning 0,
        # which puts libarchive in the FATAL state immediately.
        try:
            ack = self._sink.write(data)
        except Exception as exc:  # noqa: BLE001 - forwarded to member owner
            self._commit_error = OutputAckError(
                self._out_pos, len(data), None, original=exc
            )
            return 0
        if not isinstance(ack, int) or ack != len(data):
            self._commit_error = OutputAckError(
                self._out_pos, len(data), ack
            )
            return 0
        if self._member_start is None:
            self._member_start = self._out_pos
        self._out_pos += ack
        return ack

    def _open_archive(self):
        self._archive_cm = custom_writer(
            self._sink_write, self._format_name,
            block_size=TAR_RECORD_SIZE, header_codec=self._header_codec,
        )
        self._archive = self._archive_cm.__enter__()

    def _close_archive(self):
        if self._archive_cm is None:
            return
        cm = self._archive_cm
        self._archive_cm = None
        self._archive = None
        try:
            cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - expected on a FATAL archive
            pass

    def _run_committer(self):
        try:
            self._open_archive()
            while self._fatal is None:
                pending = self._queue.get()
                if pending is None:
                    break
                self._commit_member(pending)
            if self._fatal is not None:
                self._fail_all_waiters(self._fatal)
                self._abort_archive()
                self._close_sink_best_effort()
            else:
                self._close_archive()
                sink_close = getattr(self._sink, 'close', None)
                if sink_close is not None:
                    sink_close()
        except Exception as exc:  # noqa: BLE001 - fatal sink/writer failure
            self._fatal = exc
            self._abort_archive()
            self._fail_all_waiters(exc)
            self._close_sink_best_effort()

    def _close_sink_best_effort(self):
        sink_close = getattr(self._sink, 'close', None)
        if sink_close is None:
            return
        try:
            sink_close()
        except Exception:  # noqa: BLE001 - the original error wins
            pass

    def _fail_all_waiters(self, error):
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                continue
            self._delete_spool(item.spool_path)
            item.error = error
            item.event.set()

    def _abort_archive(self):
        self._close_archive()

    def _commit_member(self, pending):
        member_start = self._out_pos
        self._member_start = None
        self._commit_error = None
        error = None
        entry = ArchiveEntry(
            pathname=pending.pathname,
            size=pending.size,
            filetype=FileType.REGULAR_FILE,
            header_codec=self._header_codec,
            **pending.entry_attributes,
        )
        try:
            write_header(self._archive._pointer, entry._entry_p)
            with open(pending.spool_path, 'rb') as spool:
                while True:
                    block = spool.read(SPOOL_READ_SIZE)
                    if not block:
                        break
                    write_data(self._archive._pointer, block, len(block))
            write_finish_entry(self._archive._pointer)
        except Exception as exc:  # noqa: BLE001 - classified below
            error = self._commit_error or OutputAckError(
                self._out_pos, 0, None, original=exc
            )

        if error is None:
            if self._member_start is None:
                # No output record was needed at all; anchor at the known
                # volume position instead of leaving a None receipt offset.
                self._member_start = member_start
            receipt = Receipt(
                pending.pathname, pending.size,
                self._member_start,
                self._member_start + TAR_RECORD_SIZE,
                self._out_pos,
            )
            # Free the spool before releasing the producer: the producer only
            # releases its admission slot once the event is observed, which
            # guarantees the next big member cannot start before these bytes
            # have left the spool budget.
            self._delete_spool(pending.spool_path)
            pending.receipt = receipt
            pending.event.set()
            with self._lock:
                self.stats['members_committed'] += 1
            return

        self._handle_commit_failure(pending, error)

    def _handle_commit_failure(self, pending, error):
        with self._lock:
            self.stats['ack_failures'] += 1
            self.stats['members_rejected'] += 1

        truncate = getattr(self._sink, 'truncate', None)
        if truncate is None:
            self._fatal = error
            pending.error = error
            self._delete_spool(pending.spool_path)
            pending.event.set()
            self._abort_archive()
            self._fail_all_waiters(error)
            return

        # Roll every unacknowledged byte of this member back and reopen a
        # fresh libarchive stream at the last confirmed member boundary.
        rollback_to = (
            self._member_start
            if self._member_start is not None
            else self._out_pos
        )
        self._abort_archive()
        try:
            truncate(rollback_to)
        except Exception as exc:  # noqa: BLE001
            fatal = OutputAckError(self._out_pos, 0, None, original=exc)
            self._fatal = fatal
            pending.error = error
            self._delete_spool(pending.spool_path)
            pending.event.set()
            self._fail_all_waiters(fatal)
            return

        self._out_pos = rollback_to
        self._member_start = None
        self._commit_error = None
        try:
            self._open_archive()
        except Exception as exc:  # noqa: BLE001
            self._fatal = exc
            pending.error = error
            self._delete_spool(pending.spool_path)
            pending.event.set()
            self._fail_all_waiters(exc)
            return

        pending.error = error
        self._delete_spool(pending.spool_path)
        pending.event.set()


@contextmanager
def spooling_writer(sink, format_name='ustar', **kwargs):
    """Context-managed :class:`SpoolingArchiveWriter`."""
    writer = SpoolingArchiveWriter(sink, format_name, **kwargs)
    try:
        yield writer
    finally:
        writer.close()


def patterned_chunks(seed, size, chunk_size=4 * MiB):
    """Yield deterministic chunks totalling ``size`` bytes, cheap to generate.

    Every chunk is the SHA-256 of a position counter (keyed by ``seed``)
    repeated to fill the chunk, so the content is reproducible with
    :func:`hash_patterned` without either side keeping the payload in
    memory or paying for a hash call per record.
    """
    base = hashlib.sha256(f'libarchive-spool-{seed}'.encode()).digest()
    produced = 0
    counter = 0
    while produced < size:
        block_size = min(chunk_size, size - produced)
        digest = hashlib.sha256(
            base + counter.to_bytes(8, 'little')
        ).digest()
        repeats = block_size // len(digest) + 1
        yield (digest * repeats)[:block_size]
        produced += block_size
        counter += 1


def hash_patterned(seed, size, chunk_size=4 * MiB):
    """Recompute the checksum of :func:`patterned_chunks` without storing it."""
    digest = hashlib.sha256()
    for block in patterned_chunks(seed, size, chunk_size):
        digest.update(block)
    return digest.hexdigest()
