import os, tempfile, threading
from numpy.lib import format
import numpy as np
from .format import _read_array_header, _write_array_header, write_array
from io import BytesIO, SEEK_END, SEEK_SET
# would prefer numpy.multiply.reduce or numpy.ceil, but has issues on win32,
# since the default dtype is int32 there, even on 64 bit systems, see
# https://stackoverflow.com/q/36278590
from math import prod, ceil

# Maximum number of serialized bytes produced per streaming chunk.  The
# append path never materializes a whole delivery: every library-owned
# buffer (view materialization plus dtype/byte-order conversion) stays at
# about this size, so appending a 512 MiB batch only costs a few MiB of
# additional peak memory.
CHUNK_BYTES = 8 * 1024 ** 2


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


def _growth_axis(ndim, fortran_order):
    """Concrete growth axis index: 0 for C order, last axis for F order."""
    return ndim - 1 if fortran_order else 0


def _non_growth_shape(shape, growth_axis):
    growth_axis = growth_axis % len(shape)
    return tuple(dim for axis, dim in enumerate(shape) if axis != growth_axis)


def _stream_array(fp, arr, target_dtype, fortran_order,
                  chunk_bytes=None):
    """Append ``arr``'s logical elements to ``fp`` in the file data order.

    The delivery is walked in bounded chunks along the real growth axis, so
    reversed (negative stride), strided and transposed views are serialized
    in their logical order and dtype/byte-order conversion only touches one
    chunk at a time.  ``ndarray.tofile`` always traverses in logical C
    order; for a Fortran-ordered file we therefore serialize the transposed
    chunk, whose C-order sequence is exactly the chunk's Fortran-order
    sequence.
    """
    if chunk_bytes is None:
        chunk_bytes = CHUNK_BYTES
    growth_axis = _growth_axis(arr.ndim, fortran_order)
    ndim = arr.ndim
    if ndim == 0:
        raise ValueError("0-dimensional arrays cannot be appended to")

    rest_count = prod(
        arr.shape[axis] for axis in range(ndim) if axis != growth_axis
    )
    item_bytes = max(int(target_dtype.itemsize) * rest_count, 1)
    chunk_items = max(1, chunk_bytes // item_bytes)
    growth_count = arr.shape[growth_axis]

    for start in range(0, growth_count, chunk_items):
        end = min(growth_count, start + chunk_items)
        indexer = tuple(
            slice(None) if axis != growth_axis else slice(start, end)
            for axis in range(ndim)
        )
        chunk = arr[indexer]

        if fortran_order:
            # A C-order copy of the transposed chunk is exactly the
            # Fortran-order byte sequence of the chunk itself.
            payload = np.array(
                chunk.T, dtype=target_dtype, copy=True, order="C"
            )
        else:
            # copy=True gives every chunk its own owned, compact buffer:
            # reversed/strided/transposed views are normalized here and a
            # source that is itself a memory mapping of the roll file (or
            # any other file) is never handed to the write path directly.
            payload = np.array(
                chunk, dtype=target_dtype, copy=True, order="C"
            )

        payload.tofile(fp)


class NpyAppendArray:
    fp = None
    __lock, __is_init, __header_length = threading.Lock(), False, None

    def __init__(
        self, filename, delete_if_exists=False,
        rewrite_header_on_append=True, recover_on_open=True
    ):
        self.filename = filename
        self.__rewrite_header_on_append = rewrite_header_on_append
        self.__recover_on_open = recover_on_open

        if os.path.exists(filename):
            if delete_if_exists:
                os.unlink(filename)
            else:
                self.__init_from_file()

    def __init_from_file(self):
        fp = open(self.filename, "rb+")
        self.fp = fp

        try:
            hi = _HeaderInfo(fp)
            self.shape, self.fortran_order, self.dtype, self.__header_length = (
                hi.shape, hi.fortran_order, hi.dtype, hi.header_size
            )

            if self.dtype.hasobject:
                raise ValueError("Object arrays cannot be appended to")

            if not hi.is_appendable:
                msg = (
                    "header of {} not appendable, please call "
                    "npy_append_array.ensure_appendable"
                ).format(self.filename)
                raise ValueError(msg)

            if self.__recover_on_open:
                self.__reconcile_confirmed(hi)
            elif hi.needs_recovery:
                msg = (
                    "cannot append to {}: file needs recovery, please call "
                    "npy_append_array.recover"
                ).format(self.filename)
                raise ValueError(msg)

            self.__is_init = True
        except BaseException:
            self.__is_init = False
            try:
                fp.close()
            finally:
                self.fp = None
            raise

    def __confirmed_data_end(self):
        return self.__header_length + prod(self.shape) * self.dtype.itemsize

    def __reconcile_confirmed(self, hi=None):
        """Bring the file back to the one version the header can confirm.

        The header is the commit record of a delivery.  Bytes present after
        the header-declared data are the body of an append that never
        committed (process killed or interrupted mid-write); they are
        discarded instead of being used to infer extra columns.  If the
        header promises more data than the file contains, the growth axis is
        shrunk to the last complete append-axis item.  In both cases a later
        re-delivery of the same batch writes every confirmed cell exactly
        once.
        """
        fp = self.fp
        shape = self.shape
        dtype = self.dtype
        header_size = self.__header_length
        growth_axis = _growth_axis(len(shape), self.fortran_order)
        item_bytes = prod(_non_growth_shape(shape, growth_axis)) * dtype.itemsize

        if item_bytes <= 0:
            return

        fp.seek(0, SEEK_END)
        data_length = fp.tell() - header_size
        confirmed_length = prod(shape) * dtype.itemsize

        if data_length == confirmed_length:
            return

        if data_length > confirmed_length:
            # Unconfirmed trailing body: keep only the committed prefix.
            fp.truncate(header_size + confirmed_length)
            fp.flush()
            return

        # The header is ahead of the body: confirm only whole growth items
        # and rewrite the header in its original slot.
        complete_items = data_length // item_bytes
        new_shape = list(shape)
        new_shape[growth_axis] = complete_items
        confirmed_length = complete_items * item_bytes

        if data_length != confirmed_length:
            fp.truncate(header_size + confirmed_length)
            fp.flush()

        self.shape = tuple(new_shape)
        self.__write_array_header()
        fp.flush()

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

    def __create_from_array(self, arr):
        if getattr(arr.dtype, "hasobject", False):
            raise ValueError("Object arrays cannot be appended to")

        if arr.flags.c_contiguous:
            fortran_order = False
        elif arr.flags.f_contiguous:
            fortran_order = True
        else:
            # Matches numpy's header_data_from_array_1_0 default.
            fortran_order = False

        with open(self.filename, "wb") as fp:
            _write_array_header(fp, {
                "shape": tuple(arr.shape),
                "fortran_order": fortran_order,
                "descr": format.dtype_to_descr(arr.dtype)
            })
            # Make sure the buffered header reaches the descriptor before
            # tofile() writes directly through it.
            fp.flush()
            _stream_array(fp, arr, arr.dtype, fortran_order)
            fp.flush()

        self.__init_from_file()

    def append(self, arr):
        with self.__lock:
            if not self.__is_init:
                self.__create_from_array(arr)
                return

            shape = self.shape
            fortran_order = self.fortran_order
            growth_axis = _growth_axis(len(shape), fortran_order)

            if arr.ndim != len(shape) or _non_growth_shape(
                tuple(arr.shape), growth_axis
            ) != _non_growth_shape(shape, growth_axis):
                msg = "array shapes can only differ on append axis: " \
                "0 if C order or -1 if fortran order"

                raise ValueError(msg)

            if getattr(arr.dtype, "hasobject", False) or self.dtype.hasobject:
                raise ValueError("Object arrays cannot be appended to")

            fp = self.fp
            committed_end = self.__confirmed_data_end()

            fp.seek(0, SEEK_END)
            try:
                _stream_array(fp, arr, self.dtype, fortran_order)
                fp.flush()
            except BaseException:
                # Atomic-delivery rollback: remove the partial body so the
                # file and this object stay at the last confirmed version.
                try:
                    fp.truncate(committed_end)
                    fp.flush()
                    fp.seek(0, SEEK_END)
                except OSError:
                    pass
                raise

            new_shape = list(shape)
            new_shape[growth_axis] += arr.shape[growth_axis]
            self.shape = tuple(new_shape)

            if self.__rewrite_header_on_append:
                self.__write_array_header()
                fp.flush()

    def close(self):
        with self.__lock:
            if self.__is_init:
                if not self.__rewrite_header_on_append:
                    self.__write_array_header()
                    self.fp.flush()

                self.fp.close()

                self.__is_init = False
                self.fp = None

    def __del__(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.__del__()
