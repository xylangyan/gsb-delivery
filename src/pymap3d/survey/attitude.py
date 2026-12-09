"""Observation evaluation and common attitude search.

An observation is only useful when its raw reading can be turned into an
(east, north, up) offset under one approved axis profile and one field
attitude.  For a given marker and station generation the candidate attitudes
are tested against every participating observation; an attitude is accepted
only if *every* participating observation lands within its own approved
three dimensional residual limit.  A partial fit is never promoted to a
common attitude.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from ..ellipsoid import Ellipsoid
from .geometry import geodetic_at_offset, position_distance, reading_to_enu
from .model import (
    Attitude,
    AxisProfile,
    Geodetic,
    Marker,
    Observation,
    Station,
    StationGeneration,
    SurveyData,
    axis_profile_candidates,
)

__all__ = [
    "ObservationEvaluation",
    "AttitudeResolution",
    "resolve_attitude",
    "evaluate_observation",
]


@dataclass
class ObservationEvaluation:
    """The result of applying one attitude to one observation."""

    observation: Observation
    attitude: Attitude | None
    position: Geodetic
    residual: float
    within_limit: bool
    reason: str = ""

    def to_dict(self) -> dict:
        result = {
            "observation": self.observation.id,
            "marker": self.observation.marker_id,
            "station_code": self.observation.station_code,
            "attitude": None if self.attitude is None else self.attitude.to_dict(),
            "position": self.position.to_dict(),
            "residual": self.residual,
            "residual_limit": self.observation.residual_limit,
            "within_limit": self.within_limit,
        }
        if self.reason:
            result["reason"] = self.reason
        return result


@dataclass
class AttitudeResolution:
    """A common attitude that fits every participating observation."""

    attitude: Attitude
    profile: AxisProfile
    generation: StationGeneration
    evaluations: tuple[ObservationEvaluation, ...]
    maximum_residual: float
    accepted: bool = True

    def to_dict(self) -> dict:
        return {
            "attitude": self.attitude.to_dict(),
            "profile": self.profile.to_dict(),
            "generation": self.generation.id,
            "observation_ids": [e.observation.id for e in self.evaluations],
            "maximum_residual": self.maximum_residual,
            "evaluations": [e.to_dict() for e in self.evaluations],
            "accepted": self.accepted,
        }


def _attitude_candidates(attitudes: Iterable[Attitude]) -> list[Attitude]:
    """Return the field-approved attitudes unchanged and deduplicated.

    Only approved attitudes are eligible.  A nearby but unapproved value is
    never substituted for the field document; if the raw observations do not
    fit the approved attitude inside their limits, the correct outcome is a
    conflict, not an invented attitude.
    """

    result: list[Attitude] = []
    seen: set[tuple[float, float, float]] = set()
    for attitude in attitudes:
        key = (attitude.yaw, attitude.pitch, attitude.roll)
        if key in seen:
            continue
        seen.add(key)
        result.append(attitude)
    return result


def _evaluate_with_attitude(
    observation: Observation,
    attitude: Attitude | None,
    generation: StationGeneration,
    marker: Marker,
    ell: Ellipsoid | None,
    profile: AxisProfile | None = None,
) -> ObservationEvaluation:
    try:
        enu = reading_to_enu(profile or observation.profile, observation.reading, attitude)
    except ValueError as exc:
        return ObservationEvaluation(
            observation=observation,
            attitude=attitude,
            position=marker.signed,
            residual=float("inf"),
            within_limit=False,
            reason=str(exc),
        )

    position = geodetic_at_offset(enu, generation.origin, ell)
    residual = position_distance(position, marker.signed, ell)
    return ObservationEvaluation(
        observation=observation,
        attitude=attitude,
        position=position,
        residual=residual,
        within_limit=residual <= observation.residual_limit + 1e-9,
    )


def _profile_for_generation(
    generation: StationGeneration,
    observations: Sequence[Observation],
) -> tuple[AxisProfile | None, list[str]]:
    """Find the one approved profile all participating observations use."""

    reasons: list[str] = []
    if not observations:
        return None, ["no participating observations"]

    profiles = [o.profile for o in observations]
    approved = generation.axis_profiles
    if approved:
        selected = None
        for profile in approved:
            if all(profile.equivalent(item) for item in profiles):
                selected = profile
                break
        if selected is None:
            reasons.append(
                "observations use axis profiles not approved for generation "
                f"{generation.id}: {[p.to_dict() for p in profiles]}"
            )
            return None, reasons
        return selected, reasons

    if not all(profiles[0].equivalent(item) for item in profiles[1:]):
        reasons.append("participating observations use different axis profiles")
        return None, reasons
    return profiles[0], reasons


def resolve_attitude(
    station: Station,
    generation: StationGeneration,
    marker: Marker,
    observations: Sequence[Observation],
    ell: Ellipsoid | None = None,
) -> tuple[AttitudeResolution | None, list[str]]:
    """Resolve one common attitude for a marker/station-generation pair.

    The same approved axis order must hold for every participating
    observation.  Body-frame observations must also share one approved
    attitude; local-frame observations do not need an attitude.  A candidate
    is accepted only when every participating observation is inside its own
    residual limit.
    """

    if not observations:
        return None, ["no observations"]

    for observation in observations:
        if observation.station_code != station.code:
            return None, [f"observation {observation.id}: wrong station"]
        if observation.marker_id != marker.id:
            return None, [f"observation {observation.id}: wrong marker"]
        if observation.generation and observation.generation != generation.id:
            return None, [
                f"observation {observation.id}: generation {observation.generation!r} "
                f"does not match {generation.id!r}"
            ]

    profile, reasons = _profile_for_generation(generation, observations)
    if profile is None:
        return None, reasons

    if profile.kind == "local":
        if any(o.attitude is not None for o in observations):
            reasons.append("local-frame observations must not carry body attitudes")
        evaluations = tuple(
            _evaluate_with_attitude(o, None, generation, marker, ell, profile)
            for o in observations
        )
        failing = [e for e in evaluations if not e.within_limit]
        if failing:
            reasons.extend(
                f"observation {e.observation.id}: residual {e.residual:.6f} m exceeds "
                f"limit {e.observation.residual_limit:.6f} m"
                for e in failing
            )
            return None, reasons
        # Local frames have no attitude to solve; use the field-approved identity.
        return (
            AttitudeResolution(
                attitude=Attitude(0.0, 0.0, 0.0, "local"),
                profile=profile,
                generation=generation,
                evaluations=evaluations,
                maximum_residual=max(e.residual for e in evaluations),
            ),
            reasons,
        )

    approved_attitudes = generation.attitudes or tuple(
        o.attitude for o in observations if o.attitude is not None
    )
    if not approved_attitudes:
        return None, ["body-frame observations require an approved attitude"]

    candidates = _attitude_candidates(approved_attitudes)
    for candidate in candidates:
        evaluations = tuple(
            _evaluate_with_attitude(o, candidate, generation, marker, ell, profile)
            for o in observations
        )
        if all(e.within_limit for e in evaluations):
            return (
                AttitudeResolution(
                    attitude=candidate,
                    profile=profile,
                    generation=generation,
                    evaluations=evaluations,
                    maximum_residual=max(e.residual for e in evaluations),
                ),
                reasons,
            )
        for evaluation in evaluations:
            if not evaluation.within_limit and evaluation.observation.attitude is not None:
                if evaluation.observation.attitude.key() != candidate.key():
                    reasons.append(
                        f"observation {evaluation.observation.id}: approved field attitude "
                        f"{evaluation.observation.attitude.to_dict()} is not the common attitude"
                    )

    reasons.append("no common attitude keeps every participating observation within its limit")
    return None, reasons


def evaluate_observation(
    station: Station,
    generation: StationGeneration,
    marker: Marker,
    observation: Observation,
    attitude: Attitude | None,
    ell: Ellipsoid | None = None,
    profile: AxisProfile | None = None,
) -> ObservationEvaluation:
    """Evaluate a single observation under an explicit attitude."""

    return _evaluate_with_attitude(observation, attitude, generation, marker, ell, profile)
