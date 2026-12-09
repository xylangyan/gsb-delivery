"""Data records for ticket-constrained multi-batch calibration.

The vocabulary used here deliberately mirrors the calibration office
metaphor used by the surveying team:

* a :class:`NoiseLevel` is an approved observation-noise setting shared by
  every device inside one independently powered-on batch,
* a :class:`DeviceLicense` lists the noise levels one device is permitted to
  run,
* a :class:`Ticket` is a shared authorization naming the groups it covers and
  the simultaneous-use allowance of every noise level under it,
* a :class:`Trajectory` keeps one independently powered-on track together
  with the noise level the team selected while fitting it.

Records are immutable value objects.  Trajectory observations are stored
exactly as received: tracks are never concatenated, because joining tracks
from separate power-on sessions would give every track a shared initial
state and invalidate the formal Kalman model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence

import numpy as np

__all__ = [
    "NoiseLevel",
    "DeviceLicense",
    "Ticket",
    "Trajectory",
    "CalibrationInput",
]


@dataclass(frozen=True)
class NoiseLevel:
    """One approved observation-noise setting.

    Parameters
    ----------
    name : str
        Unique identifier of the noise level (the "setting").
    observation_covariance : array-like
        Observation covariance matrix fed to
        :class:`pykalman.KalmanFilter` as ``observation_covariance``.
    """

    name: str
    observation_covariance: np.ndarray

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "observation_covariance",
            np.asarray(self.observation_covariance, dtype=float),
        )
        if self.observation_covariance.ndim != 2:
            raise ValueError(
                f"noise level {self.name!r} expects a 2-D observation covariance"
            )

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.name


@dataclass(frozen=True)
class DeviceLicense:
    """The noise levels a single device is permitted to use.

    Parameters
    ----------
    device_id : str
        Unique device identifier.
    group_id : str
        Batch (independently powered-on group) the device belongs to.
    allowed_levels : sequence of str
        Names of the noise levels this device may be configured with.
    """

    device_id: str
    group_id: str
    allowed_levels: frozenset[str]

    def __init__(
        self, device_id: str, group_id: str, allowed_levels: Sequence[str]
    ) -> None:
        object.__setattr__(self, "device_id", device_id)
        object.__setattr__(self, "group_id", group_id)
        object.__setattr__(self, "allowed_levels", frozenset(allowed_levels))

    def permits(self, level_name: str) -> bool:
        return level_name in self.allowed_levels


@dataclass(frozen=True)
class Ticket:
    """A shared authorization ticket.

    A ticket names every group it may be attached to and, for each noise
    level, how many devices may run that level at the same time under it.
    One ticket can cover several groups at once.

    Parameters
    ----------
    ticket_id : str
        Unique ticket identifier.
    covered_groups : sequence of str
        Groups explicitly listed on the ticket.
    simultaneous_limits : mapping of str to int
        Maximum simultaneous use per noise-level name under the ticket.
        Levels absent from the mapping have an allowance of zero.
    """

    ticket_id: str
    covered_groups: frozenset[str]
    simultaneous_limits: Mapping[str, int]

    def __init__(
        self,
        ticket_id: str,
        covered_groups: Sequence[str],
        simultaneous_limits: Mapping[str, int],
    ) -> None:
        limits = {
            str(level): int(limit)
            for level, limit in simultaneous_limits.items()
        }
        for level, limit in limits.items():
            if limit < 0:
                raise ValueError(
                    f"ticket {ticket_id!r} has a negative allowance for {level!r}"
                )
        object.__setattr__(self, "ticket_id", ticket_id)
        object.__setattr__(self, "covered_groups", frozenset(covered_groups))
        object.__setattr__(self, "simultaneous_limits", limits)

    def covers(self, group_id: str) -> bool:
        return group_id in self.covered_groups

    def allowance(self, level_name: str) -> int:
        return self.simultaneous_limits.get(level_name, 0)


@dataclass(frozen=True)
class Trajectory:
    """One independently powered-on track.

    Each trajectory carries its own initial state, so tracks are always
    scored individually against the native Kalman filter; the raw
    observations are retained unchanged and are never concatenated with
    other tracks.

    Parameters
    ----------
    trajectory_id : str
        Unique track identifier.
    device_id : str
        Device that recorded the track.
    group_id : str
        Batch the track belongs to.
    observations : array-like
        Raw observations, shape ``[n_timesteps, n_dim_obs]``.  Masked arrays
        and ``NaN`` entries (missing observations) are supported.
    selected_level : str
        Noise level the team selected when fitting the track.
    acceptance : bool, optional
        ``True`` marks an acceptance/validation archive track.  Such tracks
        never enter formal fitting or scoring and only receive standalone
        inspection results.
    base_filter : KalmanFilter, optional
        Template filter supplying every parameter except
        ``observation_covariance`` and the initial state.  When omitted a
        default one-dimensional :class:`~pykalman.KalmanFilter` is used.
    initial_state_mean : array-like, optional
        Independent initial-state mean for this track.
    initial_state_covariance : array-like, optional
        Independent initial-state covariance for this track.
    """

    trajectory_id: str
    device_id: str
    group_id: str
    observations: np.ndarray
    selected_level: str
    acceptance: bool = False
    base_filter: object = None
    initial_state_mean: np.ndarray | None = None
    initial_state_covariance: np.ndarray | None = None
    _raw_observations: np.ndarray = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        raw = np.ma.asarray(self.observations)
        if raw.ndim != 2:
            raise ValueError(
                f"trajectory {self.trajectory_id!r} observations must be 2-D"
            )
        # Keep the received array object untouched; scoring consumes a parsed
        # view rather than a copy produced by stacking several tracks.
        object.__setattr__(self, "_raw_observations", raw)
        if self.initial_state_mean is not None:
            object.__setattr__(
                self,
                "initial_state_mean",
                np.asarray(self.initial_state_mean, dtype=float),
            )
        if self.initial_state_covariance is not None:
            object.__setattr__(
                self,
                "initial_state_covariance",
                np.asarray(self.initial_state_covariance, dtype=float),
            )

    @property
    def raw_observations(self) -> np.ndarray:
        """The original, unmodified observations of this track."""
        return self._raw_observations


@dataclass(frozen=True)
class CalibrationInput:
    """Everything a formal calibration round is built from.

    Parameters
    ----------
    levels : sequence of NoiseLevel
        Approved observation-noise levels.
    licenses : sequence of DeviceLicense
        Per-device permitted levels.
    tickets : sequence of Ticket
        Shared authorization tickets with group coverage and simultaneous
        allowances.
    trajectories : sequence of Trajectory
        Powered-on tracks, optionally including acceptance archive tracks.
    """

    levels: tuple[NoiseLevel, ...]
    licenses: tuple[DeviceLicense, ...]
    tickets: tuple[Ticket, ...]
    trajectories: tuple[Trajectory, ...]

    def __init__(
        self,
        levels: Sequence[NoiseLevel],
        licenses: Sequence[DeviceLicense],
        tickets: Sequence[Ticket],
        trajectories: Sequence[Trajectory],
    ) -> None:
        object.__setattr__(self, "levels", tuple(levels))
        object.__setattr__(self, "licenses", tuple(licenses))
        object.__setattr__(self, "tickets", tuple(tickets))
        object.__setattr__(self, "trajectories", tuple(trajectories))

    @property
    def level_names(self) -> tuple[str, ...]:
        return tuple(level.name for level in self.levels)

    @property
    def groups(self) -> tuple[str, ...]:
        groups = {traj.group_id for traj in self.trajectories}
        groups.update(lic.group_id for lic in self.licenses)
        return tuple(sorted(groups))

    @property
    def fitting_trajectories(self) -> tuple[Trajectory, ...]:
        """Tracks that may enter formal fitting (acceptance tracks excluded)."""
        return tuple(traj for traj in self.trajectories if not traj.acceptance)

    @property
    def acceptance_trajectories(self) -> tuple[Trajectory, ...]:
        return tuple(traj for traj in self.trajectories if traj.acceptance)

    def level(self, name: str) -> NoiseLevel:
        for level in self.levels:
            if level.name == name:
                return level
        raise KeyError(f"unknown noise level {name!r}")

    def license_for(self, device_id: str) -> DeviceLicense:
        for lic in self.licenses:
            if lic.device_id == device_id:
                return lic
        raise KeyError(f"no license registered for device {device_id!r}")

    def validate(self) -> None:
        """Fail fast on inconsistent references in the incoming paperwork."""
        level_names = set(self.level_names)
        if len(level_names) != len(self.levels):
            raise ValueError("noise level names must be unique")

        license_ids = {lic.device_id for lic in self.licenses}
        if len(license_ids) != len(self.licenses):
            raise ValueError("device ids must be unique across licenses")

        ticket_ids = {ticket.ticket_id for ticket in self.tickets}
        if len(ticket_ids) != len(self.tickets):
            raise ValueError("ticket ids must be unique")

        traj_ids = {traj.trajectory_id for traj in self.trajectories}
        if len(traj_ids) != len(self.trajectories):
            raise ValueError("trajectory ids must be unique")

        for lic in self.licenses:
            unknown = lic.allowed_levels - level_names
            if unknown:
                raise ValueError(
                    f"license of device {lic.device_id!r} references unknown "
                    f"levels {sorted(unknown)}"
                )

        for ticket in self.tickets:
            unknown = set(ticket.simultaneous_limits) - level_names
            if unknown:
                raise ValueError(
                    f"ticket {ticket.ticket_id!r} sets allowances for unknown "
                    f"levels {sorted(unknown)}"
                )

        for traj in self.trajectories:
            if traj.selected_level not in level_names:
                raise ValueError(
                    f"trajectory {traj.trajectory_id!r} selected unknown level "
                    f"{traj.selected_level!r}"
                )
            if traj.device_id not in license_ids:
                raise ValueError(
                    f"trajectory {traj.trajectory_id!r} belongs to unlicensed "
                    f"device {traj.device_id!r}"
                )
            lic = self.license_for(traj.device_id)
            if lic.group_id != traj.group_id:
                raise ValueError(
                    f"trajectory {traj.trajectory_id!r} group {traj.group_id!r} "
                    f"does not match its device license group {lic.group_id!r}"
                )
