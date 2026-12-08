VERSION = 1
MAGIC = b"Obj" + chr(VERSION).encode()
SYNC_SIZE = 16
HEADER_SCHEMA = {
    "type": "record",
    "name": "org.apache.avro.file.Header",
    "fields": [
        {
            "name": "magic",
            "type": {"type": "fixed", "name": "magic", "size": len(MAGIC)},
        },
        {"name": "meta", "type": {"type": "map", "values": "bytes"}},
        {"name": "sync", "type": {"type": "fixed", "name": "sync", "size": SYNC_SIZE}},
    ],
}


# The amount of data a "skip" operation reads from the underlying stream at
# once.  Skipping a large value must not materialize the whole value, so this
# is deliberately small enough to keep the resident set bounded while still
# avoiding a system call per byte.
SKIP_CHUNK_SIZE = 1024 * 1024


def stream_position(fo):
    """Return the current absolute position, or ``None`` if unavailable."""
    try:
        return fo.tell()
    except Exception:
        return None


class SchemaResolutionError(Exception):
    pass


class SkipBoundaryError(EOFError):
    """Raised when a declared value cannot fit inside its containing block.

    ``offset`` is the absolute stream offset at which the first violation was
    provable.  When the underlying stream cannot report its position it is
    ``None``.  The remaining attributes describe the enclosing block.
    """

    def __init__(
        self,
        message,
        *,
        offset=None,
        block_start=None,
        block_size=None,
        remaining=None,
        requested=None,
    ):
        super().__init__(message)
        self.offset = offset
        self.block_start = block_start
        self.block_size = block_size
        self.remaining = remaining
        self.requested = requested


def invalid_index_error(what, index, fo, choices, *, offset=None):
    """Build a boundary error for an index outside a union/enum schema.

    ``offset`` should be the first byte of the offending index when the caller
    knows it; otherwise the current stream position is used.
    """
    if offset is None:
        offset = stream_position(fo)
    return SkipBoundaryError(
        f"invalid {what} index {index} at byte {offset}; expected 0..{choices - 1}",
        offset=offset,
        block_start=getattr(fo, "block_start", None),
        block_size=getattr(fo, "block_size", None),
        remaining=getattr(fo, "remaining", None),
        requested=None,
    )


class _BoundedReader:
    """A read-only view of a stream that cannot read beyond a byte boundary.

    Both readers and skippers use this for negative-count array/map blocks and
    for null-codec container blocks.  The Avro specification makes the block
    length authoritative, so a value declaration that runs past the block is
    rejected *before* the first byte of the following data is consumed.
    """

    __slots__ = (
        "_fo",
        "_remaining",
        "_consumed",
        "_start",
        "_block_size",
        "_context",
    )

    def __init__(self, fo, limit, *, context="block", block_start=None):
        if limit < 0:
            raise SkipBoundaryError(
                f"negative {context} size {limit}",
                offset=block_start,
                block_start=block_start,
                block_size=limit,
                remaining=limit,
                requested=0,
            )
        if block_start is not None:
            self._start = block_start
        else:
            self._start = stream_position(fo)
        parent_remaining = getattr(fo, "remaining", None)
        if parent_remaining is not None and limit > parent_remaining:
            offset = self._start
            raise SkipBoundaryError(
                f"{context} declares {limit} bytes at byte {offset} but only "
                f"{parent_remaining} remain in its parent block",
                offset=offset,
                block_start=self._start,
                block_size=limit,
                remaining=parent_remaining,
                requested=limit,
            )
        self._fo = fo
        self._remaining = limit
        self._consumed = 0
        self._block_size = limit
        self._context = context

    @property
    def remaining(self):
        return self._remaining

    @property
    def consumed(self):
        return self._consumed

    @property
    def block_start(self):
        return self._start

    @property
    def block_size(self):
        return self._block_size

    def tell(self):
        if self._start is None:
            raise OSError("underlying stream does not support tell")
        return self._start + self._consumed

    def read(self, size=-1):
        if size is None or size < 0:
            size = self._remaining
        if size > self._remaining:
            offset = None if self._start is None else self._start + self._consumed
            raise SkipBoundaryError(
                f"{self._context} boundary violated at byte {offset}: "
                f"requested {size} bytes with only {self._remaining} left "
                f"in a block of {self._block_size} bytes",
                offset=offset,
                block_start=self._start,
                block_size=self._block_size,
                remaining=self._remaining,
                requested=size,
            )
        data = self._fo.read(size)
        self._remaining -= len(data)
        self._consumed += len(data)
        return data

    def check_consumed(self):
        if self._remaining:
            offset = None if self._start is None else self._start + self._consumed
            raise SkipBoundaryError(
                f"{self._context} has {self._remaining} unread bytes at byte "
                f"{offset} (block started at {self._start}, "
                f"size {self._block_size})",
                offset=offset,
                block_start=self._start,
                block_size=self._block_size,
                remaining=self._remaining,
                requested=0,
            )

    def skip_remaining(self):
        """Consume any unread bytes in bounded chunks, then validate."""
        while self._remaining:
            chunk = self.read(min(self._remaining, SKIP_CHUNK_SIZE))
            if not chunk:
                offset = None if self._start is None else self._start + self._consumed
                raise SkipBoundaryError(
                    f"{self._context} at byte {offset} is truncated: "
                    f"{self._remaining} of {self._block_size} bytes missing",
                    offset=offset,
                    block_start=self._start,
                    block_size=self._block_size,
                    remaining=self._remaining,
                    requested=0,
                )
        self.check_consumed()


def read_null_block_view(fo, size):
    """Return a bounded, streaming view over an uncompressed container block.

    Container blocks are declared with a length in the file header line.  A
    record reader that only needs a subset of the block's fields should not
    first copy the whole block into memory.  This view keeps the raw stream
    position, enforces the declared length, and lets the caller consume the
    block exactly.
    """
    block_start = stream_position(fo)
    return _BoundedReader(fo, size, context="container block", block_start=block_start)


def check_bounded_declaration(fo, size, context="value"):
    """Reject a value declaration that cannot fit in its enclosing block.

    This runs *before* the value's bytes are consumed, so the reported
    ``offset`` is the first byte at which the mismatch is provable and no
    following item or record is touched.
    """
    if size < 0:
        raise EOFError(f"Negative {context} length {size}")
    remaining = getattr(fo, "remaining", None)
    if remaining is not None and size > remaining:
        offset = stream_position(fo)
        raise SkipBoundaryError(
            f"{context} declares {size} bytes at byte {offset} but only "
            f"{remaining} remain in its enclosing block",
            offset=offset,
            block_start=getattr(fo, "block_start", None),
            block_size=getattr(fo, "block_size", None),
            remaining=remaining,
            requested=size,
        )


def missing_codec_lib(codec, *libraries):
    def missing(fo):
        raise ValueError(
            f"{codec} codec is supported but you need to install one of the "
            + f"following libraries: {libraries}"
        )

    return missing
