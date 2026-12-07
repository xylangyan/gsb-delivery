"""
Append-only streaming encoders for COBS and COBS/R.

An encoder accepts a frame as a sequence of arbitrary-sized chunks.  No
framing delimiter is produced; the caller is responsible for writing the
frame delimiter after :meth:`finish`.

After each chunk, :meth:`feed` returns the longest prefix of the frame's
final encoded form that is identical for every possible continuation of the
frame, including the possibility that the frame ends at this point.  Bytes
already returned by an encoder are never repeated.

The encoder state is bounded: at most one unresolved block of 254 input bytes
is retained.  A checkpoint is a fixed-size opaque byte string which may be
saved and given to another process to resume the same frame.
"""

import struct

# Checkpoint layout:
#   magic (4), version (1), variant (1), flags (1), run length (1),
#   consumed input length (8, little endian), emitted output length (8),
#   run bytes (254, zero padded).
_CHECKPOINT_MAGIC = b'CBS1'
_CHECKPOINT_VERSION = 1
_CHECKPOINT_STRUCT = struct.Struct('<4sBBBBQQ')
_CHECKPOINT_RUN_SIZE = 254
_CHECKPOINT_SIZE = _CHECKPOINT_STRUCT.size + _CHECKPOINT_RUN_SIZE

_VARIANT_COBS = 0
_VARIANT_COBSR = 1

_FLAG_FINAL_ZERO = 0x01
_FLAG_BLOCK_PENDING = 0x02
_FLAG_FINISHED = 0x04
_FLAG_MASK = _FLAG_FINAL_ZERO | _FLAG_BLOCK_PENDING | _FLAG_FINISHED


class _Checkpoint(bytes):
    """Opaque fixed-size checkpoint data.

    The object is a ``bytes`` subclass, so it can be stored or transmitted
    like ordinary bytes.  It is also callable, which lets ``encoder.checkpoint``
    behave like a method whether it is invoked or used as an attribute.
    """

    __slots__ = ()

    def __call__(self):
        return bytes(self)


def _get_buffer_view(in_bytes):
    mv = memoryview(in_bytes)
    if mv.ndim > 1 or mv.itemsize > 1:
        raise BufferError('object must be a single-dimension buffer of bytes.')
    try:
        if mv.format != 'B':
            mv = mv.cast('B')
    except AttributeError:
        pass
    return mv


class _StreamEncoderBase(object):
    _variant_id = None
    _variant_name = None

    def __init__(self, checkpoint=None, state=None):
        if checkpoint is not None and state is not None:
            raise TypeError('checkpoint and state are mutually exclusive')
        if state is not None:
            checkpoint = state

        self._run = bytearray()
        self._final_zero = True
        self._block_pending = False
        self._finished = False
        self._consumed = 0
        self._emitted = 0

        if checkpoint is not None:
            self.restore(checkpoint)

    def feed(self, in_bytes=b''):
        """Append a chunk of source bytes and return newly confirmed output.

        An empty chunk is a no-op, not an end-of-frame notification.  Call
        :meth:`finish` to signal the end of the frame.
        """
        if isinstance(in_bytes, str):
            raise TypeError('Unicode-objects must be encoded as bytes first')
        in_bytes_mv = _get_buffer_view(in_bytes)
        if self._finished:
            if len(in_bytes_mv) != 0:
                raise ValueError('cannot feed data to a finished encoder')
            return b''

        out_bytes = bytearray()
        self._feed_impl(in_bytes_mv, out_bytes)
        self._consumed += len(in_bytes_mv)
        self._emitted += len(out_bytes)
        return bytes(out_bytes)

    def finish(self):
        """Signal the end of the frame and return the remaining output.

        The complete concatenation of all :meth:`feed` results and this
        result is exactly the bytes returned by the module's ``encode``
        function for the same source data.
        """
        if self._finished:
            return b''
        out_bytes = bytearray()
        self._finish_impl(out_bytes)
        self._finished = True
        self._emitted += len(out_bytes)
        return bytes(out_bytes)

    def _feed_impl(self, in_bytes_mv, out_bytes):
        raise NotImplementedError

    def _finish_impl(self, out_bytes):
        raise NotImplementedError

    @property
    def checkpoint(self):
        """Fixed-size opaque state that can be saved and resumed later."""
        flags = 0
        if self._final_zero:
            flags |= _FLAG_FINAL_ZERO
        if self._block_pending:
            flags |= _FLAG_BLOCK_PENDING
        if self._finished:
            flags |= _FLAG_FINISHED

        run_bytes = bytes(self._run)
        run_bytes += b'\x00' * (_CHECKPOINT_RUN_SIZE - len(run_bytes))
        return _Checkpoint(
            _CHECKPOINT_STRUCT.pack(
                _CHECKPOINT_MAGIC,
                _CHECKPOINT_VERSION,
                self._variant_id,
                flags,
                len(self._run),
                self._consumed,
                self._emitted,
            ) + run_bytes
        )

    @property
    def state(self):
        """Alias for :attr:`checkpoint`."""
        return self.checkpoint

    def getstate(self):
        """Return the checkpoint as plain bytes."""
        return bytes(self.checkpoint)

    def restore(self, checkpoint):
        """Replace this encoder's state with data from a saved checkpoint."""
        if isinstance(checkpoint, str):
            raise TypeError('checkpoint must be bytes-like')
        checkpoint_mv = _get_buffer_view(checkpoint)
        if len(checkpoint_mv) != _CHECKPOINT_SIZE:
            raise ValueError('invalid checkpoint size')

        raw = bytes(checkpoint_mv)
        (magic, version, variant, flags, run_len,
         consumed, emitted) = _CHECKPOINT_STRUCT.unpack(
            raw[:_CHECKPOINT_STRUCT.size]
        )
        if magic != _CHECKPOINT_MAGIC:
            raise ValueError('invalid checkpoint')
        if version != _CHECKPOINT_VERSION:
            raise ValueError('unsupported checkpoint version')
        if variant != self._variant_id:
            raise ValueError('checkpoint belongs to a different encoder variant')
        if flags & ~_FLAG_MASK:
            raise ValueError('invalid checkpoint flags')
        if run_len > _CHECKPOINT_RUN_SIZE:
            raise ValueError('invalid checkpoint run length')

        run_bytes = raw[_CHECKPOINT_STRUCT.size:]
        pending_run = bytearray(run_bytes[:run_len])
        if 0 in pending_run:
            raise ValueError('invalid checkpoint run data')

        block_pending = bool(flags & _FLAG_BLOCK_PENDING)
        finished = bool(flags & _FLAG_FINISHED)
        if block_pending and run_len != 0:
            raise ValueError('invalid checkpoint pending block')
        if finished and (block_pending or run_len != 0):
            raise ValueError('invalid finished checkpoint')

        self._run = pending_run
        self._final_zero = bool(flags & _FLAG_FINAL_ZERO)
        self._block_pending = block_pending
        self._finished = finished
        self._consumed = consumed
        self._emitted = emitted

    @classmethod
    def from_checkpoint(cls, checkpoint):
        """Create an encoder resumed from a saved checkpoint."""
        return cls(checkpoint=checkpoint)

    @classmethod
    def from_state(cls, state):
        """Alias for :meth:`from_checkpoint`."""
        return cls.from_checkpoint(state)

    @classmethod
    def resume(cls, checkpoint):
        """Alias for :meth:`from_checkpoint`."""
        return cls.from_checkpoint(checkpoint)

    def copy(self):
        """Return an independent encoder with the same state."""
        return self.from_checkpoint(self.checkpoint)

    def __getstate__(self):
        return self.getstate()

    def __setstate__(self, state):
        self.restore(state)

    def encode(self, in_bytes=b''):
        """Alias for :meth:`feed`."""
        return self.feed(in_bytes)

    def update(self, in_bytes=b''):
        """Alias for :meth:`feed`."""
        return self.feed(in_bytes)

    def append(self, in_bytes=b''):
        """Alias for :meth:`feed`."""
        return self.feed(in_bytes)

    def finalize(self):
        """Alias for :meth:`finish`."""
        return self.finish()

    def close(self):
        """Alias for :meth:`finish`."""
        return self.finish()

    def end(self):
        """Alias for :meth:`finish`."""
        return self.finish()

    @property
    def finished(self):
        return self._finished

    @property
    def done(self):
        return self._finished

    @property
    def closed(self):
        return self._finished

    @property
    def emitted(self):
        """Number of encoded body bytes returned so far."""
        return self._emitted

    @property
    def consumed(self):
        """Number of source bytes accepted so far."""
        return self._consumed

    @property
    def pending(self):
        """Number of source bytes still held by the encoder."""
        return len(self._run) + (1 if self._block_pending else 0)

    def __repr__(self):
        return '<%s %s, finished=%r, pending=%d>' % (
            self.__class__.__name__,
            self._variant_name,
            self._finished,
            self.pending,
        )

    @classmethod
    def encode_incremental(cls, chunks, end=True):
        """Encode an iterable of chunks and return the concatenated result.

        This is a convenience wrapper around :meth:`feed` and :meth:`finish`
        for callers that already hold every chunk.
        """
        encoder = cls()
        output = bytearray()
        for chunk in chunks:
            output += encoder.feed(chunk)
        if end:
            output += encoder.finish()
        return bytes(output)

    @classmethod
    def prefix_after(cls, chunks):
        """Return the maximal prefix after feeding all the given chunks.

        The result is what :meth:`feed` would have returned cumulatively,
        treating the supplied chunks as the frame so far.
        """
        encoder = cls()
        output = bytearray()
        for chunk in chunks:
            output += encoder.feed(chunk)
        return bytes(output)


def stream_encoder(variant='cobs'):
    """Create a streaming encoder for the named variant.

    ``variant`` is either ``'cobs'`` (the default) or ``'cobsr'`` (also
    accepted as ``'cobs/r'``).
    """
    if isinstance(variant, type) and issubclass(variant, _StreamEncoderBase):
        return variant()
    normalised = str(variant).lower().replace('/', '').replace('_', '')
    if normalised == 'cobs':
        return CobsStreamEncoder()
    if normalised == 'cobsr':
        return CobsrStreamEncoder()
    raise ValueError('unknown encoder variant: %r' % (variant,))


class CobsStreamEncoder(_StreamEncoderBase):
    """Append-only COBS encoder."""

    _variant_id = _VARIANT_COBS
    _variant_name = 'COBS'

    def _feed_impl(self, in_bytes_mv, out_bytes):
        run = self._run
        for in_char in in_bytes_mv:
            if in_char == 0:
                out_bytes.append(len(run) + 1)
                out_bytes += run
                run.clear()
                self._final_zero = True
            else:
                run.append(in_char)
                if len(run) == 0xFE:
                    out_bytes.append(0xFF)
                    out_bytes += run
                    run.clear()
                    self._final_zero = False

    def _finish_impl(self, out_bytes):
        run = self._run
        if run:
            out_bytes.append(len(run) + 1)
            out_bytes += run
            run.clear()
        elif self._final_zero:
            out_bytes.append(1)


class CobsrStreamEncoder(_StreamEncoderBase):
    """Append-only COBS/R encoder."""

    _variant_id = _VARIANT_COBSR
    _variant_name = 'COBS/R'

    def _feed_impl(self, in_bytes_mv, out_bytes):
        run = self._run
        for in_char in in_bytes_mv:
            if self._block_pending:
                out_bytes.append(0xFF)
                self._block_pending = False
                self._final_zero = False

            if in_char == 0:
                out_bytes.append(len(run) + 1)
                out_bytes += run
                run.clear()
                self._final_zero = True
            else:
                run.append(in_char)
                if len(run) == 0xFE:
                    last_char = run[-1]
                    out_bytes.append(0xFF)
                    if last_char != 0xFF:
                        out_bytes += run
                        run.clear()
                        self._final_zero = False
                    else:
                        out_bytes += run[:-1]
                        run.clear()
                        self._block_pending = True
                        self._final_zero = False

    def _finish_impl(self, out_bytes):
        run = self._run
        if self._block_pending:
            self._block_pending = False
        elif run:
            final_byte_value = run[-1]
            length_value = len(run) + 1
            if final_byte_value < length_value:
                out_bytes.append(length_value)
                out_bytes += run
            else:
                out_bytes.append(final_byte_value)
                out_bytes += run[:-1]
            run.clear()
        elif self._final_zero:
            out_bytes.append(1)
