#!/usr/bin/env python3
"""sample_query.py -- forensic entry-to-leaf tracing over sampled stacks.

The stock gprof2dot merges every sample into one call graph.  A reachable path
in that merged graph can be assembled from frames of *different* threads or
different time windows, and a symbol can occur several times inside one
recursive stack.  This tool keeps every raw sample as the unit of truth and
answers, for a query that simultaneously constrains the sampling time window,
the thread and the concrete entry call:

    which real sample reached which sampling leaf,
    along the contiguous entry -> leaf fragment of that one stack?

It exports the filtered, de-duplicated *real samples* in stackcollapse format
(one line per original sample with its original weight) so the unmodified
``gprof2dot.py -f collapse`` accepts them and derives the graph with the
original sampling caliber.

Canonical raw input is JSON Lines (``.jsonl``), one sample per line::

    {"id": "s-0001", "ts": 1733700000.125, "thread": "T1",
     "comm": "worker", "tid": 101, "weight": 1,
     "stack": ["app::main", "app::entry", "svc::work", "leaf::hot"]}

``stack`` is ordered root -> leaf (the last frame is the sampled leaf).
Supported aliases: timestamp/time/t; thread/thread_id; count/samples/n;
sample_id; ``stack`` may also be a ``";"``-joined string.

Perf ``perf script`` text and stackcollapse text are also accepted
(``--format perf|collapse|jsonl|auto``).  Perf callchains are stored leaf
first by perf and are reversed internally to root -> leaf.  Perf samples keep
the upstream gprof2dot caliber of one sample event per record (the period
number in some headers is not treated as weight).

Performance model
-----------------
The first ``build``/``query`` parses the raw input once into a compact index
(uint32 frame dictionary ids, flat frame arrays, per-sample metadata arrays
and per-symbol posting lists).  The index can be persisted as a small binary
file and re-opened with ``mmap``; subsequent window/thread switches only
touch the posting list of the entry and the rows that survive the filters.
The ``bench`` subcommand measures the required ratio against a full
re-parse and the index footprint.

Stdlib only; Python >= 3.8.
"""

from __future__ import annotations

import argparse
import array
import fnmatch
import gc
import json
import mmap
import os
import random
import re
import resource
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

TS_NONE = -(1 << 63)
U32_NONE = 0xFFFFFFFF
INDEX_MAGIC = b"SQIIDX01"
INDEX_VERSION = 1
MEBIBYTE = 1024 * 1024


# ---------------------------------------------------------------------------
# Time parsing
# ---------------------------------------------------------------------------

def parse_time_value(value) -> Optional[int]:
    """Parse a time bound to microseconds on the same scale as record ts.

    Numeric values are seconds (float allowed) and are multiplied by 1e6.
    ISO-8601 strings are parsed as wall-clock epoch microseconds.  ``None``
    and empty strings yield ``None`` (no bound).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid time value: %r" % (value,))
    if isinstance(value, (int, float)):
        return int(round(float(value) * 1_000_000))
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(round(float(text) * 1_000_000))
    except ValueError:
        pass
    from datetime import datetime, timezone

    iso = text
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError("cannot parse time bound %r: %s" % (value, exc))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
        return int(dt.timestamp() * 1_000_000)
    return int(dt.timestamp() * 1_000_000)


def format_ts(ts_us: Optional[int]) -> Optional[float]:
    if ts_us is None or ts_us == TS_NONE:
        return None
    return ts_us / 1_000_000.0


# ---------------------------------------------------------------------------
# Sample record and input readers
# ---------------------------------------------------------------------------

@dataclass
class Sample:
    stack: List[str]                 # root -> leaf
    source: str
    line: int                        # 1-based source line of the record
    ts_us: Optional[int] = None
    thread: Optional[str] = None     # primary thread key (e.g. "T1")
    comm: Optional[str] = None
    tid: Optional[int] = None
    weight: int = 1                  # original sampling weight/count
    sample_id: Optional[str] = None


def _first_key(obj: dict, keys: Sequence[str]):
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def _normalize_stack(raw) -> List[str]:
    if isinstance(raw, str):
        frames = raw.split(";")
    elif isinstance(raw, (list, tuple)):
        frames = [str(frame) for frame in raw]
    else:
        raise ValueError("stack must be a list or ';'-joined string")
    frames = [frame for frame in (str(f).strip() for f in frames) if frame]
    if not frames:
        raise ValueError("empty stack")
    return frames


def iter_jsonl(path: str) -> Iterator[Sample]:
    with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError("%s:%d: invalid JSON: %s" % (path, lineno, exc))
            if not isinstance(obj, dict):
                raise ValueError("%s:%d: JSON record must be an object" % (path, lineno))
            stack_raw = _first_key(obj, ("stack", "frames", "callchain", "call_stack"))
            if stack_raw is None:
                raise ValueError("%s:%d: missing stack" % (path, lineno))
            stack = _normalize_stack(stack_raw)

            ts_raw = _first_key(obj, ("ts", "timestamp", "time", "t", "sample_time"))
            ts_us = parse_time_value(ts_raw) if ts_raw is not None else None

            thread = _first_key(obj, ("thread", "thread_id", "thread_name", "tid_name"))
            thread = str(thread) if thread is not None else None
            comm_raw = _first_key(obj, ("comm", "process", "proc"))
            comm = str(comm_raw) if comm_raw is not None else None
            tid_raw = _first_key(obj, ("tid", "os_tid", "kernel_tid"))
            tid = int(tid_raw) if tid_raw is not None else None
            weight_raw = _first_key(obj, ("weight", "count", "samples", "n", "value", "period"))
            weight = int(weight_raw) if weight_raw is not None else 1
            if weight < 0:
                raise ValueError("%s:%d: negative weight" % (path, lineno))
            sample_id = _first_key(obj, ("id", "sample_id", "uid", "event_id"))
            sample_id = str(sample_id) if sample_id is not None else None

            yield Sample(
                stack=stack,
                source=path,
                line=lineno,
                ts_us=ts_us,
                thread=thread,
                comm=comm,
                tid=tid,
                weight=weight,
                sample_id=sample_id,
            )


_COLLAPSE_RE = re.compile(r"^(.*) (?P<count>\d+)\s*$")


def iter_collapse(path: str) -> Iterator[Sample]:
    with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\n").rstrip("\r")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = _COLLAPSE_RE.match(line)
            if not match:
                raise ValueError("%s:%d: not a stackcollapse line" % (path, lineno))
            stack = _normalize_stack(match.group(1))
            yield Sample(
                stack=stack,
                source=path,
                line=lineno,
                weight=int(match.group("count")),
            )


# Perf script grammar, aligned with gprof2dot.PerfParser but header-aware.
# Headers come in two observed shapes:
#   modern:  comm pid/tid [cpu] timestamp: [period] event:
#   legacy:  comm pid event:            (e.g. old xwax fixtures, no timestamp)
PERF_HEADER_RE = re.compile(
    r"^\s*(?P<comm>\S+)\s+"
    r"(?P<pid>\d+)(?:/(?P<tid>\d+))?"
    r"(?P<rest>.*\S)?\s*$"
)
PERF_TS_RE = re.compile(r"(?P<ts>\d+(?:\.\d+)?)\s*:")
PERF_FRAME_RE = re.compile(
    r"^\s+(?P<address>[0-9a-fA-F]+)\s+(?P<symbol>.*?)\s*"
    r"(?:\((?P<module>.*)\))?\s*$"
)
ADDR_SUFFIX_RE = re.compile(r"\+0x[0-9a-fA-F]+$")


def parse_perf_header(line: str):
    """Return (header match, timestamp text or None) for a perf event header."""
    match = PERF_HEADER_RE.match(line)
    if match is None:
        return None
    rest = match.group("rest") or ""
    timestamp = None
    ts_match = PERF_TS_RE.search(rest)
    if ts_match is not None:
        timestamp = ts_match.group("ts")
    return match, timestamp


def _perf_frame_name(match: re.Match) -> str:
    name = match.group("symbol") or ""
    name = ADDR_SUFFIX_RE.sub("", name).strip()
    if not name or name == "[unknown]":
        name = match.group("address")
    module = match.group("module")
    if module:
        # Keep the same identity convention as gprof2dot (name:module) while
        # exposing the bare symbol through the frame name used for matching.
        return name
    return name


def iter_perf(path: str) -> Iterator[Sample]:
    """Parse ``perf script`` output.

    Frames are emitted by perf from the sampled leaf towards the root; the
    yielded ``Sample.stack`` is reversed to root -> leaf.  Each event is one
    sample with weight 1, matching the upstream PerfParser caliber.  Both
    modern timestamped headers and legacy ``comm pid event:`` headers are
    accepted.
    """
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()

    header_match: Optional[re.Match] = None
    header_ts: Optional[str] = None
    header_lineno = 0
    leaf_first: List[str] = []

    def emit() -> Optional[Sample]:
        nonlocal header_match, header_ts, header_lineno, leaf_first
        if header_match is None or not leaf_first:
            header_match = None
            header_ts = None
            leaf_first = []
            return None
        h = header_match
        stack = list(reversed(leaf_first))
        tid_text = h.group("tid") or h.group("pid")
        sample = Sample(
            stack=stack,
            source=path,
            line=header_lineno,
            ts_us=parse_time_value(header_ts) if header_ts is not None else None,
            thread=h.group("comm"),
            comm=h.group("comm"),
            tid=int(tid_text) if tid_text else None,
            weight=1,
        )
        header_match = None
        header_ts = None
        header_lineno = 0
        leaf_first = []
        return sample

    def start_header(line: str, lineno: int) -> bool:
        nonlocal header_match, header_ts, header_lineno, leaf_first
        parsed = parse_perf_header(line)
        if parsed is None:
            return False
        header_match, header_ts = parsed
        header_lineno = lineno
        leaf_first = []
        return True

    for lineno, raw in enumerate(lines, start=1):
        line = raw.rstrip("\n").rstrip("\r")
        if line.lstrip().startswith("#"):
            continue
        if header_match is None:
            if not start_header(line, lineno) and line.strip():
                # Unknown preamble line; ignore until a header appears.
                continue
        else:
            fmatch = PERF_FRAME_RE.match(line)
            if fmatch and line[:1] in (" ", "\t"):
                leaf_first.append(_perf_frame_name(fmatch))
            elif not line.strip():
                sample = emit()
                if sample is not None:
                    yield sample
            else:
                # A non-frame, non-blank line closes the current event and
                # may itself be the next header.
                sample = emit()
                if sample is not None:
                    yield sample
                start_header(line, lineno)
    sample = emit()
    if sample is not None:
        yield sample


def sniff_format(path: str) -> str:
    name = Path(path).name.lower()
    if name.endswith((".jsonl", ".json", ".ndjson")):
        return "jsonl"
    if name.endswith((".collapse", ".collapsed", ".flame", ".folded")):
        return "collapse"
    if name.endswith((".perf", ".perfscript")):
        return "perf"
    if name.endswith((".sqi",)):
        return "index"
    # Content sniff for .txt/.log/.out and extension-less files.
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            head = [next(handle, "") for _ in range(60)]
    except OSError:
        return "jsonl"
    saw_header = False
    saw_frame = False
    saw_collapse = False
    for line in head:
        if PERF_HEADER_RE.match(line):
            saw_header = True
        if PERF_FRAME_RE.match(line) and line[:1] in (" ", "\t"):
            saw_frame = True
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and _COLLAPSE_RE.match(line):
            stack_part = _COLLAPSE_RE.match(line).group(1)
            if ";" in stack_part:
                saw_collapse = True
    if saw_header and saw_frame:
        return "perf"
    if saw_collapse:
        return "collapse"
    return "jsonl"


def iter_samples(path: str, fmt: str = "auto") -> Iterator[Sample]:
    if fmt == "auto":
        fmt = sniff_format(path)
    if fmt == "jsonl":
        yield from iter_jsonl(path)
    elif fmt == "collapse":
        yield from iter_collapse(path)
    elif fmt == "perf":
        yield from iter_perf(path)
    else:
        raise ValueError("unsupported input format: %r" % (fmt,))


# ---------------------------------------------------------------------------
# Filter specification
# ---------------------------------------------------------------------------

@dataclass
class FilterSpec:
    time_min: Optional[int] = None          # microseconds, inclusive
    time_max: Optional[int] = None
    threads: List[str] = field(default_factory=list)
    entries: List[str] = field(default_factory=list)
    entry_match: str = "glob"               # glob | regex | exact
    entry_mode: str = "outermost"           # outermost | innermost | all

    def __post_init__(self) -> None:
        if isinstance(self.threads, str):
            self.threads = [self.threads]
        if isinstance(self.entries, str):
            self.entries = [self.entries]

    def validate(self) -> None:
        if self.entry_match not in ("glob", "regex", "exact"):
            raise ValueError("entry_match must be glob|regex|exact")
        if self.entry_mode not in ("outermost", "innermost", "all"):
            raise ValueError("entry_mode must be outermost|innermost|all")
        if self.time_min is not None and self.time_max is not None:
            if self.time_min > self.time_max:
                raise ValueError("time_min > time_max")

    @classmethod
    def from_dict(cls, obj: dict) -> "FilterSpec":
        def pick(*keys):
            for key in keys:
                if key in obj and obj[key] is not None:
                    return obj[key]
            return None

        threads = pick("threads", "thread")
        if isinstance(threads, str):
            threads = [threads]
        entries = pick("entries", "entry")
        if isinstance(entries, str):
            entries = [entries]
        tmin = pick("time_min", "time_start", "from", "tmin", "start")
        tmax = pick("time_max", "time_end", "to", "tmax", "end")
        return cls(
            time_min=parse_time_value(tmin) if tmin is not None else None,
            time_max=parse_time_value(tmax) if tmax is not None else None,
            threads=[str(t) for t in (threads or [])],
            entries=[str(e) for e in (entries or [])],
            entry_match=str(pick("entry_match", "match") or "glob"),
            entry_mode=str(pick("entry_mode", "occurrence") or "outermost"),
        )

    def to_dict(self) -> dict:
        return {
            "time_min": format_ts(self.time_min),
            "time_max": format_ts(self.time_max),
            "threads": list(self.threads),
            "entries": list(self.entries),
            "entry_match": self.entry_match,
            "entry_mode": self.entry_mode,
        }


# ---------------------------------------------------------------------------
# Compact index
# ---------------------------------------------------------------------------

class Index:
    """Dictionary-encoded stack index with compact columnar arrays."""

    def __init__(self):
        self.symbols: List[str] = []
        self.sym_id: Dict[str, int] = {}
        self.thread_names: List[str] = []
        self.thread_id: Dict[str, int] = {}
        self.paths: List[str] = []
        self.path_id: Dict[str, int] = {}

        self.n = 0
        self.has_ids = False
        self.frames = array.array("I")          # flat root->leaf frame ids
        self.starts = array.array("I", [0])     # length n+1
        self.ts = array.array("q")              # microseconds or TS_NONE
        self.tid = array.array("I")            # U32_NONE if absent
        self.thread = array.array("I")         # thread name id or U32_NONE
        # Weights are original sample counts.  Most streams use small weights
        # (one per event); keep them in 32-bit and promote to 64-bit only if
        # a record actually exceeds uint32 range.
        self.weight = array.array("I")
        self.line = array.array("I")
        self.path = array.array("I")
        self.id_start = array.array("I", [0])  # into id_blob, length n+1
        self.id_blob = bytearray()

        self.postings: Dict[int, array.array] = {}  # symbol id -> sorted sample ordinals

        self.ts_min: Optional[int] = None
        self.ts_max: Optional[int] = None
        self.index_path: Optional[str] = None
        self.mmap_obj: Optional[mmap.mmap] = None
        self._file_handle = None
        self._candidate_cache: Dict[Tuple, list] = {}

    # -- construction -------------------------------------------------------

    def intern_symbol(self, name: str) -> int:
        fid = self.sym_id.get(name)
        if fid is None:
            fid = len(self.symbols)
            self.symbols.append(name)
            self.sym_id[name] = fid
        return fid

    def intern_thread(self, name: Optional[str]) -> int:
        if name is None:
            return U32_NONE
        tid = self.thread_id.get(name)
        if tid is None:
            tid = len(self.thread_names)
            self.thread_names.append(name)
            self.thread_id[name] = tid
        return tid

    def intern_path(self, path: str) -> int:
        pid = self.path_id.get(path)
        if pid is None:
            pid = len(self.paths)
            self.paths.append(path)
            self.path_id[path] = pid
        return pid

    def add(self, sample: Sample) -> None:
        ordinal = self.n
        frame_ids = [self.intern_symbol(name) for name in sample.stack]
        self.frames.extend(frame_ids)
        self.starts.append(len(self.frames))

        if sample.ts_us is None:
            self.ts.append(TS_NONE)
        else:
            self.ts.append(sample.ts_us)
            if self.ts_min is None or sample.ts_us < self.ts_min:
                self.ts_min = sample.ts_us
            if self.ts_max is None or sample.ts_us > self.ts_max:
                self.ts_max = sample.ts_us

        tid_value = U32_NONE if sample.tid is None else (sample.tid & 0xFFFFFFFF)
        self.tid.append(tid_value)

        thread_key = sample.thread
        if thread_key is None and sample.comm is not None:
            thread_key = sample.comm
        self.thread.append(self.intern_thread(thread_key))

        weight = max(0, int(sample.weight))
        if weight > U32_NONE and self.weight.typecode == "I":
            promoted = array.array("Q", self.weight)
            self.weight = promoted
        self.weight.append(weight if self.weight.typecode == "Q" else (weight & U32_NONE))
        self.line.append(sample.line & 0xFFFFFFFF)
        self.path.append(self.intern_path(sample.source))

        if sample.sample_id is not None:
            self.has_ids = True
            encoded = sample.sample_id.encode("utf-8")
            self.id_blob.extend(encoded)
        self.id_start.append(len(self.id_blob) & 0xFFFFFFFF)

        # One posting entry per (sample, distinct frame symbol).  Posting
        # lists are appended in ordinal order and each ordinal appears once
        # per symbol even when the symbol recurs inside the stack.
        for fid in set(frame_ids):
            posting = self.postings.get(fid)
            if posting is None:
                posting = array.array("I")
                self.postings[fid] = posting
            posting.append(ordinal)

        self.n += 1

    @classmethod
    def build(cls, samples: Iterable[Sample]) -> "Index":
        index = cls()
        for sample in samples:
            index.add(sample)
        return index

    # -- identity / provenance ---------------------------------------------

    def sample_id(self, ordinal: int) -> Optional[str]:
        if not self.has_ids:
            return None
        start = self.id_start[ordinal]
        end = self.id_start[ordinal + 1]
        if end <= start:
            return None
        raw = bytes(self.id_blob[start:end])
        return raw.decode("utf-8", errors="replace")

    def sample_key(self, ordinal: int) -> str:
        explicit = self.sample_id(ordinal)
        if explicit is not None:
            return "id:" + explicit
        path = self.paths[self.path[ordinal]]
        return "%s:%d#%d" % (path, self.line[ordinal], ordinal + 1)

    def nbytes(self) -> int:
        if self.index_path is not None and self.mmap_obj is not None:
            try:
                return os.path.getsize(self.index_path)
            except OSError:
                pass
        total = len(self.id_blob)
        for arr in (self.frames, self.starts, self.ts, self.tid, self.thread,
                    self.weight, self.line, self.path, self.id_start):
            total += len(arr) * arr.itemsize
        for posting in self.postings.values():
            total += len(posting) * posting.itemsize
        for table in (self.symbols, self.thread_names, self.paths):
            total += sum(len(name.encode("utf-8")) for name in table)
        return total

    # -- serialization (mmap friendly little-endian container) --------------

    def save(self, path: str) -> None:
        """Write the compact container.

        Layout: magic(8) + footer offset u64(8) + aligned sections +
        footer (u64 header length + JSON directory).  Offsets in the footer
        are absolute, so the directory can describe sections written before
        it without reserving a fixed header size.
        """
        header: dict = {
            "magic": INDEX_MAGIC.decode("ascii"),
            "version": INDEX_VERSION,
            "n": self.n,
            "has_ids": self.has_ids,
            "ts_min": self.ts_min,
            "ts_max": self.ts_max,
            "symbols": self.symbols,
            "threads": self.thread_names,
            "paths": self.paths,
            "arrays": {},
            "postings": {},
            "id_blob": None,
        }
        with open(path, "wb") as handle:
            handle.write(INDEX_MAGIC)
            handle.write(struct.pack("<Q", 0))  # footer offset, patched later

            def align8():
                pos = handle.tell()
                pad = (-pos) & 7
                if pad:
                    handle.write(b"\0" * pad)
                return handle.tell()

            def write_array(name: str, arr: array.array) -> None:
                off = align8()
                arr.tofile(handle)
                header["arrays"][name] = [off, len(arr), arr.typecode]

            write_array("starts", self.starts)
            write_array("ts", self.ts)
            write_array("tid", self.tid)
            write_array("thread", self.thread)
            write_array("weight", self.weight)
            write_array("line", self.line)
            write_array("path", self.path)
            if self.has_ids:
                write_array("id_start", self.id_start)
            write_array("frames", self.frames)

            if self.has_ids:
                id_off = align8()
                handle.write(bytes(self.id_blob))
                header["id_blob"] = [id_off, len(self.id_blob)]

            for fid, posting in self.postings.items():
                off = align8()
                posting.tofile(handle)
                header["postings"][str(fid)] = [off, len(posting)]

            footer_pos = align8()
            header_bytes = json.dumps(header, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8")
            handle.write(struct.pack("<Q", len(header_bytes)))
            handle.write(header_bytes)
            handle.seek(8)
            handle.write(struct.pack("<Q", footer_pos))

    @classmethod
    def open(cls, path: str) -> "Index":
        with open(path, "rb") as handle:
            magic = handle.read(8)
            if magic != INDEX_MAGIC:
                raise ValueError("%s: not a sample_query index" % path)
            (footer_pos,) = struct.unpack("<Q", handle.read(8))
            handle.seek(footer_pos)
            (header_len,) = struct.unpack("<Q", handle.read(8))
            header = json.loads(handle.read(header_len).decode("utf-8"))
        if header.get("version") != INDEX_VERSION:
            raise ValueError("%s: unsupported index version" % path)

        index = cls()
        index.index_path = path
        index.n = header["n"]
        index.ts_min = header.get("ts_min")
        index.ts_max = header.get("ts_max")
        index.symbols = list(header["symbols"])
        index.sym_id = {name: fid for fid, name in enumerate(index.symbols)}
        index.thread_names = list(header["threads"])
        index.thread_id = {name: tid for tid, name in enumerate(index.thread_names)}
        index.paths = list(header["paths"])
        index.path_id = {name: pid for pid, name in enumerate(index.paths)}

        file_handle = open(path, "rb")
        index._file_handle = file_handle
        mm = mmap.mmap(file_handle.fileno(), 0, access=mmap.ACCESS_READ)
        index.mmap_obj = mm
        base = memoryview(mm)

        def view_typed(spec):
            off, count = spec[0], spec[1]
            typecode = spec[2] if len(spec) > 2 else "I"
            itemsize = struct.calcsize("=" + typecode)
            return base[off:off + count * itemsize].cast(typecode)

        arrays = header["arrays"]
        index.has_ids = bool(header.get("has_ids", "id_start" in arrays))
        index.starts = view_typed(arrays["starts"])
        index.ts = view_typed(arrays["ts"])
        index.tid = view_typed(arrays["tid"])
        index.thread = view_typed(arrays["thread"])
        index.weight = view_typed(arrays["weight"])
        index.line = view_typed(arrays["line"])
        index.path = view_typed(arrays["path"])
        index.id_start = view_typed(arrays["id_start"]) if "id_start" in arrays else array.array("I", [0])
        index.frames = view_typed(arrays["frames"])

        id_spec = header.get("id_blob")
        if id_spec and id_spec[1]:
            off, length = id_spec[0], id_spec[1]
            index.id_blob = bytes(base[off:off + length])
        else:
            index.id_blob = bytearray()

        index.postings = {}
        for fid_text, spec in header["postings"].items():
            index.postings[int(fid_text)] = view_typed(spec)

        return index

    def close(self) -> None:
        if self.mmap_obj is not None:
            # Drop every memoryview export of the mapping before closing it.
            self._candidate_cache.clear()
            self.postings.clear()
            for name in ("starts", "ts", "tid", "thread", "weight", "line",
                         "path", "id_start", "frames"):
                setattr(self, name, None)
            self.mmap_obj.close()
            self.mmap_obj = None
        if self._file_handle is not None:
            self._file_handle.close()
            self._file_handle = None

    # -- query --------------------------------------------------------------

    def _resolve_entry_ids(self, spec: FilterSpec) -> set:
        ids = set()
        for pattern in spec.entries:
            if spec.entry_match == "exact":
                fid = self.sym_id.get(pattern)
                if fid is not None:
                    ids.add(fid)
            elif spec.entry_match == "glob":
                for name, fid in self.sym_id.items():
                    if fnmatch.fnmatchcase(name, pattern):
                        ids.add(fid)
            else:
                regex = re.compile(pattern)
                for name, fid in self.sym_id.items():
                    if regex.search(name):
                        ids.add(fid)
        return ids

    def _thread_matcher(self, threads: Sequence[str]):
        numeric_tids = {int(p) for p in threads if p.isdigit()}
        globs = list(threads)

        def matches(ordinal: int) -> bool:
            if not threads:
                return True
            tid = self.tid[ordinal]
            if tid != U32_NONE and tid in numeric_tids:
                return True
            thread_id = self.thread[ordinal]
            if thread_id != U32_NONE:
                label = self.thread_names[thread_id]
                for pattern in globs:
                    if fnmatch.fnmatchcase(label, pattern):
                        return True
            return False

        return matches

    def _candidate_ordinals(self, entry_ids: set, cache_key: Tuple) -> Sequence[int]:
        if cache_key in self._candidate_cache:
            return self._candidate_cache[cache_key]
        if not entry_ids:
            result: Sequence[int] = range(self.n)
        else:
            posting_lists = [self.postings[fid] for fid in entry_ids if fid in self.postings]
            if not posting_lists:
                result = []
            elif len(posting_lists) == 1:
                # Sorted unique ordinals; array and mmap memoryview both
                # support direct iteration/indexing without copying.
                result = posting_lists[0]
            else:
                union = set()
                for posting in posting_lists:
                    union.update(posting)
                result = sorted(union)
        if len(self._candidate_cache) < 16:
            self._candidate_cache[cache_key] = result
        return result

    def query(self, spec: FilterSpec) -> "QueryResult":
        spec.validate()
        started = time.perf_counter()
        entry_ids = self._resolve_entry_ids(spec) if spec.entries else set()
        thread_ok = self._thread_matcher(spec.threads)

        cache_key = (
            tuple(sorted(entry_ids)),
            tuple(spec.threads),
            spec.entry_match,
        )
        candidates = self._candidate_ordinals(entry_ids, cache_key)

        rows: List[dict] = []
        matched: List[int] = []
        total_weight = 0
        by_thread: Dict[str, int] = {}

        for ordinal in candidates:
            ts_value = self.ts[ordinal]
            if spec.time_min is not None:
                if ts_value == TS_NONE or ts_value < spec.time_min:
                    continue
            if spec.time_max is not None:
                if ts_value == TS_NONE or ts_value > spec.time_max:
                    continue
            if not thread_ok(ordinal):
                continue

            matched.append(ordinal)
            weight = int(self.weight[ordinal])
            total_weight += weight
            thread_id = self.thread[ordinal]
            thread_label = self.thread_names[thread_id] if thread_id != U32_NONE else None
            if thread_label is not None:
                by_thread[thread_label] = by_thread.get(thread_label, 0) + 1

            start = self.starts[ordinal]
            end = self.starts[ordinal + 1]
            stack_ids = [self.frames[pos] for pos in range(start, end)]
            stack_names = [self.symbols[fid] for fid in stack_ids]

            if entry_ids:
                positions = [p for p, fid in enumerate(stack_ids) if fid in entry_ids]
                if not positions:
                    # Posting lists guarantee containment, but keep the check
                    # authoritative for mmap/view edge cases.
                    matched.pop()
                    total_weight -= weight
                    if thread_label is not None:
                        by_thread[thread_label] -= 1
                        if by_thread[thread_label] == 0:
                            del by_thread[thread_label]
                    continue
                if spec.entry_mode == "outermost":
                    chosen = [positions[0]]
                elif spec.entry_mode == "innermost":
                    chosen = [positions[-1]]
                else:
                    chosen = positions
            else:
                chosen = [0]
                positions = [0]

            explicit_id = self.sample_id(ordinal)
            source = self.paths[self.path[ordinal]]
            line = int(self.line[ordinal])
            tid_value = self.tid[ordinal]
            comm = thread_label if thread_label is not None and tid_value != U32_NONE else None

            for occurrence_index, pos in enumerate(chosen, start=1):
                segment_names = stack_names[pos:]
                row = {
                    "segment_id": "seg-%06d" % (len(rows) + 1),
                    "sample_ordinal": ordinal,
                    "sample_id": explicit_id,
                    "sample_key": self.sample_key(ordinal),
                    "source": source,
                    "source_line": line,
                    "ts": format_ts(ts_value if ts_value != TS_NONE else None),
                    "ts_us": None if ts_value == TS_NONE else int(ts_value),
                    "thread": thread_label,
                    "tid": None if tid_value == U32_NONE else int(tid_value),
                    "weight": weight,
                    "entry": stack_names[pos] if spec.entries else None,
                    "entry_patterns": list(spec.entries),
                    "entry_match": spec.entry_match if spec.entries else None,
                    "entry_occurrence": positions.index(pos) + 1 if spec.entries else None,
                    "entry_occurrences_total": len(positions) if spec.entries else 1,
                    "entry_position": pos,
                    "entry_mode": spec.entry_mode if spec.entries else "full-stack",
                    "segment": segment_names,
                    "segment_orientation": "root-to-leaf",
                    "stack": stack_names,
                    "stack_depth": len(stack_names),
                }
                rows.append(row)

        elapsed = time.perf_counter() - started
        result = QueryResult(
            spec=spec,
            rows=rows,
            matched=matched,
            total_weight=total_weight,
            by_thread=by_thread,
            elapsed_seconds=elapsed,
            index_nbytes=self.nbytes(),
            n_records=self.n,
        )
        return result


@dataclass
class QueryResult:
    spec: FilterSpec
    rows: List[dict]
    matched: List[int]
    total_weight: int
    by_thread: Dict[str, int]
    elapsed_seconds: float
    index_nbytes: int
    n_records: int

    @property
    def matched_samples(self) -> int:
        return len(self.matched)

    @property
    def matched_segments(self) -> int:
        return len(self.rows)

    def sample_keys(self) -> List[str]:
        # Rows carry sample_key; matched ordinals map through the index only
        # via rows, so callers needing keys use rows / sweep helpers.
        seen = []
        seen_set = set()
        for row in self.rows:
            key = row["sample_key"]
            if key not in seen_set:
                seen_set.add(key)
                seen.append(key)
        return seen


# ---------------------------------------------------------------------------
# Outputs and original gprof2dot integration
# ---------------------------------------------------------------------------

def collapse_line(stack: Sequence[str], weight: int) -> str:
    safe = [frame.replace(";", ":") for frame in stack]
    return ";".join(safe) + " " + str(int(weight))


def write_trace_jsonl(path: str, rows: Sequence[dict]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
            handle.write("\n")


def write_samples_collapse(path: str, index: Index, matched: Sequence[int]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for ordinal in matched:
            start = index.starts[ordinal]
            end = index.starts[ordinal + 1]
            stack = [index.symbols[index.frames[pos]] for pos in range(start, end)]
            weight = int(index.weight[ordinal])
            handle.write(collapse_line(stack, weight) + "\n")


def write_segments_collapse(path: str, rows: Sequence[dict]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(collapse_line(row["segment"], row["weight"]) + "\n")


def gprof2dot_path() -> Path:
    return Path(__file__).resolve().parent / "gprof2dot.py"


def run_original_gprof2dot(collapse_path: str, dot_path: str,
                           python: Optional[str] = None) -> dict:
    """Run the unmodified upstream gprof2dot on a collapse export."""
    gp = gprof2dot_path()
    cmd = [python or sys.executable, str(gp), "-f", "collapse",
           "-n", "0", "-e", "0", collapse_path]
    started = time.perf_counter()
    with open(dot_path, "wb") as dot_handle:
        proc = subprocess.run(cmd, stdout=dot_handle, stderr=subprocess.PIPE)
    elapsed = time.perf_counter() - started
    stderr = proc.stderr.decode("utf-8", errors="replace")
    info = {
        "command": cmd,
        "returncode": proc.returncode,
        "elapsed_seconds": elapsed,
        "dot_path": dot_path,
        "stderr_tail": stderr[-2000:],
    }
    if proc.returncode != 0:
        raise RuntimeError("original gprof2dot failed (%d): %s" % (proc.returncode, stderr))
    return info


def maybe_render_svg(dot_path: str) -> Optional[str]:
    dot_bin = shutil.which("dot")
    if not dot_bin:
        return None
    svg_path = str(Path(dot_path).with_suffix(".svg"))
    proc = subprocess.run([dot_bin, "-Tsvg", dot_path, "-o", svg_path],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        return None
    return svg_path


def write_query_outputs(index: Index, result: QueryResult, outdir: str,
                        run_graph: bool = True, render_svg: bool = True) -> dict:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)

    trace_path = out / "trace.jsonl"
    samples_path = out / "samples.collapse"
    segments_path = out / "segments.collapse"
    samples_dot = out / "samples.dot"
    segments_dot = out / "segments.dot"
    summary_path = out / "summary.json"

    write_trace_jsonl(str(trace_path), result.rows)
    write_samples_collapse(str(samples_path), index, result.matched)
    write_segments_collapse(str(segments_path), result.rows)

    # Link each trace row to its line in the collapse exports.
    matched_position = {ordinal: i + 1 for i, ordinal in enumerate(result.matched)}
    for row in result.rows:
        row["samples_collapse_line"] = matched_position.get(row["sample_ordinal"])
    for line_no, row in enumerate(result.rows, start=1):
        row["segments_collapse_line"] = line_no
    # Rewrite trace with the line links.
    write_trace_jsonl(str(trace_path), result.rows)

    graph_info = {}
    if run_graph:
        if result.matched:
            graph_info["samples_graph"] = run_original_gprof2dot(
                str(samples_path), str(samples_dot))
            if render_svg:
                svg = maybe_render_svg(str(samples_dot))
                if svg:
                    graph_info["samples_svg"] = svg
        if result.rows:
            graph_info["segments_graph"] = run_original_gprof2dot(
                str(segments_path), str(segments_dot))
            if render_svg:
                svg = maybe_render_svg(str(segments_dot))
                if svg:
                    graph_info["segments_svg"] = svg

    summary = {
        "tool": "sample_query",
        "version": __version__,
        "input_records": result.n_records,
        "filters": result.spec.to_dict(),
        "result": {
            "matched_samples": result.matched_samples,
            "matched_segments": result.matched_segments,
            "total_weight": result.total_weight,
            "unique_sample_keys": len(result.sample_keys()),
            "counts_by_thread": result.by_thread,
        },
        "index": {
            "n_records": result.n_records,
            "index_bytes": result.index_nbytes,
            "index_mib": round(result.index_nbytes / MEBIBYTE, 3),
        },
        "timing_seconds": {"query": round(result.elapsed_seconds, 6)},
        "outputs": {
            "trace": str(trace_path),
            "samples_collapse": str(samples_path),
            "segments_collapse": str(segments_path),
            "samples_dot": str(samples_dot) if result.matched else None,
            "segments_dot": str(segments_dot) if result.rows else None,
            "summary": str(summary_path),
        },
        "graph": graph_info,
        "dedup_note": (
            "Each raw sample ordinal is counted at most once in "
            "matched_samples/total_weight/samples.collapse; trace rows in "
            "entry_mode=all may list several contiguous occurrence fragments "
            "of the same sample."
        ),
    }
    with open(summary_path, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    return summary


# ---------------------------------------------------------------------------
# Synthetic data generation and benchmark
# ---------------------------------------------------------------------------

SYMBOL_POOL = [
    "app::handle_request", "app::parse_args", "app::route",
    "svc::authenticate", "svc::authorize", "svc::parse_payload",
    "svc::validate", "svc::transform", "svc::aggregate",
    "db::connect", "db::query", "db::scan", "db::commit",
    "cache::get", "cache::set", "cache::lookup",
    "net::read", "net::write", "net::send", "net::recv",
    "rpc::call", "rpc::decode", "rpc::encode",
    "util::hash", "util::format", "util::allocate", "util::copy",
    "recur::walk", "recur::visit", "recur::fold",
]
LEAF_POOL = [
    "leaf::hot_path", "leaf::alloc", "leaf::memcpy",
    "leaf::syscall", "leaf::math", "leaf::io_wait", "leaf::lock",
]
ENTRY_SYMBOL = "app::serve_request"


def generate_jsonl(path: str, samples: int, seed: int = 20261209,
                   depth_min: int = 5, depth_max: int = 9,
                   threads: int = 16, duration: float = 100.0,
                   start_ts: float = 1733700000.0,
                   entry_prob: float = 0.5, with_ids: bool = False,
                   recursion_prob: float = 0.12) -> dict:
    rng = random.Random(seed)
    step = duration / samples if samples else 0.0
    with open(path, "w", encoding="utf-8") as handle:
        for index in range(samples):
            depth = rng.randint(depth_min, depth_max)
            stack = ["app::main"]
            if rng.random() < entry_prob:
                stack.append(ENTRY_SYMBOL)
            middle_count = max(1, depth - len(stack) - 1)
            middle = [rng.choice(SYMBOL_POOL) for _ in range(middle_count)]
            if rng.random() < recursion_prob and middle:
                recur_pos = rng.randrange(len(middle))
                repeat = rng.randint(2, 4)
                middle[recur_pos:recur_pos + 1] = ["recur::walk"] * repeat
            stack.extend(middle)
            stack.append(rng.choice(LEAF_POOL))
            # Trim/pad to the requested depth band.
            if len(stack) > depth_max + 2:
                stack = stack[:depth_max + 1] + [stack[-1]]
            thread_index = rng.randrange(threads)
            ts = start_ts + index * step + rng.uniform(-0.5, 0.5) * max(step, 1e-9)
            record = {
                "ts": round(ts, 6),
                "thread": "T%d" % thread_index,
                "comm": "worker%d" % thread_index,
                "tid": 2000 + thread_index,
                "weight": 1,
                "stack": stack,
            }
            if with_ids:
                record["id"] = "S%09d" % index
            handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False))
            handle.write("\n")
    return {
        "path": path, "samples": samples, "seed": seed,
        "depth_min": depth_min, "depth_max": depth_max,
        "threads": threads, "duration": duration,
        "entry_symbol": ENTRY_SYMBOL,
        "entry_prob": entry_prob,
    }


def time_full_reparse(path: str, fmt: str, repeats: int) -> Tuple[float, float, int]:
    """Median seconds for parse-only and parse+index-build cold paths."""
    parse_times = []
    build_times = []
    record_count = 0
    for _ in range(repeats):
        gc.collect()
        t0 = time.perf_counter()
        count = 0
        for _sample in iter_samples(path, fmt):
            count += 1
        t1 = time.perf_counter()
        index = Index.build(iter_samples(path, fmt))
        t2 = time.perf_counter()
        parse_times.append(t1 - t0)
        build_times.append(t2 - t1)
        record_count = count
        del index
        gc.collect()
    return statistics.median(parse_times), statistics.median(build_times), record_count


def tune_window_width(index: Index, spec_kwargs: dict, max_results: int,
                      span: float) -> float:
    width = max(span / 20.0, 1e-6)
    center = (index.ts_min + index.ts_max) / 2 / 1_000_000.0 if index.ts_min is not None else 0.0
    for _ in range(12):
        spec = FilterSpec(
            time_min=parse_time_value(center - width / 2),
            time_max=parse_time_value(center + width / 2),
            **spec_kwargs,
        )
        result = index.query(spec)
        if result.matched_samples <= max_results or width <= 1e-6:
            return width
        width *= max_results / max(result.matched_samples, 1) * 0.9
    return width


def run_window_sweep(index: Index, entry: str, thread: Optional[str],
                      windows: int, max_results: int) -> dict:
    if index.ts_min is None:
        span = 1.0
        centers = [float(i) for i in range(windows)]
        width = 1.0
    else:
        start = index.ts_min / 1_000_000.0
        end = index.ts_max / 1_000_000.0
        span = max(end - start, 1e-9)
        spec_kwargs = {"entries": [entry], "entry_match": "exact",
                        "entry_mode": "outermost"}
        if thread:
            spec_kwargs["threads"] = [thread]
        width = tune_window_width(index, spec_kwargs, max_results, span)
        centers = [start + width / 2 + (span - width) * (i + 0.5) / windows
                   for i in range(windows)]

    times = []
    counts = []
    for center in centers:
        spec = FilterSpec(
            time_min=parse_time_value(center - width / 2),
            time_max=parse_time_value(center + width / 2),
            entries=[entry],
            entry_match="exact",
            entry_mode="outermost",
            threads=[thread] if thread else [],
        )
        result = index.query(spec)
        times.append(result.elapsed_seconds)
        counts.append(result.matched_samples)
    return {
        "width_seconds": width,
        "centers": centers,
        "query_times_seconds": times,
        "matched_counts": counts,
        "median_seconds": statistics.median(times),
        "min_seconds": min(times),
        "max_seconds": max(times),
        "max_matched": max(counts) if counts else 0,
    }


def run_bench(args) -> dict:
    workdir = args.workdir or tempfile.mkdtemp(prefix="sample-query-bench-")
    os.makedirs(workdir, exist_ok=True)
    generated = None
    if args.generate:
        input_path = os.path.join(workdir, "million.jsonl")
        generated = generate_jsonl(
            input_path, args.generate, seed=args.seed,
            depth_min=args.depth_min, depth_max=args.depth_max,
            threads=args.threads, duration=args.duration)
    else:
        if not args.input:
            raise SystemExit("bench requires INPUT or --generate N")
        input_path = args.input

    fmt = args.format if args.format != "auto" else sniff_format(input_path)

    parse_med, build_med, record_count = time_full_reparse(
        input_path, fmt, args.reparse)

    # Build once and persist; the query phase uses the mmap index, exactly
    # like a long-lived review session switching windows.
    index = Index.build(iter_samples(input_path, fmt))
    index_path = os.path.join(workdir, "index.sqi")
    index.save(index_path)
    index_nbytes_inmem = index.nbytes()
    index_bytes = os.path.getsize(index_path)
    del index
    gc.collect()

    opened = Index.open(index_path)
    try:
        sweep = run_window_sweep(opened, args.entry, args.thread,
                                 args.windows, args.max_results)
    finally:
        opened.close()

    query_med = sweep["median_seconds"]
    ratio_parse = query_med / parse_med if parse_med > 0 else float("inf")
    ratio_build = query_med / build_med if build_med > 0 else float("inf")

    # Independent memory probe in a fresh process: open the index read-only
    # and repeat the window sweep, then report peak RSS.
    probe_cmd = [sys.executable, os.path.abspath(__file__), "memprobe",
                 "--index", index_path, "--entry", args.entry,
                 "--windows", str(args.windows),
                 "--max-results", str(args.max_results)]
    if args.thread:
        probe_cmd += ["--thread", args.thread]
    probe = subprocess.run(probe_cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True)
    probe_report = {}
    if probe.returncode == 0:
        try:
            probe_report = json.loads(probe.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            probe_report = {"stderr": probe.stderr[-1000:]}
    else:
        probe_report = {"error": probe.stderr[-1000:]}

    rss_bytes = probe_report.get("peak_rss_bytes")
    rss_mib = (rss_bytes / MEBIBYTE) if isinstance(rss_bytes, int) else None
    memory_limit = args.memory_limit_mib * MEBIBYTE
    memory_pass = index_bytes <= memory_limit
    rss_pass = rss_mib is None or rss_mib <= args.memory_limit_mib
    ratio_pass = ratio_parse < args.ratio_limit

    report = {
        "tool": "sample_query bench",
        "input": input_path,
        "format": fmt,
        "records": record_count,
        "generated": generated,
        "reparse": {
            "repeats": args.reparse,
            "parse_only_median_seconds": round(parse_med, 6),
            "parse_and_build_median_seconds": round(build_med, 6),
        },
        "query_switch": {
            "windows": args.windows,
            "entry": args.entry,
            "thread": args.thread,
            "max_results": args.max_results,
            "median_seconds": round(query_med, 6),
            "min_seconds": round(sweep["min_seconds"], 6),
            "max_seconds": round(sweep["max_seconds"], 6),
            "width_seconds": round(sweep["width_seconds"], 6),
            "max_matched": sweep["max_matched"],
            "per_window_seconds": [round(t, 6) for t in sweep["query_times_seconds"]],
            "per_window_counts": sweep["matched_counts"],
        },
        "ratio": {
            "query_over_parse_only": round(ratio_parse, 4),
            "query_over_parse_and_build": round(ratio_build, 4),
            "limit": args.ratio_limit,
            "pass": ratio_pass,
        },
        "memory": {
            "index_bytes": index_bytes,
            "index_mib": round(index_bytes / MEBIBYTE, 2),
            "index_file_mib": round(os.path.getsize(index_path) / MEBIBYTE, 2),
            "index_inmem_mib": round(index_nbytes_inmem / MEBIBYTE, 2),
            "child_peak_rss_mib": round(rss_mib, 2) if rss_mib is not None else None,
            "probe": probe_report,
            "limit_mib": args.memory_limit_mib,
            "index_pass": memory_pass,
            "rss_pass": rss_pass,
        },
        "acceptance": {
            "latency_ratio_pass": ratio_pass,
            "index_memory_pass": memory_pass,
            "rss_memory_pass": rss_pass,
            "all_pass": ratio_pass and memory_pass and rss_pass
                        and sweep["max_matched"] <= args.max_results,
        },
        "workdir": workdir,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["acceptance"]["all_pass"] else 2


def run_memprobe(args) -> int:
    index = Index.open(args.index)
    try:
        sweep = run_window_sweep(index, args.entry, args.thread,
                                 args.windows, args.max_results)
        rusage = resource.getrusage(resource.RUSAGE_SELF)
        if sys.platform == "darwin":
            peak_rss = rusage.ru_maxrss
        else:
            peak_rss = rusage.ru_maxrss * 1024
        report = {
            "peak_rss_bytes": int(peak_rss),
            "median_seconds": sweep["median_seconds"],
            "max_matched": sweep["max_matched"],
            "index_file_mib": round(os.path.getsize(args.index) / MEBIBYTE, 2),
        }
        print(json.dumps(report))
    finally:
        index.close()
    return 0


# ---------------------------------------------------------------------------
# Sweep (sequential filter changes with set comparison)
# ---------------------------------------------------------------------------

def run_sweep(index: Index, steps: List[FilterSpec], step_names: List[str],
              outdir: str, graphs: bool) -> dict:
    out = Path(outdir)
    sweep_dir = out / "sweep"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    reports = []
    previous_keys: Optional[set] = None
    previous_name = None
    comparisons = []

    for name, spec in zip(step_names, steps):
        result = index.query(spec)
        trace_path = sweep_dir / ("%s.trace.jsonl" % name)
        samples_path = sweep_dir / ("%s.samples.collapse" % name)
        write_trace_jsonl(str(trace_path), result.rows)
        write_samples_collapse(str(samples_path), index, result.matched)
        if graphs and result.matched:
            run_original_gprof2dot(str(samples_path),
                                   str(sweep_dir / ("%s.dot" % name)))
        keys = result.sample_keys()
        key_set = set(keys)
        step_report = {
            "name": name,
            "filters": spec.to_dict(),
            "matched_samples": result.matched_samples,
            "matched_segments": result.matched_segments,
            "total_weight": result.total_weight,
            "counts_by_thread": result.by_thread,
            "query_seconds": round(result.elapsed_seconds, 6),
            "trace": str(trace_path),
            "samples_collapse": str(samples_path),
            "sample_keys": keys,
        }
        reports.append(step_report)
        if previous_keys is not None:
            intersection = previous_keys & key_set
            comparisons.append({
                "from": previous_name,
                "to": name,
                "intersection_samples": len(intersection),
                "only_in_from": len(previous_keys - key_set),
                "only_in_to": len(key_set - previous_keys),
                "keys_intersection": sorted(intersection),
                "keys_only_in_from": sorted(previous_keys - key_set),
                "keys_only_in_to": sorted(key_set - previous_keys),
            })
        previous_keys = key_set
        previous_name = name

    report = {"steps": reports, "comparisons": comparisons}
    with open(out / "sweep.json", "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sample_query.py",
        description="Trace which entry actually reached which sampling leaf "
                    "in real per-sample stacks, with time/thread/entry filters.",
    )
    sub = parser.add_subparsers(dest="command")

    p_build = sub.add_parser("build", help="parse raw samples once into a compact index")
    p_build.add_argument("input")
    p_build.add_argument("-o", "--output", required=True, help="index file path (.sqi)")
    p_build.add_argument("-f", "--format", default="auto",
                         choices=["auto", "jsonl", "perf", "collapse"])
    p_build.set_defaults(func=cmd_build)

    p_query = sub.add_parser("query", help="query one filter combination and export artifacts")
    p_query.add_argument("input", nargs="?", help="raw sample file (omit with --index)")
    p_query.add_argument("--index", help="prebuilt .sqi index (mmap)")
    p_query.add_argument("-f", "--format", default="auto",
                         choices=["auto", "jsonl", "perf", "collapse"])
    p_query.add_argument("--time-min", help="inclusive lower bound (seconds or ISO-8601)")
    p_query.add_argument("--time-max", help="inclusive upper bound (seconds or ISO-8601)")
    p_query.add_argument("--thread", action="append", default=[],
                         help="thread label glob or numeric tid; repeatable (OR)")
    p_query.add_argument("--entry", action="append", default=[],
                         help="entry frame pattern; repeatable (OR)")
    p_query.add_argument("--entry-match", default="glob",
                         choices=["glob", "regex", "exact"])
    p_query.add_argument("--entry-mode", default="outermost",
                         choices=["outermost", "innermost", "all"],
                         help="which occurrence of a repeated entry symbol to segment from")
    p_query.add_argument("-o", "--outdir", default="sample-query-out")
    p_query.add_argument("--save-index", help="also persist the built index to this path")
    p_query.add_argument("--no-graph", action="store_true", help="do not run original gprof2dot")
    p_query.add_argument("--no-svg", action="store_true", help="do not render SVG even if dot exists")
    p_query.add_argument("--json", action="store_true", help="print summary JSON to stdout")
    p_query.set_defaults(func=cmd_query)

    p_sweep = sub.add_parser("sweep", help="run several filter steps against one index and compare")
    p_sweep.add_argument("input", nargs="?")
    p_sweep.add_argument("--index")
    p_sweep.add_argument("-f", "--format", default="auto",
                         choices=["auto", "jsonl", "perf", "collapse"])
    p_sweep.add_argument("--steps", required=True,
                         help="JSON file with a list of filter objects (see docs)")
    p_sweep.add_argument("-o", "--outdir", default="sample-query-sweep")
    p_sweep.add_argument("--graphs", action="store_true")
    p_sweep.set_defaults(func=cmd_sweep)

    p_gen = sub.add_parser("generate", help="generate a canonical JSONL workload")
    p_gen.add_argument("output")
    p_gen.add_argument("-n", "--samples", type=int, default=1_000_000)
    p_gen.add_argument("--seed", type=int, default=20261209)
    p_gen.add_argument("--depth-min", type=int, default=5)
    p_gen.add_argument("--depth-max", type=int, default=9)
    p_gen.add_argument("--threads", type=int, default=16)
    p_gen.add_argument("--duration", type=float, default=100.0)
    p_gen.add_argument("--entry-prob", type=float, default=0.5)
    p_gen.add_argument("--with-ids", action="store_true")
    p_gen.set_defaults(func=cmd_generate)

    p_bench = sub.add_parser("bench", help="measure switch latency vs full re-parse and memory")
    p_bench.add_argument("input", nargs="?")
    p_bench.add_argument("-f", "--format", default="auto",
                         choices=["auto", "jsonl", "perf", "collapse"])
    p_bench.add_argument("--generate", type=int, metavar="N",
                         help="generate N samples into a temp workdir first")
    p_bench.add_argument("--seed", type=int, default=20261209)
    p_bench.add_argument("--depth-min", type=int, default=5)
    p_bench.add_argument("--depth-max", type=int, default=9)
    p_bench.add_argument("--threads", type=int, default=16)
    p_bench.add_argument("--duration", type=float, default=100.0)
    p_bench.add_argument("--workdir")
    p_bench.add_argument("--reparse", type=int, default=7)
    p_bench.add_argument("--windows", type=int, default=15)
    p_bench.add_argument("--max-results", type=int, default=1000)
    p_bench.add_argument("--entry", default=ENTRY_SYMBOL)
    p_bench.add_argument("--thread", default="T0")
    p_bench.add_argument("--ratio-limit", type=float, default=0.30)
    p_bench.add_argument("--memory-limit-mib", type=int, default=96)
    p_bench.set_defaults(func=run_bench)

    p_mem = sub.add_parser("memprobe", help=argparse.SUPPRESS)
    p_mem.add_argument("--index", required=True)
    p_mem.add_argument("--entry", default=ENTRY_SYMBOL)
    p_mem.add_argument("--thread", default="T0")
    p_mem.add_argument("--windows", type=int, default=15)
    p_mem.add_argument("--max-results", type=int, default=1000)
    p_mem.set_defaults(func=run_memprobe)

    return parser


def load_index_or_build(args) -> Index:
    if getattr(args, "index", None):
        return Index.open(args.index)
    if not args.input:
        raise SystemExit("error: provide INPUT or --index")
    fmt = args.format
    index = Index.build(iter_samples(args.input, fmt))
    save_path = getattr(args, "save_index", None)
    if save_path:
        index.save(save_path)
    return index


def cmd_build(args) -> int:
    index = Index.build(iter_samples(args.input, args.format))
    index.save(args.output)
    print(json.dumps({
        "index": args.output,
        "records": index.n,
        "symbols": len(index.symbols),
        "threads": len(index.thread_names),
        "paths": len(index.paths),
        "index_mib": round(index.nbytes() / MEBIBYTE, 3),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_query(args) -> int:
    spec = FilterSpec(
        time_min=parse_time_value(args.time_min),
        time_max=parse_time_value(args.time_max),
        threads=list(args.thread),
        entries=list(args.entry),
        entry_match=args.entry_match,
        entry_mode=args.entry_mode,
    )
    index = load_index_or_build(args)
    try:
        result = index.query(spec)
        summary = write_query_outputs(
            index, result, args.outdir,
            run_graph=not args.no_graph, render_svg=not args.no_svg)
    finally:
        if args.index:
            index.close()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("matched samples: %d  segments: %d  original weight: %d"
              % (result.matched_samples, result.matched_segments, result.total_weight))
        print("outputs in %s" % args.outdir)
        for row in result.rows[:20]:
            print("  [%s] thread=%s mode=%s occ=%s/%s | %s" % (
                row["sample_key"], row["thread"], row["entry_mode"],
                row["entry_occurrence"], row["entry_occurrences_total"],
                " -> ".join(row["segment"])))
        if len(result.rows) > 20:
            print("  ... %d more rows in trace.jsonl" % (len(result.rows) - 20))
    return 0


def cmd_sweep(args) -> int:
    with open(args.steps, "r", encoding="utf-8") as handle:
        step_defs = json.load(handle)
    if isinstance(step_defs, dict):
        step_defs = step_defs.get("steps", [])
    names = [str(step.get("name", "step%d" % (i + 1))) for i, step in enumerate(step_defs)]
    specs = [FilterSpec.from_dict(step) for step in step_defs]
    index = load_index_or_build(args)
    try:
        report = run_sweep(index, specs, names, args.outdir, args.graphs)
    finally:
        if args.index:
            index.close()
    print(json.dumps({
        "out": os.path.join(args.outdir, "sweep.json"),
        "steps": [{"name": s["name"], "matched_samples": s["matched_samples"],
                   "total_weight": s["total_weight"]} for s in report["steps"]],
        "comparisons": [{"from": c["from"], "to": c["to"],
                         "intersection": c["intersection_samples"],
                         "only_from": c["only_in_from"], "only_to": c["only_in_to"]}
                        for c in report["comparisons"]],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_generate(args) -> int:
    info = generate_jsonl(args.output, args.samples, seed=args.seed,
                          depth_min=args.depth_min, depth_max=args.depth_max,
                          threads=args.threads, duration=args.duration,
                          entry_prob=args.entry_prob, with_ids=args.with_ids)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
