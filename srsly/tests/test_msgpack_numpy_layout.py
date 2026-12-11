"""Regression tests for msgpack round-trips of structured numpy records.

The device exchange cabinet stores numpy records as MessagePack. These
regressions pin down the raw bytes and the real memory layout (offsets,
byte order, reserved/padding regions, subarray shapes) of emitted
archives, the current reader's compatibility with old archives, and the
resource footprint of large reversed views.

Older regressions only compared field values, so two records with equal
fields but different reserved bytes were treated as the same archive.
The tests here always compare the raw record bytes and the true dtype
layout as well.
"""

import tracemalloc

import pytest

pytest.importorskip("numpy", reason="numpy is required for these tests")

import numpy as np
import msgpack

from srsly import msgpack_dumps, msgpack_loads, write_msgpack, read_msgpack


# 8-byte records: lo at offset 0, hi at offset 4, bytes 2-3 and 6-7 are
# reserved. The two archives use different byte orders.
DT_LE8 = np.dtype(
    {"names": ["lo", "hi"], "formats": ["<u2", "<u2"], "offsets": [0, 4], "itemsize": 8}
)
DT_BE8 = np.dtype(
    {"names": ["lo", "hi"], "formats": [">u2", ">u2"], "offsets": [0, 4], "itemsize": 8}
)
RESERVED_SLICES = (slice(2, 4), slice(6, 8))

# 4-byte record with two overlapping read ports: a little-endian u2 at
# offset 0 and a u1 tag at offset 1.
DT_OVERLAP = np.dtype(
    {"names": ["word", "tag"], "formats": ["<u2", "u1"], "offsets": [0, 1], "itemsize": 4}
)

# Both of these display as two integers, but one is an aliased nested
# record plus a vector subarray while the other is two plain columns.
DT_NESTED = np.dtype(
    [(("reading", "pt"), [("x", "<i4"), ("y", "<i4")]), ("vec", "<i4", (2,))]
)
DT_FLAT = np.dtype([("x", "<i4"), ("y", "<i4")])

# Archive published by an older version: one unpadded record, lo=1, hi=2.
LEGACY_ARCHIVE_HEX = (
    "85c4026e64c3c404747970659292a26c6fa33c753292a26869a33c7532"
    "c4046b696e64c40156c40573686170659101c40464617461c40401000200"
)

N_LARGE = 200_000
RAW_RECORD_BYTES = N_LARGE * 8  # 1.6 MB of raw 8-byte records


def make_records(dtype, count, reserved_seed=0x80):
    """Structured records with sentinel bytes in the reserved regions."""
    arr = np.zeros(count, dtype=dtype)
    arr["lo"] = np.arange(count) % 1000
    arr["hi"] = np.arange(count) % 7
    raw = arr.view(np.uint8).reshape(count, dtype.itemsize)
    for index, region in enumerate(RESERVED_SLICES):
        width = region.stop - region.start
        # Distinct sentinel bytes per record and per reserved byte, in the
        # negative range when read as signed bytes.
        values = (reserved_seed + 17 * index + np.arange(count)) % 256
        raw[:, region] = (values[:, None] + np.arange(width)[None, :]) % 256
    return arr


def record_bytes(arr):
    """Raw bytes of each record, including reserved regions."""
    return arr.view(f"|V{arr.dtype.itemsize}").tobytes()


def round_trip(obj):
    return msgpack_loads(msgpack_dumps(obj))


def assert_same_layout(decoded, original):
    """Layout comparison with the original fields and reserved bytes."""
    assert decoded.dtype == original.dtype, (
        f"layout changed: emitted descr={original.dtype.descr} "
        f"fields={original.dtype.fields} itemsize={original.dtype.itemsize}, "
        f"reopened descr={decoded.dtype.descr} fields={decoded.dtype.fields} "
        f"itemsize={decoded.dtype.itemsize}"
    )
    assert decoded.dtype.itemsize == original.dtype.itemsize
    for name in original.dtype.names or ():
        assert decoded.dtype.fields[name][1] == original.dtype.fields[name][1], (
            f"offset of field {name!r} changed: "
            f"{original.dtype.fields[name][1]} -> {decoded.dtype.fields[name][1]}"
        )


def assert_same_bytes(decoded, original):
    assert record_bytes(decoded) == record_bytes(original), (
        f"raw record bytes differ: emitted={record_bytes(original).hex()} "
        f"reopened={record_bytes(decoded).hex()}"
    )


@pytest.mark.parametrize("dtype", [DT_LE8, DT_BE8], ids=["little-endian", "big-endian"])
def test_padded_records_roundtrip_preserves_raw_bytes_and_layout(dtype):
    arr = make_records(dtype, 5)
    decoded = round_trip(arr)
    assert_same_layout(decoded, arr)
    assert_same_bytes(decoded, arr)
    assert_array_field_values(decoded, arr)


def assert_array_field_values(decoded, original):
    for name in original.dtype.names:
        assert np.array_equal(decoded[name], original[name]), (
            f"field {name!r} values differ: emitted={original[name].tolist()} "
            f"reopened={decoded[name].tolist()}"
        )


@pytest.mark.parametrize("dtype", [DT_LE8, DT_BE8], ids=["little-endian", "big-endian"])
def test_same_fields_different_reserved_bytes_are_distinct(dtype):
    # Regression: two records with identical field values but different
    # reserved bytes must not be treated as the same archive.
    first = make_records(dtype, 4, reserved_seed=0x80)
    second = make_records(dtype, 4, reserved_seed=0xC0)
    assert np.array_equal(first["lo"], second["lo"])
    assert np.array_equal(first["hi"], second["hi"])
    assert record_bytes(first) != record_bytes(second)
    assert msgpack_dumps(first) != msgpack_dumps(second)
    decoded_first, decoded_second = round_trip(first), round_trip(second)
    assert_same_bytes(decoded_first, first)
    assert_same_bytes(decoded_second, second)
    assert record_bytes(decoded_first) != record_bytes(decoded_second)


def test_same_display_values_different_byte_order_stay_distinct():
    # Same field names and same displayed values, different endianness.
    little = make_records(DT_LE8, 3)
    big = make_records(DT_BE8, 3)
    container = round_trip({"le": little, "be": big})
    assert container["le"].dtype == DT_LE8
    assert container["be"].dtype == DT_BE8
    assert container["le"].dtype != container["be"].dtype
    assert_same_bytes(container["le"], little)
    assert_same_bytes(container["be"], big)


@pytest.mark.parametrize("dtype", [DT_LE8, DT_BE8, DT_NESTED, DT_FLAT])
def test_double_roundtrip_layout_is_stable(dtype):
    arr = np.zeros(3, dtype=dtype)
    once = round_trip(arr)
    twice = round_trip(once)
    assert_same_layout(once, arr)
    assert_same_layout(twice, arr)
    assert msgpack_dumps(once) == msgpack_dumps(arr)


def test_overlapping_record_fixture_reads_through_both_ports():
    record = np.array([bytes.fromhex("3412a7b8")], dtype="V4").view(DT_OVERLAP)
    assert record["word"][0] == 0x1234
    assert record["tag"][0] == 0x12
    # Flip the second byte to 0x56; both read ports must follow, and the
    # reserved tail bytes stay A7 B8.
    record.view(np.uint8)[1] = 0x56
    assert record["word"][0] == 0x5634
    assert record["tag"][0] == 0x56
    assert record.view(np.uint8)[2:].tobytes() == bytes.fromhex("a7b8")


def test_overlapping_layout_is_rejected_loudly_with_original_fields():
    record = np.array([bytes.fromhex("3412a7b8")], dtype="V4").view(DT_OVERLAP)
    with pytest.raises(ValueError) as excinfo:
        msgpack_dumps(record)
    message = str(excinfo.value)
    # The error must be traceable to the original record layout, not a
    # silently substituted same-named narrow format.
    assert "overlapping" in message
    assert "'word'" in message and "'tag'" in message
    assert "itemsize=4" in message


def test_unsupported_layout_in_container_fails_without_silent_substitution():
    good = make_records(DT_LE8, 3)
    overlap = np.array([bytes.fromhex("3412a7b8")], dtype="V4").view(DT_OVERLAP)
    channel = np.arange(4, dtype="<f4")
    # A previously published archive and a normal numeric channel.
    published = msgpack_dumps({"archive": good, "channel": channel})
    with pytest.raises(ValueError) as excinfo:
        msgpack_dumps({"archive": good, "overlap": overlap, "channel": channel})
    message = str(excinfo.value)
    assert "overlapping" in message and "'word'" in message
    # The published archive and the numeric channel still reopen.
    reopened = msgpack_loads(published)
    assert_same_layout(reopened["archive"], good)
    assert_same_bytes(reopened["archive"], good)
    assert np.array_equal(reopened["channel"], channel)
    assert reopened["channel"].dtype == channel.dtype


def test_half_failed_emission_leaves_no_forged_archive(tmp_path):
    good = make_records(DT_LE8, 3)
    overlap = np.array([bytes.fromhex("3412a7b8")], dtype="V4").view(DT_OVERLAP)
    path = tmp_path / "half-written.msgpack"
    with pytest.raises(ValueError):
        write_msgpack(path, {"published": good, "broken": overlap})
    # Whatever was left behind must not read back as a published archive.
    if path.exists():
        with pytest.raises(Exception):
            read_msgpack(path)


def test_nested_aliased_and_flat_layouts_keep_shape_and_origin():
    nested = np.zeros(2, dtype=DT_NESTED)
    nested["pt"]["x"] = [1, 3]
    nested["pt"]["y"] = [2, 4]
    nested["vec"] = [[5, 6], [7, 8]]
    flat = np.array([(1, 2), (3, 4)], dtype=DT_FLAT)
    container = round_trip({"nested": nested, "flat": flat})
    reopened_nested, reopened_flat = container["nested"], container["flat"]
    # Both display two integers per record, but the real layouts differ
    # and must not collapse into each other.
    assert_same_layout(reopened_nested, nested)
    assert_same_layout(reopened_flat, flat)
    assert reopened_nested.dtype != reopened_flat.dtype
    assert reopened_nested.dtype.descr == DT_NESTED.descr
    assert reopened_nested["vec"].shape == (2, 2)
    assert reopened_nested["pt"]["x"].tolist() == [1, 3]
    assert reopened_nested["pt"]["y"].tolist() == [2, 4]
    assert reopened_nested["vec"].tolist() == [[5, 6], [7, 8]]
    assert_same_bytes(reopened_nested, nested)
    assert_same_bytes(reopened_flat, flat)


def test_reversed_view_roundtrip_reverses_records_not_record_bytes():
    arr = make_records(DT_LE8, 8)
    reversed_view = arr[::-1]
    assert not reversed_view.flags["C_CONTIGUOUS"]
    container = round_trip({"records": reversed_view, "samples": np.arange(5, dtype="<f4")})
    decoded = container["records"]
    # Record order is reversed; each record's own bytes are not reversed.
    assert decoded["lo"].tolist() == arr["lo"][::-1].tolist()
    assert decoded["hi"].tolist() == arr["hi"][::-1].tolist()
    expected = b"".join(
        record_bytes(arr[i : i + 1]) for i in reversed(range(len(arr)))
    )
    assert record_bytes(decoded) == expected, (
        f"record bytes changed: expected={expected.hex()} "
        f"reopened={record_bytes(decoded).hex()}"
    )
    assert_same_layout(decoded, arr)
    # Plain numeric arrays in the same package still decode via the
    # legacy (non-structured) entry.
    assert np.array_equal(container["samples"], np.arange(5, dtype="<f4"))
    assert container["samples"].dtype == np.dtype("<f4")


def test_plain_array_message_without_kind_key_still_decodes():
    # Archives written before the "kind" key existed (#20).
    samples = np.arange(4, dtype="<f8")
    legacy_message = msgpack.dumps(
        {
            b"nd": True,
            b"type": samples.dtype.str,
            b"shape": list(samples.shape),
            b"data": samples.tobytes(),
        }
    )
    decoded = msgpack_loads(legacy_message)
    assert np.array_equal(decoded, samples)
    assert decoded.dtype == samples.dtype


def test_legacy_archive_hex_still_decodes_to_unpadded_record():
    decoded = msgpack_loads(bytes.fromhex(LEGACY_ARCHIVE_HEX))
    assert decoded.shape == (1,)
    assert decoded.dtype.descr == [("lo", "<u2"), ("hi", "<u2")]
    assert decoded.dtype.itemsize == 4  # no reserved regions in the old layout
    assert decoded["lo"][0] == 1
    assert decoded["hi"][0] == 2


def test_decode_order_does_not_pollute_later_layouts():
    # Opening one layout first in the same run must not corrupt the next.
    archives = {
        "le": make_records(DT_LE8, 3, reserved_seed=0x80),
        "be": make_records(DT_BE8, 3, reserved_seed=0x90),
        "nested": np.zeros(2, dtype=DT_NESTED),
        "flat": np.zeros(2, dtype=DT_FLAT),
    }
    encoded = {name: msgpack_dumps(arr) for name, arr in archives.items()}
    for order in (["be", "le", "flat", "nested"], ["nested", "flat", "le", "be"]):
        for name in order:
            decoded = msgpack_loads(encoded[name])
            assert_same_layout(decoded, archives[name])
            assert_same_bytes(decoded, archives[name])


def test_large_reversed_view_memory_bound():
    # 200k writable 8-byte records; the reversed view must round-trip
    # with at most one extra raw-record region (1.6 MB) of peak memory
    # compared to the contiguous layout, and the products must live in
    # their own buffers.
    src = make_records(DT_LE8, N_LARGE)
    assert src.flags.writeable
    reversed_view = src[::-1]

    tracemalloc.start()
    try:
        enc_contig = msgpack_dumps(src)
        dec_contig = msgpack_loads(enc_contig)
        _, peak_contig = tracemalloc.get_traced_memory()
        del enc_contig, dec_contig
        tracemalloc.reset_peak()
        enc_rev = msgpack_dumps(reversed_view)
        dec_rev = msgpack_loads(enc_rev)
        _, peak_rev = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # The encoded and decoded products are buffers of their own.
    assert isinstance(enc_rev, bytes)
    assert not np.shares_memory(dec_rev, src)
    assert dec_rev["lo"].tolist() == src["lo"][::-1].tolist()
    # Peak grows by at most one extra raw-record region (plus allocator
    # noise) over the contiguous baseline.
    extra = peak_rev - peak_contig
    assert extra <= RAW_RECORD_BYTES + 128 * 1024, (
        f"reversed view round-trip used {extra} bytes over the contiguous "
        f"baseline; allowed at most {RAW_RECORD_BYTES} (one raw record region)"
    )
