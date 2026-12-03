'''
Multi-slice HdrHistogram log archive support.

A night shift may splice several instruments' HdrHistogram log slices into one
byte archive (or keep them as a directory of ``*.log`` files).  Every slice is
still a standalone log that ``hdrh.log.HistogramLogReader`` can read from its
head.  This module adds the archive-level layer that the task requires:

* a catalog (directory) with one prescan pass per slice recording the slice's
  real identity, its first explicit ``StartTime`` anchor and its true
  absolute/relative time ranges;
* sparse checkpoints at line boundaries (including a boundary placed exactly on
  a ``#[BaseTime:]`` rewrite line) holding the parser state and the segment
  ranges, so point queries seek to a touching checkpoint segment instead of
  rebuilding a per-line index or re-reading a slice from its head;
* absolute or slice-relative start-point windows (the relative anchor is the
  slice's *first explicit StartTime*, fixed for the whole slice; an internal
  BaseTime reset changes the actually applied base and is reported per hit);
* provenance on every hit: original slice identity, original 1-based line
  number, byte offset, the base actually used and where it came from;
* signed, versioned catalog corrections for directory default bases that apply
  only to slices without a genuinely explicit in-file BaseTime; old signed
  catalog versions remain reachable through their original receipts;
* receipts bound to the actual slice content identity and original line
  position, with a checkpoint/routing cache keyed by slice identity, position
  and catalog policy version so a correction can never reuse an old base.

The line grammar and timestamp transition rules are the ones from
``hdrh.log`` (the real reading port): the compiled regexes are imported and
the BaseTime/StartTime/deduction state machine is reproduced line-for-line;
the acceptance suite cross-checks every result against a head-to-tail
``HistogramLogReader`` sequential truth read.
'''
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Dict, Iterable, List, Optional, Sequence, Tuple

from hdrh.histogram import HdrHistogram
from hdrh.log import (
    re_base_time,
    re_histogram_interval,
    re_start_time,
)

#: One year in seconds, used by the real reader's "are these raw timestamps
#: already relative?" deduction rule.
YEAR_SECONDS = 365 * 24 * 3600.0

#: Default number of interval lines between sparse stride checkpoints.
DEFAULT_CHECKPOINT_STRIDE = 256

#: Sentinel for "key absent from a version overlay map".
_UNSET = object()


# ---------------------------------------------------------------------------
# Time windows
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimeWindow:
    '''A start-point query window in seconds, inclusive on both ends.

    This matches ``HistogramLogReader`` range behaviour: a record whose start
    coordinate is below ``start_sec`` is skipped, one above ``end_sec`` ends
    the ordered scan.  Record *intervals* themselves are reported as half-open
    ``[start, end)`` windows.
    '''

    start_sec: float
    end_sec: float

    def __post_init__(self) -> None:
        if self.start_sec > self.end_sec:
            raise ValueError("TimeWindow start must be <= end")

    def contains(self, coordinate_sec: float) -> bool:
        return self.start_sec <= coordinate_sec <= self.end_sec

    @classmethod
    def from_args(cls, start_sec: float, end_sec: float) -> "TimeWindow":
        if isinstance(start_sec, TimeWindow):
            return start_sec
        return cls(float(start_sec), float(end_sec))


# ---------------------------------------------------------------------------
# Identity, parser state, checkpoints and catalog entries
# ---------------------------------------------------------------------------

@dataclass
class SliceIdentity:
    '''Stable identity of an original log slice.

    ``sha256`` is the content hash of the slice bytes as prescanned; the
    optional ``path`` / ``archive_path`` + ``byte_offset`` / ``byte_length``
    locate the bytes in a standalone file or inside one concatenated byte
    archive.
    '''

    slice_id: str
    size: int = 0
    sha256: str = ""
    path: Optional[str] = None
    archive_path: Optional[str] = None
    byte_offset: int = 0
    byte_length: Optional[int] = None
    mtime_ns: Optional[int] = None

    def binding(self) -> str:
        return "%s|%s|%d" % (self.slice_id, self.sha256, self.size)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SliceIdentity":
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


@dataclass
class ParseState:
    '''Snapshot of the ``HistogramLogReader`` timestamp state.

    The first four fields are exactly the reader attributes; ``explicit_base``
    additionally remembers the latest value declared by an in-file
    ``#[BaseTime:]`` line so callers can label the base source even when a
    checkpoint resumes mid-slice.
    '''

    start_time_sec: float = 0.0
    observed_start_time: bool = False
    base_time_sec: float = 0.0
    observed_base_time: bool = False
    explicit_base: Optional[float] = None

    def clone(self) -> "ParseState":
        return ParseState(self.start_time_sec,
                          self.observed_start_time,
                          self.base_time_sec,
                          self.observed_base_time,
                          self.explicit_base)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ParseState":
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


@dataclass
class HeaderEvent:
    '''A declared ``#[StartTime:]`` / ``#[BaseTime:]`` line in a slice.'''

    line_number: int
    byte_offset: int
    kind: str  # "StartTime" or "BaseTime"
    value_sec: float

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HeaderEvent":
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})


@dataclass
class Checkpoint:
    '''A sparse resume boundary inside one slice.

    The checkpoint resumes at ``line_number`` / ``byte_offset`` (the exact
    line boundary, which may itself be a BaseTime rewrite line).  ``state`` is
    the parser state *before* processing that resume line.  The checkpoint
    owns the segment of lines ``[line_number, end_line_number)`` and records
    that segment's native (real-port) start-coordinate ranges in absolute
    seconds and in slice-relative seconds (relative to the slice's first
    explicit StartTime).
    '''

    line_number: int
    byte_offset: int
    state: ParseState
    end_line_number: int = 0
    interval_count: int = 0
    raw_start_min: Optional[float] = None
    raw_start_max: Optional[float] = None
    abs_start_min: Optional[float] = None
    abs_start_max: Optional[float] = None
    rel_start_min: Optional[float] = None
    rel_start_max: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "line_number": self.line_number,
            "byte_offset": self.byte_offset,
            "state": self.state.to_dict(),
            "end_line_number": self.end_line_number,
            "interval_count": self.interval_count,
            "raw_start_min": self.raw_start_min,
            "raw_start_max": self.raw_start_max,
            "abs_start_min": self.abs_start_min,
            "abs_start_max": self.abs_start_max,
            "rel_start_min": self.rel_start_min,
            "rel_start_max": self.rel_start_max,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Checkpoint":
        return cls(
            line_number=int(data["line_number"]),
            byte_offset=int(data["byte_offset"]),
            state=ParseState.from_dict(data["state"]),
            end_line_number=int(data.get("end_line_number", 0)),
            interval_count=int(data.get("interval_count", 0)),
            raw_start_min=data.get("raw_start_min"),
            raw_start_max=data.get("raw_start_max"),
            abs_start_min=data.get("abs_start_min"),
            abs_start_max=data.get("abs_start_max"),
            rel_start_min=data.get("rel_start_min"),
            rel_start_max=data.get("rel_start_max"),
        )

    def segment_abs_range(self) -> Optional[Tuple[float, float]]:
        if self.abs_start_min is None:
            return None
        return (self.abs_start_min, self.abs_start_max)

    def segment_rel_range(self) -> Optional[Tuple[float, float]]:
        if self.rel_start_min is None:
            return None
        return (self.rel_start_min, self.rel_start_max)


@dataclass
class SliceCatalogEntry:
    '''Prescanned metadata for one original log slice.'''

    identity: SliceIdentity
    first_start_time_sec: float
    first_start_explicit: bool
    last_start_time_sec: float
    explicit_base_events: List[HeaderEvent] = field(default_factory=list)
    deduced_base_sec: float = 0.0
    has_explicit_base: bool = False
    line_count: int = 0
    interval_count: int = 0
    checkpoints: List[Checkpoint] = field(default_factory=list)
    abs_start_range: Tuple[float, float] = (0.0, 0.0)
    rel_start_range: Tuple[float, float] = (0.0, 0.0)
    # Real time extent of the slice's interval records (half-open ends):
    # earliest absolute/relative start and latest absolute/relative end.
    abs_begin_sec: float = 0.0
    abs_end_sec: float = 0.0
    rel_begin_sec: float = 0.0
    rel_end_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "first_start_time_sec": self.first_start_time_sec,
            "first_start_explicit": self.first_start_explicit,
            "last_start_time_sec": self.last_start_time_sec,
            "explicit_base_events": [e.to_dict() for e in self.explicit_base_events],
            "deduced_base_sec": self.deduced_base_sec,
            "has_explicit_base": self.has_explicit_base,
            "line_count": self.line_count,
            "interval_count": self.interval_count,
            "checkpoints": [c.to_dict() for c in self.checkpoints],
            "abs_start_range": list(self.abs_start_range),
            "rel_start_range": list(self.rel_start_range),
            "abs_begin_sec": self.abs_begin_sec,
            "abs_end_sec": self.abs_end_sec,
            "rel_begin_sec": self.rel_begin_sec,
            "rel_end_sec": self.rel_end_sec,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SliceCatalogEntry":
        return cls(
            identity=SliceIdentity.from_dict(data["identity"]),
            first_start_time_sec=float(data["first_start_time_sec"]),
            first_start_explicit=bool(data["first_start_explicit"]),
            last_start_time_sec=float(data.get("last_start_time_sec",
                                               data["first_start_time_sec"])),
            explicit_base_events=[HeaderEvent.from_dict(e)
                                  for e in data.get("explicit_base_events", [])],
            deduced_base_sec=float(data.get("deduced_base_sec", 0.0)),
            has_explicit_base=bool(data.get("has_explicit_base", False)),
            line_count=int(data.get("line_count", 0)),
            interval_count=int(data.get("interval_count", 0)),
            checkpoints=[Checkpoint.from_dict(c) for c in data.get("checkpoints", [])],
            abs_start_range=(float(data.get("abs_start_range", [0, 0])[0]),
                             float(data.get("abs_start_range", [0, 0])[1])),
            rel_start_range=(float(data.get("rel_start_range", [0, 0])[0]),
                             float(data.get("rel_start_range", [0, 0])[1])),
            abs_begin_sec=float(data.get("abs_begin_sec", 0.0)),
            abs_end_sec=float(data.get("abs_end_sec", 0.0)),
            rel_begin_sec=float(data.get("rel_begin_sec", 0.0)),
            rel_end_sec=float(data.get("rel_end_sec", 0.0)),
        )

    def real_abs_extent(self) -> Tuple[float, float]:
        '''``(earliest record start, latest record end)`` in absolute seconds.'''
        return (self.abs_begin_sec, self.abs_end_sec)

    def real_rel_extent(self) -> Tuple[float, float]:
        '''``(earliest record relative start, latest relative end)`` seconds.'''
        return (self.rel_begin_sec, self.rel_end_sec)


# ---------------------------------------------------------------------------
# Catalog versions and corrections
# ---------------------------------------------------------------------------

@dataclass
class CatalogVersion:
    '''An immutable catalog revision.

    ``defaults`` is a full snapshot of per-slice directory default base times
    in seconds.  A float is an active default base; ``None`` means the
    correction explicitly withdrew the directory default (the real reader's
    own deduction is used again); a missing key means the slice was not
    addressed by this revision.
    '''

    version_id: str
    parent_version_id: Optional[str]
    defaults: Dict[str, Optional[float]]
    note: str = ""
    signature: Optional[str] = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version_id": self.version_id,
            "parent_version_id": self.parent_version_id,
            "defaults": self.defaults,
            "note": self.note,
            "signature": self.signature,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CatalogVersion":
        return cls(
            version_id=data["version_id"],
            parent_version_id=data.get("parent_version_id"),
            defaults=dict(data.get("defaults", {})),
            note=data.get("note", ""),
            signature=data.get("signature"),
            created_at=float(data.get("created_at", 0.0)),
        )


class Catalog:
    '''Versioned directory of slice entries and base-default corrections.'''

    def __init__(self,
                 archive_id: Optional[str] = None,
                 entries: Optional[Dict[str, SliceCatalogEntry]] = None,
                 versions: Optional[Dict[str, CatalogVersion]] = None,
                 current_version_id: Optional[str] = None):
        self.archive_id = archive_id or ("gsb-archive-" + uuid.uuid4().hex[:12])
        self.entries: Dict[str, SliceCatalogEntry] = entries or {}
        self.versions: Dict[str, CatalogVersion] = versions or {}
        self.current_version_id = current_version_id

    @property
    def current_version(self) -> CatalogVersion:
        if not self.current_version_id or self.current_version_id not in self.versions:
            raise ArchiveError("catalog has no current version")
        return self.versions[self.current_version_id]

    def version(self, version_id: Optional[str] = None) -> CatalogVersion:
        if version_id is None:
            return self.current_version
        if version_id not in self.versions:
            raise CatalogVersionError("unknown catalog version: %r" % version_id)
        return self.versions[version_id]

    def add_initial_version(self, defaults: Optional[Dict[str, Optional[float]]] = None,
                            version_id: str = "v1", note: str = "initial prescan") -> CatalogVersion:
        version = CatalogVersion(version_id=version_id,
                                 parent_version_id=None,
                                 defaults=dict(defaults or {}),
                                 note=note)
        self.versions[version_id] = version
        self.current_version_id = version_id
        return version

    def apply_correction(self,
                         changes: Dict[str, Optional[float]],
                         note: str = "",
                         version_id: Optional[str] = None) -> CatalogVersion:
        '''Create a new immutable revision from the current one.

        ``changes`` maps slice id to a replacement default base (seconds) or
        ``None`` to withdraw that slice's directory default.  The signature is
        added by :class:`LogArchive` when a receipt signing key is available.
        '''
        parent = self.current_version
        defaults = dict(parent.defaults)
        for slice_id, base in changes.items():
            if base is not None:
                defaults[slice_id] = float(base)
            else:
                defaults[slice_id] = None
        new_id = version_id or ("v%d" % (len(self.versions) + 1))
        if new_id in self.versions:
            raise CatalogVersionError("catalog version already exists: %r" % new_id)
        version = CatalogVersion(version_id=new_id,
                                  parent_version_id=parent.version_id,
                                  defaults=defaults,
                                  note=note)
        self.versions[new_id] = version
        self.current_version_id = new_id
        return version

    def to_dict(self) -> Dict[str, Any]:
        return {
            "archive_id": self.archive_id,
            "current_version_id": self.current_version_id,
            "entries": {sid: entry.to_dict() for sid, entry in self.entries.items()},
            "versions": {vid: version.to_dict() for vid, version in self.versions.items()},
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Catalog":
        catalog = cls(
            archive_id=data.get("archive_id"),
            entries={sid: SliceCatalogEntry.from_dict(e)
                     for sid, e in data.get("entries", {}).items()},
            versions={vid: CatalogVersion.from_dict(v)
                      for vid, v in data.get("versions", {}).items()},
            current_version_id=data.get("current_version_id"),
        )
        return catalog


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ArchiveError(Exception):
    '''Base class for archive layer errors.'''


class CatalogVersionError(ArchiveError):
    '''Unknown or conflicting catalog version.'''


class SliceIdentityMismatch(ArchiveError):
    '''A receipt/cache binding does not match the actual slice bytes.'''


class ReceiptVerificationError(ArchiveError):
    '''A signed receipt or catalog signature is invalid.'''


# ---------------------------------------------------------------------------
# Signing helpers (HMAC-SHA256 over canonical JSON)
# ---------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padded = text + ("=" * (-len(text) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def sign_claims(claims: Dict[str, Any], key: bytes) -> str:
    '''Return a compact signed token ``<base64 claims>.<hmac sha256 hex>``.'''
    body = _b64url_encode(canonical_json(claims).encode("utf-8"))
    signature = hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()
    return body + "." + signature


def verify_token(token: str, key: bytes) -> Dict[str, Any]:
    '''Verify a token produced by :func:`sign_claims` and return its claims.'''
    if not isinstance(token, str) or token.count(".") != 1:
        raise ReceiptVerificationError("malformed receipt token")
    body, signature = token.split(".", 1)
    expected = hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ReceiptVerificationError("receipt signature mismatch")
    try:
        claims = json.loads(_b64url_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ReceiptVerificationError("unreadable receipt claims: %s" % exc)
    return claims


def sign_catalog_version(version: CatalogVersion, key: bytes) -> str:
    payload = {
        "version_id": version.version_id,
        "parent_version_id": version.parent_version_id,
        "defaults": version.defaults,
        "note": version.note,
    }
    body = _b64url_encode(canonical_json(payload).encode("utf-8"))
    return hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()


def verify_catalog_version(version: CatalogVersion, key: bytes) -> bool:
    if not version.signature:
        return False
    expected = sign_catalog_version(version, key)
    return hmac.compare_digest(version.signature, expected)


# ---------------------------------------------------------------------------
# Slice byte sources
# ---------------------------------------------------------------------------

class SliceSource:
    '''A source of one slice's bytes, presented as a seekable binary stream
    whose virtual position 0 is the first byte of the slice.'''

    identity: SliceIdentity

    def open_binary(self) -> BinaryIO:
        raise NotImplementedError


class PathSliceSource(SliceSource):
    '''A standalone ``*.log`` file that is itself readable by
    ``HistogramLogReader``.'''

    def __init__(self, path: str, slice_id: Optional[str] = None):
        path = os.path.abspath(path)
        stat = os.stat(path)
        self.identity = SliceIdentity(
            slice_id=slice_id or os.path.basename(path),
            size=stat.st_size,
            path=path,
            mtime_ns=stat.st_mtime_ns,
        )
        self.path = path

    def open_binary(self) -> BinaryIO:
        return open(self.path, "rb")  # pylint: disable=consider-using-with


class BoundedBinaryReader:
    '''Binary file view limited to ``length`` bytes starting at ``base_offset``
    in the underlying file; offsets reported by ``tell`` are relative to the
    slice start.'''

    def __init__(self, fileobj: BinaryIO, base_offset: int, length: int):
        self._f = fileobj
        self._base = base_offset
        self._length = length
        self._pos = 0
        self._f.seek(base_offset)

    def readline(self, size: int = -1) -> bytes:  # type: ignore[override]
        if self._pos >= self._length:
            return b""
        if size is not None and size >= 0:
            want = min(size, self._length - self._pos)
            chunk = self._f.readline(want)
        else:
            # readline may stop at newline; never cross the slice bound.
            chunk = self._f.readline()
            if self._pos + len(chunk) > self._length:
                chunk = chunk[: self._length - self._pos]
        self._pos += len(chunk)
        return chunk

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        if self._pos >= self._length:
            return b""
        remaining = self._length - self._pos
        if size is None or size < 0:
            want = remaining
        else:
            want = min(size, remaining)
        chunk = self._f.read(want)
        self._pos += len(chunk)
        return chunk

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:  # type: ignore[override]
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._pos + offset
        else:
            target = self._length + offset
        if target < 0 or target > self._length:
            raise OSError("bounded slice seek outside slice")
        self._pos = target
        self._f.seek(self._base + target)
        return target

    def tell(self) -> int:
        return self._pos

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "BoundedBinaryReader":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class RangeSliceSource(SliceSource):
    '''A slice stored as a byte range inside one concatenated byte archive.'''

    def __init__(self, archive_path: str, byte_offset: int, byte_length: int,
                 slice_id: str, sha256: str = ""):
        archive_path = os.path.abspath(archive_path)
        self.identity = SliceIdentity(
            slice_id=slice_id,
            size=byte_length,
            sha256=sha256,
            archive_path=archive_path,
            byte_offset=byte_offset,
            byte_length=byte_length,
        )
        self.archive_path = archive_path
        self.byte_offset = byte_offset
        self.byte_length = byte_length

    def open_binary(self) -> BoundedBinaryReader:
        raw = open(self.archive_path, "rb")  # pylint: disable=consider-using-with
        return BoundedBinaryReader(raw, self.byte_offset, self.byte_length)


# ---------------------------------------------------------------------------
# Line grammar (the real reading port's patterns)
# ---------------------------------------------------------------------------

def _strip_tag(line: str) -> Tuple[Optional[str], str]:
    '''Replicate ``HistogramLogReader``'s ``Tag=...`` prefix stripping.'''
    if line.startswith("Tag="):
        index = line.find(",")
        if index < 0:
            return line[4:], line
        return line[4:index], line[index + 1:]
    return None, line


def _match_header(line: str) -> Optional[Tuple[str, float]]:
    match = re_start_time.match(line)
    if match:
        return "StartTime", float(match.group(1))
    match = re_base_time.match(line)
    if match:
        return "BaseTime", float(match.group(1))
    return None


def _parse_interval_line(line: str) -> Optional[Tuple[float, float, float, str]]:
    match = re_histogram_interval.match(line)
    if not match:
        return None
    return (float(match.group(1)),
            float(match.group(2)),
            float(match.group(3)),
            match.group(4))


def _update_range(range_min: Optional[float], range_max: Optional[float],
                 value: float) -> Tuple[float, float]:
    if range_min is None:
        return value, value
    return min(range_min, value), max(range_max or value, value)


# ---------------------------------------------------------------------------
# Prescan: the single metadata pass per slice
# ---------------------------------------------------------------------------

def prescan_stream(stream: BinaryIO,
                   slice_id: str,
                   identity: SliceIdentity,
                   checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE) -> SliceCatalogEntry:
    '''Scan a slice once, recording checkpoints and time ranges.

    No histogram payload is decoded here; only the CSV prefix and header
    lines are interpreted.  The timestamp state machine is identical to
    ``HistogramLogReader._decode_next_interval_histogram``.
    '''
    if checkpoint_stride < 1:
        raise ValueError("checkpoint_stride must be >= 1")

    state = ParseState()
    hasher = hashlib.sha256()
    total_bytes = 0
    line_count = 0
    interval_count = 0

    first_start_time_sec: Optional[float] = None
    first_start_explicit = False
    last_start_time_sec = 0.0
    explicit_base_events: List[HeaderEvent] = []
    deduced_base_sec = 0.0

    checkpoints: List[Checkpoint] = []
    current_cp: Optional[Checkpoint] = None
    intervals_in_cp = 0
    stride_due = False

    entry_abs_min: Optional[float] = None
    entry_abs_max: Optional[float] = None
    entry_rel_min: Optional[float] = None
    entry_rel_max: Optional[float] = None
    entry_abs_end_max: Optional[float] = None
    entry_rel_end_max: Optional[float] = None

    while True:
        line_offset = stream.tell()
        raw_line = stream.readline()
        if not raw_line:
            break
        hasher.update(raw_line)
        total_bytes += len(raw_line)
        line_count += 1
        line = raw_line.decode("utf-8")

        header = _match_header(line)

        if current_cp is None or header is not None or stride_due:
            if current_cp is not None:
                current_cp.end_line_number = line_count
            current_cp = Checkpoint(
                line_number=line_count,
                byte_offset=int(line_offset),
                state=state.clone(),
            )
            checkpoints.append(current_cp)
            intervals_in_cp = 0
            stride_due = False

        if header is not None:
            kind, value = header
            event = HeaderEvent(line_number=line_count,
                                byte_offset=int(line_offset),
                                kind=kind, value_sec=value)
            if kind == "StartTime":
                state.start_time_sec = value
                state.observed_start_time = True
                last_start_time_sec = value
                if first_start_time_sec is None:
                    first_start_time_sec = value
                    first_start_explicit = True
            else:
                state.base_time_sec = value
                state.observed_base_time = True
                state.explicit_base = value
                explicit_base_events.append(event)
            continue

        _tag, body = _strip_tag(line)
        parsed = _parse_interval_line(body)
        if parsed is None:
            # Legend line, format comments or anything else the real reader
            # ignores.
            continue

        raw_start_sec, interval_length_sec, _max_reported, _payload = parsed
        interval_count += 1
        intervals_in_cp += 1

        # Exact reader deduction block.
        if not state.observed_start_time:
            state.start_time_sec = raw_start_sec
            state.observed_start_time = True
            last_start_time_sec = raw_start_sec
            if first_start_time_sec is None:
                first_start_time_sec = raw_start_sec
                first_start_explicit = False

        if not state.observed_base_time:
            if raw_start_sec < state.start_time_sec - YEAR_SECONDS:
                state.base_time_sec = state.start_time_sec
            else:
                state.base_time_sec = 0.0
            state.observed_base_time = True
            deduced_base_sec = state.base_time_sec

        anchor = first_start_time_sec if first_start_time_sec is not None \
            else state.start_time_sec
        abs_start = raw_start_sec + state.base_time_sec
        abs_end = abs_start + interval_length_sec
        rel_start = abs_start - anchor
        rel_end = rel_start + interval_length_sec

        current_cp.interval_count += 1
        current_cp.raw_start_min, current_cp.raw_start_max = _update_range(
            current_cp.raw_start_min, current_cp.raw_start_max, raw_start_sec)
        current_cp.abs_start_min, current_cp.abs_start_max = _update_range(
            current_cp.abs_start_min, current_cp.abs_start_max, abs_start)
        current_cp.rel_start_min, current_cp.rel_start_max = _update_range(
            current_cp.rel_start_min, current_cp.rel_start_max, rel_start)

        entry_abs_min, entry_abs_max = _update_range(
            entry_abs_min, entry_abs_max, abs_start)
        entry_rel_min, entry_rel_max = _update_range(
            entry_rel_min, entry_rel_max, rel_start)
        entry_abs_end_max = max(entry_abs_end_max or abs_end, abs_end)
        entry_rel_end_max = max(entry_rel_end_max or rel_end, rel_end)

        if intervals_in_cp >= checkpoint_stride:
            stride_due = True

    if current_cp is not None:
        current_cp.end_line_number = line_count + 1
    elif checkpoints:
        checkpoints[-1].end_line_number = line_count + 1

    identity.sha256 = hasher.hexdigest()
    identity.size = total_bytes or identity.size

    if first_start_time_sec is None:
        # Empty slice or no interval/header at all.
        first_start_time_sec = 0.0
        first_start_explicit = False
        last_start_time_sec = 0.0

    return SliceCatalogEntry(
        identity=identity,
        first_start_time_sec=first_start_time_sec,
        first_start_explicit=first_start_explicit,
        last_start_time_sec=last_start_time_sec,
        explicit_base_events=explicit_base_events,
        deduced_base_sec=deduced_base_sec,
        has_explicit_base=bool(explicit_base_events),
        line_count=line_count,
        interval_count=interval_count,
        checkpoints=checkpoints,
        abs_start_range=(entry_abs_min or 0.0, entry_abs_max or 0.0),
        rel_start_range=(entry_rel_min or 0.0, entry_rel_max or 0.0),
        abs_begin_sec=entry_abs_min or 0.0,
        abs_end_sec=entry_abs_end_max or 0.0,
        rel_begin_sec=entry_rel_min or 0.0,
        rel_end_sec=entry_rel_end_max or 0.0,
    )


def prescan_path(path: str,
                  slice_id: Optional[str] = None,
                  checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE) -> Tuple[SliceCatalogEntry, PathSliceSource]:
    source = PathSliceSource(path, slice_id=slice_id)
    with source.open_binary() as stream:
        entry = prescan_stream(stream, source.identity.slice_id,
                               source.identity, checkpoint_stride)
    return entry, source


# ---------------------------------------------------------------------------
# Hits, receipts and query results
# ---------------------------------------------------------------------------

@dataclass
class ArchiveHit:
    '''One matching interval record with full provenance.'''

    histogram: HdrHistogram
    slice_id: str
    line_number: int
    byte_offset: int
    raw_start_sec: float
    interval_length_sec: float
    base_time_sec: float
    base_source: str  # "explicit" | "catalog_default" | "deduced"
    base_declaration_line: Optional[int]
    first_start_time_sec: float
    abs_start_sec: float
    abs_end_sec: float
    rel_start_sec: float
    rel_end_sec: float
    tag: Optional[str]
    catalog_version_id: str
    token: Optional[str] = None
    line_sha256: Optional[str] = None

    def window_abs(self) -> Tuple[float, float]:
        '''Half-open absolute interval window ``[start, end)`` in seconds.'''
        return (self.abs_start_sec, self.abs_end_sec)

    def window_rel(self) -> Tuple[float, float]:
        '''Half-open slice-relative interval window ``[start, end)``.'''
        return (self.rel_start_sec, self.rel_end_sec)

    def receipt_claims(self) -> Dict[str, Any]:
        return {
            "typ": "gsb59970-receipt",
            "aid": self._archive_id,
            "cv": self.catalog_version_id,
            "sid": self.slice_id,
            "sha": self._slice_sha256,
            "size": self._slice_size,
            "ln": self.line_number,
            "off": self.byte_offset,
            "lsh": self.line_sha256,
            "raw": self.raw_start_sec,
            "len": self.interval_length_sec,
            "base": self.base_time_sec,
            "bsrc": self.base_source,
            "bln": self.base_declaration_line,
            "fst": self.first_start_time_sec,
            "a0": self.abs_start_sec,
            "a1": self.abs_end_sec,
            "r0": self.rel_start_sec,
            "r1": self.rel_end_sec,
            "tag": self.tag,
        }

    # Fields attached by the archive when issuing receipts (not constructor
    # args so the dataclass stays focused on the record itself).
    _archive_id: str = field(default="", repr=False, compare=False)
    _slice_sha256: str = field(default="", repr=False, compare=False)
    _slice_size: int = field(default=0, repr=False, compare=False)


@dataclass
class QueryStats:
    slices_considered: int = 0
    segments_visited: int = 0
    lines_scanned: int = 0
    interval_lines_seen: int = 0
    payloads_decoded: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    elapsed_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


class QueryResult:
    '''Ordered collection of :class:`ArchiveHit` objects plus scan statistics.'''

    def __init__(self, hits: Sequence[ArchiveHit], stats: QueryStats,
                 version_id: str):
        self.hits: List[ArchiveHit] = list(hits)
        self.stats = stats
        self.version_id = version_id

    def __iter__(self):
        return iter(self.hits)

    def __len__(self) -> int:
        return len(self.hits)

    def __getitem__(self, index):
        return self.hits[index]

    def first(self) -> Optional[ArchiveHit]:
        return self.hits[0] if self.hits else None

    def slice_ids(self) -> List[str]:
        seen: List[str] = []
        for hit in self.hits:
            if hit.slice_id not in seen:
                seen.append(hit.slice_id)
        return seen

    def merged_histogram(self, reference: Optional[HdrHistogram] = None) -> HdrHistogram:
        '''Add every hit histogram into one destination histogram.'''
        if reference is None:
            first = self.hits[0].histogram if self.hits else None
            if first is None:
                raise ArchiveError("cannot merge an empty query result")
            reference = HdrHistogram(first.lowest_trackable_value,
                                     first.highest_trackable_value,
                                     first.significant_figures)
        for hit in self.hits:
            reference.add(hit.histogram)
        if self.hits:
            reference.set_start_time_stamp(
                min(h.abs_start_sec for h in self.hits) * 1000.0)
            reference.set_end_time_stamp(
                max(h.abs_end_sec for h in self.hits) * 1000.0)
        return reference


# ---------------------------------------------------------------------------
# Version-bound checkpoint routing cache
# ---------------------------------------------------------------------------

@dataclass
class RoutingPlan:
    cache_key: str
    abs_range: Optional[Tuple[float, float]]
    rel_range: Optional[Tuple[float, float]]
    policy_digest: str
    policy_tag: str


class CheckpointCache:
    '''Sparse cache of checkpoint routing plans.

    Keys bind the slice content identity, the checkpoint's original line and
    byte position, and a digest of the catalog base policy under which the
    ranges were interpreted.  A correction that changes a directory default
    therefore produces different keys and can never reuse a stale base.
    '''

    def __init__(self) -> None:
        self._plans: Dict[str, RoutingPlan] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def policy_digest(entry: SliceCatalogEntry, version: CatalogVersion) -> Tuple[str, str]:
        '''Return ``(digest, tag)`` describing the effective base policy.'''
        slice_id = entry.identity.slice_id
        if entry.has_explicit_base:
            tag = "in-file-explicit-BaseTime"
            basis: Any = "explicit"
        else:
            overlay = version.defaults.get(slice_id, _UNSET)
            if isinstance(overlay, (int, float)):
                tag = "catalog-default-base"
                basis = ("default", float(overlay))
            elif overlay is None:
                tag = "catalog-default-withdrawn->reader-deduction"
                basis = ("withdrawn", entry.deduced_base_sec)
            else:
                tag = "reader-deduction"
                basis = ("deduced", entry.deduced_base_sec)
        raw = "%s|%s|%r" % (entry.identity.sha256, version.version_id, basis)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return digest, tag

    def key_for(self, entry: SliceCatalogEntry, checkpoint: Checkpoint,
                version: CatalogVersion) -> Tuple[str, str]:
        digest, tag = self.policy_digest(entry, version)
        key = "%s:%d:%d:%s" % (entry.identity.sha256 or entry.identity.binding(),
                               checkpoint.line_number,
                               checkpoint.byte_offset,
                               digest)
        return key, tag

    def get(self, key: str) -> Optional[RoutingPlan]:
        plan = self._plans.get(key)
        if plan is None:
            self.misses += 1
        else:
            self.hits += 1
        return plan

    def put(self, plan: RoutingPlan) -> None:
        self._plans[plan.cache_key] = plan

    def __len__(self) -> int:
        return len(self._plans)

    def clear(self) -> None:
        self._plans.clear()
        self.hits = 0
        self.misses = 0


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------

class LogArchive:
    '''Catalog + slice sources + query/receipt engine.

    Use :meth:`from_log_files`, :meth:`open_directory`,
    :meth:`build_byte_archive` or :meth:`open_byte_archive` to construct.
    '''

    def __init__(self,
                 catalog: Catalog,
                 sources: Dict[str, SliceSource],
                 receipt_key: Optional[bytes] = None,
                 cache: Optional[CheckpointCache] = None):
        self.catalog = catalog
        self.sources = sources
        self.receipt_key = receipt_key or os.urandom(32)
        self.cache = cache or CheckpointCache()

    # -- construction -----------------------------------------------------

    @classmethod
    def from_log_files(cls,
                       paths: Iterable[str],
                       slice_ids: Optional[Sequence[str]] = None,
                       checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE,
                       receipt_key: Optional[bytes] = None,
                       archive_id: Optional[str] = None,
                       catalog_defaults: Optional[Dict[str, Optional[float]]] = None
                       ) -> "LogArchive":
        '''Prescan standalone slice files (each readable by HistogramLogReader).'''
        paths = list(paths)
        catalog = Catalog(archive_id=archive_id)
        catalog.add_initial_version(defaults=catalog_defaults)
        sources: Dict[str, SliceSource] = {}
        for index, path in enumerate(paths):
            slice_id = (slice_ids[index] if slice_ids else None) or \
                "slice-%03d-%s" % (index + 1, os.path.basename(path))
            entry, source = prescan_path(path, slice_id=slice_id,
                                         checkpoint_stride=checkpoint_stride)
            catalog.entries[slice_id] = entry
            sources[slice_id] = source
        return cls(catalog, sources, receipt_key=receipt_key)

    @classmethod
    def open_directory(cls,
                       directory: str,
                       pattern: str = "*.log",
                       checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE,
                       receipt_key: Optional[bytes] = None) -> "LogArchive":
        import glob
        paths = sorted(glob.glob(os.path.join(directory, pattern)))
        if not paths:
            raise ArchiveError("no %s files found in %s" % (pattern, directory))
        return cls.from_log_files(paths, checkpoint_stride=checkpoint_stride,
                                  receipt_key=receipt_key)

    @classmethod
    def build_byte_archive(cls,
                           archive_path: str,
                           log_paths: Sequence[str],
                           slice_ids: Optional[Sequence[str]] = None,
                           checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE,
                           receipt_key: Optional[bytes] = None,
                           archive_id: Optional[str] = None,
                           catalog_defaults: Optional[Dict[str, Optional[float]]] = None
                           ) -> "LogArchive":
        '''Concatenate slice bytes into one byte archive and prescan the ranges.

        The concatenation order is the given order and deliberately need not
        be time-sorted; the catalog carries each slice's real extent and
        ranges.  A sidecar catalog JSON is written next to the archive.
        '''
        archive_path = os.path.abspath(archive_path)
        catalog = Catalog(archive_id=archive_id or
                          ("byte-archive-" + os.path.basename(archive_path)))
        catalog.add_initial_version(defaults=catalog_defaults)
        sources: Dict[str, SliceSource] = {}

        offset = 0
        ranges: List[Tuple[str, str, int, int, str]] = []
        with open(archive_path, "wb") as out:
            for index, path in enumerate(log_paths):
                slice_id = (slice_ids[index] if slice_ids else None) or \
                    "slice-%03d-%s" % (index + 1, os.path.basename(path))
                start = offset
                hasher = hashlib.sha256()
                length = 0
                with open(path, "rb") as src:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        length += len(chunk)
                offset += length
                ranges.append((slice_id, path, start, length, hasher.hexdigest()))

        for slice_id, path, start, length, digest in ranges:
            source = RangeSliceSource(archive_path, start, length,
                                      slice_id=slice_id, sha256=digest)
            identity = source.identity
            entry = prescan_stream(source.open_binary(), slice_id, identity,
                                   checkpoint_stride=checkpoint_stride)
            # Prescan hashed the bounded view again; keep the copy hash as the
            # binding (identical bytes).
            entry.identity.sha256 = digest
            catalog.entries[slice_id] = entry
            sources[slice_id] = source

        archive = cls(catalog, sources, receipt_key=receipt_key)
        archive.save_catalog_sidecar(archive_path)
        return archive

    @classmethod
    def open_byte_archive(cls,
                          archive_path: str,
                          receipt_key: Optional[bytes] = None,
                          catalog_dict: Optional[Dict[str, Any]] = None) -> "LogArchive":
        '''Open a byte archive using its prescanned sidecar catalog.'''
        archive_path = os.path.abspath(archive_path)
        if catalog_dict is None:
            sidecar = cls.sidecar_path_for(archive_path)
            with open(sidecar, "r", encoding="utf-8") as handle:
                catalog_dict = json.load(handle)
        catalog = Catalog.from_dict(catalog_dict)
        sources: Dict[str, SliceSource] = {}
        for slice_id, entry in catalog.entries.items():
            identity = entry.identity
            archive_file = identity.archive_path or archive_path
            if not os.path.isabs(archive_file):
                archive_file = os.path.join(os.path.dirname(archive_path), archive_file)
            sources[slice_id] = RangeSliceSource(
                archive_file, identity.byte_offset,
                identity.byte_length or identity.size,
                slice_id=slice_id, sha256=identity.sha256)
        return cls(catalog, sources, receipt_key=receipt_key)

    @staticmethod
    def sidecar_path_for(archive_path: str) -> str:
        root, ext = os.path.splitext(archive_path)
        if ext:
            return root + ".catalog.json"
        return archive_path + ".catalog.json"

    def save_catalog_sidecar(self, archive_path: Optional[str] = None) -> str:
        path = self.sidecar_path_for(archive_path or
                                     next(iter(self.sources.values())).identity.archive_path
                                     or "archive.bin")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.catalog.to_dict(), handle, indent=2, sort_keys=True)
        return path

    def save_catalog_json(self, path: str) -> str:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.catalog.to_dict(), handle, indent=2, sort_keys=True)
        return path

    # -- corrections / versions ------------------------------------------

    def apply_correction(self,
                         changes: Dict[str, Optional[float]],
                         note: str = "") -> CatalogVersion:
        '''Apply a signed directory-base correction as a new catalog version.

        The change only affects slices that have no genuinely explicit
        ``#[BaseTime:]`` in their bytes; slices with an explicit base always
        follow the in-file reading port.  Previous versions and their receipts
        remain usable.
        '''
        version = self.catalog.apply_correction(changes, note=note)
        version.signature = sign_catalog_version(version, self.receipt_key)
        return version

    def verify_current_version_signature(self) -> bool:
        return verify_catalog_version(self.catalog.current_version, self.receipt_key)

    # -- querying ---------------------------------------------------------

    def query(self,
              range_start_sec: Optional[float] = None,
              range_end_sec: Optional[float] = None,
              *,
              absolute: bool = True,
              window: Optional[TimeWindow] = None,
              version_id: Optional[str] = None,
              slice_ids: Optional[Sequence[str]] = None) -> QueryResult:
        '''Select interval records whose start coordinate falls in the window.

        Args:
            range_start_sec/range_end_sec: inclusive start-point window in
                seconds.  May be omitted when ``window`` is given.
            absolute: if True the window is compared against absolute epoch
                seconds (raw line time + effective base); if False against
                seconds relative to the slice's first explicit StartTime.
            version_id: pin the catalog base-default version (defaults to the
                current revision).  Old versions stay queryable.
            slice_ids: restrict to a subset of catalog slices.
        '''
        if window is not None:
            win = window if isinstance(window, TimeWindow) else TimeWindow(
                float(window[0]), float(window[1]))
        else:
            if range_start_sec is None or range_end_sec is None:
                raise ValueError("range_start_sec/range_end_sec or window required")
            win = TimeWindow(float(range_start_sec), float(range_end_sec))

        started = time.perf_counter()
        version = self.catalog.version(version_id)
        stats = QueryStats()
        hits: List[ArchiveHit] = []

        target_ids = list(slice_ids) if slice_ids else list(self.catalog.entries.keys())
        for slice_id in target_ids:
            entry = self.catalog.entries.get(slice_id)
            source = self.sources.get(slice_id)
            if entry is None or source is None:
                raise ArchiveError("unknown slice %r" % slice_id)
            stats.slices_considered += 1

            delta = self._policy_base_delta(entry, version)
            entry_range = entry.abs_start_range if absolute else entry.rel_start_range
            if not _range_matches_window(entry_range, delta, win):
                continue

            for checkpoint in entry.checkpoints:
                plan = self._routing_plan(entry, checkpoint, version, stats)
                cp_range = plan.abs_range if absolute else plan.rel_range
                if cp_range is None or not _range_matches_window(cp_range, 0.0, win):
                    continue
                stats.segments_visited += 1
                hits.extend(self._scan_segment(
                    source, entry, checkpoint, version, win, absolute, stats))

        stats.elapsed_sec = time.perf_counter() - started
        return QueryResult(hits, stats, version.version_id)

    def query_absolute(self, start_sec: float, end_sec: float,
                        **kwargs: Any) -> QueryResult:
        return self.query(start_sec, end_sec, absolute=True, **kwargs)

    def query_relative(self, start_sec: float, end_sec: float,
                       **kwargs: Any) -> QueryResult:
        return self.query(start_sec, end_sec, absolute=False, **kwargs)

    # -- internals: policy and routing ------------------------------------

    def _policy_base_delta(self, entry: SliceCatalogEntry,
                           version: CatalogVersion) -> float:
        '''Shift applied to native ranges when a catalog default overrides the
        reader deduction for a slice without any explicit BaseTime.'''
        if entry.has_explicit_base:
            return 0.0
        overlay = version.defaults.get(entry.identity.slice_id, _UNSET)
        if isinstance(overlay, (int, float)):
            return float(overlay) - entry.deduced_base_sec
        return 0.0  # withdrawn or absent -> native reader deduction

    def _routing_plan(self, entry: SliceCatalogEntry, checkpoint: Checkpoint,
                      version: CatalogVersion, stats: QueryStats) -> RoutingPlan:
        key, tag = self.cache.key_for(entry, checkpoint, version)
        cached = self.cache.get(key)
        if cached is not None:
            stats.cache_hits += 1
            return cached
        stats.cache_misses += 1
        delta = self._policy_base_delta(entry, version)
        abs_range = checkpoint.segment_abs_range()
        rel_range = checkpoint.segment_rel_range()
        plan = RoutingPlan(
            cache_key=key,
            abs_range=(abs_range[0] + delta, abs_range[1] + delta) if abs_range else None,
            rel_range=(rel_range[0] + delta, rel_range[1] + delta) if rel_range else None,
            policy_digest=self.cache.policy_digest(entry, version)[0],
            policy_tag=tag,
        )
        self.cache.put(plan)
        return plan

    # -- internals: segment scan ------------------------------------------

    def _scan_segment(self,
                      source: SliceSource,
                      entry: SliceCatalogEntry,
                      checkpoint: Checkpoint,
                      version: CatalogVersion,
                      window: TimeWindow,
                      absolute: bool,
                      stats: QueryStats) -> List[ArchiveHit]:
        hits: List[ArchiveHit] = []
        lines_to_read = max(0, checkpoint.end_line_number - checkpoint.line_number)
        state = checkpoint.state.clone()
        slice_id = entry.identity.slice_id

        with source.open_binary() as stream:
            stream.seek(checkpoint.byte_offset)
            lines_read_in_segment = 0
            for _ in range(lines_to_read):
                line_offset = stream.tell()
                raw_line = stream.readline()
                if not raw_line:
                    break
                lines_read_in_segment += 1
                stats.lines_scanned += 1
                line_number = checkpoint.line_number + lines_read_in_segment - 1
                line = raw_line.decode("utf-8")

                header = _match_header(line)
                if header is not None:
                    kind, value = header
                    if kind == "StartTime":
                        state.start_time_sec = value
                        state.observed_start_time = True
                    else:
                        state.base_time_sec = value
                        state.observed_base_time = True
                        state.explicit_base = value
                    continue

                _tag, body = _strip_tag(line)
                parsed = _parse_interval_line(body)
                if parsed is None:
                    continue
                stats.interval_lines_seen += 1
                raw_start_sec, interval_length_sec, _max_reported, payload = parsed

                if not state.observed_start_time:
                    state.start_time_sec = raw_start_sec
                    state.observed_start_time = True
                if not state.observed_base_time:
                    if raw_start_sec < state.start_time_sec - YEAR_SECONDS:
                        state.base_time_sec = state.start_time_sec
                    else:
                        state.base_time_sec = 0.0
                    state.observed_base_time = True

                base_time_sec, base_source, base_line = self._resolve_base(
                    entry, version, state)

                abs_start = raw_start_sec + base_time_sec
                abs_end = abs_start + interval_length_sec
                rel_start = abs_start - entry.first_start_time_sec
                rel_end = abs_end - entry.first_start_time_sec
                coordinate = abs_start if absolute else rel_start
                if not window.contains(coordinate):
                    continue

                stats.payloads_decoded += 1
                histogram = HdrHistogram.decode(payload)
                histogram.set_start_time_stamp(abs_start * 1000.0)
                histogram.set_end_time_stamp(abs_end * 1000.0)
                if _tag:
                    histogram.set_tag(_tag)

                line_hash = hashlib.sha256(raw_line).hexdigest()
                hit = ArchiveHit(
                    histogram=histogram,
                    slice_id=slice_id,
                    line_number=line_number,
                    byte_offset=int(line_offset),
                    raw_start_sec=raw_start_sec,
                    interval_length_sec=interval_length_sec,
                    base_time_sec=base_time_sec,
                    base_source=base_source,
                    base_declaration_line=base_line,
                    first_start_time_sec=entry.first_start_time_sec,
                    abs_start_sec=abs_start,
                    abs_end_sec=abs_end,
                    rel_start_sec=rel_start,
                    rel_end_sec=rel_end,
                    tag=_tag,
                    catalog_version_id=version.version_id,
                    line_sha256=line_hash,
                )
                hit._archive_id = self.catalog.archive_id
                hit._slice_sha256 = entry.identity.sha256
                hit._slice_size = entry.identity.size
                hit.token = sign_claims(hit.receipt_claims(), self.receipt_key)
                hits.append(hit)

        return hits

    def _resolve_base(self,
                      entry: SliceCatalogEntry,
                      version: CatalogVersion,
                      state: ParseState) -> Tuple[float, str, Optional[int]]:
        '''Resolve the effective base for the current line under a version.'''
        if entry.has_explicit_base:
            if state.explicit_base is not None:
                return state.base_time_sec, "explicit", None
            return state.base_time_sec, "deduced", None
        overlay = version.defaults.get(entry.identity.slice_id, _UNSET)
        if isinstance(overlay, (int, float)):
            return float(overlay), "catalog_default", None
        return state.base_time_sec, "deduced", None

    # -- reopening submitted records -------------------------------------

    def reopen_receipt(self, token: str) -> ArchiveHit:
        '''Verify a signed receipt and reopen its exact original line.

        The receipt carries its catalog version and resolved windows, so an
        old signed revision keeps its original interpretation even after the
        current catalog has moved to a correction.
        '''
        claims = verify_token(token, self.receipt_key)
        if claims.get("typ") != "gsb59970-receipt":
            raise ReceiptVerificationError("unexpected receipt type")
        slice_id = claims["sid"]
        entry = self.catalog.entries.get(slice_id)
        source = self.sources.get(slice_id)
        if entry is None or source is None:
            raise SliceIdentityMismatch("receipt references unknown slice %r" % slice_id)
        if claims.get("sha") and claims["sha"] != entry.identity.sha256:
            raise SliceIdentityMismatch(
                "receipt slice hash %s does not match catalog %s"
                % (claims.get("sha"), entry.identity.sha256))

        offset = int(claims["off"])
        expected_line_hash = claims.get("lsh")
        with source.open_binary() as stream:
            stream.seek(offset)
            raw_line = stream.readline()
            if not raw_line:
                raise SliceIdentityMismatch("receipt line offset %d is EOF" % offset)
            if expected_line_hash and hashlib.sha256(raw_line).hexdigest() != expected_line_hash:
                raise SliceIdentityMismatch(
                    "original line at %d no longer matches the receipt position" % offset)
            line = raw_line.decode("utf-8")
            _tag, body = _strip_tag(line)
            parsed = _parse_interval_line(body)
            if parsed is None:
                raise ArchiveError("receipt line at %d is not an interval record" % offset)
            raw_start_sec, interval_length_sec, _max_reported, payload = parsed

        if abs(raw_start_sec - float(claims["raw"])) > 1e-9 or \
                abs(interval_length_sec - float(claims["len"])) > 1e-9:
            raise SliceIdentityMismatch("receipt raw fields do not match the reopened line")

        histogram = HdrHistogram.decode(payload)
        abs_start = float(claims["a0"])
        abs_end = float(claims["a1"])
        histogram.set_start_time_stamp(abs_start * 1000.0)
        histogram.set_end_time_stamp(abs_end * 1000.0)
        if claims.get("tag"):
            histogram.set_tag(claims["tag"])

        hit = ArchiveHit(
            histogram=histogram,
            slice_id=slice_id,
            line_number=int(claims["ln"]),
            byte_offset=offset,
            raw_start_sec=raw_start_sec,
            interval_length_sec=interval_length_sec,
            base_time_sec=float(claims["base"]),
            base_source=str(claims.get("bsrc", "unknown")),
            base_declaration_line=claims.get("bln"),
            first_start_time_sec=float(claims["fst"]),
            abs_start_sec=abs_start,
            abs_end_sec=abs_end,
            rel_start_sec=float(claims["r0"]),
            rel_end_sec=float(claims["r1"]),
            tag=claims.get("tag"),
            catalog_version_id=str(claims["cv"]),
            token=token,
            line_sha256=expected_line_hash,
        )
        hit._archive_id = claims.get("aid", "")
        hit._slice_sha256 = claims.get("sha", "")
        hit._slice_size = int(claims.get("size", 0))
        return hit

    def reopen_line(self, slice_id: str, line_number: int,
                    version_id: Optional[str] = None) -> ArchiveHit:
        '''Reopen a record by original slice id and original 1-based line.

        The line offset is found from the prescanned checkpoints (no scan from
        the slice head): the checkpoint covering ``line_number`` is sought
        and the segment is walked to the requested line.
        '''
        entry = self.catalog.entries[slice_id]
        version = self.catalog.version(version_id)
        for checkpoint in entry.checkpoints:
            if checkpoint.line_number <= line_number < checkpoint.end_line_number:
                stats = QueryStats()
                window = TimeWindow(-float("inf"), float("inf"))
                hits = self._scan_segment(
                    self.sources[slice_id], entry, checkpoint, version,
                    window, True, stats)
                for hit in hits:
                    if hit.line_number == line_number:
                        return hit
                break
        raise ArchiveError("line %d not found as an interval record in slice %s"
                           % (line_number, slice_id))

    # -- sequential truth via the genuine reader -------------------------

    def sequential_records(self, slice_id: str,
                           range_start_sec: float = 0.0,
                           range_end_sec: float = float("inf"),
                           absolute: bool = True,
                           first_start_sec: Optional[float] = None
                           ) -> List["SequentialRecord"]:
        '''Head-to-tail sequential read for one catalog slice.

        Standalone file slices are read with the untouched
        :class:`hdrh.log.HistogramLogReader` through a line-counting wrapper
        so original line numbers/offsets are reported.  Byte-archive ranges
        are covered by the port-compatible whole-slice scan (the same grammar
        and state machine as the reader).
        '''
        source = self.sources[slice_id]
        anchor = first_start_sec
        if anchor is None:
            anchor = self.catalog.entries[slice_id].first_start_time_sec
        if isinstance(source, PathSliceSource):
            return sequential_truth(source.path, range_start_sec, range_end_sec,
                                    absolute, first_start_sec=anchor)
        entry = self.catalog.entries[slice_id]
        whole = Checkpoint(line_number=1, byte_offset=0, state=ParseState(),
                           end_line_number=entry.line_count + 1)
        stats = QueryStats()
        window = TimeWindow(range_start_sec, range_end_sec)
        hits = self._scan_segment(source, entry, whole,
                                  self.catalog.version(), window, absolute, stats)
        return [SequentialRecord(slice_id=slice_id, line_number=h.line_number,
                                 byte_offset=h.byte_offset,
                                 abs_start_sec=h.abs_start_sec,
                                 abs_end_sec=h.abs_end_sec,
                                 rel_start_sec=h.rel_start_sec,
                                 rel_end_sec=h.rel_end_sec,
                                 base_time_sec=h.base_time_sec,
                                 histogram=h.histogram) for h in hits]


def _range_matches_window(range_tuple: Optional[Tuple[float, float]],
                         shift: float, window: TimeWindow) -> bool:
    if range_tuple is None:
        return False
    lo = range_tuple[0] + shift
    hi = range_tuple[1] + shift
    # Start-coordinate ranges overlap the inclusive query window.
    return hi >= window.start_sec and lo <= window.end_sec


@dataclass
class SequentialRecord:
    '''One record produced by a plain head-to-tail sequential read.'''

    slice_id: str
    line_number: int
    byte_offset: int
    abs_start_sec: float
    abs_end_sec: float
    rel_start_sec: float
    rel_end_sec: float
    base_time_sec: float
    histogram: HdrHistogram


class _TrackedTextFile:
    '''Text-readline wrapper over a binary file that tracks the 1-based line
    number and the byte offset of the line most recently returned.'''

    def __init__(self, path: str):
        self._binary = open(path, "rb")  # pylint: disable=consider-using-with
        self.line_number = 0
        self.line_start_offset = 0

    def readline(self) -> str:
        self.line_start_offset = self._binary.tell()
        raw = self._binary.readline()
        if raw:
            self.line_number += 1
        return raw.decode("utf-8")

    def close(self) -> None:
        self._binary.close()

    def __enter__(self) -> "_TrackedTextFile":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def sequential_truth(path: str,
                     range_start_sec: float = 0.0,
                     range_end_sec: float = float("inf"),
                     absolute: bool = True,
                     first_start_sec: Optional[float] = None) -> List[SequentialRecord]:
    '''Read a standalone log from its head with the real HistogramLogReader.

    Returns one :class:`SequentialRecord` per returned interval with the
    original 1-based line number and byte offset.  Relative coordinates are
    anchored at ``first_start_sec`` when supplied (the archive's fixed first
    explicit StartTime); otherwise the reader's own latest StartTime is used.
    '''
    from hdrh.log import HistogramLogReader

    reference = HdrHistogram(1, 10_000_000, 3)
    reader = HistogramLogReader(path, reference)
    tracker = _TrackedTextFile(path)
    reader.input_file.close()
    reader.input_file = tracker  # type: ignore[assignment]
    lo = 0.0 if range_start_sec == float("-inf") else range_start_sec
    hi = sys_maxsize() if range_end_sec == float("inf") else range_end_sec
    records: List[SequentialRecord] = []
    try:
        while True:
            histogram = reader.get_next_interval_histogram(
                range_start_time_sec=lo,
                range_end_time_sec=hi,
                absolute=absolute)
            if histogram is None:
                break
            abs_start = histogram.get_start_time_stamp() / 1000.0
            abs_end = histogram.get_end_time_stamp() / 1000.0
            anchor = first_start_sec if first_start_sec is not None \
                else reader.get_start_time_sec()
            records.append(SequentialRecord(
                slice_id=os.path.basename(path),
                line_number=tracker.line_number,
                byte_offset=tracker.line_start_offset,
                abs_start_sec=abs_start,
                abs_end_sec=abs_end,
                rel_start_sec=abs_start - anchor,
                rel_end_sec=abs_end - anchor,
                base_time_sec=reader.base_time_sec,
                histogram=histogram,
            ))
    finally:
        reader.close()
        tracker.close()
    return records


def sys_maxsize() -> float:
    import sys
    return float(sys.maxsize)


# ---------------------------------------------------------------------------
# Convenience module-level API
# ---------------------------------------------------------------------------

def query_log_files(paths: Sequence[str],
                    range_start_sec: float,
                    range_end_sec: float,
                    *,
                    absolute: bool = True,
                    slice_ids: Optional[Sequence[str]] = None,
                    checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE) -> QueryResult:
    '''Build a temporary archive over standalone log files and query it.'''
    archive = LogArchive.from_log_files(paths, slice_ids=slice_ids,
                                        checkpoint_stride=checkpoint_stride)
    return archive.query(range_start_sec, range_end_sec, absolute=absolute)


# ---------------------------------------------------------------------------
# CLI: python -m hdrh.archive query <slice-or-archive> <lo> <hi> [--relative]
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Query HdrHistogram log slices/archives")
    sub = parser.add_subparsers(dest="command", required=True)
    q = sub.add_parser("query", help="query an absolute/relative start window")
    q.add_argument("path", help="a .log file, a directory of .log files, or a byte archive")
    q.add_argument("lo", type=float)
    q.add_argument("hi", type=float)
    q.add_argument("--relative", action="store_true",
                   help="interpret the window relative to each slice first StartTime")
    q.add_argument("--stride", type=int, default=DEFAULT_CHECKPOINT_STRIDE)
    args = parser.parse_args(argv)

    path = args.path
    if os.path.isdir(path):
        archive = LogArchive.open_directory(path, checkpoint_stride=args.stride)
    elif path.endswith(".bin") or os.path.exists(LogArchive.sidecar_path_for(path)):
        archive = LogArchive.open_byte_archive(path)
    else:
        archive = LogArchive.from_log_files([path], checkpoint_stride=args.stride)

    result = archive.query(args.lo, args.hi, absolute=not args.relative)
    print("version=%s hits=%d lines_scanned=%d payloads_decoded=%d" %
          (result.version_id, len(result.hits),
           result.stats.lines_scanned, result.stats.payloads_decoded))
    for hit in result.hits:
        print("slice=%s line=%d abs=[%.6f,%.6f) rel=[%.6f,%.6f) base=%.6f(%s) "
              "count=%d max=%d token=%s..." %
              (hit.slice_id, hit.line_number,
               hit.abs_start_sec, hit.abs_end_sec,
               hit.rel_start_sec, hit.rel_end_sec,
               hit.base_time_sec, hit.base_source,
               hit.histogram.total_count, hit.histogram.get_max_value(),
               (hit.token or "")[:24]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# Public aliases (task vocabulary / alternative entry-point names)
# ---------------------------------------------------------------------------

__all__ = [
    "TimeWindow",
    "SliceIdentity",
    "ParseState",
    "HeaderEvent",
    "Checkpoint",
    "SliceCatalogEntry",
    "CatalogVersion",
    "Catalog",
    "ArchiveError",
    "CatalogVersionError",
    "SliceIdentityMismatch",
    "ReceiptVerificationError",
    "sign_claims",
    "verify_token",
    "sign_catalog_version",
    "verify_catalog_version",
    "SliceSource",
    "PathSliceSource",
    "RangeSliceSource",
    "prescan_stream",
    "prescan_path",
    "ArchiveHit",
    "QueryStats",
    "QueryResult",
    "RoutingPlan",
    "CheckpointCache",
    "LogArchive",
    "SequentialRecord",
    "sequential_truth",
    "query_log_files",
    "main",
    "Archive",
    "HdrLogArchive",
    "ArchiveCatalog",
    "LogCatalog",
    "SliceInfo",
    "CheckpointInfo",
    "ArchiveRecord",
    "ReceiptRecord",
    "open_archive",
]

#: The archive engine under the shorter task-domain name.
Archive = LogArchive
HdrLogArchive = LogArchive

#: The versioned directory of slice metadata/corrections.
ArchiveCatalog = Catalog
LogCatalog = Catalog

#: Metadata / checkpoint aliases.
SliceInfo = SliceCatalogEntry
CheckpointInfo = Checkpoint

#: A hit record carries its signed receipt token and reopen logic.
ArchiveRecord = ArchiveHit
ReceiptRecord = ArchiveHit


def open_archive(path: str,
                 receipt_key: Optional[bytes] = None,
                 checkpoint_stride: int = DEFAULT_CHECKPOINT_STRIDE) -> LogArchive:
    '''Open a slice ``.log`` file, a directory of logs, or a byte archive.'''
    if os.path.isdir(path):
        return LogArchive.open_directory(path, checkpoint_stride=checkpoint_stride,
                                         receipt_key=receipt_key)
    if path.endswith(".bin") or os.path.exists(LogArchive.sidecar_path_for(path)):
        return LogArchive.open_byte_archive(path, receipt_key=receipt_key)
    return LogArchive.from_log_files([path], checkpoint_stride=checkpoint_stride,
                                     receipt_key=receipt_key)
