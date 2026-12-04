"""Tests for split-reel (multi-reel) EM fitting.

The headline scenario is the scalar line from the design note: two reels that
together form one four-time-point trajectory with missing reports, where the
split-reel fit must reproduce handing the whole valid time series to a single
:class:`pykalman.KalmanFilter`.
"""

import numpy as np
import pytest
from numpy.testing import assert_allclose

from ..standard import KalmanFilter
from ..split import (
    Boundary,
    Reel,
    WorkOrder,
    em_split_reels,
    make_work_order,
    smooth_split_reels,
)


def scalar_filter():
    return KalmanFilter(
        transition_matrices=[[1.0]],
        observation_matrices=[[1.0]],
        transition_covariance=[[1.0]],
        observation_covariance=[[0.0]],
        transition_offsets=[0.0],
        observation_offsets=[0.0],
        initial_state_mean=[0.0],
        initial_state_covariance=[[1.0]],
        em_vars=["transition_covariance"],
    )


def scalar_reels():
    first = np.ma.array([[0.0], [np.nan]], mask=[[False], [True]])
    second = np.ma.array([[np.nan], [2.0]], mask=[[True], [False]])
    return (
        Reel("R1", "L1", first, None),
        Reel("R2", "L1", second, None),
    )


def scalar_full_observations():
    return np.ma.array(
        [[0.0], [np.nan], [np.nan], [2.0]],
        mask=[[False], [True], [True], [False]],
    )


def collect(reels, attr):
    return np.concatenate([getattr(reel, attr) for reel in reels])


class TestScalarDesignScenario:
    def test_continuous_one_em_matches_spec(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", restart=False)])
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=1)

        reels = result.lines[0].reels
        means = collect(reels, "smoothed_state_means").ravel()
        variances = collect(reels, "smoothed_state_covariances").ravel()

        assert_allclose(means, [0.0, 2.0 / 3.0, 4.0 / 3.0, 2.0])
        assert_allclose(variances, [0.0, 2.0 / 3.0, 2.0 / 3.0, 0.0])

        boundary = result.boundaries[0]
        assert boundary.is_transition is True
        assert_allclose(boundary.cross_pairwise_covariance, [[1.0 / 3.0]])

        assert result.n_transitions == 3
        assert_allclose(result.transition_covariance, [[10.0 / 9.0]])
        contributions = [
            stat.expected_squared_residual[0, 0]
            for stat in result.transition_contributions
        ]
        assert_allclose(contributions, [10.0 / 9.0] * 3)

    def test_continuous_equals_single_string_em(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", restart=False)])
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=2)

        native = scalar_filter()
        native.em(scalar_full_observations(), n_iter=2)
        assert_allclose(
            result.transition_covariance,
            native.transition_covariance,
            atol=1e-12,
        )
        assert_allclose(
            [q[0, 0] for q in result.transition_covariance_history],
            [1.0, 10.0 / 9.0, native.transition_covariance[0, 0]],
            atol=1e-12,
        )

    def test_filter_and_smooth_match_native_at_fixed_q(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", restart=False)])
        lines = smooth_split_reels(work_order, scalar_filter(), [[1.0]])
        reels = lines[0].reels

        native = scalar_filter()
        native_means, native_covs = native.filter(scalar_full_observations())
        assert_allclose(collect(reels, "filtered_state_means"), native_means)
        assert_allclose(collect(reels, "filtered_state_covariances"), native_covs)
        native_means, native_covs = native.smooth(scalar_full_observations())
        assert_allclose(collect(reels, "smoothed_state_means"), native_means)
        assert_allclose(collect(reels, "smoothed_state_covariances"), native_covs)

    def test_second_iteration_boundary_uses_new_q(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", restart=False)])
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=2)
        new_q = result.transition_covariance_history[1]

        reference = KalmanFilter(
            transition_matrices=[[1.0]],
            observation_matrices=[[1.0]],
            transition_covariance=new_q,
            observation_covariance=[[0.0]],
            transition_offsets=[0.0],
            observation_offsets=[0.0],
            initial_state_mean=[0.0],
            initial_state_covariance=[[1.0]],
        )
        ref_means, ref_covs = reference.smooth(scalar_full_observations())
        reels = result.lines[0].reels
        assert_allclose(collect(reels, "smoothed_state_means"), ref_means)
        assert_allclose(collect(reels, "smoothed_state_covariances"), ref_covs)
        # The boundary gain/cross covariance is recomputed at the new Q.
        gain = np.dot(
            reels[0].filtered_state_covariances[-1],
            np.linalg.pinv(reels[1].predicted_state_covariances[0]),
        )
        expected_cross = np.dot(reels[1].smoothed_state_covariances[0], gain.T)
        assert_allclose(
            result.boundaries[0].cross_pairwise_covariance,
            expected_cross,
            atol=1e-12,
        )

    def test_restart_drops_cross_transition(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", restart=True)])
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=1)

        boundary = result.boundaries[0]
        assert boundary.is_transition is False
        assert_allclose(boundary.cross_pairwise_covariance, [[0.0]])

        # Each segment has exactly one within-reel transition.
        first, second = result.lines[0].reels
        assert_allclose(first.smoothed_state_means.ravel(), [0.0, 0.0])
        assert_allclose(first.smoothed_state_covariances.ravel(), [0.0, 1.0])
        assert_allclose(second.smoothed_state_means.ravel(), [1.0, 2.0])
        assert_allclose(second.smoothed_state_covariances.ravel(), [0.5, 0.0])

        contributions = [
            stat.expected_squared_residual[0, 0]
            for stat in result.transition_contributions
        ]
        assert_allclose(contributions, [1.0, 3.0 / 2.0])
        assert result.n_transitions == 2
        assert_allclose(result.transition_covariance, [[5.0 / 4.0]])

    def test_single_state_line_adds_no_transition(self):
        r1, r2 = scalar_reels()
        singleton = Reel("R3", "L2", np.ma.array([[5.0]], mask=[[False]]), None)
        work_order = make_work_order(
            [r1, r2, singleton],
            [
                Boundary("R1", "R2", restart=False),
                Boundary("R2", "R3", restart=True),
            ],
        )
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=1)
        # The four-point line still has three transitions; the singleton
        # contributes none.
        assert result.n_transitions == 3
        assert_allclose(result.transition_covariance, [[10.0 / 9.0]])
        singleton_line = next(line for line in result.lines if line.line_id == "L2")
        assert singleton_line.n_transitions == 0
        assert singleton_line.reels[0].transition_stats == []


class TestEquivalenceWithNative:
    @pytest.mark.parametrize("n_iter", [1, 3])
    def test_multidimensional_continuous_line(self, n_iter):
        rng = np.random.RandomState(7)
        n_timesteps = 9
        transition_matrix = np.array([[1.0, 0.2], [0.0, 1.0]])
        observation_matrix = np.eye(2)
        q0 = np.eye(2)
        observation_covariance = 0.5 * np.eye(2)
        transition_offset = np.array([0.1, -0.1])
        observations = np.ma.array(
            rng.randn(n_timesteps, 2),
            mask=np.zeros((n_timesteps, 2), dtype=bool),
        )
        observations.mask[1, :] = True
        observations.mask[5, 0] = True
        observations.mask[7, :] = True

        splits = [0, 3, 6, 9]
        reels = [
            Reel(
                "R%d" % k,
                "L",
                observations[splits[k] : splits[k + 1]],
                None,
            )
            for k in range(3)
        ]
        boundaries = [Boundary("R%d" % k, "R%d" % (k + 1), False) for k in range(2)]
        work_order = make_work_order(reels, boundaries)
        kf = KalmanFilter(
            transition_matrices=transition_matrix,
            observation_matrices=observation_matrix,
            transition_covariance=q0,
            observation_covariance=observation_covariance,
            transition_offsets=transition_offset,
            observation_offsets=np.zeros(2),
            initial_state_mean=np.zeros(2),
            initial_state_covariance=np.eye(2),
            em_vars=["transition_covariance"],
        )

        result = em_split_reels(work_order, kf, q0, n_iter=n_iter)
        native = KalmanFilter(
            transition_matrices=transition_matrix,
            observation_matrices=observation_matrix,
            transition_covariance=q0,
            observation_covariance=observation_covariance,
            transition_offsets=transition_offset,
            observation_offsets=np.zeros(2),
            initial_state_mean=np.zeros(2),
            initial_state_covariance=np.eye(2),
            em_vars=["transition_covariance"],
        )
        native.em(observations, n_iter=n_iter)
        assert_allclose(
            result.transition_covariance,
            native.transition_covariance,
            atol=1e-12,
        )
        assert result.n_transitions == n_timesteps - 1
        assert all(b.is_transition for b in result.boundaries)

        q_at_last_estep = result.transition_covariance_history[-2]
        reference = KalmanFilter(
            transition_matrices=transition_matrix,
            observation_matrices=observation_matrix,
            transition_covariance=q_at_last_estep,
            observation_covariance=observation_covariance,
            transition_offsets=transition_offset,
            observation_offsets=np.zeros(2),
            initial_state_mean=np.zeros(2),
            initial_state_covariance=np.eye(2),
        )
        ref_means, ref_covs = reference.smooth(observations)
        split_reels = [reel for line in result.lines for reel in line.reels]
        assert_allclose(
            collect(split_reels, "smoothed_state_means"),
            ref_means,
            atol=1e-12,
        )
        assert_allclose(
            collect(split_reels, "smoothed_state_covariances"),
            ref_covs,
            atol=1e-12,
        )

    def test_per_reel_transition_matrices(self):
        rng = np.random.RandomState(3)
        n_timesteps = 8
        a_first = np.array([[0.9]])
        a_second = np.array([[1.1]])
        q0 = np.array([[0.7]])
        observations = np.ma.array(
            rng.randn(n_timesteps, 1),
            mask=np.zeros((n_timesteps, 1), dtype=bool),
        )
        observations.mask[2] = True
        observations.mask[6] = True

        reels = [
            Reel("A", "L", observations[:4], {"transition_matrices": a_first}),
            Reel("B", "L", observations[4:], {"transition_matrices": a_second}),
        ]
        work_order = make_work_order(reels, [Boundary("A", "B", False)])
        kf = KalmanFilter(
            transition_matrices=a_first,
            observation_matrices=np.eye(1),
            transition_covariance=q0,
            observation_covariance=np.array([[0.3]]),
            transition_offsets=np.zeros(1),
            observation_offsets=np.zeros(1),
            initial_state_mean=np.zeros(1),
            initial_state_covariance=np.eye(1),
            em_vars=["transition_covariance"],
        )
        result = em_split_reels(work_order, kf, q0, n_iter=2)

        # The boundary transition belongs to the left (source) reel.
        per_step_a = np.zeros((n_timesteps - 1, 1, 1))
        per_step_a[:4] = a_first
        per_step_a[4:] = a_second
        native = KalmanFilter(
            transition_matrices=per_step_a,
            observation_matrices=np.eye(1),
            transition_covariance=q0,
            observation_covariance=np.array([[0.3]]),
            transition_offsets=np.zeros(1),
            observation_offsets=np.zeros(1),
            initial_state_mean=np.zeros(1),
            initial_state_covariance=np.eye(1),
            em_vars=["transition_covariance"],
        )
        native.em(observations, n_iter=2)
        assert_allclose(
            result.transition_covariance,
            native.transition_covariance,
            atol=1e-12,
        )


class TestWorkOrderValidation:
    def test_boundary_count_must_match_reels(self):
        r1, r2 = scalar_reels()
        with pytest.raises(ValueError):
            make_work_order([r1, r2], [])

    def test_continuation_requires_same_line(self):
        r1, _ = scalar_reels()
        other = Reel("R9", "OTHER", r1.observations, None)
        with pytest.raises(ValueError):
            make_work_order([r1, other], [Boundary("R1", "R9", False)])

    def test_reel_ids_must_be_unique(self):
        r1, _ = scalar_reels()
        duplicate = Reel("R1", "L1", r1.observations, None)
        with pytest.raises(ValueError):
            make_work_order([r1, duplicate], [Boundary("R1", "R1", False)])

    def test_non_finite_observations_rejected(self):
        bad = np.ma.array([[1.0], [np.inf]], mask=[[False], [False]])
        work_order = make_work_order([Reel("R1", "L1", bad, None)], [])
        with pytest.raises(ValueError):
            em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=1)

    def test_returns_work_order_namedtuple(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", False)])
        assert isinstance(work_order, WorkOrder)

    def test_zero_iterations_keeps_q_but_emits_boundaries(self):
        r1, r2 = scalar_reels()
        work_order = make_work_order([r1, r2], [Boundary("R1", "R2", False)])
        result = em_split_reels(work_order, scalar_filter(), [[1.0]], n_iter=0)
        assert_allclose(result.transition_covariance, [[1.0]])
        assert len(result.transition_covariance_history) == 1
        assert result.boundaries[0].is_transition is True
