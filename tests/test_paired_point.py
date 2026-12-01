"""Tests for the paired two-raster point query.

The dustfall scenario builds two aligned 2x2 grids:

    cell positions (window order)        amount   volume
    upper-left  (row 0, col 0)            10        1
    upper-right (row 0, col 1)           20        2
    lower-left  (row 1, col 0)           40        4
    lower-right (row 1, col 1)            80       10

with transform ``Affine(1, 0, 0, 0, -1, 2)`` (pixel corners on integer
indices, cell centres at index + 0.5).  The point at ``(1, 1)`` is the
exact middle of the four cell centres and gives unit weights 1/4 each.
"""

import math
from fractions import Fraction

import numpy as np
import pytest
import rasterio
from affine import Affine
from shapely.geometry import Point

from rasterstats import (
    PairedCell,
    PairedGridMismatchError,
    PairedPointResult,
    paired_point_query,
)
from rasterstats.paired import gen_paired_point_query

GRID_AFFINE = Affine(1, 0, 0, 0, -1, 2)

AMOUNT = np.array([[10.0, 20.0], [40.0, 80.0]])
VOLUME = np.array([[1.0, 2.0], [4.0, 10.0]])

# Exact middle between the four cell centres: GRID_AFFINE * (1, 1).
CENTER = Point(1.0, 1.0)
# Centre of the upper-left physical cell (row 0, col 0): A * (0.5, 0.5).
UL_CENTER = Point(0.5, 1.5)

NODATA = -999.0


def amount_masked_ll():
    """Amount grid with the lower-left cell masked (value 40)."""
    return np.ma.array(AMOUNT, mask=[[False, False], [True, False]])


def volume_masked_ur():
    """Volume grid with the upper-right cell masked (value 2)."""
    return np.ma.array(VOLUME, mask=[[False, True], [False, False]])


def paired_at(point=CENTER, threshold=0.5, amount=None, volume=None, **kwargs):
    return paired_point_query(
        point,
        amount if amount is not None else amount_masked_ll(),
        volume if volume is not None else volume_masked_ur(),
        affine=GRID_AFFINE,
        nodata=NODATA,
        min_valid_ratio=threshold,
        **kwargs,
    )[0]


def test_paired_center_shared_cells_weights_and_aggregates():
    result = paired_at()

    assert isinstance(result, PairedPointResult)
    assert result["status"] == "ok"
    assert result["ok"] is True

    # Only the upper-left and lower-right cells survive the intersection.
    assert result["common_weight"] == pytest.approx(0.5)
    assert result["valid_weight"] == pytest.approx(0.5)
    assert result["common_weight_total"] == pytest.approx(0.5)

    # Renormalized shared weights 0.5/0.5 give amount 45 and volume 5.5.
    assert result["amount"] == pytest.approx(45.0)
    assert result["volume"] == pytest.approx(5.5)
    assert result["ratio"] == pytest.approx(45.0 / 5.5)
    assert result["concentration"] == pytest.approx(45.0 / 5.5)

    cells_by_block = {(c["row"], c["col"]): c for c in result["cells"]}
    assert set(cells_by_block) == {(0, 0), (0, 1), (1, 0), (1, 1)}

    used = [c for c in result["cells"] if c["common_valid"]]
    assert {(c["row"], c["col"]) for c in used} == {(0, 0), (1, 1)}

    ul = cells_by_block[(0, 0)]
    lr = cells_by_block[(1, 1)]
    assert isinstance(ul, PairedCell)
    # Original bilinear weights are 1/4 each at the exact centre.
    assert ul["weight"] == pytest.approx(0.25)
    assert lr["weight"] == pytest.approx(0.25)
    # Effective weights renormalize the preserved common total to 1.
    assert ul["effective_weight"] == pytest.approx(0.5)
    assert lr["effective_weight"] == pytest.approx(0.5)
    assert ul["normalized_weight"] == pytest.approx(0.5)

    # Raw values and per-raster validity are traceable per physical block.
    assert (ul["amount"], ul["volume"]) == (10.0, 1.0)
    assert (lr["amount"], lr["volume"]) == (80.0, 10.0)
    assert ul["valid_amount"] and ul["valid_volume"]
    assert lr["valid_amount"] and lr["valid_volume"]
    assert ul["x"] == pytest.approx(0.5)
    assert ul["y"] == pytest.approx(1.5)
    assert lr["x"] == pytest.approx(1.5)
    assert lr["y"] == pytest.approx(0.5)
    assert ul["window"] == ((0, 2), (0, 2))
    assert result["window"] == ((0, 2), (0, 2))
    assert result["unitxy"] == pytest.approx((0.5, 0.5))

    # The masked-out cells are reported with their distinct mask side.
    ll = cells_by_block[(1, 0)]
    ur = cells_by_block[(0, 1)]
    assert ll["valid_amount"] is False
    assert ll["valid_volume"] is True
    assert ll["amount"] is None
    assert ll["volume"] == 4.0
    assert ll["common_valid"] is False
    assert ur["valid_amount"] is True
    assert ur["valid_volume"] is False
    assert ur["amount"] == 20.0
    assert ur["volume"] is None
    assert ur["common_valid"] is False


def test_min_valid_ratio_boundary_is_inclusive():
    # Exactly 1/2 reaches the preserved common weight total of 1/2.
    passed = paired_at(threshold=Fraction(1, 2))
    assert passed["status"] == "ok"
    assert passed["ratio"] == pytest.approx(45.0 / 5.5)

    passed_float = paired_at(threshold=0.5)
    assert passed_float["status"] == "ok"

    # Slightly above 1/2 withholds the concentration.
    for threshold in (0.5 + 1e-9, 0.51, 0.6, 1.0):
        withheld = paired_at(threshold=threshold)
        assert withheld["status"] == "below_min_valid_ratio"
        assert withheld["ratio"] is None
        assert withheld["amount"] is None
        assert withheld["volume"] is None
        assert withheld["common_weight"] == pytest.approx(0.5)
        assert withheld["threshold"] == threshold


def test_threshold_aliases_are_accepted():
    for kwargs in (
        {"min_ratio": 0.5},
        {"min_valid_weight": 0.5},
    ):
        result = paired_at(**kwargs)
        assert result["status"] == "ok"
        assert result["amount"] == pytest.approx(45.0)

    # Positional fourth argument is the threshold (point_query style).
    results = paired_point_query(
        CENTER, amount_masked_ll(), volume_masked_ur(), 0.5,
        affine=GRID_AFFINE, nodata=NODATA,
    )
    assert results[0]["status"] == "ok"


def test_at_upper_left_cell_center_zero_weight_cells_do_not_matter():
    result = paired_at(point=UL_CENTER, threshold=0.5)

    assert result["status"] == "ok"
    # The single UL cell carries the full unit weight; the other window
    # positions have exactly zero weight even though masks are present.
    assert result["common_weight"] == pytest.approx(1.0)
    assert result["amount"] == pytest.approx(10.0)
    assert result["volume"] == pytest.approx(1.0)
    assert result["ratio"] == pytest.approx(10.0)

    contributing = [c for c in result["cells"] if c["contributing"]]
    assert len(contributing) == 1
    cell = contributing[0]
    # Absolute physical block identity is the upper-left grid cell (row 0,
    # col 0).  With the boundless anchor window ((-1, 1), (-1, 1)) that
    # physical cell occupies the window's lower-right slot, hence the
    # window-relative position label "lr".
    assert (cell["row"], cell["col"]) == (0, 0)
    assert cell["position"] == "lr"
    assert cell["weight"] == pytest.approx(1.0)
    assert cell["effective_weight"] == pytest.approx(1.0)


def test_zero_volume_is_a_distinct_outcome():
    zero_volume = np.zeros((2, 2), dtype=float)
    result = paired_at(
        threshold=0.5, amount=AMOUNT, volume=zero_volume,
    )
    assert result["status"] == "zero_volume"
    assert result["ok"] is False
    assert result["ratio"] is None
    assert result["volume"] == 0.0
    # The gated weighted amount is still reported for diagnosis.
    assert result["amount"] == pytest.approx(AMOUNT.mean())
    assert result["reason"] == "zero_volume"

    # A zero-volume shared cell alongside positive ones, with masks trimming
    # the intersection to the zero-volume upper-left only.
    volume_ul_zero = np.ma.array(
        np.array([[0.0, 2.0], [4.0, 10.0]]),
        mask=[[False, True], [True, False]],  # UR and LL masked in volume
    )
    amount_keep_ul_lr = amount_masked_ll()  # LL masked in amount
    result2 = paired_at(
        threshold=0.5, amount=amount_keep_ul_lr, volume=volume_ul_zero,
    )
    # Common cells: UL (amount valid, volume valid) and LR? volume LR valid
    # but amount LR valid -> LR also common with volume 10, so volume is 5.
    assert result2["status"] == "ok"
    assert result2["volume"] == pytest.approx(5.0)


def test_no_common_valid_cells_is_a_distinct_outcome():
    # Amount only has UL valid; volume only has UR valid -> empty intersection.
    amount_only_ul = np.ma.array(
        AMOUNT, mask=[[False, True], [True, True]]
    )
    volume_only_ur = np.ma.array(
        VOLUME, mask=[[True, False], [True, True]]
    )
    result = paired_at(
        threshold=0.0, amount=amount_only_ul, volume=volume_only_ur,
    )
    assert result["status"] == "no_valid_cells"
    assert result["ratio"] is None
    assert result["common_weight"] == 0.0
    assert result["reason"] == "no_valid_cells"
    assert all(c["effective_weight"] == 0.0 for c in result["cells"])

    # Both rasters fully nodata at the window likewise yields no cells.
    all_masked_a = np.ma.masked_all((2, 2), dtype=float)
    all_masked_b = np.ma.masked_all((2, 2), dtype=float)
    result2 = paired_at(
        threshold=0.0, amount=all_masked_a, volume=all_masked_b,
    )
    assert result2["status"] == "no_valid_cells"
    assert result2["common_weight"] == 0.0


def test_grid_mismatch_is_detected_separately():
    shifted = Affine(1, 0, 0, 0, -1, 3)
    with pytest.raises(PairedGridMismatchError) as exc_info:
        paired_point_query(
            CENTER,
            AMOUNT,
            VOLUME,
            affine=GRID_AFFINE,
            volume_affine=shifted,
            nodata=NODATA,
        )
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.affine_amount == GRID_AFFINE
    assert exc_info.value.affine_volume == shifted

    # Rotated vs north-up is also a different physical grid.
    theta = math.radians(20)
    rotated = Affine(
        math.cos(theta), -math.sin(theta), 0.0,
        math.sin(theta), math.cos(theta), 0.0,
    )
    with pytest.raises(PairedGridMismatchError):
        paired_point_query(
            CENTER, AMOUNT, VOLUME,
            affine=GRID_AFFINE, volume_affine=rotated, nodata=NODATA,
        )

    # Non-raising mode reports the mismatch as a structured status.
    results = paired_point_query(
        CENTER,
        AMOUNT,
        VOLUME,
        affine=GRID_AFFINE,
        volume_affine=shifted,
        nodata=NODATA,
        on_grid_mismatch="result",
    )
    assert len(results) == 1
    mismatch = results[0]
    assert mismatch["status"] == "grid_mismatch"
    assert mismatch["ratio"] is None
    assert mismatch["cells"] == []
    assert mismatch["affine_amount"] == tuple(GRID_AFFINE)
    assert mismatch["affine_volume"] == tuple(shifted)


def test_rotated_grid_uses_actual_array_neighbours():
    theta = math.radians(30)
    rotated = Affine(
        math.cos(theta), -math.sin(theta), 0.0,
        math.sin(theta), math.cos(theta), 0.0,
    )
    grid = np.arange(9, dtype=float).reshape(3, 3) * 10.0
    # Fractional index coordinates (fcol=1.2, frow=1.3); the inverse affine
    # maps the geographic point back to this lattice position.
    point_x, point_y = rotated * (1.2, 1.3)

    result = paired_point_query(
        Point(point_x, point_y),
        grid,
        grid,
        affine=rotated,
        nodata=NODATA,
        min_valid_ratio=0.0,
    )[0]

    assert result["status"] == "ok"
    assert result["unitxy"] == pytest.approx((0.7, 0.2), abs=1e-12)
    assert result["window"] == ((0, 2), (0, 2))

    cells = {(c["row"], c["col"]): c for c in result["cells"]}
    assert set(cells) == {(0, 0), (0, 1), (1, 0), (1, 1)}

    # Weights are the bilinear coefficients in the grid's own index space,
    # not geographic row/column "up/down" directions.
    assert cells[(0, 0)]["weight"] == pytest.approx(0.06, abs=1e-12)
    assert cells[(0, 1)]["weight"] == pytest.approx(0.14, abs=1e-12)
    assert cells[(1, 0)]["weight"] == pytest.approx(0.24, abs=1e-12)
    assert cells[(1, 1)]["weight"] == pytest.approx(0.56, abs=1e-12)

    expected = (
        0.0 * 0.06 + 10.0 * 0.14 + 30.0 * 0.24 + 40.0 * 0.56
    )
    assert result["amount"] == pytest.approx(expected)
    # Same raster for amount and volume -> ratio is exactly 1.
    assert result["volume"] == pytest.approx(expected)
    assert result["ratio"] == pytest.approx(1.0)

    # Reported cell centres are the rotated affine's actual cell centres.
    ul_x, ul_y = rotated * (0.5, 0.5)
    assert cells[(0, 0)]["x"] == pytest.approx(ul_x)
    assert cells[(0, 0)]["y"] == pytest.approx(ul_y)
    lr_x, lr_y = rotated * (1.5, 1.5)
    assert cells[(1, 1)]["x"] == pytest.approx(lr_x)
    assert cells[(1, 1)]["y"] == pytest.approx(lr_y)


def test_file_rasters_with_nodata_masks(tmp_path):
    amount_path = tmp_path / "amount.tif"
    volume_path = tmp_path / "volume.tif"
    amount_data = np.array([[10.0, 20.0], [NODATA, 80.0]])
    volume_data = np.array([[1.0, NODATA], [4.0, 10.0]])

    with rasterio.open(
        amount_path,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float64",
        transform=GRID_AFFINE,
        nodata=NODATA,
    ) as dst:
        dst.write(amount_data, 1)
    with rasterio.open(
        volume_path,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float64",
        transform=GRID_AFFINE,
        nodata=NODATA,
    ) as dst:
        dst.write(volume_data, 1)

    result = paired_point_query(
        CENTER, amount_path, volume_path, min_valid_ratio=0.5
    )[0]

    assert result["status"] == "ok"
    assert result["common_weight"] == pytest.approx(0.5)
    assert result["amount"] == pytest.approx(45.0)
    assert result["volume"] == pytest.approx(5.5)
    assert str(amount_path) in result["amount_raster"]
    assert str(volume_path) in result["volume_raster"]
    assert {(c["row"], c["col"]) for c in result["cells"] if c["common_valid"]} == {
        (0, 0),
        (1, 1),
    }


def test_vector_input_forms_and_feature_alignment():
    amount = amount_masked_ll()
    volume = volume_masked_ur()
    kwargs = dict(affine=GRID_AFFINE, nodata=NODATA, min_valid_ratio=0.5)
    expected_amount = 45.0

    wkt = paired_point_query("POINT (1 1)", amount, volume, **kwargs)
    assert wkt[0]["amount"] == pytest.approx(expected_amount)

    shapely_point = paired_point_query(Point(1, 1), amount, volume, **kwargs)
    assert shapely_point[0]["amount"] == pytest.approx(expected_amount)

    geojson_point = paired_point_query(
        {"type": "Point", "coordinates": [1.0, 1.0]}, amount, volume, **kwargs
    )
    assert geojson_point[0]["amount"] == pytest.approx(expected_amount)

    feature = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [1.0, 1.0]},
        "properties": {"station": "S1"},
    }
    feature_result = paired_point_query(feature, amount, volume, **kwargs)
    assert feature_result[0]["amount"] == pytest.approx(expected_amount)

    # A list of station points yields one aligned result per station.
    stations = [Point(1.0, 1.0), "POINT (0.5 1.5)"]
    results = paired_point_query(stations, amount, volume, **kwargs)
    assert len(results) == 2
    assert results[0]["amount"] == pytest.approx(45.0)
    assert results[1]["amount"] == pytest.approx(10.0)
    assert results[1]["status"] == "ok"

    # FeatureCollection input.
    collection = {"type": "FeatureCollection", "features": [feature, feature]}
    fc_results = paired_point_query(collection, amount, volume, **kwargs)
    assert len(fc_results) == 2
    assert all(r["amount"] == pytest.approx(45.0) for r in fc_results)


def test_generator_and_geojson_out():
    gen = gen_paired_point_query(
        CENTER,
        amount_masked_ll(),
        volume_masked_ur(),
        min_valid_ratio=0.5,
        affine=GRID_AFFINE,
        nodata=NODATA,
    )
    first = next(gen)
    assert isinstance(first, PairedPointResult)
    assert first["ratio"] == pytest.approx(45.0 / 5.5)
    with pytest.raises(StopIteration):
        next(gen)

    feature = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [1.0, 1.0]},
        "properties": {"station": "S1"},
    }
    features = paired_point_query(
        feature,
        amount_masked_ll(),
        volume_masked_ur(),
        min_valid_ratio=0.5,
        affine=GRID_AFFINE,
        nodata=NODATA,
        geojson_out=True,
        property_name="paired_concentration",
    )
    assert len(features) == 1
    out_feature = features[0]
    assert out_feature["properties"]["station"] == "S1"
    payload = out_feature["properties"]["paired_concentration"]
    assert isinstance(payload, PairedPointResult)
    assert payload["volume"] == pytest.approx(5.5)


def test_result_supports_attribute_and_mapping_access_and_json():
    import json

    result = paired_at()
    assert result.ratio == pytest.approx(45.0 / 5.5)
    assert result.amount == pytest.approx(45.0)
    assert result.volume == pytest.approx(5.5)
    assert result.common_weight == pytest.approx(0.5)
    assert result.cells is result["cells"]

    # The result is a plain dict tree and serializes as GeoJSON-friendly JSON.
    encoded = json.dumps(result)
    decoded = json.loads(encoded)
    assert decoded["amount"] == pytest.approx(45.0)
    assert decoded["cells"][0]["weight"] == pytest.approx(0.25)


def test_import_paths_and_aliases():
    import rasterstats
    import rasterstats.paired as paired_module
    import rasterstats.point as point_module

    assert rasterstats.paired_point_query is paired_module.paired_point_query
    assert point_module.paired_point_query is paired_module.paired_point_query
    assert rasterstats.pair_point_query is paired_module.paired_point_query
    assert rasterstats.paired_query is paired_module.paired_point_query
    assert rasterstats.point_query_paired is paired_module.paired_point_query
    assert rasterstats.gen_paired_point_query is paired_module.gen_paired_point_query
    assert rasterstats.PairedGridMismatchError is PairedGridMismatchError
    assert rasterstats.PairedPointResult is PairedPointResult
    assert rasterstats.PairedCell is PairedCell


def test_nearest_mode_still_pairs_common_valid_cell():
    # At the exact centre the nearest index (floor of inverse = (1, 1)) is
    # the lower-right cell, which is valid in both rasters (80 / 10).
    result = paired_point_query(
        CENTER,
        amount_masked_ll(),
        volume_masked_ur(),
        affine=GRID_AFFINE,
        nodata=NODATA,
        interpolate="nearest",
        min_valid_ratio=0.5,
    )[0]
    assert result["status"] == "ok"
    assert result["common_weight"] == pytest.approx(1.0)
    assert result["amount"] == pytest.approx(80.0)
    assert result["volume"] == pytest.approx(10.0)
    assert result["cells"][0]["position"] == "nearest"
    assert (result["cells"][0]["row"], result["cells"][0]["col"]) == (1, 1)


def test_invalid_arguments_raise():
    # Validation lives in the generator body and fires on consumption, so
    # exercise the list-returning entry point.
    with pytest.raises(ValueError):
        paired_point_query(
            CENTER, AMOUNT, VOLUME, interpolate="bogus",
            affine=GRID_AFFINE, nodata=NODATA,
        )
    with pytest.raises(ValueError):
        paired_point_query(
            CENTER, AMOUNT, VOLUME, on_grid_mismatch="bogus",
            affine=GRID_AFFINE, nodata=NODATA,
        )
    with pytest.raises(ValueError):
        paired_point_query(
            CENTER, AMOUNT, VOLUME, min_valid_ratio=-0.1,
            affine=GRID_AFFINE, nodata=NODATA,
        )
