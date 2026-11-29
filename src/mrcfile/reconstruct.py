# Copyright (c) 2026, Science and Technology Facilities Council
# This software is distributed under a BSD licence. See LICENSE.txt.
"""
reconstruct
-----------

Reconstruction of a real-space calibration volume from a collection of
undersampled MRC mode 4 (complex) spectra.

Each input spectrum is the unnormalised forward DFT of a sequence sampled on a
coarse grid: on every physical axis the device takes every ``stride``-th sample
of the target grid, starting at ``offset`` (measured from the target origin and
wrapping around the target axis length). Sampling a length-``N`` grid with
stride ``s`` (which must divide ``N``) yields a length-``M = N / s`` sequence,
and DFT bin ``l`` of that sequence aliases the target bins
``l, l + M, ..., l + (s - 1) M``::

    s * Y[l] = sum_q X[l + q * M] * exp(2 * pi * i * (l + q * M) * offset / N)

Spectra taken at different offsets are independent observations of the same
target bins, because the offset changes the phase weights. Repeated
transmissions of the same acquisition (identical strides, offsets and bin)
carry the same equation and are only counted once.

A real target volume obeys full Hermitian symmetry,
``X[k] = conj(X[-k])`` (negating every axis modulo its length). Frequency bins
therefore fall into conjugate orbits: a general orbit holds one complex
unknown and a self-conjugate orbit (every component is zero or a Nyquist bin)
holds one real unknown. Observations split into small, mutually independent
frequency bands (the connected alias groups of the coarse bins). Each band is
solved as a small real linear system, so memory use scales with the number of
received coefficients rather than with the square of the target voxel count.

"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np

# Physical axis numbers used in the MRC mapc / mapr / maps header fields.
_X = 1
_Y = 2
_Z = 3
_PHYSICAL_AXES = (_X, _Y, _Z)
# Per-axis inclusive ``(low, high)`` coarse bin range, or None for the whole axis.
_AxisRange = tuple[int, int] | None
_AxisRanges = tuple[_AxisRange, _AxisRange, _AxisRange]


@dataclass(frozen=True)
class TargetGrid:
    """Definition of the fine (target) grid on which the real volume lives.

    Args:
        shape: Target grid size ``(nx, ny, nz)`` along physical axes X, Y, Z.
        voxel_size: Voxel size as a single value or an ``(x, y, z)`` tuple, in
            angstroms.
        origin: Target origin ``(nxstart, nystart, nzstart)`` in voxels,
            measured from the target grid origin.
    """

    shape: tuple[int, int, int]
    voxel_size: float | tuple[float, float, float] = 1.0
    origin: tuple[int, int, int] = (0, 0, 0)


@dataclass(frozen=True)
class SpectrumObservation:
    """One received coarse spectrum (a single MRC mode 4 volume).

    Per-axis metadata is given in physical axis order ``(X, Y, Z)``. The
    coefficient array keeps its file storage order; ``axis_map`` records which
    physical axis each storage axis corresponds to, as the MRC header's
    ``mapc``, ``mapr`` and ``maps`` values (1 = X, 2 = Y, 3 = Z), given here in
    storage order ``(section, row, column)``.

    Args:
        source: Label identifying the source volume, used in conflict reports.
        coefficients: Complex DFT coefficients in file storage order. Its shape
            must match the target shape divided by the strides.
        strides: Integer sampling step along each physical axis. Each value
            must divide the corresponding target axis length.
        offsets: First sampled position along each physical axis, measured from
            the target origin (positions wrap modulo the target axis length).
        zero_indices: Storage position of the zero-frequency bin along each
            storage axis of ``coefficients``, in storage order
            ``(section, row, column)``.
        frequency_ranges: Optional inclusive ``(low, high)`` coarse bin ranges
            actually received along each physical axis; :data:`None` means the
            whole axis was received.
        axis_map: Physical axis number for each storage axis
            ``(section, row, column)``.
    """

    source: str
    coefficients: np.ndarray
    strides: tuple[int, int, int]
    offsets: tuple[int, int, int]
    zero_indices: tuple[int, int, int]
    frequency_ranges: _AxisRanges | None = None
    axis_map: tuple[int, int, int] = (_Z, _Y, _X)

    @classmethod
    def from_mrc(
        cls,
        name: str | os.PathLike[str],
        strides: tuple[int, int, int],
        offsets: tuple[int, int, int],
        zero_indices: tuple[int, int, int],
        *,
        frequency_ranges: _AxisRanges | None = None,
        source: str | None = None,
    ) -> "SpectrumObservation":
        """Read a mode 4 spectrum from an MRC file.

        The axis mapping is taken from the file header's ``mapc``, ``mapr`` and
        ``maps`` fields. See the class docstring for the meaning of the other
        arguments. ``zero_indices`` is given in storage order
        ``(section, row, column)``.
        """
        from .load_functions import open as mrc_open

        with mrc_open(name, mode="r") as mrc:
            if mrc.header is None or mrc.data is None:
                raise ValueError(f"Could not read spectrum data from '{name}'")
            if not np.issubdtype(mrc.data.dtype, np.complexfloating):
                raise ValueError(
                    f"Spectrum file '{name}' does not contain complex (mode 4) data"
                )
            coefficients = np.array(mrc.data, copy=True)
            axis_map = (
                int(mrc.header.maps),
                int(mrc.header.mapr),
                int(mrc.header.mapc),
            )
        return cls(
            source=source if source is not None else os.fspath(name),
            coefficients=coefficients,
            strides=strides,
            offsets=offsets,
            zero_indices=zero_indices,
            frequency_ranges=frequency_ranges,
            axis_map=axis_map,
        )


@dataclass(frozen=True)
class Conflict:
    """A received coefficient that no single real volume in the band can satisfy.

    Attributes:
        source: Source volume of the offending observation.
        array_location: ``(storage index, physical coarse bin)`` of the
            coefficient within the source volume.
        target_frequencies: Independent (conjugate-orbit) target frequency bins
            involved in the band.
        observed: Coefficient value that was received.
        predicted: Coefficient value predicted from the best-fitting volume.
        absolute_error: Magnitude of the discrepancy.
        conflicting_sources: All sources contributing observations to the same
            band, so the observations that cannot hold simultaneously can be
            traced.
    """

    source: str
    array_location: tuple[tuple[int, ...], tuple[int, int, int]]
    target_frequencies: tuple[tuple[int, int, int], ...]
    observed: complex
    predicted: complex
    absolute_error: float
    conflicting_sources: tuple[str, ...]


@dataclass(frozen=True)
class ReconstructionResult:
    """Outcome of a reconstruction attempt.

    Attributes:
        complete: :data:`True` if every independent target frequency orbit is
            constrained by at least one observation.
        consistent: :data:`True` if every observation is satisfied by a single
            real-space volume within the requested coefficient tolerance.
        free_frequencies: Independent target frequency bins that still have
            degrees of freedom, in physical axis order. Empty when complete.
        conflicts: Observations that cannot be reconciled; empty when
            consistent.
        target_grid: The target grid definition used for the reconstruction.
    """

    complete: bool
    consistent: bool
    free_frequencies: tuple[tuple[int, int, int], ...]
    conflicts: tuple[Conflict, ...]
    target_grid: TargetGrid
    _spectrum: dict[tuple[int, int, int], complex] = field(default_factory=dict)
    _tolerance: float = 0.0

    @property
    def usable(self) -> bool:
        """:data:`True` if an unambiguous real-space volume can be written."""
        return self.complete and self.consistent

    def real_volume(self) -> np.ndarray:
        """Return the reconstructed real-space volume as a float32 array.

        Raises:
            ValueError: If the observations are incomplete or inconsistent.
        """
        if not self.consistent:
            raise ValueError(
                "Cannot reconstruct: the spectra contain conflicting observations"
            )
        if not self.complete:
            raise ValueError(
                "Cannot reconstruct: insufficient frequency bins; "
                f"{len(self.free_frequencies)} target bins still have freedom"
            )
        return _build_real_volume(self._spectrum, self.target_grid, self._tolerance)

    def write_mrc(
        self, name: str | os.PathLike[str], *, overwrite: bool = False
    ) -> None:
        """Write the reconstructed volume as a real-valued MRC file.

        The file uses the target grid dimensions, voxel size and origin, and can
        be reopened with :func:`mrcfile.open`.

        Raises:
            ValueError: If the observations are incomplete or inconsistent.
        """
        from .load_functions import new as new_mrc

        data = self.real_volume()
        # The reconstruction is indexed in physical (X, Y, Z) order, but MRC
        # stores sections (Z) first, then rows (Y) and columns (X).
        storage_data = np.transpose(data, (2, 1, 0))
        with new_mrc(name, overwrite=overwrite) as mrc:
            mrc.set_data(storage_data)
            mrc.voxel_size = self.target_grid.voxel_size
            mrc.nstart = self.target_grid.origin


def reconstruct_real_volume(
    target_grid: TargetGrid,
    observations: Sequence[SpectrumObservation],
    *,
    tolerance: float = 1e-6,
) -> ReconstructionResult:
    """Attempt to reconstruct a real calibration volume from coarse spectra.

    The function never raises for missing bins or contradictory data; it
    returns a :class:`ReconstructionResult` describing exactly which target
    frequencies remain free or which observations conflict. A real MRC volume
    is only available through the result when the observations are both
    complete and mutually consistent within ``tolerance``.

    Args:
        target_grid: The fine grid the volume is defined on.
        observations: The received coarse spectra.
        tolerance: Maximum permitted absolute error between each received
            coefficient and the coefficient implied by the fitted real volume.

    Returns:
        A :class:`ReconstructionResult` with the status of every target bin and
        every observation.
    """
    if tolerance < 0:
        raise ValueError("tolerance must be non-negative")
    equations = _collect_equations(target_grid, observations, tolerance)
    bands = _group_bands(equations, target_grid.shape)
    spectrum: dict[tuple[int, int, int], complex] = {}
    free_frequencies: set[tuple[int, int, int]] = set()
    conflicts: list[Conflict] = []
    for unknowns, band_equations in bands:
        band_result = _solve_band(unknowns, band_equations, target_grid, tolerance)
        spectrum.update(band_result.values)
        free_frequencies.update(band_result.free)
        conflicts.extend(band_result.conflicts)
    free_frequencies.update(_missing_orbits(target_grid.shape, spectrum))
    ordered_free = tuple(sorted(free_frequencies))
    return ReconstructionResult(
        complete=len(ordered_free) == 0,
        consistent=len(conflicts) == 0,
        free_frequencies=ordered_free,
        conflicts=tuple(conflicts),
        target_grid=target_grid,
        _spectrum=spectrum,
        _tolerance=tolerance,
    )


@dataclass(frozen=True)
class _Equation:
    """One independent complex linear equation on target frequency bins."""

    source: str
    array_location: tuple[int, ...]
    coarse_bin: tuple[int, int, int]
    target_bins: tuple[tuple[int, int, int], ...]
    phases: tuple[complex, ...]
    value: complex
    scale: int


@dataclass
class _BandResult:
    values: dict[tuple[int, int, int], complex]
    free: set[tuple[int, int, int]]
    conflicts: list[Conflict]


def _negate_bin(
    bin_: tuple[int, int, int], target_shape: tuple[int, int, int]
) -> tuple[int, int, int]:
    """Return the Hermitian partner bin, negating every axis modulo its length."""
    return tuple(  # type: ignore[return-value]
        (-component) % length
        for component, length in zip(bin_, target_shape)
    )


def _orbit(
    bin_: tuple[int, int, int], target_shape: tuple[int, int, int]
) -> tuple[int, int, int]:
    """Return the canonical representative of a conjugate-symmetry orbit."""
    return min(bin_, _negate_bin(bin_, target_shape))


def _is_self_conjugate(
    bin_: tuple[int, int, int], target_shape: tuple[int, int, int]
) -> bool:
    """Whether the orbit contains a single bin forced to be purely real."""
    return bin_ == _negate_bin(bin_, target_shape)


def _collect_equations(
    target_grid: TargetGrid,
    observations: Sequence[SpectrumObservation],
    tolerance: float,
) -> list[_Equation]:
    """Turn every received coefficient into a de-duplicated linear equation."""
    target_shape = target_grid.shape
    equations: list[_Equation] = []
    seen: dict[object, _Equation] = {}
    for observation in observations:
        physical_data = _to_physical_order(observation)
        coarse_shape = physical_data.shape
        for axis, (stride, axis_length, coarse_length) in enumerate(
            zip(observation.strides, target_shape, coarse_shape)
        ):
            if stride < 1 or axis_length % stride != 0:
                raise ValueError(
                    f"Stride {stride} on axis {axis} does not divide target"
                    f" length {axis_length}"
                )
            if coarse_length != axis_length // stride:
                raise ValueError(
                    f"Coefficient array length {coarse_length} on axis {axis} does not"
                    f" match target length {axis_length} / stride {stride}"
                )
        zero_physical = _zero_in_physical_order(observation)
        ranges = observation.frequency_ranges or (None, None, None)
        for physical_index in np.ndindex(coarse_shape):
            if not _in_ranges(physical_index, zero_physical, coarse_shape, ranges):
                continue
            coarse_bin = tuple(
                (index - zero_physical[axis]) % coarse_shape[axis]
                for axis, index in enumerate(physical_index)
            )
            target_bins, phases = _alias_target_bins(
                coarse_bin, observation.strides, observation.offsets, target_shape
            )
            scale = int(np.prod(observation.strides))
            raw_value = complex(physical_data[physical_index])
            signature = (observation.strides, observation.offsets, coarse_bin)
            storage_location = _physical_to_storage(
                physical_index, observation.axis_map
            )
            equation = _Equation(
                source=observation.source,
                array_location=storage_location,
                coarse_bin=coarse_bin,
                target_bins=target_bins,
                phases=phases,
                value=raw_value * scale,
                scale=scale,
            )
            previous = seen.get(signature)
            if previous is None:
                seen[signature] = equation
                equations.append(equation)
            elif abs(previous.value / previous.scale - raw_value) > tolerance:
                # A re-transmission that contradicts its first copy cannot be
                # ignored; keep it so the band solver reports a real conflict.
                equations.append(equation)
    if not equations:
        raise ValueError("At least one spectrum observation is required")
    return equations


def _alias_target_bins(
    coarse_bin: tuple[int, int, int],
    strides: tuple[int, int, int],
    offsets: tuple[int, int, int],
    target_shape: tuple[int, int, int],
) -> tuple[tuple[tuple[int, int, int], ...], tuple[complex, ...]]:
    """Expand a coarse bin into its aliased target bins and phase weights."""
    axis_terms: list[list[tuple[int, complex]]] = []
    for axis in range(3):
        length = target_shape[axis]
        stride = strides[axis]
        coarse_length = length // stride
        terms = []
        for q in range(stride):
            target_index = (coarse_bin[axis] + q * coarse_length) % length
            phase = np.exp(
                2j * np.pi * target_index * offsets[axis] / length
            )
            terms.append((target_index, complex(phase)))
        axis_terms.append(terms)
    target_bins: list[tuple[int, int, int]] = []
    phases: list[complex] = []
    for x_term, y_term, z_term in _cartesian(axis_terms):
        target_bins.append((x_term[0], y_term[0], z_term[0]))
        phases.append(x_term[1] * y_term[1] * z_term[1])
    return tuple(target_bins), tuple(phases)


def _cartesian(
    terms_per_axis: list[list[tuple[int, complex]]],
) -> list[tuple[tuple[int, complex], ...]]:
    """Yield the Cartesian product of per-axis (index, phase) terms."""
    products: list[tuple[tuple[int, complex], ...]] = [()]
    for axis_terms in terms_per_axis:
        products = [
            product + (term,)
            for product in products
            for term in axis_terms
        ]
    return products


def _group_bands(
    equations: list[_Equation], target_shape: tuple[int, int, int]
) -> list[tuple[set[tuple[int, int, int]], list[_Equation]]]:
    """Group equations into connected components sharing a conjugate orbit."""
    neighbours: dict[tuple[int, int, int], set[int]] = {}
    for equation_index, equation in enumerate(equations):
        for target_bin in equation.target_bins:
            neighbours.setdefault(_orbit(target_bin, target_shape), set()).add(
                equation_index
            )

    unseen = set(range(len(equations)))
    bands: list[tuple[set[tuple[int, int, int]], list[_Equation]]] = []
    while unseen:
        seed = unseen.pop()
        stack = [seed]
        band_equation_indices: list[int] = []
        unknowns: set[tuple[int, int, int]] = set()
        while stack:
            equation_index = stack.pop()
            band_equation_indices.append(equation_index)
            for target_bin in equations[equation_index].target_bins:
                canonical = _orbit(target_bin, target_shape)
                unknowns.add(canonical)
                for neighbour in neighbours[canonical]:
                    if neighbour in unseen:
                        unseen.discard(neighbour)
                        stack.append(neighbour)
        bands.append((unknowns, [equations[i] for i in band_equation_indices]))
    return bands


def _solve_band(
    unknowns: set[tuple[int, int, int]],
    equations: list[_Equation],
    target_grid: TargetGrid,
    tolerance: float,
) -> _BandResult:
    """Solve one small frequency band as a real linear least-squares system."""
    target_shape = target_grid.shape
    orbits = sorted(unknowns)
    real_orbits = [bin_ for bin_ in orbits if _is_self_conjugate(bin_, target_shape)]
    complex_orbits = [
        bin_ for bin_ in orbits if not _is_self_conjugate(bin_, target_shape)
    ]
    n_real = len(real_orbits)
    n_columns = n_real + 2 * len(complex_orbits)
    real_column = {bin_: i for i, bin_ in enumerate(real_orbits)}
    complex_column = {
        bin_: n_real + 2 * i for i, bin_ in enumerate(complex_orbits)
    }

    matrix_rows: list[np.ndarray] = []
    rhs: list[float] = []
    for equation in equations:
        real_row = np.zeros(n_columns)
        imag_row = np.zeros(n_columns)
        for target_bin, phase in zip(equation.target_bins, equation.phases):
            canonical = _orbit(target_bin, target_shape)
            wr, wi = phase.real, phase.imag
            if canonical in real_column:
                # A self-conjugate orbit has a single, purely real member, so the
                # bin always equals its canonical representative.
                column = real_column[canonical]
                real_row[column] += wr
                imag_row[column] += wi
            else:
                column = complex_column[canonical]
                a_col, b_col = column, column + 1
                if target_bin == canonical:
                    # w * (a + i b)
                    real_row[a_col] += wr
                    real_row[b_col] += -wi
                    imag_row[a_col] += wi
                    imag_row[b_col] += wr
                else:
                    # w * conj(a + i b) = w * (a - i b)
                    real_row[a_col] += wr
                    real_row[b_col] += wi
                    imag_row[a_col] += wi
                    imag_row[b_col] += -wr
        matrix_rows.extend([real_row, imag_row])
        rhs.extend([equation.value.real, equation.value.imag])

    matrix = np.asarray(matrix_rows, dtype=np.float64)
    rhs_array = np.asarray(rhs, dtype=np.float64)
    solution, _, rank, _ = np.linalg.lstsq(matrix, rhs_array, rcond=None)

    values = _band_values(solution, real_orbits, complex_orbits, n_real)
    free = _free_orbits(matrix, rank, real_orbits, complex_orbits, n_real)
    conflicts = _band_conflicts(
        equations, matrix @ solution, orbits, tolerance
    )
    return _BandResult(values=values, free=free, conflicts=conflicts)


def _band_values(
    solution: np.ndarray,
    real_orbits: list[tuple[int, int, int]],
    complex_orbits: list[tuple[int, int, int]],
    n_real: int,
) -> dict[tuple[int, int, int], complex]:
    """Extract complex coefficient values from the real solution vector."""
    values: dict[tuple[int, int, int], complex] = {}
    for column, bin_ in enumerate(real_orbits):
        values[bin_] = complex(solution[column], 0.0)
    for i, bin_ in enumerate(complex_orbits):
        column = n_real + 2 * i
        values[bin_] = complex(solution[column], solution[column + 1])
    return values


def _free_orbits(
    matrix: np.ndarray,
    rank: int,
    real_orbits: list[tuple[int, int, int]],
    complex_orbits: list[tuple[int, int, int]],
    n_real: int,
) -> set[tuple[int, int, int]]:
    """Identify orbits with null-space freedom in the fitted band."""
    if rank >= matrix.shape[1]:
        return set()
    _, _, vh = np.linalg.svd(matrix, full_matrices=True)
    null_space = vh[rank:].T
    free: set[tuple[int, int, int]] = set()
    for column, bin_ in enumerate(real_orbits):
        if np.any(np.abs(null_space[column, :]) > 1e-10):
            free.add(bin_)
    for i, bin_ in enumerate(complex_orbits):
        columns = (n_real + 2 * i, n_real + 2 * i + 1)
        if np.any(np.abs(null_space[columns, :]) > 1e-10):
            free.add(bin_)
    return free


def _band_conflicts(
    equations: list[_Equation],
    predicted_vector: np.ndarray,
    orbits: list[tuple[int, int, int]],
    tolerance: float,
) -> list[Conflict]:
    """Build conflict records for equations exceeding the coefficient tolerance."""
    sources = tuple(dict.fromkeys(equation.source for equation in equations))
    target_frequencies = tuple(orbits)
    conflicts: list[Conflict] = []
    for row, equation in enumerate(equations):
        predicted = complex(predicted_vector[2 * row], predicted_vector[2 * row + 1])
        coefficient_error = abs(equation.value - predicted) / equation.scale
        if coefficient_error <= tolerance:
            continue
        conflicts.append(
            Conflict(
                source=equation.source,
                array_location=(equation.array_location, equation.coarse_bin),
                target_frequencies=target_frequencies,
                observed=equation.value / equation.scale,
                predicted=predicted / equation.scale,
                absolute_error=coefficient_error,
                conflicting_sources=sources,
            )
        )
    return conflicts


def _all_orbits(
    target_shape: tuple[int, int, int],
) -> set[tuple[int, int, int]]:
    """Enumerate every independent conjugate orbit of the target grid."""
    nx, ny, nz = target_shape
    orbits: set[tuple[int, int, int]] = set()
    for kx in range(nx):
        for ky in range(ny):
            for kz in range(nz):
                orbits.add(_orbit((kx, ky, kz), target_shape))
    return orbits


def _missing_orbits(
    target_shape: tuple[int, int, int],
    spectrum: dict[tuple[int, int, int], complex],
) -> set[tuple[int, int, int]]:
    """List independent orbits never touched by any observation."""
    return _all_orbits(target_shape) - set(spectrum)


def _build_real_volume(
    spectrum: dict[tuple[int, int, int], complex],
    target_grid: TargetGrid,
    tolerance: float,
) -> np.ndarray:
    """Assemble the full spectrum and inverse-DFT it to a real float32 volume."""
    target_shape = target_grid.shape
    full_spectrum = np.zeros(target_shape, dtype=np.complex128)
    for bin_ in np.ndindex(target_shape):
        canonical = _orbit(bin_, target_shape)
        value = spectrum[canonical]
        if bin_ != canonical:
            value = np.conj(value)
        full_spectrum[bin_] = value
    volume = np.fft.ifftn(full_spectrum)
    imaginary = np.max(np.abs(volume.imag)) if volume.size else 0.0
    if imaginary > max(tolerance, 1e-8):
        raise ValueError(
            f"Reconstructed volume is not real (max imaginary part {imaginary})"
        )
    return np.ascontiguousarray(volume.real, dtype=np.float32)


def _to_physical_order(observation: SpectrumObservation) -> np.ndarray:
    """Transpose a stored coefficient array into physical (X, Y, Z) order.

    One- and two-dimensional thin spectra are promoted to three dimensions with
    singleton axes for the missing physical axes.
    """
    data = np.asarray(observation.coefficients)
    if data.ndim < 1 or data.ndim > 3:
        raise ValueError(
            f"Spectrum '{observation.source}' must be a 1-, 2- or 3-dimensional"
            f" complex array, got {data.ndim} dimensions"
        )
    if len(observation.axis_map) != data.ndim:
        raise ValueError(
            f"Spectrum '{observation.source}' has {data.ndim} dimensions but"
            f" axis_map lists {len(observation.axis_map)} axes"
        )
    present = set(observation.axis_map)
    permutation = [
        observation.axis_map.index(axis)
        for axis in _PHYSICAL_AXES
        if axis in present
    ]
    physical = np.transpose(data, permutation)
    for axis_index, axis in enumerate(_PHYSICAL_AXES):
        if axis not in present:
            physical = np.expand_dims(physical, axis_index)
    return physical


def _zero_in_physical_order(observation: SpectrumObservation) -> tuple[int, int, int]:
    """Locate the zero-frequency bin in physical (X, Y, Z) order."""
    data = np.asarray(observation.coefficients)
    if len(observation.zero_indices) != data.ndim:
        raise ValueError(
            f"Spectrum '{observation.source}' has {data.ndim} dimensions but"
            f" zero_indices lists {len(observation.zero_indices)} axes"
        )
    zero_by_axis = {
        axis: observation.zero_indices[storage_axis]
        for storage_axis, axis in enumerate(observation.axis_map)
    }
    return tuple(  # type: ignore[return-value]
        zero_by_axis.get(axis, 0) for axis in _PHYSICAL_AXES
    )


def _physical_to_storage(
    physical_index: tuple[int, int, int], axis_map: tuple[int, int, int]
) -> tuple[int, ...]:
    """Convert a physical (X, Y, Z) index tuple back to storage order."""
    return tuple(
        physical_index[_PHYSICAL_AXES.index(axis)] for axis in axis_map
    )


def _in_ranges(
    physical_index: tuple[int, int, int],
    zero_physical: tuple[int, int, int],
    coarse_shape: tuple[int, int, int],
    ranges: _AxisRanges,
) -> bool:
    """Check whether a stored bin lies inside the received frequency ranges."""
    for low_high, index, zero, length in zip(
        ranges, physical_index, zero_physical, coarse_shape
    ):
        if low_high is None:
            continue
        low, high = low_high
        coarse_bin = (index - zero) % length
        if not low <= coarse_bin <= high:
            return False
    return True
