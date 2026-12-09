"""Native Kalman scoring of individual trajectories.

Every powered-on track has its own initial state and is scored on its own
raw observations.  Scoring never stacks or concatenates tracks: instead a
dedicated :class:`~pykalman.KalmanFilter` is built per (trajectory, noise
level) pair from the trajectory's template filter, replacing only

* ``observation_covariance`` with the covariance of the approved noise
  level, and
* the initial-state mean/covariance with the track's independent values,

and its native :meth:`~pykalman.KalmanFilter.loglikelihood` is returned
unchanged.  Consequently, for a single track without shared constraints,
the formal score is exactly the filter's native log-likelihood value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..standard import KalmanFilter
from ..utils import get_params
from ._models import CalibrationInput, NoiseLevel, Trajectory

__all__ = ["TrajectoryScorer", "TrackScore", "AcceptanceInspection"]


@dataclass(frozen=True)
class TrackScore:
    """The native log-likelihood of one track under one noise level."""

    trajectory_id: str
    level_name: str
    loglikelihood: float
    source: str = "native:pykalman.KalmanFilter.loglikelihood"


@dataclass(frozen=True)
class AcceptanceInspection:
    """Standalone inspection result for an acceptance archive track.

    Acceptance tracks never enter formal fitting or the joint objective;
    they only receive an independent, per-track check.
    """

    trajectory_id: str
    level_name: str
    loglikelihood: float
    standalone: bool = True
    source: str = "native:pykalman.KalmanFilter.loglikelihood"


def _build_filter(
    trajectory: Trajectory, level: NoiseLevel
) -> KalmanFilter:
    """Build the per-track filter for an approved noise level."""
    template = trajectory.base_filter
    if template is None:
        params: dict[str, object] = {}
    else:
        if not isinstance(template, KalmanFilter):
            raise TypeError(
                f"trajectory {trajectory.trajectory_id!r} base_filter must be a "
                f"KalmanFilter, got {type(template).__name__}"
            )
        params = get_params(template)

    params["observation_covariance"] = level.observation_covariance
    if trajectory.initial_state_mean is not None:
        params["initial_state_mean"] = trajectory.initial_state_mean
    if trajectory.initial_state_covariance is not None:
        params["initial_state_covariance"] = trajectory.initial_state_covariance
    return KalmanFilter(**params)


class TrajectoryScorer:
    """Compute and cache native log-likelihoods for a calibration input.

    The cache only ever holds scalar results for the trajectories handed to
    this scorer.  Reopening a ledger with ten times as much unrelated
    history therefore cannot grow the read set or the peak memory of the
    scoring pass.

    Parameters
    ----------
    calibration_input : CalibrationInput
        The validated levels, licenses, tickets and trajectories.
    cached : mapping, optional
        Previously persisted ``(trajectory_id, level_name) -> loglikelihood``
        values (for example from a reopened ledger).  Entries are reused
        without recomputation; nothing else from historical rounds is read.
    """

    def __init__(
        self,
        calibration_input: CalibrationInput,
        cached: Mapping[tuple[str, str], float] | None = None,
    ) -> None:
        self._input = calibration_input
        self._cache: dict[tuple[str, str], float] = dict(cached or {})

    def score(self, trajectory: Trajectory, level_name: str) -> TrackScore:
        """Return the native log-likelihood of a track under a level."""
        key = (trajectory.trajectory_id, level_name)
        if key not in self._cache:
            level = self._input.level(level_name)
            filt = _build_filter(trajectory, level)
            # Single track, independent initial state, raw observations:
            # the formal per-track number is the native Kalman value.
            value = float(filt.loglikelihood(trajectory.raw_observations))
            self._cache[key] = value
        return TrackScore(
            trajectory_id=trajectory.trajectory_id,
            level_name=level_name,
            loglikelihood=self._cache[key],
        )

    def score_matrix(
        self, trajectory_level_pairs
    ) -> dict[tuple[str, str], TrackScore]:
        """Score only the explicitly requested (track, level) pairs."""
        by_id = {traj.trajectory_id: traj for traj in self._input.trajectories}
        results: dict[tuple[str, str], TrackScore] = {}
        for trajectory_id, level_name in trajectory_level_pairs:
            results[(trajectory_id, level_name)] = self.score(
                by_id[trajectory_id], level_name
            )
        return results

    def inspect_acceptance(self) -> tuple[AcceptanceInspection, ...]:
        """Run standalone checks on acceptance archive tracks only."""
        inspections: list[AcceptanceInspection] = []
        for trajectory in self._input.acceptance_trajectories:
            track_score = self.score(trajectory, trajectory.selected_level)
            inspections.append(
                AcceptanceInspection(
                    trajectory_id=trajectory.trajectory_id,
                    level_name=track_score.level_name,
                    loglikelihood=track_score.loglikelihood,
                )
            )
        return tuple(inspections)

    def export_cache(self) -> dict[tuple[str, str], float]:
        """Return the scalar cache for ledger persistence."""
        return dict(self._cache)
