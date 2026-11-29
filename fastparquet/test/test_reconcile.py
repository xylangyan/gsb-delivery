import struct

import pandas as pd
import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from fastparquet import ParquetFile  # noqa: E402
from fastparquet.cencoding import from_buffer  # noqa: E402
from fastparquet.reconcile import (  # noqa: E402
    Criterion, Reconciler, RowGroupRef,
)
from fastparquet.writer import write_thrift  # noqa: E402
from .util import tempdir  # noqa: E402,F401


def combine_parts(paths, out):
    """Join independently-written single-row-group files into one archive."""
    bodies = []
    groups = []
    fmd = None
    for path in paths:
        data = open(path, "rb").read()
        size = struct.unpack("<I", data[-8:-4])[0]
        footer = data[-8 - size:-8]
        part = from_buffer(footer, "FileMetaData")
        if fmd is None:
            fmd = part
        groups.extend(list(part.row_groups))
        bodies.append(data[4:len(data) - 8 - size])
    base = 0
    for rg, body in zip(groups, bodies):
        for col in rg.columns:
            md = col.meta_data
            for attr in ("data_page_offset", "dictionary_page_offset",
                         "index_page_offset"):
                value = getattr(md, attr, None)
                if value is not None:
                    setattr(md, attr, value + base)
            if col.file_offset is not None:
                col.file_offset = col.file_offset + base
        base += len(body)
    fmd.row_groups = groups
    fmd.num_rows = sum(rg.num_rows for rg in groups)
    with open(out, "wb") as fh:
        fh.write(b"PAR1")
        for body in bodies:
            fh.write(body)
        fh.write(struct.pack("<I", write_thrift(fh, fmd)))
        fh.write(b"PAR1")


def _ts(value):
    return pd.Timestamp("2024-11-03 " + value)


@pytest.fixture()
def archives(tempdir):
    left_schema = pa.schema([
        ("local_time", pa.timestamp("ms")),
        ("offset_minutes", pa.int32()),
        ("station", pa.string()),
        ("released", pa.bool_()),
    ])
    g0 = pa.table({
        "local_time": pa.array([_ts("00:20:00"), _ts("00:40:00")],
                               type=pa.timestamp("ms")),
        "offset_minutes": pa.array([-240, -240], type=pa.int32()),
        "station": pa.array(["A", "B"]),
        "released": pa.array([True, True]),
    }, schema=left_schema)
    g1 = pa.table({
        "local_time": pa.array([_ts("01:10:00"), _ts("01:20:00"),
                                _ts("01:25:00"), _ts("01:30:00")],
                               type=pa.timestamp("ms")),
        "offset_minutes": pa.array([-240, -300, -240, -300], type=pa.int32()),
        "station": pa.array(["A", "X", "B", "C"]),
        "released": pa.array([True, False, True, True]),
    }, schema=left_schema)
    left0 = f"{tempdir}/left0.parquet"
    left1 = f"{tempdir}/left1.parquet"
    pq.write_table(g0, left0, compression="snappy", write_statistics=True,
                   sorting_columns=[pq.SortingColumn(0), pq.SortingColumn(2)])
    pq.write_table(g1, left1, compression="snappy", write_statistics=True,
                   sorting_columns=[pq.SortingColumn(0)])
    left = f"{tempdir}/left.parquet"
    combine_parts([left0, left1], left)

    right_schema = pa.schema([
        ("utc", pa.timestamp("ns", tz="UTC")),
        ("station", pa.string()),
        ("released", pa.bool_()),
    ])
    r0 = pa.table({
        "utc": pa.array([pd.Timestamp("2024-11-03 06:30:00", tz="UTC"),
                         pd.Timestamp("2024-11-03 06:30:00.000000001",
                                      tz="UTC")],
                        type=pa.timestamp("ns", tz="UTC")),
        "station": pa.array(["B", "A"]),
        "released": pa.array([False, True]),
    }, schema=right_schema)
    r1 = pa.table({
        "utc": pa.array([pd.Timestamp("2024-11-03 07:00:00", tz="UTC"),
                         pd.Timestamp("2024-11-03 06:59:00", tz="UTC")],
                        type=pa.timestamp("ns", tz="UTC")),
        "station": pa.array(["B", "A"]),
        "released": pa.array([True, True]),
    }, schema=right_schema)
    right0 = f"{tempdir}/right0.parquet"
    right1 = f"{tempdir}/right1.parquet"
    pq.write_table(r0, right0, compression="snappy", write_statistics=True,
                   sorting_columns=[pq.SortingColumn(0)])
    pq.write_table(r1, right1, compression="snappy", write_statistics=True)
    right = f"{tempdir}/right.parquet"
    combine_parts([right0, right1], right)
    return left, right


CRITERIA = [
    dict(name="full"),
    dict(name="released", released_only=True),
    dict(name="from0625", utc_start="2024-11-03T06:25:00Z"),
    dict(name="before0645_released",
         utc_end="2024-11-03T06:45:00Z", released_only=True),
]


def test_first_round(archives):
    left, right = archives
    session = Reconciler(left, right, closed={"right": [0]})
    results = {r.criterion.name: r for r in session.run(CRITERIA)}

    full = results["full"]
    assert full.status == "inversion"
    a, b = full.first_inversion
    assert (a.side, a.row_group, a.row) == ("left", 1, 1)
    assert (b.side, b.row_group, b.row) == ("left", 1, 2)
    assert a.key.station == "X" and b.key.station == "B"
    assert b.utc_ns - a.utc_ns == -55 * 60 * 10**9

    released = results["released"]
    assert released.status == "pending"
    assert [(g.side, g.row_group) for g in released.pending_groups] == [
        ("right", 0)]
    assert len(released.observed_inversions) == 1
    later_a, later_b = released.observed_inversions[0]
    assert (later_a.row_group, later_a.row) == (1, 0)
    assert (later_b.row_group, later_b.row) == (1, 1)

    assert results["from0625"].status == "pending"
    before = results["before0645_released"]
    assert before.status == "pending"
    assert before.observed_inversions == []


def test_after_right_group_zero_opens(archives):
    left, right = archives
    session = Reconciler(left, right, closed={"right": [0]})
    session.run(CRITERIA)
    session.authorize("right", 0)
    results = {r.criterion.name: r for r in session.run(CRITERIA)}

    a, b = results["released"].first_inversion
    assert (a.row_group, a.row) == (1, 0)
    assert (b.row_group, b.row) == (1, 1)
    assert a.key.station == "B" and b.key.station == "A"
    assert a.utc_ns - b.utc_ns == 60 * 10**9

    a, b = results["from0625"].first_inversion
    assert (a.side, a.row_group, a.row) == ("left", 1, 3)
    assert (b.side, b.row_group, b.row) == ("right", 0, 0)
    assert (a.key.station, b.key.station) == ("C", "B")
    assert a.utc_ns == b.utc_ns

    joined = results["before0645_released"]
    assert joined.status == "joined"
    assert (joined.left_edge.row_group, joined.left_edge.row) == (1, 3)
    assert (joined.right_edge.row_group, joined.right_edge.row) == (0, 1)
    assert joined.left_edge.key.station == "C"
    assert joined.right_edge.key.station == "A"
    assert joined.right_edge.utc_ns == joined.left_edge.utc_ns + 1


def test_left_footer_only_group_is_never_read(archives):
    left, right = archives
    session = Reconciler(left, right, closed={"right": [0]})
    session.run(CRITERIA)
    session.authorize("right", 0)
    session.run(CRITERIA)
    assert ("left", 0) not in session._cache
    assert not any(key[0] == "left" and key[1] == 0
                   for key in session.read_counts)


def test_column_chunks_are_read_once(archives):
    left, right = archives
    session = Reconciler(left, right, closed={"right": [0]})
    session.run(CRITERIA)
    first = dt = dict(session.read_counts)
    session.run(CRITERIA)
    assert session.read_counts == first
    session.authorize("right", 0)
    session.run(CRITERIA)
    expected = {}
    for side, groups in (("left", [1]), ("right", [0, 1])):
        for rg in groups:
            for name in (session.columns["left_time"]
                         if side == "left" else session.columns["right_time"],
                         "station", "released"):
                expected[(side, rg, name)] = 1
            if side == "left":
                expected[(side, rg, "offset_minutes")] = 1
    for key, value in expected.items():
        assert session.read_counts[key] == value


def test_empty_station_orders_last():
    from fastparquet.reconcile import _key_lt, CompareKey
    empty = CompareKey(10, "")
    station = CompareKey(10, "A")
    assert _key_lt(station, empty)
    assert not _key_lt(empty, station)


def test_parquetfile_entry(archives):
    left, right = archives
    pf = ParquetFile(left)
    results = pf.reconcile(right, [dict(name="full")],
                           closed={"right": [0]})
    assert results[0].status == "inversion"
    results = pf.reconcile(
        right,
        [dict(name="before0645_released",
              utc_end="2024-11-03T06:45:00Z", released_only=True)],
        authorize={"right": [0]})
    assert results[0].joined


def test_window_boundaries_keep_nanoseconds(archives):
    left, right = archives
    session = Reconciler(left, right)
    session.authorize("right", 0)
    results = session.run([
        dict(name="from_exact", utc_start="2024-11-03T06:30:00Z"),
        dict(name="from_exact_plus_one_ns",
             utc_start="2024-11-03T06:30:00.000000001Z"),
        dict(name="pair_at_exact",
             utc_start="2024-11-03T06:30:00Z",
             utc_end="2024-11-03T06:30:00.000000001Z"),
        dict(name="before_all", utc_end="2024-11-03T00:00:00Z"),
    ])

    exact = results[0]
    assert exact.inversion
    a, b = exact.first_inversion
    assert (a.row_group, a.row) == (1, 3)
    assert (b.row_group, b.row) == (0, 0)
    assert a.utc_ns == b.utc_ns == 1730615400000000000

    plus_one = results[1]
    assert plus_one.inversion
    a, b = plus_one.first_inversion
    assert (a.row_group, a.row) == (1, 0)
    assert (b.row_group, b.row) == (1, 1)

    pair = results[2]
    assert pair.inversion
    a, b = pair.first_inversion
    assert (a.row_group, a.row) == (1, 3)
    assert (b.row_group, b.row) == (0, 0)
    assert (a.key.station, b.key.station) == ("C", "B")

    assert results[3].joined
    assert results[3].left_edge is None and results[3].right_edge is None


def test_footer_excluded_group_is_not_read(archives):
    left, right = archives
    session = Reconciler(left, right)
    results = session.run([dict(name="before_all",
                                utc_end="2024-11-03T00:00:00Z")])
    assert results[0].joined
    assert session.read_counts == {}
