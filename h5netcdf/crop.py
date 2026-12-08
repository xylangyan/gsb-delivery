"""Sparse, reference-safe cropping of netCDF/HDF5 files ("short scroll" handoff).

The module hands over a cropped subset of a spectral scroll that can be
reopened directly with :class:`h5netcdf.File`.  It is built around four
guarantees that mirror the handoff requirements:

1. **Verifiable axes, coordinates and regions.** Every real dimension, every
   retained coordinate variable and every cross-variable region annotation
   carries explicit provenance (source HDF5 path, source indices, origin of
   the annotation).  Nothing is resolved by name alone.
2. **No empty or aliased references.** Dimension scales are rebuilt against
   destination objects, never copied as raw references.  An annotation that
   cannot be reopened is recorded with a denial reason instead of leaving a
   zero-filled reference or an alias to a same-named object in another file.
3. **Partial handoff across an authorization boundary.** An annotation is
   reopened only for the slice for which evidence exists (the intersection of
   its region with the cropped, authorized range); the denied remainder stays
   queryable in the publish manifest.
4. **Explicit publish results, resumable.** A run is either ``published`` or
   ``interrupted``.  Re-running with the same ``publish_id`` resumes the same
   edition and reports the attempt number.

Data movement is chunk-aware: only the compressed chunks hit by the selected
window are read from the source and buffers are streamed one chunk at a time.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import io
import json
import os
import re
import tracemalloc
from collections import OrderedDict
from collections.abc import Mapping

import numpy as np

from .core import NOT_A_VARIABLE, File

CROP_VERSION = 1
CROP_GROUP = "_h5netcdf_crop"
RECORD_DATASET = "records"
PUBLISH_ID_ATTR = "h5netcdf_crop_publish_id"
VERSION_ATTR = "h5netcdf_crop_version"
STATUS_ATTR = "h5netcdf_crop_status"
ATTEMPT_ATTR = "h5netcdf_crop_attempt"
SOURCE_ATTR = "h5netcdf_crop_source"
PLAN_HASH_ATTR = "h5netcdf_crop_plan_hash"
CUMULATIVE_READ_ATTR = "h5netcdf_crop_cumulative_read"

SOURCE_PATH_ATTR = "h5netcdf_source_path"
SOURCE_INDEX_ATTR = "h5netcdf_source_indices"
ANNO_META_SUFFIX = "_meta"
ANNO_ATTR_PREFIX = "h5netcdf_anno_"
SKIPPED_REF_ATTR = "h5netcdf_skipped_ref_attrs"

STATUS_PUBLISHED = "published"
STATUS_INTERRUPTED = "interrupted"

STATE_COMPLETE = "complete"
STATE_DENIED = "denied"
STATE_ACCEPTED = "accepted"
STATE_PARTIAL = "partial"

READ_AMPLIFICATION_FACTOR = 2
METADATA_TOLERANCE_BYTES = 1 * 1024 * 1024
DEFAULT_MEMORY_LIMIT = 48 * 1024 * 1024

_SKIP_ATTRS = {
    "CLASS",
    "NAME",
    "DIMENSION_LIST",
    "REFERENCE_LIST",
}


class CropError(Exception):
    """Base class for crop/handoff failures."""


class InterruptCrop(CropError):
    """Raise from a progress hook to request a controlled, resumable stop."""


class PublishConflict(CropError):
    """Raised when a destination belongs to a different publish edition."""


@dataclasses.dataclass
class Annotation:
    """A region annotation ("on-site note") on a source variable.

    Parameters
    ----------
    name : str
        Unique annotation name.
    target : str
        HDF5 path of the annotated source variable.
    region : dict
        Mapping of dimension name to ``slice``, integer array/list or boolean
        array, expressed in source coordinates.
    origin : str
        Free-form provenance string (who/which run produced the note).
    """

    name: str
    target: str
    region: Mapping
    origin: str = ""

    def __post_init__(self):
        self.region = dict(self.region)


@dataclasses.dataclass
class ChunkStat:
    """Chunk-level read accounting for one source variable."""

    source_path: str
    hit_chunks: int
    allocated_hits: int
    fill_hits: int
    hit_compressed_bytes: int
    read_bytes: int


@dataclasses.dataclass
class AnnotationRecord:
    """Publish-time decision for one annotation."""

    name: str
    target: str
    origin: str
    state: str
    source_region: dict
    accepted_region_source: dict
    accepted_region_dest: dict
    denied_region: dict = dataclasses.field(default_factory=dict)
    reasons: list = dataclasses.field(default_factory=list)

    @property
    def reopened(self):
        return self.state in (STATE_ACCEPTED, STATE_PARTIAL)

    def as_dict(self):
        return dataclasses.asdict(self)


@dataclasses.dataclass
class DatasetRecord:
    """Provenance record for one retained variable / coordinate."""

    name: str
    source_path: str
    dest_path: str
    dimensions: tuple
    indices: dict
    state: str
    is_coordinate: bool
    skipped_ref_attrs: list = dataclasses.field(default_factory=list)

    def as_dict(self):
        data = dataclasses.asdict(self)
        data["dimensions"] = list(self.dimensions)
        return data


@dataclasses.dataclass
class CropReport:
    """Explicit result of a publish attempt."""

    publish_id: str
    status: str
    attempt: int
    source: str
    destination: str
    datasets: list
    annotations: list
    chunk_stats: list
    bytes_read: int | None
    hit_compressed_bytes: int
    memory_peak_bytes: int | None
    memory_limit_bytes: int
    selection: dict
    plan_hash: str

    @property
    def ok(self):
        return self.status == STATUS_PUBLISHED

    @property
    def interrupted(self):
        return self.status == STATUS_INTERRUPTED

    @property
    def denials(self):
        """Annotations that could not be reopened at all."""
        return [record for record in self.annotations if not record.reopened]

    @property
    def partials(self):
        """Annotations reopened only for an evidenced sub-region."""
        return [
            record for record in self.annotations
            if record.state == STATE_PARTIAL
        ]

    @property
    def rejected(self):
        """Every record carrying a rejection reason.

        Includes both fully denied annotations and the denied remainder of a
        partially handed-over annotation.
        """
        return [record for record in self.annotations if record.reasons]

    def denial(self, annotation_name):
        for record in self.denials:
            if record.name == annotation_name:
                return record
        raise KeyError(annotation_name)

    def annotation(self, annotation_name):
        for record in self.annotations:
            if record.name == annotation_name:
                return record
        raise KeyError(annotation_name)

    @property
    def read_amplification(self):
        if not self.bytes_read or not self.hit_compressed_bytes:
            return None
        return self.bytes_read / self.hit_compressed_bytes

    def within_read_budget(self):
        if self.bytes_read is None:
            return True
        allowed = (
            READ_AMPLIFICATION_FACTOR * self.hit_compressed_bytes
            + METADATA_TOLERANCE_BYTES
        )
        return self.bytes_read <= allowed

    def within_memory_budget(self):
        if self.memory_peak_bytes is None:
            return True
        return self.memory_peak_bytes <= self.memory_limit_bytes

    def as_dict(self):
        return {
            "publish_id": self.publish_id,
            "status": self.status,
            "attempt": self.attempt,
            "source": self.source,
            "destination": self.destination,
            "datasets": [record.as_dict() for record in self.datasets],
            "annotations": [record.as_dict() for record in self.annotations],
            "chunk_stats": [dataclasses.asdict(stat) for stat in self.chunk_stats],
            "bytes_read": self.bytes_read,
            "hit_compressed_bytes": self.hit_compressed_bytes,
            "memory_peak_bytes": self.memory_peak_bytes,
            "memory_limit_bytes": self.memory_limit_bytes,
            "selection": _jsonable(self.selection),
            "plan_hash": self.plan_hash,
        }


@dataclasses.dataclass
class VerificationReport:
    """Result of reopening a short scroll and checking every reference."""

    destination: str
    ok: bool
    errors: list
    datasets: list
    annotations: list
    reference_count: int

    def raise_if_invalid(self):
        if not self.ok:
            raise CropError("verification failed: " + "; ".join(self.errors))


class _CountingFileIO(io.FileIO):
    """FileIO counting every byte handed to the HDF5 sec2 driver."""

    def __init__(self, path):
        super().__init__(path, "rb")
        self.bytes_read = 0
        self.read_calls = 0
        self.peak_buffer_bytes = 0

    def read(self, *args, **kwargs):
        data = super().read(*args, **kwargs)
        if data:
            self.bytes_read += len(data)
            self.read_calls += 1
        return data

    def readinto(self, *args, **kwargs):
        count = super().readinto(*args, **kwargs)
        if count:
            self.bytes_read += count
            self.read_calls += 1
        return count


# --------------------------------------------------------------------------- #
# selection handling
# --------------------------------------------------------------------------- #


def _jsonable(value):
    if isinstance(value, Mapping):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.integer, np.floating, np.bool_)):
        return value.item()
    if isinstance(value, slice):
        return {
            "kind": "slice",
            "start": value.start,
            "stop": value.stop,
            "step": value.step,
        }
    return value


def _canonical_selection(selection):
    out = OrderedDict()
    for dim in sorted(selection):
        spec = selection[dim]
        if isinstance(spec, slice):
            out[dim] = {
                "kind": "slice",
                "start": spec.start,
                "stop": spec.stop,
                "step": spec.step,
            }
        else:
            arr = np.asarray(spec)
            if arr.dtype == bool:
                arr = np.flatnonzero(arr)
            out[dim] = {
                "kind": "array",
                "indices": np.asarray(arr, np.int64).tolist(),
            }
    return out


def _plan_hash(source_label, selection, annotations):
    payload = json.dumps(
        {
            "source": source_label,
            "selection": _canonical_selection(selection),
            "annotations": sorted(a.name for a in annotations),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _resolve_dim_spec(spec, size):
    """Normalize a dimension spec to ``("slice", start, stop, step)`` or
    ``("array", sorted_unique_indices, None, None)``."""
    if isinstance(spec, slice):
        start, stop, step = spec.indices(size)
        if step <= 0:
            raise CropError("negative or zero slice steps are not supported")
        return "slice", start, stop, step
    arr = np.asarray(spec)
    if arr.dtype == bool:
        if arr.shape != (size,):
            raise IndexError("boolean index did not match dimension size")
        arr = np.flatnonzero(arr)
    else:
        arr = arr.astype(np.int64, copy=False)
        arr = np.where(arr < 0, arr + size, arr)
        if arr.size and (arr.min() < 0 or arr.max() >= size):
            raise IndexError("selection index out of bounds")
    if arr.size == 0:
        raise CropError("empty selections are not supported")
    return "array", np.unique(arr), None, None


def _output_size(spec):
    if spec[0] == "slice":
        return len(range(spec[1], spec[2], spec[3]))
    return spec[1].size


def _selected_indices(spec):
    if spec[0] == "slice":
        return np.arange(spec[1], spec[2], spec[3], dtype=np.int64)
    return spec[1].astype(np.int64)


def _spec_to_dict(spec):
    """Stable provenance form of a resolved dimension specification."""
    if spec[0] == "slice":
        return {
            "kind": "slice",
            "start": int(spec[1]),
            "stop": int(spec[2]),
            "step": int(spec[3]),
        }
    return {"kind": "array", "indices": spec[1].astype(np.int64).tolist()}


def _runs(indices):
    """Coalesce a sorted index array into contiguous ``(start, stop)`` runs."""
    indices = np.asarray(indices, np.int64)
    if indices.size == 0:
        return []
    breaks = np.flatnonzero(np.diff(indices) != 1)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks + 1, [indices.size]))
    return [(int(indices[s]), int(indices[e - 1]) + 1) for s, e in zip(starts, ends)]


# --------------------------------------------------------------------------- #
# source inspection
# --------------------------------------------------------------------------- #


def _source_fingerprint(path):
    stat = os.stat(path)
    return f"{os.path.abspath(path)}::size={stat.st_size}::mtime={int(stat.st_mtime)}"


def _is_dimension_scale(h5ds):
    return h5ds.attrs.get("CLASS", None) == b"DIMENSION_SCALE"


def _scale_identity(h5ds):
    """Stable identity across reopen runs: the source HDF5 path."""
    return h5ds.name


def _attached_scales(h5ds):
    """Return ``{axis: [scale dataset, ...]}`` via the real HDF5 references."""
    return {axis: list(dim.values()) for axis, dim in enumerate(h5ds.dims)}


def _contains_reference(value):
    import h5py

    if isinstance(value, (h5py.Reference, h5py.RegionReference)):
        return True
    if isinstance(value, np.ndarray) and value.dtype == object:
        return any(
            isinstance(item, (h5py.Reference, h5py.RegionReference))
            for item in value.ravel()
        )
    return False


def _copyable_attrs(h5ds):
    """Return (attrs safe to re-create, names of reference attrs dropped).

    NetCDF dimension references are rebuilt explicitly; any other reference
    typed attribute cannot be remapped by name, so it is dropped and recorded
    instead of silently aliasing a same-named object.
    """
    out = {}
    skipped = []
    for key, value in h5ds.attrs.items():
        if key in _SKIP_ATTRS:
            continue
        if _contains_reference(value):
            skipped.append(key)
            continue
        out[key] = value
    return out, skipped


# --------------------------------------------------------------------------- #
# chunk planning and streaming copies
# --------------------------------------------------------------------------- #


def _simple_space(shape):
    from h5py import h5s

    return h5s.create_simple(tuple(int(s) for s in shape))


def _read_selected(src_h5ds, selected_per_dim, memory_limit=DEFAULT_MEMORY_LIMIT):
    """Read an arbitrary dense selection without multi-axis fancy indexing.

    Used for verification; hyperslab unions are read in bounded row batches so
    a large source dataset is never materialized wholesale.
    """
    from h5py import h5s

    selected_per_dim = [np.asarray(indices, np.int64) for indices in selected_per_dim]
    if not selected_per_dim:
        return src_h5ds[...]
    dtype = src_h5ds.dtype
    inner_count = int(np.prod([arr.size for arr in selected_per_dim[1:]])) or 1
    row_bytes = inner_count * dtype.itemsize
    batch_rows = max(1, memory_limit // max(row_bytes, 1))
    inner_runs = [_runs(indices) for indices in selected_per_dim[1:]]
    out = np.empty(
        tuple(arr.size for arr in selected_per_dim), dtype=dtype
    )
    row_lookup = {
        int(source_index): dest_index
        for dest_index, source_index in enumerate(selected_per_dim[0])
    }
    for run_start, run_stop in _runs(selected_per_dim[0]):
        for block_start in range(run_start, run_stop, batch_rows):
            rows = np.arange(
                block_start, min(block_start + batch_rows, run_stop)
            )
            block_shape = (rows.size,) + tuple(
                arr.size for arr in selected_per_dim[1:]
            )
            buffer = np.empty(block_shape, dtype=dtype)
            if inner_runs:
                filespace = _simple_space(src_h5ds.shape)
                filespace.select_none()
                first = True
                for row in rows:
                    for combo in _cartesian(inner_runs):
                        start = (int(row),) + tuple(run[0] for run in combo)
                        count = (1,) + tuple(
                            run[1] - run[0] for run in combo
                        )
                        filespace.select_hyperslab(
                            start,
                            count,
                            op=h5s.SELECT_SET if first else h5s.SELECT_OR,
                        )
                        first = False
                src_h5ds.id.read(
                    _simple_space(buffer.shape), filespace, buffer
                )
            else:
                filespace = _simple_space(src_h5ds.shape)
                filespace.select_hyperslab((int(rows[0]),), (rows.size,))
                src_h5ds.id.read(
                    _simple_space(buffer.shape), filespace, buffer
                )
            dest_rows = np.array(
                [row_lookup[int(row)] for row in rows], dtype=np.int64
            )
            out_index = (dest_rows,) + tuple(
                np.arange(arr.size) for arr in selected_per_dim[1:]
            )
            out[np.ix_(*out_index)] = buffer
    return out


def _write_selected(dst_h5ds, dest_indices_per_axis, values):
    """Write a dense ``values`` array onto arbitrary destination indices.

    Both memory and file selections are built as paired hyperslab unions,
    which works on every h5py version without multi-axis fancy indexing.
    """
    from h5py import h5s

    memspace = _simple_space(values.shape)
    filespace = _simple_space(dst_h5ds.shape)
    memspace.select_none()
    filespace.select_none()
    axis_blocks = []
    for dest_index in dest_indices_per_axis:
        dest_index = np.asarray(dest_index, np.int64)
        pieces = []
        rank_cursor = 0
        for dest_start, dest_stop in _runs(dest_index):
            count = dest_stop - dest_start
            pieces.append(
                (rank_cursor, rank_cursor + count, dest_start, dest_stop)
            )
            rank_cursor += count
        axis_blocks.append(pieces)
    first = True
    for combo in _cartesian(axis_blocks):
        mem_start = tuple(block[0] for block in combo)
        mem_count = tuple(block[1] - block[0] for block in combo)
        file_start = tuple(block[2] for block in combo)
        file_count = tuple(block[3] - block[2] for block in combo)
        op = h5s.SELECT_SET if first else h5s.SELECT_OR
        memspace.select_hyperslab(mem_start, mem_count, op=op)
        filespace.select_hyperslab(file_start, file_count, op=op)
        first = False
    dst_h5ds.id.write(memspace, filespace, np.ascontiguousarray(values))


def _ensure_buffer_budget(shape, dtype, limit, meter):
    needed = int(np.prod(shape)) * np.dtype(dtype).itemsize
    if needed > limit:
        raise CropError(
            f"single read buffer of {needed} bytes exceeds the memory limit "
            f"of {limit} bytes; refusing to load the full slab"
        )
    if meter is not None:
        meter.peak_buffer_bytes = max(meter.peak_buffer_bytes, needed)
    return needed


def _chunk_plan(chunks, dim_specs):
    hit_set = None
    selected_per_dim = [_selected_indices(spec) for spec in dim_specs]
    for axis, chunk in enumerate(chunks):
        chunk_coords = np.unique(selected_per_dim[axis] // chunk)
        if hit_set is None:
            hit_set = {(int(coord),) for coord in chunk_coords}
        else:
            hit_set = {
                hit + (int(coord),)
                for hit in hit_set
                for coord in chunk_coords
            }
    return hit_set, selected_per_dim


def _stream_chunked(src_h5ds, dst_h5ds, dim_specs, memory_limit, meter):
    chunks = src_h5ds.chunks
    hit_set, selected_per_dim = _chunk_plan(chunks, dim_specs)
    allocated = 0
    fill_hits = 0
    compressed_bytes = 0
    read_before = meter.bytes_read if meter is not None else 0
    dtype = src_h5ds.dtype

    for chunk_coord in sorted(hit_set):
        offset = tuple(coord * chunks[axis] for axis, coord in enumerate(chunk_coord))
        try:
            info = src_h5ds.id.get_chunk_info_by_coord(offset)
        except KeyError:
            info = None
        if info is None or info.size == 0:
            fill_hits += 1
            continue
        allocated += 1
        compressed_bytes += int(info.size)

        chunk_shape = tuple(
            min(chunks[axis], src_h5ds.shape[axis] - offset[axis])
            for axis in range(len(chunks))
        )
        _ensure_buffer_budget(chunk_shape, dtype, memory_limit, meter)
        buffer = np.empty(chunk_shape, dtype=dtype)
        filespace = _simple_space(src_h5ds.shape)
        filespace.select_hyperslab(offset, chunk_shape)
        src_h5ds.id.read(_simple_space(chunk_shape), filespace, buffer)

        local_grids = []
        dest_grids = []
        for axis, (coord, chunk) in enumerate(zip(chunk_coord, chunks)):
            wanted = selected_per_dim[axis]
            in_chunk = wanted[(wanted >= offset[axis]) & (wanted < offset[axis] + chunk_shape[axis])]
            local_index = in_chunk - offset[axis]
            dest_index = np.searchsorted(selected_per_dim[axis], in_chunk)
            local_grids.append(local_index)
            dest_grids.append(dest_index)

        selected_values = buffer[np.ix_(*local_grids)]
        _write_selected(dst_h5ds, dest_grids, selected_values)
        del buffer, selected_values

    read_bytes = meter.bytes_read - read_before if meter is not None else 0
    return ChunkStat(
        source_path=src_h5ds.name,
        hit_chunks=len(hit_set),
        allocated_hits=allocated,
        fill_hits=fill_hits,
        hit_compressed_bytes=compressed_bytes,
        read_bytes=read_bytes,
    )


def _stream_contiguous(src_h5ds, dst_h5ds, dim_specs, memory_limit, meter):
    """Stream a contiguous (non-chunked) dataset in bounded point batches.

    Point selections handle arbitrary, non-contiguous index arrays while each
    in-flight buffer stays below the memory budget.
    """
    from h5py import h5s

    selected_per_dim = [_selected_indices(spec) for spec in dim_specs]
    read_before = meter.bytes_read if meter is not None else 0
    dtype = src_h5ds.dtype
    points_per_element = int(np.prod([arr.size for arr in selected_per_dim[1:]])) or 1
    point_bytes = points_per_element * dtype.itemsize
    batch_rows = max(1, memory_limit // max(point_bytes, 1))

    row_runs = _runs(selected_per_dim[0])
    row_dest_lookup = {
        int(source_index): int(dest_index)
        for dest_index, source_index in enumerate(selected_per_dim[0])
    }
    inner_grids = np.ix_(*selected_per_dim[1:]) if selected_per_dim[1:] else ()

    for run_start, run_stop in row_runs:
        for block_start in range(run_start, run_stop, batch_rows):
            source_rows = np.arange(
                block_start, min(block_start + batch_rows, run_stop)
            )
            block_shape = (source_rows.size,) + tuple(
                arr.size for arr in selected_per_dim[1:]
            )
            _ensure_buffer_budget(block_shape, dtype, memory_limit, meter)
            buffer = np.empty(block_shape, dtype=dtype)
            if selected_per_dim[1:]:
                # Union one hyperslab per (row x inner-run combination), so
                # arbitrary non-contiguous selections on every axis are exact.
                inner_runs = [_runs(indices) for indices in selected_per_dim[1:]]
                filespace = _simple_space(src_h5ds.shape)
                filespace.select_none()
                first = True
                for row in source_rows:
                    for combo in _cartesian(inner_runs):
                        start = (int(row),) + tuple(run[0] for run in combo)
                        count = (1,) + tuple(run[1] - run[0] for run in combo)
                        filespace.select_hyperslab(
                            start,
                            count,
                            op=h5s.SELECT_SET if first else h5s.SELECT_OR,
                        )
                        first = False
                src_h5ds.id.read(_simple_space(buffer.shape), filespace, buffer)
            else:
                filespace = _simple_space(src_h5ds.shape)
                filespace.select_hyperslab(
                    (int(source_rows[0]),), (source_rows.size,)
                )
                src_h5ds.id.read(_simple_space(buffer.shape), filespace, buffer)

            dest_rows = np.array(
                [row_dest_lookup[int(row)] for row in source_rows], dtype=np.int64
            )
            dest_indices = (dest_rows,) + tuple(
                np.arange(arr.size) for arr in selected_per_dim[1:]
            )
            _write_selected(dst_h5ds, dest_indices, buffer)
            del buffer

    read_bytes = meter.bytes_read - read_before if meter is not None else 0
    return ChunkStat(
        source_path=src_h5ds.name,
        hit_chunks=1,
        allocated_hits=1,
        fill_hits=0,
        hit_compressed_bytes=read_bytes,
        read_bytes=read_bytes,
    )


# --------------------------------------------------------------------------- #
# region references
# --------------------------------------------------------------------------- #


def _cartesian(lists):
    if not lists:
        yield ()
        return
    head, *rest = lists
    for item in head:
        for tail in _cartesian(rest):
            yield (item,) + tail


def _write_region_ref(file_id, host_h5ds, attr_name, runs_per_dim):
    from h5py import h5a, h5r, h5s, h5t

    encoded_name = attr_name.encode("utf-8")
    if h5a.exists(host_h5ds.id, encoded_name):
        h5a.delete(host_h5ds.id, encoded_name)
    space = h5s.create_simple(host_h5ds.shape)
    space.select_none()
    first = True
    for combo in _cartesian(runs_per_dim):
        start = tuple(run[0] for run in combo)
        count = tuple(run[1] - run[0] for run in combo)
        op = h5s.SELECT_SET if first else h5s.SELECT_OR
        space.select_hyperslab(start, count, op=op)
        first = False
    if first:
        raise CropError(f"refusing to write empty region reference {attr_name!r}")
    ref = h5r.create(
        file_id, host_h5ds.name.encode("utf-8"), h5r.DATASET_REGION, space
    )
    attr = h5a.create(
        host_h5ds.id,
        encoded_name,
        h5t.STD_REF_DSETREG,
        h5s.create(h5s.SCALAR),
    )
    attr.write(np.array(ref, dtype=object))
    return ref


def _sanitize(name):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return cleaned[:200] or "annotation"


# --------------------------------------------------------------------------- #
# manifest
# --------------------------------------------------------------------------- #


def _write_manifest(dst_h5, dataset_records, anno_records, chunk_stats):
    import h5py

    if CROP_GROUP in dst_h5:
        del dst_h5[CROP_GROUP]
    group = dst_h5.create_group(CROP_GROUP)
    lines = [
        json.dumps({"kind": "dataset", **record.as_dict()})
        for record in dataset_records
    ]
    lines += [
        json.dumps({"kind": "annotation", **record.as_dict()})
        for record in anno_records
    ]
    lines += [
        json.dumps({"kind": "chunk_stat", **dataclasses.asdict(stat)})
        for stat in chunk_stats
    ]
    records_ds = group.create_dataset(
        RECORD_DATASET,
        shape=(len(lines),),
        dtype=h5py.string_dtype(encoding="utf-8"),
        data=lines,
    )
    # Keep the manifest out of the netCDF variable/dimension tables while
    # remaining reachable through plain HDF5/h5py access.
    records_ds.attrs["NAME"] = NOT_A_VARIABLE + b"           0"


def _read_manifest_lines(h5handle):
    if CROP_GROUP not in h5handle or RECORD_DATASET not in h5handle[CROP_GROUP]:
        return []
    raw = h5handle[CROP_GROUP][RECORD_DATASET][...]
    lines = []
    for line in raw:
        if isinstance(line, bytes):
            line = line.decode("utf-8")
        lines.append(json.loads(line))
    return lines


def _read_manifest(h5handle):
    datasets = {}
    annotations = {}
    chunk_stats = []
    for payload in _read_manifest_lines(h5handle):
        kind = payload.get("kind")
        if kind == "dataset":
            datasets[payload["dest_path"]] = payload
        elif kind == "annotation":
            annotations[payload["name"]] = payload
        elif kind == "chunk_stat":
            chunk_stats.append(payload)
    return datasets, annotations, chunk_stats


# --------------------------------------------------------------------------- #
# publish state
# --------------------------------------------------------------------------- #


def _open_publish_state(destination, publish_id, plan_hash):
    if not os.path.exists(destination):
        return False, 1, {}, {}, []
    import h5py

    with h5py.File(destination, "r") as handle:
        if PUBLISH_ID_ATTR not in handle.attrs:
            raise PublishConflict(
                f"{destination!r} exists but is not a cropped edition"
            )
        existing_id = handle.attrs[PUBLISH_ID_ATTR]
        if isinstance(existing_id, bytes):
            existing_id = existing_id.decode("utf-8")
        if existing_id != publish_id:
            raise PublishConflict(
                f"{destination!r} belongs to publish_id {existing_id!r}, "
                f"refusing to overwrite with {publish_id!r}"
            )
        existing_plan = handle.attrs[PLAN_HASH_ATTR]
        if isinstance(existing_plan, bytes):
            existing_plan = existing_plan.decode("utf-8")
        if existing_plan != plan_hash:
            raise PublishConflict(
                "same publish_id but the crop plan (source/selection/"
                "annotations) no longer matches"
            )
        attempt = int(handle.attrs.get(ATTEMPT_ATTR, 1)) + 1
        datasets, annotations, chunk_stats = _read_manifest(handle)
    return True, attempt, datasets, annotations, chunk_stats


# --------------------------------------------------------------------------- #
# crop session
# --------------------------------------------------------------------------- #


class _CropSession:
    def __init__(
        self,
        src_h5,
        dst_h5,
        selection,
        authorization,
        annotations,
        prior_datasets,
        memory_limit,
        meter,
        progress_hook,
    ):
        import h5py

        self._h5py = h5py
        self.src = src_h5
        self.dst = dst_h5
        self.selection = selection
        self.authorization = authorization
        self.annotations = annotations
        self.prior = prior_datasets
        self.memory_limit = memory_limit
        self.meter = meter
        self.progress_hook = progress_hook

        self.scale_map = {}
        self.dataset_records = []
        self.chunk_stats = []
        self.anno_records = []
        self.completed_paths = set()
        self._skipped_attr_map = {}
        self.scale_selection = {}
        self._restore_prior()

    def _build_scale_components(self):
        """Union-find of scales sharing an axis on any dataset.

        Components are keyed by full HDF5 path so two same-named dimensions in
        different groups are never merged.  A selection on any one scale (e.g.
        the coordinate variable ``x``) propagates to every other scale on the
        same physical axis (e.g. an extra same-named tick scale), so no
        attached scale keeps the uncropped length while its variable was
        shortened.
        """
        parent = {}

        def find(node):
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(left, right):
            parent[find(left)] = find(right)

        scale_paths = set()

        def collect(handle):
            for obj in handle.values():
                if isinstance(obj, self._h5py.Group):
                    collect(obj)
                elif isinstance(obj, self._h5py.Dataset):
                    # Every real netCDF dimension has a DIMENSION_SCALE,
                    # whether or not it is currently attached to a variable.
                    if _is_dimension_scale(obj):
                        scale_paths.add(obj.name)
                    for scales in _attached_scales(obj).values():
                        paths = [scale.name for scale in scales]
                        scale_paths.update(paths)
                        for path in paths[1:]:
                            union(paths[0], path)

        collect(self.src["/"])
        components = {}
        for path in scale_paths:
            components.setdefault(find(path), set()).add(path)

        for selected_name, spec in self.selection.items():
            matched = [
                path for path in scale_paths
                if path.split("/")[-1] == selected_name
            ]
            if not matched:
                known = sorted({path.split("/")[-1] for path in scale_paths})
                raise CropError(
                    f"selection dimension {selected_name!r} does not match any "
                    f"dimension scale in the source (known: {known})"
                )
            for root, members in components.items():
                if any(path.split("/")[-1] == selected_name for path in members):
                    for path in members:
                        self.scale_selection[path] = spec

    def _restore_prior(self):
        """Rebuild in-memory state from an interrupted, resumable edition."""
        for dest_path, payload in self.prior.items():
            if dest_path not in self.dst:
                continue
            dest_ds = self.dst[dest_path]
            self.completed_paths.add(dest_path)
            if payload.get("is_coordinate"):
                source_path = payload["source_path"]
                if source_path in self.src:
                    self.scale_map[source_path] = dest_ds
            record = DatasetRecord(
                name=payload["name"],
                source_path=payload["source_path"],
                dest_path=payload["dest_path"],
                dimensions=tuple(payload["dimensions"]),
                indices=payload["indices"],
                state=payload.get("state", STATE_COMPLETE),
                is_coordinate=payload.get("is_coordinate", False),
                skipped_ref_attrs=payload.get("skipped_ref_attrs", []),
            )
            self.dataset_records.append(record)
            self._skipped_attr_map[record.source_path] = record.skipped_ref_attrs
        self._drop_uncommitted()

    def _drop_uncommitted(self):
        """Remove datasets from a previous interrupted attempt that were never
        recorded as complete, so partial writes are not mistaken for handoff.

        Walking a freshly created (empty) destination is harmless.
        """

        def walk(handle):
            for name in list(handle):
                if handle.name == "/" and name == CROP_GROUP:
                    continue
                obj = handle[name]
                if isinstance(obj, self._h5py.Group):
                    walk(obj)
                elif isinstance(obj, self._h5py.Dataset):
                    if obj.name not in self.completed_paths:
                        del handle[name]

        walk(self.dst["/"])

    def run(self):
        self._build_scale_components()
        self._copy_group("/")
        self._rebuild_references()
        self._handle_annotations()
        return self.dataset_records, self.chunk_stats, self.anno_records

    def _copy_group(self, group_path):
        src_group = self.src[group_path]
        dst_group = self._ensure_group(group_path)
        for key, obj in src_group.items():
            if isinstance(obj, self._h5py.Group):
                self._copy_group(obj.name)
            elif isinstance(obj, self._h5py.Dataset):
                if _is_dimension_scale(obj):
                    self._copy_scale(obj, dst_group)
                else:
                    self._copy_variable(obj, dst_group)

    def _ensure_group(self, path):
        if path == "/":
            return self.dst["/"]
        handle = self.dst["/"]
        for part in [item for item in path.split("/") if item]:
            if part not in handle:
                handle = handle.create_group(part)
            else:
                handle = handle[part]
        return handle

    def _dimension_names(self, h5ds):
        if _is_dimension_scale(h5ds) and h5ds.ndim == 1:
            return [h5ds.name.split("/")[-1]]
        names = []
        for axis, scales in _attached_scales(h5ds).items():
            if not scales:
                names.append(f"_phony_axis{axis}_size{h5ds.shape[axis]}")
            else:
                names.append(scales[-1].name.split("/")[-1])
        return names

    def _axis_lookup(self, h5ds):
        """Map every scale name attached to an axis to that axis number.

        An annotation may name the netCDF coordinate (``x``) while an extra
        same-named tick scale is also attached; both resolve to the axis.
        """
        lookup = {}
        for axis, scales in _attached_scales(h5ds).items():
            if not scales:
                lookup[f"_phony_axis{axis}_size{h5ds.shape[axis]}"] = axis
            for scale in scales:
                lookup[scale.name.split("/")[-1]] = axis
        return lookup

    def _axis_spec(self, h5ds, axis, scales_on_axis):
        """Resolve the propagated selection for one axis."""
        size = h5ds.shape[axis]
        for scale in scales_on_axis:
            spec_source = self.scale_selection.get(scale.name)
            if spec_source is not None:
                return _resolve_dim_spec(spec_source, size)
        for scale in scales_on_axis:
            name = scale.name.split("/")[-1]
            if name in self.selection:
                return _resolve_dim_spec(self.selection[name], size)
        return ("slice", 0, size, 1)

    def _specs_for(self, h5ds, dim_names):
        specs = []
        index_map = {}
        attached = _attached_scales(h5ds)
        for axis, dim in enumerate(dim_names):
            size = h5ds.shape[axis]
            spec_source = self._selection_for_axis(dim, attached.get(axis, []))
            if spec_source is not None:
                spec = _resolve_dim_spec(spec_source, size)
            else:
                spec = ("slice", 0, size, 1)
            specs.append(spec)
            index_map[dim] = _spec_to_dict(spec)
        return specs, index_map

    def _selection_for_axis(self, dim, scales_on_axis):
        for scale in scales_on_axis:
            if scale.name in self.scale_selection:
                return self.scale_selection[scale.name]
        return self.selection.get(dim)

    def _unique_dest_name(self, group, name, identity):
        if name not in group:
            return name
        existing = group[name]
        if self.scale_map.get(identity) is existing:
            return name
        suffix = 2
        while f"{name}__dup{suffix}" in group:
            suffix += 1
        return f"{name}__dup{suffix}"

    def _copy_scale(self, scale, dst_group):
        identity = _scale_identity(scale)
        if identity in self.scale_map:
            return
        name = scale.name.split("/")[-1]
        if scale.name in self.completed_paths and scale.name in dst_group:
            self.scale_map[identity] = dst_group[scale.name]
            return

        if scale.ndim == 1:
            spec_source = self.scale_selection.get(
                scale.name, self.selection.get(name)
            )
            if spec_source is not None:
                spec = _resolve_dim_spec(spec_source, scale.shape[0])
            else:
                spec = ("slice", 0, scale.shape[0], 1)
            specs = [spec]
            index_map = {name: _spec_to_dict(spec)}
            dim_names = (name,)
        else:
            dim_names = self._dimension_names(scale)
            specs, index_map = self._specs_for(scale, dim_names)

        out_shape = tuple(_output_size(spec) for spec in specs)
        dest_name = self._unique_dest_name(dst_group, name, identity)
        dest = self._create_dest_dataset(dst_group, dest_name, scale, out_shape)
        if scale.chunks is not None:
            stat = _stream_chunked(scale, dest, specs, self.memory_limit, self.meter)
            self.chunk_stats.append(stat)
        else:
            stat = _stream_contiguous(scale, dest, specs, self.memory_limit, self.meter)
            self.chunk_stats.append(stat)

        original_name = scale.attrs.get("NAME")
        if not isinstance(original_name, bytes):
            original_name = (
                original_name.encode("utf-8") if original_name else NOT_A_VARIABLE
            )
        dest.make_scale(original_name)
        dest.attrs[SOURCE_PATH_ATTR] = scale.name
        dest.attrs[SOURCE_INDEX_ATTR] = json.dumps(_jsonable(index_map))
        self._copy_plain_attrs(scale, dest, scale.name)
        self.scale_map[identity] = dest
        self.completed_paths.add(dest.name)
        self.dataset_records.append(
            DatasetRecord(
                name=dest_name,
                source_path=scale.name,
                dest_path=dest.name,
                dimensions=dim_names,
                indices=index_map,
                state=STATE_COMPLETE,
                is_coordinate=True,
                skipped_ref_attrs=self._skipped_for(scale.name),
            )
        )

    def _copy_variable(self, h5ds, dst_group):
        if h5ds.name in self.completed_paths and h5ds.name in self.dst:
            return
        name = h5ds.name.split("/")[-1]
        if h5ds.ndim == 0:
            self._copy_scalar(h5ds, dst_group, name)
            return
        dim_names = self._dimension_names(h5ds)
        specs, index_map = self._specs_for(h5ds, dim_names)
        out_shape = tuple(_output_size(spec) for spec in specs)
        name = h5ds.name.split("/")[-1]
        dest = self._create_dest_dataset(dst_group, name, h5ds, out_shape)
        if h5ds.chunks is not None:
            stat = _stream_chunked(h5ds, dest, specs, self.memory_limit, self.meter)
        else:
            stat = _stream_contiguous(
                h5ds, dest, specs, self.memory_limit, self.meter
            )
        self.chunk_stats.append(stat)
        dest.attrs[SOURCE_PATH_ATTR] = h5ds.name
        dest.attrs[SOURCE_INDEX_ATTR] = json.dumps(_jsonable(index_map))
        self._copy_plain_attrs(h5ds, dest, h5ds.name)
        self.completed_paths.add(dest.name)
        self.dataset_records.append(
            DatasetRecord(
                name=name,
                source_path=h5ds.name,
                dest_path=dest.name,
                dimensions=tuple(dim_names),
                indices=index_map,
                state=STATE_COMPLETE,
                is_coordinate=False,
                skipped_ref_attrs=self._skipped_for(h5ds.name),
            )
        )
        if self.progress_hook is not None:
            self.progress_hook(dest.name, stat.hit_compressed_bytes)

    def _copy_scalar(self, h5ds, dst_group, name):
        dest = dst_group.create_dataset(
            name, data=h5ds[...], dtype=h5ds.dtype
        )
        dest.attrs[SOURCE_PATH_ATTR] = h5ds.name
        dest.attrs[SOURCE_INDEX_ATTR] = json.dumps({})
        self._copy_plain_attrs(h5ds, dest, h5ds.name)
        self.completed_paths.add(dest.name)
        self.dataset_records.append(
            DatasetRecord(
                name=name,
                source_path=h5ds.name,
                dest_path=dest.name,
                dimensions=(),
                indices={},
                state=STATE_COMPLETE,
                is_coordinate=False,
                skipped_ref_attrs=self._skipped_for(h5ds.name),
            )
        )
        if self.progress_hook is not None:
            self.progress_hook(dest.name, 0)

    def _create_dest_dataset(self, dst_group, name, src_h5ds, out_shape):
        kwargs = {}
        if src_h5ds.chunks is not None and out_shape:
            clipped_chunks = tuple(
                min(chunk, size)
                for chunk, size in zip(src_h5ds.chunks, out_shape)
            )
            kwargs["chunks"] = clipped_chunks
            if src_h5ds.compression is not None:
                kwargs["compression"] = src_h5ds.compression
                kwargs["compression_opts"] = src_h5ds.compression_opts
            kwargs["shuffle"] = src_h5ds.shuffle
            kwargs["fletcher32"] = src_h5ds.fletcher32
        return dst_group.create_dataset(
            name,
            shape=out_shape,
            dtype=src_h5ds.dtype,
            fillvalue=src_h5ds.fillvalue,
            **kwargs,
        )

    def _copy_plain_attrs(self, src_h5ds, dest_h5ds, record_key):
        attrs, skipped = _copyable_attrs(src_h5ds)
        for key, value in attrs.items():
            dest_h5ds.attrs[key] = value
        if skipped:
            dest_h5ds.attrs[SKIPPED_REF_ATTR] = json.dumps(skipped)
        self._skipped_map[record_key] = skipped

    @property
    def _skipped_map(self):
        if not hasattr(self, "_skipped_attr_map"):
            self._skipped_attr_map = {}
        return self._skipped_attr_map

    def _skipped_for(self, record_key):
        return self._skipped_map.get(record_key, [])

    def _rebuild_references(self):
        def walk(handle):
            for obj in handle.values():
                if isinstance(obj, self._h5py.Group):
                    walk(obj)
                elif isinstance(obj, self._h5py.Dataset) and not _is_dimension_scale(obj):
                    self._attach_dimension_scales(obj)

        walk(self.dst["/"])

    def _attach_dimension_scales(self, dst_h5ds):
        source_path = dst_h5ds.attrs.get(SOURCE_PATH_ATTR)
        if source_path is None:
            return
        if isinstance(source_path, bytes):
            source_path = source_path.decode("utf-8")
        if source_path not in self.src:
            raise CropError(
                f"source variable {source_path!r} vanished while rebuilding references"
            )
        src_h5ds = self.src[source_path]
        for axis, scales in _attached_scales(src_h5ds).items():
            if not scales:
                continue
            already = {
                attached.name
                for attached in dst_h5ds.dims[axis].values()
            }
            # Rebuild every scale attached to this axis, not just the last
            # one: an extra tick scale sharing the axis must survive the
            # handoff instead of being silently dropped.
            for source_scale in scales:
                target_scale = self.scale_map.get(_scale_identity(source_scale))
                if target_scale is None:
                    raise CropError(
                        f"no rebuilt scale for axis {axis} of {source_path!r}; "
                        "refusing to leave a dangling dimension reference"
                    )
                if target_scale.name not in already:
                    dst_h5ds.dims[axis].attach_scale(target_scale)

    # -- annotations ------------------------------------------------------- #

    def _handle_annotations(self):
        for annotation in self.annotations:
            record = self._plan_annotation(annotation)
            self.anno_records.append(record)
            if not record.reopened:
                continue
            dest_path = self._dest_path_for_source(annotation.target)
            if dest_path is None:
                continue
            dest_ds = self.dst[dest_path]
            dim_names = self._dimension_names(self.src[annotation.target])
            runs_per_dim = []
            for axis, dim in enumerate(dim_names):
                dest_indices = record.accepted_region_dest.get(dim)
                if dest_indices is None:
                    runs_per_dim.append([(0, dest_ds.shape[axis])])
                else:
                    runs_per_dim.append(_runs(np.asarray(dest_indices, np.int64)))
            attr_name = ANNO_ATTR_PREFIX + _sanitize(annotation.name)
            _write_region_ref(
                self.dst.id, dest_ds, attr_name, runs_per_dim
            )
            meta = {
                "name": annotation.name,
                "origin": annotation.origin,
                "source_target": annotation.target,
                "source_region": _jsonable(annotation.region),
                "accepted_region_source": record.accepted_region_source,
                "accepted_region_dest": record.accepted_region_dest,
                "denied_region": record.denied_region,
                "state": record.state,
                "reasons": record.reasons,
                "written_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            }
            dest_ds.attrs[attr_name + ANNO_META_SUFFIX] = json.dumps(meta)

    def _plan_annotation(self, annotation):
        source_region = {}
        accepted_source = {}
        accepted_dest = {}
        reasons = []

        def add_reason(reason):
            if reason not in reasons:
                reasons.append(reason)

        if annotation.target not in self.src:
            return AnnotationRecord(
                name=annotation.name,
                target=annotation.target,
                origin=annotation.origin,
                state=STATE_DENIED,
                source_region=_jsonable(annotation.region),
                accepted_region_source={},
                accepted_region_dest={},
                denied_region=_jsonable(annotation.region),
                reasons=["target_not_retained_in_short_scroll"],
            )

        src_h5ds = self.src[annotation.target]
        dim_names = self._dimension_names(src_h5ds)
        axis_lookup = self._axis_lookup(src_h5ds)
        attached = _attached_scales(src_h5ds)
        seen_axes = set()
        fatal = False
        for dim, raw in annotation.region.items():
            if dim not in axis_lookup:
                add_reason(f"unknown_dimension:{dim}")
                fatal = True
                continue
            axis = axis_lookup[dim]
            if axis in seen_axes:
                add_reason(f"duplicate_region_on_axis:{axis}")
                fatal = True
                continue
            seen_axes.add(axis)
            canonical = dim_names[axis]
            size = src_h5ds.shape[axis]
            note_indices = _selected_indices(_resolve_dim_spec(raw, size))
            source_region[canonical] = note_indices.tolist()

            crop_spec = self._axis_spec(src_h5ds, axis, attached.get(axis, []))
            crop_indices = _selected_indices(crop_spec)
            kept = np.intersect1d(note_indices, crop_indices)
            if kept.size < note_indices.size:
                add_reason("region_exceeds_cropped_window")

            if dim in self.authorization or canonical in self.authorization:
                auth_spec = self.authorization.get(
                    dim, self.authorization.get(canonical)
                )
                allowed = _selected_indices(_resolve_dim_spec(auth_spec, size))
                authorized = np.intersect1d(kept, allowed)
                if authorized.size < kept.size:
                    add_reason("region_exceeds_authorization_boundary")
                kept = authorized
            accepted_source[canonical] = kept.tolist()
            accepted_dest[canonical] = np.searchsorted(
                crop_indices, kept
            ).tolist()

        if fatal:
            return AnnotationRecord(
                name=annotation.name,
                target=annotation.target,
                origin=annotation.origin,
                state=STATE_DENIED,
                source_region=_jsonable(source_region),
                accepted_region_source={},
                accepted_region_dest={},
                reasons=reasons,
            )
        if not accepted_source or any(not v for v in accepted_source.values()):
            add_reason("no_evidence_inside_retained_range")
            return AnnotationRecord(
                name=annotation.name,
                target=annotation.target,
                origin=annotation.origin,
                state=STATE_DENIED,
                source_region=_jsonable(source_region),
                accepted_region_source={},
                accepted_region_dest={},
                denied_region=_jsonable(source_region),
                reasons=reasons,
            )
        denied_region = {
            dim: np.setdiff1d(
                np.asarray(indices), np.asarray(accepted_source[dim])
            ).tolist()
            for dim, indices in source_region.items()
        }
        state = STATE_PARTIAL if reasons else STATE_ACCEPTED
        return AnnotationRecord(
            name=annotation.name,
            target=annotation.target,
            origin=annotation.origin,
            state=state,
            source_region=_jsonable(source_region),
            accepted_region_source=_jsonable(accepted_source),
            accepted_region_dest=_jsonable(accepted_dest),
            denied_region=_jsonable(denied_region),
            reasons=reasons,
        )

    def _dest_path_for_source(self, source_path):
        for record in self.dataset_records:
            if record.source_path == source_path:
                return record.dest_path
        return None


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #


def crop_to_netcdf(
    source,
    destination,
    selection,
    annotations=(),
    authorization=None,
    publish_id=None,
    source_label=None,
    memory_limit_bytes=DEFAULT_MEMORY_LIMIT,
    progress_hook=None,
):
    """Create a sparse, reference-safe short scroll.

    Parameters
    ----------
    source : str or Path
        Source netCDF4/HDF5 file.
    destination : str or Path
        Output file.  An existing destination with the same ``publish_id`` and
        crop plan is resumed; a different edition raises
        :class:`PublishConflict`.
    selection : dict
        Dimension name -> slice / integer array / boolean array.
    annotations : tuple[Annotation]
        Region annotations to hand over.
    authorization : dict, optional
        Approved window in the same shape as ``selection``.  Annotation
        regions outside it are (partly) denied with recorded reasons.
    publish_id : str, optional
        Stable edition identifier.  Derived from the crop plan when omitted.
    source_label : str, optional
        Human-readable source provenance; defaults to an absolute path
        fingerprint including size and mtime.
    memory_limit_bytes : int
        Hard cap for a single read buffer.  Defaults to 48 MiB.
    progress_hook : callable, optional
        Called as ``progress_hook(dest_path, bytes_copied)`` after each
        variable.  Raise :class:`InterruptCrop` from it to persist an
        interruptible edition and get an ``interrupted`` report.

    Returns
    -------
    CropReport
    """
    import h5py

    source = os.fspath(source)
    destination = os.fspath(destination)
    annotations = tuple(annotations)
    authorization = dict(authorization or {})
    annotation_names = [annotation.name for annotation in annotations]
    if len(set(annotation_names)) != len(annotation_names):
        raise CropError("annotation names must be unique within one handoff")
    label = source_label or _source_fingerprint(source)
    plan_hash = _plan_hash(label, selection, annotations)
    if publish_id is None:
        publish_id = f"crop-{plan_hash}"

    resumed, attempt, prior_datasets, _prior_annos, prior_stats = _open_publish_state(
        destination, publish_id, plan_hash
    )

    prior_cumulative = 0
    if resumed:
        import h5py as _h5py

        with _h5py.File(destination, "r") as prior:
            prior_cumulative = int(prior.attrs.get(CUMULATIVE_READ_ATTR, 0))

    meter = _CountingFileIO(source)
    src_h5 = h5py.File(meter, "r")
    dst_h5 = h5py.File(destination, "a" if resumed else "w")
    tracing = tracemalloc.is_tracing()
    if tracing:
        baseline_current, _ = tracemalloc.get_traced_memory()
    else:
        baseline_current = 0

    dataset_records = []
    anno_records = []
    chunk_stats = [
        ChunkStat(**{key: value for key, value in payload.items() if key != "kind"})
        for payload in prior_stats
    ]
    status = STATUS_INTERRUPTED
    interrupted = False
    try:
        dst_h5.attrs[PUBLISH_ID_ATTR] = publish_id
        dst_h5.attrs[VERSION_ATTR] = np.int32(CROP_VERSION)
        dst_h5.attrs[SOURCE_ATTR] = label
        dst_h5.attrs[PLAN_HASH_ATTR] = plan_hash
        dst_h5.attrs[STATUS_ATTR] = STATUS_INTERRUPTED
        dst_h5.attrs[ATTEMPT_ATTR] = np.int32(attempt)
        dst_h5.flush()

        session = _CropSession(
            src_h5=src_h5,
            dst_h5=dst_h5,
            selection=selection,
            authorization=authorization,
            annotations=annotations,
            prior_datasets=prior_datasets,
            memory_limit=memory_limit_bytes,
            meter=meter,
            progress_hook=progress_hook,
        )
        dataset_records, new_stats, anno_records = session.run()
        chunk_stats.extend(new_stats)
        cumulative_read = prior_cumulative + meter.bytes_read
        dst_h5.attrs[CUMULATIVE_READ_ATTR] = np.int64(cumulative_read)
        _write_manifest(dst_h5, dataset_records, anno_records, chunk_stats)
        dst_h5.attrs[STATUS_ATTR] = STATUS_PUBLISHED
        dst_h5.flush()
        status = STATUS_PUBLISHED
    except InterruptCrop:
        interrupted = True
        dataset_records, anno_records, chunk_stats = _persist_partial(
            dst_h5, session if "session" in locals() else None,
            chunk_stats, prior_cumulative + meter.bytes_read,
        )
    finally:
        dst_h5.close()
        src_h5.close()
        meter.close()

    if tracing:
        _, peak = tracemalloc.get_traced_memory()
        memory_peak = peak - baseline_current
    else:
        memory_peak = meter.peak_buffer_bytes

    cumulative_read = prior_cumulative + meter.bytes_read
    report = CropReport(
        publish_id=publish_id,
        status=status,
        attempt=attempt,
        source=label,
        destination=os.path.abspath(destination),
        datasets=dataset_records,
        annotations=anno_records,
        chunk_stats=chunk_stats,
        bytes_read=cumulative_read,
        hit_compressed_bytes=sum(stat.hit_compressed_bytes for stat in chunk_stats),
        memory_peak_bytes=memory_peak,
        memory_limit_bytes=memory_limit_bytes,
        selection=dict(selection),
        plan_hash=plan_hash,
    )
    if interrupted:
        report.status = STATUS_INTERRUPTED
    return report


def _persist_partial(dst_h5, session, chunk_stats, cumulative_read):
    if session is not None:
        dataset_records = session.dataset_records
        anno_records = session.anno_records
        chunk_stats = chunk_stats + session.chunk_stats
    else:
        dataset_records = []
        anno_records = []
    dst_h5.attrs[CUMULATIVE_READ_ATTR] = np.int64(cumulative_read)
    dst_h5.attrs[STATUS_ATTR] = STATUS_INTERRUPTED
    _write_manifest(dst_h5, dataset_records, anno_records, chunk_stats)
    dst_h5.flush()
    return dataset_records, anno_records, chunk_stats


# --------------------------------------------------------------------------- #
# verification / reopen
# --------------------------------------------------------------------------- #


def verify_crop(destination, source=None):
    """Reopen a short scroll and audit every reference and provenance record.

    The destination is reopened through :class:`h5netcdf.File` (the supported
    handoff format) and, in parallel, through raw h5py to dereference the HDF5
    references.  When ``source`` is given, retained values are compared
    against the source indices recorded in the manifest.
    """
    import h5py
    from h5py import h5r

    destination = os.fspath(destination)
    errors = []
    datasets = []
    annotations = []
    reference_count = 0

    nc_file = File(destination, "r")
    raw = h5py.File(destination, "r")
    try:
        manifest_datasets, manifest_annotations, _ = _read_manifest(raw)
        if not manifest_datasets:
            errors.append("missing crop manifest")
        source_handle = h5py.File(source, "r") if source else None
        try:
            for path, payload in manifest_datasets.items():
                if path not in raw:
                    errors.append(f"manifest dataset {path!r} missing on disk")
                    continue
                h5ds = raw[path]
                datasets.append(path)
                reference_count += _audit_dimension_refs(raw, h5ds, payload, errors)
                if source_handle is not None:
                    _audit_values(source_handle, h5ds, payload, errors)
            reference_count += _audit_annotations(
                raw, manifest_annotations, annotations, errors
            )
            _audit_no_empty_refs(raw, errors)
            _audit_publish_status(raw, errors)
        finally:
            if source_handle is not None:
                source_handle.close()
    finally:
        raw.close()
        nc_file.close()

    return VerificationReport(
        destination=os.path.abspath(destination),
        ok=not errors,
        errors=errors,
        datasets=datasets,
        annotations=annotations,
        reference_count=reference_count,
    )


def _audit_publish_status(raw, errors):
    status = raw.attrs.get(STATUS_ATTR)
    if isinstance(status, bytes):
        status = status.decode("utf-8")
    if status not in (STATUS_PUBLISHED, STATUS_INTERRUPTED):
        errors.append(f"unknown publish status {status!r}")


def _audit_dimension_refs(raw, h5ds, payload, errors):
    count = 0
    # A dimension scale is itself the referenced object; it does not carry a
    # DIMENSION_LIST attachment on its own axis.
    if _is_dimension_scale(h5ds):
        if h5ds.attrs.get(SOURCE_PATH_ATTR) is None:
            errors.append(f"{h5ds.name}: scale lacks source provenance")
        return count
    for axis, dim in enumerate(payload.get("dimensions", [])):
        if dim.startswith("_phony_"):
            continue
        refs = list(h5ds.dims[axis].values())
        if not refs:
            errors.append(f"{h5ds.name}: axis {axis} ({dim!r}) has no scale reference")
            continue
        for ref_scale in refs:
            count += 1
            if ref_scale.file.filename != raw.filename:
                errors.append(
                    f"{h5ds.name}: axis {axis} references foreign file "
                    f"{ref_scale.file.filename!r}"
                )
            if ref_scale.attrs.get(SOURCE_PATH_ATTR) is None:
                errors.append(
                    f"{h5ds.name}: attached scale {ref_scale.name!r} lacks provenance"
                )
            if not _is_dimension_scale(ref_scale):
                errors.append(
                    f"{h5ds.name}: attached object {ref_scale.name!r} is not a scale"
                )
    return count


def _audit_values(source_handle, dest_ds, payload, errors):
    source_path = payload["source_path"]
    if source_path not in source_handle:
        errors.append(f"source variable {source_path!r} no longer exists")
        return
    src = source_handle[source_path]
    indices = []
    for axis, dim in enumerate(payload["dimensions"]):
        spec = payload["indices"].get(dim)
        if spec is None:
            indices.append(np.arange(src.shape[axis]))
        elif spec.get("kind") == "slice":
            indices.append(
                np.arange(spec["start"], spec["stop"], spec.get("step") or 1)
            )
        else:
            indices.append(np.asarray(spec["indices"]))
    expected = _read_selected(src, indices) if indices else src[...]
    actual = dest_ds[...]
    if expected.shape != actual.shape:
        errors.append(
            f"{dest_ds.name}: values disagree with source provenance "
            f"(shapes {expected.shape} vs {actual.shape})"
        )
        return
    if np.issubdtype(expected.dtype, np.floating):
        equal = np.array_equal(expected, actual, equal_nan=True)
    else:
        equal = np.array_equal(expected, actual)
    if not equal:
        errors.append(
            f"{dest_ds.name}: values disagree with source provenance "
            f"(shapes {expected.shape} vs {actual.shape})"
        )


def _audit_annotations(raw, manifest_annotations, annotations, errors):
    from h5py import h5r

    count = 0
    for name, payload in manifest_annotations.items():
        attr_name = ANNO_ATTR_PREFIX + _sanitize(name)
        if payload["state"] == STATE_DENIED:
            # A denied annotation must carry a reason and must never leave a
            # region reference behind, even if its target was dropped.
            if not payload.get("reasons"):
                errors.append(f"denied annotation {name!r} has no denial reason")
            target_path = _manifest_dest_path(raw, payload["target"])
            if target_path is not None and target_path in raw:
                if attr_name in raw[target_path].attrs:
                    errors.append(
                        f"annotation {name!r} was denied but a reference exists"
                    )
            continue
        target_path = _manifest_dest_path(raw, payload["target"])
        if target_path is None or target_path not in raw:
            errors.append(
                f"accepted annotation {name!r}: target missing in short scroll"
            )
            continue
        h5ds = raw[target_path]
        if attr_name not in h5ds.attrs:
            errors.append(f"accepted annotation {name!r} has no region reference")
            continue
        count += 1
        ref = h5ds.attrs[attr_name]
        target_id = h5r.dereference(ref, raw.id)
        if target_id is None:
            errors.append(f"annotation {name!r} is an empty reference")
            continue
        space = h5r.get_region(ref, raw.id)
        if space is None or space.get_select_npoints() == 0:
            errors.append(f"annotation {name!r} selects no elements")
            continue
        # HDF5 bounds are returned as (start coordinates, end coordinates).
        start_corner, end_corner = space.get_select_bounds()
        for axis, end in enumerate(end_corner):
            if end >= h5ds.shape[axis]:
                errors.append(
                    f"annotation {name!r} region exceeds dataset shape on axis {axis}"
                )
        annotations.append(attr_name)
    return count


def _manifest_dest_path(raw, source_path):
    for payload in _read_manifest_lines(raw):
        if (
            payload.get("kind") == "dataset"
            and payload.get("source_path") == source_path
        ):
            return payload["dest_path"]
    return None


def _audit_no_empty_refs(raw, errors):
    import h5py
    from h5py import h5r

    def walk(obj):
        for key, value in list(obj.attrs.items()):
            if isinstance(value, (h5py.Reference, h5py.RegionReference)):
                if h5r.dereference(value, raw.id) is None:
                    errors.append(f"{obj.name}: empty reference at attribute {key!r}")
            elif isinstance(value, np.ndarray) and value.dtype == object:
                for item in value.ravel():
                    if isinstance(item, (h5py.Reference, h5py.RegionReference)):
                        if h5r.dereference(item, raw.id) is None:
                            errors.append(
                                f"{obj.name}: empty reference inside attribute {key!r}"
                            )
        for child in obj.values():
            if isinstance(child, h5py.Group):
                walk(child)

    walk(raw["/"])


def get_denials(destination):
    """Return queryable rejection records stored in a short scroll.

    The result contains every annotation manifest record carrying a reason:
    fully denied annotations and the denied remainder (``denied_region``) of
    partially handed-over annotations.
    """
    import h5py

    destination = os.fspath(destination)
    with h5py.File(destination, "r") as handle:
        _, annotations, _ = _read_manifest(handle)
    return [
        payload
        for payload in annotations.values()
        if payload["state"] == STATE_DENIED or payload.get("reasons")
    ]
