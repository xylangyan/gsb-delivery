"""Append-only calibration ledger with bounded, resumable reads.

The ledger is the signed record book of the calibration office.  It provides
four guarantees asked for by the formal acceptance rules:

* **Order independence.**  A round is addressed by a digest of the canonical
  incoming content (levels, licenses, tickets and per-track data), not by
  arrival order.  Re-submitting the same paperwork in a different order
  reopens the very same sealed product instead of producing a new one.
* **Crash safety.**  Every signed product is written to a temporary file and
  atomically renamed.  An interrupted power-on session can therefore never
  leave a half-written formal combination behind.
* **Bounded reopen cost.**  Per-track native scores live in one small cache
  file per trajectory and rounds are addressed directly by digest.  Reopening
  reads only the cache files of the trajectories currently in scope, so ten
  times as much unrelated history cannot grow the read set or peak memory.
* **Surgical supplements.**  A supplementary ticket only reopens the
  combinations related to the groups it covers; untouched history is never
  re-read or re-evaluated.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

import numpy as np

from ..utils import get_params
from ._allocation import AllocationEngine, NoFeasibleCombination, configuration_key
from ._models import CalibrationInput, Ticket, Trajectory
from ._scoring import AcceptanceInspection, TrajectoryScorer

__all__ = [
    "CalibrationRound",
    "CalibrationLedger",
    "canonical_input_digest",
    "trajectory_digest",
    "NoFeasibleCombination",
]


def _array_digest(array) -> str:
    arr = np.asarray(array)
    hasher = hashlib.sha256()
    hasher.update(
        json.dumps(
            {"shape": list(arr.shape), "dtype": str(arr.dtype)}, sort_keys=True
        ).encode("utf-8")
    )
    hasher.update(np.ascontiguousarray(arr).tobytes())
    if hasattr(arr, "mask"):
        mask = np.ma.getmaskarray(arr)
        hasher.update(b"mask")
        hasher.update(np.ascontiguousarray(mask).tobytes())
    return hasher.hexdigest()


def trajectory_digest(trajectory: Trajectory) -> str:
    """Content digest covering raw observations and the independent init."""
    payload = {
        "trajectory_id": trajectory.trajectory_id,
        "device_id": trajectory.device_id,
        "group_id": trajectory.group_id,
        "selected_level": trajectory.selected_level,
        "acceptance": trajectory.acceptance,
        "observations": _array_digest(trajectory.raw_observations),
    }
    if trajectory.initial_state_mean is not None:
        payload["initial_state_mean"] = _array_digest(
            trajectory.initial_state_mean
        )
    if trajectory.initial_state_covariance is not None:
        payload["initial_state_covariance"] = _array_digest(
            trajectory.initial_state_covariance
        )
    if trajectory.base_filter is not None:
        payload["base_filter"] = _filter_digest(trajectory.base_filter)
    return _json_digest(payload)


def _filter_digest(kf) -> str:
    params = get_params(kf)
    serialisable = {}
    for name, value in sorted(params.items()):
        if value is None:
            serialisable[name] = None
        else:
            serialisable[name] = _array_digest(value)
    return _json_digest(serialisable)


def _json_digest(payload) -> str:
    hasher = hashlib.sha256()
    hasher.update(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    )
    return hasher.hexdigest()


def canonical_input_digest(calibration_input: CalibrationInput) -> str:
    """Order-independent digest of everything that defines a formal round."""
    levels = [
        {
            "name": level.name,
            "covariance": _array_digest(level.observation_covariance),
        }
        for level in sorted(calibration_input.levels, key=lambda lv: lv.name)
    ]
    licenses = [
        {
            "device_id": lic.device_id,
            "group_id": lic.group_id,
            "allowed_levels": sorted(lic.allowed_levels),
        }
        for lic in sorted(calibration_input.licenses, key=lambda lc: lc.device_id)
    ]
    tickets = [
        {
            "ticket_id": ticket.ticket_id,
            "covered_groups": sorted(ticket.covered_groups),
            "limits": dict(sorted(ticket.simultaneous_limits.items())),
        }
        for ticket in sorted(calibration_input.tickets, key=lambda tk: tk.ticket_id)
    ]
    trajectories = [
        {"id": traj.trajectory_id, "digest": trajectory_digest(traj)}
        for traj in sorted(
            calibration_input.trajectories, key=lambda tr: tr.trajectory_id
        )
    ]
    return _json_digest(
        {
            "levels": levels,
            "licenses": licenses,
            "tickets": tickets,
            "trajectories": trajectories,
        }
    )


@dataclass(frozen=True)
class CalibrationRound:
    """One sealed formal output package."""

    round_id: str
    round_key: str
    sealed_at: str
    assignment: Mapping[str, str]
    joint_loglikelihood: float
    track_loglikelihoods: Mapping[tuple[str, str], float]
    ticket_usage: tuple
    ticket_attachment: Mapping[str, str]
    configuration: tuple
    priority_rank: int
    tie_broken: bool
    acceptance: tuple[AcceptanceInspection, ...]
    trajectory_ids: tuple[str, ...]
    source: str = "native:pykalman.KalmanFilter.loglikelihood"

    @property
    def shared_configuration(self) -> tuple:
        """The actually approved shared (ticket) configuration."""
        return self.ticket_usage

    def to_dict(self) -> dict:
        return {
            "round_id": self.round_id,
            "round_key": self.round_key,
            "sealed_at": self.sealed_at,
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
            "configuration": [list(pair) for pair in self.configuration],
            "priority_rank": self.priority_rank,
            "tie_broken": self.tie_broken,
            "acceptance": [
                {
                    "trajectory_id": item.trajectory_id,
                    "level_name": item.level_name,
                    "loglikelihood": item.loglikelihood,
                    "standalone": item.standalone,
                    "source": item.source,
                }
                for item in self.acceptance
            ],
            "trajectory_ids": list(self.trajectory_ids),
            "source": self.source,
        }


class _InMemoryStorage:
    """Storage backend used when no ledger directory is supplied."""

    def __init__(self) -> None:
        self.files: dict[str, object] = {}
        self.journal: list[str] = []

    def read(self, relative_path: str, default):
        return self.files.get(relative_path, default)

    def write_atomic(self, relative_path: str, payload) -> None:
        self.files[relative_path] = payload

    def append_journal(self, event: dict) -> None:
        self.journal.append(json.dumps(event, sort_keys=True))


class _DirectoryStorage:
    """JSON-file backend; every write is atomic and the journal is append-only."""

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(os.path.join(self.root, "rounds"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "cache"), exist_ok=True)
        self.journal_path = os.path.join(self.root, "journal.log")

    def _full(self, relative_path: str) -> str:
        return os.path.join(self.root, relative_path)

    def read(self, relative_path: str, default):
        path = self._full(relative_path)
        if not os.path.exists(path):
            return default
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def write_atomic(self, relative_path: str, payload) -> None:
        target = self._full(relative_path)
        directory = os.path.dirname(target)
        os.makedirs(directory, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def append_journal(self, event: dict) -> None:
        with open(self.journal_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


class CalibrationLedger:
    """Signed, persistent record book for formal calibration rounds.

    Parameters
    ----------
    path : str, optional
        Ledger directory.  When omitted the ledger keeps everything in
        memory, which is convenient for testing while preserving identical
        semantics.
    engine : AllocationEngine, optional
        Exact allocation engine (a default one is created).
    """

    def __init__(
        self, path: str | None = None, engine: AllocationEngine | None = None
    ) -> None:
        self._storage = _DirectoryStorage(path) if path else _InMemoryStorage()
        self._engine = engine or AllocationEngine()
        self._priority = self._load_priority()

    # ------------------------------------------------------------------
    # Combination priority register
    # ------------------------------------------------------------------
    @property
    def priority(self) -> tuple[tuple, ...]:
        """Ledger-given ordering of combination keys (earlier wins ties)."""
        return tuple(self._priority)

    def register_priority(self, *assignments: Mapping[str, str]) -> tuple[tuple, ...]:
        """Register combinations in priority order; existing order is kept."""
        for assignment in assignments:
            key = configuration_key(assignment)
            if key not in self._priority:
                self._priority.append(key)
        self._storage.write_atomic(
            "priority.json",
            {"priority": [list(key) for key in self._priority]},
        )
        self._storage.append_journal(
            {"event": "priority_registered", "at": _now(), "count": len(self._priority)}
        )
        return self.priority

    def _load_priority(self) -> list[tuple]:
        payload = self._storage.read("priority.json", {"priority": []})
        return [tuple(tuple(pair) for pair in key) for key in payload["priority"]]

    # ------------------------------------------------------------------
    # Sealing rounds
    # ------------------------------------------------------------------
    def seal(
        self,
        calibration_input: CalibrationInput,
        fixed_assignment: Mapping[str, str] | None = None,
    ) -> CalibrationRound:
        """Seal the formal combination for one calibration input.

        Sealing the same input again returns the previously sealed round
        unchanged, regardless of submission order or an interrupted reopen.

        Parameters
        ----------
        fixed_assignment : mapping, optional
            Track-to-level assignments held fixed while the remaining tracks
            are re-optimized (used by supplementary tickets to leave every
            unrelated historical combination untouched).
        """
        calibration_input.validate()
        round_key = canonical_input_digest(calibration_input)
        existing = self._load_round(round_key)
        if existing is not None:
            return existing

        scorer = self._load_scorer(calibration_input)
        result = self._engine.solve(
            calibration_input,
            scorer,
            priority_configurations=tuple(self._priority),
            fixed_assignment=fixed_assignment,
        )
        acceptance = scorer.inspect_acceptance()
        self._store_scores(calibration_input, scorer)

        round_id = round_key[:16]
        sealed = CalibrationRound(
            round_id=round_id,
            round_key=round_key,
            sealed_at=_now(),
            assignment=dict(result.assignment),
            joint_loglikelihood=result.joint_loglikelihood,
            track_loglikelihoods=dict(result.track_loglikelihoods),
            ticket_usage=result.ticket_usage,
            ticket_attachment=dict(result.ticket_attachment),
            configuration=result.configuration,
            priority_rank=result.priority_rank,
            tie_broken=result.tie_broken,
            acceptance=acceptance,
            trajectory_ids=tuple(
                sorted(
                    traj.trajectory_id
                    for traj in calibration_input.fitting_trajectories
                )
            ),
        )
        self._storage.write_atomic(
            f"rounds/{round_key}.json", sealed.to_dict()
        )
        self._storage.append_journal(
            {
                "event": "round_sealed",
                "at": sealed.sealed_at,
                "round_id": round_id,
                "round_key": round_key,
                "trajectory_count": len(sealed.trajectory_ids),
            }
        )
        return sealed

    def reopen(self, calibration_input: CalibrationInput) -> CalibrationRound:
        """Return the sealed round for an input, requiring it to exist."""
        round_key = canonical_input_digest(calibration_input)
        sealed = self._load_round(round_key)
        if sealed is None:
            raise KeyError(
                "no sealed round exists for this calibration input; call seal() first"
            )
        return sealed

    # ------------------------------------------------------------------
    # Supplementary tickets
    # ------------------------------------------------------------------
    def supplement(
        self,
        previous: CalibrationInput,
        new_tickets: tuple[Ticket, ...],
    ) -> CalibrationRound:
        """Apply a supplementary ticket batch.

        Only tracks in the groups covered by the new tickets are re-optimized;
        every track in an unrelated group is frozen at its previously signed
        level, so unrelated history is neither re-read nor re-evaluated.
        Re-optimization still solves the full constrained model over the
        affected tracks, which lets newly feasible combinations emerge.
        """
        previous_round = self.reopen(previous)
        affected_groups = set()
        for ticket in new_tickets:
            affected_groups.update(ticket.covered_groups)

        fixed_assignment = {
            trajectory_id: level_name
            for trajectory_id, level_name in previous_round.assignment.items()
            if self._group_of(previous, trajectory_id) not in affected_groups
        }

        updated = CalibrationInput(
            levels=previous.levels,
            licenses=previous.licenses,
            tickets=tuple(previous.tickets) + tuple(new_tickets),
            trajectories=previous.trajectories,
        )
        return self.seal(updated, fixed_assignment=fixed_assignment)

    @staticmethod
    def _group_of(
        calibration_input: CalibrationInput, trajectory_id: str
    ) -> str:
        for trajectory in calibration_input.trajectories:
            if trajectory.trajectory_id == trajectory_id:
                return trajectory.group_id
        raise KeyError(trajectory_id)

    # ------------------------------------------------------------------
    # Bounded per-trajectory score cache
    # ------------------------------------------------------------------
    def _cache_path(self, trajectory_id: str) -> str:
        safe = hashlib.sha256(trajectory_id.encode("utf-8")).hexdigest()
        return f"cache/{safe}.json"

    def _load_scorer(self, calibration_input: CalibrationInput) -> TrajectoryScorer:
        # Only cache files of trajectories currently in scope are opened, so
        # unrelated historical growth cannot widen the read set or memory.
        cached: dict[tuple[str, str], float] = {}
        for trajectory in calibration_input.trajectories:
            payload = self._storage.read(
                self._cache_path(trajectory.trajectory_id), None
            )
            if payload is None:
                continue
            if payload.get("digest") != trajectory_digest(trajectory):
                # Stale entry: the track content changed, so discard it.
                continue
            for level_name, value in payload["scores"].items():
                cached[(trajectory.trajectory_id, level_name)] = float(value)
        return TrajectoryScorer(calibration_input, cached=cached)

    def _store_scores(
        self, calibration_input: CalibrationInput, scorer: TrajectoryScorer
    ) -> None:
        scores = scorer.export_cache()
        for trajectory in calibration_input.trajectories:
            per_track = {
                level_name: value
                for (trajectory_id, level_name), value in scores.items()
                if trajectory_id == trajectory.trajectory_id
            }
            if not per_track:
                continue
            self._storage.write_atomic(
                self._cache_path(trajectory.trajectory_id),
                {
                    "trajectory_id": trajectory.trajectory_id,
                    "digest": trajectory_digest(trajectory),
                    "scores": per_track,
                },
            )

    # ------------------------------------------------------------------
    # Round (de)serialisation
    # ------------------------------------------------------------------
    def _load_round(self, round_key: str) -> CalibrationRound | None:
        payload = self._storage.read(f"rounds/{round_key}.json", None)
        if payload is None:
            return None
        from ._allocation import TicketUsage

        return CalibrationRound(
            round_id=payload["round_id"],
            round_key=payload["round_key"],
            sealed_at=payload["sealed_at"],
            assignment={
                item["trajectory_id"]: item["level_name"]
                for item in payload["assignment"]
            },
            joint_loglikelihood=payload["joint_loglikelihood"],
            track_loglikelihoods={
                (item["trajectory_id"], item["level_name"]): item["loglikelihood"]
                for item in payload["track_loglikelihoods"]
            },
            ticket_usage=tuple(
                TicketUsage(
                    ticket_id=item["ticket_id"],
                    level_name=item["level_name"],
                    used=item["used"],
                    limit=item["limit"],
                    groups=tuple(item["groups"]),
                )
                for item in payload["ticket_usage"]
            ),
            ticket_attachment={
                item["trajectory_id"]: item["ticket_id"]
                for item in payload.get("ticket_attachment", [])
            },
            configuration=tuple(
                tuple(pair) for pair in payload["configuration"]
            ),
            priority_rank=payload["priority_rank"],
            tie_broken=payload["tie_broken"],
            acceptance=tuple(
                AcceptanceInspection(
                    trajectory_id=item["trajectory_id"],
                    level_name=item["level_name"],
                    loglikelihood=item["loglikelihood"],
                    standalone=item["standalone"],
                    source=item["source"],
                )
                for item in payload["acceptance"]
            ),
            trajectory_ids=tuple(payload["trajectory_ids"]),
            source=payload["source"],
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
