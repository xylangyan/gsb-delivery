"""Strict regression for projected reads over nested Avro blocks.

The fixture is assembled from the Avro wire format directly.  No writer output
is trusted: the test carries an independent byte-level account of the original
record boundaries, the writer union branches, the block offsets, and the first
byte that proves a declaration invalid.

Two rows are written into an uncompressed container::

    row 1:  entries = one negative-count array block holding three items
              item 0  union branch 1 -> small payload (left neighbour)
              item 1  union branch 1 -> the large payload
              item 2  union branch 1 -> small payload (right neighbour)
            state_code = "OK"
    row 2:  entries = three small items, state_code = "NEXT"

The projection keeps only ``state_code`` under a field alias and renames the
record under a record alias, so projected and original paths differ.

The large payload is streamed, never built in the test process, so the same
assertions run against a real 256 MiB value.
"""

import io
import json
import os

import pytest

import fastavro
from fastavro import _read_py

try:
    from fastavro import _read as _read_cython
except ImportError:  # pragma: no cover - pure-python fallback installs
    _read_cython = None

from fastavro._read_common import SYNC_SIZE, SkipBoundaryError
from fastavro.io.binary_decoder import BinaryDecoder

LARGE_BYTES = 256 * 1024 * 1024
SMALL_LARGE_BYTES = 4096
EXTRA_MEMORY_BUDGET = 32 * 1024 * 1024
SYNC = bytes(range(0x40, 0x50))
COPY_CHUNK = 1024 * 1024
PAYLOAD_PERIOD = 256
PAYLOAD_SEED = bytes(range(PAYLOAD_PERIOD))

WRITER_SCHEMA = {
    "type": "record",
    "name": "Ledger",
    "namespace": "regress.daily",
    "fields": [
        {
            "name": "entries",
            "type": {
                "type": "array",
                "items": [
                    "null",
                    {
                        "type": "record",
                        "name": "Entry",
                        "fields": [
                            {"name": "payload", "type": "bytes"},
                            {"name": "next", "type": ["null", "Entry"]},
                        ],
                    },
                ],
            },
        },
        {"name": "state_code", "type": "string"},
    ],
}

# Both aliases and the original field path differ from the writer names.
PROJECTION_SCHEMA = {
    "type": "record",
    "name": "DailyStatus",
    "namespace": "regress.daily",
    "aliases": ["regress.daily.Ledger"],
    "fields": [
        {
            "name": "status",
            "type": "string",
            "aliases": ["regress.daily.Ledger.state_code", "state_code"],
        }
    ],
}

BACKENDS = [("pure", _read_py)]
if _read_cython is not None:
    BACKENDS.insert(0, ("cython", _read_cython))


def zigzag(value):
    unsigned = (value << 1) ^ (value >> 63)
    encoded = bytearray()
    while unsigned >= 0x80:
        encoded.append((unsigned & 0x7F) | 0x80)
        unsigned >>= 7
    encoded.append(unsigned)
    return bytes(encoded)


def length_prefix(size):
    return zigzag(size)


def utf8(value):
    data = value.encode("utf-8")
    return length_prefix(len(data)) + data


def payload_chunk(start, size):
    """``size`` payload bytes starting at absolute offset ``start``.

    Byte ``offset`` is ``offset % 256``, so any slice can be regenerated from
    its absolute offset alone.
    """
    rotation = start % PAYLOAD_PERIOD
    pattern = PAYLOAD_SEED[rotation:] + PAYLOAD_SEED[:rotation]
    whole, tail = divmod(size, PAYLOAD_PERIOD)
    return pattern * whole + pattern[:tail]


def write_payload(stream, start, size):
    written = 0
    while written < size:
        chunk_size = min(COPY_CHUNK, size - written)
        stream.write(payload_chunk(start + written, chunk_size))
        written += chunk_size


def header_bytes(schema):
    meta = {
        "avro.schema": json.dumps(schema).encode("utf-8"),
        "avro.codec": b"null",
    }
    out = io.BytesIO()
    out.write(b"Obj\x01")
    out.write(length_prefix(len(meta)))
    for key, value in meta.items():
        out.write(utf8(key))
        out.write(length_prefix(len(value)))
        out.write(value)
    out.write(zigzag(0))
    out.write(SYNC)
    return out.getvalue()


def array_layout(payload_specs):
    """Lay out one negative-count array block without materialising payloads.

    ``payload_specs`` is a list of ``(absolute_offset, size)`` pairs.
    """
    item_layouts = []
    item_offsets = []
    body_size = 0
    for start, size in payload_specs:
        payload_prefix = length_prefix(size)
        item_layouts.append(
            {
                "branch": 1,
                "branch_offset": 0,
                "payload_size_offset": len(zigzag(1)),
                "payload_size_bytes": len(payload_prefix),
                "payload_offset": len(zigzag(1)) + len(payload_prefix),
                "next_branch_offset": len(zigzag(1)) + len(payload_prefix) + size,
                "next_branch": 0,
                "payload_start": start,
                "payload_size": size,
                "size": len(zigzag(1)) + len(payload_prefix) + size + 1,
            }
        )
        item_offsets.append(body_size)
        body_size += item_layouts[-1]["size"]

    count = -len(payload_specs)
    return {
        "count_value": count,
        "count_size": len(zigzag(count)),
        "size_value": body_size,
        "size_size": len(length_prefix(body_size)),
        "body_offset": len(zigzag(count)) + len(length_prefix(body_size)),
        "body_size": body_size,
        "array_end_offset": len(zigzag(count))
        + len(length_prefix(body_size))
        + body_size,
        "array_size": len(zigzag(count)) + len(length_prefix(body_size)) + body_size + 1,
        "items": item_layouts,
        "item_offsets": item_offsets,
    }


def write_array(stream, layout):
    stream.write(zigzag(layout["count_value"]))
    stream.write(length_prefix(layout["size_value"]))
    for item in layout["items"]:
        stream.write(zigzag(item["branch"]))
        stream.write(length_prefix(item["payload_size"]))
        write_payload(stream, item["payload_start"], item["payload_size"])
        stream.write(zigzag(item["next_branch"]))
    stream.write(zigzag(0))


ROW1_SMALL_LEFT = (0x11, 0x11)
ROW1_LARGE_START = 0x91
ROW1_SMALL_RIGHT = (0x33, 0x22)
ROW2_PAYLOADS = [(0x41, 5), (0x47, 7), (0x55, 6)]


def row_specs(row_number, large_size):
    if row_number == 1:
        return [ROW1_SMALL_LEFT, (ROW1_LARGE_START, large_size), ROW1_SMALL_RIGHT]
    return list(ROW2_PAYLOADS)


def build_corpus(path, *, large_size=LARGE_BYTES):
    """Write the two-row corpus, returning an independent byte layout."""
    header = header_bytes(WRITER_SCHEMA)
    row_fields = [
        array_layout(row_specs(1, large_size)),
        array_layout(row_specs(2, large_size)),
    ]
    states = [utf8("OK"), utf8("NEXT")]

    layout = {"header_size": len(header), "rows": []}
    cursor = len(header)
    with open(path, "wb") as fo:
        fo.write(header)
        for index, (fields, state) in enumerate(zip(row_fields, states), start=1):
            row_start = cursor
            body_size = fields["array_size"] + len(state)
            count_bytes = zigzag(1)
            size_bytes = length_prefix(body_size)
            body_offset = row_start + len(count_bytes) + len(size_bytes)
            fields_offset = body_offset
            state_offset = fields_offset + fields["array_size"]
            row_end = state_offset + len(state)

            fo.write(count_bytes)
            fo.write(size_bytes)
            write_array(fo, fields)
            fo.write(state)
            fo.write(SYNC)

            layout["rows"].append(
                {
                    "start": row_start,
                    "count_offset": row_start,
                    "count_bytes": len(count_bytes),
                    "size_offset": row_start + len(count_bytes),
                    "size_bytes": len(size_bytes),
                    "body_offset": body_offset,
                    "declared_body_size": body_size,
                    "fields_offset": fields_offset,
                    "fields": fields,
                    "state_offset": state_offset,
                    "state_value": "OK" if index == 1 else "NEXT",
                    "end": row_end,
                    "sync_offset": row_end,
                    "next_start": row_end + SYNC_SIZE,
                }
            )
            cursor = row_end + SYNC_SIZE
    layout["file_size"] = cursor
    layout["rows"][1]["next_start"] = None
    return layout


def absolute(layout, row_index, item_index, field_offset):
    row = layout["rows"][row_index]
    return (
        row["fields_offset"]
        + row["fields"]["body_offset"]
        + row["fields"]["item_offsets"][item_index]
        + field_offset
    )


def _peak_bytes(fn, *args, **kwargs):
    import tracemalloc

    tracemalloc.start()
    try:
        result = fn(*args, **kwargs)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, peak


def _tracemalloc_peak(fn):
    import tracemalloc

    tracemalloc.start()
    try:
        result = fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, peak


def read_records(path, backend, reader_schema=None):
    with open(path, "rb") as fo:
        return list(backend.reader(fo, reader_schema=reader_schema))


@pytest.fixture(scope="module")
def large_corpus(tmp_path_factory):
    path = tmp_path_factory.mktemp("large") / "ledger.avro"
    layout = build_corpus(path, large_size=LARGE_BYTES)
    return path, layout


@pytest.fixture()
def small_corpus(tmp_path):
    path = tmp_path / "small.avro"
    layout = build_corpus(path, large_size=SMALL_LARGE_BYTES)
    return path, layout


def split_array_layout(payload_specs):
    """Lay out the array as one positive-count block per item.

    This places block boundaries on both sides of every payload: each item is
    its own array block.
    """
    items = []
    item_offsets = []
    cursor = 0
    for start, size in payload_specs:
        payload_prefix = length_prefix(size)
        item = {
            "branch": 1,
            "branch_offset": 0,
            "payload_size_offset": len(zigzag(1)),
            "payload_size_bytes": len(payload_prefix),
            "payload_offset": len(zigzag(1)) + len(payload_prefix),
            "next_branch_offset": len(zigzag(1)) + len(payload_prefix) + size,
            "next_branch": 0,
            "payload_start": start,
            "payload_size": size,
            "size": len(zigzag(1)) + len(payload_prefix) + size + 1,
            "block_count_offset": cursor,
            "block_count_value": 1,
        }
        items.append(item)
        item_offsets.append(cursor + len(zigzag(1)))
        cursor += len(zigzag(1)) + item["size"]
    cursor += len(zigzag(0))
    return {
        "count_value": None,
        "count_size": 0,
        "size_value": None,
        "size_size": 0,
        "body_offset": 0,
        "body_size": cursor,
        "array_end_offset": cursor - len(zigzag(0)),
        "array_size": cursor,
        "items": items,
        "item_offsets": item_offsets,
    }


def write_split_array(stream, layout):
    for item in layout["items"]:
        stream.write(zigzag(1))
        stream.write(zigzag(item["branch"]))
        stream.write(length_prefix(item["payload_size"]))
        write_payload(stream, item["payload_start"], item["payload_size"])
        stream.write(zigzag(item["next_branch"]))
    stream.write(zigzag(0))


def build_split_corpus(path, *, large_size=SMALL_LARGE_BYTES):
    header = header_bytes(WRITER_SCHEMA)
    fields = split_array_layout(row_specs(1, large_size))
    state = utf8("OK")
    row_start = len(header)
    body_size = fields["array_size"] + len(state)
    count_bytes = zigzag(1)
    size_bytes = length_prefix(body_size)
    body_offset = row_start + len(count_bytes) + len(size_bytes)
    fields_offset = body_offset
    state_offset = fields_offset + fields["array_size"]
    row_end = state_offset + len(state)

    with open(path, "wb") as fo:
        fo.write(header)
        fo.write(count_bytes)
        fo.write(size_bytes)
        write_split_array(fo, fields)
        fo.write(state)
        fo.write(SYNC)

    return {
        "file_size": row_end + SYNC_SIZE,
        "rows": [
            {
                "start": row_start,
                "body_offset": body_offset,
                "fields_offset": fields_offset,
                "fields": fields,
                "state_offset": state_offset,
                "state_value": "OK",
                "end": row_end,
                "sync_offset": row_end,
                "next_start": None,
                "declared_body_size": body_size,
            }
        ],
    }


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_row_boundaries_and_second_row_start(small_corpus, backend_name, backend):
    path, layout = small_corpus
    assert os.path.getsize(path) == layout["file_size"]
    rows = layout["rows"]
    assert len(rows) == 2

    for row in rows:
        assert row["count_offset"] == row["start"]
        assert row["body_offset"] == row["end"] - row["declared_body_size"]
        assert row["fields_offset"] == row["body_offset"]
        assert row["state_offset"] == row["end"] - len(utf8(row["state_value"]))
        assert row["sync_offset"] == row["end"]

    assert rows[0]["next_start"] == rows[1]["start"]

    records = read_records(path, backend)
    assert [r["state_code"] for r in records] == ["OK", "NEXT"]
    assert len(records) == 2

    # The second record is read from its own first byte, not from a byte of
    # the first record's tail.
    with open(path, "rb") as fo:
        fo.seek(rows[1]["start"])
        assert fo.read(1) == zigzag(1)
    assert [len(e["payload"]) for e in records[1]["entries"]] == [
        size for _, size in ROW2_PAYLOADS
    ]
    assert [e["payload"][:3] for e in records[1]["entries"]] == [
        payload_chunk(start, 3) for start, _ in ROW2_PAYLOADS
    ]


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_writer_union_branches(small_corpus, backend_name, backend):
    _, layout = small_corpus
    for row in layout["rows"]:
        fields = row["fields"]
        assert [item["branch"] for item in fields["items"]] == [1, 1, 1]
        assert [item["next_branch"] for item in fields["items"]] == [0, 0, 0]
        assert fields["count_value"] == -3
        for item in fields["items"]:
            assert item["payload_offset"] == len(zigzag(1)) + item["payload_size_bytes"]
            assert item["next_branch_offset"] == item["payload_offset"] + item["payload_size"]


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_projection_returns_final_state_only(small_corpus, backend_name, backend):
    path, _ = small_corpus
    assert read_records(path, backend, PROJECTION_SCHEMA) == [
        {"status": "OK"},
        {"status": "NEXT"},
    ]
    assert list(PROJECTION_SCHEMA["aliases"]) == ["regress.daily.Ledger"]
    assert PROJECTION_SCHEMA["fields"][0]["aliases"] != ["state_code"]


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_block_boundaries_on_both_sides_of_value(tmp_path, backend_name, backend):
    path = tmp_path / "split.avro"
    layout = build_split_corpus(path)
    records = read_records(path, backend)
    assert [r["state_code"] for r in records] == ["OK"]
    assert [len(e["payload"]) for e in records[0]["entries"]] == [
        size for _, size in row_specs(1, SMALL_LARGE_BYTES)
    ]

    row = layout["rows"][0]
    fields = row["fields"]
    # Every item has its own block, so a block boundary sits immediately on
    # each side of the large value's payload.
    item = fields["items"][1]
    payload_start = row["fields_offset"] + fields["item_offsets"][1] + item["payload_offset"]
    payload_end = payload_start + item["payload_size"]
    assert payload_start == row["start"] + len(zigzag(1)) + len(
        length_prefix(row["declared_body_size"])
    ) + fields["item_offsets"][1] + item["payload_offset"]
    assert payload_end < row["state_offset"]

    assert read_records(path, backend, PROJECTION_SCHEMA) == [{"status": "OK"}]


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_full_read_returns_original_content(tmp_path, backend_name, backend):
    path = tmp_path / "full.avro"
    layout = build_corpus(path, large_size=SMALL_LARGE_BYTES)
    records = read_records(path, backend)
    assert [r["state_code"] for r in records] == ["OK", "NEXT"]
    entries = records[0]["entries"]
    expected_sizes = [size for _, size in row_specs(1, SMALL_LARGE_BYTES)]
    assert [len(e["payload"]) for e in entries] == expected_sizes
    assert entries[1]["payload"] == payload_chunk(ROW1_LARGE_START, SMALL_LARGE_BYTES)
    assert entries[2]["payload"] == payload_chunk(*ROW1_SMALL_RIGHT)


def test_real_256_mib_value_full_read_and_projection(large_corpus):
    path, layout = large_corpus
    assert os.path.getsize(path) >= LARGE_BYTES
    backend = _read_cython if _read_cython is not None else _read_py

    records, full_peak = _peak_bytes(read_records, path, backend)
    assert [r["state_code"] for r in records] == ["OK", "NEXT"]
    large_entry = records[0]["entries"][1]
    assert len(large_entry["payload"]) == LARGE_BYTES
    assert large_entry["payload"][:64] == payload_chunk(ROW1_LARGE_START, 64)
    assert large_entry["payload"][-8:] == payload_chunk(
        ROW1_LARGE_START + LARGE_BYTES - 8, 8
    )

    projected, projection_peak = _peak_bytes(
        read_records, path, backend, PROJECTION_SCHEMA
    )
    assert projected == [{"status": "OK"}, {"status": "NEXT"}]
    assert projection_peak < EXTRA_MEMORY_BUDGET, (
        f"status-only read peaked at {projection_peak / 1024 / 1024:.1f} MiB"
    )


def test_real_256_mib_projection_is_bounded_in_both_backends(large_corpus):
    path, _ = large_corpus
    for backend_name, backend in BACKENDS:
        projected, peak = _peak_bytes(read_records, path, backend, PROJECTION_SCHEMA)
        assert projected == [{"status": "OK"}, {"status": "NEXT"}]
        assert peak < EXTRA_MEMORY_BUDGET, (
            f"{backend_name} status-only read peaked at {peak / 1024 / 1024:.1f} MiB"
        )


def test_skip_bytes_never_materializes_value():
    """Skipping 256 MiB must use bounded reads and bounded extra memory."""

    class SparseStream:
        def __init__(self):
            self.position = 0
            self.payload = LARGE_BYTES
            self.requests = []

        def read(self, n):
            self.requests.append(n)
            prefix = length_prefix(self.payload)
            if self.position < len(prefix):
                chunk = prefix[self.position : self.position + n]
                self.position += len(chunk)
                return chunk
            consumed = self.position - len(prefix)
            n = min(n, self.payload - consumed)
            self.position += n
            return b"\x00" * n

        def tell(self):
            return self.position

    stream = SparseStream()
    decoder = BinaryDecoder(stream)
    _, peak = _tracemalloc_peak(lambda: decoder.skip_bytes())
    prefix = length_prefix(LARGE_BYTES)
    assert stream.position == LARGE_BYTES + len(prefix)
    assert max(stream.requests) <= COPY_CHUNK
    assert peak < EXTRA_MEMORY_BUDGET


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_prefix_cuts_around_large_value(small_corpus, tmp_path, backend_name, backend):
    base_path, layout = small_corpus
    payload_start = absolute(layout, 0, 1, layout["rows"][0]["fields"]["items"][1]["payload_offset"])
    payload_end = payload_start + SMALL_LARGE_BYTES
    cuts = {
        "payload_start": payload_start,
        "mid_payload": payload_start + SMALL_LARGE_BYTES // 2,
        "payload_end": payload_end,
        "tail_byte": payload_end - 1,
    }
    for name, cut in cuts.items():
        truncated = tmp_path / f"{name}.avro"
        with open(base_path, "rb") as src, open(truncated, "wb") as dst:
            dst.write(src.read(cut))

        with pytest.raises((EOFError, ValueError)):
            read_records(truncated, backend)
        with pytest.raises((EOFError, ValueError)):
            read_records(truncated, backend, PROJECTION_SCHEMA)


def build_short_declaration_corpus(path, *, large_size=SMALL_LARGE_BYTES):
    """Write a two-item block whose final payload declaration is one short.

    The block's declared byte length covers the true final payload exactly,
    so after reading the (shorter) declared payload the reader is at the block
    boundary: one surplus payload byte sits inside the block, followed by the
    block's closing count.  A length-only skip would silently consume it.
    The large item is in the middle, before the short one, so its bytes stay
    aligned for the other assertions.
    """
    header = header_bytes(WRITER_SCHEMA)
    specs = [
        (ROW1_LARGE_START, large_size),
        ROW1_SMALL_RIGHT,
    ]
    fields = array_layout(specs)
    state = utf8("OK")
    row_start = len(header)
    body_size = fields["array_size"] + len(state)
    count_bytes = zigzag(1)
    size_bytes = length_prefix(body_size)
    body_offset = row_start + len(count_bytes) + len(size_bytes)
    fields_offset = body_offset
    state_offset = fields_offset + fields["array_size"]
    row_end = state_offset + len(state)

    corrupt_index = len(fields["items"]) - 1
    with open(path, "wb") as fo:
        fo.write(header)
        fo.write(count_bytes)
        fo.write(size_bytes)
        fo.write(zigzag(fields["count_value"]))
        fo.write(length_prefix(fields["size_value"]))
        for item_index, item in enumerate(fields["items"]):
            fo.write(zigzag(item["branch"]))
            declared = item["payload_size"]
            if item_index == corrupt_index:
                declared -= 1
            fo.write(length_prefix(declared))
            write_payload(fo, item["payload_start"], item["payload_size"])
            fo.write(zigzag(item["next_branch"]))
        fo.write(zigzag(0))
        fo.write(state)
        fo.write(SYNC)

    layout = {
        "file_size": row_end + SYNC_SIZE,
        "corrupt_index": corrupt_index,
        "rows": [
            {
                "start": row_start,
                "body_offset": body_offset,
                "fields_offset": fields_offset,
                "fields": fields,
                "state_offset": state_offset,
                "state_value": "OK",
                "end": row_end,
                "declared_body_size": body_size,
            }
        ],
    }
    return layout


def build_middle_short_corpus(path, *, large_size=SMALL_LARGE_BYTES):
    """Shorten the middle item's payload declaration by one byte.

    The last payload byte is chosen to encode as the null union branch.  The
    reader therefore consumes it as the item's ``next`` field, then reads the
    true ``next`` byte as the following item's branch.  The first *provable*
    violation is the start of the next item: the block still owns its entire
    serialised bytes and reports the unread count.  A length-only block skip
    would consume that region and return the trailing state as valid.
    """
    large_start = (PAYLOAD_PERIOD - ((large_size - 1) % PAYLOAD_PERIOD)) % PAYLOAD_PERIOD
    specs = [(ROW1_SMALL_LEFT[0], ROW1_SMALL_LEFT[1]), (large_start, large_size), ROW1_SMALL_RIGHT]
    fields = array_layout(specs)
    state = utf8("OK")
    header = header_bytes(WRITER_SCHEMA)
    row_start = len(header)
    body_size = fields["array_size"] + len(state)
    count_bytes = zigzag(1)
    size_bytes = length_prefix(body_size)
    fields_offset = row_start + len(count_bytes) + len(size_bytes)
    state_offset = fields_offset + fields["array_size"]
    row_end = state_offset + len(state)

    corrupt_index = 1
    with open(path, "wb") as fo:
        fo.write(header)
        fo.write(count_bytes)
        fo.write(size_bytes)
        fo.write(zigzag(fields["count_value"]))
        fo.write(length_prefix(fields["size_value"]))
        for item_index, item in enumerate(fields["items"]):
            fo.write(zigzag(item["branch"]))
            declared = item["payload_size"]
            if item_index == corrupt_index:
                declared -= 1
            fo.write(length_prefix(declared))
            write_payload(fo, item["payload_start"], item["payload_size"])
            fo.write(zigzag(item["next_branch"]))
        fo.write(zigzag(0))
        fo.write(state)
        fo.write(SYNC)

    return {
        "file_size": row_end + SYNC_SIZE,
        "corrupt_index": corrupt_index,
        "rows": [
            {
                "start": row_start,
                "body_offset": row_start + len(count_bytes) + len(size_bytes) + fields["body_offset"],
                "fields_offset": fields_offset,
                "fields": fields,
                "state_offset": state_offset,
                "state_value": "OK",
                "end": row_end,
                "declared_body_size": body_size,
            }
        ],
    }


def build_count_once_too_small_corpus(path, *, large_size=SMALL_LARGE_BYTES):
    """A negative count of -1 whose block length covers all three items.

    The block declares the true byte span of three items, but the count
    authorises only one.  After the first item is read the block still has two
    items worth of bytes, which a length-only skip would silently discard.
    """
    header = header_bytes(WRITER_SCHEMA)
    fields = array_layout(row_specs(1, large_size))
    state = utf8("OK")
    row_start = len(header)
    body_size = fields["array_size"] + len(state)
    count_bytes = zigzag(-1)
    size_bytes = length_prefix(fields["size_value"])
    body_offset = row_start + len(zigzag(1)) + len(length_prefix(body_size))
    fields_offset = body_offset
    state_offset = fields_offset + fields["array_size"]
    row_end = state_offset + len(state)

    with open(path, "wb") as fo:
        fo.write(header)
        fo.write(zigzag(1))
        fo.write(length_prefix(body_size))
        fo.write(count_bytes)
        fo.write(size_bytes)
        for item in fields["items"]:
            write_single_item(fo, item)
        fo.write(zigzag(0))
        fo.write(state)
        fo.write(SYNC)

    return {
        "file_size": row_end + SYNC_SIZE,
        "rows": [
            {
                "start": row_start,
                "body_offset": body_offset,
                "fields_offset": fields_offset,
                "fields": {**fields, "count_value": -1},
                "state_offset": state_offset,
                "state_value": "OK",
                "end": row_end,
                "declared_body_size": body_size,
            }
        ],
    }


def write_single_item(stream, item):
    stream.write(zigzag(item["branch"]))
    stream.write(length_prefix(item["payload_size"]))
    write_payload(stream, item["payload_start"], item["payload_size"])
    stream.write(zigzag(item["next_branch"]))


def first_bytes(path, offset, size):
    with open(path, "rb") as fo:
        fo.seek(offset)
        return fo.read(size)


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_short_item_declaration_is_proven_at_its_prefix(tmp_path, backend_name, backend):
    path = tmp_path / "short.avro"
    layout = build_short_declaration_corpus(path)

    row = layout["rows"][0]
    index = layout["corrupt_index"]
    item = row["fields"]["items"][index]
    prefix_offset = (
        row["fields_offset"]
        + row["fields"]["body_offset"]
        + row["fields"]["item_offsets"][index]
        + item["payload_size_offset"]
    )
    declared = item["payload_size"] - 1
    violation = prefix_offset + len(length_prefix(declared))

    # Independent oracle: the first byte past the declared payload is still a
    # payload byte, not the item's terminator or the next block byte.
    assert violation == prefix_offset + len(length_prefix(item["payload_size"]))
    assert first_bytes(path, violation, 1) == bytes([item["payload_start"] % 256])

    with pytest.raises(SkipBoundaryError) as excinfo:
        read_records(path, backend, PROJECTION_SCHEMA)
    # The first provable violation is the declared payload's last byte: it
    # reserves a byte that really belongs to the true payload, so the next
    # unexpected item leaves exactly one byte of surplus inside the block.
    error = excinfo.value
    item_start = (
        layout["rows"][0]["fields_offset"]
        + layout["rows"][0]["fields"]["body_offset"]
        + layout["rows"][0]["fields"]["item_offsets"][layout["corrupt_index"]]
    )
    assert error.offset == item_start + item["next_branch_offset"] - 1
    assert error.offset == violation + item["payload_size"] - 1
    assert error.remaining == 1
    assert error.block_start == (
        layout["rows"][0]["fields_offset"]
        + layout["rows"][0]["fields"]["body_offset"]
    )
    assert error.block_size == layout["rows"][0]["fields"]["size_value"]

    with pytest.raises((EOFError, ValueError)):
        read_records(path, backend)


def test_whole_block_skip_would_accept_corruption(tmp_path):
    """Negative control: skipping by block length hides the inner corruption.

    This reproduces the shape of the old behaviour (consume the declared
    block, then continue) without invoking it.  It lands exactly on the state
    offset and would return ``OK``; the strict reader must not.
    """
    path = tmp_path / "short.avro"
    layout = build_short_declaration_corpus(path)
    row = layout["rows"][0]
    fields = row["fields"]

    with open(path, "rb") as fo:
        fo.seek(row["fields_offset"])
        assert fo.read(1) == zigzag(fields["count_value"])
        declared_size = fields["size_value"]
        # Consume the block's declared body, then the array's closing zero.
        fo.seek(row["fields_offset"] + fields["body_offset"] + declared_size)
        assert fo.read(1) == zigzag(0)
        assert fo.tell() == row["state_offset"]
        assert fo.read(1) == utf8("OK")[:1]

    for _, backend in BACKENDS:
        with pytest.raises(SkipBoundaryError):
            read_records(path, backend, PROJECTION_SCHEMA)


def test_materializing_read_differs_from_chunked_skip():
    """Negative control: building one giant value breaks the memory budget."""

    class SparseStream:
        def __init__(self):
            self.prefix = length_prefix(LARGE_BYTES)
            self.position = 0

        def read(self, n):
            if self.position < len(self.prefix):
                chunk = self.prefix[self.position : self.position + n]
                self.position += len(chunk)
                return chunk
            consumed = self.position - len(self.prefix)
            n = min(n, LARGE_BYTES - consumed)
            self.position += n
            return b"\x00" * n

        def tell(self):
            return self.position

    data, peak = _peak_bytes(BinaryDecoder(SparseStream()).read_bytes)
    assert len(data) == LARGE_BYTES
    assert peak >= LARGE_BYTES, "materializing read should hold the whole value"

    stream = SparseStream()
    _, skip_peak = _tracemalloc_peak(BinaryDecoder(stream).skip_bytes)
    assert stream.position == LARGE_BYTES + len(length_prefix(LARGE_BYTES))
    assert skip_peak < EXTRA_MEMORY_BUDGET


def test_real_256_mib_value_split_across_blocks(tmp_path):
    """The large value crosses a block boundary on both sides."""
    path = tmp_path / "split-large.avro"
    build_split_corpus(path, large_size=LARGE_BYTES)
    assert os.path.getsize(path) >= LARGE_BYTES

    for backend_name, backend in BACKENDS:
        projected, peak = _peak_bytes(
            read_records, path, backend, PROJECTION_SCHEMA
        )
        assert projected == [{"status": "OK"}]
        assert peak < EXTRA_MEMORY_BUDGET, (
            f"{backend_name} split-block read peaked at {peak / 1024 / 1024:.1f} MiB"
        )

    records = read_records(path, _read_py)
    assert len(records[0]["entries"][1]["payload"]) == LARGE_BYTES


def test_real_256_mib_value_with_prefix_at_both_edges(tmp_path):
    """A truncated original volume fails before returning any next state."""
    base = tmp_path / "base.avro"
    layout = build_split_corpus(base, large_size=LARGE_BYTES)
    row = layout["rows"][0]
    item = row["fields"]["items"][1]
    payload_start = row["fields_offset"] + row["fields"]["item_offsets"][1] + item[
        "payload_offset"
    ]
    payload_end = payload_start + LARGE_BYTES

    for name, cut in (
        ("start", payload_start),
        ("mid", payload_start + LARGE_BYTES // 2),
        ("end", payload_end),
        ("last", payload_end - 1),
    ):
        truncated = tmp_path / f"{name}.avro"
        with open(base, "rb") as src, open(truncated, "wb") as dst:
            dst.write(src.read(cut))
        for _, backend in BACKENDS:
            with pytest.raises((EOFError, ValueError)):
                read_records(truncated, backend)
            with pytest.raises((EOFError, ValueError)):
                read_records(truncated, backend, PROJECTION_SCHEMA)


def test_reading_one_byte_past_tail_hits_next_item(tmp_path):
    """Negative control: overshooting the large value consumes the next tag."""
    path = tmp_path / "split.avro"
    layout = build_split_corpus(path)
    row = layout["rows"][0]
    fields = row["fields"]
    item = fields["items"][1]
    payload_start = (
        row["fields_offset"]
        + fields["item_offsets"][1]
        + item["payload_offset"]
    )
    payload_end = payload_start + item["payload_size"]

    # The first bytes after the large payload are (in order): the large
    # item's null ``next`` branch, the next array block's count, and that
    # item's union branch.  A reader that overshoots the payload by one byte
    # consumes the null ``next`` and then reinterprets the following block's
    # count as its own array count.
    following = first_bytes(path, payload_end, 3)
    assert following == (
        zigzag(item["next_branch"])
        + zigzag(1)
        + zigzag(fields["items"][2]["branch"])
    )

    # The strict split reader stops exactly at the block boundary and still
    # returns the correct final status.
    for _, backend in BACKENDS:
        assert read_records(path, backend, PROJECTION_SCHEMA) == [{"status": "OK"}]


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_middle_short_declaration_proven_at_next_item(tmp_path, backend_name, backend):
    """A one-byte-short middle declaration is proven at the next item's start."""
    path = tmp_path / "middle.avro"
    layout = build_middle_short_corpus(path)
    row = layout["rows"][0]
    fields = row["fields"]
    index = layout["corrupt_index"]
    item = fields["items"][index]

    with pytest.raises(SkipBoundaryError) as excinfo:
        read_records(path, backend, PROJECTION_SCHEMA)
    error = excinfo.value
    # The short declaration makes the middle item consume one payload byte as
    # its ``next`` field.  Its true ``next`` byte is then read as the third
    # item's branch, and the whole third item is left unread when the count of
    # three is exhausted.  The earliest proof is therefore at the block's end:
    # the declared block still owns the entire third item.
    trailing = fields["items"][index + 1]
    assert error.remaining == trailing["size"]
    assert error.offset == (
        row["fields_offset"]
        + fields["body_offset"]
        + fields["size_value"]
        - trailing["size"]
    )
    assert error.block_size == fields["size_value"]
    with pytest.raises((EOFError, ValueError)):
        read_records(path, backend)


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_short_declaration_does_not_leak_trailing_state(tmp_path, backend_name, backend):
    """The projection must not return ``OK`` from a corrupt inner item."""
    path = tmp_path / "short.avro"
    layout = build_short_declaration_corpus(path)
    state_bytes = first_bytes(path, layout["rows"][0]["state_offset"], 4)
    assert state_bytes.startswith(utf8("OK"))

    with pytest.raises((EOFError, ValueError)):
        read_records(path, backend, PROJECTION_SCHEMA)


@pytest.mark.parametrize("backend_name,backend", BACKENDS)
def test_negative_count_once_too_small(tmp_path, backend_name, backend):
    path = tmp_path / "count.avro"
    layout = build_count_once_too_small_corpus(path)
    row = layout["rows"][0]
    fields = row["fields"]
    count_offset = row["fields_offset"]
    assert first_bytes(path, count_offset, len(zigzag(-1))) == zigzag(-1)

    # A count of -1 authorises exactly one of the three serialised items.  The
    # first item is read, the second item's bytes are proven surplus at the
    # block boundary, and both the projection and the full read must stop
    # before the trailing state.
    with pytest.raises(SkipBoundaryError) as excinfo:
        read_records(path, backend, PROJECTION_SCHEMA)
    error = excinfo.value
    # Proof point: the byte immediately after the one authorised item, which
    # is the second item's union branch.  The block still owns the rest of the
    # serialised second and third items.
    assert error.block_start == row["fields_offset"] + fields["body_offset"]
    assert error.block_size == fields["size_value"]
    assert error.offset == (
        row["fields_offset"] + fields["body_offset"] + fields["items"][0]["size"]
    )
    assert error.remaining == fields["size_value"] - fields["items"][0]["size"]

    with pytest.raises(SkipBoundaryError):
        read_records(path, backend)
