import os, tempfile, threading
from numpy.lib import format
from .format import _read_array_header, _write_array_header, write_array
from io import BytesIO, SEEK_END, SEEK_SET
# would prefer numpy.multiply.reduce or numpy.ceil, but has issues on win32,
# since the default dtype is int32 there, even on 64 bit systems, see
# https://stackoverflow.com/q/36278590
from math import prod, ceil

import numpy as np

from .lossless import (
    LosslessAppendError, RowInterval, flatten_batch_shards,
    stage_lossless_shard,
)

class _HeaderInfo():
    def __init__(self, fp):
        version = format.read_magic(fp)
        shape, fortran_order, dtype = _read_array_header(fp, version)
        self.shape, self.fortran_order, self.dtype = (
            shape, fortran_order, dtype
        )

        header_size = fp.tell()
        self.header_size = header_size

        new_header = BytesIO()
        _write_array_header(new_header, {
            "shape": shape,
            "fortran_order": fortran_order,
            "descr": format.dtype_to_descr(dtype)
        })
        self.new_header = new_header.getvalue()

        fp.seek(0, SEEK_END)
        self.data_length = fp.tell() - header_size

        self.is_appendable = len(self.new_header) <= header_size

        self.needs_recovery = not (
            dtype.hasobject or
            self.data_length == prod(shape) * dtype.itemsize
        )

def is_appendable(filename):
    with open(filename, mode="rb") as fp:
        return _HeaderInfo(fp).is_appendable

def needs_recovery(filename):
    with open(filename, mode="rb") as fp:
        return _HeaderInfo(fp).needs_recovery

def ensure_appendable(filename, inplace=False):
    with open(filename, mode="rb+") as fp:
        hi = _HeaderInfo(fp)

        new_header_size = len(hi.new_header)

        if hi.is_appendable:
            return True

        new_header, header_size = hi.new_header, hi.header_size
        data_length = hi.data_length

        # Set buffer size to 16 MiB to hide the Python loop overhead, see
        # https://github.com/numpy/numpy/blob/main/numpy/lib/format.py
        buffersize = min(16 * 1024 ** 2, data_length)
        buffer_count = int(ceil(data_length / buffersize))

        if inplace:
            for i in reversed(range(buffer_count)):
                offset = i * buffersize
                fp.seek(header_size + offset, SEEK_SET)
                content = fp.read(buffersize)
                fp.seek(new_header_size + offset, SEEK_SET)
                fp.write(content)

            fp.seek(0, SEEK_SET)
            fp.write(new_header)

            return True

        dirname, basename = os.path.split(fp.name)

        fp2 = open(tempfile.NamedTemporaryFile(
            prefix=basename, dir=dirname, delete=False
        ).name, 'wb+')
        fp2.write(new_header)

        fp.seek(header_size, SEEK_SET)
        for _ in range(buffer_count):
            fp2.write(fp.read(buffersize))

    fp2.close()
    os.replace(fp2.name, fp.name)

    return True

def recover(filename, zerofill_incomplete=False):
    with open(filename, mode="rb+") as fp:
        hi = _HeaderInfo(fp)
        shape, fortran_order, dtype = hi.shape, hi.fortran_order, hi.dtype
        header_size, data_length = hi.header_size, hi.data_length

        if not hi.needs_recovery:
            return True

        if not hi.is_appendable:
            msg = "header not appendable, please call ensure_appendable first"
            raise ValueError(msg)

        append_axis_itemsize = prod(
            shape[slice(None, None, -1 if fortran_order else 1)][1:]
        ) * dtype.itemsize

        trailing_bytes = data_length % append_axis_itemsize

        if trailing_bytes != 0:
            if zerofill_incomplete is True:
                zero_bytes_to_append = append_axis_itemsize - trailing_bytes
                fp.write(b'\0'*(zero_bytes_to_append))
                data_length += zero_bytes_to_append
            else:
                fp.truncate(header_size + data_length - trailing_bytes)
                data_length -= trailing_bytes

        new_shape = list(shape)
        new_shape[-1 if fortran_order else 0] = \
            data_length // append_axis_itemsize

        fp.seek(0, SEEK_SET)
        _write_array_header(fp, {
            "shape": tuple(new_shape),
            "fortran_order": fortran_order,
            "descr": format.dtype_to_descr(dtype)
        }, header_len=header_size)

    return True

class NpyAppendArray:
    fp = None
    __lock, __is_init, __header_length = threading.Lock(), False, None

    def __init__(
        self, filename, delete_if_exists=False,
        rewrite_header_on_append=True, lossless=False,
        lossless_mode=None, commit_hook=None
    ):
        self.filename = filename
        self.__rewrite_header_on_append = rewrite_header_on_append
        if lossless_mode is not None:
            lossless = lossless_mode
        self.lossless = bool(lossless)
        self.commit_hook = commit_hook

        # Kept explicit so a fresh file can be created by append_batch
        # without a prior call to append().
        self.shape = ()
        self.fortran_order = False
        self.dtype = None
        self.last_append_interval = None
        self.last_batch_interval = None

        if os.path.exists(filename):
            if delete_if_exists:
                os.unlink(filename)
            else:
                self.__init_from_file()

    def __init_from_file(self):
        fp = open(self.filename, "rb+")
        self.fp = fp

        hi = _HeaderInfo(fp)
        self.shape, self.fortran_order, self.dtype, self.__header_length = (
            hi.shape, hi.fortran_order, hi.dtype, hi.header_size
        )

        if self.dtype.hasobject:
            raise ValueError("Object arrays cannot be appended to")

        if not hi.is_appendable and not self.lossless:
            msg = (
                "header of {} not appendable, please call "
                "npy_append_array.ensure_appendable"
            ).format(self.filename)
            raise ValueError(msg)

        if hi.needs_recovery:
            msg = (
                "cannot append to {}: file needs recovery, please call " 
                "npy_append_array.recover"
            ).format(self.filename)
            raise ValueError(msg)

        self.__is_init = True

    def __write_array_header(self):
        fp = self.fp
        fp.seek(0, SEEK_SET)

        _write_array_header(fp, {
            "shape": self.shape,
            "fortran_order": self.fortran_order,
            "descr": format.dtype_to_descr(self.dtype)
        }, header_len = self.__header_length)

    def update_header(self):
        with self.__lock:
            self.__write_array_header()

    def append(self, arr, lossless=None):
        """Append ``arr`` on the growth axis.

        The legacy positional signature is unchanged.  Passing
        ``lossless=True`` (or constructing the object with ``lossless=True``)
        switches to the value-exact single-array path and returns the
        resulting :class:`RowInterval`.  Otherwise the return value is
        ``None`` exactly as before.
        """

        if lossless is True or (lossless is None and self.lossless):
            return self.append_lossless(arr)

        return self.__append_legacy(arr)

    def __append_legacy(self, arr):
        with self.__lock:
            if not self.__is_init:
                with open(self.filename, 'wb') as fp:
                    write_array(fp, arr)
                self.__init_from_file()
                return

            shape = self.shape
            fortran_order = self.fortran_order
            fortran_coeff = -1 if fortran_order else 1

            if shape[::fortran_coeff][1:][::fortran_coeff] != \
            arr.shape[::fortran_coeff][1:][::fortran_coeff]:
                msg = "array shapes can only differ on append axis: " \
                "0 if C order or -1 if fortran order"

                raise ValueError(msg)

            self.fp.seek(0, SEEK_END)

            arr.astype(self.dtype, copy=False).flatten(
                order='F' if self.fortran_order else 'C'
            ).tofile(self.fp)

            self.shape = (*shape[:-1], shape[-1] + arr.shape[-1]) \
                if fortran_order else (shape[0] + arr.shape[0], *shape[1:])

            if self.__rewrite_header_on_append:
                self.__write_array_header()

    # ------------------------------------------------------------------
    # Lossless batch append
    # ------------------------------------------------------------------
    def append_batch(self, shards, lossless=True):
        """Append a batch of shards atomically and value-exactly.

        Every value in every shard must survive conversion to the file's
        dtype unchanged.  Shards are consumed once, may use any byte order or
        strides, and are staged in a temporary file while being validated.
        Nothing is written to the destination unless the entire batch is
        representable.

        Returns the half-open :class:`RowInterval` on the growth axis that
        the batch occupies in the resulting file.  It is also available as
        ``last_append_interval`` / ``last_batch_interval``.

        With ``lossless=False`` this simply appends each shard using the
        regular :meth:`append` behaviour.
        """

        if not lossless:
            intervals = []
            for shard in flatten_batch_shards(shards):
                intervals.append(self.__append_tracked(shard))
            if not intervals:
                return RowInterval(0, 0)
            interval = RowInterval(intervals[0].start, intervals[-1].stop)
            self.last_append_interval = interval
            self.last_batch_interval = interval
            return interval

        with self.__lock:
            if self.__is_init:
                return self.__append_batch_to_existing(shards)
            return self.__append_batch_new_file(shards)

    def __append_tracked(self, arr):
        start = int(self.shape[-1 if self.fortran_order else 0]) \
            if self.__is_init else 0
        self.__append_legacy(arr)
        stop = int(self.shape[-1 if self.fortran_order else 0])
        interval = RowInterval(start, stop)
        self.last_append_interval = interval
        return interval

    @staticmethod
    def __header_for(shape, fortran_order, dtype):
        buf = BytesIO()
        _write_array_header(buf, {
            "shape": tuple(shape),
            "fortran_order": bool(fortran_order),
            "descr": format.dtype_to_descr(dtype),
        })
        return buf.getvalue()

    @staticmethod
    def __stage_path(filename):
        return tempfile.mkstemp(
            prefix=os.path.basename(filename) + ".staged-",
            dir=os.path.dirname(os.path.abspath(filename)),
        )

    def __append_batch_new_file(self, shards):
        iterator = iter(flatten_batch_shards(shards))
        try:
            first = next(iterator)
        except StopIteration:
            return RowInterval(0, 0)

        first = np.asarray(first)
        if first.dtype.hasobject:
            raise ValueError("Object arrays cannot be appended to")
        if first.ndim == 0:
            raise ValueError("a batch shard needs at least one dimension")

        dtype = first.dtype
        # Mirror numpy.save/write_array: a Fortran-only contiguous array
        # produces a Fortran-ordered file, everything else is C order.
        fortran_order = bool(first.flags.f_contiguous and
                             not first.flags.c_contiguous)
        if fortran_order:
            row_shape = tuple(first.shape[:-1])
        else:
            row_shape = tuple(first.shape[1:])

        def all_shards():
            yield first
            yield from iterator

        stage_fd, stage_path = self.__stage_path(self.filename)
        os.close(stage_fd)
        target_path = None
        try:
            with open(stage_path, "wb+") as out:
                row_count = 0
                for shard_index, shard in enumerate(all_shards()):
                    n_rows, _ = stage_lossless_shard(
                        shard, out, dtype, row_shape, fortran_order,
                        shard_index=shard_index, batch_row_offset=row_count,
                        file_row_offset=row_count,
                        abort=self.__staging_hook,
                    )
                    row_count += n_rows

            fd, target_path = self.__stage_path(self.filename)
            final_shape = (row_count, *row_shape) if not fortran_order else \
                (*row_shape, row_count)
            with os.fdopen(fd, "wb") as target:
                target.write(self.__header_for(
                    final_shape, fortran_order, dtype
                ))
                with open(stage_path, "rb") as staged:
                    while True:
                        chunk = staged.read(16 * 1024 ** 2)
                        if not chunk:
                            break
                        target.write(chunk)
                target.flush()
                os.fsync(target.fileno())

            self.__call_commit_hook("before_replace", target_path)
            os.replace(target_path, self.filename)
            target_path = None

            self.__init_from_file()
            interval = RowInterval(0, row_count)
            self.last_append_interval = interval
            self.last_batch_interval = interval
            return interval
        finally:
            for path in (stage_path, target_path):
                if path is not None and os.path.exists(path):
                    os.unlink(path)

    def __append_batch_to_existing(self, shards):
        shape = self.shape
        fortran_order = self.fortran_order
        axis = -1 if fortran_order else 0
        row_shape = tuple(shape[:axis]) if fortran_order else tuple(shape[1:])
        old_rows = int(shape[axis])

        stage_fd, stage_path = self.__stage_path(self.filename)
        os.close(stage_fd)
        try:
            with open(stage_path, "wb+") as out:
                batch_rows = 0
                for shard_index, shard in enumerate(
                    flatten_batch_shards(shards)
                ):
                    n_rows, _ = stage_lossless_shard(
                        shard, out, self.dtype, row_shape, fortran_order,
                        shard_index=shard_index, batch_row_offset=batch_rows,
                        file_row_offset=old_rows + batch_rows,
                        abort=self.__staging_hook,
                    )
                    batch_rows += n_rows

            if batch_rows == 0:
                interval = RowInterval(old_rows, old_rows)
                self.last_append_interval = interval
                self.last_batch_interval = interval
                return interval

            new_shape = list(shape)
            new_shape[axis] = old_rows + batch_rows
            self.__commit_staged(
                stage_path, tuple(new_shape), old_rows, batch_rows
            )
            interval = RowInterval(old_rows, old_rows + batch_rows)
            self.last_append_interval = interval
            self.last_batch_interval = interval
            return interval
        finally:
            if os.path.exists(stage_path):
                os.unlink(stage_path)

    def __commit_staged(self, stage_path, new_shape, old_rows, batch_rows):
        """Make staged rows visible without ever corrupting the old file.

        If the new header fits in the reserved header area, data is appended
        and only then is the header rewritten.  If the header must grow, a
        complete replacement file is built and atomically renamed into place.
        In both cases a simulated exit at the commit hook leaves the old
        array readable with its original shape and contents.
        """

        new_header = self.__header_for(
            new_shape, self.fortran_order, self.dtype
        )

        if len(new_header) > self.__header_length:
            self.__commit_by_replacement(stage_path, new_header)
            self.shape = new_shape
            return

        old_file_size = os.fstat(self.fp.fileno()).st_size
        try:
            self.fp.seek(0, SEEK_END)
            with open(stage_path, "rb") as staged:
                while True:
                    chunk = staged.read(16 * 1024 ** 2)
                    if not chunk:
                        break
                    self.fp.write(chunk)
            self.fp.flush()
            os.fsync(self.fp.fileno())

            self.__call_commit_hook("before_header", self.filename)

            old_shape = self.shape
            self.shape = new_shape
            try:
                self.__write_array_header()
                self.fp.flush()
                os.fsync(self.fp.fileno())
            except BaseException:
                self.shape = old_shape
                raise
        except BaseException:
            # Roll back extra bytes if the commit did not complete.  A crash
            # (process exit) cannot run this, but the old header then still
            # describes the old rows and NumPy ignores the trailing bytes.
            self.fp.truncate(old_file_size)
            self.fp.seek(0, SEEK_END)
            self.fp.flush()
            raise

    def __commit_by_replacement(self, stage_path, new_header):
        fd, tmp_path = self.__stage_path(self.filename)
        try:
            with os.fdopen(fd, "wb") as tmp:
                tmp.write(new_header)
                self.fp.seek(self.__header_length, SEEK_SET)
                remaining = os.fstat(self.fp.fileno()).st_size - \
                    self.__header_length
                while remaining > 0:
                    chunk = self.fp.read(min(16 * 1024 ** 2, remaining))
                    if not chunk:
                        break
                    tmp.write(chunk)
                    remaining -= len(chunk)
                with open(stage_path, "rb") as staged:
                    while True:
                        chunk = staged.read(16 * 1024 ** 2)
                        if not chunk:
                            break
                        tmp.write(chunk)
                tmp.flush()
                os.fsync(tmp.fileno())

            self.__call_commit_hook("before_replace", tmp_path)
            os.replace(tmp_path, self.filename)
            tmp_path = None

            self.fp.close()
            self.fp = open(self.filename, "rb+")
            self.__header_length = len(new_header)
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def append_lossless(self, arr):
        """Append one array only if every value is exactly representable."""

        return self.append_batch([arr], lossless=True)

    @property
    def row_count(self):
        axis = -1 if self.fortran_order else 0
        return int(self.shape[axis]) if self.__is_init else 0

    @property
    def growth_axis(self):
        """The axis along which rows are appended (0 in C, -1 in Fortran)."""

        return -1 if self.fortran_order else 0

    def row_slice(self, interval=None):
        """Return an index tuple selecting ``interval`` on the growth axis.

        ``interval`` defaults to the last batch appended by a lossless call.
        The result can be used directly with ``numpy.load`` / memmap.
        """

        if interval is None:
            interval = self.last_append_interval
        if interval is None:
            raise ValueError("no append interval recorded yet")
        if not self.fortran_order:
            return (slice(interval.start, interval.stop),)
        return (Ellipsis, slice(interval.start, interval.stop))

    def __staging_hook(self, phase, shard_index, row):
        self.__call_commit_hook(phase, shard_index, row)

    def __call_commit_hook(self, *args):
        hook = self.commit_hook
        if hook is not None:
            hook(*args)

    def close(self):
        with self.__lock:
            if self.__is_init:
                if not self.__rewrite_header_on_append:
                    self.__write_array_header()

                self.fp.close()

                self.__is_init = False

    def __del__(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.__del__()