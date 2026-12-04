"""Versioned, evidence-aware Oudin reference evapotranspiration for gridded data.

The standard :func:`pyet.oudin` expects a single latitude (a scalar or one static
2-D grid) and broadcasts it across the whole time axis.  Operational weather
warehouses instead keep latitude in a *versioned station catalogue*: each grid
cell carries a latitude in degrees and every catalogue record has its own
publication date.  A cell-day therefore has to use the latitude record that was
actually signed and published at the time, not whatever the newest table says.

This module never broadcasts evidence across cell-days.  Every cell-day with a
confirmed temperature and a single, non-conflicting latitude is evaluated by an
independent scalar call to :func:`pyet.oudin`.  Cell-days that lack evidence, or
whose latest evidence is contradictory, stay empty and are excluded from the
regional denominator.  Old reports remain readable after a correction, and a
correction only re-evaluates the cell-days whose underlying evidence changed.
"""

from itertools import product

import numpy as np
import pandas as pd
from xarray import DataArray, Dataset

from .radiation import oudin
from .utils import deg_to_rad

_OK = "ok"
_MISSING = "missing"
_CONFLICT = "conflict"
_TIME = "time"


class LatitudeCatalog:
    """A versioned station catalogue of grid-cell latitudes in degrees.

    The catalogue holds independent records.  Each record is a spatial
    ``xarray.DataArray`` of latitudes [deg] tagged with a publication date; a
    cell may be ``NaN`` when that station had not yet reported.  Several records
    can share a publication date, which lets contradictory evidence for the same
    cell-day be detected rather than silently resolved.

    Parameters
    ----------
    evidence: xarray.DataArray
        Latitudes [deg] with dimension ``record`` followed by the spatial grid
        dimensions.  Coordinates ``record`` (unique identifiers) and
        ``published`` (publication datetimes, attached to ``record``) are
        required.
    """

    def __init__(self, evidence):
        if not isinstance(evidence, DataArray):
            raise TypeError("evidence must be an xarray.DataArray")
        if "record" not in evidence.dims or "published" not in evidence.coords:
            raise ValueError(
                "evidence needs a 'record' dimension and a 'published' "
                "coordinate attached to it"
            )
        published = pd.to_datetime(evidence["published"].values)
        if published.hasnans:
            raise ValueError("every record needs a publication date")
        if evidence["record"].to_index().has_duplicates:
            raise ValueError("record identifiers must be unique")
        values = np.asarray(evidence.values, dtype=float)
        finite = values[np.isfinite(values)]
        if finite.size and np.nanmax(np.abs(finite)) > 90.0:
            raise ValueError(
                "latitudes must be provided in degrees (values exceed |90|)"
            )
        self.evidence = evidence.assign_coords(published=("record", published))
        self.grid_dims = tuple(dim for dim in evidence.dims if dim != "record")

    @classmethod
    def from_records(cls, records):
        """Build a catalogue from ``{record_id: (published, lat_grid)}``.

        Parameters
        ----------
        records: dict
            Mapping of a unique record identifier to a tuple of a publication
            date (date-like) and a spatial ``xarray.DataArray`` of latitudes in
            degrees sharing the same grid dimensions and labels.
        """
        if not records:
            raise ValueError("at least one catalogue record is required")
        arrays, published = {}, {}
        for record_id, (pub_date, grid) in records.items():
            if not isinstance(grid, DataArray):
                raise TypeError(f"record {record_id!r} must be an xarray.DataArray")
            arrays[record_id] = grid
            published[record_id] = pd.Timestamp(pub_date)
        combined = Dataset(arrays).to_array(dim="record")
        combined = combined.assign_coords(
            published=("record", [published[rid] for rid in combined.record.values])
        )
        return cls(combined)

    def snapshot(self, as_of_date):
        """Return the latitudes valid at one as-of date.

        For every cell the latest *finite* catalogue record published no later
        than the as-of date is used, so a sparse correction record never blanks
        out a cell that an earlier record already covered.  Returns three
        spatial arrays: latitudes in degrees (``NaN`` when not usable), a status
        array (``ok`` / ``missing`` / ``conflict``) and the source record
        identifier(s) behind every cell.
        """
        as_of_date = pd.Timestamp(as_of_date)
        published = pd.to_datetime(self.evidence["published"].values)
        record_ids = self.evidence["record"].values.astype(object)
        values = np.asarray(self.evidence.values, dtype=float)

        eligible = (published <= as_of_date)
        spatial_shape = values.shape[1:]
        record_axis = eligible.reshape((-1,) + (1,) * len(spatial_shape))
        valid = np.isfinite(values) & record_axis

        sentinel = np.iinfo(np.int64).min
        pub_int = published.values.astype("datetime64[ns]").astype("int64")
        pub_broadcast = pub_int.reshape((-1,) + (1,) * len(spatial_shape))
        latest_pub = np.max(np.where(valid, pub_broadcast, sentinel), axis=0)
        has_value = latest_pub != sentinel

        at_latest = valid & (pub_broadcast == np.where(has_value, latest_pub,
                                                       sentinel))
        n_at_latest = at_latest.sum(axis=0)
        vmin = np.min(np.where(at_latest, values, np.inf), axis=0)
        vmax = np.max(np.where(at_latest, values, -np.inf), axis=0)
        conflicting = has_value & (n_at_latest >= 2) & (vmax > vmin)

        first_index = np.argmax(at_latest, axis=0)
        chosen = np.choose(first_index, values)
        lat = np.where(has_value & ~conflicting, chosen, np.nan)
        status = np.where(conflicting, _CONFLICT,
                          np.where(has_value, _OK, _MISSING))

        source = np.full(spatial_shape, "", dtype=object)
        for cell in np.ndindex(spatial_shape):
            candidate_ids = [
                record_ids[record_pos]
                for record_pos in np.where(at_latest[(slice(None),) + cell])[0]
            ]
            if candidate_ids:
                source[cell] = "|".join(candidate_ids)
        return self._spatial(lat), self._spatial(status), self._spatial(source)

    def _spatial(self, array):
        return DataArray(array, dims=self.grid_dims,
                         coords={dim: self.evidence[dim] for dim in self.grid_dims})

    def as_of(self, as_of, time_index):
        """Stack one :meth:`snapshot` per temperature date.

        Parameters
        ----------
        as_of: dict, pandas.Series, date-like or None
            As-of date for each temperature label.  ``None`` uses each
            temperature date as its own as-of date; a scalar applies one date to
            every cell-day; a mapping or series is aligned on ``time_index``.
        time_index: pandas.DatetimeIndex
            The temperature dates to resolve.
        """
        time_index = pd.DatetimeIndex(time_index)
        dates = _as_of_series(as_of, time_index)
        lats, statuses, sources = [], [], []
        for date in time_index:
            lat, status, source = self.snapshot(dates.loc[date])
            lats.append(lat)
            statuses.append(status)
            sources.append(source)
        dims = (_TIME,) + self.grid_dims
        coords = {_TIME: time_index, **{
            dim: self.evidence[dim] for dim in self.grid_dims}}
        lat = DataArray(np.stack([a.values for a in lats]), dims=dims, coords=coords)
        status = DataArray(np.stack([a.values for a in statuses]),
                           dims=dims, coords=coords)
        source = DataArray(np.stack([a.values for a in sources]),
                           dims=dims, coords=coords)
        return lat, status, source


def _as_of_series(as_of, time_index):
    if as_of is None:
        return pd.Series(time_index, index=time_index)
    if isinstance(as_of, pd.Series):
        return as_of.reindex(time_index)
    if isinstance(as_of, dict):
        return pd.Series(
            pd.to_datetime([as_of.get(date, date) for date in time_index]),
            index=time_index,
        )
    return pd.Series(pd.Timestamp(as_of), index=time_index)


def oudin_cell_days(tmean, lat_deg, k1=100, k2=5, clip_zero=True, compute_mask=None):
    """Run Oudin independently for every confirmed cell-day.

    Each cell receives the exact temperature and the exact latitude [deg] that
    were signed for that date through an individual scalar call to
    :func:`pyet.oudin`.  Cell-days without a finite latitude (missing or
    conflicting evidence) remain ``NaN``; nothing is filled by broadcasting.

    Parameters
    ----------
    tmean: xarray.DataArray
        Average daily temperature [deg C] with ``time`` first followed by the
        spatial grid dimensions.
    lat_deg: xarray.DataArray
        Latitude [deg] aligned to ``tmean``; ``NaN`` marks unusable evidence.
    k1, k2, clip_zero:
        Forwarded to :func:`pyet.oudin`.
    compute_mask: xarray.DataArray, optional
        Boolean array on the same grid.  When supplied, only ``True`` cell-days
        are evaluated; the rest are returned as ``NaN`` so a caller can merge
        them with an earlier report.
    """
    _validate_grid(tmean, lat_deg)
    t_index = pd.DatetimeIndex(tmean[_TIME].values)
    temperature = np.asarray(tmean.values, dtype=float)
    latitude = np.asarray(lat_deg.values, dtype=float)
    if compute_mask is None:
        mask = np.ones(temperature.shape, dtype=bool)
    else:
        _validate_grid(tmean, compute_mask)
        mask = np.asarray(compute_mask.values, dtype=bool)

    out = np.full(temperature.shape, np.nan)
    for time_pos, date in enumerate(t_index):
        for cell in product(*(range(size) for size in temperature.shape[1:])):
            if not mask[(time_pos,) + cell]:
                continue
            cell_lat = latitude[(time_pos,) + cell]
            cell_temp = temperature[(time_pos,) + cell]
            if not np.isfinite(cell_lat) or not np.isfinite(cell_temp):
                continue
            series = pd.Series([cell_temp], index=pd.DatetimeIndex([date]))
            out[(time_pos,) + cell] = float(
                oudin(series, float(deg_to_rad(cell_lat)), k1=k1, k2=k2,
                      clip_zero=clip_zero).iloc[0]
            )
    return DataArray(out, dims=tmean.dims, coords=tmean.coords, name="Oudin")


def weighted_monthly(pet, weights=None):
    """Aggregate cell-day Oudin values into weighted monthly indicators.

    The regional denominator counts only the cell-days that actually carry a
    result and a weight; ``NaN`` cell-days are skipped rather than treated as
    zero or filled by broadcasting.

    Parameters
    ----------
    pet: xarray.DataArray
        Daily Oudin output with ``NaN`` for unresolved cell-days.
    weights: xarray.DataArray, optional
        Spatial weights on the grid dimensions.  Defaults to unit weights, so
        the denominator becomes the number of valid cell-days.

    Returns
    -------
    xarray.Dataset
        ``numerator`` (sum of weighted PET), ``denominator`` (sum of weights for
        valid cell-days) and ``weighted_pet`` (their ratio), one value per
        calendar month.
    """
    valid = pet.notnull()
    spatial_dims = tuple(dim for dim in pet.dims if dim != _TIME)
    if weights is None:
        weight = DataArray(
            np.ones([pet.sizes[dim] for dim in spatial_dims]),
            dims=spatial_dims,
            coords={dim: pet[dim] for dim in spatial_dims},
        )
    else:
        weight = weights
    weight = weight.broadcast_like(pet).where(valid)
    numerator = (pet * weight).sum(spatial_dims).resample({_TIME: "MS"}).sum()
    denominator = weight.sum(spatial_dims).resample({_TIME: "MS"}).sum()
    weighted_pet = numerator / denominator
    return Dataset(
        {"numerator": numerator, "denominator": denominator,
         "weighted_pet": weighted_pet}
    )


class OudinReport:
    """A retained snapshot of one signed Oudin run and its station evidence."""

    def __init__(self, name, as_of, lat_deg, status, source, pet, monthly):
        self.name = name
        self.as_of = as_of
        self.lat_deg = lat_deg
        self.status = status
        self.source = source
        self.pet = pet
        self.monthly = monthly

    def cell_evidence(self, time_label, **cell):
        """Return the traceable station evidence behind one cell-day."""
        selector = {_TIME: pd.Timestamp(time_label), **cell}
        pet_value = float(self.pet.sel(selector).values)
        return {
            "status": str(self.status.sel(selector).values),
            "source": str(self.source.sel(selector).values),
            "lat_deg": float(self.lat_deg.sel(selector).values),
            "pet": pet_value if np.isfinite(pet_value) else np.nan,
        }


class VersionedOudin:
    """Coordinate signed temperature and latitude versions into Oudin reports.

    Parameters
    ----------
    tmean: xarray.DataArray
        Signed daily temperature grid with ``time`` first.
    catalog: LatitudeCatalog
        Versioned station latitudes in degrees.
    weights: xarray.DataArray, optional
        Spatial weights for the regional monthly aggregation.
    k1, k2, clip_zero:
        Forwarded to :func:`pyet.oudin`.
    """

    def __init__(self, tmean, catalog, weights=None, k1=100, k2=5,
                 clip_zero=True):
        if not isinstance(catalog, LatitudeCatalog):
            raise TypeError("catalog must be a LatitudeCatalog")
        _validate_grid_dims(tmean, catalog)
        if weights is not None:
            _validate_spatial(tmean, weights)
        self.tmean = tmean
        self.catalog = catalog
        self.weights = weights
        self.k1 = k1
        self.k2 = k2
        self.clip_zero = clip_zero
        self._reports = {}

    @property
    def reports(self):
        """Names of the reports that can still be retrieved."""
        return tuple(self._reports)

    def get_report(self, name):
        return self._reports[name]

    def run(self, as_of, name):
        """Compute a fresh report for the signed temperatures and catalogue."""
        lat, status, source = self._align(
            self.catalog.as_of(as_of, pd.DatetimeIndex(self.tmean[_TIME].values)))
        pet = oudin_cell_days(
            self.tmean, lat, k1=self.k1, k2=self.k2, clip_zero=self.clip_zero)
        monthly = weighted_monthly(pet, self.weights)
        report = OudinReport(name, as_of, lat, status, source, pet, monthly)
        self._reports[name] = report
        return report

    def recompute(self, previous_name, as_of, name):
        """Recompute only cell-days whose evidence changed since a report.

        Unchanged cell-days keep their prior Oudin value; affected cell-days are
        re-evaluated and the regional monthly numerator and denominator are
        rebuilt from the resulting grid.  The previous report stays available.
        """
        previous = self._reports[previous_name]
        lat, status, source = self._align(
            self.catalog.as_of(as_of, pd.DatetimeIndex(self.tmean[_TIME].values)))
        affected = (source != previous.source) | (status != previous.status)
        fresh = oudin_cell_days(
            self.tmean, lat, k1=self.k1, k2=self.k2,
            clip_zero=self.clip_zero, compute_mask=affected)
        pet = previous.pet.where(~affected, fresh)
        monthly = weighted_monthly(pet, self.weights)
        report = OudinReport(name, as_of, lat, status, source, pet, monthly)
        self._reports[name] = report
        return report

    def _align(self, arrays):
        """Reorder catalogue arrays onto the temperature's axis/label order."""
        return tuple(
            array.transpose(*self.tmean.dims).reindex_like(self.tmean)
            for array in arrays
        )


def _validate_grid(reference, candidate):
    if not isinstance(candidate, DataArray):
        raise TypeError("inputs must be xarray.DataArray instances")
    if reference.dims != candidate.dims:
        raise ValueError(
            f"dimension mismatch: {reference.dims} vs {candidate.dims}")
    for dim in reference.dims:
        if not reference[dim].to_index().equals(candidate[dim].to_index()):
            raise ValueError(f"coordinate labels for {dim!r} do not align")


def _validate_grid_dims(tmean, catalog):
    grid_dims = tuple(dim for dim in tmean.dims if dim != _TIME)
    if tmean.dims[0] != _TIME:
        raise ValueError("tmean must have 'time' as its first dimension")
    if set(grid_dims) != set(catalog.grid_dims):
        raise ValueError(
            f"temperature grid {grid_dims} does not match catalogue grid "
            f"{catalog.grid_dims}")
    for dim in grid_dims:
        if not np.array_equal(
            np.sort(tmean[dim].to_index()), np.sort(catalog.evidence[dim].to_index())
        ):
            raise ValueError(f"grid labels for {dim!r} do not align")


def _validate_spatial(tmean, weights):
    grid_dims = tuple(dim for dim in tmean.dims if dim != _TIME)
    if weights.dims != grid_dims:
        raise ValueError("weights must share the spatial dimensions of tmean")
    for dim in grid_dims:
        if not weights[dim].to_index().equals(tmean[dim].to_index()):
            raise ValueError(f"weight labels for {dim!r} do not align")
