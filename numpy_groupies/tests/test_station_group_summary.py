import json
from pathlib import Path

import numpy as np

import numpy_groupies as npg
from numpy_groupies.station_group_summary import (
    Correction,
    GroupPresence,
    JsonStationArchive,
    StationSummary,
    StationSummaryBatch,
    build_product_states,
    merge_station_summaries,
)
from numpy_groupies.station_summary import StationSummary as CompatibilitySummary


def test_story_sequence_keeps_narrow_zeros_and_empty_status_separate() -> None:
    group_idx = np.array([0, 0, 0, 0, 0, 1], dtype=np.int64)
    values = np.array([0, -128, -128, 2, 2, -1], dtype=np.int64)
    summary = StationSummary.from_standard_columns(group_idx, values, size=3)

    report = summary.render_report(fill_value=-1, size=3)
    np.testing.assert_array_equal(report.tables["int8"], np.array([0, -1, -1], dtype=np.int8))
    np.testing.assert_array_equal(report.tables["int16"], np.array([0, -1, -1], dtype=np.int16))
    assert report.presence["int8"][2] is GroupPresence.EMPTY
    assert report.presence["int16"][2] is GroupPresence.EMPTY

    zero_correction = Correction.revoke(
        correction_id="approved-zero",
        occurrence_id="occ-zero",
        old_group=0,
        old_value=0,
    )
    first = summary.apply_correction(zero_correction)
    assert first.applied is True
    report = summary.render_report(fill_value=-1, size=3)
    np.testing.assert_array_equal(report.tables["int8"], np.array([0, -1, -1], dtype=np.int8))
    np.testing.assert_array_equal(report.tables["int16"], np.array([0, -1, -1], dtype=np.int16))

    one_more = Correction.revoke(
        correction_id="approved-minus-128-b",
        occurrence_id="occ-minus-128-b",
        old_group=0,
        old_value=-128,
    )
    assert summary.apply_correction(one_more).applied is True
    report = summary.render_report(fill_value=-1, size=3)

    np.testing.assert_array_equal(report.tables["int8"], np.array([0, -1, -1], dtype=np.int8))
    np.testing.assert_array_equal(report.tables["int16"], np.array([-512, -1, -1], dtype=np.int16))
    assert report.tables["int8"][1] == -1
    assert report.tables["int8"][2] == -1
    assert report.tables["int16"][1] == -1
    assert report.tables["int16"][2] == -1
    assert report.presence["int8"][0] is GroupPresence.PRESENT
    assert report.presence["int8"][1] is GroupPresence.PRESENT
    assert report.presence["int8"][2] is GroupPresence.EMPTY
    assert report.counts["int8"][0] == 3
    assert report.counts["int16"][0] == 3

    duplicate = summary.apply_correction(one_more)
    assert duplicate.applied is False
    assert duplicate.reason == "duplicate correction"
    assert len(summary.corrections) == 2
    assert summary.render_report(fill_value=-1, size=3).tables["int16"][0] == -512


def test_revocations_match_numpy_groupies_narrow_products() -> None:
    rng = np.random.default_rng(20261209)
    count = 260
    group_count = 7
    group_idx = rng.integers(0, group_count, count, dtype=np.int64)
    values = rng.integers(-24, 25, count, dtype=np.int64)
    values[0] = 0
    values[1] = -128
    values[2] = -128
    values[3] = 2
    values[4] = 2

    summary = StationSummary.from_standard_columns(group_idx, values, size=group_count)
    revoked = rng.choice(count, size=55, replace=False)
    corrections = [
        Correction.revoke(
            correction_id=f"revoke-{index}",
            occurrence_id=f"occ-{index}",
            old_group=int(group_idx[index]),
            old_value=int(values[index]),
        )
        for index in revoked
    ]
    rng.shuffle(corrections)
    results = summary.apply_corrections(corrections)
    assert all(result.applied for result in results)

    retained = np.ones(count, dtype=bool)
    retained[revoked] = False
    for table_name, bits, dtype in [("int8", 8, np.int8), ("int16", 16, np.int16)]:
        expected = npg.aggregate(
            group_idx[retained],
            values[retained].astype(dtype),
            func="prod",
            size=group_count,
            fill_value=-1,
            dtype=dtype,
        )
        actual = summary.render_report(fill_value=-1, size=group_count).tables[table_name]
        np.testing.assert_array_equal(actual, expected)
        assert actual.dtype == dtype


def test_replace_and_cross_group_move_update_both_tables_once() -> None:
    group_idx = np.array([0, 0, 0, 1, 1, 2, 2, 3], dtype=np.int64)
    values = np.array([2, 3, -4, 0, 5, -1, 7, 2], dtype=np.int64)
    summary = StationSummary.from_standard_columns(group_idx, values, size=4)

    corrections = [
        Correction.replace(
            correction_id="replace-occ-0",
            occurrence_id="occ-0",
            group=0,
            old_value=2,
            new_value=10,
        ),
        Correction.move(
            correction_id="move-occ-2",
            occurrence_id="occ-2",
            old_group=0,
            new_group=2,
            old_value=-4,
        ),
        Correction.revoke(
            correction_id="revoke-occ-3",
            occurrence_id="occ-3",
            old_group=1,
            old_value=0,
        ),
    ]
    results = summary.apply_corrections(corrections)
    assert all(result.applied for result in results)
    move_result = results[1]
    assert move_result.affected_groups == (0, 2)

    current_groups = np.array([0, 0, 1, 2, 2, 2, 3], dtype=np.int64)
    current_values = np.array([10, 3, 5, -1, 7, -4, 2], dtype=np.int64)
    for table_name, dtype in [("int8", np.int8), ("int16", np.int16)]:
        expected = npg.aggregate(
            current_groups,
            current_values.astype(dtype),
            func="prod",
            size=4,
            fill_value=-1,
            dtype=dtype,
        )
        actual = summary.render_report(fill_value=-1, size=4).tables[table_name]
        np.testing.assert_array_equal(actual, expected)

    report = summary.render_report(fill_value=-1, size=4)
    assert report.counts["int16"][0] == 2
    assert report.counts["int16"][2] == 3
    assert report.presence["int16"][0] is GroupPresence.PRESENT
    assert summary.apply_correction(corrections[1]).applied is False
    assert len(summary.corrections) == 3


def test_volume_merge_is_order_independent_and_batch_dedupes_volumes() -> None:
    rng = np.random.default_rng(4242)
    count = 180
    group_idx = rng.integers(0, 12, count, dtype=np.int64)
    values = rng.integers(-50, 51, count, dtype=np.int64)
    order = rng.permutation(count)
    slices = np.array_split(order, 4)

    volumes = []
    for volume_id, indices in enumerate(slices):
        volume = StationSummary.from_standard_columns(
            group_idx[indices],
            values[indices],
            size=12,
        )
        volume.volume_id = f"volume-{volume_id}"
        volumes.append(volume)

    merged_ordered = merge_station_summaries(volumes)
    shuffled = merge_station_summaries([volumes[i] for i in rng.permutation(4)])
    expected = StationSummary.from_standard_columns(group_idx, values, size=12)

    for table_name in ("int8", "int16"):
        ordered = merged_ordered.render_report(fill_value=-1, size=12).tables[table_name]
        shuffled_report = shuffled.render_report(fill_value=-1, size=12).tables[table_name]
        full = expected.render_report(fill_value=-1, size=12).tables[table_name]
        np.testing.assert_array_equal(ordered, full)
        np.testing.assert_array_equal(shuffled_report, full)

    batch = StationSummaryBatch()
    assert batch.add_volume(volumes[0]) is True
    assert batch.add_volume(volumes[0]) is False
    assert batch.merged.tables["int8"].groups[0].count == volumes[0].tables["int8"].groups[0].count


def test_json_roundtrip_preserves_summary_and_corrections(tmp_path: Path) -> None:
    summary = StationSummary.from_standard_columns(
        np.array([0, 0, 1]),
        np.array([-128, 2, -1], dtype=np.int64),
        size=3,
    )
    summary.apply_correction(
        Correction.move(
            correction_id="move-1",
            occurrence_id="occ-1",
            old_group=0,
            new_group=2,
            old_value=-128,
        )
    )
    path = tmp_path / "summary.json"
    summary.write_json(path)
    restored = StationSummary.read_json(path)
    assert restored.digest() == summary.digest()
    assert restored.corrections["correction:move-1"].occurrence_id == "occ-1"
    assert json.loads(path.read_text(encoding="utf-8"))["format"].startswith("numpy-groupies.")


def test_versioned_archive_rereads_versions_and_reads_only_three_groups(
    tmp_path: Path,
) -> None:
    group_count = 128
    rows_per_group = 5
    group_idx = np.repeat(np.arange(group_count), rows_per_group).astype(np.int64)
    rng = np.random.default_rng(77)
    values = rng.integers(-30000, 30001, group_idx.size, dtype=np.int64)
    summary = StationSummary.from_standard_columns(group_idx, values, size=group_count)

    archive = JsonStationArchive(tmp_path / "station-archive")
    archive.publish_snapshot("v1", summary)
    reread = archive.read_version("v1")
    for table_name in ("int8", "int16"):
        np.testing.assert_array_equal(
            reread.render_report(fill_value=-1, size=group_count).tables[table_name],
            summary.render_report(fill_value=-1, size=group_count).tables[table_name],
        )

    total_group_bytes = archive.total_group_bytes("v1")
    archive.reset_read_counter()
    partial = archive.read_version("v1", groups=[0, 1, 2])
    partial_bytes = archive.bytes_read
    assert set(partial.tables["int8"].groups) == {0, 1, 2}
    assert partial_bytes < total_group_bytes // 10

    correction = Correction.move(
        correction_id="cross-group-1",
        occurrence_id="occ-move",
        old_group=0,
        new_group=1,
        old_value=int(values[group_idx == 0][0]),
    )
    commit = archive.commit_correction("v1", correction, "v2")
    assert commit["applied"] is True
    assert commit["read_bytes"] < total_group_bytes // 10

    v1 = archive.read_version("v1")
    v2 = archive.read_version("v2")
    v1_report = v1.render_report(fill_value=-1, size=group_count)
    v2_report = v2.render_report(fill_value=-1, size=group_count)
    assert v1_report.counts["int16"][0] == 5
    assert v1_report.counts["int16"][1] == 5
    assert v2_report.counts["int16"][0] == 4
    assert v2_report.counts["int16"][1] == 6
    assert v1.tables["int16"].groups[0].count == 5
    assert v2.tables["int16"].groups[0].count == 4

    repeated = archive.commit_correction("v1", correction, "v3")
    assert repeated["applied"] is False
    reopened = JsonStationArchive(tmp_path / "station-archive")
    repeated_after_reopen = reopened.commit_correction("v1", correction, "v4")
    assert repeated_after_reopen["applied"] is False
    assert archive.read_current().metadata["version_id"] == "v2"


def test_three_group_partial_read_is_under_ten_percent_at_32_groups(
    tmp_path: Path,
) -> None:
    group_count = 32
    group_idx = np.repeat(np.arange(group_count), 5).astype(np.int64)
    rng = np.random.default_rng(88)
    values = rng.integers(-30000, 30001, group_idx.size, dtype=np.int64)
    summary = StationSummary.from_standard_columns(group_idx, values, size=group_count)
    archive = JsonStationArchive(tmp_path / "archive")
    archive.publish_snapshot("v1", summary)

    total_bytes = archive.total_group_bytes("v1")
    archive.reset_read_counter()
    archive.read_groups("v1", [0, 1, 2])
    assert archive.bytes_read < total_bytes // 10

    first_values = {group: int(values[group_idx == group][0]) for group in range(3)}
    batch = [
        Correction.replace(
            correction_id="batch-replace-0",
            occurrence_id="batch-occ-0",
            group=0,
            old_value=first_values[0],
            new_value=first_values[0] + 1,
        ),
        Correction.revoke(
            correction_id="batch-revoke-1",
            occurrence_id="batch-occ-1",
            old_group=1,
            old_value=first_values[1],
        ),
        Correction.replace(
            correction_id="batch-replace-2",
            occurrence_id="batch-occ-2",
            group=2,
            old_value=first_values[2],
            new_value=first_values[2] - 1,
        ),
    ]
    committed = archive.commit_corrections("v1", batch, "v2-batch")
    assert committed["applied"] is True
    assert committed["affected_groups"] == (0, 1, 2)
    assert committed["read_bytes"] < total_bytes // 10

    batch_report = archive.read_version("v2-batch").render_report(fill_value=-1, size=group_count)
    assert batch_report.counts["int16"][0] == 5
    assert batch_report.counts["int16"][1] == 4
    assert batch_report.counts["int16"][2] == 5
    assert archive.commit_corrections("v1", batch, "v3-batch")["applied"] is False


def test_five_million_items_across_32_groups_has_group_sized_summary() -> None:
    item_count = 5_000_000
    group_count = 32
    group_idx = np.arange(item_count, dtype=np.int64) % group_count
    values = (np.arange(item_count, dtype=np.int64) % 65537) - 32768
    summary = StationSummary.from_standard_columns(group_idx, values, size=group_count)

    assert summary.serialized_size() < 100_000
    for table in summary.tables.values():
        assert len(table.groups) == group_count
        assert all(state.count == item_count // group_count for state in table.groups.values())


def test_npg_default_signed64_product_matches_state() -> None:
    rng = np.random.default_rng(31337)
    group_idx = rng.integers(0, 6, 220, dtype=np.int64)
    values = rng.integers(-128, 128, 220, dtype=np.int64).astype(np.int8)
    summary = StationSummary.from_npg_product_columns(group_idx, values, size=6)
    expected = npg.aggregate(group_idx, values, func="prod", size=6, fill_value=1)
    actual = summary.render_report(fill_value=1, size=6).tables["prod"]
    assert actual.dtype == np.int64
    np.testing.assert_array_equal(actual, expected)


def test_public_import_paths_are_available() -> None:
    assert npg.StationSummary is StationSummary
    assert CompatibilitySummary is StationSummary
    assert npg.JsonStationArchive is JsonStationArchive
    assert build_product_states is not None
    assert merge_station_summaries is not None
