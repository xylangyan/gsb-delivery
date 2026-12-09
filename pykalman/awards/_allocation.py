"""Constrained allocation of shared tickets across calibration groups.

Every device inside one independently powered-on group runs the same single
approved observation-noise level, so the decision variable is a group-level
choice rather than a per-track choice.  The formal combination must obey,
simultaneously:

1. every group is run on exactly one approved noise level that every device
   license in the group permits;
2. a level may only be used in a group if a ticket explicitly covering that
   group allows the level;
3. once a level is chosen for a group, each of its tracks is attached to
   exactly one authorizing ticket;
4. under every ticket and every noise level, the number of tracks attached
   to that ticket and running that level in the groups it covers never
   exceeds the ticket's simultaneous-use allowance.

Rule 3 matters because several tickets may cover the same group at once: a
single track must not be counted against every covering ticket, otherwise
independent ticket pools would be treated as one artificially small pool.

Among all compliant combinations the one with the highest joint native
log-likelihood (the sum of the independent per-track native scores) wins.
Exact ties are settled by the combination priority already recorded in the
ledger.  If no compliant combination exists, :class:`NoFeasibleCombination`
is raised and no provisional, constraint-violating combination is emitted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from ._models import CalibrationInput, Ticket, Trajectory
from ._scoring import TrajectoryScorer

__all__ = [
    "NoFeasibleCombination",
    "TicketUsage",
    "AllocationResult",
    "AllocationEngine",
    "configuration_key",
]


class NoFeasibleCombination(RuntimeError):
    """Raised when the tickets and licenses admit no compliant combination."""


def configuration_key(assignment: Mapping[str, str]):
    """Canonical, hashable representation of a track-to-level assignment."""
    return tuple(sorted(assignment.items()))


@dataclass(frozen=True)
class TicketUsage:
    """Actual simultaneous use recorded against one ticket."""

    ticket_id: str
    level_name: str
    used: int
    limit: int
    groups: tuple[str, ...]


@dataclass(frozen=True)
class AllocationResult:
    """A sealed formal calibration combination."""

    assignment: Mapping[str, str]
    joint_loglikelihood: float
    track_loglikelihoods: Mapping[tuple[str, str], float]
    ticket_usage: tuple[TicketUsage, ...]
    ticket_attachment: Mapping[str, str]
    configuration: tuple
    priority_rank: int
    tie_broken: bool
    solver_status: int
    source: str = "native:pykalman.KalmanFilter.loglikelihood"

    @property
    def shared_configuration(self) -> tuple[TicketUsage, ...]:
        """The actually approved shared (ticket) configuration in use."""
        return self.ticket_usage

    def as_record(self) -> dict:
        """JSON-serialisable view for ledger persistence."""
        return {
            "assignment": [
                {"trajectory_id": traj_id, "level_name": level_name}
                for traj_id, level_name in self.configuration
            ],
            "joint_loglikelihood": self.joint_loglikelihood,
            "track_loglikelihoods": [
                {
                    "trajectory_id": traj_id,
                    "level_name": level_name,
                    "loglikelihood": value,
                }
                for (traj_id, level_name), value in sorted(
                    self.track_loglikelihoods.items()
                )
            ],
            "ticket_usage": [
                {
                    "ticket_id": usage.ticket_id,
                    "level_name": usage.level_name,
                    "used": usage.used,
                    "limit": usage.limit,
                    "groups": list(usage.groups),
                }
                for usage in self.ticket_usage
            ],
            "ticket_attachment": [
                {"trajectory_id": traj_id, "ticket_id": ticket_id}
                for traj_id, ticket_id in sorted(self.ticket_attachment.items())
            ],
            "configuration": list(self.configuration),
            "priority_rank": self.priority_rank,
            "tie_broken": self.tie_broken,
            "solver_status": self.solver_status,
            "source": self.source,
        }


@dataclass
class _MilpModel:
    y_index: dict[tuple[str, str], int]
    z_index: dict[tuple[str, str, str, str], int]
    objective: np.ndarray
    equality_matrix: np.ndarray
    equality_rhs: np.ndarray
    upper_matrix: np.ndarray
    upper_bounds: np.ndarray
    lower_bounds: np.ndarray
    upper_variable_bounds: np.ndarray


class AllocationEngine:
    """Build and solve the group-level, ticket-constrained allocation exactly.

    Parameters
    ----------
    tie_tolerance : float, optional
        Relative tolerance used when deciding whether two joint scores are
        tied.  Two scores count as tied when their absolute difference does
        not exceed ``tie_tolerance * max(1, |best_score|)``.
    """

    def __init__(self, tie_tolerance: float = 1e-9) -> None:
        self.tie_tolerance = tie_tolerance

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------
    def eligible_levels(
        self, calibration_input: CalibrationInput, trajectory: Trajectory
    ) -> tuple[str, ...]:
        """Licensed levels that at least one covering ticket authorizes."""
        license_ = calibration_input.license_for(trajectory.device_id)
        eligible: list[str] = []
        for level_name in calibration_input.level_names:
            if not license_.permits(level_name):
                continue
            if self._authorizing_tickets(calibration_input, trajectory, level_name):
                eligible.append(level_name)
        return tuple(eligible)

    def group_eligible_levels(
        self,
        calibration_input: CalibrationInput,
        group_id: str,
        tracks: tuple[Trajectory, ...],
    ) -> tuple[str, ...]:
        """Levels every device in the group may run under some covering ticket."""
        if not tracks:
            return tuple()
        per_track = [
            set(self.eligible_levels(calibration_input, track)) for track in tracks
        ]
        return tuple(sorted(set.intersection(*per_track)))

    @staticmethod
    def _authorizing_tickets(
        calibration_input: CalibrationInput,
        trajectory: Trajectory,
        level_name: str,
    ) -> tuple[Ticket, ...]:
        tickets: list[Ticket] = []
        for ticket in calibration_input.tickets:
            if ticket.covers(trajectory.group_id) and ticket.allowance(level_name) > 0:
                tickets.append(ticket)
        return tuple(tickets)

    @staticmethod
    def _tracks_by_group(
        calibration_input: CalibrationInput,
    ) -> dict[str, tuple[Trajectory, ...]]:
        grouped: dict[str, list[Trajectory]] = {}
        for trajectory in calibration_input.fitting_trajectories:
            grouped.setdefault(trajectory.group_id, []).append(trajectory)
        return {
            group_id: tuple(sorted(tracks, key=lambda traj: traj.trajectory_id))
            for group_id, tracks in grouped.items()
        }

    # ------------------------------------------------------------------
    # Feasibility of a fixed assignment (with ticket attachment)
    # ------------------------------------------------------------------
    def is_feasible(
        self,
        calibration_input: CalibrationInput,
        assignment: Mapping[str, str],
    ) -> bool:
        """Check an assignment against group uniformity, licenses and caps."""
        return self.attach_tickets(calibration_input, assignment) is not None

    def attach_tickets(
        self,
        calibration_input: CalibrationInput,
        assignment: Mapping[str, str],
    ) -> dict[str, str] | None:
        """Return a per-track ticket attachment, or ``None`` if impossible."""
        tracks = calibration_input.fitting_trajectories
        if set(assignment) != {traj.trajectory_id for traj in tracks}:
            return None

        # Whole group must share one level.
        group_level: dict[str, str] = {}
        for trajectory in tracks:
            level_name = assignment[trajectory.trajectory_id]
            if level_name not in self.eligible_levels(calibration_input, trajectory):
                return None
            existing = group_level.setdefault(trajectory.group_id, level_name)
            if existing != level_name:
                return None

        z_index: dict[tuple[str, str, str], int] = {}
        per_track_columns: dict[str, list[int]] = {}
        for trajectory in tracks:
            level_name = assignment[trajectory.trajectory_id]
            columns: list[int] = []
            for ticket in self._authorizing_tickets(
                calibration_input, trajectory, level_name
            ):
                columns.append(len(z_index))
                z_index[(trajectory.trajectory_id, level_name, ticket.ticket_id)] = (
                    len(z_index)
                )
            per_track_columns[trajectory.trajectory_id] = columns

        cap_rows: list[tuple[list[int], float]] = []
        for ticket in calibration_input.tickets:
            for level_name in calibration_input.level_names:
                limit = ticket.allowance(level_name)
                if limit <= 0:
                    continue
                columns = [
                    column
                    for (traj_id, lvl, ticket_id), column in z_index.items()
                    if ticket_id == ticket.ticket_id and lvl == level_name
                ]
                if columns:
                    cap_rows.append((columns, float(limit)))

        n_vars = len(z_index)
        if n_vars == 0:
            return None

        equality_matrix = np.zeros((len(per_track_columns), n_vars))
        for row, columns in enumerate(per_track_columns.values()):
            for column in columns:
                equality_matrix[row, column] = 1.0
        constraints = [
            LinearConstraint(
                equality_matrix,
                lb=np.ones(equality_matrix.shape[0]),
                ub=np.ones(equality_matrix.shape[0]),
            )
        ]
        if cap_rows:
            upper_matrix = np.zeros((len(cap_rows), n_vars))
            upper_bounds = np.zeros(len(cap_rows))
            for row, (columns, limit) in enumerate(cap_rows):
                for column in columns:
                    upper_matrix[row, column] = 1.0
                upper_bounds[row] = limit
            constraints.append(
                LinearConstraint(upper_matrix, lb=-np.inf, ub=upper_bounds)
            )

        result = milp(
            c=np.zeros(n_vars),
            integrality=np.ones(n_vars),
            bounds=Bounds(np.zeros(n_vars), np.ones(n_vars)),
            constraints=constraints,
        )
        if result.status != 0 or result.x is None:
            return None

        attachment: dict[str, str] = {}
        for (trajectory_id, _, ticket_id), column in z_index.items():
            if result.x[column] > 0.5:
                attachment[trajectory_id] = ticket_id
        if len(attachment) != len(tracks):
            return None
        return attachment

    # ------------------------------------------------------------------
    # MILP construction (group level choice + per-track ticket attachment)
    # ------------------------------------------------------------------
    def _build_model(
        self,
        calibration_input: CalibrationInput,
        scorer: TrajectoryScorer,
        fixed_assignment: Mapping[str, str] | None = None,
    ) -> _MilpModel:
        fixed_assignment = fixed_assignment or {}
        tracks_by_group = self._tracks_by_group(calibration_input)
        groups = tuple(sorted(tracks_by_group))

        y_index: dict[tuple[str, str], int] = {}
        z_index: dict[tuple[str, str, str, str], int] = {}
        group_levels: dict[str, tuple[str, ...]] = {}

        for group_id in groups:
            group_tracks = tracks_by_group[group_id]
            levels = self.group_eligible_levels(
                calibration_input, group_id, group_tracks
            )
            if not levels:
                raise NoFeasibleCombination(
                    f"group {group_id!r} has no noise level permitted by every "
                    f"device license and authorized by a covering ticket"
                )
            group_levels[group_id] = levels
            for level_name in levels:
                y_index[(group_id, level_name)] = len(y_index)
                for trajectory in group_tracks:
                    for ticket in self._authorizing_tickets(
                        calibration_input, trajectory, level_name
                    ):
                        z_index[
                            (
                                trajectory.trajectory_id,
                                group_id,
                                level_name,
                                ticket.ticket_id,
                            )
                        ] = -1

        n_y = len(y_index)
        ordered_z = list(z_index.keys())
        z_index = {key: n_y + idx for idx, key in enumerate(ordered_z)}
        n_vars = n_y + len(ordered_z)

        # Objective: maximize the sum of native per-track scores.
        objective = np.zeros(n_vars)
        for (group_id, level_name), column in y_index.items():
            group_score = 0.0
            for trajectory in tracks_by_group[group_id]:
                group_score += scorer.score(
                    trajectory, level_name
                ).loglikelihood
            objective[column] = -group_score

        equality_rows: list[np.ndarray] = []
        equality_rhs: list[float] = []

        # each group selects exactly one level
        for group_id in groups:
            row = np.zeros(n_vars)
            for level_name in group_levels[group_id]:
                row[y_index[(group_id, level_name)]] = 1.0
            equality_rows.append(row)
            equality_rhs.append(1.0)

        # a selected group level attaches each of its tracks to one ticket
        for group_id in groups:
            for trajectory in tracks_by_group[group_id]:
                for level_name in group_levels[group_id]:
                    row = np.zeros(n_vars)
                    row[y_index[(group_id, level_name)]] = -1.0
                    for ticket in self._authorizing_tickets(
                        calibration_input, trajectory, level_name
                    ):
                        row[
                            z_index[
                                (
                                    trajectory.trajectory_id,
                                    group_id,
                                    level_name,
                                    ticket.ticket_id,
                                )
                            ]
                        ] = 1.0
                    equality_rows.append(row)
                    equality_rhs.append(0.0)

        equality_matrix = np.vstack(equality_rows)

        # per-ticket, per-level simultaneous-use caps
        upper_rows: list[np.ndarray] = []
        upper_bounds: list[float] = []
        for ticket in sorted(
            calibration_input.tickets, key=lambda tick: tick.ticket_id
        ):
            for level_name in calibration_input.level_names:
                limit = ticket.allowance(level_name)
                if limit <= 0:
                    continue
                columns = [
                    column
                    for (_, group_id, lvl, ticket_id), column in z_index.items()
                    if ticket_id == ticket.ticket_id
                    and lvl == level_name
                    and ticket.covers(group_id)
                ]
                if not columns:
                    continue
                row = np.zeros(n_vars)
                for column in columns:
                    row[column] = 1.0
                upper_rows.append(row)
                upper_bounds.append(float(limit))

        upper_matrix = (
            np.vstack(upper_rows) if upper_rows else np.zeros((0, n_vars))
        )

        # Freeze whole groups through the group-level bounds.
        lower_bounds = np.zeros(n_vars)
        upper_variable_bounds = np.ones(n_vars)
        frozen_groups = self._frozen_group_levels(tracks_by_group, fixed_assignment)
        for group_id, fixed_level in frozen_groups.items():
            if fixed_level not in group_levels[group_id]:
                raise NoFeasibleCombination(
                    f"frozen group {group_id!r} level {fixed_level!r} is not "
                    f"feasible under the current tickets"
                )
            for level_name in group_levels[group_id]:
                column = y_index[(group_id, level_name)]
                if level_name == fixed_level:
                    lower_bounds[column] = 1.0
                    upper_variable_bounds[column] = 1.0
                else:
                    upper_variable_bounds[column] = 0.0

        return _MilpModel(
            y_index=y_index,
            z_index=z_index,
            objective=objective,
            equality_matrix=equality_matrix,
            equality_rhs=np.asarray(equality_rhs, dtype=float),
            upper_matrix=upper_matrix,
            upper_bounds=np.asarray(upper_bounds, dtype=float),
            lower_bounds=lower_bounds,
            upper_variable_bounds=upper_variable_bounds,
        )

    @staticmethod
    def _frozen_group_levels(
        tracks_by_group: Mapping[str, tuple[Trajectory, ...]],
        fixed_assignment: Mapping[str, str],
    ) -> dict[str, str]:
        frozen: dict[str, str] = {}
        for group_id, tracks in tracks_by_group.items():
            levels = {
                fixed_assignment[track.trajectory_id]
                for track in tracks
                if track.trajectory_id in fixed_assignment
            }
            if not levels:
                continue
            if len(levels) != 1:
                raise NoFeasibleCombination(
                    f"frozen assignment for group {group_id!r} is not group-uniform"
                )
            frozen[group_id] = next(iter(levels))
        return frozen

    # ------------------------------------------------------------------
    # Solving
    # ------------------------------------------------------------------
    def solve(
        self,
        calibration_input: CalibrationInput,
        scorer: TrajectoryScorer,
        priority_configurations: tuple[tuple, ...] = (),
        fixed_assignment: Mapping[str, str] | None = None,
    ) -> AllocationResult:
        """Return the winning compliant combination.

        Parameters
        ----------
        fixed_assignment : mapping, optional
            Track-to-level assignments held fixed while the remaining groups
            are re-optimized (used when a supplementary ticket reopens only
            the related groups).  Frozen tracks must agree within each group;
            every other group is re-optimized against the current tickets, so
            newly feasible combinations are still discovered.
        """
        if not calibration_input.fitting_trajectories:
            raise NoFeasibleCombination(
                "no fitting trajectories are available for formal scoring"
            )

        model = self._build_model(calibration_input, scorer, fixed_assignment)
        n_vars = len(model.objective)
        constraints = [
            LinearConstraint(
                model.equality_matrix,
                lb=model.equality_rhs,
                ub=model.equality_rhs,
            )
        ]
        if model.upper_matrix.shape[0]:
            constraints.append(
                LinearConstraint(
                    model.upper_matrix, lb=-np.inf, ub=model.upper_bounds
                )
            )

        result = milp(
            c=model.objective,
            integrality=np.ones(n_vars),
            bounds=Bounds(model.lower_bounds, model.upper_variable_bounds),
            constraints=constraints,
        )
        if result.status != 0 or result.x is None:
            raise NoFeasibleCombination(
                f"MILP solver found no compliant combination (status={result.status})"
            )

        assignment, attachment = self._extract_solution(model, result.x)
        best_score = -float(result.fun)
        return self._finalize(
            calibration_input,
            scorer,
            assignment,
            attachment,
            best_score,
            priority_configurations,
            result.status,
            fixed_assignment or {},
        )

    def _finalize(
        self,
        calibration_input: CalibrationInput,
        scorer: TrajectoryScorer,
        assignment: Mapping[str, str],
        attachment: Mapping[str, str] | None,
        best_score: float,
        priority_configurations: tuple[tuple, ...],
        solver_status: int,
        fixed_assignment: Mapping[str, str],
    ) -> AllocationResult:
        # Ledger-given priority can promote another equally good combination,
        # but never one that moves a group frozen by a supplementary ticket.
        tied_candidates = self._collect_tied_registered(
            calibration_input,
            scorer,
            assignment,
            best_score,
            priority_configurations,
            fixed_assignment,
        )
        chosen = self._apply_priority(tied_candidates, priority_configurations)
        chosen_key = configuration_key(chosen)
        if attachment is None or configuration_key(chosen) != configuration_key(
            assignment
        ):
            chosen_attachment = self.attach_tickets(calibration_input, chosen)
        else:
            chosen_attachment = dict(attachment)
        if chosen_attachment is None:  # pragma: no cover - defensive
            raise NoFeasibleCombination(
                "internal error: selected combination has no ticket attachment"
            )

        joint_score = self._joint_score(calibration_input, scorer, chosen)
        tracks = {
            traj.trajectory_id: traj
            for traj in calibration_input.fitting_trajectories
        }
        track_scores = {
            (trajectory_id, level_name): scorer.score(
                tracks[trajectory_id], level_name
            ).loglikelihood
            for trajectory_id, level_name in chosen.items()
        }
        usage = self._ticket_usage(calibration_input, chosen, chosen_attachment)
        try:
            rank = priority_configurations.index(chosen_key)
        except ValueError:
            rank = len(priority_configurations)

        return AllocationResult(
            assignment=dict(chosen),
            joint_loglikelihood=joint_score,
            track_loglikelihoods=track_scores,
            ticket_usage=usage,
            ticket_attachment=chosen_attachment,
            configuration=chosen_key,
            priority_rank=rank,
            tie_broken=len(tied_candidates) > 1,
            solver_status=solver_status,
        )

    def _collect_tied_registered(
        self,
        calibration_input: CalibrationInput,
        scorer: TrajectoryScorer,
        optimum_assignment: Mapping[str, str],
        best_score: float,
        priority_configurations: tuple[tuple, ...],
        fixed_assignment: Mapping[str, str],
    ) -> list[Mapping[str, str]]:
        candidates = [dict(optimum_assignment)]
        seen = {configuration_key(optimum_assignment)}
        track_ids = {
            traj.trajectory_id for traj in calibration_input.fitting_trajectories
        }
        for key in priority_configurations:
            assignment = dict(key)
            if set(assignment) != track_ids or configuration_key(assignment) in seen:
                continue
            if any(
                assignment.get(trajectory_id) != level_name
                for trajectory_id, level_name in fixed_assignment.items()
            ):
                continue
            if not self.is_feasible(calibration_input, assignment):
                continue
            score = self._joint_score(calibration_input, scorer, assignment)
            if self._is_tie(score, best_score):
                candidates.append(assignment)
                seen.add(configuration_key(assignment))
        return candidates

    def _apply_priority(
        self,
        candidates: list[Mapping[str, str]],
        priority_configurations: tuple[tuple, ...],
    ) -> Mapping[str, str]:
        order = {key: rank for rank, key in enumerate(priority_configurations)}

        def sort_key(assignment: Mapping[str, str]):
            key = configuration_key(assignment)
            return (order.get(key, len(order)), key)

        return min(candidates, key=sort_key)

    def _joint_score(
        self,
        calibration_input: CalibrationInput,
        scorer: TrajectoryScorer,
        assignment: Mapping[str, str],
    ) -> float:
        tracks = {
            traj.trajectory_id: traj
            for traj in calibration_input.fitting_trajectories
        }
        return float(
            sum(
                scorer.score(tracks[trajectory_id], level_name).loglikelihood
                for trajectory_id, level_name in assignment.items()
            )
        )

    def _is_tie(self, score: float, best_score: float) -> bool:
        tolerance = self.tie_tolerance * max(1.0, abs(best_score))
        return abs(score - best_score) <= tolerance

    @staticmethod
    def _extract_solution(
        model: _MilpModel, solution: np.ndarray
    ) -> tuple[dict[str, str], dict[str, str]]:
        group_choice: dict[str, str] = {}
        for (group_id, level_name), column in model.y_index.items():
            if solution[column] > 0.5:
                group_choice[group_id] = level_name

        assignment: dict[str, str] = {}
        attachment: dict[str, str] = {}
        for (trajectory_id, group_id, _, ticket_id), column in model.z_index.items():
            if solution[column] > 0.5:
                assignment[trajectory_id] = group_choice[group_id]
                attachment[trajectory_id] = ticket_id
        return assignment, attachment

    @staticmethod
    def _ticket_usage(
        calibration_input: CalibrationInput,
        assignment: Mapping[str, str],
        attachment: Mapping[str, str],
    ) -> tuple[TicketUsage, ...]:
        tracks = {
            traj.trajectory_id: traj
            for traj in calibration_input.fitting_trajectories
        }
        counts: dict[tuple[str, str], dict[str, int]] = {}
        for trajectory_id, level_name in assignment.items():
            ticket_id = attachment[trajectory_id]
            group_id = tracks[trajectory_id].group_id
            bucket = counts.setdefault((ticket_id, level_name), {})
            bucket[group_id] = bucket.get(group_id, 0) + 1

        tickets_by_id = {
            ticket.ticket_id: ticket for ticket in calibration_input.tickets
        }
        usage: list[TicketUsage] = []
        for (ticket_id, level_name), group_counts in sorted(counts.items()):
            usage.append(
                TicketUsage(
                    ticket_id=ticket_id,
                    level_name=level_name,
                    used=sum(group_counts.values()),
                    limit=tickets_by_id[ticket_id].allowance(level_name),
                    groups=tuple(sorted(group_counts)),
                )
            )
        return tuple(usage)
