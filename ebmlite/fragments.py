"""
Read EBML documents that arrive as several read-only fragments ("volumes").

A fragment is a piece of an EBML document whose bytes were copied verbatim from
their original offsets.  Fragments may be adjacent, may contain holes, and may
overlap ranges that were already ingested.  This module treats the collection
as a single sparse, read-only byte space and crawls the EBML structure over it
without ever materializing the whole document.

The design is intentionally conservative about completeness:

* The end of the data currently available is never treated as the end of an
  element.  In particular, an unknown-length master element remains unresolved
  when a hole follows its last visible child.
* An element is deliverable only when its header and its complete extent are
  covered by fragments.  Elements with independent start/end evidence can be
  delivered even when a hole elsewhere prevents the overall progress watermark
  from advancing.
* The overall watermark advances only through *contiguous* coverage.  A later,
  complete fragment cannot move progress past an earlier hole.
* Overlaps are catalogued (and byte-compared in bounded chunks) so callers can
  see which provenance supplied the chosen bytes instead of guessing from
  byte counts.
* All reads go through a small, byte-capped chunk cache.  Scanning a large
  document does not grow with the document size.

The scanner is exposed both as an iterator (:meth:`FragmentedDocument.scan`)
and through :func:`scanFragments`.  A :class:`ScanState` can be saved between
runs; it records confirmed ranges, unresolved boundaries, and delivered
extents, not payload data.
"""

__author__ = "David Randall Stokes, Connor Flanigan"
__copyright__ = "Copyright 2026, Mide Technology Corporation"
__credits__ = "David Randall Stokes, Connor Flanigan, Becker Awqatty, Derek Witt"

__all__ = ['ByteRange', 'Range', 'Extent', 'Fragment', 'Volume', 'FragmentSet',
           'FragmentStore', 'VolumeSet', 'SparseFile', 'SparseReader',
           'FragmentedReader', 'FragmentReader', 'Conflict',
           'IncompleteDataError', 'MissingDataError', 'GapError',
           'OverlapConflictError', 'ConflictError', 'TruncatedElementError',
           'UnresolvedElementError', 'UnresolvedGroupError', 'ElementRecord',
           'Delivery', 'ScanState', 'DeliveryLedger', 'FragmentedDocument',
           'FragmentDocument', 'FragmentedEBML', 'FragmentScanner',
           'scanFragments', 'openFragments', 'readFragments', 'loadFragments']

import bisect
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from io import BytesIO, IOBase
import json
import os
from pathlib import Path
import threading
from typing import Any, BinaryIO, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from .decoding import decodeIDLength, decodeIntLength

DEFAULT_CHUNK_SIZE = 64 * 1024
DEFAULT_CACHE_SIZE = 8 * 1024 * 1024
UNKNOWN_SIZE_BYTES = b'\xff'
_MISSING = object()


# ==============================================================================
# Ranges
# ==============================================================================

class ByteRange(tuple):
    """ An immutable, half-open byte range ``[start, end)``. """

    def __new__(cls, start: int, end: Optional[int] = None):
        if end is None:
            end = start
        if start < 0 or end < start:
            raise ValueError("Invalid byte range: %r..%r" % (start, end))
        return tuple.__new__(cls, (int(start), int(end)))

    @property
    def start(self) -> int:
        return self[0]

    @property
    def end(self) -> int:
        return self[1]

    @property
    def length(self) -> int:
        return self[1] - self[0]

    def intersects(self, other: Tuple[int, int]) -> bool:
        return self.start < other[1] and other[0] < self.end

    def intersection(self, other: Tuple[int, int]) -> Optional["ByteRange"]:
        lo = max(self.start, other[0])
        hi = min(self.end, other[1])
        return ByteRange(lo, hi) if lo < hi else None

    def contains(self, offset: int) -> bool:
        return self.start <= offset < self.end

    def containsRange(self, other: Tuple[int, int]) -> bool:
        return self.start <= other[0] and other[1] <= self.end

    def adjacent(self, other: Tuple[int, int]) -> bool:
        return self.end == other[0] or other[1] == self.start

    def __repr__(self) -> str:
        return "ByteRange(%d, %d)" % (self.start, self.end)

    def __str__(self) -> str:
        return "[%d, %d)" % (self.start, self.end)


Range = ByteRange
Extent = ByteRange


def _mergeRanges(ranges: Iterable[Tuple[int, int]]) -> List[ByteRange]:
    """ Sort and merge overlapping/adjacent ranges. """
    result = []
    for lo, hi in sorted((r[0], r[1]) for r in ranges if r[1] > r[0]):
        if result and lo <= result[-1].end:
            if hi > result[-1].end:
                result[-1] = ByteRange(result[-1].start, hi)
        else:
            result.append(ByteRange(lo, hi))
    return result


def _subtractRanges(outer: Iterable[Tuple[int, int]],
                    holes: Iterable[Tuple[int, int]]) -> List[ByteRange]:
    """ Return the portions of `outer` not covered by `holes`. """
    mergedHoles = _mergeRanges(holes)
    result = []
    for lo, hi in _mergeRanges(outer):
        cursor = lo
        for hole in mergedHoles:
            if hole.end <= cursor:
                continue
            if hole.start >= hi:
                break
            if hole.start > cursor:
                result.append(ByteRange(cursor, min(hole.start, hi)))
            cursor = max(cursor, hole.end)
            if cursor >= hi:
                break
        if cursor < hi:
            result.append(ByteRange(cursor, hi))
    return result


# ==============================================================================
# Errors
# ==============================================================================

class IncompleteDataError(IOError):
    """ A requested byte range is not fully covered by available fragments. """


MissingDataError = IncompleteDataError
GapError = IncompleteDataError


class OverlapConflictError(IOError):
    """ Overlapping fragments disagree and no trust policy resolves the bytes. """


ConflictError = OverlapConflictError


class TruncatedElementError(IOError):
    """ A declared element end lies beyond a known final end of the document. """


class UnresolvedElementError(IOError):
    """ An element's extent cannot be proved from the currently available data. """


UnresolvedGroupError = UnresolvedElementError


# ==============================================================================
# Fragments
# ==============================================================================

@dataclass(frozen=True)
class Fragment:
    """ A read-only piece of an EBML document at its original offset.

        :param source: Path, open binary stream, or raw bytes.
        :param offset: The fragment's starting offset in the logical document.
        :param size: The fragment's size in bytes. If `None`, determined from
            the source (file size, stream length, or byte length).
        :param name: Optional display name. Defaults to the source path/name.
        :param priority: Larger values win when fragments overlap. Fragments
            with equal priority are resolved according to the fragment set's
            policy (newest wins by default).
        :param final: If `True`, this fragment is known to reach the true end
            of the logical document. This turns an element end beyond the
            fragment's end into a `TruncatedElementError` in strict mode.
        :param anchors: Offsets at which an independently proved element or
            structural unit starts (e.g. a self-contained segment whose own
            start/end are known). Anchors let the scanner resume after a hole
            without guessing from arbitrary bytes.
    """
    source: Any
    offset: int
    size: Optional[int] = None
    name: Optional[str] = None
    priority: int = 0
    final: bool = False
    anchors: Tuple[int, ...] = ()
    index: int = field(default=-1, compare=False, repr=False)

    def __post_init__(self):
        if self.offset < 0:
            raise ValueError("Fragment offset must be non-negative")
        size = self.size
        if size is None:
            size = self._sourceSize()
            object.__setattr__(self, 'size', size)
        if size < 0:
            raise ValueError("Fragment size must be non-negative")
        if self.name is None:
            name = getattr(self.source, 'name', None)
            if isinstance(self.source, (bytes, bytearray, memoryview)):
                name = None
            object.__setattr__(self, 'name', name or "<fragment-%d>" % self.offset)

    def _sourceSize(self) -> int:
        source = self.source
        if isinstance(source, (bytes, bytearray, memoryview)):
            return len(source)
        if isinstance(source, (str, Path)):
            return os.path.getsize(source)
        if hasattr(source, 'seek') and hasattr(source, 'tell'):
            pos = source.tell()
            try:
                source.seek(0, os.SEEK_END)
                return source.tell()
            finally:
                source.seek(pos)
        raise TypeError("Cannot determine fragment size from %r" % (source,))

    @property
    def start(self) -> int:
        return self.offset

    @property
    def end(self) -> int:
        return self.offset + (self.size or 0)

    @property
    def extent(self) -> ByteRange:
        return ByteRange(self.start, self.end)

    def open(self) -> BinaryIO:
        """ Open (or rewind) the fragment's source for reading. """
        source = self.source
        if isinstance(source, (bytes, bytearray, memoryview)):
            return BytesIO(bytes(source))
        if isinstance(source, (str, Path)):
            return open(source, 'rb')
        if hasattr(source, 'seek') and hasattr(source, 'read'):
            source.seek(0)
            return _NonClosingStream(source)
        raise TypeError("Fragment source is not readable: %r" % (source,))

    def read(self, start: int, end: int) -> bytes:
        """ Read ``[start, end)`` relative to the fragment's own origin. """
        if start < 0 or end < start or end > self.size:
            raise IncompleteDataError("Range %r is outside fragment %r" %
                                      ((start, end), self.name))
        fp = self.open()
        try:
            fp.seek(start)
            data = fp.read(end - start)
        finally:
            _closeIfOwned(fp)
        if len(data) != end - start:
            raise IncompleteDataError("Short read from fragment %r" % self.name)
        return data

    def identity(self) -> Tuple[Any, int, int]:
        source = self.source
        if isinstance(source, (str, Path)):
            source = os.path.abspath(os.fspath(source))
        elif isinstance(source, (bytes, bytearray, memoryview)):
            source = ("bytes", len(source))
        elif hasattr(source, 'name'):
            source = os.path.abspath(os.fspath(source.name))
        else:
            source = id(source)
        return (source, self.offset, self.size)


Volume = Fragment


class _NonClosingStream:
    """ Proxy that prevents closing a caller-owned stream. """
    def __init__(self, stream):
        self._stream = stream

    def read(self, *args):
        return self._stream.read(*args)

    def seek(self, *args):
        return self._stream.seek(*args)

    def tell(self):
        return self._stream.tell()

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _closeIfOwned(fp):
    if isinstance(fp, _NonClosingStream):
        return
    try:
        fp.close()
    except Exception:
        pass


@dataclass
class Conflict:
    """ An overlapping range supplied by two fragments.

        :param range: The overlapping byte range.
        :param first: The fragment that previously supplied the range.
        :param second: The newly added fragment.
        :param identical: Whether the overlapping bytes compare equal.
        :param chosen: The fragment whose bytes are used.
    """
    range: ByteRange
    first: Fragment
    second: Fragment
    identical: bool
    chosen: Fragment

    def __repr__(self) -> str:
        return ("<Conflict %s between %r and %r: %s, using %r>" %
                (self.range, self.first.name, self.second.name,
                 "identical" if self.identical else "differing",
                 self.chosen.name))


# ==============================================================================
# Sparse store and reader
# ==============================================================================

class FragmentSet:
    """ A collection of fragments forming a sparse read-only byte space.

        Fragment ranges may be adjacent, disjoint, or overlapping.  Reads use
        the most recently added fragment of the highest priority.  Overlaps are
        recorded as :class:`Conflict` objects; byte comparison is bounded so
        adding a huge overlapping fragment does not read it all at once.

        :param prefer: `'new'` (default) or `'old'`: tie-breaker for fragments
            of equal priority.
        :param compareChunkSize: Maximum number of bytes read per comparison
            step while cataloguing an overlap.
    """

    def __init__(self, fragments: Iterable[Fragment] = (),
                 prefer: str = 'new',
                 compareChunkSize: int = DEFAULT_CHUNK_SIZE,
                 maxOpenFiles: int = 8):
        if prefer not in ('new', 'old'):
            raise ValueError("prefer must be 'new' or 'old'")
        self.prefer = prefer
        self.compareChunkSize = max(1, int(compareChunkSize))
        self.maxOpenFiles = max(1, int(maxOpenFiles))
        self.fragments: List[Fragment] = []
        self.conflicts: List[Conflict] = []
        self.finalEnd: Optional[int] = None
        self.version = 0
        self._segments: List[Tuple[int, int, Fragment]] = []
        self._segStarts: List[int] = []
        self._extentsCache: Optional[List[ByteRange]] = None
        self._extentStarts: List[int] = []
        self._segPrefixMaxEnd: List[int] = []
        self._anchors: Dict[int, str] = {}
        self._handles: "OrderedDict[int, BinaryIO]" = OrderedDict()
        self._addLock = threading.RLock()

        for f in fragments:
            self.add(f)

    # --- assembly ---------------------------------------------------------

    def add(self, fragment: Fragment) -> Conflict:
        """ Add a fragment, cataloguing any overlaps it has with existing
            ranges.  Returns the most recent conflict, if any (None if the new
            fragment did not overlap anything).
        """
        if not isinstance(fragment, Fragment):
            fragment = Fragment(fragment[0], fragment[1],
                                fragment[2] if len(fragment) > 2 else None)
        with self._addLock:
            if fragment.index >= 0 and fragment.index != len(self.fragments):
                raise ValueError("Fragment has already been added")
            fragment = replace(fragment, index=len(self.fragments))
            addedConflicts = []
            for old in list(self.fragments):
                overlap = fragment.extent.intersection(old.extent)
                if overlap is None:
                    continue
                identical = self._compare(fragment, old, overlap)
                chosen = old
                if not identical:
                    if fragment.priority > old.priority:
                        chosen = fragment
                    elif fragment.priority == old.priority and self.prefer == 'new':
                        chosen = fragment
                conflict = Conflict(overlap, old, fragment, identical, chosen)
                addedConflicts.append(conflict)
                self.conflicts.append(conflict)

            self.fragments.append(fragment)
            self._segments.append((fragment.start, fragment.end, fragment))
            self._segments.sort(key=lambda t: (t[0], t[1], -t[2].priority, -t[2].index))
            self._segStarts = [s[0] for s in self._segments]
            prefix = 0
            self._segPrefixMaxEnd = []
            for s, e, _f in self._segments:
                prefix = max(prefix, e)
                self._segPrefixMaxEnd.append(prefix)
            self._extentsCache = None
            self.version += 1
            for anchor in fragment.anchors:
                if not fragment.offset <= anchor <= fragment.end:
                    raise ValueError("Anchor %d is outside fragment %r" % (anchor, fragment.name))
                self._anchors[anchor] = fragment.name
            if fragment.final:
                end = fragment.end
                if self.finalEnd is None or end > self.finalEnd:
                    self.finalEnd = end
            return addedConflicts[-1] if addedConflicts else None

    def extend(self, fragments: Iterable[Fragment]) -> List[Optional[Conflict]]:
        return [self.add(f) for f in fragments]

    def _compare(self, new: Fragment, old: Fragment, overlap: ByteRange) -> bool:
        """ Compare overlapping bytes in bounded chunks. """
        for rel in range(0, overlap.length, self.compareChunkSize):
            length = min(self.compareChunkSize, overlap.length - rel)
            a = new.read(overlap.start - new.start + rel,
                         overlap.start - new.start + rel + length)
            b = self._readFragment(old, overlap.start - old.start + rel,
                                   overlap.start - old.start + rel + length)
            if a != b:
                return False
        return True

    def _handle(self, fragment: Fragment) -> BinaryIO:
        """ Get a cached, rewound handle for a fragment. """
        handle = self._handles.get(fragment.index)
        if handle is not None:
            self._handles.move_to_end(fragment.index)
            handle.seek(0)
            return handle
        handle = fragment.open()
        self._handles[fragment.index] = handle
        while len(self._handles) > self.maxOpenFiles:
            _, old = self._handles.popitem(last=False)
            _closeIfOwned(old)
        return handle

    def _readFragment(self, fragment: Fragment, start: int, end: int) -> bytes:
        fp = self._handle(fragment)
        fp.seek(start)
        data = fp.read(end - start)
        if len(data) != end - start:
            raise IncompleteDataError("Short read from fragment %r" % fragment.name)
        return data

    def close(self):
        """ Close cached fragment handles. """
        for handle in self._handles.values():
            _closeIfOwned(handle)
        self._handles.clear()

    # --- coverage ---------------------------------------------------------

    def _extents(self) -> List[ByteRange]:
        if self._extentsCache is None:
            self._extentsCache = _mergeRanges((s, e) for s, e, _ in self._segments)
            self._extentStarts = [e.start for e in self._extentsCache]
        return self._extentsCache

    @property
    def extents(self) -> List[ByteRange]:
        """ Merged, contiguous coverage ranges. """
        return list(self._extents())

    @property
    def gaps(self) -> List[ByteRange]:
        """ Holes between the first and last covered byte. """
        extents = self._extents()
        if not extents:
            return []
        return _subtractRanges([(extents[0].start, extents[-1].end)], extents)

    @property
    def start(self) -> int:
        extents = self._extents()
        return extents[0].start if extents else 0

    @property
    def end(self) -> int:
        extents = self._extents()
        return extents[-1].end if extents else 0

    @property
    def size(self) -> int:
        return sum(e.length for e in self._extents())

    def contiguousEnd(self, offset: Optional[int] = None) -> int:
        """ End of the continuous covered run containing ``offset``.  Never
            skips a hole.  If `offset` precedes all coverage, returns `offset`
            (zero bytes are known beyond it).
        """
        extents = self._extents()
        if not extents:
            return 0
        if offset is None:
            offset = 0
        idx = bisect.bisect_right(self._extentStarts, offset) - 1
        if idx < 0:
            return offset
        return extents[idx].end

    @property
    def progress(self) -> int:
        """ The contiguous covered prefix of the document, measured from 0.
            It cannot jump over a hole into a later fragment.
        """
        return self.contiguousEnd(0)

    def isAnchored(self, offset: int) -> bool:
        """ Is `offset` an independently proved structural start? """
        return offset in self._anchors

    @property
    def anchors(self) -> List[int]:
        """ Independently proved start offsets supplied by fragments. """
        return sorted(self._anchors)

    def coverage(self, start: int = 0, end: Optional[int] = None) -> List[ByteRange]:
        """ Covered ranges within ``[start, end)``. """
        if end is None:
            end = self.end
        if end <= start:
            return []
        extents = self._extents()
        if not extents:
            return []
        # Locate the first extent that could intersect the requested range.
        idx = max(0, bisect.bisect_right(self._extentStarts, start) - 1)
        result = []
        for e in extents[idx:]:
            if e.start >= end:
                break
            lo, hi = max(start, e.start), min(end, e.end)
            if lo < hi:
                result.append(ByteRange(lo, hi))
        return result

    def isCovered(self, start: int, end: Optional[int] = None) -> bool:
        if end is None:
            end = start + 1
        if end <= start:
            return True
        extents = self._extents()
        idx = bisect.bisect_right(self._extentStarts, start) - 1
        return 0 <= idx < len(extents) and extents[idx].start <= start \
            and end <= extents[idx].end

    def coveredLength(self, start: int, end: int) -> int:
        """ Number of covered bytes in ``[start, end)``. """
        return sum(r.length for r in self.coverage(start, end))

    def resolve(self, offset: int) -> Fragment:
        """ Find the fragment supplying the byte at ``offset``. """
        if offset < self.start or offset >= self.end:
            raise IncompleteDataError("Offset %d is not covered" % offset)
        idx = bisect.bisect_right(self._segStarts, offset) - 1
        candidates = []
        i = idx
        while i >= 0 and self._segPrefixMaxEnd[i] > offset:
            s, e, f = self._segments[i]
            if s <= offset < e:
                candidates.append(f)
            i -= 1
        if not candidates:
            raise IncompleteDataError("Offset %d is in a gap" % offset)
        if self.prefer == 'new':
            # Highest priority; newest wins among equal priorities.
            return max(candidates, key=lambda f: (f.priority, f.index))
        # Highest priority; oldest wins among equal priorities. Use the
        # negative index so `max` still selects the highest priority.
        return max(candidates, key=lambda f: (f.priority, -f.index))

    # --- reading ----------------------------------------------------------

    def readExact(self, start: int, end: int) -> bytes:
        """ Read a fully covered range; raise `IncompleteDataError` otherwise. """
        if end <= start:
            return b''
        pieces = self.coverage(start, end)
        covered = sum(p.length for p in pieces)
        if covered != end - start:
            raise IncompleteDataError("Range (%d, %d) is not fully covered" % (start, end))
        result = bytearray()
        for piece in pieces:
            result.extend(self._readPiece(piece.start, piece.end))
        return bytes(result)

    def _rank(self, fragment: Fragment) -> Tuple[int, int]:
        index = fragment.index if self.prefer == 'new' else -fragment.index
        return (fragment.priority, index)

    def _nextSwitch(self, cursor: int, chosen: Fragment, limit: int) -> int:
        """ The next offset where a better-ranked fragment takes over. """
        chosenRank = self._rank(chosen)
        boundary = limit
        idx = bisect.bisect_right(self._segStarts, cursor) - 1
        i = max(0, idx)
        while i < len(self._segments) and self._segments[i][0] < limit:
            s, e, f = self._segments[i]
            if f is not chosen and e > cursor:
                start = max(s, cursor)
                if start < boundary and self._rank(f) > chosenRank:
                    boundary = start
            i += 1
        return boundary

    def _readPiece(self, start: int, end: int) -> bytes:
        """ Read a contiguous piece, switching fragments at the exact offset
            where a higher-priority/newer fragment takes over.
        """
        out = bytearray()
        cursor = start
        while cursor < end:
            fragment = self.resolve(cursor)
            stop = min(end, fragment.end, self._nextSwitch(cursor, fragment, end))
            if stop <= cursor:
                stop = min(end, fragment.end)
            out.extend(self._readFragment(fragment, cursor - fragment.start,
                                          stop - fragment.start))
            cursor = stop
        return bytes(out)

    def read(self, start: int, end: Optional[int] = None) -> bytes:
        """ Read as much of ``[start, end)`` as is contiguous from `start`.
            Returns less than requested at a hole; does not skip holes.
        """
        if end is None:
            end = self.end
        if start >= self.end:
            return b''
        limit = min(end, self.contiguousEnd(start))
        if limit <= start:
            return b''
        return self.readExact(start, limit)

    def payload(self, start: int, end: int) -> bytes:
        """ Alias for `readExact`, for explicit payload reads. """
        return self.readExact(start, end)

    # --- delivery ledger --------------------------------------------------

    def missing(self, start: int, end: int) -> List[ByteRange]:
        """ The still-uncovered parts of ``[start, end)``. """
        return _subtractRanges([(start, end)], self.extents)

    def __len__(self) -> int:
        return len(self.fragments)

    def __iter__(self) -> Iterator[Fragment]:
        return iter(self.fragments)

    def __repr__(self) -> str:
        return "<FragmentSet %d fragments, %d bytes, progress %d>" % \
            (len(self.fragments), self.size, self.progress)


FragmentStore = FragmentSet
VolumeSet = FragmentSet
SparseFile = FragmentSet


class SparseReader(IOBase):
    """ A bounded, read-only, file-like view over a :class:`FragmentSet`.

        The reader keeps at most ``cacheSize`` bytes of recently read chunks.
        It never concatenates fragments.  `read()` returns only contiguous
        available bytes and stops at a hole; `readExact()` raises instead.
    """

    def __init__(self, fragments: FragmentSet,
                 cacheSize: int = DEFAULT_CACHE_SIZE,
                 chunkSize: int = DEFAULT_CHUNK_SIZE):
        super().__init__()
        if isinstance(fragments, FragmentSet):
            self.fragments = fragments
        else:
            self.fragments = FragmentSet(fragments)
        self.cacheSize = max(0, int(cacheSize))
        self.chunkSize = max(1, int(chunkSize))
        self._cache: "OrderedDict[Tuple[int, int], bytes]" = OrderedDict()
        self._cacheBytes = 0
        self._pos = self.fragments.start
        self._lock = threading.RLock()

    @property
    def name(self) -> str:
        return "<sparse:%d fragments>" % len(self.fragments)

    @property
    def closed(self) -> bool:
        return False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            pos = offset
        elif whence == 1:
            pos = self._pos + offset
        elif whence == 2:
            pos = self.fragments.end + offset
        else:
            raise ValueError("Invalid whence: %r" % whence)
        if pos < 0:
            raise ValueError("Negative seek position: %d" % pos)
        self._pos = pos
        return pos

    def _cached(self, start: int, end: int) -> Optional[bytes]:
        key = self._cache.get((start, end))
        if key is not None:
            self._cache.move_to_end((start, end))
        return key

    def _remember(self, start: int, end: int, data: bytes):
        if self.cacheSize <= 0:
            return
        key = (start, end)
        if key in self._cache:
            self._cache.move_to_end(key)
            return
        self._cache[key] = data
        self._cacheBytes += len(data)
        while self._cacheBytes > self.cacheSize and self._cache:
            _, old = self._cache.popitem(last=False)
            self._cacheBytes -= len(old)

    def readExact(self, start: int, end: int) -> bytes:
        data = self._cached(start, end)
        if data is not None:
            return data
        data = self.fragments.readExact(start, end)
        self._remember(start, end, data)
        return data

    def read(self, size: Optional[int] = -1) -> bytes:
        with self._lock:
            start = self._pos
            if size is None or size < 0:
                end = self.fragments.contiguousEnd(start)
            else:
                end = start + size
            data = self.fragments.read(start, end)
            self._pos += len(data)
            return data

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def clearCache(self):
        self._cache.clear()
        self._cacheBytes = 0

    def __repr__(self) -> str:
        return "<SparseReader pos=%d cache=%d/%d>" % \
            (self._pos, self._cacheBytes, self.cacheSize)


FragmentedReader = SparseReader
FragmentReader = SparseReader


# ==============================================================================
# Scanning
# ==============================================================================

class _Pending(Exception):
    """ Internal marker: the extent cannot be established yet. """


@dataclass
class ElementRecord:
    """ A successfully located EBML element and its provenance.

        :param id: The EBML element ID.
        :param name: The schema name, or ``UnknownElement``.
        :param offset: The element's starting offset.
        :param end: The element's resolved end offset (None if unresolved).
        :param payloadOffset: The payload's starting offset.
        :param size: The element's declared payload size (None if unknown).
        :param level: Nesting depth, starting at 0 for root elements.
        :param parent: The parent record, if any.
        :param globalElement: Whether this ID is a schema global.
        :param complete: Whether header and full extent are covered.
        :param unresolved: True if the extent could not be proved.
        :param truncated: True if a final-end truncation was detected.
        :param error: Optional error explaining an unresolved/truncated state.
    """
    id: int
    name: str
    offset: int
    end: Optional[int]
    payloadOffset: int
    size: Optional[int]
    sizeLength: int
    idLength: int
    level: int = 0
    parent: Optional["ElementRecord"] = None
    globalElement: bool = False
    complete: bool = False
    unresolved: bool = False
    truncated: bool = False
    error: Optional[str] = None

    @property
    def extent(self) -> Optional[ByteRange]:
        if self.end is None:
            return None
        return ByteRange(self.offset, self.end)

    @property
    def delivered(self) -> bool:
        return self.complete and not self.unresolved and not self.truncated

    @property
    def key(self) -> Tuple[int, int]:
        return (self.offset, self.end if self.end is not None else -1)

    def __repr__(self) -> str:
        return ("<ElementRecord %s 0x%X at %d..%s%s>" %
                (self.name, self.id, self.offset,
                 "?" if self.end is None else self.end,
                 " delivered" if self.delivered else ""))


@dataclass(frozen=True)
class Delivery:
    """ A confirmed delivery of an element extent. """
    offset: int
    end: int
    id: int
    name: str

    @property
    def extent(self) -> ByteRange:
        return ByteRange(self.offset, self.end)

    @property
    def key(self) -> Tuple[int, int]:
        return (self.offset, self.end)


class DeliveryLedger:
    """ Track delivered top-level extents.

        Exact ``(offset, end)`` keys decide whether a delivery is new. Merged
        byte runs provide fast range lookups for skipping bodies on a resumed
        scan. The number of keys is the number of top-level units, not the
        number of nested elements.
    """

    def __init__(self, deliveries: Iterable[Delivery] = ()):
        self._ranges: List[ByteRange] = []
        self._starts: List[int] = []
        self._keys = set()
        self._deliveryObjects: List[Delivery] = []
        for d in deliveries:
            self.add(d)

    def add(self, delivery: Delivery) -> bool:
        """ Add a delivery. Returns False if this exact extent was recorded. """
        if delivery.key in self._keys:
            return False
        self._keys.add(delivery.key)
        self._deliveryObjects.append(delivery)
        self._ranges = _mergeRanges(list(self._ranges) + [delivery.extent])
        self._starts = [r.start for r in self._ranges]
        return True

    def __contains__(self, item: Union[Delivery, Tuple[int, int]]) -> bool:
        if isinstance(item, Delivery):
            return item.key in self._keys
        return tuple(item) in self._keys

    def containsRange(self, start: int, end: int) -> bool:
        """ Is this range wholly inside already-confirmed coverage? """
        idx = bisect.bisect_right(self._starts, start) - 1
        return 0 <= idx < len(self._ranges) and \
            self._ranges[idx].start <= start and end <= self._ranges[idx].end

    @property
    def extents(self) -> List[ByteRange]:
        return list(self._ranges)

    def __len__(self) -> int:
        return len(self._keys)

    def __repr__(self) -> str:
        return "<DeliveryLedger %d deliveries in %d runs>" % \
            (len(self._keys), len(self._ranges))


@dataclass
class ScanState:
    """ Persistent scanner state: confirmed ranges, unresolved boundaries,
        and deliveries.  No payload bytes are stored.

        :param version: State format version.
        :param fragmentIdentities: Identities of fragments observed.
        :param confirmed: Ranges whose internal contents were fully verified.
        :param pendingBoundaries: Element starts whose extent was unresolved.
        :param deliveries: Confirmed element extents.
        :param progress: Last contiguous progress watermark.
        :param finalEnd: Known final document end, if established.
    """
    version: int = 1
    fragmentIdentities: List[Tuple[Any, int, int]] = field(default_factory=list)
    confirmed: List[ByteRange] = field(default_factory=list)
    pendingBoundaries: List[int] = field(default_factory=list)
    deliveries: List[Delivery] = field(default_factory=list)
    progress: int = 0
    finalEnd: Optional[int] = None

    def save(self, path: Union[str, Path]):
        data = {
            'version': self.version,
            'fragments': [list(f) for f in self.fragmentIdentities],
            'confirmed': [[r.start, r.end] for r in self.confirmed],
            'pendingBoundaries': list(self.pendingBoundaries),
            'deliveries': [[d.offset, d.end, d.id, d.name] for d in self.deliveries],
            'progress': self.progress,
            'finalEnd': self.finalEnd,
        }
        with open(path, 'w', encoding='utf-8') as fp:
            json.dump(data, fp, separators=(',', ':'))

    @classmethod
    def load(cls, path: Union[str, Path]) -> "ScanState":
        with open(path, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
        return cls(
            version=data.get('version', 1),
            fragmentIdentities=[tuple(f) for f in data.get('fragments', [])],
            confirmed=[ByteRange(*r) for r in data.get('confirmed', [])],
            pendingBoundaries=list(data.get('pendingBoundaries', [])),
            deliveries=[Delivery(*d) for d in data.get('deliveries', [])],
            progress=int(data.get('progress', 0)),
            finalEnd=data.get('finalEnd'),
        )


class FragmentedDocument:
    """ Crawl an EBML document over a sparse :class:`FragmentSet`.

        :param schema: The `ebmlite.core.Schema` used to interpret IDs.
        :param fragments: A `FragmentSet`, or an iterable of `Fragment`.
        :param strict: If `True`, a declared end beyond a known final end is
            raised as `TruncatedElementError`; otherwise it is marked truncated
            on the record.
        :param state: Optional prior `ScanState`. Confirmed ranges are skipped
            and prior deliveries are not yielded again.
        :param maxDepth: Optional recursion limit.
    """

    def __init__(self, schema, fragments: Union[FragmentSet, Iterable[Fragment]] = (),
                 strict: bool = False, state: Optional[ScanState] = None,
                 maxDepth: Optional[int] = None):
        self.schema = schema
        if isinstance(fragments, FragmentSet):
            self.fragments = fragments
        else:
            self.fragments = FragmentSet(fragments)
        self.strict = strict
        self.maxDepth = maxDepth
        self.reader = SparseReader(self.fragments)
        self.ledger = DeliveryLedger(state.deliveries if state else ())
        self.state = state or ScanState()
        self._pending = set(self.state.pendingBoundaries)
        self._resolved: Dict[int, Optional[int]] = {}
        self._lock = threading.RLock()
        # Sequential header window: consecutive headers normally hit one chunk.
        self._windowStart = -1
        self._windowEnd = -1
        self._windowData = b''
        self._windowChunk = DEFAULT_CHUNK_SIZE
        self._headerCacheSize = 4096
        self._headerCache: "OrderedDict[int, Optional[Dict[str, Any]]]" = OrderedDict()

    # --- schema helpers ---------------------------------------------------

    def _elementClass(self, eid: int):
        return self.schema.elements.get(eid)

    def _isGlobal(self, eid: int) -> bool:
        return eid in getattr(self.schema, 'globals', {})

    def _childIds(self, parentId: Optional[int]) -> set:
        if parentId is None:
            return set(getattr(self.schema, 'children', set()))
        cls = self._elementClass(parentId)
        if cls is None:
            return set()
        return set(getattr(cls, 'children', set()) or ())

    def _isValidChild(self, parentId: Optional[int], eid: int) -> bool:
        # Globals may appear at any level, including the document root.
        # Therefore a global inside an unknown-length master belongs to that
        # master and cannot prove its end.
        if self._isGlobal(eid):
            return True
        if parentId is None:
            return eid in self._childIds(None)
        return eid in self._childIds(parentId)

    def _isMaster(self, eid: int) -> bool:
        from .core import MasterElement
        cls = self._elementClass(eid)
        return cls is not None and issubclass(cls, MasterElement)

    # --- header/decoding helpers -----------------------------------------

    def _window(self, offset: int, length: int) -> Optional[bytes]:
        """ Get up to `length` bytes at `offset` from a sequential window. """
        if self._windowStart <= offset and offset + length <= self._windowEnd:
            return self._windowData[offset - self._windowStart:
                                    offset - self._windowStart + length]
        chunk = max(length, self._windowChunk)
        data = self.fragments.read(offset, offset + chunk)
        if not data:
            return None
        self._windowStart, self._windowEnd, self._windowData = offset, offset + len(data), data
        if len(data) >= length:
            return data[:length]
        # The window may be shorter than requested at the end of coverage or
        # just before a hole. That is not an error here; callers decide.
        return data

    def _parseHeader(self, offset: int) -> Optional[Dict[str, Any]]:
        """ Parse an element header at `offset`.  Returns None if the ID or
            size descriptor is not yet fully covered (not an error).
        """
        cached = self._headerCache.get(offset, _MISSING)
        if cached is not _MISSING:
            self._headerCache.move_to_end(offset)
            return cached

        # One small read covers the largest possible ID (4) plus size (8).
        window = self._window(offset, 12)
        if window is None:
            window = self._window(offset, 1)
        if not window:
            self._cacheHeader(offset, None)
            return None

        first = window[0]
        try:
            idLength, _ = decodeIDLength(first)
        except IOError:
            raise TruncatedElementError("Invalid EBML ID at offset %d" % offset)
        if idLength > 4:
            raise TruncatedElementError("EBML ID too long at offset %d" % offset)
        if len(window) < idLength or not self.fragments.isCovered(offset, offset + idLength):
            self._cacheHeader(offset, None)
            return None
        eid = 0
        for b in window[:idLength]:
            eid = (eid << 8) | b

        sizeAt = offset + idLength
        if len(window) <= idLength:
            self._cacheHeader(offset, None)
            return None
        sizeFirst = window[idLength]
        try:
            sizeLength, _ = decodeIntLength(sizeFirst)
        except IOError:
            self._cacheHeader(offset, None)
            return None
        if sizeLength > 8:
            self._cacheHeader(offset, None)
            return None
        if not self.fragments.isCovered(sizeAt, sizeAt + sizeLength):
            self._cacheHeader(offset, None)
            return None
        sizeData = window[idLength:idLength + sizeLength]
        if len(sizeData) != sizeLength:
            sizeData = self.fragments.readExact(sizeAt, sizeAt + sizeLength)
        sizeValue = 0
        for i, b in enumerate(sizeData):
            if i == 0:
                sizeValue = b & ((1 << (8 - sizeLength)) - 1)
            else:
                sizeValue = (sizeValue << 8) | b
        unknown = sizeValue == (1 << (7 * sizeLength)) - 1
        size = None if unknown else sizeValue

        payloadOffset = offset + idLength + sizeLength
        header = {
            'offset': offset,
            'id': eid,
            'idLength': idLength,
            'size': size,
            'sizeLength': sizeLength,
            'payloadOffset': payloadOffset,
        }
        self._cacheHeader(offset, header)
        return header

    def _cacheHeader(self, offset: int, header: Optional[Dict[str, Any]]):
        self._headerCache[offset] = header
        self._headerCache.move_to_end(offset)
        while len(self._headerCache) > self._headerCacheSize:
            self._headerCache.popitem(last=False)

    def _endForHeader(self, header: Dict[str, Any]) -> Optional[int]:
        if header['size'] is None:
            return None
        return header['payloadOffset'] + header['size']

    def _parentEnd(self, parent: Optional[ElementRecord],
                   scanEnd: Optional[int]) -> Optional[int]:
        """ A caught parent's end, or the document's known final end. The
            current scan boundary is *not* proof of an enclosing end.
        """
        if parent is not None:
            return parent.end
        return self.fragments.finalEnd

    # --- master-end resolution -------------------------------------------

    def _resolveUnknownEnd(self, start: int, parentId: Optional[int],
                           parentEnd: Optional[int], level: int) -> Optional[int]:
        """ Find the true end of an unknown-length master without treating a
            hole or a fragment edge as its end.

            ``parentEnd`` must be a *proven* enclosing end (a finite parent
            element's end, or the document's known final end), never the end
            of currently available data.  The group ends at the first child
            header whose ID is not a valid child (globals are always valid), or
            at the proven parent end.  If the next header is unavailable, or
            any child extent cannot be resolved, the end is unknown.
        """
        if start in self._resolved:
            return self._resolved[start]

        header = self._parseHeader(start)
        if header is None:
            self._resolved[start] = None
            return None
        pos = header['payloadOffset']
        limit = parentEnd

        while limit is None or pos < limit:
            header = self._parseHeader(pos)
            if header is None:
                self._resolved[start] = None
                return None
            eid = header['id']

            if not self._isValidChild(parentId, eid):
                # A real sibling/anchor boundary: proof of the end.
                self._resolved[start] = pos
                return pos

            end = self._elementEnd(header, parentId, limit, level + 1)
            if end is None or end <= pos:
                self._resolved[start] = None
                return None
            pos = end
            if limit is not None and pos > limit:
                self._resolved[start] = None
                return None

        if limit is not None and pos == limit:
            self._resolved[start] = pos
            return pos

        self._resolved[start] = None
        return None

    def _elementEnd(self, header: Dict[str, Any], parentId: Optional[int],
                    parentEnd: Optional[int], level: int) -> Optional[int]:
        """ Return a provable element end, or None if it cannot be proved.
        """
        if header['size'] is not None:
            end = self._endForHeader(header)
            if parentEnd is not None and end > parentEnd:
                return None
            if self.fragments.finalEnd is not None and end > self.fragments.finalEnd:
                return None
            return end

        if not self._isMaster(header['id']):
            return None

        return self._resolveUnknownEnd(header['offset'], header['id'],
                                       parentEnd, level)

    # --- scanning ---------------------------------------------------------

    def scan(self, start: Optional[int] = None, end: Optional[int] = None,
             levels: Optional[int] = None) -> Iterator[ElementRecord]:
        """ Yield records in depth-first order.

            :param start: Starting offset. Defaults to the contiguous proven
                prefix; scanning resumes at an anchor, not at arbitrary bytes
                after a hole.
            :param end: Optional upper bound (exclusive).
            :param levels: Optional recursion depth limit.
        """
        if start is None:
            if self.fragments.isCovered(0):
                start = 0
            else:
                anchors = self.fragments.anchors
                start = anchors[0] if anchors else self.fragments.start
        if end is None:
            end = self.fragments.end
        maxDepth = self.maxDepth if levels is None else levels
        yield from self._scanRange(start, end, None, None, 0, maxDepth)

    def _scanRange(self, start: int, end: int,
                   parent: Optional[ElementRecord], parentId: Optional[int],
                   level: int, maxDepth: Optional[int]) -> Iterator[ElementRecord]:
        if maxDepth is not None and level > maxDepth:
            return
        pos = start
        if parent is not None and parent.end is not None:
            end = min(end, parent.end)
        while pos < end:
            header = self._parseHeader(pos)
            if header is None:
                # A hole, a cut-off header, or the current edge of available
                # data. Resume at the next independently proved anchor, never
                # at an arbitrary byte after the hole.
                anchor = self._nextAnchor(pos, end)
                if anchor is None:
                    break
                pos = anchor
                continue

            eid = header['id']
            if parentId is not None and not self._isValidChild(parentId, eid):
                # The parent's finite extent should have stopped here.
                break

            eclass = self._elementClass(eid)
            name = eclass.name if eclass is not None else "UnknownElement"
            globalElement = self._isGlobal(eid)
            declaredEnd = self._endForHeader(header)
            record = ElementRecord(
                id=eid, name=name, offset=pos, end=declaredEnd,
                payloadOffset=header['payloadOffset'], size=header['size'],
                sizeLength=header['sizeLength'], idLength=header['idLength'],
                level=level, parent=parent, globalElement=globalElement)

            if header['size'] is None:
                if self._isMaster(eid):
                    # Use the proven parent end, never the current scan edge.
                    actualEnd = self._resolveUnknownEnd(pos, eid,
                                                        self._parentEnd(parent, end),
                                                        level)
                else:
                    actualEnd = None
            else:
                actualEnd = declaredEnd
            record.end = actualEnd

            if actualEnd is None:
                record.unresolved = True
                record.error = "end not provable from current fragments"
            elif self.fragments.finalEnd is not None and actualEnd > self.fragments.finalEnd:
                record.truncated = True
                record.error = "declared end %d beyond final document end %d" % \
                    (actualEnd, self.fragments.finalEnd)
                if self.strict:
                    raise TruncatedElementError(record.error)
            else:
                record.complete = self.fragments.isCovered(pos, actualEnd)

            yield record

            if level == 0 and record.delivered and self.ledger.containsRange(pos, actualEnd):
                # Already confirmed: skip body and nested records (resumable
                # behavior), but keep the top-level identity for boundaries.
                pos = actualEnd
                continue

            if actualEnd is None:
                self._pending.add(record.offset)
                if self._isMaster(eid):
                    # Emit intact leading children: they have independent
                    # start/end proofs inside the still-open group. Stop at
                    # the first child whose end cannot be proved.
                    yield from self._scanRange(header['payloadOffset'],
                                               min(end, self.fragments.end),
                                               record, eid, level + 1, maxDepth)
                # An independently proved later anchor (e.g. another complete
                # segment) can still be scanned without advancing through the
                # unproven range.
                anchor = self._nextAnchor(pos, end)
                if anchor is None:
                    return
                pos = anchor
                continue

            self._pending.discard(record.offset)

            if actualEnd <= pos:
                # Zero-length element; its header still advances us.
                pos = max(header['payloadOffset'], pos + 1)
                continue

            if level == 0 and self.ledger.containsRange(pos, actualEnd):
                # A resumed scan: the extent was already confirmed complete.
                # Skip its body; boundaries were re-parsed above, so ownership
                # and delivery identity stay correct.
                pos = actualEnd
                continue

            if self._isMaster(eid) and actualEnd > header['payloadOffset']:
                yield from self._scanRange(header['payloadOffset'], actualEnd,
                                           record, eid, level + 1, maxDepth)

            pos = actualEnd

    def _nextAnchor(self, pos: int, end: int) -> Optional[int]:
        """ The next independently proved start offset after `pos`. """
        anchors = self.fragments.anchors
        idx = bisect.bisect_right(anchors, pos)
        if idx >= len(anchors):
            return None
        anchor = anchors[idx]
        return anchor if anchor < end else None

    # --- delivery ---------------------------------------------------------

    def deliveries(self, start: Optional[int] = None,
                   end: Optional[int] = None) -> Iterator[Delivery]:
        """ Yield complete, non-duplicate top-level deliveries in scan order.

            Children are not delivery units: a top-level record covers its
            whole subtree, and its extent is what the ledger records.
        """
        for record in self.scan(start, end):
            if record.level != 0 or not record.delivered:
                continue
            delivery = Delivery(record.offset, record.end, record.id, record.name)
            if self.ledger.add(delivery):
                yield delivery
        self.stateObject()

    @property
    def progress(self) -> int:
        """ The contiguous progress watermark, never skipping a hole. """
        return self.fragments.progress

    @property
    def gaps(self) -> List[ByteRange]:
        return self.fragments.gaps

    @property
    def pendingBoundaries(self) -> List[int]:
        return sorted(self._pending)

    def stateObject(self) -> ScanState:
        self.state.progress = self.progress
        self.state.finalEnd = self.fragments.finalEnd
        self.state.pendingBoundaries = sorted(self._pending)
        self.state.confirmed = self.ledger.extents
        self.state.deliveries = list(self._deliveryRecords())
        self.state.fragmentIdentities = [f.identity() for f in self.fragments]
        return self.state

    def _deliveryRecords(self):
        for d in self.ledger._deliveryObjects:
            yield d

    def saveState(self, path: Union[str, Path]):
        self.stateObject().save(path)

    def __iter__(self) -> Iterator[ElementRecord]:
        return self.scan()

    def __len__(self) -> int:
        return sum(1 for _ in self.scan(levels=0))

    def __enter__(self):
        return self

    def __exit__(self, excType, excValue, traceback):
        self.close()

    def close(self):
        self.fragments.close()
        self.reader.clearCache()


FragmentScanner = FragmentedDocument
FragmentDocument = FragmentedDocument
FragmentedEBML = FragmentedDocument


def scanFragments(schema, fragments, start: Optional[int] = None,
                  end: Optional[int] = None, strict: bool = False,
                  state: Optional[ScanState] = None) -> Iterator[ElementRecord]:
    """ Convenience wrapper around :class:`FragmentedDocument.scan`. """
    doc = FragmentedDocument(schema, fragments, strict=strict, state=state)
    return doc.scan(start, end)


def openFragments(fragments, schema, **kwargs) -> FragmentedDocument:
    """ Open a fragmented EBML document. """
    return FragmentedDocument(schema, fragments, **kwargs)


def readFragments(fragments, schema, **kwargs) -> FragmentedDocument:
    """ Open a fragmented EBML document. Alias for `openFragments`. """
    return FragmentedDocument(schema, fragments, **kwargs)


def loadFragments(schema, *fragments, **kwargs) -> FragmentedDocument:
    """ Open an EBML document from positional fragments or paths.

        Example: ``loadFragments(schema, 'part-a.bin', 'part-b.bin')``. Each
        item is passed through `Fragment`; to set an offset, pass a `Fragment`.
    """
    return FragmentedDocument(schema, [f if isinstance(f, Fragment) else Fragment(f, 0)
                                       for f in fragments], **kwargs)
