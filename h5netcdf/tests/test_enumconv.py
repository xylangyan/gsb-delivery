"""Tests for controlled-vocabulary enum conversion (h5netcdf.enumconv)."""

import warnings

import numpy as np
import pytest

import h5netcdf
from h5netcdf.enumconv import (
    EnumCatalogue,
    EnumCodeRangeError,
    EnumConversion,
    EnumConversionError,
    EnumFillValueConflictError,
    EnumTypeKey,
    convert_enum_variable,
    convert_file,
    select_integer_dtype,
)

GROUND = "/ground"
MOUNTAIN = "/mountain"
EXPERIMENTAL = "/experimental"
WEATHER = "weather"
OBS = "weather_obs"
MISSING_CODE = 9


def _build_source(path):
    """Two approved stations plus one station with unapproved symbols.

    Both groups define an enum type named ``weather`` and a variable
    ``weather_obs`` based on it.  The same raw code and even the same spoken
    status ("rain") mean different things in the two groups.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with h5netcdf.File(path, "w") as ds:
            ds.dimensions = {"t": 3}

            ground = ds.create_group("ground")
            ground.create_enumtype(
                np.uint8, WEATHER, {"normal": 0, "current_rain": 2}
            )
            ground_var = ground.create_variable(
                OBS, ("t",), dtype=ground.enumtypes[WEATHER]
            )
            # zero is a legal reading here ("normal"), not missing
            ground_var[...] = np.array([0, 2, 0], dtype=np.uint8)

            mountain = ds.create_group("mountain")
            mountain.create_enumtype(
                np.uint8, WEATHER, {"missing": 0, "past_rain": 2}
            )
            mountain_var = mountain.create_variable(
                OBS,
                ("t",),
                dtype=mountain.enumtypes[WEATHER],
                fillvalue=0,
            )
            # zero is the explicit missing marker, 2 means rain in the past hour
            mountain_var[...] = np.array([0, 2, 2], dtype=np.uint8)

            experimental = ds.create_group("experimental")
            # a single symbol that has not been approved for this batch
            experimental.create_enumtype(np.uint8, WEATHER, {"hail": 7})
            experimental_var = experimental.create_variable(
                OBS, ("t",), dtype=experimental.enumtypes[WEATHER]
            )
            experimental_var[...] = np.array([7, 7, 7], dtype=np.uint8)


def _catalogue():
    return EnumCatalogue(
        {
            EnumTypeKey(GROUND, WEATHER): EnumConversion(
                symbols={"normal": 0, "current_rain": 1}, fillvalue=MISSING_CODE
            ),
            EnumTypeKey(MOUNTAIN, WEATHER): EnumConversion(
                symbols={"past_rain": 2}, fillvalue=MISSING_CODE
            ),
        }
    )


def test_select_integer_dtype_auto_and_explicit():
    # narrowest unsigned type for non-negative codes
    assert select_integer_dtype([0, 2, 9]) == np.dtype("uint8")
    assert select_integer_dtype([0, 256]) == np.dtype("uint16")
    # a negative code forces a signed type
    assert select_integer_dtype([-1, 9]) == np.dtype("int8")
    assert select_integer_dtype([300]) == np.dtype("uint16")
    # explicit dtype is accepted when every code fits exactly
    assert select_integer_dtype([1, 9], np.uint8) == np.dtype("uint8")
    # explicit dtype that cannot hold a code is rejected
    with pytest.raises(EnumCodeRangeError):
        select_integer_dtype([256], np.uint8)
    with pytest.raises(EnumCodeRangeError):
        select_integer_dtype([-1], np.uint8)
    # non-integer dtypes are not supported enum base types
    with pytest.raises(EnumCodeRangeError):
        select_integer_dtype([1], np.float32)
    with pytest.raises(EnumConversionError):
        select_integer_dtype([])


def test_catalogue_rejects_unrepresentable_codes_before_writing(tmp_path):
    target = tmp_path / "out.nc"
    catalogue = EnumCatalogue()
    # an explicit base type that cannot hold a code is rejected up front
    with pytest.raises(EnumCodeRangeError):
        catalogue.add(
            EnumTypeKey(GROUND, WEATHER),
            EnumConversion(
                symbols={"normal": 300}, fillvalue=0, dtype=np.uint8
            ),
        )
    # nothing is delivered when the catalogue cannot be validated
    catalogue.add(
        EnumTypeKey(GROUND, WEATHER),
        EnumConversion(symbols={"normal": 0}, fillvalue=9, dtype=np.uint8),
    )
    with pytest.raises(EnumCodeRangeError):
        catalogue.add(
            EnumTypeKey(MOUNTAIN, WEATHER),
            EnumConversion(symbols={"past_rain": 256}, fillvalue=9, dtype=np.uint8),
        )
    assert not target.exists()


def test_catalogue_rejects_legal_code_equal_to_missing_code():
    with pytest.raises(EnumFillValueConflictError, match="clashes with legal target"):
        EnumCatalogue(
            {
                EnumTypeKey(GROUND, WEATHER): EnumConversion(
                    symbols={"normal": 5}, fillvalue=5
                )
            }
        )
    # distinct codes are accepted
    catalogue = EnumCatalogue(
        {
            EnumTypeKey(GROUND, WEATHER): EnumConversion(
                symbols={"normal": 5}, fillvalue=9
            )
        }
    )
    assert catalogue.dtype_for(EnumTypeKey(GROUND, WEATHER)) == np.dtype("uint8")


def test_convert_file_rejects_before_creating_target(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)

    catalogue = _catalogue()
    # tamper with an otherwise valid catalogue so validation only fails when
    # the conversion run starts, exercising the pre-open rejection guard
    bad_key = EnumTypeKey(MOUNTAIN, WEATHER)
    catalogue._conversions[bad_key] = EnumConversion(
        symbols={"past_rain": 9}, fillvalue=9
    )
    with pytest.raises(EnumFillValueConflictError):
        convert_file(source, target, catalogue)
    assert not target.exists()


def test_enum_type_key_is_group_scoped_and_does_not_borrow_tables():
    ground_key = EnumTypeKey(GROUND, WEATHER)
    mountain_key = EnumTypeKey(MOUNTAIN, WEATHER)
    # identical short name, different group -> distinct keys
    assert ground_key != mountain_key
    catalogue = _catalogue()
    assert ground_key in catalogue
    assert mountain_key in catalogue
    assert EnumTypeKey(EXPERIMENTAL, WEATHER) not in catalogue
    # tuple keys are normalized, so callers cannot bypass scoping
    assert (GROUND, WEATHER) in catalogue


def test_convert_file_delivery_and_roundtrip(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)

    report = convert_file(source, target, _catalogue())

    # only the two approved variables are delivered
    assert sorted(report.written) == [
        (GROUND, OBS),
        (MOUNTAIN, OBS),
    ]
    assert report.rejected_variables == [(EXPERIMENTAL, OBS)]

    with h5netcdf.File(target, "r") as result:
        # the rejected variable has no delivered name at all
        assert "experimental" not in result.groups
        assert set(result.groups) == {"ground", "mountain"}

        ground = result[GROUND][OBS]
        mountain = result[MOUNTAIN][OBS]

        # enum table is read from the variable's real on-disk dtype
        ground_enum = ground.dtype.metadata["enum"]
        mountain_enum = mountain.dtype.metadata["enum"]
        assert ground.dtype == np.dtype("uint8")
        assert mountain.dtype == np.dtype("uint8")
        assert ground_enum == {"normal": 0, "current_rain": 1, "missing": MISSING_CODE}
        assert mountain_enum == {"past_rain": 2, "missing": MISSING_CODE}

        # the two "rain" states must map to different target codes
        assert ground_enum["current_rain"] != mountain_enum["past_rain"]

        # committed enum type wrappers expose the same dictionaries
        assert ground.datatype.name == WEATHER
        assert ground.datatype.enum_dict == ground_enum
        assert mountain.datatype.enum_dict == mountain_enum


def test_legal_zero_stays_valid_but_explicit_missing_stays_missing(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)
    convert_file(source, target, _catalogue())

    with h5netcdf.File(target, "r") as result:
        ground = result[GROUND][OBS]
        ground_data = ground[...]
        # zero is still the valid "normal" reading, all three cells valid
        assert ground_data.tolist() == [0, 1, 0]
        assert not np.any(ground_data == ground.attrs["_FillValue"])
        assert int(ground.attrs["_FillValue"]) == MISSING_CODE

        mountain = result[MOUNTAIN][OBS]
        mountain_data = mountain[...]
        fillvalue = int(mountain.attrs["_FillValue"])
        assert fillvalue == MISSING_CODE
        masked = np.ma.masked_equal(mountain_data, fillvalue)
        # the explicit source missing value is still missing
        assert masked.mask.tolist() == [True, False, False]
        # exactly the two non-missing readings remain
        assert masked.count() == 2
        assert masked.compressed().tolist() == [2, 2]


def test_unapproved_symbols_report_real_group_variable_and_first_cell(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)

    report = convert_file(source, target, _catalogue())
    assert len(report.unapproved) == 1

    hail = report.unapproved[0]
    # the record carries the real group, variable and the first cell read
    assert hail.group == EXPERIMENTAL
    assert hail.variable == OBS
    assert hail.symbol == "hail"
    assert hail.first_cell == (0,)
    assert hail.first_value == 7
    assert report.rejected_variables == [(EXPERIMENTAL, OBS)]


def test_first_cell_is_reported_per_distinct_symbol(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with h5netcdf.File(source, "w") as ds:
            ds.dimensions = {"t": 4}
            ds.create_enumtype(np.uint8, WEATHER, {"drizzle": 1, "hail": 7})
            variable = ds.create_variable(OBS, ("t",), dtype=ds.enumtypes[WEATHER])
            variable[...] = np.array([1, 7, 1, 7], dtype=np.uint8)

    report = convert_file(source, target, EnumCatalogue())
    by_symbol = {item.symbol: item for item in report.unapproved}

    # one record per distinct symbol, each pointing at its first occurrence
    assert set(by_symbol) == {"drizzle", "hail"}
    assert by_symbol["drizzle"].first_cell == (0,)
    assert by_symbol["drizzle"].first_value == 1
    assert by_symbol["hail"].first_cell == (1,)
    assert by_symbol["hail"].first_value == 7


def test_rejected_variable_does_not_block_other_variables(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)
    convert_file(source, target, _catalogue())

    # each delivered variable can be read independently on a fresh reopen
    for group, expected in ((GROUND, [0, 1, 0]), (MOUNTAIN, [9, 2, 2])):
        with h5netcdf.File(target, "r") as result:
            variable = result[group][OBS]
            assert variable[...].tolist() == expected
            assert "enum" in variable.dtype.metadata


def test_missing_catalogue_entry_reports_without_borrowing(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)

    # approve only the ground table; mountain must not borrow it
    catalogue = EnumCatalogue(
        {
            EnumTypeKey(GROUND, WEATHER): EnumConversion(
                symbols={"normal": 0, "current_rain": 1}, fillvalue=MISSING_CODE
            )
        }
    )
    report = convert_file(source, target, catalogue)

    assert (GROUND, OBS) in report.written
    assert report.rejected_variables == [
        (EXPERIMENTAL, OBS),
        (MOUNTAIN, OBS),
    ]
    mountain_symbols = {
        item.symbol for item in report.unapproved if item.group == MOUNTAIN
    }
    # the explicit missing marker is not a legal symbol and is not reported
    assert mountain_symbols == {"past_rain"}

    with h5netcdf.File(target, "r") as result:
        assert "ground" in result.groups
        assert "mountain" not in result.groups


def test_convert_single_variable_returns_none_when_unapproved(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    _build_source(source)

    with h5netcdf.File(source, "r") as src, h5netcdf.File(target, "w") as dst:
        experimental = src[EXPERIMENTAL][OBS]
        delivered = convert_enum_variable(experimental, dst, None)
        assert delivered is None
        assert "experimental" not in dst.groups


def test_empty_variable_without_catalogue_entry_is_skipped(tmp_path):
    source = tmp_path / "source.nc"
    target = tmp_path / "target.nc"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with h5netcdf.File(source, "w") as ds:
            ds.dimensions = {"t": 0}
            ds.create_enumtype(np.uint8, WEATHER, {"normal": 0})
            ds.create_variable(OBS, ("t",), dtype=ds.enumtypes[WEATHER])

    report = convert_file(source, target, EnumCatalogue())
    # no cells means no symbol to report, and with no entry nothing is written
    assert report.written == []
    assert report.unapproved == []
    with h5netcdf.File(target, "r") as result:
        assert OBS not in result.variables


def test_create_enumtype_keeps_original_signature(tmp_path):
    # the existing entry point must still accept (datatype, name, enum_dict)
    path = tmp_path / "entrypoint.nc"
    enum_dict = {"normal": 0, "current_rain": 2, "missing": 255}
    with h5netcdf.File(path, "w") as ds:
        ds.dimensions = {"t": 2}
        enum_type = ds.create_enumtype(np.uint8, WEATHER, enum_dict)
        variable = ds.create_variable(
            OBS, ("t",), dtype=enum_type, fillvalue=255
        )
        variable[...] = np.array([0, 2], dtype=np.uint8)

    with h5netcdf.File(path, "r") as ds:
        assert ds.enumtypes[WEATHER].enum_dict == enum_dict
        assert ds[OBS].dtype.metadata["enum"] == enum_dict
        assert ds[OBS][...].tolist() == [0, 2]
