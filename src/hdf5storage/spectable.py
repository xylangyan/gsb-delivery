"""Streamed, bounded-memory packing of fixed-length spectral records into HDF5.

The records in a batch are fixed-length structured records: every record of a
given *rule* has the same field names, field widths and sub-shapes. Applying a
different calibration, swapping a field width or reversing the axis order
produces a different rule even when the visible values and shapes look
identical, so rules are identified by a content hash rather than by shape.

The on-disk form is deliberately plain:

* one HDF5 group per contiguous table segment, tagged as a MATLAB v7.3
  ``struct`` (``MATLAB_class = 'struct'`` plus ``MATLAB_fields``);
* one ordinary, chunked, resizable dataset per field inside the group, so
  MATLAB/scipy (v7.3 reader), generic h5py code and hdf5storage can all reopen
  the file without dereferencing any object arrays;
* a fixed-width index dataset giving the segment/row of every record id, its
  state (signed / true vacancy / pending verification) and its readback hash;
* an immutable, hash-addressed calibration store.

Only a bounded number of rows (derived from a 96 MiB peak budget) is held in
memory at once, so resident memory does not grow with the volume of the batch.
Redoing one segment writes a fresh segment and repoints the index; every other
signed segment is untouched and keeps its signature.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import h5py
import numpy as np

__all__ = [
    "PEAK_MEMORY_BUDGET",
    "FieldSpec",
    "Rule",
    "Record",
    "Calibration",
    "MemoryBudget",
    "SpectablePacker",
    "SpectableReader",
    "canonical_dtype",
    "rule_signature",
]

#: Hard ceiling for read/write peak resident arrays, in bytes.
PEAK_MEMORY_BUDGET = 96 * 1024 * 1024

#: States stored in the index.
STATE_SIGNED = 0
STATE_EMPTY = 1
STATE_PENDING = 2

_VLEN_S1 = h5py.vlen_dtype(np.dtype("S1"))
_INDEX_DTYPE = np.dtype(
    [
        ("rid", "S32"),
        ("segment", "S24"),
        ("row", "<u8"),
        ("state", "u1"),
        ("rule_hash", "S40"),
        ("row_hash", "S64"),
    ]
)
_PENDING_DTYPE = np.dtype([("rid", "S32"), ("rule_hash", "S40"), ("reason", "S64")])
_RID_WIDTH = 32


def canonical_dtype(dtype: np.dtype) -> np.dtype:
    """Return the little-endian, layout-independent form of ``dtype``."""
    dt = np.dtype(dtype)
    if dt.fields is not None:
        return np.dtype(
            [(name, canonical_dtype(spec[0]), spec[1]) for name, spec in dt.fields.items()]
        )
    if dt.byteorder == ">":
        return dt.newbyteorder("<")
    return dt


def _json_default(obj: Any) -> Any:
    if isinstance(obj, np.dtype):
        return obj.str
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.ndarray,)):
        return obj.tolist()
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("ascii")
    raise TypeError(f"Object of type {type(obj)!r} is not JSON serializable")


def rule_signature(
    version: int,
    fields: Sequence["FieldSpec"],
    axis_order: Tuple[int, ...],
    calibrations: Sequence["Calibration"],
) -> str:
    """Hash the composition rules, not the visible values.

    The per-element byte order is a storage encoding (values re-open
    identically after normalization), so it is canonicalized away; the field
    width, sub-shape, axis order, calibration records and version are the
    composition dimensions that distinguish rules.
    """
    payload = {
        "version": int(version),
        "axis_order": [int(i) for i in axis_order],
        "fields": [
            {
                "name": spec.name,
                "dtype": canonical_dtype(np.dtype(spec.dtype)).str,
                "width": int(np.dtype(spec.dtype).itemsize),
                "subshape": [int(i) for i in spec.subshape],
            }
            for spec in fields
        ],
        "calibrations": sorted(
            (cal.identifier, cal.content_hash) for cal in calibrations
        ),
    }
    blob = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=_json_default
    ).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()


@dataclass(frozen=True)
class FieldSpec:
    """One field of a fixed-length record.

    ``subshape`` is the canonical (source-side) shape of the field inside a
    single record; ``dtype`` carries the per-element width and byte order.
    """

    name: str
    dtype: np.dtype
    subshape: Tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "dtype", np.dtype(self.dtype))
        object.__setattr__(self, "subshape", tuple(int(i) for i in self.subshape))

    @property
    def row_width(self) -> int:
        return int(self.dtype.itemsize * int(np.prod(self.subshape) or 1))


@dataclass(frozen=True)
class Calibration:
    """An approved, immutable calibration record."""

    identifier: str
    values: np.ndarray
    content_hash: str = field(default="")

    def __post_init__(self) -> None:
        arr = np.ascontiguousarray(np.asarray(self.values))
        object.__setattr__(self, "values", arr)
        if not self.content_hash:
            digest = hashlib.sha256(
                canonical_dtype(arr.dtype).str.encode("ascii") + b"\0" + arr.astype(
                    canonical_dtype(arr.dtype), copy=False
                ).tobytes()
            ).hexdigest()
            object.__setattr__(self, "content_hash", digest)


@dataclass(frozen=True)
class Rule:
    """A versioned composition rule for a run of same-shape records."""

    name: str
    version: int
    fields: Tuple[FieldSpec, ...]
    axis_order: Tuple[int, ...]
    calibrations: Tuple[Calibration, ...] = ()
    signature: str = field(default="")

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", tuple(self.fields))
        object.__setattr__(self, "axis_order", tuple(int(i) for i in self.axis_order))
        object.__setattr__(self, "calibrations", tuple(self.calibrations))
        if not self.signature:
            object.__setattr__(
                self,
                "signature",
                rule_signature(self.version, self.fields, self.axis_order, self.calibrations),
            )
        self._validate()

    def _validate(self) -> None:
        if len(set(spec.name for spec in self.fields)) != len(self.fields):
            raise ValueError("field names must be unique")
        if sorted(self.axis_order) != list(range(len(self.axis_order))):
            raise ValueError("axis_order must be a permutation of its axes")
        for spec in self.fields:
            if spec.subshape and len(spec.subshape) != len(self.axis_order):
                raise ValueError(
                    f"field {spec.name!r} subshape {spec.subshape} does not match "
                    f"axis_order {self.axis_order}"
                )

    @property
    def field_map(self) -> Dict[str, FieldSpec]:
        return {spec.name: spec for spec in self.fields}

    @property
    def row_width(self) -> int:
        return sum(spec.row_width for spec in self.fields)

    def stored_subshape(self, spec: FieldSpec) -> Tuple[int, ...]:
        if not spec.subshape:
            return ()
        return tuple(spec.subshape[i] for i in self.axis_order)

    def to_layout(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "signature": self.signature,
            "axis_order": list(self.axis_order),
            "fields": [
                {
                    "name": spec.name,
                    "dtype": spec.dtype.str,
                    "canonical_dtype": canonical_dtype(spec.dtype).str,
                    "subshape": list(spec.subshape),
                    "stored_subshape": list(self.stored_subshape(spec)),
                    "width": spec.dtype.itemsize,
                }
                for spec in self.fields
            ],
            "calibrations": [
                {"id": cal.identifier, "hash": cal.content_hash}
                for cal in self.calibrations
            ],
        }


@dataclass(frozen=True)
class Record:
    """One source record.

    ``data`` is a structured scalar/1-D structured array row whose field names
    match the rule. ``empty`` marks a genuine vacancy (a reserved id with no
    measurement, which still occupies a slot) and ``pending`` parks a record
    that awaits verification outside the signed tables.
    """

    rid: str
    rule: Rule
    data: Optional[np.void]
    empty: bool = False
    pending: bool = False
    pending_reason: str = ""


class MemoryBudget:
    """Explicit allocation ledger keeping peak resident bytes bounded."""

    def __init__(self, limit: int = PEAK_MEMORY_BUDGET) -> None:
        self.limit = int(limit)
        self._live = 0
        self.peak = 0

    def charge(self, nbytes: int) -> "_Allocation":
        nbytes = int(nbytes)
        if nbytes > self.limit:
            raise MemoryError(
                f"single allocation of {nbytes} bytes exceeds budget {self.limit}"
            )
        if self._live + nbytes > self.limit:
            raise MemoryError(
                f"budget {self.limit} exhausted: need {nbytes}, live {self._live}"
            )
        self._live += nbytes
        self.peak = max(self.peak, self._live)
        return _Allocation(self, nbytes)

    def release(self, nbytes: int) -> None:
        self._live -= int(nbytes)
        if self._live < 0:
            self._live = 0

    @property
    def live(self) -> int:
        return self._live


@dataclass
class _Allocation:
    budget: MemoryBudget
    nbytes: int
    released: bool = False

    def free(self) -> None:
        if not self.released:
            self.budget.release(self.nbytes)
            self.released = True

    def __enter__(self) -> "_Allocation":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.free()


def _matlab_fields_attr(names: Iterable[str]) -> np.ndarray:
    values = list(names)
    arr = np.empty(len(values), dtype=object)
    for i, name in enumerate(values):
        arr[i] = np.array(list(name), dtype="S1")
    return arr


class _SegmentWriter:
    """An open, appendable segment: one plain resizable dataset per field."""

    def __init__(
        self,
        group: h5py.Group,
        rule: Rule,
        chunk_rows: int,
        name: str,
    ) -> None:
        self.group = group
        self.rule = rule
        self.name = name
        self.chunk_rows = int(chunk_rows)
        self.datasets: Dict[str, h5py.Dataset] = {}
        self.count = 0
        self.index_start: Optional[int] = None
        self._configure_group()
        self._create_datasets()

    def _configure_group(self) -> None:
        g = self.group
        g.attrs["MATLAB_class"] = np.bytes_("struct")
        names = [spec.name for spec in self.rule.fields]
        g.attrs.create("MATLAB_fields", _matlab_fields_attr(names), dtype=_VLEN_S1)
        g.attrs["spectable.rule"] = np.bytes_(
            json.dumps(self.rule.to_layout(), sort_keys=True, default=_json_default)
        )
        g.attrs["spectable.rule_hash"] = np.bytes_(self.rule.signature)
        g.attrs["spectable.rule_version"] = np.int64(self.rule.version)

    def _create_datasets(self) -> None:
        for spec in self.rule.fields:
            stored = self.rule.stored_subshape(spec)
            shape = (0,) + stored
            chunk = (max(1, self.chunk_rows),) + stored
            maxshape = (None,) + stored
            dset = self.group.create_dataset(
                spec.name,
                shape=shape,
                maxshape=maxshape,
                chunks=chunk,
                dtype=spec.dtype,
                fletcher32=True,
            )
            self._tag_field(dset, spec)
            self.datasets[spec.name] = dset

    @staticmethod
    def _tag_field(dset: h5py.Dataset, spec: FieldSpec) -> None:
        kind = spec.dtype.kind
        if kind in ("f", "i", "u"):
            mapping = {
                "f": ("single" if spec.dtype.itemsize == 4 else "double"),
                "i": ("int8" if spec.dtype.itemsize == 1 else f"int{spec.dtype.itemsize * 8}"),
                "u": (
                    "uint8"
                    if spec.dtype.itemsize == 1
                    else f"uint{spec.dtype.itemsize * 8}"
                ),
            }
            dset.attrs["MATLAB_class"] = np.bytes_(mapping[kind])
        elif kind in ("S", "U"):
            dset.attrs["MATLAB_class"] = np.bytes_("char")
            dset.attrs["MATLAB_int_decode"] = np.int64(spec.dtype.itemsize)
        dset.attrs["spectable.field_width"] = np.int64(spec.dtype.itemsize)
        dset.attrs["spectable.canonical_dtype"] = np.bytes_(
            canonical_dtype(spec.dtype).str
        )

    def append_rows(
        self,
        rows: np.ndarray,
        states: Sequence[int],
        hashes: Sequence[bytes],
    ) -> np.ndarray:
        """Append one bounded batch and return its bounded index block."""
        n = len(rows)
        if n == 0:
            return np.zeros((0,), dtype=_INDEX_DTYPE)
        for spec in self.rule.fields:
            column = np.ascontiguousarray(rows[spec.name])
            if spec.subshape:
                column = np.ascontiguousarray(
                    np.transpose(
                        column, (0,) + tuple(i + 1 for i in self.rule.axis_order)
                    )
                )
            dset = self.datasets[spec.name]
            old = dset.shape[0]
            dset.resize((old + n,) + self.rule.stored_subshape(spec))
            dset[old : old + n] = column
        start = self.count
        block = np.zeros(n, dtype=_INDEX_DTYPE)
        block["rid"] = rows["rid"].astype("S32", copy=False)
        block["segment"] = np.bytes_(self.name)
        block["row"] = np.arange(start, start + n, dtype="<u8")
        block["state"] = np.asarray(states, dtype="u1")
        block["rule_hash"] = np.bytes_(self.rule.signature)
        block["row_hash"] = np.asarray(hashes, dtype="S64")
        self.count += n
        return block


class SpectablePacker:
    """Pack records into the fewest contiguous, rule-homogeneous segments.

    Parameters
    ----------
    filename:
        Output HDF5 file (created or overwritten per ``mode``).
    budget:
        Peak memory budget in bytes; defaults to :data:`PEAK_MEMORY_BUDGET`.
    table:
        HDF5 group holding one table. A record may legitimately appear in two
        tables (different rule/version contexts); versions are never mixed
        inside a single table.
    """

    def __init__(
        self,
        filename: str,
        mode: str = "w",
        budget: int = PEAK_MEMORY_BUDGET,
        table: str = "/spectra",
        replaced_segment: Optional[str] = None,
    ) -> None:
        self.filename = filename
        self.budget = MemoryBudget(budget)
        self.table = table if table.startswith("/") else "/" + table
        self._replaced_token = (
            np.bytes_(replaced_segment) if replaced_segment is not None else None
        )
        self._file = h5py.File(filename, mode)
        self._root = self._file.require_group(self.table.lstrip("/"))
        self._cal_group = self._root.require_group("calibrations")
        self._pending_group = self._root.require_group("pending")
        self._segments = self._root.require_group("segments")
        self._index: Optional[h5py.Dataset] = self._open_index()
        self._pending: Optional[h5py.Dataset] = self._open_pending()
        self._current: Optional[_SegmentWriter] = None
        self._current_rule: Optional[Rule] = None
        self._segment_seq = 0
        self._approved: Dict[str, Calibration] = {}
        self._recover_segment_seq()

    # ------------------------------------------------------------------ setup
    def _open_index(self) -> Optional[h5py.Dataset]:
        if "index" in self._root:
            dset = self._root["index"]
            if isinstance(dset, h5py.Dataset) and dset.dtype == _INDEX_DTYPE:
                return dset
            del self._root["index"]
        return None

    def _open_pending(self) -> Optional[h5py.Dataset]:
        if "records" in self._pending_group:
            dset = self._pending_group["records"]
            if isinstance(dset, h5py.Dataset) and dset.dtype == _PENDING_DTYPE:
                return dset
            del self._pending_group["records"]
        return None

    def _recover_segment_seq(self) -> None:
        existing = [name for name in self._segments if name.startswith("seg_")]
        if existing:
            self._segment_seq = max(int(name.split("_")[1]) for name in existing) + 1

    # ------------------------------------------------------------ calibration
    def register_calibration(self, calibration: Calibration) -> None:
        """Approve a calibration record and persist it immutably."""
        if calibration.identifier in self._approved:
            stored = self._approved[calibration.identifier]
            if stored.content_hash != calibration.content_hash:
                raise ValueError(
                    f"calibration {calibration.identifier!r} already approved "
                    "with different content"
                )
            return
        name = "cal_" + calibration.identifier
        if name in self._cal_group:
            on_disk = self._cal_group[name].attrs[
                "spectable.content_hash"
            ].tobytes().decode()
            if on_disk != calibration.content_hash:
                raise ValueError(
                    f"calibration {calibration.identifier!r} already approved "
                    "with different content"
                )
            self._approved[calibration.identifier] = calibration
            return
        dset = self._cal_group.create_dataset(
            name, data=np.ascontiguousarray(calibration.values), fletcher32=True
        )
        dset.attrs["spectable.content_hash"] = np.bytes_(calibration.content_hash)
        self._approved[calibration.identifier] = calibration

    def _check_calibrations(self, rule: Rule) -> None:
        for cal in rule.calibrations:
            self.register_calibration(cal)
            stored = self._cal_group["cal_" + cal.identifier]
            if stored.attrs["spectable.content_hash"].tobytes().decode() != cal.content_hash:
                raise ValueError(f"unapproved or altered calibration {cal.identifier!r}")

    # ------------------------------------------------------------- chunk math
    def _chunk_rows(self, rule: Rule) -> int:
        return self._batch_rows(rule)

    def _batch_rows(self, rule: Rule) -> int:
        """Largest batch whose full working set fits in half the budget.

        A batch simultaneously holds the source rows, one transposed field
        column and the matching index block, so the per-row cost must count all
        three rather than the data width alone.
        """
        widest_field = max((spec.row_width for spec in rule.fields), default=1)
        per_row = (
            _RID_WIDTH
            + rule.row_width
            + widest_field
            + _INDEX_DTYPE.itemsize
        )
        rows = max(1, (self.budget.limit // 2) // max(1, per_row))
        return int(min(rows, 4096))

    # ---------------------------------------------------------------- writing
    def write(self, records: Iterable[Record]) -> None:
        """Write all records, streaming one bounded batch at a time."""
        pending_rows: List[Tuple[str, Rule, str]] = []
        batch: List[Record] = []
        current_rule: Optional[Rule] = None
        max_batch_rows = 0

        def flush_batch() -> None:
            nonlocal batch
            if batch:
                self._emit_batch(batch)
                batch = []

        for record in records:
            if record.pending:
                pending_rows.append((record.rid, record.rule, record.pending_reason))
                continue
            if current_rule is not None and record.rule.signature != current_rule.signature:
                flush_batch()
                self._seal_current()
                current_rule = None
            if current_rule is None:
                current_rule = record.rule
                max_batch_rows = self._batch_rows(current_rule)
                self._check_calibrations(current_rule)
            if len(batch) >= max_batch_rows:
                flush_batch()
            batch.append(record)
        flush_batch()
        self._seal_current()
        if pending_rows:
            self._append_pending(pending_rows)

    def _emit_batch(self, batch: Sequence[Record]) -> None:
        rule = batch[0].rule
        if self._current_rule is not None and self._current_rule.signature != rule.signature:
            self._seal_current()
        if self._current is None:
            self._current_rule = rule
            name = f"seg_{self._segment_seq:06d}"
            self._segment_seq += 1
            group = self._segments.create_group(name)
            self._current = _SegmentWriter(
                group, rule, self._chunk_rows(rule), name
            )
        elif self._current.count >= self._current.chunk_rows * 16:
            # Bound a single segment's accumulated bookkeeping; seal and open
            # another contiguous segment for the same rule.
            self._seal_current()
            name = f"seg_{self._segment_seq:06d}"
            self._segment_seq += 1
            group = self._segments.create_group(name)
            self._current = _SegmentWriter(
                group, rule, self._chunk_rows(rule), name
            )

        dtype = np.dtype(
            [
                ("rid", "S32"),
                *[
                    (spec.name, spec.dtype, spec.subshape) if spec.subshape
                    else (spec.name, spec.dtype)
                    for spec in rule.fields
                ],
            ]
        )
        n = len(batch)
        working_bytes = n * (dtype.itemsize + _INDEX_DTYPE.itemsize)
        with self.budget.charge(working_bytes):
            rows = np.zeros(n, dtype=dtype)
            states = np.zeros(n, dtype="u1")
            hashes: List[bytes] = []
            batch_ids: List[bytes] = []
            for i, record in enumerate(batch):
                rid = np.bytes_(record.rid)
                rows[i]["rid"] = rid
                batch_ids.append(bytes(rid))
                if not record.empty:
                    if record.data is None:
                        raise ValueError(
                            f"non-empty record {record.rid!r} has no data"
                        )
                    for spec in rule.fields:
                        rows[i][spec.name] = record.data[spec.name]
                    states[i] = STATE_SIGNED
                else:
                    states[i] = STATE_EMPTY
                hashes.append(
                    hashlib.sha256(
                        self._canonical_row_bytes(rule, rows[i], record.empty)
                    )
                    .hexdigest()
                    .encode("ascii")
                )
            if len(set(batch_ids)) != len(batch_ids):
                raise ValueError("duplicate record id inside a single batch")
            self._assert_no_prior_rid(batch_ids)
            block = self._current.append_rows(rows, states, hashes)
            start = self._append_index(block)
        if self._current.index_start is None:
            self._current.index_start = start

    @staticmethod
    def _canonical_row_bytes(rule: Rule, row: np.void, empty: bool) -> bytes:
        parts = [rule.signature.encode("ascii"), b"\x01" if empty else b"\x00"]
        for spec in rule.fields:
            value = np.asarray(row[spec.name])
            canonical = np.ascontiguousarray(
                value.astype(canonical_dtype(spec.dtype), copy=False)
            )
            parts.append(spec.name.encode("ascii") + b"\0" + canonical.tobytes())
        return b"|".join(parts)

    def _seal_current(self) -> None:
        if self._current is None:
            return
        if self._current.index_start is None:
            self._current.index_start = 0
        self._current.group.attrs["spectable.index_start"] = np.int64(
            self._current.index_start
        )
        self._current.group.attrs["spectable.index_count"] = np.int64(
            self._current.count
        )
        self._current = None
        self._current_rule = None

    def _assert_no_prior_rid(self, new_ids: Sequence[bytes]) -> None:
        """Reject an id already indexed in this table, without loading index.

        Rows belonging to ``replaced_segment`` are exempt because a segment
        redo legitimately reuses the same record ids before the old segment is
        removed and the index is rebuilt.
        """
        if self._index is None or self._index.shape[0] == 0:
            return
        wanted = set(new_ids)
        chunk = 4096
        total = self._index.shape[0]
        for start in range(0, total, chunk):
            block = self._index[start : min(total, start + chunk)]
            if self._replaced_token is not None:
                block = block[block["segment"] != self._replaced_token]
            if wanted.intersection(bytes(value) for value in block["rid"]):
                raise ValueError("each record id may appear only once per table")

    def _append_index(self, rows: np.ndarray) -> int:
        if self._index is None:
            self._index = self._root.create_dataset(
                "index",
                shape=(0,),
                maxshape=(None,),
                chunks=(min(4096, max(1, len(rows))),),
                dtype=_INDEX_DTYPE,
                fletcher32=True,
            )
        start = self._index.shape[0]
        self._index.resize((start + len(rows),))
        self._index[start : start + len(rows)] = rows
        return start

    def _append_pending(self, rows: Sequence[Tuple[str, Rule, str]]) -> None:
        if self._pending is None:
            self._pending = self._pending_group.create_dataset(
                "records",
                shape=(0,),
                maxshape=(None,),
                chunks=(min(4096, max(1, len(rows))),),
                dtype=_PENDING_DTYPE,
                fletcher32=True,
            )
        blob = np.zeros(len(rows), dtype=_PENDING_DTYPE)
        for i, (rid, rule, reason) in enumerate(rows):
            blob[i]["rid"] = np.bytes_(rid)
            blob[i]["rule_hash"] = np.bytes_(rule.signature)
            blob[i]["reason"] = np.bytes_(reason)
        with self.budget.charge(blob.nbytes):
            old = self._pending.shape[0]
            self._pending.resize((old + len(blob),))
            self._pending[old : old + len(blob)] = blob

    # --------------------------------------------------------------- finalize
    def segment_names(self) -> List[str]:
        return sorted(name for name in self._segments if name.startswith("seg_"))

    def close(self) -> None:
        self._seal_current()
        if self._index is not None:
            self._root.attrs["spectable.index_rows"] = np.int64(self._index.shape[0])
        self._file.close()

    def __enter__(self) -> "SpectablePacker":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class SpectableReader:
    """Reopen, verify and stream records back from a packed table."""

    def __init__(self, filename: str, table: str = "/spectra") -> None:
        self.filename = filename
        self.table = table if table.startswith("/") else "/" + table
        self._file = h5py.File(filename, "r")
        self._root = self._file[self.table.lstrip("/")]
        self._segments = self._root["segments"]
        # Absent for a table that holds only pending records so far.
        self._index: Optional[h5py.Dataset] = self._root.get("index")
        self._pending = self._root.get("pending/records")
        self.budget = MemoryBudget()

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> "SpectableReader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------- introspect
    def segment_names(self) -> List[str]:
        return sorted(name for name in self._segments if name.startswith("seg_"))

    def rule_of(self, segment_name: str) -> Dict[str, Any]:
        return json.loads(self._segments[segment_name].attrs["spectable.rule"])

    def approved_calibrations(self) -> Dict[str, str]:
        out = {}
        for name, dset in self._root["calibrations"].items():
            out[name[len("cal_") :]] = dset.attrs[
                "spectable.content_hash"
            ].tobytes().decode()
        return out

    def pending(self) -> np.ndarray:
        if self._pending is None:
            return np.zeros((0,), dtype=_PENDING_DTYPE)
        return self._pending[...]

    # ----------------------------------------------------------------- verify
    def verify_segment(
        self,
        segment_name: str,
        source_provider: Optional[Callable[[str], Optional[Record]]] = None,
        batch_rows: int = 256,
    ) -> Dict[str, Any]:
        """Read the segment back from disk and sign every row.

        The signature is computed purely from re-read HDF5 values (never from
        in-memory write buffers). When ``source_provider`` is given it must
        return the independent source record for an id (or ``None`` for true
        vacancies), and those values are compared one-to-one with the re-read
        values.
        """
        group = self._segments[segment_name]
        layout = json.loads(group.attrs["spectable.rule"])
        rule_hash = group.attrs["spectable.rule_hash"].tobytes().decode()
        if rule_hash != layout["signature"]:
            raise ValueError(f"rule hash mismatch in {segment_name}")
        total = group[layout["fields"][0]["name"]].shape[0]
        mismatches: List[str] = []
        rehashed: List[bytes] = []
        field_specs = {spec["name"]: spec for spec in layout["fields"]}
        order = tuple(layout["axis_order"])
        inverse = tuple(order.index(i) for i in range(len(order))) if order else ()
        index_start = int(group.attrs["spectable.index_start"])

        for start in range(0, total, batch_rows):
            stop = min(total, start + batch_rows)
            index_ids = self._index[index_start + start : index_start + stop]
            batch = self._read_batch(
                group, layout, field_specs, inverse, index_ids, start, stop
            )
            with self.budget.charge(batch.nbytes + index_ids.nbytes):
                for offset in range(stop - start):
                    row = batch[offset]
                    rid = row["rid"].tobytes().decode().rstrip("\x00")
                    empty = int(index_ids[offset]["state"]) == STATE_EMPTY
                    digest = (
                        hashlib.sha256(
                            self._rehash_bytes(rule_hash, layout, row, empty)
                        )
                        .hexdigest()
                        .encode("ascii")
                    )
                    rehashed.append(digest)
                    stored = bytes(index_ids[offset]["row_hash"])
                    if digest != stored:
                        mismatches.append(f"{rid}: readback hash mismatch")
                    if source_provider is not None:
                        self._cross_check(rid, row, empty, source_provider, mismatches)
        return {
            "segment": segment_name,
            "rule_hash": rule_hash,
            "rows": total,
            "signed": not mismatches,
            "mismatches": mismatches,
            "segment_hash": hashlib.sha256(b"".join(rehashed)).hexdigest(),
        }

    def _read_batch(
        self,
        group: h5py.Group,
        layout: Dict[str, Any],
        field_specs: Dict[str, Dict[str, Any]],
        inverse: Tuple[int, ...],
        index_ids: np.ndarray,
        start: int,
        stop: int,
    ) -> np.ndarray:
        dtype = np.dtype(
            [
                ("rid", "S32"),
                *[
                    (spec["name"], spec["dtype"], tuple(spec["subshape"]))
                    if spec["subshape"]
                    else (spec["name"], spec["dtype"])
                    for spec in layout["fields"]
                ],
            ]
        )
        out = np.zeros(stop - start, dtype=dtype)
        out["rid"] = index_ids["rid"]
        for spec in layout["fields"]:
            name = spec["name"]
            dset = group[name]
            block = dset[start:stop]
            if spec["subshape"]:
                block = np.ascontiguousarray(
                    np.transpose(block, (0,) + tuple(i + 1 for i in inverse))
                )
            out[name] = block.astype(np.dtype(spec["dtype"]), copy=False)
        return out

    @staticmethod
    def _rehash_bytes(
        rule_hash: str, layout: Dict[str, Any], row: np.void, empty: bool
    ) -> bytes:
        parts = [rule_hash.encode("ascii"), b"\x01" if empty else b"\x00"]
        for spec in layout["fields"]:
            name = spec["name"]
            value = np.asarray(row[name])
            canonical = np.ascontiguousarray(
                value.astype(np.dtype(spec["canonical_dtype"]), copy=False)
            )
            parts.append(name.encode("ascii") + b"\0" + canonical.tobytes())
        return b"|".join(parts)

    @staticmethod
    def _cross_check(
        rid: str,
        row: np.void,
        empty: bool,
        source_provider: Callable[[str], Optional[Record]],
        mismatches: List[str],
    ) -> None:
        source = source_provider(rid)
        if source is None:
            if not empty:
                mismatches.append(f"{rid}: disk holds data but source is vacant")
            return
        if source.empty != empty:
            mismatches.append(f"{rid}: vacancy flag differs from source")
            return
        if empty:
            return
        for spec in source.rule.fields:
            expected = np.asarray(source.data[spec.name])
            got = np.asarray(row[spec.name]).astype(
                canonical_dtype(spec.dtype), copy=False
            )
            expected = expected.astype(canonical_dtype(spec.dtype), copy=False)
            if expected.shape != got.shape or not np.array_equal(expected, got, equal_nan=True):
                mismatches.append(f"{rid}.{spec.name}: source/readback differ")

    # -------------------------------------------------------------- streaming
    def iter_records(
        self, batch_rows: int = 256
    ) -> Iterator[Tuple[str, np.void, int, str]]:
        """Yield ``(rid, row, state, rule_hash)`` without loading the table."""
        for segment_name in self.segment_names():
            group = self._segments[segment_name]
            layout = json.loads(group.attrs["spectable.rule"])
            rule_hash = group.attrs["spectable.rule_hash"].tobytes().decode()
            order = tuple(layout["axis_order"])
            inverse = tuple(order.index(i) for i in range(len(order))) if order else ()
            field_specs = {spec["name"]: spec for spec in layout["fields"]}
            total = group[layout["fields"][0]["name"]].shape[0]
            index_start = int(group.attrs["spectable.index_start"])
            for start in range(0, total, batch_rows):
                stop = min(total, start + batch_rows)
                index_rows = self._index[index_start + start : index_start + stop]
                batch = self._read_batch(
                    group, layout, field_specs, inverse, index_rows, start, stop
                )
                for offset in range(stop - start):
                    rid = batch[offset]["rid"].tobytes().decode().rstrip("\x00")
                    state = int(index_rows[offset]["state"])
                    yield rid, batch[offset], state, rule_hash

    def replace_segment(
        self,
        segment_name: str,
        records: Iterable[Record],
        budget: int = PEAK_MEMORY_BUDGET,
    ) -> str:
        """Redo one segment without touching any other signed segment.

        A fresh segment is written and its index rows are appended, then the
        index is rebuilt in bounded chunks keeping every row except the old
        segment's, and only after the rebuild succeeds is the old group
        removed. Other segment groups and their read-back signatures are never
        modified, so redoing one segment cannot invalidate a signed neighbour.
        """
        self._file.close()
        records = iter(records)
        try:
            first = next(records)
        except StopIteration as exc:
            raise ValueError("replace_segment requires at least one record") from exc

        with SpectablePacker(
            self.filename,
            mode="r+",
            budget=budget,
            table=self.table,
            replaced_segment=segment_name,
        ) as packer:
            existing = set(packer.segment_names())
            packer._check_calibrations(first.rule)
            packer.write(itertools.chain([first], records))
            new_segments = [
                name for name in packer.segment_names() if name not in existing
            ]
            if not new_segments:
                raise RuntimeError("replacement wrote no segment")
            new_ranges = []
            for name in new_segments:
                grp = packer._segments[name]
                new_ranges.append(
                    (
                        name,
                        int(grp.attrs["spectable.index_start"]),
                        int(grp.attrs["spectable.index_count"]),
                    )
                )

        relocated = self._rebuild_index_excluding(segment_name, new_ranges)
        with h5py.File(self.filename, "r+") as handle:
            root = handle[self.table.lstrip("/")]
            for name, new_start, count in relocated:
                grp = root["segments"][name]
                grp.attrs["spectable.index_start"] = np.int64(new_start)
                grp.attrs["spectable.index_count"] = np.int64(count)
            del root["segments"][segment_name]

        self._file = h5py.File(self.filename, "r")
        self._root = self._file[self.table.lstrip("/")]
        self._segments = self._root["segments"]
        self._index = self._root["index"]
        self._pending = self._root.get("pending/records")
        return new_segments[0]

    def _rebuild_index_excluding(
        self,
        old_segment: str,
        new_ranges: Sequence[Tuple[str, int, int]],
    ) -> List[Tuple[str, int, int]]:
        """Stream the index into a replacement, dropping one segment's rows.

        The freshly written rows already sit at the recorded ``new_ranges``
        inside the old index; they are skipped during the streaming pass and
        re-appended explicitly in bounded chunks, so no full-index copy is
        ever resident. Returns each new segment's range in the rebuilt index.
        """
        chunk = 4096
        relocated: List[Tuple[str, int, int]] = []
        with h5py.File(self.filename, "r+") as handle:
            root = handle[self.table.lstrip("/")]
            old = root["index"]
            total = old.shape[0]
            rebuilt = root.create_dataset(
                "index_rebuild",
                shape=(0,),
                maxshape=(None,),
                chunks=(chunk,),
                dtype=_INDEX_DTYPE,
                fletcher32=True,
            )

            def append(blob: np.ndarray) -> None:
                start = rebuilt.shape[0]
                rebuilt.resize((start + len(blob),))
                rebuilt[start : start + len(blob)] = blob

            old_token = np.bytes_(old_segment)
            raw_ranges = [(start, count) for _, start, count in new_ranges]
            for start in range(0, total, chunk):
                stop = min(total, start + chunk)
                block = old[start:stop]
                positions = np.arange(start, stop)
                in_new = np.zeros(len(block), dtype=bool)
                for range_start, range_count in raw_ranges:
                    in_new |= (positions >= range_start) & (
                        positions < range_start + range_count
                    )
                keep = (block["segment"] != old_token) & (~in_new)
                kept = block[keep]
                if kept.size:
                    append(kept)
            for name, range_start, range_count in new_ranges:
                final_start = rebuilt.shape[0]
                for start in range(
                    range_start, range_start + range_count, chunk
                ):
                    stop = min(range_start + range_count, start + chunk)
                    append(old[start:stop])
                relocated.append((name, final_start, range_count))
            del root["index"]
            handle.move(
                root.name.rstrip("/") + "/index_rebuild",
                root.name.rstrip("/") + "/index",
            )
            root["index"].attrs["replaces"] = old_token
            root.attrs["spectable.index_rows"] = np.int64(root["index"].shape[0])
        return relocated
