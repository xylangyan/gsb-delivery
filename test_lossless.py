"""Tests for value-exact ("lossless") batch appends.

Run with ``python test_lossless.py``.  The script uses plain ``assert`` so it
needs no third-party test runner, matching the style of ``test.py``.
"""

import glob
import io
import os
import shutil
import struct
import tempfile
from pathlib import Path

import numpy as np

import npy_append_array
import numpy.lib.format as np_format
from npy_append_array import (
    LosslessAppendError, NpyAppendArray, RowInterval,
    losslessly_representable,
)


def _write_tight_npy(path, array):
    """Write a valid ``.npy`` with no spare header space for shape growth."""

    # A compact but valid dict literal keeps the header under one alignment
    # block, leaving no spare bytes for the shape to grow into.
    body = (
        "{{'descr':'{}','fortran_order':False,'shape':{}}}"
        .format(array.dtype.str, tuple(array.shape))
    ).encode()
    length = len(body) + 1
    pad = np_format.ARRAY_ALIGN - (
        (np_format.MAGIC_LEN + 2 + length) %
        np_format.ARRAY_ALIGN
    )
    header = (
        np_format.magic(1, 0)
        + struct.pack("<H", length + pad)
        + body + b" " * pad + b"\n"
    )
    with open(path, "wb") as fp:
        fp.write(header)
        fp.write(array.tobytes(order="C"))
    return len(header)


def _file_snapshot(path):
    stat = os.stat(path)
    with open(path, "rb") as fp:
        return stat.st_size, fp.read()


def test_value_mask(tmpdir=None):
    assert losslessly_representable(np.array([3.0, 4.0]), "<i2")
    assert not losslessly_representable(np.array([3.0, 4.5]), "<i2")
    assert losslessly_representable(np.array([-32768, 32767]), "<i2")
    assert not losslessly_representable(np.array([32768]), "<i2")
    assert not losslessly_representable(np.array([40000.0]), "<i2")
    assert losslessly_representable(np.array([2 ** 53], dtype="i8"), "f8")
    assert not losslessly_representable(np.array([2 ** 53 + 1], dtype="i8"), "f8")
    assert losslessly_representable(
        np.array([np.nan, 4.0], dtype="f8"), "f8"
    )
    assert not losslessly_representable(np.array([np.inf]), "i2")
    assert losslessly_representable(np.array([True, False]), "<i2")
    assert not losslessly_representable(np.array([2]), "bool")
    # Mixed-sign integer bounds must not rely on NumPy's lossy comparisons.
    assert not losslessly_representable(np.array([2 ** 64 - 1], dtype="u8"), "i8")
    assert losslessly_representable(np.array([2 ** 63 - 1], dtype="i8"), "u8")
    assert losslessly_representable(
        np.array([1 + 0j, 2 + 0j]), "<i2"
    )
    assert not losslessly_representable(np.array([1 + 2j]), "<i2")


def test_reject_then_accept_with_logical_coordinate(tmpdir):
    path = str(tmpdir / "legacy.npy")
    old = np.array([[10, 11], [12, 13]], dtype="<i2")
    np.save(path, old)
    before = _file_snapshot(path)

    # Big-endian, non-contiguous source; every value must survive conversion.
    source = np.array([[-32768, 99, 32767, 98],
                       [7, 8, 9, 10]], dtype=">i2")
    strided = source[:, ::2]
    assert strided.dtype.byteorder == ">"
    assert not strided.flags.c_contiguous

    floats = np.array([[3.0, 4.5], [5.0, 6.0]], dtype="f8")

    with NpyAppendArray(path, lossless=True) as npaa:
        try:
            npaa.append_batch([strided, floats])
        except LosslessAppendError as error:
            assert error.value == 4.5
            # Whole-batch logical coordinate: row 2, column 1.
            assert error.coordinate == (2, 1)
            assert error.row == 2
            assert error.element_coordinate == (1,)
            assert error.flat_index == 5
            assert error.shard_index == 1
            assert error.shard_coordinate == (0, 1)
        else:
            raise AssertionError("batch with 4.5 must be rejected")

    # The rejected batch must not leave the converted first shard behind.
    assert _file_snapshot(path) == before
    assert np.array_equal(np.load(path), old)

    floats[0, 1] = 4.0
    with NpyAppendArray(path, lossless=True) as npaa:
        interval = npaa.append_batch([strided, floats])
        assert interval == RowInterval(2, 6)
        assert interval.count == 4
        assert npaa.last_append_interval == interval
        assert npaa.row_count == 6
        row_slice = npaa.row_slice()

    result = np.load(path, mmap_mode="r")
    expected = np.concatenate([old, strided.astype("<i2"), floats.astype("<i2")])
    assert np.array_equal(result, expected)
    assert result.dtype == np.dtype("<i2")
    # The recorded interval addresses exactly the new rows.
    assert np.array_equal(result[row_slice], expected[2:6])
    assert np.array_equal(
        result[row_slice],
        np.concatenate([strided.astype("<i2"), floats.astype("<i2")]),
    )
    # Exactly one copy of the batch.
    assert result.shape[0] == old.shape[0] + 4
    assert np.array_equal(result[2:], expected[2:])
    assert np.array_equal(result[2:6], expected[2:6])


def test_header_growth_crash_before_replace(tmpdir):
    path = str(tmpdir / "tight.npy")
    old = np.arange(9 * 2, dtype="<i2").reshape(9, 2)
    header_length = _write_tight_npy(path, old)
    assert header_length < 128
    assert not npy_append_array.is_appendable(path)
    assert np.array_equal(np.load(path), old)

    new_rows = np.array([[50, 60], [70, 80]], dtype="<i2")
    before = _file_snapshot(path)

    class SimulatedExit(Exception):
        pass

    def crash_before_replace(phase, *args):
        if phase == "before_replace":
            raise SimulatedExit

    try:
        with NpyAppendArray(
            path, lossless=True, commit_hook=crash_before_replace
        ) as npaa:
            npaa.append_batch([new_rows])
    except SimulatedExit:
        pass
    else:
        raise AssertionError("commit hook should have interrupted the write")

    # The replacement file was never renamed over the old one.
    assert _file_snapshot(path) == before
    reopened = np.load(path)
    assert np.array_equal(reopened, old)

    with NpyAppendArray(path, lossless=True) as npaa:
        interval = npaa.append_batch([new_rows])
        assert interval == RowInterval(9, 11)
        assert npaa.shape == (11, 2)
        row_slice = npaa.row_slice()

    result = np.load(path, mmap_mode="r")
    assert np.array_equal(result[:9], old)
    assert np.array_equal(result[9:11], new_rows)
    assert np.array_equal(result[row_slice], new_rows)
    assert result.shape == (11, 2)


def test_inplace_crash_before_header(tmpdir):
    path = str(tmpdir / "inplace.npy")
    old = np.arange(4, dtype="<i2").reshape(2, 2)
    np.save(path, old)
    new_rows = np.array([[90, 91], [92, 93]], dtype="<i2")
    before = _file_snapshot(path)

    class SimulatedExit(Exception):
        pass

    def crash_before_header(phase, *args):
        if phase == "before_header":
            raise SimulatedExit

    try:
        with NpyAppendArray(
            path, lossless=True, commit_hook=crash_before_header
        ) as npaa:
            npaa.append_batch([new_rows])
    except SimulatedExit:
        pass
    else:
        raise AssertionError("commit hook should have interrupted the write")

    # Extra data was rolled back and the old file is byte-identical.
    assert _file_snapshot(path) == before
    assert np.array_equal(np.load(path), old)


def test_fortran_order_and_byte_order(tmpdir):
    path = str(tmpdir / "fortran.npy")
    old = np.asfortranarray(np.arange(24, dtype=">f4").reshape(2, 3, 4))
    np.save(path, old)
    shard = np.asfortranarray(np.arange(12, dtype="<f4").reshape(2, 3, 2))

    with NpyAppendArray(path, lossless=True) as npaa:
        interval = npaa.append_batch([shard])
        assert interval == RowInterval(4, 6)
        assert npaa.growth_axis == -1

    result = np.load(path)
    assert result.dtype == np.dtype(">f4")
    assert result.flags.f_contiguous
    assert np.array_equal(result, np.concatenate([old, shard], axis=-1))


def test_single_pass_generator(tmpdir):
    path = str(tmpdir / "generator.npy")
    np.save(path, np.array([[0, 0]], dtype="<i2"))

    consumed = []

    def shards():
        for values in ([[1, 2]], [[3, 4]], [[5, 6]]):
            consumed.append(1)
            yield np.array(values, dtype=">i2")

    with NpyAppendArray(path, lossless=True) as npaa:
        interval = npaa.append_batch(shards())
        assert interval == RowInterval(1, 4)

    assert sum(consumed) == 3
    assert np.array_equal(
        np.load(path),
        np.array([[0, 0], [1, 2], [3, 4], [5, 6]], dtype="<i2"),
    )


def test_legacy_append_unchanged(tmpdir):
    path = str(tmpdir / "legacy_append.npy")
    np.save(path, np.array([[1, 2]], dtype="<i2"))

    with NpyAppendArray(path) as npaa:
        assert npaa.append(np.array([[3, 4]], dtype="<i2")) is None
        assert npaa.last_append_interval is None

    assert np.array_equal(
        np.load(path), np.array([[1, 2], [3, 4]], dtype="<i2")
    )


def test_append_lossless_single(tmpdir):
    path = str(tmpdir / "single.npy")
    np.save(path, np.array([[1, 2]], dtype="<i2"))

    with NpyAppendArray(path) as npaa:
        interval = npaa.append(np.array([[3.0, 4.0]]), lossless=True)
        assert interval == RowInterval(1, 2)
        try:
            npaa.append(np.array([[3.0, 4.5]]), lossless=True)
        except LosslessAppendError as error:
            # The array is its own whole batch, so the logical coordinate is
            # (0, 1); the coordinate in the file is (2, 1).
            assert error.coordinate == (0, 1)
            assert error.file_coordinate == (2, 1)
        else:
            raise AssertionError("4.5 must be rejected")

    assert np.array_equal(
        np.load(path), np.array([[1, 2], [3, 4]], dtype="<i2")
    )


def test_fresh_file_batch(tmpdir):
    path = str(tmpdir / "fresh.npy")
    first = np.array([[1.5, 2.5]], dtype=">f8")
    second = np.array([[3.5, 4.5]], dtype="<f8")

    with NpyAppendArray(path, delete_if_exists=True, lossless=True) as npaa:
        interval = npaa.append_batch([first, second])
        assert interval == RowInterval(0, 2)

    result = np.load(path)
    assert result.dtype == np.dtype(">f8")
    assert np.array_equal(result, np.concatenate([first, second]))


def main():
    tmpdir = Path(tempfile.mkdtemp(prefix="npy-lossless-tests-"))
    try:
        for name, function in sorted(globals().items()):
            if name.startswith("test_") and callable(function):
                function(tmpdir)
                print("ok", name)
    finally:
        shutil.rmtree(tmpdir)


if __name__ == "__main__":
    main()
