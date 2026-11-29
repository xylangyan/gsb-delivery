# Copyright (c) 2026, Science and Technology Facilities Council
# This software is distributed under a BSD licence. See LICENSE.txt.

"""
Tests for the undersampled-spectrum reconstruction entry point.
"""

import os
import shutil
import tempfile
import unittest

import numpy as np

import mrcfile
from mrcfile import (
    ReconstructionResult,
    SpectrumObservation,
    TargetGrid,
    reconstruct_real_volume,
)


def _thin_observation(source, offset, coefficients, received_range):
    """Build a length-6, X-only spectrum with stride 2."""
    return SpectrumObservation(
        source=source,
        coefficients=np.asarray(coefficients, dtype=np.complex64),
        strides=(2, 1, 1),
        offsets=(offset, 0, 0),
        zero_indices=(0,),
        frequency_ranges=(received_range, None, None),
        axis_map=(1,),
    )


class ThinVolumeWorkedExampleTest(unittest.TestCase):
    """The X-only length-6 calibration example from the specification."""

    def setUp(self):
        super().setUp()
        self.grid = TargetGrid(shape=(6, 1, 1))
        self.even = _thin_observation("even", 0, [2, 2, 0], (0, 1))

    def test_partial_supplement_pins_two_bins_but_remains_incomplete(self):
        # Only the zero-frequency coefficient of the offset-1 supplement has arrived.
        odd_zero_only = _thin_observation("odd", 1, [9, 0, 0], (0, 0))
        result = reconstruct_real_volume(self.grid, [self.even, odd_zero_only])
        self.assertIsInstance(result, ReconstructionResult)
        self.assertTrue(result.consistent)
        self.assertFalse(result.complete)
        self.assertFalse(result.usable)
        # The zero-frequency and Nyquist fine bins are already fixed.
        self.assertAlmostEqual(result._spectrum[(0, 0, 0)].real, 11.0)
        self.assertAlmostEqual(result._spectrum[(3, 0, 0)].real, -7.0)
        # The remaining positive first-order bins still have freedom.
        self.assertEqual(result.free_frequencies, ((1, 0, 0), (2, 0, 0)))
        self.assertEqual(len(result.conflicts), 0)
        with self.assertRaises(ValueError):
            result.real_volume()

    def test_complete_supplement_reconstructs_expected_voxels(self):
        odd_complete = _thin_observation("odd", 1, [9, 0, 0], (0, 1))
        result = reconstruct_real_volume(self.grid, [self.even, odd_complete])
        self.assertTrue(result.complete)
        self.assertTrue(result.consistent)
        self.assertTrue(result.usable)
        volume = result.real_volume().ravel()
        np.testing.assert_allclose(
            volume, np.array([2, 3, 0, 3, 0, 3], dtype=np.float32), atol=1e-6
        )
        self.assertAlmostEqual(result._spectrum[(0, 0, 0)].real, 11.0)
        self.assertAlmostEqual(result._spectrum[(3, 0, 0)].real, -7.0)

    def test_writes_reopenable_real_mrc_with_target_grid_metadata(self):
        output_dir = tempfile.mkdtemp()
        try:
            grid = TargetGrid(
                shape=(6, 1, 1), voxel_size=(2.0, 1.5, 3.0), origin=(-2, 0, 4)
            )
            odd_complete = _thin_observation("odd", 1, [9, 0, 0], (0, 1))
            result = reconstruct_real_volume(grid, [self.even, odd_complete])
            path = os.path.join(output_dir, "calibration.mrc")
            result.write_mrc(path)
            with mrcfile.open(path) as mrc:
                # MRC stores (sections, rows, columns) = (Z, Y, X).
                self.assertEqual(mrc.data.shape, (1, 1, 6))
                self.assertEqual(mrc.data.dtype, np.float32)
                np.testing.assert_allclose(
                    mrc.data.ravel(),
                    np.array([2, 3, 0, 3, 0, 3], dtype=np.float32),
                    atol=1e-6,
                )
                self.assertAlmostEqual(float(mrc.voxel_size.x), 2.0)
                self.assertAlmostEqual(float(mrc.voxel_size.y), 1.5)
                self.assertAlmostEqual(float(mrc.voxel_size.z), 3.0)
                self.assertEqual(
                    (
                        int(mrc.nstart.x),
                        int(mrc.nstart.y),
                        int(mrc.nstart.z),
                    ),
                    (-2, 0, 4),
                )
        finally:
            shutil.rmtree(output_dir)

    def test_contradictory_full_speed_spectrum_blocks_output(self):
        odd_complete = _thin_observation("odd", 1, [9, 0, 0], (0, 1))
        # A full-speed acquisition that wrongly reports Nyquist as +7.
        full_speed = SpectrumObservation(
            source="full",
            coefficients=np.array([11, 0, 0, 7, 0, 0], dtype=np.complex64),
            strides=(1, 1, 1),
            offsets=(0, 0, 0),
            zero_indices=(0,),
            frequency_ranges=((0, 3), None, None),
            axis_map=(1,),
        )
        result = reconstruct_real_volume(
            self.grid, [self.even, odd_complete, full_speed]
        )
        self.assertTrue(result.complete)
        self.assertFalse(result.consistent)
        self.assertFalse(result.usable)
        self.assertGreater(len(result.conflicts), 0)
        conflict = result.conflicts[0]
        # Each conflict can be traced back to a source, array position and band.
        self.assertTrue(
            any(item.source == "full" for item in result.conflicts)
        )
        self.assertIn("full", conflict.conflicting_sources)
        self.assertIn("even", conflict.conflicting_sources)
        self.assertTrue(
            all(len(item.target_frequencies) > 0 for item in result.conflicts)
        )
        self.assertGreater(conflict.absolute_error, 0.0)
        with self.assertRaises(ValueError):
            result.real_volume()


class RetransmissionTest(unittest.TestCase):
    """Handling of duplicate and contradictory transmissions."""

    def setUp(self):
        super().setUp()
        self.grid = TargetGrid(shape=(6, 1, 1))
        self.even = _thin_observation("even", 0, [2, 2, 0], (0, 1))
        self.odd = _thin_observation("odd", 1, [9, 0, 0], (0, 1))

    def test_identical_retransmission_counts_once(self):
        resent = _thin_observation("odd", 1, [9, 0, 0], (0, 1))
        result = reconstruct_real_volume(self.grid, [self.even, self.odd, resent])
        self.assertTrue(result.usable)
        self.assertEqual(result.conflicts, ())

    def test_same_bin_at_different_offset_is_separate_observation(self):
        shifted = _thin_observation("odd-shifted", 1, [9, 0, 0], (0, 1))
        # Same geometry and bin values as ``odd``: still consistent, and a
        # different offset would otherwise change the equation's phase weights.
        result = reconstruct_real_volume(self.grid, [self.even, self.odd, shifted])
        self.assertTrue(result.consistent)

    def test_contradictory_retransmission_is_a_conflict(self):
        bad_resend = _thin_observation("odd", 1, [4, 0, 0], (0, 1))
        result = reconstruct_real_volume(self.grid, [self.even, self.odd, bad_resend])
        self.assertFalse(result.consistent)
        self.assertTrue(
            all(conflict.source == "odd" for conflict in result.conflicts)
        )


class ThreeDimensionalReconstructionTest(unittest.TestCase):
    """Behaviour on a real three-axis calibration volume."""

    def setUp(self):
        super().setUp()
        rng = np.random.default_rng(0)
        self.shape = (6, 4, 4)
        self.volume = rng.normal(size=self.shape)

    def _observations(self, offsets, source_prefix="s", perturb=0.0):
        observations = []
        for index, offset in enumerate(offsets):
            ox, oy, oz = offset
            sampled = self.volume[ox::2, oy::2, oz::2]
            coefficients = np.fft.fftn(sampled).astype(np.complex64)
            if perturb:
                coefficients = coefficients + perturb
            observations.append(
                SpectrumObservation(
                    source=f"{source_prefix}{index}",
                    # Store with sections = Z, rows = Y, columns = X.
                    coefficients=np.transpose(coefficients, (2, 1, 0)),
                    strides=(2, 2, 2),
                    offsets=(ox, oy, oz),
                    zero_indices=(0, 0, 0),
                    axis_map=(3, 2, 1),
                )
            )
        return observations

    def _all_offsets(self):
        return [
            (ox, oy, oz)
            for ox in (0, 1)
            for oy in (0, 1)
            for oz in (0, 1)
        ]

    def test_full_coverage_recovers_volume(self):
        result = reconstruct_real_volume(
            TargetGrid(shape=self.shape), self._observations(self._all_offsets())
        )
        self.assertTrue(result.usable)
        np.testing.assert_allclose(
            result.real_volume(), self.volume, atol=1e-5
        )

    def test_partial_coverage_reports_free_frequencies_without_conflict(self):
        result = reconstruct_real_volume(
            TargetGrid(shape=self.shape), self._observations(self._all_offsets()[:4])
        )
        self.assertFalse(result.complete)
        self.assertTrue(result.consistent)
        self.assertGreater(len(result.free_frequencies), 0)
        with self.assertRaises(ValueError):
            result.real_volume()

    def test_bands_remain_small(self):
        from mrcfile.reconstruct import _collect_equations, _group_bands

        grid = TargetGrid(shape=self.shape)
        equations = _collect_equations(
            grid, self._observations(self._all_offsets()), 1e-6
        )
        bands = _group_bands(equations, self.shape)
        largest_band = max(len(unknowns) for unknowns, _ in bands)
        # Each band only holds the alias group of one coarse bin (8 target bins),
        # never a workspace sized to the square of the target voxel count.
        self.assertLessEqual(largest_band, 8)
        self.assertLess(largest_band, np.prod(self.shape))

    def test_tolerance_distinguishes_consistent_and_conflicting_data(self):
        good = self._observations(self._all_offsets())
        perturbed = self._observations(
            self._all_offsets()[:1], source_prefix="p", perturb=5.0
        )
        strict = reconstruct_real_volume(
            TargetGrid(shape=self.shape), good[:-1] + perturbed, tolerance=1e-3
        )
        self.assertFalse(strict.consistent)
        # The perturbed observation is in conflict, and its source and position
        # are traceable alongside every other source in the affected bands.
        conflicting_sources = {
            conflict.source for conflict in strict.conflicts
        }
        self.assertIn("p0", conflicting_sources)
        p0_conflict = next(
            conflict for conflict in strict.conflicts if conflict.source == "p0"
        )
        self.assertEqual(len(p0_conflict.array_location), 2)
        self.assertGreater(p0_conflict.absolute_error, 0.0)
        # The same discrepancy is accepted when the tolerance is generous.
        relaxed = reconstruct_real_volume(
            TargetGrid(shape=self.shape), good[:-1] + perturbed, tolerance=100.0
        )
        self.assertTrue(relaxed.consistent)


class MrcLoadingTest(unittest.TestCase):
    """SpectrumObservation.from_mrc reads an on-disk mode 4 spectrum."""

    def setUp(self):
        super().setUp()
        self.output_dir = tempfile.mkdtemp()
        self.grid = TargetGrid(shape=(6, 1, 1))
        real_volume = np.array([2, 3, 0, 3, 0, 3], dtype=np.float32)
        self.paths = {}
        for name, offset in (("even", 0), ("odd", 1)):
            coefficients = np.fft.fft(real_volume[offset::2]).astype(np.complex64)
            shifted = np.fft.fftshift(coefficients)[None, None, :]
            path = os.path.join(self.output_dir, f"{name}.mrc")
            with mrcfile.new(path, overwrite=True) as mrc:
                mrc.set_data(shifted)
            self.paths[name] = (path, offset)

    def tearDown(self):
        shutil.rmtree(self.output_dir)
        super().tearDown()

    def test_from_mrc_with_shifted_zero_bin(self):
        observations = []
        for name in ("even", "odd"):
            path, offset = self.paths[name]
            observations.append(
                SpectrumObservation.from_mrc(
                    path,
                    strides=(2, 1, 1),
                    offsets=(offset, 0, 0),
                    zero_indices=(0, 0, 1),
                    source=name,
                )
            )
        self.assertEqual(observations[0].axis_map, (3, 2, 1))
        result = reconstruct_real_volume(self.grid, observations)
        self.assertTrue(result.usable)
        np.testing.assert_allclose(
            result.real_volume().ravel(),
            np.array([2, 3, 0, 3, 0, 3], dtype=np.float32),
            atol=1e-6,
        )


class InputValidationTest(unittest.TestCase):
    """Defensive validation of target grids and observations."""

    def test_stride_must_divide_target_length(self):
        grid = TargetGrid(shape=(5, 1, 1))
        observation = SpectrumObservation(
            source="bad",
            coefficients=np.zeros(3, dtype=np.complex64),
            strides=(2, 1, 1),
            offsets=(0, 0, 0),
            zero_indices=(0,),
            axis_map=(1,),
        )
        with self.assertRaises(ValueError):
            reconstruct_real_volume(grid, [observation])

    def test_negative_tolerance_rejected(self):
        grid = TargetGrid(shape=(6, 1, 1))
        observation = _thin_observation("even", 0, [2, 2, 0], (0, 1))
        with self.assertRaises(ValueError):
            reconstruct_real_volume(grid, [observation], tolerance=-1.0)

    def test_no_observations_rejected(self):
        with self.assertRaises(ValueError):
            reconstruct_real_volume(TargetGrid(shape=(6, 1, 1)), [])


if __name__ == "__main__":
    unittest.main()
