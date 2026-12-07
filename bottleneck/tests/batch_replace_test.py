"""Tests for transactional batch replacement."""

import numpy as np
import pytest
from numpy.testing import assert_array_equal

import bottleneck as bn

L = 2**53


def _view_tickets(base):
    return [
        {"id": "A", "view": base[1::2], "old": L + 1, "new": L + 3},
        {"id": "B", "view": base[3::-1], "old": L + 3, "new": L + 4},
    ]


@pytest.mark.parametrize("dtype", [np.int64, ">i8", "<i8"])
def test_batch_snapshot_matching_and_view_scope(dtype):
    original = np.array([L, L + 1, L + 2, L + 1, L + 3], dtype=dtype)
    a = original.copy()
    result = bn.replace_batch(a, _view_tickets(a))
    assert result is a
    expected = np.array([L, L + 3, L + 2, L + 3, L + 3], dtype=dtype)
    assert_array_equal(a, expected)
    # The last base cell was not in B's view and must keep its original value.
    assert a[4] == original[4]


@pytest.mark.parametrize("dtype", [np.int64, ">i8", "<i8"])
def test_batch_conflict_rejects_everything(dtype):
    original = np.array([L, L + 1, L + 2, L + 1, L + 3], dtype=dtype)
    a = original.copy()
    tickets = [
        {"id": "A", "view": a[1::2], "old": L + 1, "new": L + 3},
        {"id": "C", "view": a[3:0:-2], "old": L + 1, "new": L + 5},
    ]
    with pytest.raises(bn.BatchReplaceConflict) as info:
        bn.replace_batch(a, tickets)
    assert "cell 1" in str(info.value) and "cell 3" in str(info.value)
    seen = {
        item for conflict in info.value.conflicts for item in conflict["ticket_ids"]
    }
    assert {"A", "C"} <= seen
    assert_array_equal(a, original)


@pytest.mark.parametrize("dtype", [np.int64, ">i8", "<i8"])
def test_batch_same_new_value_is_one_change(dtype):
    original = np.array([L, L + 1, L + 2, L + 1, L + 3], dtype=dtype)
    a = original.copy()
    tickets = [
        {"id": "A", "view": a[1::2], "old": L + 1, "new": L + 3},
        {"id": "C", "view": a[3:0:-2], "old": L + 1, "new": L + 3},
    ]
    bn.replace_batch(a, tickets)
    expected = np.array([L, L + 3, L + 2, L + 3, L + 3], dtype=dtype)
    assert_array_equal(a, expected)
    # Check the exact bytes actually written, including byte order.
    written = np.flatnonzero(a != original)
    assert written.tolist() == [1, 3]
    assert a.view(np.uint8).reshape(-1, a.dtype.itemsize)[written].tobytes() == (
        np.array([L + 3], dtype=dtype)
        .view(np.uint8)
        .reshape(-1, a.dtype.itemsize)
        .repeat(2, axis=0)
        .tobytes()
    )


@pytest.mark.parametrize("dtype", [np.int64, ">i8"])
def test_batch_slice_tickets_share_base(dtype):
    a = np.array([L, L + 1, L + 2, L + 1, L + 3], dtype=dtype)
    tickets = [
        {"id": "A", "slice": slice(1, None, 2), "old": L + 1, "new": L + 3},
        {"id": "B", "slice": slice(3, None, -1), "old": L + 3, "new": L + 4},
    ]
    bn.replace_batch(a, tickets)
    assert_array_equal(a, np.array([L, L + 3, L + 2, L + 3, L + 3], dtype=dtype))


def test_batch_python_and_numpy_int_args():
    a = np.array([L, L + 1, L + 1, L + 2], dtype=np.int64)
    bn.replace_batch(
        a,
        [
            {"id": "py", "view": a[::2], "old": L + 1, "new": L + 3},
            {
                "id": "np",
                "view": a[1::2],
                "old": np.int64(L + 1),
                "new": np.int64(L + 3),
            },
        ],
    )
    # The strided and non-strided tickets both match cell 1 originally and
    # both write the same value; cell 2 is outside both views.
    assert_array_equal(a, np.array([L, L + 3, L + 3, L + 2]))


def _as_bytes(a):
    return a.view(np.uint8).reshape(-1)


@pytest.mark.parametrize("dtype", [">i8", "<i8"])
def test_batch_byte_conflict_and_disjoint_field(dtype):
    # A real NumPy buffer with overlapping big-endian int64 and little-endian
    # int32 views, plus a disjoint ordinary field.
    buffer = np.zeros(24, dtype=np.uint8)
    buffer[0:8] = _as_bytes(np.array([L + 2], dtype=">i8"))
    buffer[8:16] = _as_bytes(np.array([L + 2], dtype=dtype))
    buffer[16:24] = _as_bytes(np.array([1234], dtype=">i8"))
    big = buffer[0:8].view(">i8")
    little = buffer[4:8].view("<i4")
    other = buffer[16:24].view(">i8")

    assert big[0] == L + 2
    assert little[0] == 33554432

    tickets = [
        {"id": "A", "view": big, "old": L + 2, "new": L + 3},
        {"id": "D", "view": other, "old": 1234, "new": 5678},
        {"id": "B", "view": little, "old": 33554432, "new": 4},
    ]
    snapshot = buffer.copy()
    with pytest.raises(bn.BatchReplaceConflict) as info:
        bn.replace_batch(buffer, tickets)
    assert any(item["byte"] in (4, 7) for item in info.value.conflicts)
    assert_array_equal(buffer, snapshot)


@pytest.mark.parametrize("dtype", [">i8", "<i8"])
def test_batch_byte_consistent_overlap_and_disjoint_field(dtype):
    buffer = np.zeros(24, dtype=np.uint8)
    buffer[0:8] = _as_bytes(np.array([L + 2], dtype=">i8"))
    buffer[8:16] = _as_bytes(np.array([L + 2], dtype=dtype))
    buffer[16:24] = _as_bytes(np.array([1234], dtype=">i8"))
    big = buffer[0:8].view(">i8")
    little = buffer[4:8].view("<i4")
    other = buffer[16:24].view(">i8")

    tickets = [
        {"id": "A", "view": big, "old": L + 2, "new": L + 3},
        {"id": "D", "view": other, "old": 1234, "new": 5678},
        {"id": "B", "view": little, "old": 33554432, "new": 50331648},
    ]
    bn.replace_batch(buffer, tickets)
    assert buffer[0:8].tobytes() == _as_bytes(np.array([L + 3], dtype=">i8")).tobytes()
    assert little[0] == 50331648
    assert other[0] == 5678
    # The ticket matching calls only touch the fields that matched; the
    # non-matching disjoint field keeps its exact original bytes.
    assert buffer[8:16].tobytes() == _as_bytes(np.array([L + 2], dtype=dtype)).tobytes()


def test_batch_byte_nonmatching_ticket_does_not_block():
    buffer = np.zeros(8, dtype=np.uint8)
    buffer[0:8] = _as_bytes(np.array([L + 2], dtype=">i8"))
    big = buffer[0:8].view(">i8")
    little = buffer[4:8].view("<i4")
    bn.replace_batch(
        buffer,
        [
            {"id": "A", "view": big, "old": L + 2, "new": L + 3},
            {"id": "B", "view": little, "old": 1234, "new": 4},
        ],
    )
    assert big[0] == L + 3
    assert buffer[0:8].tobytes() == _as_bytes(np.array([L + 3], dtype=">i8")).tobytes()


def test_batch_name_aliases():
    for name in (
        "replace_batch",
        "batch_replace",
        "replace_many",
        "replace_bulk",
        "bulk_replace",
        "replace_tickets",
        "replace_bytes",
        "replace_byte_batch",
    ):
        assert getattr(bn, name) is bn.replace_batch
        assert getattr(bn.slow, name) is bn.replace_batch


def test_batch_infers_shared_byte_volume():
    buffer = np.zeros(24, dtype=np.uint8)
    buffer[0:8] = _as_bytes(np.array([L + 2], dtype=">i8"))
    buffer[16:24] = _as_bytes(np.array([1234], dtype=">i8"))
    big = buffer[0:8].view(">i8")
    other = buffer[16:24].view(">i8")
    bn.replace_batch(
        [
            {"id": "A", "view": big, "old": L + 2, "new": L + 3},
            {"id": "D", "view": other, "old": 1234, "new": 5678},
        ]
    )
    assert big[0] == L + 3
    assert other[0] == 5678


def test_batch_explicit_raw_byte_offsets():
    raw = bytearray(b"\x00\x20\x00\x00\x00\x00\x00\x02")
    bn.replace_batch(
        raw,
        [
            {
                "id": "A",
                "start": 0,
                "stride": 8,
                "dtype": ">i8",
                "old": L + 2,
                "new": L + 3,
            },
            {
                "id": "B",
                "start": 4,
                "stride": 4,
                "dtype": "<i4",
                "old": 33554432,
                "new": 50331648,
            },
        ],
    )
    assert bytes(raw) == b"\x00\x20\x00\x00\x00\x00\x00\x03"


def test_batch_explicit_raw_byte_conflict():
    raw = bytearray(b"\x00\x20\x00\x00\x00\x00\x00\x02")
    with pytest.raises(bn.BatchReplaceConflict) as info:
        bn.replace_batch(
            raw,
            [
                {
                    "id": "A",
                    "start": 0,
                    "stride": 8,
                    "dtype": ">i8",
                    "old": L + 2,
                    "new": L + 3,
                },
                {
                    "id": "B",
                    "start": 4,
                    "stride": 4,
                    "dtype": "<i4",
                    "old": 33554432,
                    "new": 4,
                },
            ],
        )
    assert {item["byte"] for item in info.value.conflicts} >= {4, 7}
    assert bytes(raw) == b"\x00\x20\x00\x00\x00\x00\x00\x02"
