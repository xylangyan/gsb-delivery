import dataclasses
import typing as T

import numpy as np
import pytest

from cfgrib import station_wind as sw


# A deliberately tiny regular grid: three longitudes around 0 and two rows.
# Row 1 is stored in reverse order, as if ``alternativeRowScanning`` had been
# quietly applied to just that field.  Stations remember their *true*
# longitude, so a reader that ignores the row direction will get 1/359 swapped.
LONS = [359.0, 0.0, 1.0]
LATS = [1.0, 0.0]


def make_grid(alternative: bool = False) -> sw.RegularGrid:
    return sw.RegularGrid.from_axes(
        LONS, LATS, alternative_row_scanning=alternative
    )


class FakeField(dict):
    """A field whose ``values`` access is recorded by its parent index."""

    def __init__(
        self,
        source_id: str,
        raw: T.Sequence[T.Any],
        missing: float = np.nan,
        alternative_row_scanning: bool = False,
        header: T.Optional[T.Mapping[str, T.Any]] = None,
    ):
        super().__init__(
            Nx=3,
            Ny=2,
            longitudeOfFirstGridPointInDegrees=359.0,
            longitudeOfLastGridPointInDegrees=1.0,
            iDirectionIncrementInDegrees=1.0,
            iScansNegatively=0,
            latitudeOfFirstGridPointInDegrees=1.0,
            latitudeOfLastGridPointInDegrees=0.0,
            jDirectionIncrementInDegrees=1.0,
            jScansPositively=0,
            alternativeRowScanning=int(alternative_row_scanning),
        )
        if header:
            self.update(header)
        self.source_id = source_id
        self._raw = np.asarray(raw, dtype=float)
        self._log: T.List[str] = []
        self.missing = missing

    def __getitem__(self, key):
        if key == "values":
            self._log.append(self.source_id)
            return self._raw
        if key == "missingValue":
            return self.missing
        return super().__getitem__(key)


class FakeIndex:
    """Same ``Index`` entry point used by the production code."""

    def __init__(self, fields: T.Mapping[str, T.Any]):
        self.fields = dict(fields)
        self.decoded: T.List[str] = []
        for field in self.fields.values():
            field._log = self.decoded

    def get_field(self, field_id):
        field = self.fields[field_id]
        return field

    def __getitem__(self, field_id):
        return self.get_field(field_id)


def values(row0: T.Sequence[float], row1: T.Sequence[float], reverse_row1: bool = False):
    row1 = list(row1)
    if reverse_row1:
        row1 = row1[::-1]
    return list(row0) + row1


def source(index: FakeIndex, source_id: str, component: str) -> sw.SourceField:
    return sw.SourceField.from_index(index, source_id, component, source_id=source_id)


def stations(priority: T.Mapping[str, T.Sequence[str]]) -> T.List[sw.Station]:
    """Stations 1..6 on the grid; the roster gives each a pair preference."""
    return [
        sw.Station(1, "one", 1.0, 359.0, tuple(priority.get("one", ()))),
        sw.Station(2, "two", 1.0, 0.0, tuple(priority.get("two", ()))),
        sw.Station(3, "three", 1.0, 1.0, tuple(priority.get("three", ()))),
        sw.Station(4, "four", 0.0, 359.0, tuple(priority.get("four", ()))),
        sw.Station(5, "five", 0.0, 0.0, tuple(priority.get("five", ()))),
        sw.Station(6, "six", 0.0, 1.0, tuple(priority.get("six", ()))),
    ]


PAIRS = [
    sw.ApprovedPair("U1/V1", "U1", "V1"),
    sw.ApprovedPair("U2/V2", "U2", "V2"),
    sw.ApprovedPair("U2/V3", "U2", "V3"),
]


# The handover bitmaps.  U1/V1 is only approved/complete for stations 1-4;
# U2/V2 lacks station 6; U2/V3 is the only pair that covers station 6.
DEFAULT_BITMAPS = [
    sw.MissingBitmap.from_compact("U1", "4-5"),
    sw.MissingBitmap.from_compact("V1", "4-5"),
    sw.MissingBitmap.from_compact("V2", "2-3,5"),
    sw.MissingBitmap.from_compact("V3", "0-1,4"),
]


def build_index():
    # U2's row 1 is the one quietly reversed.  Values are chosen so that
    # longitude 0 has different raw values on either side of it.
    fields = {
        "U1": FakeField("U1", values([1, 2, 3], [4, 5, 6])),
        "V1": FakeField("V1", values([11, 12, 13], [14, 15, 16])),
        "U2": FakeField(
            "U2",
            values([21, 22, 23], [26, 25, 24], reverse_row1=True),
            alternative_row_scanning=True,
        ),
        "V2": FakeField("V2", values([31, 32, 33], [34, 35, 36])),
        "V3": FakeField("V3", values([41, 42, 43], [44, 45, 46])),
    }
    index = FakeIndex(fields)
    index.value_fields = {
        "U1": [1, 2, 3, 4, 5, 6],
        "V1": [11, 12, 13, 14, 15, 16],
        "U2": [21, 22, 23, 24, 25, 26],
        "V2": [31, 32, 33, 34, 35, 36],
        "V3": [41, 42, 43, 44, 45, 46],
    }
    return index, index.decoded


def test_grid_direction_and_alternative_rows() -> None:
    normal = make_grid()
    # Row 0 is stored left-to-right: lon 359, 0, 1 -> slots 0, 1, 2.
    assert normal.storage_sequence_of(1.0, 359.0) == 0
    assert normal.storage_sequence_of(1.0, 0.0) == 1
    assert normal.storage_sequence_of(1.0, 1.0) == 2
    assert normal.storage_sequence_of(0.0, 359.0) == 3
    assert normal.storage_sequence_of(0.0, 0.0) == 4
    assert normal.storage_sequence_of(0.0, 1.0) == 5
    assert normal.raw_position(0.0, 1.0) == (1, 2)

    alternate = make_grid(alternative=True)
    # Second row is stored right-to-left: station "six" (lon 1) lives at
    # the leftmost physical slot of that row.
    assert alternate.storage_sequence_of(0.0, 1.0) == 3
    assert alternate.storage_sequence_of(0.0, 0.0) == 4
    assert alternate.storage_sequence_of(0.0, 359.0) == 5


def test_missing_bitmap_compact_runs() -> None:
    bitmap = sw.MissingBitmap.from_compact("U2", "0-1,4")
    assert bitmap.to_compact() == "0-1,4"
    assert bitmap.is_missing(0) and bitmap.is_missing(1) and bitmap.is_missing(4)
    assert not bitmap.is_missing(2) and not bitmap.is_missing(3)
    assert (
        bitmap.union(sw.MissingBitmap.from_compact("U2", "3")).to_compact() == "0-1,3-4"
    )
    removed = bitmap.difference(sw.MissingBitmap.from_compact("U2", "1"))
    assert removed.runs == ((0, 0), (4, 4))


def test_pair_coverage_and_minimal_sources() -> None:
    index, decoded = build_index()
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations({}),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    plan = planner.plan()
    assert plan.decode_count == 3
    assert set(plan.chosen_sources) == {"U2", "V2", "V3"}
    assert set(plan.covered) == {1, 2, 3, 4, 5, 6}
    coverage = {c.pair_id: set(c.usable_stations) for c in plan.pairs}
    assert coverage["U1/V1"] == {1, 2, 3, 4}
    assert coverage["U2/V2"] == {1, 2, 5}
    assert coverage["U2/V3"] == {3, 4, 6}
    assert decoded == []  # planning must not touch values


def test_greedy_first_pair_costs_two_more_fields() -> None:
    index, _ = build_index()
    priority = {
        "one": ("U1/V1", "U2/V2"),
        "two": ("U1/V1", "U2/V2"),
        "three": ("U1/V1", "U2/V3"),
        "four": ("U1/V1", "U2/V3"),
        "five": ("U2/V2",),
        "six": ("U2/V3",),
    }
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations(priority),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    plan = planner.plan()
    assert plan.decode_count == 3
    assert set(plan.chosen_sources) == {"U2", "V2", "V3"}
    # Every station's first preference is honoured where the selected pair
    # exists; six and five are forced to their only option.
    assert plan.assignments[1] == "U2/V2"
    assert plan.assignments[5] == "U2/V2"
    assert plan.assignments[6] == "U2/V3"


def test_forcing_first_pair_costs_three_more_sources() -> None:
    index, decoded = build_index()
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations({}),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    free = planner.plan()
    forced = planner.plan(required_pairs=("U1/V1",))
    assert free.decode_count == 3
    # U1/V1 adds U1 and V1, and the remaining stations still need V2 and V3
    # on top of the shared U2: five fields in total, three more than the
    # unconstrained handover.  Nothing is decoded during planning.
    assert forced.decode_count == 5
    assert set(forced.chosen_sources) == {"U1", "V1", "U2", "V2", "V3"}
    assert decoded == []


def test_station_assignment_prefers_roster_order() -> None:
    index, _ = build_index()
    priority = {"one": ("U1/V1", "U2/V2")}
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations(priority),
        [sw.ApprovedPair("U1/V1", "U1", "V1"), sw.ApprovedPair("U2/V2", "U2", "V2")],
        DEFAULT_BITMAPS,
    )
    plan = planner.plan()
    # U1/V1 alone covers four, U2/V2 alone covers three, together still six
    # but U1/V1 never covers five, so both pairs are required for full cover.
    assert plan.assignments[1] == "U1/V1"


def test_read_decodes_each_source_once_and_reports_moves() -> None:
    index, decoded = build_index()
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations({}),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    table = planner.read()
    assert sorted(decoded) == ["U2", "V2", "V3"]
    assert len(decoded) == 3
    assert [r.station.name for r in table.covered] == [
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
    ]

    # Station 6 is at longitude 1 on the second row, which U2 stores in
    # reverse.  Its raw slot is therefore 3, and the value is the leftmost
    # of the stored row (24), not 26 as a naive reader would pick.
    rec = table.by_name("six")
    assert rec.pair_id == "U2/V3"
    assert rec.u_sequence == 3 and rec.v_sequence == 5
    assert (rec.u_raw, rec.v_raw) == (24, 46)

    # Station 4's raw values are untouched by the reversal on row 0.
    rec = table.by_name("four")
    assert rec.u_sequence == 5
    assert (rec.u_raw, rec.v_raw) == (26, 44)
    # Station five is in the middle of the reversed row: raw sequence 4.
    rec = table.by_name("five")
    assert rec.u_sequence == 4
    assert (rec.u_raw, rec.v_raw) == (25, 35)


def test_bitmap_marks_station_as_unobservable() -> None:
    index, _ = build_index()
    bitmap = sw.MissingBitmap.from_compact("V2", "4")  # station five
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations({}),
        PAIRS,
        [*DEFAULT_BITMAPS, bitmap],
    )
    plan = planner.plan()
    assert 5 not in plan.covered
    assert "V2" in plan.unobservable[5]
    # Five is only in U2/V2, so it is reported separately as unobservable.
    assert "only" not in plan.unobservable[5]
    assert "V2" in plan.unobservable[5]


def test_bitmaps_of_same_source_disagree() -> None:
    index, _ = build_index()
    first = sw.MissingBitmap("U2", ((4, 4),), origin="forecast A")
    second = sw.MissingBitmap("U2", ((0, 0),), origin="forecast B")
    planner = sw.WindPlanner(
        [
            source(index, sid, "U" if sid.startswith("U") else "V")
            for sid in ("U1", "V1", "U2", "V2", "V3")
        ],
        stations({}),
        [PAIRS[1], PAIRS[2]],
        [first, second],
    )
    plan = planner.plan()
    # Every pair that reads U2 must reject position 0 as contradictory, so
    # stations one and four cannot be filled from any other forecast either.
    assert plan.bitmap_conflicts
    assert any("U2" in message for message in plan.bitmap_conflicts.values())
    table = planner.read(plan)
    assert table.uncovered


def test_partial_bitmaps_sum_without_conflict() -> None:
    index, _ = build_index()
    first = sw.MissingBitmap("U2", ((4, 5),), complete=False, origin="part 1")
    second = sw.MissingBitmap("U2", ((0, 1),), complete=False, origin="part 2")
    planner = sw.WindPlanner(
        [
            source(index, sid, "U" if sid.startswith("U") else "V")
            for sid in ("U1", "V1", "U2", "V2", "V3")
        ],
        stations({}),
        [PAIRS[1], PAIRS[2]],
        [first, second],
    )
    plan = planner.plan()
    assert not plan.bitmap_conflicts
    coverage = {c.pair_id: set(c.usable_stations) for c in plan.pairs}
    # U2 raw sequences 0, 1, 4 and 5 are gone; six (sequence 3) survives.
    assert coverage["U2/V2"] == {3, 6}


def test_missing_moves_with_reversed_row() -> None:
    index, _ = build_index()
    # U2's row 1 is stored reversed, so raw sequence 3 is station six
    # (longitude 1), not station four.  A bitmap keyed on raw storage order
    # must therefore remove station six, leaving station four intact.
    bitmap = sw.MissingBitmap("U2", ((3, 3),), origin="raw-order bitmap")
    planner = sw.WindPlanner(
        [
            source(index, sid, "U" if sid.startswith("U") else "V")
            for sid in ("U1", "V1", "U2", "V2", "V3")
        ],
        stations({}),
        [PAIRS[2]],
        [bitmap],
    )
    plan = planner.plan()
    coverage = {c.pair_id: set(c.usable_stations) for c in plan.pairs}
    assert 6 in plan.unobservable and 4 not in plan.unobservable
    table = planner.read(plan)
    assert table.by_name("four").complete
    assert not table.by_name("six").complete


def test_decoded_value_contradicts_bitmap_is_not_handed_over() -> None:
    index, _ = build_index()
    # The bitmap claims V2 is present at station five, but the decoded raw
    # value is missing.  The bitmap must not be "fixed" by borrowing V3.
    index.fields["V2"]._raw[4] = np.nan
    planner = sw.WindPlanner(
        [
            source(index, sid, "U" if sid.startswith("U") else "V")
            for sid in ("U1", "V1", "U2", "V2", "V3")
        ],
        stations({}),
        [PAIRS[1]],
    )
    table = planner.read()
    assert table.by_name("five") not in table.covered
    assert "V2" in table.by_name("five").reason
    assert "V2" in table.bitmap_conflicts


def test_unapproved_fillers_are_not_counted() -> None:
    index, decoded = build_index()
    # U9/V9 fill each other's missing points but are not an approved pair.
    index.fields["U9"] = FakeField("U9", values([1, 1, 1], [1, 1, 1]))
    index.fields["V9"] = FakeField("V9", values([2, 2, 2], [2, 2, 2]))
    planner = sw.WindPlanner(
        [
            *[
                source(index, sid, "U" if sid.startswith("U") else "V")
                for sid in ("U1", "V1", "U2", "V2", "V3")
            ],
            sw.SourceField("U9", "U", index.get_field("U9"), role="filler"),
            sw.SourceField("V9", "V", index.get_field("V9"), role="filler"),
        ],
        stations({}),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    plan = planner.plan()
    assert "U9" not in plan.chosen_sources and "V9" not in plan.chosen_sources
    table = planner.read(plan)
    assert set(table.decoded_sources) == {"U2", "V2", "V3"}


def test_large_window_plan_does_not_read_values() -> None:
    # 3600 x 1800 grid with a long station window and huge missing runs.
    header = {
        "Nx": 3600,
        "Ny": 1800,
        "longitudeOfFirstGridPointInDegrees": 0.0,
        "longitudeOfLastGridPointInDegrees": 359.9,
        "iDirectionIncrementInDegrees": 0.1,
        "latitudeOfFirstGridPointInDegrees": 0.0,
        "latitudeOfLastGridPointInDegrees": 179.9,
        "jDirectionIncrementInDegrees": 0.1,
        "jScansPositively": 1,
    }
    u_field = FakeField("U1", np.zeros(3600 * 1800), header=header)
    v_field = FakeField("V1", np.zeros(3600 * 1800), header=header)
    decoded = u_field._log
    planner = sw.WindPlanner(
        [sw.SourceField("U1", "U", u_field), sw.SourceField("V1", "V", v_field)],
        [sw.Station(i, f"s{i}", 45.0 - i * 0.01, 10.0 + i * 0.05) for i in range(500)],
        [sw.ApprovedPair("U1/V1", "U1", "V1")],
        [sw.MissingBitmap.from_compact("U1", "0-1000000,9000000-10000000")],
    )
    plan = planner.plan()
    assert plan.decode_count == 2
    assert decoded == []
    # No full 2-D array is built; only a handful of small run tuples exist.
    assert sum(len(b.runs) for b in planner.bitmap_list["U1"]) <= 2
    assert u_field and v_field


def test_same_u_in_two_pairs_decoded_once() -> None:
    index, decoded = build_index()
    planner = sw.WindPlanner(
        [source(index, sid, "U" if sid.startswith("U") else "V") for sid in index.fields],
        stations({}),
        PAIRS,
        DEFAULT_BITMAPS,
    )
    table = planner.read()
    assert table.decoded_sources == ["U2", "V2", "V3"]
    assert decoded.count("U2") == 1
