import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
import xarray as xr

import pyet
from pyet.station_oudin import (
    LatitudeBatch,
    LatitudeInterval,
    ProductLedger,
    ProductionResult,
    latitude_registry_from_dataframe,
    produce_station_oudin,
)
from pyet.radiation import oudin


def _three_day_temperature(missing_token=np.nan):
    return pd.DataFrame(
        {
            "time": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
            "station_id": ["T1"] * 3,
            "temperature": [0.0, missing_token, -8.0],
            "source_measurement_id": ["SRC-0", "SRC-MISSING", "SRC-COLD"],
        }
    )


def _three_day_latitude():
    return pd.DataFrame(
        {
            "station_id": ["T1"],
            "latitude": [0.8],
            "valid_from": ["2024-01-01"],
            "valid_to": ["2024-12-31"],
            "signed_by": ["latitude-signer"],
        }
    )


def _three_day_stations():
    return pd.DataFrame(
        {"station_id": ["T1"], "timezone": ["UTC"], "day_boundary": ["00:00"]}
    )


def test_oudin_preserves_missing_temperature_as_missing():
    temperatures = pd.Series(
        [0.0, np.nan, -8.0],
        index=pd.date_range("2024-01-01", periods=3, freq="D"),
        name="tmean",
    )

    result = oudin(temperatures, 0.8)

    assert result.iloc[0] == pytest.approx(0.20471617061097308, rel=1e-12)
    assert pd.isna(result.iloc[1])
    assert result.iloc[2] == 0.0
    assert result.name == "Oudin"


def test_oudin_xarray_preserves_missing_temperature():
    temperatures = xr.DataArray(
        [0.0, np.nan, -8.0],
        dims="time",
        coords={"time": pd.date_range("2024-01-01", periods=3, freq="D")},
    )

    result = oudin(temperatures, 0.8)

    assert result.values[0] == pytest.approx(0.20471617061097308, rel=1e-12)
    assert np.isnan(result.values[1])
    assert result.values[2] == 0.0


def test_three_day_product_keeps_valid_zero_and_missing_separate():
    result = produce_station_oudin(
        _three_day_temperature("缺测"),
        _three_day_latitude(),
        _three_day_stations(),
    )
    frame = result.frame.set_index("observation_day")

    first = frame.loc["2024-01-01"]
    missing = frame.loc["2024-01-02"]
    cold = frame.loc["2024-01-03"]

    assert first["et_oudin_mm_day"] == pytest.approx(0.20471617061097308, rel=1e-12)
    assert first["et_status"] == "calculated"
    assert not bool(first["is_valid_zero"])

    assert missing["temperature_c"] != missing["temperature_c"]
    assert pd.isna(missing["et_oudin_mm_day"])
    assert missing["et_status"] == "missing_temperature"
    assert missing["zero_basis"] == "missing_temperature_not_a_zero"
    assert bool(missing["is_missing_report"]) is True
    assert bool(missing["is_valid_zero"]) is False
    assert missing["source_measurement_id"] == "SRC-MISSING"

    assert cold["temperature_c"] == -8.0
    assert cold["et_oudin_mm_day"] == 0.0
    assert cold["et_status"] == "zero_oudin_low_temperature"
    assert cold["zero_basis"] == "valid_zero:oudin_low_temperature_rule"
    assert bool(cold["is_valid_zero"]) is True
    assert bool(cold["is_missing_report"]) is False


def test_station_ids_align_across_reversed_table_order():
    temperature = pd.DataFrame(
        [
            {
                "time": "2024-01-02T00:30:00+00:00",
                "station_id": "N",
                "temperature_c": 0.0,
                "source_measurement_id": "TEMP-N-1",
            },
            {
                "time": "2024-01-02T00:30:00+00:00",
                "station_id": "S",
                "temperature_c": -8.0,
                "source_measurement_id": "TEMP-S-1",
            },
        ]
    )
    latitude = pd.DataFrame(
        [
            {
                "station_id": "S",
                "latitude_rad": 0.8,
                "valid_from": "2024-01-01",
                "valid_to": "2024-01-03",
                "signed_by": "coordinate-S",
            },
            {
                "station_id": "N",
                "latitude_rad": 0.9,
                "valid_from": "2024-01-01",
                "valid_to": "2024-01-03",
                "signed_by": "coordinate-N",
            },
        ]
    )
    stations = pd.DataFrame(
        [
            {"station_id": "N", "timezone": "Asia/Shanghai", "day_boundary": "08:00"},
            {
                "station_id": "S",
                "timezone": "America/New_York",
                "day_boundary": "00:00",
            },
        ]
    )

    result = produce_station_oudin(temperature, latitude, stations)
    frame = result.frame.set_index("station_id")

    north = frame.loc["N"]
    south = frame.loc["S"]

    assert north["observation_day"] == "2024-01-02"
    assert north["latitude_rad"] == 0.9
    assert north["latitude_signature"] == "coordinate-N"
    assert north["source_measurement_id"] == "TEMP-N-1"
    assert north["et_oudin_mm_day"] == pytest.approx(
        pyet.oudin(
            pd.Series([0.0], index=[pd.Timestamp("2024-01-02")]),
            0.9,
        ).iloc[0]
    )

    assert south["observation_day"] == "2024-01-01"
    assert south["latitude_rad"] == 0.8
    assert south["latitude_signature"] == "coordinate-S"
    assert south["source_measurement_id"] == "TEMP-S-1"
    assert south["et_oudin_mm_day"] == 0.0
    assert south["et_status"] == "zero_oudin_low_temperature"


def _batch_scenario():
    days = pd.date_range("2024-01-01", periods=3, freq="D")
    temperature_values = [0.0, np.nan, -8.0]
    rows = []
    for index, day in enumerate(days):
        for station_id in ("N", "S"):
            value = (
                temperature_values[index]
                if station_id == "N"
                else [0.2, np.nan, -7.0][index]
            )
            rows.append(
                {
                    "time": day.strftime("%Y-%m-%d"),
                    "station_id": station_id,
                    "temperature_c": value,
                    "source_measurement_id": f"{station_id}-SRC-{index + 1}",
                }
            )
    temperature = pd.DataFrame(rows)
    original_latitude = pd.DataFrame(
        [
            {
                "station_id": "N",
                "latitude_rad": 0.9,
                "valid_from": "2024-01-01",
                "valid_to": "2024-01-03",
                "signed_by": "original-N",
            },
            {
                "station_id": "S",
                "latitude_rad": 0.8,
                "valid_from": "2024-01-01",
                "valid_to": "2024-01-03",
                "signed_by": "original-S",
            },
        ]
    )
    stations = pd.DataFrame(
        [
            {"station_id": "N", "timezone": "UTC", "day_boundary": "00:00"},
            {"station_id": "S", "timezone": "UTC", "day_boundary": "00:00"},
        ]
    )
    registry = latitude_registry_from_dataframe(original_latitude)
    batch = LatitudeBatch(
        "BATCH-LAT-62382",
        [
            LatitudeInterval(
                "N",
                0.91,
                date(2024, 1, 1),
                date(2024, 1, 3),
                batch_id="BATCH-LAT-62382",
                signed_by="joint-resignation",
                revision=1,
            ),
            LatitudeInterval(
                "S",
                0.81,
                date(2024, 1, 1),
                date(2024, 1, 3),
                batch_id="BATCH-LAT-62382",
                signed_by="joint-resignation",
                revision=1,
            ),
        ],
    )
    registry.add_batch(batch)
    return temperature, original_latitude, stations, registry, batch


def test_incomplete_latitude_batch_keeps_original_version_and_receipt():
    temperature, _, stations, registry, batch = _batch_scenario()
    ledger = ProductLedger()

    original = produce_station_oudin(temperature, registry, stations)
    original_version = ledger.record(original)

    latitude_nunique = (
        original.frame.groupby("station_id")["latitude_rad"].nunique().to_dict()
    )
    assert set(latitude_nunique.values()) == {1}
    assert original.frame.loc[
        original.frame.station_id == "N", "latitude_rad"
    ].unique().tolist() == [0.9]
    assert original.frame.loc[
        original.frame.station_id == "S", "latitude_rad"
    ].unique().tolist() == [0.8]
    assert original.receipt.applied_latitude_batches == []
    pending = original.receipt.pending_latitude_batches[0]
    assert pending["batch_id"] == "BATCH-LAT-62382"
    assert pending["state"] == "partial_confirmation"
    assert pending["required_station_days"] == 6
    assert pending["confirmed_station_days"] == 0
    assert pending["new_official_batch"] is False
    json.dumps(original.receipt.to_dict(), ensure_ascii=False)

    registry.confirm("BATCH-LAT-62382", "N", date(2024, 1, 1))
    partial = produce_station_oudin(temperature, registry, stations)
    assert partial.frame.loc[
        partial.frame.station_id == "N", "latitude_rad"
    ].unique().tolist() == [0.9]
    assert partial.frame.loc[
        partial.frame.station_id == "S", "latitude_rad"
    ].unique().tolist() == [0.8]
    partial_state = partial.receipt.pending_latitude_batches[0]
    assert partial_state["confirmed_station_days"] == 1
    assert len(partial_state["missing_station_days"]) == 5
    assert partial.receipt.applied_latitude_batches == []

    reopened = ledger.reopen(original_version)
    pd.testing.assert_frame_equal(
        reopened.frame.sort_values(["station_id", "observation_day"]).reset_index(
            drop=True
        ),
        original.frame.sort_values(["station_id", "observation_day"]).reset_index(
            drop=True
        ),
        check_dtype=False,
    )


def test_complete_joint_batch_is_applied_and_original_policy_reopens_base():
    temperature, _, stations, registry, _ = _batch_scenario()
    days = pd.date_range("2024-01-01", periods=3, freq="D").date

    for station_id in ("N", "S"):
        for day in days:
            registry.confirm("BATCH-LAT-62382", station_id, day)

    committed = produce_station_oudin(temperature, registry, stations)
    assert committed.frame.loc[
        committed.frame.station_id == "N", "latitude_rad"
    ].unique().tolist() == [0.91]
    assert committed.frame.loc[
        committed.frame.station_id == "S", "latitude_rad"
    ].unique().tolist() == [0.81]
    assert len(committed.receipt.applied_latitude_batches) == 1
    assert (
        committed.receipt.applied_latitude_batches[0]["batch_id"] == "BATCH-LAT-62382"
    )
    assert committed.receipt.applied_latitude_batches[0]["state"] == "committed"
    assert committed.receipt.pending_latitude_batches == []

    original_policy = produce_station_oudin(
        temperature, registry, stations, latitude_policy="original"
    )
    assert original_policy.frame.loc[
        original_policy.frame.station_id == "N", "latitude_rad"
    ].unique().tolist() == [0.9]
    assert original_policy.frame.loc[
        original_policy.frame.station_id == "S", "latitude_rad"
    ].unique().tolist() == [0.8]
    assert (
        original_policy.frame["latitude_source_status"]
        .eq("reopened_original_latitude")
        .all()
    )


def test_chunk_boundaries_and_station_order_preserve_values_and_sources():
    temperature, latitude, stations, _, _ = _batch_scenario()
    base_result = produce_station_oudin(temperature, latitude, stations)

    first_chunk = temperature.iloc[:3].copy()
    second_chunk = temperature.iloc[3:].copy()
    chunked = produce_station_oudin([first_chunk, second_chunk], latitude, stations)
    reversed_chunks = produce_station_oudin(
        [second_chunk.iloc[::-1], first_chunk.iloc[::-1]], latitude, stations
    )

    comparison_columns = [
        "station_id",
        "observation_day",
        "source_measurement_id",
        "source_measurement_ids",
        "temperature_c",
        "latitude_rad",
        "et_oudin_mm_day",
        "et_status",
        "latitude_batch_id",
    ]
    sort_columns = ["station_id", "observation_day", "source_measurement_id"]

    for candidate in (chunked.frame, reversed_chunks.frame):
        ordered = (
            candidate[comparison_columns]
            .sort_values(sort_columns)
            .reset_index(drop=True)
        )
        expected = (
            base_result.frame[comparison_columns]
            .sort_values(sort_columns)
            .reset_index(drop=True)
        )
        pd.testing.assert_frame_equal(ordered, expected, check_dtype=False, atol=1e-12)

    indexed = chunked.frame.set_index(["station_id", "observation_day"])
    assert indexed.loc[("N", "2024-01-02"), "source_measurement_id"] == "N-SRC-2"
    assert indexed.loc[("S", "2024-01-03"), "source_measurement_id"] == "S-SRC-3"
    assert chunked.receipt.chunk_count == 2
    assert reversed_chunks.receipt.chunk_count == 2


def test_csv_chunks_and_release_roundtrip(tmp_path):
    temperature, latitude, stations, _, _ = _batch_scenario()
    temperature_path = tmp_path / "temperature.csv"
    latitude_path = tmp_path / "latitude.csv"
    stations_path = tmp_path / "stations.csv"
    temperature.to_csv(temperature_path, index=False)
    latitude.to_csv(latitude_path, index=False)
    stations.to_csv(stations_path, index=False)

    result = produce_station_oudin(
        str(temperature_path),
        pd.read_csv(latitude_path),
        pd.read_csv(stations_path),
        chunksize=2,
    )
    release_directory = result.write_release(tmp_path / "release")
    reloaded = ProductionResult.read_release(release_directory)

    def normalize_text_columns(frame):
        normalized = frame.copy()
        for column in normalized.columns:
            if pd.api.types.is_object_dtype(normalized[column]):
                normalized[column] = normalized[column].fillna("")
        return normalized

    assert result.receipt.chunk_count >= 3
    pd.testing.assert_frame_equal(
        normalize_text_columns(
            result.frame.sort_values(["station_id", "observation_day"]).reset_index(
                drop=True
            )
        ),
        normalize_text_columns(
            reloaded.frame.sort_values(["station_id", "observation_day"]).reset_index(
                drop=True
            )
        ),
        check_dtype=False,
        atol=1e-12,
    )
    assert reloaded.receipt.receipt_id == result.receipt.receipt_id


def test_multiple_storage_files_and_reversed_path_list_match_table(tmp_path):
    temperature, latitude, stations, _, _ = _batch_scenario()
    storage_directory = tmp_path / "storage-blocks"
    storage_directory.mkdir()
    temperature.iloc[:3].to_csv(storage_directory / "block-001.csv", index=False)
    temperature.iloc[3:].to_csv(storage_directory / "block-002.csv", index=False)

    directory_result = produce_station_oudin(str(storage_directory), latitude, stations)
    reversed_paths_result = produce_station_oudin(
        [
            str(storage_directory / "block-002.csv"),
            str(storage_directory / "block-001.csv"),
        ],
        latitude,
        stations,
    )
    table_result = produce_station_oudin(temperature, latitude, stations)

    comparison_columns = [
        "station_id",
        "observation_day",
        "source_measurement_id",
        "temperature_c",
        "latitude_rad",
        "et_oudin_mm_day",
        "et_status",
    ]
    sort_columns = ["station_id", "observation_day", "source_measurement_id"]
    expected = (
        table_result.frame[comparison_columns]
        .sort_values(sort_columns)
        .reset_index(drop=True)
    )
    for result in (directory_result, reversed_paths_result):
        actual = (
            result.frame[comparison_columns]
            .sort_values(sort_columns)
            .reset_index(drop=True)
        )
        pd.testing.assert_frame_equal(actual, expected, check_dtype=False, atol=1e-12)

    assert directory_result.receipt.chunk_count == 2
    assert reversed_paths_result.receipt.chunk_count == 2


def test_chunk_stream_filters_to_requested_station_days():
    def chunks():
        for block in range(4):
            yield pd.DataFrame(
                {
                    "time": pd.date_range("2024-01-01", periods=20, freq="D"),
                    "station_id": [f"OTHER-{block}-{index}" for index in range(20)],
                    "temperature_c": [10.0] * 20,
                    "source_measurement_id": [
                        f"OTHER-{block}-{index}" for index in range(20)
                    ],
                }
            )
        yield pd.DataFrame(
            {
                "time": pd.to_datetime(["2024-01-01", "2024-01-02"]),
                "station_id": ["N", "N"],
                "temperature_c": [0.0, -8.0],
                "source_measurement_id": ["N-KEEP-1", "N-KEEP-2"],
            }
        )

    latitude = pd.DataFrame(
        {
            "station_id": ["N"],
            "latitude_rad": [0.8],
            "valid_from": ["2024-01-01"],
            "valid_to": ["2024-12-31"],
        }
    )
    stations = pd.DataFrame(
        {"station_id": ["N"], "timezone": ["UTC"], "day_boundary": ["00:00"]}
    )

    result = produce_station_oudin(chunks(), latitude, stations, station_ids=["N"])

    assert result.frame["station_id"].unique().tolist() == ["N"]
    assert result.frame["source_measurement_id"].tolist() == ["N-KEEP-1", "N-KEEP-2"]
    assert result.receipt.row_count == 2
