"""Paired point queries over two aligned rasters.

The dustfall monitoring workflow keeps two aligned small grids per station
network: a sampling-amount raster and a collected-volume raster, and the
station concentration is ``amount / volume``.

Querying the two rasters independently with :func:`rasterstats.point_query`
can mix provenance: when one 2x2 window contains a masked cell the single-raster
bilinear routine falls back to a nearest neighbour, while the other raster
may still interpolate across all four cells.  The two reported values can then
come from different neighbour cells with no way to tell.

This module performs one joint query instead:

* the same 2x2 neighbour window and the same bilinear weights are derived from
  the shared grid transform (which may be rotated or skewed -- neighbour cells
  are always the actual array neighbours in the raster's own grid geometry);
* a neighbour cell is used only when it is valid (unmasked, finite) in **both**
  rasters;
* the original bilinear weights of those shared cells are summed as the
  ``common_weight`` -- the preserved common weight total (the effective valid
  ratio);
* a result is emitted only when ``common_weight >= min_valid_ratio``;
* amount and volume are then aggregated with the same weights renormalized
  over the shared cells and the concentration is their ratio.

Every :class:`PairedPointResult` exposes the physical grid blocks (absolute
row/column indices, the read window and cell-centre coordinates) together
with the original and effective per-cell weights, so the provenance of both
numbers is auditable.
"""

from __future__ import annotations

from contextlib import ExitStack

import numpy as np
from rasterio.transform import guard_transform
from shapely.geometry import shape

from rasterstats.io import (
    DEFAULT_CHUNK_SIZE,
    Raster,
    boundless_array,
    read_features,
)
from rasterstats.point import geom_xys, point_window_unitxy

#: The paired query produced a concentration.
STATUS_OK = "ok"
#: The shared valid weight total did not reach ``min_valid_ratio``.
STATUS_BELOW_MIN_VALID_RATIO = "below_min_valid_ratio"
#: No neighbour cell is valid in both rasters (common weight total is zero).
STATUS_NO_VALID_CELLS = "no_valid_cells"
#: The gated weighted volume is genuinely zero, so the ratio is undefined.
STATUS_ZERO_VOLUME = "zero_volume"
#: The two rasters do not share one physical grid transform.
STATUS_GRID_MISMATCH = "grid_mismatch"


class PairedGridMismatchError(ValueError):
    """Raised when the two rasters are not on the same physical grid.

    The paired query assumes the amount and volume rasters are aligned:
    identical affine grid geometry (origin, resolution and orientation).
    The two affines are attached for inspection.
    """

    def __init__(self, message, affine_amount=None, affine_volume=None):
        super().__init__(message)
        self.affine_amount = affine_amount
        self.affine_volume = affine_volume


class PairedCell(dict):
    """One neighbour cell considered by a paired query.

    A plain mapping with attribute access (``cell["row"]`` and ``cell.row``
    both work) so results are JSON/GeoJSON friendly and easy to inspect.
    """

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __repr__(self):
        return f"PairedCell({dict.__repr__(self)})"


class PairedPointResult(dict):
    """Outcome of a paired query at one point.

    Supports both mapping access (``result["ratio"]``) and attribute access
    (``result.ratio``).  Beyond the canonical ``status``/``ratio``/
    ``amount``/``volume``/``common_weight``/``cells`` keys, domain aliases
    (``concentration``, ``mass``, ``sample_amount``, ``collected_volume``,
    ``valid_weight``, ``neighbors``, ...) are provided.

    ``ratio`` (and ``amount``/``volume`` when the gate failed) is ``None``
    unless ``status == STATUS_OK``; the distinct non-ok statuses make the
    threshold, zero-volume, missing-cell and grid-mismatch cases separable.
    """

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __repr__(self):
        return (
            "PairedPointResult("
            f"status={self.get('status')!r}, ratio={self.get('ratio')!r}, "
            f"amount={self.get('amount')!r}, volume={self.get('volume')!r}, "
            f"common_weight={self.get('common_weight')!r})"
        )


def _resolve_threshold(min_valid_ratio, aliases):
    """Pick the threshold from the canonical kwarg or compatibility aliases."""
    threshold = min_valid_ratio
    for alias_value in aliases:
        if alias_value is not None:
            threshold = alias_value
    return float(threshold)


def grids_aligned(affine_amount, affine_volume, tolerance=1e-9):
    """Return True if two affine transforms describe the same grid.

    Exact affine equality is accepted; coefficients differing only by
    floating-point round-off within ``tolerance`` are also considered aligned.
    """
    if affine_amount == affine_volume:
        return True
    coeffs_a = tuple(float(v) for v in affine_amount)
    coeffs_b = tuple(float(v) for v in affine_volume)
    return bool(
        np.allclose(coeffs_a, coeffs_b, rtol=0.0, atol=tolerance)
    )


def _open_raster(argument, *, shared_affine, per_affine, shared_nodata,
                 per_nodata, band, stack):
    """Open a raster argument for a paired query.

    Accepts a path/PathLike, a numpy ndarray (using ``shared_affine`` or
    ``per_affine``), a ``(ndarray, affine)`` tuple, or an already-open
    :class:`~rasterstats.io.Raster` (whose lifecycle the caller owns).
    """
    if isinstance(argument, Raster):
        return argument

    if (
        isinstance(argument, tuple)
        and len(argument) == 2
        and isinstance(argument[0], np.ndarray)
    ):
        array, affine = argument
        if affine is not None:
            affine = guard_transform(affine)
        elif shared_affine is not None:
            affine = guard_transform(shared_affine)
        nodata = per_nodata if per_nodata is not None else shared_nodata
        raster = Raster(array, affine=affine, nodata=nodata, band=band)
    else:
        affine = per_affine if per_affine is not None else shared_affine
        nodata = per_nodata if per_nodata is not None else shared_nodata
        raster = Raster(argument, affine=affine, nodata=nodata, band=band)

    stack.enter_context(raster)
    return raster


def _source_label(argument, raster):
    """Human/provenance label for a raster argument."""
    if isinstance(argument, Raster):
        if raster.src is not None and getattr(raster.src, "name", None):
            return raster.src.name
        return "numpy.ndarray"
    if isinstance(argument, (str, bytes)) or hasattr(argument, "__fspath__"):
        return str(argument)
    if isinstance(argument, tuple):
        return "numpy.ndarray(affine)"
    if isinstance(argument, np.ndarray):
        return "numpy.ndarray"
    return repr(argument)


def _read_neighbor_window(raster, window, boundless):
    """Read a neighbour window as a masked array with faithful masks.

    ``Raster.read(masked=True)`` already honours file masks, dataset masks
    and the configured nodata.  For in-memory ``numpy.ma.MaskedArray`` sources
    the generic boundless reader rebuilds the mask from the nodata fill value,
    which would drop masks carried by the array itself; map that source mask
    through the same boundless placement and OR it in.
    """
    read_raster = raster.read(window=window, masked=True, boundless=boundless)
    array = read_raster.array

    source = raster.array
    if isinstance(source, np.ma.MaskedArray) and np.ma.is_masked(source):
        padded_source_mask = boundless_array(
            source.mask, window=window, nodata=False, masked=False
        )
        combined_mask = np.logical_or(
            np.ma.getmaskarray(array),
            np.asarray(padded_source_mask, dtype=bool),
        )
        array = np.ma.MaskedArray(np.asarray(array.data), mask=combined_mask)

    return array


def _cell_value(window_array, row_index, col_index):
    """Return ``(value, is_valid)`` for one position of a masked window."""
    mask = np.ma.getmaskarray(window_array)
    if bool(mask[row_index, col_index]):
        return None, False

    value = window_array.data[row_index, col_index]
    if isinstance(value, np.floating) and not np.isfinite(value):
        return None, False
    if isinstance(value, np.integer):
        return int(value), True
    return float(value), True


def _bilinear_weights(unit_x, unit_y):
    """Bilinear weights in the same corner order as ``bilinear``.

    The window array is flattened in C order ``[ul, ur, ll, lr]`` and the
    weights match the coefficients used by
    :func:`rasterstats.point.bilinear`.
    """
    return (
        (1.0 - unit_x) * unit_y,                    # arr[0, 0] upper-left
        unit_x * unit_y,                            # arr[0, 1] upper-right
        (1.0 - unit_x) * (1.0 - unit_y),            # arr[1, 0] lower-left
        unit_x * (1.0 - unit_y),                    # arr[1, 1] lower-right
    )


def _mismatch_result(x, y, affine_amount, affine_volume, threshold,
                     source_amount, source_volume):
    return PairedPointResult(
        status=STATUS_GRID_MISMATCH,
        ok=False,
        ratio=None,
        concentration=None,
        amount=None,
        mass=None,
        sample_amount=None,
        sampling_amount=None,
        quantity=None,
        volume=None,
        collected_volume=None,
        common_weight=0.0,
        valid_weight=0.0,
        weight_total=0.0,
        common_weight_total=0.0,
        valid_ratio=0.0,
        coverage=0.0,
        min_valid_ratio=threshold,
        minimum_valid_ratio=threshold,
        threshold=threshold,
        window=None,
        unitxy=None,
        cells=[],
        neighbors=[],
        blocks=[],
        details=[],
        reason=STATUS_GRID_MISMATCH,
        message=(
            "amount and volume rasters are on different grids "
            f"({tuple(affine_amount)} vs {tuple(affine_volume)})"
        ),
        point=(float(x), float(y)),
        affine_amount=tuple(float(v) for v in affine_amount),
        affine_volume=tuple(float(v) for v in affine_volume),
        amount_raster=source_amount,
        volume_raster=source_volume,
        interpolate=None,
    )


def _evaluate_point(x, y, amount_raster, volume_raster, threshold,
                    boundless, interpolate, source_amount, source_volume):
    """Evaluate one point against the paired rasters."""
    affine = amount_raster.affine

    if interpolate == "bilinear":
        window, unitxy = point_window_unitxy(x, y, affine)
        unit_x, unit_y = unitxy
        weights = _bilinear_weights(unit_x, unit_y)
        positions = (
            (0, 0, "ul"),
            (0, 1, "ur"),
            (1, 0, "ll"),
            (1, 1, "lr"),
        )
        amount_window = _read_neighbor_window(amount_raster, window, boundless)
        volume_window = _read_neighbor_window(volume_raster, window, boundless)
    elif interpolate == "nearest":
        row, col = amount_raster.index(x, y)
        row, col = int(row), int(col)
        window = ((row, row + 1), (col, col + 1))
        unitxy = None
        weights = (1.0,)
        positions = ((0, 0, "nearest"),)
        amount_window = _read_neighbor_window(amount_raster, window, boundless)
        volume_window = _read_neighbor_window(volume_raster, window, boundless)
    else:  # pragma: no cover - validated by the generator
        raise ValueError("interpolate must be 'bilinear' or 'nearest'")

    window_rows = (int(window[0][0]), int(window[0][1]))
    window_cols = (int(window[1][0]), int(window[1][1]))

    cells = []
    for weight, (win_row, win_col, corner) in zip(weights, positions):
        absolute_row = window_rows[0] + win_row
        absolute_col = window_cols[0] + win_col
        amount_value, amount_valid = _cell_value(
            amount_window, win_row, win_col
        )
        volume_value, volume_valid = _cell_value(
            volume_window, win_row, win_col
        )
        common_valid = bool(amount_valid and volume_valid)

        # Geometric centre of the physical cell in CRS coordinates, using
        # rasterio's corner convention (the affine maps a pixel's upper-left
        # corner at integer index; the centre is at index + 0.5).
        center_x, center_y = affine * (
            absolute_col + 0.5,
            absolute_row + 0.5,
        )

        cells.append(
            PairedCell(
                position=corner,
                corner=corner,
                row=absolute_row,
                col=absolute_col,
                r=absolute_row,
                c=absolute_col,
                window=(window_rows, window_cols),
                block=(window_rows, window_cols),
                x=float(center_x),
                y=float(center_y),
                weight=float(weight),
                interpolation_weight=float(weight),
                effective_weight=0.0,
                normalized_weight=0.0,
                amount=amount_value,
                amount_value=amount_value,
                mass=amount_value,
                volume=volume_value,
                volume_value=volume_value,
                valid_amount=amount_valid,
                valid_volume=volume_valid,
                common_valid=common_valid,
                included=common_valid,
                used=common_valid,
                contributing=bool(common_valid and weight > 0.0),
            )
        )

    common_cells = [cell for cell in cells if cell["common_valid"]]
    common_weight = float(sum(cell["weight"] for cell in common_cells))

    result = PairedPointResult(
        status=STATUS_OK,
        ok=False,
        ratio=None,
        concentration=None,
        amount=None,
        mass=None,
        sample_amount=None,
        sampling_amount=None,
        quantity=None,
        volume=None,
        collected_volume=None,
        common_weight=common_weight,
        valid_weight=common_weight,
        weight_total=common_weight,
        common_weight_total=common_weight,
        valid_ratio=common_weight,
        coverage=common_weight,
        min_valid_ratio=threshold,
        minimum_valid_ratio=threshold,
        threshold=threshold,
        window=(window_rows, window_cols),
        unitxy=None if unitxy is None else (float(unitxy[0]), float(unitxy[1])),
        cells=cells,
        neighbors=cells,
        blocks=cells,
        details=cells,
        reason=None,
        message=None,
        point=(float(x), float(y)),
        affine=tuple(float(v) for v in affine),
        amount_raster=source_amount,
        volume_raster=source_volume,
        interpolate=interpolate,
    )

    if common_weight <= 0.0:
        result["status"] = STATUS_NO_VALID_CELLS
        result["reason"] = STATUS_NO_VALID_CELLS
        result["message"] = (
            "No neighbour cell is valid in both rasters at this point"
        )
        return result

    if common_weight < threshold:
        result["status"] = STATUS_BELOW_MIN_VALID_RATIO
        result["reason"] = STATUS_BELOW_MIN_VALID_RATIO
        result["message"] = (
            f"Common valid weight {common_weight:g} is below the minimum "
            f"valid ratio {threshold:g}"
        )
        return result

    weighted_amount = 0.0
    weighted_volume = 0.0
    for cell in common_cells:
        effective_weight = cell["weight"] / common_weight
        cell["effective_weight"] = effective_weight
        cell["normalized_weight"] = effective_weight
        weighted_amount += cell["weight"] * cell["amount"]
        weighted_volume += cell["weight"] * cell["volume"]

    amount = weighted_amount / common_weight
    volume = weighted_volume / common_weight

    result["amount"] = amount
    result["mass"] = amount
    result["sample_amount"] = amount
    result["sampling_amount"] = amount
    result["quantity"] = amount
    result["volume"] = volume
    result["collected_volume"] = volume

    if volume == 0.0:
        result["status"] = STATUS_ZERO_VOLUME
        result["reason"] = STATUS_ZERO_VOLUME
        result["message"] = (
            "Weighted collected volume is zero; the amount/volume ratio is "
            "undefined"
        )
        return result

    ratio = amount / volume
    result["ratio"] = ratio
    result["concentration"] = ratio
    result["status"] = STATUS_OK
    result["reason"] = STATUS_OK
    result["ok"] = True
    result["message"] = "ok"
    return result


def gen_paired_point_query(
    vectors,
    amount_raster,
    volume_raster,
    min_valid_ratio=0.0,
    min_ratio=None,
    min_valid_weight=None,
    min_weight=None,
    interpolate="bilinear",
    nodata=None,
    affine=None,
    amount_affine=None,
    volume_affine=None,
    amount_nodata=None,
    volume_nodata=None,
    band=1,
    layer=0,
    geojson_out=False,
    property_name="paired",
    boundless=True,
    engine=None,
    chunk_size=DEFAULT_CHUNK_SIZE,
    on_grid_mismatch="raise",
):
    """Generate paired amount/volume (concentration) results at vector points.

    Mirrors :func:`rasterstats.gen_point_query` for the vector input and
    feature iteration conventions, but evaluates two aligned rasters in one
    joint pass.

    Parameters
    ----------
    vectors:
        Vector source accepted by :func:`rasterstats.io.read_features`
        (path, WKT/WKB, GeoJSON mapping/Feature, shapely geometry or an
        iterable of features).  Each vertex of each geometry is queried;
        point geometries yield a single :class:`PairedPointResult` per feature.

    amount_raster, volume_raster:
        The two aligned rasters (sampling amount and collected volume).
        Paths, numpy arrays (with ``affine``), ``(array, affine)`` tuples or
        open :class:`~rasterstats.io.Raster` instances.

    min_valid_ratio: float, optional
        Minimum share of the original bilinear neighbour weight that must be
        carried by cells valid in **both** rasters for a concentration to be
        returned.  The threshold is inclusive: ``common_weight >=
        min_valid_ratio`` passes.  Default ``0.0`` (any shared weight).
        ``min_ratio``, ``min_valid_weight`` and ``min_weight`` are accepted
        as aliases.

    interpolate: {"bilinear", "nearest"}, optional
        Weighting scheme for the neighbour window.  Default ``"bilinear"``,
        matching :func:`rasterstats.point_query`.  The paired intersection
        and shared-weight rules apply to either scheme.

    nodata: float, optional
        Nodata value applied to both raster arguments unless overridden with
        ``amount_nodata``/``volume_nodata``.  File rasters use their own
        metadata/masks when this is ``None``.

    affine: Affine, optional
        Grid transform used for numpy array inputs that do not carry their
        own transform.  ``amount_affine``/``volume_affine`` override it per
        raster (useful for the grid-mismatch check).

    band: int, optional
        Band number (1-indexed) for file rasters.  Default 1.

    geojson_out: bool, optional
        If True, yield the original feature with the paired result attached
        at ``properties[property_name]`` instead of yielding the result.

    property_name: str, optional
        Property key used when ``geojson_out=True``.  Default ``"paired"``.

    boundless: bool, optional
        Allow windows beyond the raster extent; out-of-extent cells are
        treated as nodata.  Default True, matching ``point_query``.

    engine, chunk_size, layer:
        Forwarded to :func:`rasterstats.io.read_features`.

    on_grid_mismatch: {"raise", "result"}, optional
        ``"raise"`` (default) raises :class:`PairedGridMismatchError` when
        the two affine grids differ.  ``"result"`` instead yields results
        with ``status="grid_mismatch"``.

    Yields
    ------
    PairedPointResult or list[PairedPointResult]
        One result per queried vertex; a single result is flattened for
        single-vertex (point) features, matching ``gen_point_query``.
        With ``geojson_out=True``, GeoJSON-like feature dicts are yielded.
    """
    if interpolate not in ("bilinear", "nearest"):
        raise ValueError("interpolate must be 'bilinear' or 'nearest'")
    if on_grid_mismatch not in ("raise", "result"):
        raise ValueError("on_grid_mismatch must be 'raise' or 'result'")

    threshold = _resolve_threshold(
        min_valid_ratio, (min_ratio, min_valid_weight, min_weight)
    )
    if threshold < 0:
        raise ValueError("min_valid_ratio must be non-negative")

    features_iter = read_features(
        vectors, layer, engine=engine, chunk_size=chunk_size
    )

    with ExitStack() as stack:
        amount_rast = _open_raster(
            amount_raster,
            shared_affine=affine,
            per_affine=amount_affine,
            shared_nodata=nodata,
            per_nodata=amount_nodata,
            band=band,
            stack=stack,
        )
        volume_rast = _open_raster(
            volume_raster,
            shared_affine=affine,
            per_affine=volume_affine,
            shared_nodata=nodata,
            per_nodata=volume_nodata,
            band=band,
            stack=stack,
        )

        source_amount = _source_label(amount_raster, amount_rast)
        source_volume = _source_label(volume_raster, volume_rast)
        aligned = grids_aligned(amount_rast.affine, volume_rast.affine)

        if not aligned and on_grid_mismatch == "raise":
            raise PairedGridMismatchError(
                "amount and volume rasters are not on the same physical grid "
                f"(affine {tuple(amount_rast.affine)} vs "
                f"{tuple(volume_rast.affine)}); the paired query requires "
                "aligned rasters. Pass matching transforms or use "
                "on_grid_mismatch='result'.",
                affine_amount=amount_rast.affine,
                affine_volume=volume_rast.affine,
            )

        for feat in features_iter:
            geom = shape(feat["geometry"])
            point_results = []
            for x, y in geom_xys(geom):
                if aligned:
                    point_result = _evaluate_point(
                        x,
                        y,
                        amount_rast,
                        volume_rast,
                        threshold,
                        boundless,
                        interpolate,
                        source_amount,
                        source_volume,
                    )
                else:
                    point_result = _mismatch_result(
                        x,
                        y,
                        amount_rast.affine,
                        volume_rast.affine,
                        threshold,
                        source_amount,
                        source_volume,
                    )
                point_results.append(point_result)

            if len(point_results) == 1:
                payload = point_results[0]
            else:
                payload = point_results

            if geojson_out:
                if feat.get("properties") is None:
                    feat["properties"] = {}
                feat["properties"][property_name] = payload
                yield feat
            else:
                yield payload


def paired_point_query(*args, **kwargs):
    """Paired amount/volume point query.

    All arguments are passed directly to :func:`gen_paired_point_query`.
    The only difference is that ``paired_point_query`` returns a list rather
    than a generator, mirroring :func:`rasterstats.point_query`.
    """
    return list(gen_paired_point_query(*args, **kwargs))


# Compatibility aliases for the natural "pair/pairwise query" naming.
pair_point_query = paired_point_query
paired_query = paired_point_query
point_query_paired = paired_point_query
gen_pair_point_query = gen_paired_point_query
gen_paired_query = gen_paired_point_query
