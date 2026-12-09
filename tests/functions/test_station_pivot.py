"""Tests for batch-aware station long/wide reshaping.

The cases encode the station-records contract: positional resolution under
duplicated headers and indexes, three-way blank/missing/zero semantics,
measurement-number and approval evidence, and a bounded-memory fixed-range
extraction guarantee.
"""

import tracemalloc

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal, assert_series_equal

from janitor.functions.station_pivot import (
    APPROVAL_ORDER,
    APPROVAL_TAG,
    FIELD_TYPE,
    INDICATOR_ID,
    MEASUREMENT_NO,
    SOURCE_BATCH,
    SOURCE_COLUMN,
    SOURCE_DTYPE,
    SOURCE_POSITION,
    STATION_ID,
    STATUS_BLANK,
    STATUS_MEASURED,
    STATUS_MISSING,
    STATUS_PENDING,
    STATUS_SUPERSEDED,
    VALUE,
    VALUE_STATUS,
    build_station_dictionary,
    station_evidence,
    station_pivot_longer,
    station_pivot_wider,
)


def _layout(rows, **overrides):
    """Build a batch layout frame from compact row tuples."""
    frame = pd.DataFrame(
        rows,
        columns=[
            "position",
            SOURCE_COLUMN,
            STATION_ID,
            INDICATOR_ID,
            FIELD_TYPE,
            "specimen_id",
            "device_id",
            "tag_id",
        ],
    )
    for key, value in overrides.items():
        frame[key] = value
    return frame


@pytest.fixture
def duplicate_header_frame():
    """Wide frame with duplicated headers, duplicated index and blank cells."""
    return pd.DataFrame(
        [
            ["2026-12-01", 0.0, 1.5, "x"],
            ["2026-12-02", np.nan, 2.5, "   "],
            ["2026-12-03", 7.0, np.nan, "y"],
        ],
        columns=["date", "val", "val", "other"],
        index=[0, 0, 1],
    )


@pytest.fixture
def two_batch_dictionary():
    """Two batches, one wholly-missing indicator and a shared specimen."""
    first = _layout(
        [
            (1, "val", "S1", "PH", "float", "SP1", "DV1", "TG1"),
            (2, "val", "S1", "TEMP", "float", "SP2", "DV1", "TG2"),
            (3, "other", "S1", "NOTE", "string", "SP1", "DV2", "TG3"),
        ],
        **{APPROVAL_ORDER: [1, 1, 1]},
    )
    second = _layout(
        [
            (1, "val", "S1", "PH", "float", "SP3", "DV1", "TG4"),
            (np.nan, "ghost", "S1", "GHOST", "float", "SP4", "DV1", "TG5"),
        ],
        **{APPROVAL_ORDER: [2, 1]},
    )
    return build_station_dictionary({"b1": first, "b2": second})


@pytest.mark.functions
def test_dictionary_derives_stable_measurement_numbers(two_batch_dictionary):
    """The same specimen/device/tag triple maps to one measurement number."""
    dictionary = two_batch_dictionary
    triple_a = (
        dictionary.loc[dictionary[INDICATOR_ID] == "PH", "specimen_id"].iloc[0],
        dictionary.loc[dictionary[INDICATOR_ID] == "PH", "device_id"].iloc[0],
        dictionary.loc[dictionary[INDICATOR_ID] == "PH", "tag_id"].iloc[0],
    )
    assert triple_a == ("SP1", "DV1", "TG1")
    assert dictionary[MEASUREMENT_NO].is_unique
    assert set(dictionary[SOURCE_BATCH]) == {"b1", "b2"}
    missing_row = dictionary.loc[dictionary[INDICATOR_ID] == "GHOST"].iloc[0]
    assert pd.isna(missing_row[SOURCE_POSITION])


@pytest.mark.functions
def test_dictionary_rejects_duplicated_position_within_batch():
    """Duplicate physical positions in one batch are rejected."""
    layout = _layout(
        [
            (1, "a", "S", "A", "float", "SP1", "DV", "T1"),
            (1, "b", "S", "B", "float", "SP2", "DV", "T2"),
        ]
    )
    with pytest.raises(ValueError, match="Physical positions must be unique"):
        build_station_dictionary({"b1": layout})


@pytest.mark.functions
def test_dictionary_rejects_null_stable_identifier():
    """Stable identifiers cannot be missing from a dictionary row."""
    layout = _layout([(1, "a", "S", "A", "float", "SP1", "DV", "T1")])
    layout.loc[0, INDICATOR_ID] = pd.NA
    with pytest.raises(ValueError, match="indicator_id"):
        build_station_dictionary({"b1": layout})


@pytest.mark.functions
def test_dictionary_requires_core_fields():
    """A missing core field raises a KeyError naming the batch and field."""
    layout = pd.DataFrame({"position": [1], STATION_ID: ["S"]})
    with pytest.raises(KeyError, match="b1"):
        build_station_dictionary({"b1": layout})


@pytest.mark.functions
def test_duplicate_headers_resolve_positionally(
    duplicate_header_frame, two_batch_dictionary
):
    """Identical headers feed distinct indicators via physical position."""
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    first_batch = long_frame.loc[long_frame[SOURCE_BATCH] == "b1"]
    ph = first_batch.loc[first_batch[INDICATOR_ID] == "PH"]
    temp = first_batch.loc[first_batch[INDICATOR_ID] == "TEMP"]
    assert_series_equal(
        ph[VALUE].reset_index(drop=True),
        pd.Series([0.0, np.nan, 7.0], name=VALUE),
        check_dtype=False,
    )
    assert_series_equal(
        temp[VALUE].reset_index(drop=True),
        pd.Series([1.5, 2.5, np.nan], name=VALUE),
        check_dtype=False,
    )
    assert ph[SOURCE_POSITION].unique().tolist() == [1.0]
    assert temp[SOURCE_POSITION].unique().tolist() == [2.0]
    assert (ph[SOURCE_COLUMN] == "val").all()
    assert (temp[SOURCE_COLUMN] == "val").all()


@pytest.mark.functions
def test_duplicate_row_index_is_retained(duplicate_header_frame, two_batch_dictionary):
    """Repeated source index labels survive when ignore_index is False."""
    long_frame = station_pivot_longer(
        duplicate_header_frame,
        two_batch_dictionary,
        index="date",
        ignore_index=False,
    )
    assert long_frame.index.tolist().count(0) > long_frame.index.tolist().count(1)
    reset = station_pivot_longer(
        duplicate_header_frame,
        two_batch_dictionary,
        index="date",
        ignore_index=True,
    )
    assert reset.index.tolist() == list(range(len(reset)))


@pytest.mark.functions
def test_blank_missing_and_genuine_zero_are_distinct(
    duplicate_header_frame, two_batch_dictionary
):
    """Empty cells, absent indicators and real zeros get different statuses."""
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    first_ph_measurement = long_frame[MEASUREMENT_NO].min()
    ph = long_frame.loc[
        (long_frame[INDICATOR_ID] == "PH")
        & (long_frame[MEASUREMENT_NO] == first_ph_measurement)
    ].sort_values("date")
    ph_status = ph[VALUE_STATUS].tolist()
    assert ph_status == [STATUS_MEASURED, STATUS_BLANK, STATUS_MEASURED]
    zero_value = ph.loc[ph["date"] == "2026-12-01", VALUE].iloc[0]
    assert zero_value == 0.0
    note_blank = long_frame.loc[
        (long_frame[INDICATOR_ID] == "NOTE") & (long_frame["date"] == "2026-12-02"),
        VALUE_STATUS,
    ].iloc[0]
    assert note_blank == STATUS_BLANK
    ghost = long_frame.loc[long_frame[INDICATOR_ID] == "GHOST"]
    assert (ghost[VALUE_STATUS] == STATUS_MISSING).all()
    assert ghost[VALUE].isna().all()


@pytest.mark.functions
def test_keep_rows_scopes_extraction(duplicate_header_frame, two_batch_dictionary):
    """A fixed date query only materializes the matching rows."""
    long_frame = station_pivot_longer(
        duplicate_header_frame,
        two_batch_dictionary,
        index="date",
        keep_rows=lambda frame: frame["date"].to_numpy() == "2026-12-01",
    )
    assert long_frame["date"].unique().tolist() == ["2026-12-01"]
    assert len(long_frame) == len(two_batch_dictionary)
    ghost = long_frame.loc[long_frame[INDICATOR_ID] == "GHOST"]
    assert ghost[VALUE_STATUS].tolist() == [STATUS_MISSING]


@pytest.mark.functions
def test_non_contiguous_row_mask_stays_aligned():
    """A sparse boolean mask must keep identifier and value rows aligned."""
    frame = pd.DataFrame(
        [["d0", 10.0], ["d1", 20.0], ["d2", 30.0], ["d3", 40.0]],
        columns=["date", "m"],
    )
    layout = _layout([(1, "m", "S", "M", "float", "SP", "DV", "T")])
    dictionary = build_station_dictionary({"b1": layout})
    long_frame = station_pivot_longer(
        frame,
        dictionary,
        index="date",
        keep_rows=np.array([True, False, True, False]),
    )
    assert long_frame["date"].tolist() == ["d0", "d2"]
    assert long_frame[VALUE].tolist() == [10.0, 30.0]


@pytest.mark.functions
def test_empty_row_selection_keeps_full_schema():
    """A selection matching no rows still yields the complete long schema."""
    frame = pd.DataFrame([["d1", 1.0, 2.0]], columns=["date", "a", "b"])
    layout = _layout(
        [
            (1, "a", "S", "A", "float", "SP1", "DV", "T1"),
            (2, "b", "S", "B", "float", "SP2", "DV", "T2"),
        ]
    )
    dictionary = build_station_dictionary({"b1": layout})
    long_frame = station_pivot_longer(
        frame,
        dictionary,
        index="date",
        keep_rows=lambda data: data["date"].to_numpy() == "absent",
    )
    assert long_frame.empty
    assert "date" in long_frame.columns
    wide = station_pivot_wider(long_frame, dictionary, index="date")
    assert "a" in wide.columns and "b_status" in wide.columns
    assert wide.empty


@pytest.mark.functions
def test_batch_column_routes_layouts_to_matching_rows():
    """Each batch layout is applied only to its own rows."""
    frame = pd.DataFrame(
        [
            ["b1", "d1", 1.0],
            ["b2", "d1", 2.0],
        ],
        columns=["batch", "date", "reading"],
    )
    first = _layout([(2, "reading", "S", "R", "float", "SP1", "DV", "T1")])
    second = _layout([(2, "reading", "S", "R", "float", "SP2", "DV", "T2")])
    dictionary = build_station_dictionary({"b1": first, "b2": second})
    long_frame = station_pivot_longer(
        frame, dictionary, index="date", batch_column="batch"
    )
    by_batch = long_frame.set_index(SOURCE_BATCH)[VALUE].to_dict()
    assert by_batch == {"b1": 1.0, "b2": 2.0}


@pytest.mark.functions
def test_reordered_fields_map_by_position():
    """Rearranged source columns still map through the physical position."""
    frame = pd.DataFrame(
        [["d1", 9.0, 1.0]], columns=["date", "second_slot", "first_slot"]
    )
    layout = _layout(
        [
            (2, "first_slot", "S", "FIRST", "float", "SP1", "DV", "T1"),
            (1, "second_slot", "S", "SECOND", "float", "SP2", "DV", "T2"),
        ]
    )
    dictionary = build_station_dictionary({"b1": layout})
    long_frame = station_pivot_longer(frame, dictionary, index="date")
    values = dict(zip(long_frame[INDICATOR_ID], long_frame[VALUE], strict=False))
    assert values == {"FIRST": 1.0, "SECOND": 9.0}


@pytest.mark.functions
def test_evidence_records_origin_measurement_approval_and_type(
    duplicate_header_frame, two_batch_dictionary
):
    """Every value unit exposes its full provenance."""
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    evidence = station_evidence(long_frame)
    for column in (
        SOURCE_BATCH,
        SOURCE_POSITION,
        SOURCE_COLUMN,
        SOURCE_DTYPE,
        FIELD_TYPE,
        MEASUREMENT_NO,
        APPROVAL_TAG,
        APPROVAL_ORDER,
        VALUE_STATUS,
    ):
        assert column in evidence.columns
    ph = evidence.loc[
        (evidence[SOURCE_BATCH] == "b1")
        & (evidence[SOURCE_COLUMN] == "val")
        & (evidence[SOURCE_POSITION] == 1.0)
    ]
    assert ph[FIELD_TYPE].iloc[0] == "float"
    assert ph[APPROVAL_TAG].iloc[0] == "TG1"
    assert ph[SOURCE_DTYPE].iloc[0] == "float64"


@pytest.mark.functions
def test_newer_approval_replaces_same_measurement():
    """A newer approval for the same specimen/measurement supersedes the old."""
    frame = pd.DataFrame([["d1", 10.0], ["d2", 20.0]], columns=["date", "ph"])
    first = _layout(
        [(1, "ph", "S", "PH", "float", "SP1", "DV", "TAG")],
        **{APPROVAL_ORDER: [1]},
    )
    second = _layout(
        [(1, "ph", "S", "PH", "float", "SP1", "DV", "TAG")],
        **{APPROVAL_ORDER: [2], "approval_tag": ["v2"]},
    )
    dictionary = build_station_dictionary(
        {"b1": first, "b2": second}, approval_tag="approval_tag"
    )
    assert dictionary[MEASUREMENT_NO].nunique() == 1
    long_frame = station_pivot_longer(frame, dictionary, index="date")
    statuses = long_frame.groupby(SOURCE_BATCH)[VALUE_STATUS].first()
    assert statuses["b1"] == STATUS_SUPERSEDED
    assert statuses["b2"] == STATUS_MEASURED
    wide = station_pivot_wider(long_frame, dictionary, index="date")
    assert wide["ph"].tolist() == [10.0, 20.0]
    assert wide["ph_status"].tolist() == [STATUS_MEASURED, STATUS_MEASURED]


@pytest.mark.functions
def test_equal_rank_conflicting_values_become_pending_and_stop_wider():
    """Mutually exclusive equal-rank truths are pending and block widening."""
    frame = pd.DataFrame([["d1", 1.0, 2.0]], columns=["date", "a", "a"])
    first = _layout(
        [(1, "a", "S", "C", "float", "X", "Y", "Q")],
        **{APPROVAL_ORDER: [5]},
    )
    second = _layout(
        [(2, "a", "S", "C", "float", "X", "Y", "Q")],
        **{APPROVAL_ORDER: [5]},
    )
    dictionary = build_station_dictionary({"b1": first, "b2": second})
    long_frame = station_pivot_longer(frame, dictionary, index="date")
    assert (long_frame[VALUE_STATUS] == STATUS_PENDING).all()
    with pytest.raises(ValueError, match="cannot assign a unique cell"):
        station_pivot_wider(long_frame, dictionary, index="date")


@pytest.mark.functions
def test_other_measurement_and_indicator_keep_own_values():
    """A conflict in one cell does not touch another measurement/indicator."""
    frame = pd.DataFrame([["d1", 1.0, 2.0, 42.0]], columns=["date", "a", "a", "b"])
    first = _layout(
        [
            (1, "a", "S", "C", "float", "X", "Y", "Q"),
            (3, "b", "S", "SAFE", "float", "Z", "Y", "Q2"),
        ],
        **{APPROVAL_ORDER: [5, 1]},
    )
    second = _layout(
        [(2, "a", "S", "C", "float", "X", "Y", "Q")],
        **{APPROVAL_ORDER: [5]},
    )
    dictionary = build_station_dictionary({"b1": first, "b2": second})
    long_frame = station_pivot_longer(frame, dictionary, index="date")
    safe = long_frame.loc[long_frame[INDICATOR_ID] == "SAFE"]
    assert safe[VALUE_STATUS].iloc[0] == STATUS_MEASURED
    assert safe[VALUE].iloc[0] == 42.0


@pytest.mark.functions
def test_identical_display_names_are_not_merged_in_wide_output():
    """Two stable indicators sharing a header produce separate wide columns."""
    frame = pd.DataFrame([["d1", 1.0, 2.0]], columns=["date", "same", "same"])
    layout = _layout(
        [
            (1, "same", "S", "IND_A", "float", "SP1", "DV", "T1"),
            (2, "same", "S", "IND_B", "float", "SP2", "DV", "T2"),
        ]
    )
    dictionary = build_station_dictionary({"b1": layout})
    long_frame = station_pivot_longer(frame, dictionary, index="date")
    wide = station_pivot_wider(long_frame, dictionary, index="date")
    value_columns = [
        column for column in wide.columns if not column.endswith("_status")
    ]
    assert len(set(value_columns)) == len(value_columns)
    assert len(value_columns) == 3  # date plus two distinct value columns


@pytest.mark.functions
def test_roundtrip_preserves_values_and_supplies_missing_columns(
    duplicate_header_frame, two_batch_dictionary
):
    """Widening reconstructs measured values and explicit missing markers."""
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    wide = station_pivot_wider(long_frame, two_batch_dictionary, index="date")
    assert "ghost" in wide.columns
    assert "ghost_status" in wide.columns
    assert (wide["ghost_status"] == STATUS_MISSING).all()
    assert wide["ghost"].isna().all()
    # The genuine zero survives the round trip.
    first_date = wide.loc[wide["date"] == "2026-12-01"]
    assert first_date.filter(like="status").iloc[0].str.contains(STATUS_MEASURED).any()


@pytest.mark.functions
def test_status_suffix_none_returns_values_only(
    duplicate_header_frame, two_batch_dictionary
):
    """Disabling status columns yields a value-only wide frame."""
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    wide = station_pivot_wider(
        long_frame, two_batch_dictionary, index="date", status_suffix=None
    )
    assert not any(column.endswith("_status") for column in wide.columns)


@pytest.mark.functions
def test_invalid_physical_position_raises(two_batch_dictionary):
    """A position beyond the source frame's width fails loudly."""
    frame = pd.DataFrame([["d1", 1.0]], columns=["date", "only"])
    with pytest.raises(ValueError, match="physical column position outside"):
        station_pivot_longer(frame, two_batch_dictionary, index="date")


@pytest.mark.functions
def test_keep_rows_must_align_to_frame(two_batch_dictionary):
    """A misaligned row mask is rejected instead of broadcasting silently."""
    frame = pd.DataFrame({"date": ["d1", "d2"], "a": [1.0, 2.0]})
    with pytest.raises(ValueError, match="one-dimensional boolean mask"):
        station_pivot_longer(
            frame,
            two_batch_dictionary,
            index="date",
            keep_rows=np.array([True]),
        )


@pytest.mark.functions
def test_input_frame_is_not_mutated(duplicate_header_frame, two_batch_dictionary):
    """Neither pivot mutates the caller's wide frame."""
    snapshot = duplicate_header_frame.copy(deep=True)
    long_frame = station_pivot_longer(
        duplicate_header_frame, two_batch_dictionary, index="date"
    )
    station_pivot_wider(long_frame, two_batch_dictionary, index="date")
    assert_frame_equal(duplicate_header_frame, snapshot)


@pytest.mark.functions
def test_fixed_range_extraction_memory_bound():
    """Tenfold unrelated rows/columns add at most 32 MiB of peak growth.

    Both scenarios extract the same fixed date range and the same physical
    columns, so the inflated frame's extra data must never be materialized.
    """
    rng = np.random.default_rng(7)
    n_fixed, n_rows = 40, 2_000
    fixed_names = [f"m{index}" for index in range(n_fixed)]

    inflated_rows, inflated_cols = n_rows * 10, n_fixed * 10
    inflated = pd.DataFrame(
        rng.standard_normal((inflated_rows, inflated_cols)),
        columns=fixed_names
        + [f"extra_{index}" for index in range(inflated_cols - n_fixed)],
    )
    inflated.insert(0, "date", np.repeat(np.arange(100), n_rows // 10))
    # The base frame holds the same fixed-range data as the first block of the
    # inflated frame, so both extractions must produce identical long rows.
    base = inflated.loc[: n_rows - 1, ["date", *fixed_names]].reset_index(drop=True)

    layout = _layout(
        [
            (
                index + 1,
                fixed_names[index],
                "S",
                f"IND{index}",
                "float",
                f"SP{index}",
                "DV",
                f"TG{index}",
            )
            for index in range(n_fixed)
        ]
    )
    dictionary = build_station_dictionary({"b1": layout})
    selector = lambda frame: frame["date"].to_numpy() < 10  # noqa: E731

    def peak_for(frame):
        tracemalloc.start()
        result = station_pivot_longer(
            frame, dictionary, index="date", keep_rows=selector
        )
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return result, peak

    base_result, base_peak = peak_for(base)
    inflated_result, inflated_peak = peak_for(inflated)
    assert len(base_result) == len(inflated_result)
    assert_frame_equal(
        base_result.drop(columns=[SOURCE_BATCH]).reset_index(drop=True),
        inflated_result.drop(columns=[SOURCE_BATCH]).reset_index(drop=True),
    )
    assert inflated_peak - base_peak <= 32 * 2**20
