"""Two-file batch confirmation and crash recovery on top of NpyAppendArray.

The collection program keeps two parallel ``.npy`` files:

* a C-order file that grows on axis 0 (the training features), and
* a Fortran-order file that grows on its last axis (the source line numbers).

One logical source item produces one record on each side.  A batch is only
*published* when both files hold exactly the same items, identified by their
source item ids.  The protocol in this module adds:

1. **Batch confirmation.**  A JSON journal is written (and fsynced) *before*
   any data bytes.  It records the source item ids and the planned byte ranges
   on both sides.  The ``.npy`` headers are only rewritten at commit time, so
   legacy readers keep seeing the last published shape while a batch is in
   flight.
2. **Local recovery.**  On reopen, the journal is reconciled against the
   actual on-disk state (file sizes, array layout and the source ids read
   back from the data region).  A fully landed, id-verified batch is published
   from the same journal item list (never re-appended); anything incomplete or
   carrying a foreign source id is rolled back by truncating only the
   unconfirmed tail.
3. **Repeatable published views.**  A small JSON view marker records every
   published batch.  Views are opened with ``mmap`` and sliced to the recorded
   item count, so reopening a historical view never copies earlier data.
"""

import json
import mmap
import os
from contextlib import contextmanager

import numpy as np
from numpy.lib import format as np_format

from .format import _write_array_header
from .npy_append_array import NpyAppendArray, _HeaderInfo

JOURNAL_SUFFIX = ".journal.json"
VIEW_SUFFIX = ".view.json"

STATE_PREPARED = "prepared"
STATE_COMMITTED = "committed"

JOURNAL_VERSION = 1
VIEW_VERSION = 1


class BatchRecoveryError(RuntimeError):
    """Raised when the paired files cannot be reconciled automatically."""


# ---------------------------------------------------------------------------
# low level helpers
# ---------------------------------------------------------------------------

def _fsync_file(fp):
    fp.flush()
    os.fsync(fp.fileno())


def _fsync_dir(dirname):
    try:
        fd = os.open(dirname, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(path, payload):
    path = os.path.abspath(os.fspath(path))
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=2, sort_keys=True)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_path, path)
    _fsync_dir(os.path.dirname(path))


def _load_json(path):
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


def _remove_if_exists(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    _fsync_dir(os.path.dirname(os.path.abspath(path)))


def _growth_axis(fortran_order):
    return -1 if fortran_order else 0


def _growth_items(shape, fortran_order):
    return shape[_growth_axis(fortran_order)]


def _item_bytes_for(shape, fortran_order, dtype):
    non_growth = shape[:-1] if fortran_order else shape[1:]
    return int(np.prod(non_growth, dtype=np.int64)) * dtype.itemsize


def inspect_npy(path):
    """Return the physical layout of a ``.npy`` file without loading data."""
    with open(path, "rb") as fp:
        hi = _HeaderInfo(fp)
    return {
        "shape": tuple(hi.shape),
        "fortran_order": bool(hi.fortran_order),
        "dtype": hi.dtype,
        "dtype_descr": np_format.dtype_to_descr(hi.dtype),
        "header_size": hi.header_size,
        "data_bytes": hi.data_length,
        "items": _growth_items(hi.shape, hi.fortran_order),
        "item_bytes": _item_bytes_for(hi.shape, hi.fortran_order, hi.dtype),
        "needs_recovery": hi.needs_recovery,
        "is_appendable": hi.is_appendable,
    }


def _data_ndarray(path, shape, dtype, fortran_order, header_size):
    fp = open(path, "rb")
    mm = mmap.mmap(fp.fileno(), 0, access=mmap.ACCESS_READ)
    order = "F" if fortran_order else "C"
    arr = np.ndarray(
        shape=tuple(shape),
        dtype=dtype,
        buffer=mm,
        offset=header_size,
        order=order,
    )
    return arr, mm, fp


def _id_index(ndim, item_index, id_column, fortran_order):
    index = [slice(None)] * ndim
    if fortran_order:
        index[0] = id_column
        index[-1] = item_index
    else:
        index[0] = item_index
        index[-1] = id_column
    return tuple(index)


def _read_id(arr, item_index, id_column, fortran_order):
    value = arr[_id_index(arr.ndim, item_index, id_column, fortran_order)]
    return value.item()


def _growth_slice(arr, item_index, fortran_order):
    index = [slice(None)] * arr.ndim
    index[_growth_axis(fortran_order)] = slice(item_index, item_index + 1)
    return arr[tuple(index)]


def _normalize_ids(item_ids):
    ids = np.asarray(item_ids)
    if ids.ndim != 1:
        raise ValueError("item_ids must be one-dimensional")
    if ids.size == 0:
        raise ValueError("a batch must contain at least one item")
    return [
        int(value) if np.issubdtype(ids.dtype, np.integer) else str(value)
        for value in ids.tolist()
    ]


def _shape_with_items(shape, fortran_order, items):
    shape = list(shape)
    shape[_growth_axis(fortran_order)] = items
    return tuple(shape)


def _write_first_item(path, piece, fortran_order):
    """Create a file whose header forces the intended growth layout.

    A single growth item (e.g. a ``(2, 1)`` Fortran slice) is both C- and
    F-contiguous, so NumPy would otherwise pick C order and later appends
    would grow the wrong axis.  The raw bytes are identical for one item, so
    only the header order needs to be forced.
    """
    order = "F" if fortran_order else "C"
    with open(path, "wb") as fp:
        _write_array_header(fp, {
            "shape": tuple(piece.shape),
            "fortran_order": fortran_order,
            "descr": np_format.dtype_to_descr(piece.dtype),
        })
        piece.flatten(order=order).tofile(fp)
        fp.flush()
        os.fsync(fp.fileno())
    _fsync_dir(os.path.dirname(os.path.abspath(path)))


def _default_journal_path(feature_path):
    return os.fspath(feature_path) + JOURNAL_SUFFIX


def _default_view_path(feature_path):
    return os.fspath(feature_path) + VIEW_SUFFIX


def _baseline_from_file(path):
    info = inspect_npy(path)
    return {
        "exists": True,
        "shape": list(info["shape"]),
        "fortran_order": info["fortran_order"],
        "dtype_descr": info["dtype_descr"],
        "header_size": info["header_size"],
        "data_bytes": info["data_bytes"],
        "items": info["items"],
        "item_bytes": info["item_bytes"],
    }


def _missing_baseline(fortran_order, dtype, item_bytes):
    return {
        "exists": False,
        "shape": None,
        "fortran_order": fortran_order,
        "dtype_descr": np_format.dtype_to_descr(dtype),
        "header_size": None,
        "data_bytes": 0,
        "items": 0,
        "item_bytes": item_bytes,
    }


def _read_ids_from_file(path, id_column, items=None):
    info = inspect_npy(path)
    if items is None:
        items = info["items"]
    if items == 0:
        return []
    shape = _shape_with_items(info["shape"], info["fortran_order"], items)
    arr, mm, fp = _data_ndarray(
        path, shape, info["dtype"], info["fortran_order"],
        info["header_size"],
    )
    try:
        return [
            _read_id(arr, i, id_column, info["fortran_order"])
            for i in range(items)
        ]
    finally:
        mm.close()
        fp.close()


# ---------------------------------------------------------------------------
# paired batch writer
# ---------------------------------------------------------------------------

class PairedBatchWriter:
    """Append confirmed batches to a C-order and a Fortran-order ``.npy``.

    Parameters
    ----------
    feature_path:
        C-order ``.npy`` file holding the training features.
    source_path:
        Fortran-order ``.npy`` file holding the source line numbers.
    feature_id_column, source_id_column:
        Column index holding the source item id on each side.  Both sides are
        required to carry the id so a foreign source record can be detected.
    journal_path, view_path:
        Optional locations of the journal and published-view marker.
    fsync:
        Flush and fsync after every data write and journal update.
    auto_recover:
        Reconcile any leftover journal from a previous run in ``__init__``.

    A writer drives one batch at a time and is not intended for concurrent
    ``write_item`` calls from multiple threads; the underlying per-file
    ``NpyAppendArray`` remains thread-safe on its own.
    """

    def __init__(
        self,
        feature_path,
        source_path,
        journal_path=None,
        view_path=None,
        feature_id_column=0,
        source_id_column=0,
        fsync=True,
        auto_recover=True,
    ):
        self.feature_path = os.path.abspath(os.fspath(feature_path))
        self.source_path = os.path.abspath(os.fspath(source_path))
        self.journal_path = os.path.abspath(os.fspath(
            journal_path or _default_journal_path(self.feature_path)
        ))
        self.view_path = os.path.abspath(os.fspath(
            view_path or _default_view_path(self.feature_path)
        ))
        self.feature_id_column = feature_id_column
        self.source_id_column = source_id_column
        self.fsync = fsync

        self._writers = {}
        self._batch = None
        self._last_report = None

        if os.path.exists(self.feature_path) != os.path.exists(self.source_path):
            raise BatchRecoveryError(
                "exactly one of the paired .npy files exists: {} and {}".format(
                    self.feature_path, self.source_path
                )
            )

        leftover_journal = os.path.exists(self.journal_path)

        if os.path.exists(self.feature_path):
            feature_info = inspect_npy(self.feature_path)
            source_info = inspect_npy(self.source_path)
            if feature_info["fortran_order"]:
                raise BatchRecoveryError(
                    "feature file {} must use C order".format(self.feature_path)
                )
            if not source_info["fortran_order"]:
                raise BatchRecoveryError(
                    "source file {} must use Fortran order".format(self.source_path)
                )
            # A crash between the two header updates can leave the files at
            # different growth counts; recover_pair() reconciles that from the
            # journal, so the strict check only applies to a clean state.
            if not leftover_journal and \
                    feature_info["items"] != source_info["items"]:
                raise BatchRecoveryError(
                    "paired files disagree on published item count: {} vs {}".format(
                        feature_info["items"], source_info["items"]
                    )
                )

        if auto_recover:
            self._last_report = recover_pair(
                self.feature_path,
                self.source_path,
                journal_path=self.journal_path,
                view_path=self.view_path,
                feature_id_column=self.feature_id_column,
                source_id_column=self.source_id_column,
                fsync=self.fsync,
            )

        if os.path.exists(self.feature_path):
            feature_info = inspect_npy(self.feature_path)
            source_info = inspect_npy(self.source_path)
            if feature_info["items"] != source_info["items"]:
                raise BatchRecoveryError(
                    "paired files still disagree on item count after "
                    "recovery: {} vs {}".format(
                        feature_info["items"], source_info["items"]
                    )
                )

    @property
    def last_recovery_report(self):
        return self._last_report

    def _writer_for(self, path):
        if path not in self._writers:
            self._writers[path] = NpyAppendArray(
                path, rewrite_header_on_append=False
            )
        return self._writers[path]

    def _sync(self, path):
        if not self.fsync:
            return
        writer = self._writers.get(path)
        if writer is not None and writer.fp is not None:
            _fsync_file(writer.fp)

    def begin_batch(self, batch_id, feature_arr, source_arr, item_ids):
        """Open a batch and persist its journal before any data is written."""
        if self._batch is not None:
            raise BatchRecoveryError(
                "batch {} is still open".format(self._batch["journal"]["batch_id"])
            )
        if os.path.exists(self.journal_path):
            raise BatchRecoveryError(
                "a leftover journal {} exists; call recover_pair() (or open "
                "the writer with auto_recover=True) before starting another "
                "batch".format(self.journal_path)
            )

        feature_arr = np.ascontiguousarray(feature_arr)
        source_arr = np.asfortranarray(source_arr)
        item_ids = _normalize_ids(item_ids)
        count = len(item_ids)

        if feature_arr.shape[0] != count or source_arr.shape[-1] != count:
            raise ValueError(
                "array item counts do not match item_ids: {}, {}, {}".format(
                    feature_arr.shape[0], source_arr.shape[-1], count
                )
            )
        if feature_arr.ndim < 2 or source_arr.ndim < 2:
            raise ValueError("feature and source arrays need at least two axes")
        if self.feature_id_column >= feature_arr.shape[-1]:
            raise ValueError("feature_id_column out of range")
        if self.source_id_column >= source_arr.shape[0]:
            raise ValueError("source_id_column out of range")

        feature_ids = [
            _read_id(feature_arr, i, self.feature_id_column, False)
            for i in range(count)
        ]
        source_ids = [
            _read_id(source_arr, i, self.source_id_column, True)
            for i in range(count)
        ]
        if feature_ids != item_ids or source_ids != item_ids:
            raise ValueError(
                "source item ids embedded in the arrays do not match item_ids"
            )

        if os.path.exists(self.feature_path):
            feature_baseline = _baseline_from_file(self.feature_path)
            source_baseline = _baseline_from_file(self.source_path)
            feature_info = inspect_npy(self.feature_path)
            source_info = inspect_npy(self.source_path)
            if feature_info["dtype"] != feature_arr.dtype:
                raise ValueError("feature dtype differs from existing file")
            if source_info["dtype"] != source_arr.dtype:
                raise ValueError("source dtype differs from existing file")
            if feature_info["shape"][1:] != feature_arr.shape[1:]:
                raise ValueError("feature shape can only grow on axis 0")
            if source_info["shape"][:-1] != source_arr.shape[:-1]:
                raise ValueError("source shape can only grow on the last axis")
        else:
            feature_baseline = _missing_baseline(
                False, feature_arr.dtype,
                feature_arr[0].size * feature_arr.dtype.itemsize,
            )
            source_baseline = _missing_baseline(
                True, source_arr.dtype,
                source_arr[:, 0].size * source_arr.dtype.itemsize,
            )

        planned_items = []
        feature_cursor = feature_baseline["data_bytes"]
        source_cursor = source_baseline["data_bytes"]
        for i, item_id in enumerate(item_ids):
            planned_items.append({
                "id": item_id,
                "index": i,
                "feature": {
                    "data_offset": feature_cursor,
                    "bytes": feature_baseline["item_bytes"],
                },
                "source": {
                    "data_offset": source_cursor,
                    "bytes": source_baseline["item_bytes"],
                },
            })
            feature_cursor += feature_baseline["item_bytes"]
            source_cursor += source_baseline["item_bytes"]

        journal = {
            "version": JOURNAL_VERSION,
            "state": STATE_PREPARED,
            "batch_id": str(batch_id),
            "feature_file": self.feature_path,
            "source_file": self.source_path,
            "id_columns": {
                "feature": self.feature_id_column,
                "source": self.source_id_column,
            },
            "item_ids": item_ids,
            "items": planned_items,
            "baseline": {
                "feature": feature_baseline,
                "source": source_baseline,
            },
            "expected": {
                "feature": {
                    "data_bytes": feature_cursor,
                    "items": feature_baseline["items"] + count,
                },
                "source": {
                    "data_bytes": source_cursor,
                    "items": source_baseline["items"] + count,
                },
            },
        }
        _atomic_write_json(self.journal_path, journal)

        self._batch = {
            "journal": journal,
            "feature_arr": feature_arr,
            "source_arr": source_arr,
            "written": 0,
        }

    def write_item(self):
        """Write the next item of the open batch to both files."""
        if self._batch is None:
            raise BatchRecoveryError("no open batch")
        batch = self._batch
        index = batch["written"]
        if index >= len(batch["journal"]["items"]):
            raise BatchRecoveryError("all items of the batch are written")

        feature_piece = _growth_slice(batch["feature_arr"], index, False)
        source_piece = _growth_slice(batch["source_arr"], index, True)

        if not os.path.exists(self.feature_path):
            _write_first_item(self.feature_path, feature_piece, False)
            self._writers.pop(self.feature_path, None)
        else:
            self._writer_for(self.feature_path).append(feature_piece)
        self._sync(self.feature_path)

        if not os.path.exists(self.source_path):
            _write_first_item(self.source_path, source_piece, True)
            self._writers.pop(self.source_path, None)
        else:
            self._writer_for(self.source_path).append(source_piece)
        self._sync(self.source_path)

        batch["written"] += 1
        return index

    def write_remaining(self):
        while self._batch is not None and \
                self._batch["written"] < len(self._batch["journal"]["items"]):
            self.write_item()

    @contextmanager
    def batch(self, batch_id, feature_arr, source_arr, item_ids):
        self.begin_batch(batch_id, feature_arr, source_arr, item_ids)
        try:
            yield self
            self.commit()
        except BaseException:
            self.rollback()
            raise

    def commit(self):
        """Publish the open batch after strict verification on both sides."""
        if self._batch is None:
            raise BatchRecoveryError("no open batch")
        journal = self._batch["journal"]
        count = len(journal["items"])
        if self._batch["written"] != count:
            raise BatchRecoveryError(
                "only {} of {} items were written".format(
                    self._batch["written"], count
                )
            )

        report = _verify_prepared(journal)
        if report["decision"] != "complete":
            raise BatchRecoveryError(
                "batch cannot be committed: {}".format(report)
            )

        self._publish(journal)
        self._batch = None
        return report

    def rollback(self):
        """Discard the open batch, truncating only unconfirmed bytes."""
        if self._batch is None:
            return None
        journal = self._batch["journal"]
        self._close_writers()
        report = _truncate_to_baseline(journal, reason="explicit rollback")
        _remove_if_exists(self.journal_path)
        self._batch = None
        return report

    def _publish(self, journal):
        feature_writer = self._writer_for(self.feature_path)
        source_writer = self._writer_for(self.source_path)
        feature_writer.update_header()
        source_writer.update_header()
        self._sync(self.feature_path)
        self._sync(self.source_path)

        _append_view_entry(self.view_path, journal)

        committed = dict(journal)
        committed["state"] = STATE_COMMITTED
        _atomic_write_json(self.journal_path, committed)
        _remove_if_exists(self.journal_path)

    def _close_writers(self):
        for writer in self._writers.values():
            writer.detach()
        self._writers = {}

    def close(self):
        # Orderly shutdown: an open, uncommitted batch is rolled back so no
        # prepared journal lingers.  A real crash skips close() and leaves the
        # journal on disk, where recover_pair() reconciles it on the next run.
        if self._batch is not None:
            self.rollback()
        else:
            self._close_writers()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def open_view(self, batch_id=None):
        return open_published_view(
            self.feature_path,
            self.source_path,
            view_path=self.view_path,
            batch_id=batch_id,
            feature_id_column=self.feature_id_column,
            source_id_column=self.source_id_column,
        )

    def simulate_power_loss(self):
        """Test hook: drop open descriptors without publishing the batch."""
        self._close_writers()
        self._batch = None


# ---------------------------------------------------------------------------
# recovery
# ---------------------------------------------------------------------------

def _actual_side_state(journal, side):
    path = journal["{}_file".format(side)]
    baseline = journal["baseline"][side]
    if not os.path.exists(path):
        return {
            "exists": False,
            "header_size": baseline["header_size"],
            "data_bytes": 0,
            "items": 0,
            "info": None,
        }
    info = inspect_npy(path)
    return {
        "exists": True,
        "header_size": info["header_size"],
        "data_bytes": info["data_bytes"],
        "items": info["items"],
        "info": info,
    }


def _landed_ids_for_side(journal, side, state):
    """Read the landed batch item ids on one side with a single memory map."""
    baseline = journal["baseline"][side]
    info = state["info"]
    if info is None:
        return [], 0

    unconfirmed_bytes = state["data_bytes"] - baseline["data_bytes"]
    item_bytes = baseline["item_bytes"]
    landed_count = max(0, unconfirmed_bytes // item_bytes)
    if landed_count == 0:
        return [], 0

    total_items = baseline["items"] + landed_count
    shape = _shape_with_items(
        info["shape"], info["fortran_order"], total_items
    )
    arr, mm, fp = _data_ndarray(
        journal["{}_file".format(side)], shape, info["dtype"],
        info["fortran_order"], info["header_size"],
    )
    try:
        ids = [
            _read_id(
                arr,
                baseline["items"] + index,
                journal["id_columns"][side],
                info["fortran_order"],
            )
            for index in range(landed_count)
        ]
    finally:
        mm.close()
        fp.close()
    return ids, landed_count


def _verify_prepared(journal):
    """Compare the journal plan against what actually landed on disk."""
    item_reports = []
    all_landed = True
    ids_match = True

    side_states = {
        side: _actual_side_state(journal, side)
        for side in ("feature", "source")
    }
    landed = {}
    for side in ("feature", "source"):
        landed[side + "_ids"], landed[side + "_count"] = _landed_ids_for_side(
            journal, side, side_states[side]
        )

    for item in journal["items"]:
        index = item["index"]
        entry = {"id": item["id"], "index": index}
        for side in ("feature", "source"):
            state = side_states[side]
            plan = item[side]
            end = plan["data_offset"] + plan["bytes"]
            is_landed = state["exists"] and state["data_bytes"] >= end
            entry["{}_landed".format(side)] = is_landed
            if is_landed:
                actual_id = landed[side + "_ids"][index]
                entry["{}_actual_id".format(side)] = actual_id
                if actual_id != item["id"]:
                    ids_match = False
            else:
                entry["{}_actual_id".format(side)] = None
                all_landed = False
        item_reports.append(entry)

    expected = journal["expected"]
    sizes_match = all(
        side_states[side]["exists"]
        and side_states[side]["data_bytes"] == expected[side]["data_bytes"]
        for side in ("feature", "source")
    )
    cross_ids_match = all(
        entry["feature_actual_id"] == entry["source_actual_id"]
        and entry["feature_actual_id"] == entry["id"]
        for entry in item_reports
        if entry["feature_landed"] and entry["source_landed"]
    )

    complete = all_landed and sizes_match and ids_match and cross_ids_match
    actual_layouts = {}
    for side, state in side_states.items():
        if state["info"] is None:
            actual_layouts[side] = {
                "exists": False,
                "data_bytes": 0,
                "items": 0,
                "shape": None,
                "fortran_order": journal["baseline"][side]["fortran_order"],
                "dtype": journal["baseline"][side]["dtype_descr"],
            }
        else:
            info = state["info"]
            actual_layouts[side] = {
                "exists": True,
                "data_bytes": state["data_bytes"],
                "items": state["items"],
                "shape": info["shape"],
                "fortran_order": info["fortran_order"],
                "dtype": info["dtype_descr"],
                "header_size": info["header_size"],
                "item_bytes": info["item_bytes"],
            }
    return {
        "journal_state": STATE_PREPARED,
        "decision": "complete" if complete else "incomplete",
        "batch_id": journal["batch_id"],
        "item_ids": list(journal["item_ids"]),
        "items": item_reports,
        "actual": actual_layouts,
        "expected": expected,
        "rewritten_bytes": [],
    }


def _truncate_to_baseline(journal, reason):
    rewritten = []
    side_states = {}
    for side in ("feature", "source"):
        path = journal["{}_file".format(side)]
        baseline = journal["baseline"][side]
        if not baseline["exists"]:
            if os.path.exists(path):
                unconfirmed_size = os.path.getsize(path)
                os.unlink(path)
                rewritten.append({
                    "file": path,
                    "offset": 0,
                    "bytes": unconfirmed_size,
                    "action": "deleted_unconfirmed_file",
                })
                _fsync_dir(os.path.dirname(os.path.abspath(path)))
            side_states[side] = {"data_bytes": 0, "items": 0}
            continue

        info = inspect_npy(path)
        baseline_end = baseline["header_size"] + baseline["data_bytes"]
        actual_size = os.path.getsize(path)
        if actual_size < baseline_end:
            raise BatchRecoveryError(
                "{} was truncated into its confirmed region: size {} is "
                "below the last published end {}; confirmed data cannot be "
                "rebuilt from the journal".format(
                    path, actual_size, baseline_end
                )
            )
        if actual_size > baseline_end:
            with open(path, "rb+") as fp:
                fp.truncate(baseline_end)
                fp.flush()
                os.fsync(fp.fileno())
            rewritten.append({
                "file": path,
                "offset": baseline_end,
                "bytes": actual_size - baseline_end,
                "action": "truncated_unconfirmed_tail",
            })

        with open(path, "rb+") as fp:
            _write_array_header(fp, {
                "shape": tuple(baseline["shape"]),
                "fortran_order": baseline["fortran_order"],
                "descr": baseline["dtype_descr"],
            }, header_len=baseline["header_size"])
            fp.flush()
            os.fsync(fp.fileno())
        rewritten.append({
            "file": path,
            "offset": 0,
            "bytes": baseline["header_size"],
            "action": "header_restored_to_baseline",
        })
        side_states[side] = {
            "data_bytes": baseline["data_bytes"],
            "items": baseline["items"],
            "dtype": baseline["dtype_descr"],
            "shape": tuple(baseline["shape"]),
            "fortran_order": baseline["fortran_order"],
        }
        _fsync_dir(os.path.dirname(os.path.abspath(path)))

    return {
        "journal_state": STATE_PREPARED,
        "decision": "rolled_back",
        "batch_id": journal["batch_id"],
        "reason": reason,
        "rewritten_bytes": rewritten,
        "actual": side_states,
    }


def _append_view_entry(view_path, journal):
    if os.path.exists(view_path):
        view = _load_json(view_path)
    else:
        view = {
            "version": VIEW_VERSION,
            "feature_file": journal["feature_file"],
            "source_file": journal["source_file"],
            "id_columns": journal["id_columns"],
            "published": [],
        }

    for entry in view["published"]:
        if entry["batch_id"] == journal["batch_id"]:
            # Crash-window idempotency: the view marker may already contain
            # this batch from a publish that was interrupted further along.
            if entry["item_ids"] != list(journal["item_ids"]) or \
                    entry["items"] != journal["expected"]["feature"]["items"]:
                raise BatchRecoveryError(
                    "batch id {} is already published with different "
                    "content".format(journal["batch_id"])
                )
            return

    side_layouts = {}
    for side in ("feature", "source"):
        path = journal["{}_file".format(side)]
        info = inspect_npy(path)
        expected_data = journal["expected"][side]["data_bytes"]
        if info["data_bytes"] != expected_data:
            raise BatchRecoveryError(
                "{} data bytes {} do not match journal {}".format(
                    path, info["data_bytes"], expected_data
                )
            )
        side_layouts[side] = {
            "data_bytes": expected_data,
            "shape": list(_shape_with_items(
                info["shape"], info["fortran_order"],
                journal["expected"][side]["items"],
            )),
            "header_size": info["header_size"],
            "fortran_order": info["fortran_order"],
            "dtype_descr": info["dtype_descr"],
        }

    feature_baseline = journal["baseline"]["feature"]
    view["published"].append({
        "batch_id": journal["batch_id"],
        "item_ids": list(journal["item_ids"]),
        "start_item": feature_baseline["items"],
        "items": journal["expected"]["feature"]["items"],
        "feature": side_layouts["feature"],
        "source": side_layouts["source"],
    })
    _atomic_write_json(view_path, view)


def _sync_view_from_files(view_path, feature_path, source_path,
                          feature_id_column, source_id_column,
                          batch_id="baseline"):
    feature_info = inspect_npy(feature_path)
    source_info = inspect_npy(source_path)
    if feature_info["items"] != source_info["items"]:
        raise BatchRecoveryError(
            "paired files disagree on item count: {} vs {}".format(
                feature_info["items"], source_info["items"]
            )
        )
    feature_ids = _read_ids_from_file(feature_path, feature_id_column)
    source_ids = _read_ids_from_file(source_path, source_id_column)
    if feature_ids != source_ids:
        raise BatchRecoveryError(
            "source item ids disagree between the paired files"
        )

    view = {
        "version": VIEW_VERSION,
        "feature_file": os.path.abspath(feature_path),
        "source_file": os.path.abspath(source_path),
        "id_columns": {
            "feature": feature_id_column,
            "source": source_id_column,
        },
        "published": [{
            "batch_id": batch_id,
            "item_ids": feature_ids,
            "start_item": 0,
            "items": feature_info["items"],
            "feature": {
                "data_bytes": feature_info["data_bytes"],
                "shape": list(feature_info["shape"]),
                "header_size": feature_info["header_size"],
                "fortran_order": feature_info["fortran_order"],
                "dtype_descr": feature_info["dtype_descr"],
            },
            "source": {
                "data_bytes": source_info["data_bytes"],
                "shape": list(source_info["shape"]),
                "header_size": source_info["header_size"],
                "fortran_order": source_info["fortran_order"],
                "dtype_descr": source_info["dtype_descr"],
            },
        }],
    }
    _atomic_write_json(view_path, view)
    return view


def _verify_view_entry(entry, feature_path, source_path,
                       feature_id_column, source_id_column):
    feature_info = inspect_npy(feature_path)
    source_info = inspect_npy(source_path)
    items = entry["items"]
    if feature_info["items"] < items or source_info["items"] < items:
        raise BatchRecoveryError(
            "published view needs {} items but files only hold {}/{}".format(
                items, feature_info["items"], source_info["items"]
            )
        )

    start = entry["start_item"]
    feature_shape = _shape_with_items(feature_info["shape"], False, items)
    source_shape = _shape_with_items(source_info["shape"], True, items)
    feature_arr, f_mm, f_fp = _data_ndarray(
        feature_path, feature_shape, feature_info["dtype"],
        False, feature_info["header_size"],
    )
    source_arr, s_mm, s_fp = _data_ndarray(
        source_path, source_shape, source_info["dtype"],
        True, source_info["header_size"],
    )
    try:
        feature_ids = [
            _read_id(feature_arr, i, feature_id_column, False)
            for i in range(start, items)
        ]
        source_ids = [
            _read_id(source_arr, i, source_id_column, True)
            for i in range(start, items)
        ]
    finally:
        f_mm.close()
        f_fp.close()
        s_mm.close()
        s_fp.close()

    if feature_ids != entry["item_ids"] or source_ids != entry["item_ids"]:
        raise BatchRecoveryError(
            "published view {} does not match the on-disk source ids".format(
                entry["batch_id"]
            )
        )


def recover_pair(
    feature_path,
    source_path,
    journal_path=None,
    view_path=None,
    feature_id_column=0,
    source_id_column=0,
    auto_commit=True,
    dry_run=False,
    fsync=True,
):
    """Reconcile the paired files with any leftover journal.

    Returns a report describing the actual array layouts, the participating
    source item ids and every unconfirmed byte range that was rewritten.
    ``dry_run`` never modifies anything.
    """
    feature_path = os.path.abspath(os.fspath(feature_path))
    source_path = os.path.abspath(os.fspath(source_path))
    journal_path = os.path.abspath(os.fspath(
        journal_path or _default_journal_path(feature_path)
    ))
    view_path = os.path.abspath(os.fspath(
        view_path or _default_view_path(feature_path)
    ))

    if not os.path.exists(journal_path):
        return _recover_without_journal(
            feature_path, source_path, view_path,
            feature_id_column, source_id_column, dry_run, fsync,
        )

    journal = _load_json(journal_path)
    if journal["state"] == STATE_COMMITTED:
        report = _recover_committed(
            journal, journal_path, view_path,
            feature_id_column, source_id_column, dry_run,
        )
        if not dry_run:
            _remove_if_exists(journal_path)
        return report

    report = _verify_prepared(journal)
    if report["decision"] != "complete":
        if dry_run:
            report["dry_run"] = True
            return report
        rollback_report = _truncate_to_baseline(
            journal,
            reason="incomplete or mismatched batch on reopen",
        )
        _remove_if_exists(journal_path)
        rollback_report["item_report"] = report["items"]
        rollback_report["item_ids"] = list(journal["item_ids"])
        return rollback_report

    if not auto_commit:
        report["decision"] = "awaiting_commit"
        return report
    if dry_run:
        report["decision"] = "would_commit"
        report["dry_run"] = True
        return report

    _publish_from_journal(journal, journal_path, view_path)
    _remove_if_exists(journal_path)
    report["decision"] = "committed"
    return report


def _publish_from_journal(journal, journal_path, view_path):
    for side in ("feature", "source"):
        path = journal["{}_file".format(side)]
        info = inspect_npy(path)
        expected_data = journal["expected"][side]["data_bytes"]
        if info["data_bytes"] != expected_data:
            raise BatchRecoveryError(
                "{} data bytes {} do not match journal {}".format(
                    path, info["data_bytes"], expected_data
                )
            )
        target_shape = _shape_with_items(
            info["shape"], info["fortran_order"],
            journal["expected"][side]["items"],
        )
        with open(path, "rb+") as fp:
            _write_array_header(fp, {
                "shape": target_shape,
                "fortran_order": info["fortran_order"],
                "descr": np_format.dtype_to_descr(info["dtype"]),
            }, header_len=info["header_size"])
            fp.flush()
            os.fsync(fp.fileno())
        _fsync_dir(os.path.dirname(os.path.abspath(path)))

    _append_view_entry(view_path, journal)

    committed = dict(journal)
    committed["state"] = STATE_COMMITTED
    _atomic_write_json(journal_path, committed)


def _recover_committed(journal, journal_path, view_path,
                       feature_id_column, source_id_column, dry_run):
    report = {
        "journal_state": STATE_COMMITTED,
        "decision": "reconciled",
        "batch_id": journal["batch_id"],
        "rewritten_bytes": [],
    }
    for side in ("feature", "source"):
        path = journal["{}_file".format(side)]
        info = inspect_npy(path)
        expected_data = journal["expected"][side]["data_bytes"]
        if info["data_bytes"] != expected_data:
            raise BatchRecoveryError(
                "committed journal expects {} data bytes on {} but found {}".format(
                    expected_data, path, info["data_bytes"]
                )
            )
        target_items = journal["expected"][side]["items"]
        if info["items"] != target_items:
            if dry_run:
                report["decision"] = "would_update_header"
                continue
            target_shape = _shape_with_items(
                info["shape"], info["fortran_order"], target_items
            )
            with open(path, "rb+") as fp:
                _write_array_header(fp, {
                    "shape": target_shape,
                    "fortran_order": info["fortran_order"],
                    "descr": np_format.dtype_to_descr(info["dtype"]),
                }, header_len=info["header_size"])
                fp.flush()
                os.fsync(fp.fileno())

    if not dry_run and not os.path.exists(view_path):
        _append_view_entry(view_path, journal)
    elif not dry_run:
        view = _load_json(view_path)
        if not any(
            entry["batch_id"] == journal["batch_id"]
            for entry in view["published"]
        ):
            _append_view_entry(view_path, journal)

    start = journal["baseline"]["feature"]["items"]
    for side, id_column in (
        ("feature", feature_id_column),
        ("source", source_id_column),
    ):
        path = journal["{}_file".format(side)]
        info = inspect_npy(path)
        shape = _shape_with_items(
            info["shape"], info["fortran_order"],
            journal["expected"][side]["items"],
        )
        arr, mm, fp = _data_ndarray(
            path, shape, info["dtype"], info["fortran_order"],
            info["header_size"],
        )
        try:
            actual = [
                _read_id(arr, i, id_column, info["fortran_order"])
                for i in range(start, journal["expected"][side]["items"])
            ]
        finally:
            mm.close()
            fp.close()
        if actual != journal["item_ids"]:
            raise BatchRecoveryError(
                "committed batch {} fails id verification on {} side".format(
                    journal["batch_id"], side
                )
            )

    return report


def _recover_without_journal(feature_path, source_path, view_path,
                             feature_id_column, source_id_column,
                             dry_run, fsync):
    report = {
        "journal_state": None,
        "decision": "clean",
        "rewritten_bytes": [],
    }
    if not os.path.exists(feature_path):
        if os.path.exists(source_path):
            raise BatchRecoveryError(
                "source file exists without feature file: {}".format(source_path)
            )
        return report

    for path in (feature_path, source_path):
        info = inspect_npy(path)
        if not info["needs_recovery"]:
            continue
        if dry_run:
            report["decision"] = "would_repair"
            continue
        trailing = info["data_bytes"] % info["item_bytes"]
        if trailing:
            end = info["header_size"] + info["data_bytes"] - trailing
            with open(path, "rb+") as fp:
                fp.truncate(end)
                fp.flush()
                os.fsync(fp.fileno())
            report["rewritten_bytes"].append({
                "file": path,
                "offset": end,
                "bytes": trailing,
                "action": "truncated_partial_item",
            })
        whole_items = info["data_bytes"] // info["item_bytes"]
        shape = _shape_with_items(
            info["shape"], info["fortran_order"], whole_items
        )
        with open(path, "rb+") as fp:
            _write_array_header(fp, {
                "shape": shape,
                "fortran_order": info["fortran_order"],
                "descr": np_format.dtype_to_descr(info["dtype"]),
            }, header_len=info["header_size"])
            fp.flush()
            os.fsync(fp.fileno())
        report["decision"] = "repaired"

    if dry_run:
        report["dry_run"] = True
        return report

    if os.path.exists(view_path):
        view = _load_json(view_path)
        latest = view["published"][-1]
        feature_info = inspect_npy(feature_path)
        source_info = inspect_npy(source_path)
        if feature_info["items"] != latest["items"] or \
                source_info["items"] != latest["items"]:
            raise BatchRecoveryError(
                "view marker is ahead of or behind the files; manual "
                "intervention is required"
            )
        _verify_view_entry(
            latest, feature_path, source_path,
            feature_id_column, source_id_column,
        )
    elif fsync:
        _sync_view_from_files(
            view_path, feature_path, source_path,
            feature_id_column, source_id_column,
        )

    feature_info = inspect_npy(feature_path)
    source_info = inspect_npy(source_path)
    report["actual"] = {
        "feature": {
            "data_bytes": feature_info["data_bytes"],
            "items": feature_info["items"],
            "shape": feature_info["shape"],
            "fortran_order": feature_info["fortran_order"],
            "dtype": feature_info["dtype_descr"],
        },
        "source": {
            "data_bytes": source_info["data_bytes"],
            "items": source_info["items"],
            "shape": source_info["shape"],
            "fortran_order": source_info["fortran_order"],
            "dtype": source_info["dtype_descr"],
        },
    }
    return report


# ---------------------------------------------------------------------------
# published views
# ---------------------------------------------------------------------------

class PublishedView:
    """A repeatable read-only logical view over the published item range."""

    def __init__(self, entry, feature_memmap, source_memmap, item_ids, view):
        self.batch_id = entry["batch_id"]
        self.items = entry["items"]
        self.start_item = entry["start_item"]
        self.item_ids = item_ids
        self._feature_memmap = feature_memmap
        self._source_memmap = source_memmap
        self.features = feature_memmap[:entry["items"]]
        if source_memmap.ndim > 1:
            self.sources = source_memmap[..., :entry["items"]]
        else:
            self.sources = source_memmap[:entry["items"]]
        self._view = view

    def close(self):
        for memmap in (self._feature_memmap, self._source_memmap):
            handle = getattr(memmap, "_mmap", None)
            if handle is not None and not handle.closed:
                handle.close()

    def __repr__(self):
        return (
            "PublishedView(batch_id={!r}, items={}, ids={!r})".format(
                self.batch_id, self.items, self.item_ids
            )
        )


def list_published(view_path):
    return [dict(entry) for entry in _load_json(view_path)["published"]]


def open_published_view(
    feature_path,
    source_path,
    view_path=None,
    batch_id=None,
    feature_id_column=0,
    source_id_column=0,
):
    """Open a published view as memory-mapped, shape-sliced arrays.

    ``batch_id`` selects a historical entry; the latest entry is used when it
    is ``None``.  The source ids on both sides are verified against the view
    marker before the view is returned.  No data is copied.
    """
    feature_path = os.path.abspath(os.fspath(feature_path))
    source_path = os.path.abspath(os.fspath(source_path))
    view_path = os.path.abspath(os.fspath(
        view_path or _default_view_path(feature_path)
    ))
    view = _load_json(view_path)

    if batch_id is None:
        entry = view["published"][-1]
    elif isinstance(batch_id, int):
        entry = view["published"][batch_id]
    else:
        matches = [
            candidate for candidate in view["published"]
            if candidate["batch_id"] == batch_id
        ]
        if not matches:
            raise KeyError("unknown batch id: {}".format(batch_id))
        entry = matches[-1]

    _verify_view_entry(
        entry, feature_path, source_path,
        feature_id_column, source_id_column,
    )

    feature_memmap = np.load(feature_path, mmap_mode="r")
    source_memmap = np.load(source_path, mmap_mode="r")

    accumulated_ids = []
    for candidate in view["published"]:
        if candidate["items"] <= entry["items"]:
            accumulated_ids.extend(candidate["item_ids"])
        if candidate["items"] == entry["items"]:
            break

    return PublishedView(
        entry, feature_memmap, source_memmap, accumulated_ids, view
    )
