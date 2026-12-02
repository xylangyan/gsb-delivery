"""Independent-expectation regression tests for NumPy <-> srsly MessagePack.

The spot-check pipeline stores small NumPy readings as srsly MessagePack and
the table once showed two equal readings whose decoded containers differed:
one was a zero-dimensional ``np.ndarray`` and the other a bare NumPy scalar.
These tests pin the ingestion behaviour with hand-written literals (no random
data) so that dtype, shape and element values are checked independently:

* a 0-d array and a raw NumPy scalar with the same displayed value each come
  back with their own container kind, dtype and shape;
* strided views taken from a large array in reverse row order and with
  alternating columns preserve logical row/column order and element types,
  even though the original memory layout is not reproduced;
* a structured sample with fields of different byte orders preserves each
  field's name and byte order separately, even when both fields display the
  same values;
* legal old-version entries that only carry a single dtype description
  (without the structured ``kind`` marker) remain readable from both a frozen
  binary fixture and an in-code legacy wire payload.
"""

import struct
from pathlib import Path

import msgpack
import pytest

pytest.importorskip("numpy", reason="numpy is required for these tests")

import numpy as np
from numpy.testing import assert_array_equal

from srsly import msgpack_dumps, msgpack_loads, read_msgpack, write_msgpack


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# Frozen bytes of an old-version entry in the single-dtype wire shape:
#   {b"nd": True, b"type": "<i4", b"shape": (4,), b"data": <16 raw bytes>}
# It was packed with plain msgpack (never through srsly's NumPy encoder) from
# the hand-written little-endian int32 readings [1, -2, 3, 258].
LEGACY_SINGLE_DTYPE_HEX = (
    "84c4026e64c3c40474797065a33c6934"
    "c40573686170659104c40464617461c410"
    "01000000feffffff0300000002010000"
)
LEGACY_SINGLE_DTYPE_VALUES = [1, -2, 3, 258]


# ---------------------------------------------------------------------------
# Hand-written controls for the two identical readings from the incident:
# each row pairs a zero-dimensional array with the original NumPy scalar
# holding the same displayed value and dtype.
# ---------------------------------------------------------------------------
ZERO_DIM_READING_PAIRS = [
    (np.array(42, dtype=np.int64), np.int64(42), 42),
    (np.array(7, dtype=np.int32), np.int32(7), 7),
    (np.array(3.25, dtype=np.float64), np.float64(3.25), 3.25),
    (np.array(2.5, dtype=np.float32), np.float32(2.5), 2.5),
]


@pytest.mark.parametrize("zero_dim_reading,scalar_reading,expected_value", ZERO_DIM_READING_PAIRS)
def test_zero_dim_array_and_scalar_keep_their_own_kinds(
    zero_dim_reading, scalar_reading, expected_value
):
    # First confirm the hand-written controls really are the two distinct
    # container kinds behind the duplicate-looking table rows.
    assert type(zero_dim_reading) is np.ndarray
    assert zero_dim_reading.ndim == 0
    assert zero_dim_reading.shape == ()
    assert not isinstance(scalar_reading, np.ndarray)
    assert isinstance(scalar_reading, np.generic)
    assert zero_dim_reading.dtype == scalar_reading.dtype
    assert zero_dim_reading.item() == expected_value
    assert scalar_reading.item() == expected_value

    restored_array = msgpack_loads(msgpack_dumps(zero_dim_reading))
    restored_scalar = msgpack_loads(msgpack_dumps(scalar_reading))

    # The 0-d reading must come back as a 0-d array with dtype and data intact.
    assert type(restored_array) is np.ndarray
    assert restored_array.ndim == 0
    assert restored_array.shape == ()
    assert restored_array.dtype == zero_dim_reading.dtype
    assert restored_array.item() == expected_value
    assert_array_equal(restored_array, zero_dim_reading)

    # The scalar reading must come back as the exact original NumPy scalar type.
    assert type(restored_scalar) is type(scalar_reading)
    assert restored_scalar.dtype == scalar_reading.dtype
    assert not isinstance(restored_scalar, np.ndarray)
    assert restored_scalar.item() == expected_value

    # Equal displayed values, but the two readings must stay distinguishable.
    assert restored_array == restored_scalar
    assert type(restored_array) is not type(restored_scalar)


def test_reading_table_persists_both_reading_kinds(tmp_path):
    # The "table" from the spot-check system: one MessagePack file holding a
    # batch of readings, with both container kinds for the same value.
    table = [
        {"reading_id": "zero_dim_int", "reading": np.array(42, dtype=np.int64)},
        {"reading_id": "scalar_int", "reading": np.int64(42)},
        {"reading_id": "zero_dim_float", "reading": np.array(3.25, dtype=np.float64)},
        {"reading_id": "scalar_float", "reading": np.float64(3.25)},
    ]
    table_path = tmp_path / "readings.msgpack"
    write_msgpack(table_path, table)
    loaded_table = read_msgpack(table_path)

    expected_rows = [
        ("zero_dim_int", np.ndarray, (), np.int64, 42),
        ("scalar_int", np.int64, None, np.int64, 42),
        ("zero_dim_float", np.ndarray, (), np.float64, 3.25),
        ("scalar_float", np.float64, None, np.float64, 3.25),
    ]
    assert [row["reading_id"] for row in loaded_table] == [
        row[0] for row in expected_rows
    ]
    for row, (reading_id, kind, shape, dtype, value) in zip(
        loaded_table, expected_rows
    ):
        reading = row["reading"]
        assert row["reading_id"] == reading_id
        assert type(reading) is kind
        assert reading.dtype == np.dtype(dtype)
        if shape is not None:
            assert reading.shape == shape
        assert reading.item() == value


# ---------------------------------------------------------------------------
# Strided-view samples. The large control array holds the literal values
# 1..48; every expected matrix below is written out by hand so the read-back
# row/column order can be checked element by element.
# ---------------------------------------------------------------------------
LARGE_INT = np.arange(1, 49, dtype=np.int64).reshape(6, 8)

EXPECTED_REVERSED_ROWS = [
    [41, 42, 43, 44, 45, 46, 47, 48],
    [33, 34, 35, 36, 37, 38, 39, 40],
    [25, 26, 27, 28, 29, 30, 31, 32],
    [17, 18, 19, 20, 21, 22, 23, 24],
    [9, 10, 11, 12, 13, 14, 15, 16],
    [1, 2, 3, 4, 5, 6, 7, 8],
]

EXPECTED_EVEN_COLUMN_ROWS = [
    [1, 3, 5, 7],
    [9, 11, 13, 15],
    [17, 19, 21, 23],
    [25, 27, 29, 31],
    [33, 35, 37, 39],
    [41, 43, 45, 47],
]

EXPECTED_REVERSED_EVEN_COLUMN_ROWS = [
    [41, 43, 45, 47],
    [33, 35, 37, 39],
    [25, 27, 29, 31],
    [17, 19, 21, 23],
    [9, 11, 13, 15],
    [1, 3, 5, 7],
]

LARGE_FLOAT = np.arange(1, 33, dtype=np.float32).reshape(4, 8)

EXPECTED_ODD_COLUMN_FLOAT_ROWS = [
    [2.0, 4.0, 6.0, 8.0],
    [10.0, 12.0, 14.0, 16.0],
    [18.0, 20.0, 22.0, 24.0],
    [26.0, 28.0, 30.0, 32.0],
]


def _assert_handwritten_matrix(actual, expected_rows, dtype, scalar_type):
    expected = np.array(expected_rows, dtype=dtype)
    assert actual.shape == expected.shape
    assert actual.dtype == expected.dtype
    assert_array_equal(actual, expected)
    for row_index, row in enumerate(expected_rows):
        for column_index, value in enumerate(row):
            element = actual[row_index, column_index]
            assert type(element) is scalar_type
            assert element == value


def test_hand_written_controls_describe_the_strided_views():
    # Confirm the literal oracles match the intended views before serialization.
    assert_array_equal(
        LARGE_INT[::-1], np.array(EXPECTED_REVERSED_ROWS, dtype=np.int64)
    )
    assert_array_equal(
        LARGE_INT[:, ::2], np.array(EXPECTED_EVEN_COLUMN_ROWS, dtype=np.int64)
    )
    assert_array_equal(
        LARGE_INT[::-1, ::2],
        np.array(EXPECTED_REVERSED_EVEN_COLUMN_ROWS, dtype=np.int64),
    )
    assert_array_equal(
        LARGE_FLOAT[:, 1::2],
        np.array(EXPECTED_ODD_COLUMN_FLOAT_ROWS, dtype=np.float32),
    )
    # The samples must genuinely be strided views sharing the control buffer
    # (the reshape base is the flat arange, so check shared memory instead of
    # object identity).
    assert np.shares_memory(LARGE_INT[::-1], LARGE_INT)
    assert not LARGE_INT[::-1].flags["C_CONTIGUOUS"]
    assert np.shares_memory(LARGE_INT[:, ::2], LARGE_INT)
    assert not LARGE_INT[:, ::2].flags["C_CONTIGUOUS"]
    assert np.shares_memory(LARGE_FLOAT[:, 1::2], LARGE_FLOAT)
    assert not LARGE_FLOAT[:, 1::2].flags["C_CONTIGUOUS"]


@pytest.mark.parametrize(
    "view,expected_rows,dtype,scalar_type",
    [
        (LARGE_INT[::-1], EXPECTED_REVERSED_ROWS, np.int64, np.int64),
        (LARGE_INT[:, ::2], EXPECTED_EVEN_COLUMN_ROWS, np.int64, np.int64),
        (
            LARGE_INT[::-1, ::2],
            EXPECTED_REVERSED_EVEN_COLUMN_ROWS,
            np.int64,
            np.int64,
        ),
        (
            LARGE_FLOAT[:, 1::2],
            EXPECTED_ODD_COLUMN_FLOAT_ROWS,
            np.float32,
            np.float32,
        ),
    ],
)
def test_strided_views_restore_order_dtype_and_element_types(
    view, expected_rows, dtype, scalar_type
):
    assert not view.flags["C_CONTIGUOUS"]
    restored = msgpack_loads(msgpack_dumps(view))
    _assert_handwritten_matrix(restored, expected_rows, dtype, scalar_type)
    # Logical row-major bytes must equal the hand-written matrix exactly; the
    # source view's strided memory layout is deliberately not reproduced.
    expected_bytes = np.array(expected_rows, dtype=dtype).tobytes()
    assert restored.tobytes() == expected_bytes


def test_reversed_view_round_trips_through_msgpack_file(tmp_path):
    view_path = tmp_path / "reversed_view.msgpack"
    write_msgpack(view_path, LARGE_INT[::-1])
    restored = read_msgpack(view_path)
    _assert_handwritten_matrix(
        restored, EXPECTED_REVERSED_ROWS, np.int64, np.int64
    )


# ---------------------------------------------------------------------------
# Structured sample mixing byte orders. Both fields carry the same displayed
# values in every row, so value comparison alone cannot catch a swapped or
# byte-order-normalised field; names and raw field bytes are checked apart.
# ---------------------------------------------------------------------------
STRUCTURED_DTYPE = np.dtype(
    [
        ("reading_big_endian", ">i2"),
        ("reading_little_endian", "<i2"),
    ]
)
STRUCTURED_ROWS = [(258, 258), (1, 1), (1000, 1000)]
STRUCTURED_SAMPLE = np.array(STRUCTURED_ROWS, dtype=STRUCTURED_DTYPE)

# Hand-computed on-the-wire field bytes:
#   [258, 1, 1000] as big-endian int16    -> 0102 0001 03e8
#   [258, 1, 1000] as little-endian int16 -> 0201 0100 e803
EXPECTED_BIG_ENDIAN_FIELD_HEX = "0102000103e8"
EXPECTED_LITTLE_ENDIAN_FIELD_HEX = "02010100e803"
EXPECTED_STRUCTURED_VALUES = [258, 1, 1000]


def test_mixed_endian_structured_control_matches_hand_computed_bytes():
    assert STRUCTURED_SAMPLE.dtype.names == (
        "reading_big_endian",
        "reading_little_endian",
    )
    assert STRUCTURED_DTYPE["reading_big_endian"].str == ">i2"
    assert STRUCTURED_DTYPE["reading_little_endian"].str == "<i2"
    assert (
        STRUCTURED_SAMPLE["reading_big_endian"].tobytes().hex()
        == EXPECTED_BIG_ENDIAN_FIELD_HEX
    )
    assert (
        STRUCTURED_SAMPLE["reading_little_endian"].tobytes().hex()
        == EXPECTED_LITTLE_ENDIAN_FIELD_HEX
    )
    # The two fields indeed display identical values row by row.
    assert_array_equal(
        STRUCTURED_SAMPLE["reading_big_endian"],
        STRUCTURED_SAMPLE["reading_little_endian"],
    )


def test_mixed_endian_structured_restores_names_and_each_byte_order():
    blob = msgpack_dumps(STRUCTURED_SAMPLE)
    restored = msgpack_loads(blob)

    # Field names are recovered individually and in declaration order.
    assert restored.dtype.names == (
        "reading_big_endian",
        "reading_little_endian",
    )
    assert restored.dtype.names[0] == "reading_big_endian"
    assert restored.dtype.names[1] == "reading_little_endian"
    assert list(restored.dtype.fields) == [
        "reading_big_endian",
        "reading_little_endian",
    ]

    # Each field's original byte order and dtype description are checked
    # separately rather than via the shared displayed values.
    assert restored.dtype["reading_big_endian"].str == ">i2"
    assert restored.dtype["reading_little_endian"].str == "<i2"
    assert restored.dtype.descr[0] == ("reading_big_endian", ">i2")
    assert restored.dtype.descr[1] == ("reading_little_endian", "<i2")

    assert [int(value) for value in restored["reading_big_endian"]] == (
        EXPECTED_STRUCTURED_VALUES
    )
    assert [int(value) for value in restored["reading_little_endian"]] == (
        EXPECTED_STRUCTURED_VALUES
    )
    assert_array_equal(
        restored["reading_big_endian"],
        np.array(EXPECTED_STRUCTURED_VALUES, dtype=">i2"),
    )
    assert_array_equal(
        restored["reading_little_endian"],
        np.array(EXPECTED_STRUCTURED_VALUES, dtype="<i2"),
    )

    # Decisive byte-level checks: fields must not be swapped or normalised.
    assert (
        restored["reading_big_endian"].tobytes().hex()
        == EXPECTED_BIG_ENDIAN_FIELD_HEX
    )
    assert (
        restored["reading_little_endian"].tobytes().hex()
        == EXPECTED_LITTLE_ENDIAN_FIELD_HEX
    )
    assert restored.tobytes() == STRUCTURED_SAMPLE.tobytes()

    # The actual MessagePack map carries two distinct single dtype strings
    # under the structured "V" kind marker.
    wire_object = msgpack.loads(blob, raw=False)
    assert wire_object[b"nd"] is True
    assert wire_object[b"kind"] == b"V"
    assert wire_object[b"shape"] == [3]
    assert wire_object[b"type"] == [
        ["reading_big_endian", ">i2"],
        ["reading_little_endian", "<i2"],
    ]


def test_mixed_endian_structured_round_trips_through_file(tmp_path):
    structured_path = tmp_path / "mixed_endian_structured.msgpack"
    write_msgpack(structured_path, STRUCTURED_SAMPLE)
    restored = read_msgpack(structured_path)
    assert restored.dtype.descr == STRUCTURED_SAMPLE.dtype.descr
    assert (
        restored["reading_big_endian"].tobytes().hex()
        == EXPECTED_BIG_ENDIAN_FIELD_HEX
    )
    assert (
        restored["reading_little_endian"].tobytes().hex()
        == EXPECTED_LITTLE_ENDIAN_FIELD_HEX
    )


# ---------------------------------------------------------------------------
# Legacy compatibility: old legal small entries that only carry a single
# dtype description (the pre-"kind" wire shape) must still decode. These
# payloads are built with plain msgpack / frozen bytes, not by the current
# encoder, so the regression cannot pass by only reading self-written files.
# ---------------------------------------------------------------------------
def test_frozen_legacy_hex_matches_committed_fixture():
    fixture_bytes = (
        FIXTURES_DIR / "legacy_numpy_single_dtype.msgpack"
    ).read_bytes()
    assert fixture_bytes == bytes.fromhex(LEGACY_SINGLE_DTYPE_HEX)


def test_legacy_entry_wire_shape_has_only_single_dtype_description():
    wire_object = msgpack.loads(
        bytes.fromhex(LEGACY_SINGLE_DTYPE_HEX), raw=False
    )
    assert wire_object[b"nd"] is True
    assert b"kind" not in wire_object
    assert wire_object[b"type"] == "<i4"
    assert wire_object[b"shape"] == [4]
    assert len(wire_object[b"data"]) == 16


def test_legacy_single_dtype_array_entry_is_readable():
    restored = msgpack_loads(bytes.fromhex(LEGACY_SINGLE_DTYPE_HEX))
    expected = np.array(LEGACY_SINGLE_DTYPE_VALUES, dtype="<i4")
    assert type(restored) is np.ndarray
    assert restored.shape == (4,)
    assert restored.dtype == expected.dtype
    assert restored.dtype.str == "<i4"
    assert_array_equal(restored, expected)
    assert all(type(element) is np.int32 for element in restored)


def test_legacy_single_dtype_fixture_is_readable_through_file_api():
    restored = read_msgpack(
        FIXTURES_DIR / "legacy_numpy_single_dtype.msgpack"
    )
    expected = np.array(LEGACY_SINGLE_DTYPE_VALUES, dtype=np.int32)
    assert type(restored) is np.ndarray
    assert restored.shape == (4,)
    assert restored.dtype.str == "<i4"
    assert_array_equal(restored, expected)


def test_legacy_single_dtype_scalar_entry_is_readable():
    legacy_scalar = msgpack.packb(
        {
            b"nd": False,
            b"type": "<f8",
            b"data": struct.pack("<d", 2.5),
        }
    )
    restored = msgpack_loads(legacy_scalar)
    assert type(restored) is np.float64
    assert restored.dtype.str == "<f8"
    assert not isinstance(restored, np.ndarray)
    assert restored.item() == 2.5


def test_legacy_single_dtype_big_endian_entry_keeps_byte_order():
    legacy_big_endian = msgpack.packb(
        {
            b"nd": True,
            b"type": ">i2",
            b"shape": (2,),
            b"data": np.array([258, 1], dtype=">i2").tobytes(),
        }
    )
    restored = msgpack_loads(legacy_big_endian)
    assert type(restored) is np.ndarray
    assert restored.shape == (2,)
    assert restored.dtype.str == ">i2"
    assert restored.tobytes().hex() == "01020001"
    assert [int(value) for value in restored] == [258, 1]
