"""Common attitude, approved identity and marker reconciliation.

The rules implemented here mirror field handover practice:

* within one instrument generation every survey segment uses one approved
  axis order and sign convention, and every base-station observation from
  that generation shares one field attitude;
* a marker is confirmed only when every raw observation that participates in
  its determination stays inside its own approved residual limit under the
  common attitude of the station generation that received it;
* identities are assigned per physical marker and per station code, and two
  different physical markers may not be handed over under the same name in an
  overlapping period;
* when the evidence admits more than one whole-line explanation, two complete
  handover results are kept instead of choosing arbitrarily;
* when local explanations exist but no single generation can adopt them
  together, the exact remeasurement station and incoming record are reported.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
import json
from itertools import product
from typing import Any, Mapping, Sequence

from ..ellipsoid import Ellipsoid, resolve_ellipsoid
from .attitude import evaluate_observation
from .geometry import position_distance
from .model import (
    Attitude,
    AxisProfile,
    ControlPoint,
    IdentityTicket,
    Marker,
    Observation,
    Station,
    StationGeneration,
    SurveyData,
    SurveyDataError,
)

__all__ = [
    "AssignableSolution",
    "Conflict",
    "MarkerCandidate",
    "MarkerAssessment",
    "StationReport",
    "Assignment",
    "LineTicket",
    "HandoverTicket",
    "RegisterResult",
    "apply_identity_tickets",
    "survey_register",
]


def _hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def _intervals_overlap(
    left: tuple[datetime | None, datetime | None],
    right: tuple[datetime | None, datetime | None],
) -> bool:
    left_from, left_to = left
    right_from, right_to = right
    if left_to is not None and right_from is not None and left_to <= right_from:
        return False
    if right_to is not None and left_from is not None and right_to <= left_from:
        return False
    return True


def _generation_key(station_code: str, generation_id: str) -> str:
    return f"{station_code}\0{generation_id}"


def _parse_generation_key(key: str) -> tuple[str, str]:
    station, generation = key.split("\0", 1)
    return station, generation


def _generation_for_observation(
    station: Station,
    observation: Observation,
) -> StationGeneration | None:
    if observation.generation:
        try:
            return station.generation(observation.generation)
        except SurveyDataError:
            return None
    if observation.epoch is not None:
        matches = [generation for generation in station.generations if generation.contains(observation.epoch)]
        if len(matches) == 1:
            return matches[0]
        return None
    if len(station.generations) == 1:
        return station.generations[0]
    return None


def _observations_for_generation(
    data: SurveyData,
    station: Station,
    generation: StationGeneration,
) -> list[Observation]:
    selected: list[Observation] = []
    for observation in data.observations:
        if observation.station_code != station.code:
            continue
        if not observation.participates_in_base:
            continue
        resolved = _generation_for_observation(station, observation)
        if resolved is not None and resolved.id == generation.id:
            selected.append(observation)
    return selected


def apply_identity_tickets(
    data: SurveyData,
    tickets: Sequence[IdentityTicket],
) -> tuple[SurveyData, list[IdentityTicket], list[str], list[Conflict]]:
    """Apply approved identity slips without changing archived field data.

    A marker ticket may pin the marker's true station/generation and replace
    its ambiguous handover code with the approved identity.  A station ticket
    pins a code to a physical station for a generation or period.  A ticket
    that cannot be matched against the incoming materials becomes a conflict
    instead of a silent rewrite.
    """

    if not tickets:
        return data, [], [], []

    stations = {item.code: item for item in data.stations}
    markers = {item.id: item for item in data.markers}
    conflicts: list[Conflict] = []
    applied: list[IdentityTicket] = []

    new_markers = {marker.id: replace(marker) for marker in data.markers}
    new_stations = {
        station.code: replace(station, generations=[replace(g) for g in station.generations])
        for station in data.stations
    }

    for ticket in tickets:
        if ticket.station_code and ticket.station_code not in stations:
            conflicts.append(
                Conflict(
                    kind="ticket_unknown_station",
                    station_code=ticket.station_code,
                    generation=ticket.generation,
                    marker_id=ticket.marker_id,
                    observation_ids=[],
                    sources=[ticket.source] if ticket.source else [],
                    detail=f"identity ticket {ticket.id!r} names an unknown station code",
                )
            )
            continue
        if ticket.marker_id and ticket.marker_id not in markers:
            conflicts.append(
                Conflict(
                    kind="ticket_unknown_marker",
                    station_code=ticket.station_code,
                    generation=ticket.generation,
                    marker_id=ticket.marker_id,
                    observation_ids=[],
                    sources=[ticket.source] if ticket.source else [],
                    detail=f"identity ticket {ticket.id!r} names an unknown marker",
                )
            )
            continue

        matched_marker = False
        if ticket.marker_id:
            marker = new_markers[ticket.marker_id]
            if ticket.station_code:
                marker.station_code = ticket.station_code
            if ticket.generation:
                marker.generation = ticket.generation
            if ticket.identity:
                marker.code = ticket.identity
            if ticket.photo:
                marker.photo = ticket.photo
            if ticket.epoch is not None:
                marker.valid_from = ticket.epoch
            new_markers[marker.id] = marker
            matched_marker = True

        matched_station = False
        if ticket.station_code:
            station = new_stations[ticket.station_code]
            for generation in station.generations:
                if ticket.generation and generation.id != ticket.generation:
                    continue
                if ticket.epoch is not None and not generation.contains(ticket.epoch):
                    continue
                generation.physical_id = ticket.physical_id
                matched_station = True
            if not matched_station:
                conflicts.append(
                    Conflict(
                        kind="ticket_generation_mismatch",
                        station_code=ticket.station_code,
                        generation=ticket.generation,
                        marker_id=ticket.marker_id,
                        observation_ids=[],
                        sources=[ticket.source] if ticket.source else [],
                        detail=(
                            f"identity ticket {ticket.id!r} does not match a generation/period "
                            f"of station {ticket.station_code!r}"
                        ),
                    )
                )

        if matched_marker or matched_station:
            applied.append(ticket)

    rebuilt = SurveyData.__new__(SurveyData)
    rebuilt.stations = [new_stations[item.code] for item in data.stations]
    rebuilt.markers = [new_markers[item.id] for item in data.markers]
    rebuilt.observations = list(data.observations)
    rebuilt.lines = list(data.lines)
    rebuilt.control_points = list(data.control_points)
    rebuilt.ellipsoid = data.ellipsoid
    rebuilt.field_materials = list(data.field_materials)
    rebuilt.metadata = dict(data.metadata)
    rebuilt.station_identity_conflicts = []
    rebuilt.marker_code_conflicts = []
    SurveyData._check_station_identities(rebuilt)
    SurveyData._check_marker_codes(rebuilt)

    for code, left, right, left_physical, right_physical in rebuilt.station_identity_conflicts:
        conflicts.append(
            Conflict(
                kind="station_identity",
                station_code=code,
                generation=f"{left}/{right}",
                marker_id="",
                observation_ids=[],
                sources=[],
                detail=(
                    f"station code {code!r} is shared by different physical stations "
                    f"({left_physical!r} and {right_physical!r}) in overlapping periods"
                ),
            )
        )
    for code, left, right in rebuilt.marker_code_conflicts:
        conflicts.append(
            Conflict(
                kind="marker_identity",
                station_code="",
                generation="",
                marker_id=f"{left}/{right}",
                observation_ids=[],
                sources=[],
                detail=(
                    f"handover code {code!r} names two physical markers "
                    f"({left!r} and {right!r}) in the same period"
                ),
            )
        )

    return rebuilt, applied, [], conflicts


@dataclass
class AssignableSolution:
    """One accepted common profile and attitude for a whole station generation."""

    station_code: str
    station: Station
    generation: StationGeneration
    profile: AxisProfile
    attitude: Attitude
    evaluations: tuple
    maximum_residual: float
    reported_profiles: tuple[str, ...] = ()
    label_corrections: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return _generation_key(self.station_code, self.generation.id)

    def signature(self) -> tuple:
        return (
            self.key,
            self.profile.kind,
            self.profile.mapping_key(),
            self.attitude.key(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_code": self.station_code,
            "generation": self.generation.id,
            "physical_id": self.generation.physical_id,
            "origin": self.generation.origin.to_dict(),
            "profile": self.profile.to_dict(),
            "attitude": self.attitude.to_dict(),
            "maximum_residual": self.maximum_residual,
            "observation_ids": [item.observation.id for item in self.evaluations],
            "reported_profiles": list(self.reported_profiles),
            "label_corrections": list(self.label_corrections),
            "evaluations": [item.to_dict() for item in self.evaluations],
        }


@dataclass
class StationReport:
    """Result of the common-attitude search for one station generation."""

    station_code: str
    station: Station
    generation: StationGeneration
    solutions: list[AssignableSolution] = field(default_factory=list)
    conflict: "Conflict | None" = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "station_code": self.station_code,
            "generation": self.generation.id,
            "physical_id": self.generation.physical_id,
            "origin": self.generation.origin.to_dict(),
            "solutions": [item.to_dict() for item in self.solutions],
            "notes": list(self.notes),
        }
        if self.conflict is not None:
            result["conflict"] = self.conflict.to_dict()
        return result


@dataclass
class Conflict:
    """An exact reason why one station generation or marker cannot be adopted."""

    kind: str
    station_code: str
    generation: str
    marker_id: str
    observation_ids: list[str]
    sources: list[str]
    detail: str
    attitudes_fit: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "station_code": self.station_code,
            "generation": self.generation,
            "marker_id": self.marker_id,
            "observation_ids": list(self.observation_ids),
            "sources": list(self.sources),
            "detail": self.detail,
            "attitudes_fit": {key: list(value) for key, value in self.attitudes_fit.items()},
        }


@dataclass
class MarkerCandidate:
    """One explanation of a physical marker under a fixed station solution set."""

    marker: Marker
    solution: AssignableSolution
    evaluations: tuple
    maximum_residual: float

    @property
    def station_key(self) -> str:
        return self.solution.key

    def to_dict(self) -> dict[str, Any]:
        return {
            "marker_id": self.marker.id,
            "code": self.marker.code,
            "station_code": self.solution.station_code,
            "generation": self.solution.generation.id,
            "physical_id": self.solution.generation.physical_id,
            "attitude": self.solution.attitude.to_dict(),
            "profile": self.solution.profile.to_dict(),
            "position": self.marker.signed.to_dict(),
            "photo": self.marker.photo,
            "observation_ids": [item.observation.id for item in self.evaluations],
            "maximum_residual": self.maximum_residual,
            "evaluations": [item.to_dict() for item in self.evaluations],
        }


@dataclass
class MarkerAssessment:
    """Every accepted explanation of one physical marker, across alternatives."""

    marker: Marker
    candidates: list[MarkerCandidate] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "marker_id": self.marker.id,
            "code": self.marker.code,
            "candidates": [item.to_dict() for item in self.candidates],
            "conflicts": [item.to_dict() for item in self.conflicts],
        }


@dataclass
class Assignment:
    """One complete whole-line explanation."""

    choices: dict[str, MarkerCandidate]
    station_choices: dict[str, AssignableSolution] = field(default_factory=dict)
    fingerprint: str = ""

    def __post_init__(self) -> None:
        if not self.fingerprint:
            payload = {
                "stations": sorted(
                    (key, solution.signature())
                    for key, solution in self.station_choices.items()
                ),
                "markers": sorted(
                    (marker_id, candidate.solution.key, candidate.marker.code)
                    for marker_id, candidate in self.choices.items()
                ),
            }
            self.fingerprint = _hash(payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "station_solutions": {
                key: solution.to_dict() for key, solution in self.station_choices.items()
            },
            "markers": {
                marker_id: candidate.to_dict()
                for marker_id, candidate in self.choices.items()
            },
        }


@dataclass
class LineTicket:
    """A formal whole-line handover result."""

    line_id: str
    marker_codes: dict[str, str]
    points: list[dict[str, Any]]
    control_points: list[dict[str, Any]]
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "fingerprint": self.fingerprint,
            "marker_codes": dict(self.marker_codes),
            "points": list(self.points),
            "control_points": list(self.control_points),
        }


@dataclass
class HandoverTicket:
    """A complete handover set for all lines under one assignment."""

    assignment: Assignment
    station_solutions: dict[str, AssignableSolution]
    lines: list[LineTicket]
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "assignment": self.assignment.to_dict(),
            "station_solutions": {
                key: solution.to_dict() for key, solution in self.station_solutions.items()
            },
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass
class RegisterResult:
    """The complete result of one reconciliation run."""

    status: str
    markers: dict[str, MarkerAssessment]
    selected: dict[str, MarkerCandidate]
    handovers: list[HandoverTicket]
    conflicts: list[Conflict]
    warnings: list[str] = field(default_factory=list)
    station_reports: dict[str, StationReport] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    tickets_applied: list[IdentityTicket] = field(default_factory=list)

    @property
    def unique(self) -> bool:
        return len(self.handovers) == 1

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": self.status,
            "unique": self.unique,
            "markers": {
                marker_id: assessment.to_dict()
                for marker_id, assessment in self.markers.items()
            },
            "handovers": [handover.to_dict() for handover in self.handovers],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "station_reports": {
                key: report.to_dict() for key, report in self.station_reports.items()
            },
            "tickets_applied": [ticket.to_dict() for ticket in self.tickets_applied],
        }
        if self.warnings:
            result["warnings"] = list(self.warnings)
        if self.notes:
            result["notes"] = list(self.notes)
        return result


# ---------------------------------------------------------------------------
# One station generation: approve one axis order and one common attitude
# ---------------------------------------------------------------------------


def _profile_candidates(
    generation: StationGeneration,
    observations: Sequence[Observation],
) -> tuple[list[AxisProfile], list[str]]:
    notes: list[str] = []
    if generation.axis_profiles:
        return list(generation.axis_profiles), notes
    unique: list[AxisProfile] = []
    for observation in observations:
        if not any(observation.profile.equivalent(item) for item in unique):
            unique.append(observation.profile)
    notes.append("generation has no declared approved axis profile; reported profiles are used")
    return unique, notes


def _solution_for_profile_attitude(
    station: Station,
    generation: StationGeneration,
    observations: Sequence[Observation],
    markers: Mapping[str, Marker],
    profile: AxisProfile,
    attitude: Attitude | None,
    ell: Ellipsoid | None,
) -> AssignableSolution | None:
    evaluations = []
    for observation in observations:
        marker = markers[observation.marker_id]
        evaluation = evaluate_observation(
            station,
            generation,
            marker,
            observation,
            attitude,
            ell,
            profile,
        )
        if observation.photo and marker.photo and observation.photo != marker.photo:
            evaluation.within_limit = False
            evaluation.reason = (
                f"photo {observation.photo!r} does not match signed photo {marker.photo!r}"
            )
        evaluations.append(evaluation)

    if not evaluations or not all(item.within_limit for item in evaluations):
        return None

    reported = tuple(sorted({o.profile.name or str(o.profile.axes) for o in observations}))
    corrections = tuple(
        observation.id
        for observation in observations
        if not observation.profile.equivalent(profile)
    )
    return AssignableSolution(
        station_code=station.code,
        station=station,
        generation=generation,
        profile=profile,
        attitude=attitude or Attitude(0.0, 0.0, 0.0, "local"),
        evaluations=tuple(evaluations),
        maximum_residual=max(item.residual for item in evaluations),
        reported_profiles=reported,
        label_corrections=corrections,
    )


def _station_report(
    data: SurveyData,
    station: Station,
    generation: StationGeneration,
    ell: Ellipsoid | None,
) -> StationReport:
    report = StationReport(station.code, station, generation)
    observations = _observations_for_generation(data, station, generation)
    if not observations:
        report.notes.append("no participating observations for this generation")
        approved = list(generation.axis_profiles)
        if len(approved) == 1:
            profile = approved[0]
            if profile.kind == "local":
                report.solutions.append(
                    AssignableSolution(
                        station_code=station.code,
                        station=station,
                        generation=generation,
                        profile=profile,
                        attitude=Attitude(0.0, 0.0, 0.0, "local"),
                        evaluations=(),
                        maximum_residual=0.0,
                    )
                )
                report.notes.append(
                    "no base observation; the single approved local profile is used "
                    "for control point placement"
                )
            elif len(generation.attitudes) == 1:
                report.solutions.append(
                    AssignableSolution(
                        station_code=station.code,
                        station=station,
                        generation=generation,
                        profile=profile,
                        attitude=generation.attitudes[0],
                        evaluations=(),
                        maximum_residual=0.0,
                    )
                )
                report.notes.append(
                    "no base observation; the single approved body profile and "
                    "attitude are used for control point placement"
                )
        elif approved:
            report.notes.append(
                "no base observation and several approved profiles; a unique "
                "control placement cannot be chosen"
            )
        return report

    markers = {marker.id: marker for marker in data.markers}
    missing = sorted({item.marker_id for item in observations if item.marker_id not in markers})
    if missing:
        report.conflict = Conflict(
            kind="missing_marker",
            station_code=station.code,
            generation=generation.id,
            marker_id=missing[0],
            observation_ids=[
                item.id for item in observations if item.marker_id == missing[0]
            ],
            sources=sorted(
                {
                    item.source
                    for item in observations
                    if item.marker_id == missing[0] and item.source
                }
            ),
            detail=f"marker {missing[0]!r} has no physical record in the incoming materials",
        )
        return report

    profiles, notes = _profile_candidates(generation, observations)
    report.notes.extend(notes)
    if not profiles:
        report.conflict = Conflict(
            kind="unapproved_axis_mix",
            station_code=station.code,
            generation=generation.id,
            marker_id=observations[0].marker_id,
            observation_ids=[item.id for item in observations],
            sources=sorted({item.source for item in observations if item.source}),
            detail=(
                "observations use conflicting axis orders and none is approved "
                "for the generation"
            ),
        )
        return report

    local_profiles = [profile for profile in profiles if profile.kind == "local"]
    body_profiles = [profile for profile in profiles if profile.kind == "body"]

    for profile in local_profiles:
        solution = _solution_for_profile_attitude(
            station, generation, observations, markers, profile, None, ell
        )
        if solution is not None:
            report.solutions.append(solution)

    if body_profiles:
        approved_attitudes = list(generation.attitudes)
        if not approved_attitudes:
            reported = [item.attitude for item in observations if item.attitude is not None]
            unique: list[Attitude] = []
            for attitude in reported:
                if not any(attitude.key() == item.key() for item in unique):
                    unique.append(attitude)
            approved_attitudes = unique
            if approved_attitudes:
                report.notes.append(
                    "generation has no declared approved attitude; reported field "
                    "attitudes are used"
                )
        if not approved_attitudes:
            report.conflict = Conflict(
                kind="missing_attitude",
                station_code=station.code,
                generation=generation.id,
                marker_id=observations[0].marker_id,
                observation_ids=[item.id for item in observations],
                sources=sorted({item.source for item in observations if item.source}),
                detail="body-frame generation requires a field-approved attitude",
            )
            return report

        for profile in body_profiles:
            for attitude in approved_attitudes:
                solution = _solution_for_profile_attitude(
                    station, generation, observations, markers, profile, attitude, ell
                )
                if solution is not None:
                    report.solutions.append(solution)

    if not report.solutions:
        fit_map: dict[str, list[str]] = {}
        all_evaluations = []
        for profile in profiles:
            if profile.kind == "body":
                attitudes = list(generation.attitudes)
                if not attitudes:
                    attitudes = [
                        item.attitude
                        for item in observations
                        if item.attitude is not None
                    ]
            else:
                attitudes = [None]
            for attitude in attitudes:
                label = "local" if attitude is None else f"{attitude.yaw}/{attitude.pitch}/{attitude.roll}"
                evaluations = [
                    evaluate_observation(
                        station,
                        generation,
                        markers[observation.marker_id],
                        observation,
                        attitude,
                        ell,
                        profile,
                    )
                    for observation in observations
                ]
                fit_map.setdefault(label, [])
                fit_map[label].extend(
                    item.observation.id for item in evaluations if item.within_limit
                )
                all_evaluations.extend(evaluations)

        detail_parts = []
        for observation in observations:
            best = min(
                (item for item in all_evaluations if item.observation.id == observation.id),
                key=lambda item: item.residual,
            )
            detail_parts.append(
                f"{observation.id}: best residual {best.residual:.6f} m exceeds "
                f"limit {observation.residual_limit:.6f} m"
            )
        failing_ids = sorted({item.observation.id for item in all_evaluations if not item.within_limit})
        report.conflict = Conflict(
            kind="no_common_attitude",
            station_code=station.code,
            generation=generation.id,
            marker_id=observations[0].marker_id,
            observation_ids=failing_ids or [item.id for item in observations],
            sources=sorted({item.source for item in observations if item.source}),
            detail="; ".join(detail_parts),
            attitudes_fit=fit_map,
        )

    unique_solutions = []
    seen = set()
    for solution in report.solutions:
        signature = solution.signature()
        if signature in seen:
            continue
        seen.add(signature)
        unique_solutions.append(solution)
    report.solutions = unique_solutions
    if report.solutions:
        report.notes.append(
            f"{len(report.solutions)} accepted common profile/attitude combination(s)"
        )
    return report


# ---------------------------------------------------------------------------
# Whole-line explanations under one fixed set of station solutions
# ---------------------------------------------------------------------------


def _relevant_generation_keys(
    data: SurveyData,
    reports: Mapping[str, StationReport],
    conflicts: list[Conflict],
) -> list[str]:
    keys: set[str] = set()
    stations = {station.code: station for station in data.stations}

    def add_observation(observation: Observation, context: str) -> None:
        station = stations.get(observation.station_code)
        if station is None:
            conflicts.append(
                Conflict(
                    kind="unknown_station",
                    station_code=observation.station_code,
                    generation=observation.generation,
                    marker_id=observation.marker_id,
                    observation_ids=[observation.id],
                    sources=[observation.source] if observation.source else [],
                    detail=f"{context}: observation {observation.id!r} names an unknown station code",
                )
            )
            return
        generation = _generation_for_observation(station, observation)
        if generation is None:
            conflicts.append(
                Conflict(
                    kind="generation_ambiguous",
                    station_code=station.code,
                    generation=observation.generation,
                    marker_id=observation.marker_id,
                    observation_ids=[observation.id],
                    sources=[observation.source] if observation.source else [],
                    detail=(
                        f"{context}: observation {observation.id!r} cannot be tied to one "
                        f"valid generation of station {station.code!r}"
                    ),
                )
            )
            return
        key = _generation_key(station.code, generation.id)
        if key not in reports:
            conflicts.append(
                Conflict(
                    kind="missing_station_report",
                    station_code=station.code,
                    generation=generation.id,
                    marker_id=observation.marker_id,
                    observation_ids=[observation.id],
                    sources=[observation.source] if observation.source else [],
                    detail=f"{context}: no report for station generation {station.code}/{generation.id}",
                )
            )
            return
        keys.add(key)

    for observation in data.observations:
        if observation.participates_in_base:
            add_observation(observation, "base determination")
    for point in data.control_points:
        add_observation(point.observation, "control point")
    for line in data.lines:
        if line.station_code:
            station = stations.get(line.station_code)
            if station is None:
                conflicts.append(
                    Conflict(
                        kind="unknown_station",
                        station_code=line.station_code,
                        generation=line.generation,
                        marker_id="",
                        observation_ids=[],
                        sources=[],
                        detail=f"line {line.id!r} names an unknown station code",
                    )
                )
                continue
            generation = None
            if line.generation:
                try:
                    generation = station.generation(line.generation)
                except SurveyDataError:
                    generation = None
            elif len(station.generations) == 1:
                generation = station.generations[0]
            if generation is not None:
                keys.add(_generation_key(station.code, generation.id))
    return sorted(keys)


def _station_combinations(
    report_options: Mapping[str, list[AssignableSolution]],
    limit: int,
) -> tuple[list[dict[str, AssignableSolution]], bool]:
    keys = sorted(report_options)
    combinations: list[dict[str, AssignableSolution]] = []
    if any(not report_options[key] for key in keys):
        return [], False
    for values in product(*(report_options[key] for key in keys)):
        combinations.append(dict(zip(keys, values)))
        if len(combinations) >= limit:
            return combinations, True
    return combinations, False


def _marker_candidates_for_combo(
    data: SurveyData,
    marker: Marker,
    combo: Mapping[str, AssignableSolution],
    reports: Mapping[str, StationReport],
    stations: Mapping[str, Station],
    ell: Ellipsoid | None,
) -> tuple[list[MarkerCandidate], list[Conflict]]:
    participating = [
        item
        for item in data.observations
        if item.marker_id == marker.id and item.participates_in_base
    ]
    if not participating:
        return [], [
            Conflict(
                kind="no_base_observation",
                station_code=marker.station_code,
                generation=marker.generation,
                marker_id=marker.id,
                observation_ids=[],
                sources=[],
                detail=(
                    f"marker {marker.id!r} has no participating base observation; "
                    "only control observations are present"
                ),
            )
        ]

    true_stations = (
        {marker.station_code}
        if marker.station_code
        else {item.station_code for item in participating}
    )
    candidates: list[MarkerCandidate] = []
    conflicts: list[Conflict] = []
    true_solutions: list[AssignableSolution] = []

    for station_code in sorted(true_stations):
        station = stations.get(station_code)
        if station is None:
            continue
        station_obs = [item for item in participating if item.station_code == station_code]
        if not station_obs:
            continue
        generation_ids = set()
        for observation in station_obs:
            generation = _generation_for_observation(station, observation)
            if generation is None:
                conflicts.append(
                    Conflict(
                        kind="generation_ambiguous",
                        station_code=station_code,
                        generation=observation.generation,
                        marker_id=marker.id,
                        observation_ids=[observation.id],
                        sources=[observation.source] if observation.source else [],
                        detail=(
                            f"marker {marker.id!r}: observation {observation.id!r} cannot be "
                            f"tied to one valid generation of station {station_code!r}"
                        ),
                    )
                )
                continue
            generation_ids.add(generation.id)
        if len(generation_ids) > 1:
            conflicts.append(
                Conflict(
                    kind="generation_ambiguous",
                    station_code=station_code,
                    generation=",".join(sorted(generation_ids)),
                    marker_id=marker.id,
                    observation_ids=[item.id for item in station_obs],
                    sources=sorted({item.source for item in station_obs if item.source}),
                    detail=(
                        f"marker {marker.id!r} is observed in several generations of "
                        f"station {station_code!r}; one effective generation is required"
                    ),
                )
            )
            continue
        for generation_id in generation_ids:
            key = _generation_key(station_code, generation_id)
            solution = combo.get(key)
            if solution is None:
                continue
            true_solutions.append(solution)

    if not true_solutions:
        conflicts.append(
            Conflict(
                kind="no_identity",
                station_code=marker.station_code,
                generation=marker.generation,
                marker_id=marker.id,
                observation_ids=[item.id for item in participating],
                sources=sorted({item.source for item in participating if item.source}),
                detail=(
                    f"marker {marker.id!r} has no accepted common station generation"
                ),
            )
        )
        return [], conflicts

    for solution in true_solutions:
        evaluations = []
        failed = False
        for observation in participating:
            station = stations.get(observation.station_code)
            if station is None:
                failed = True
                break
            generation = _generation_for_observation(station, observation)
            if generation is None:
                failed = True
                break
            other = combo.get(_generation_key(station.code, generation.id))
            if other is None:
                failed = True
                break
            evaluation = evaluate_observation(
                other.station,
                other.generation,
                marker,
                observation,
                other.attitude,
                ell,
                other.profile,
            )
            if observation.photo and marker.photo and observation.photo != marker.photo:
                evaluation.within_limit = False
                evaluation.reason = (
                    f"photo {observation.photo!r} does not match signed photo "
                    f"{marker.photo!r}"
                )
            evaluations.append(evaluation)
            if not evaluation.within_limit:
                failed = True

        if failed:
            failing = [item for item in evaluations if not item.within_limit]
            conflicts.append(
                Conflict(
                    kind="marker_residual",
                    station_code=solution.station_code,
                    generation=solution.generation.id,
                    marker_id=marker.id,
                    observation_ids=[item.observation.id for item in failing]
                    or [item.id for item in participating],
                    sources=sorted(
                        {
                            item.observation.source
                            for item in failing
                            if item.observation.source
                        }
                    ),
                    detail=(
                        f"marker {marker.id!r}: "
                        + "; ".join(
                            f"{item.observation.id} residual {item.residual:.6f} m > "
                            f"{item.observation.residual_limit:.6f} m"
                            for item in failing
                        )
                    ),
                )
            )
            continue

        candidates.append(
            MarkerCandidate(
                marker=marker,
                solution=solution,
                evaluations=tuple(evaluations),
                maximum_residual=max(item.residual for item in evaluations),
            )
        )

    return candidates, conflicts


def _identity_collision(
    choices: Mapping[str, MarkerCandidate],
) -> tuple[str, str, str] | None:
    ordered = sorted(choices.values(), key=lambda candidate: candidate.marker.id)
    for index, left in enumerate(ordered):
        for right in ordered[index + 1 :]:
            if left.marker.code != right.marker.code:
                continue
            if _intervals_overlap(
                (left.marker.valid_from, left.marker.valid_to),
                (right.marker.valid_from, right.marker.valid_to),
            ):
                return (left.marker.code, left.marker.id, right.marker.id)
    return None


@dataclass
class _MarkerOptions:
    marker: Marker
    candidates: list[MarkerCandidate] = field(default_factory=list)


def _enumerate_marker_choices(
    options: Mapping[str, _MarkerOptions],
    station_choices: Mapping[str, AssignableSolution],
    limit: int,
) -> tuple[list[Assignment], bool, list[Conflict]]:
    ordered = sorted(
        (item.marker for item in options.values()),
        key=lambda marker: (len(options[marker.id].candidates), marker.id),
    )
    assignments: list[Assignment] = []
    invalid: list[Conflict] = []
    truncated = False
    seen: set[str] = set()

    if any(not options[marker.id].candidates for marker in ordered):
        return [], False, invalid

    def walk(index: int, chosen: dict[str, MarkerCandidate]) -> None:
        nonlocal truncated
        if truncated:
            return
        if index == len(ordered):
            collision = _identity_collision(chosen)
            if collision is not None:
                code, left, right = collision
                invalid.append(
                    Conflict(
                        kind="handover_code_collision",
                        station_code="",
                        generation="",
                        marker_id=f"{left}/{right}",
                        observation_ids=[],
                        sources=[],
                        detail=(
                            f"handover code {code!r} would name two physical markers "
                            f"({left!r} and {right!r}) in the same period"
                        ),
                    )
                )
                return
            assignment = Assignment(dict(chosen), dict(station_choices))
            if assignment.fingerprint in seen:
                return
            seen.add(assignment.fingerprint)
            assignments.append(assignment)
            if len(assignments) >= limit:
                truncated = True
            return
        marker = ordered[index]
        for candidate in options[marker.id].candidates:
            chosen[marker.id] = candidate
            walk(index + 1, chosen)
            chosen.pop(marker.id, None)
            if truncated:
                return

    walk(0, {})
    return assignments, truncated, invalid


def _control_point_row(
    point: ControlPoint,
    assignment: Assignment,
    ell: Ellipsoid | None,
) -> dict[str, Any]:
    key = None
    if point.observation.generation:
        key = _generation_key(point.observation.station_code, point.observation.generation)
    else:
        for candidate_key, solution in assignment.station_choices.items():
            if solution.station_code != point.observation.station_code:
                continue
            resolved = _generation_for_observation(solution.station, point.observation)
            if resolved is not None and resolved.id == solution.generation.id:
                key = candidate_key
                break
    solution = assignment.station_choices.get(key) if key else None
    if solution is None:
        return {
            "control_point": point.id,
            "marker": point.marker_id,
            "observation": point.observation.id,
            "status": "conflict",
            "detail": (
                "the formal handover does not contain one common station solution for "
                f"{point.observation.station_code!r}/{point.observation.generation!r}"
            ),
        }

    reference = point.signed
    if reference is None:
        candidate = assignment.choices.get(point.marker_id)
        if candidate is None:
            return {
                "control_point": point.id,
                "marker": point.marker_id,
                "observation": point.observation.id,
                "station_code": solution.station_code,
                "generation": solution.generation.id,
                "status": "conflict",
                "detail": (
                    "control point signed position is missing and no handover marker exists"
                ),
            }
        reference = candidate.marker.signed

    check_marker = Marker(
        id=point.marker_id,
        code=point.marker_id,
        signed=reference,
        photo=point.observation.photo,
        station_code=solution.station_code,
    )
    evaluation = evaluate_observation(
        solution.station,
        solution.generation,
        check_marker,
        point.observation,
        solution.attitude,
        ell,
        solution.profile,
    )
    deviation = position_distance(evaluation.position, reference, ell)
    status = "ok" if deviation <= point.max_deviation + 1e-9 else "deviation"
    return {
        "control_point": point.id,
        "marker": point.marker_id,
        "observation": point.observation.id,
        "station_code": solution.station_code,
        "generation": solution.generation.id,
        "attitude": solution.attitude.to_dict(),
        "profile": solution.profile.to_dict(),
        "position": evaluation.position.to_dict(),
        "signed_position": reference.to_dict(),
        "deviation": deviation,
        "max_deviation": point.max_deviation,
        "residual": evaluation.residual,
        "status": status,
    }


def _build_handover(
    data: SurveyData,
    assignment: Assignment,
    ell: Ellipsoid | None,
) -> tuple[HandoverTicket | None, list[Conflict]]:
    conflicts: list[Conflict] = []
    line_tickets: list[LineTicket] = []

    for line in data.lines:
        points: list[dict[str, Any]] = []
        marker_codes: dict[str, str] = {}
        for marker_id in line.markers:
            candidate = assignment.choices.get(marker_id)
            if candidate is None:
                conflicts.append(
                    Conflict(
                        kind="line_marker_unresolved",
                        station_code=line.station_code,
                        generation=line.generation,
                        marker_id=marker_id,
                        observation_ids=[],
                        sources=[],
                        detail=(
                            f"line {line.id!r}: marker {marker_id!r} has no confirmed identity"
                        ),
                    )
                )
                continue
            marker_codes[marker_id] = candidate.marker.code
            points.append(
                {
                    "marker": marker_id,
                    "code": candidate.marker.code,
                    "station_code": candidate.solution.station_code,
                    "generation": candidate.solution.generation.id,
                    "physical_id": candidate.solution.generation.physical_id,
                    "attitude": candidate.solution.attitude.to_dict(),
                    "profile": candidate.solution.profile.to_dict(),
                    "position": candidate.marker.signed.to_dict(),
                    "photo": candidate.marker.photo,
                    "residual": candidate.maximum_residual,
                    "observations": [item.observation.id for item in candidate.evaluations],
                    "status": "confirmed",
                }
            )

        control_rows: list[dict[str, Any]] = []
        for point in data.control_points:
            if point.line_id and point.line_id != line.id:
                continue
            if not point.line_id and point.marker_id not in line.markers:
                continue
            row = _control_point_row(point, assignment, ell)
            control_rows.append(row)
            if row.get("status") != "ok":
                conflicts.append(
                    Conflict(
                        kind="control_point_deviation",
                        station_code=row.get("station_code", point.observation.station_code),
                        generation=row.get("generation", point.observation.generation),
                        marker_id=point.marker_id,
                        observation_ids=[point.observation.id],
                        sources=[point.observation.source] if point.observation.source else [],
                        detail=row.get("detail")
                        or (
                            f"control point {point.id!r}: deviation "
                            f"{row.get('deviation', float('nan')):.6f} m exceeds "
                            f"{point.max_deviation:.6f} m"
                        ),
                    )
                )

        payload = {
            "line_id": line.id,
            "marker_codes": marker_codes,
            "points": points,
            "control_points": control_rows,
        }
        line_tickets.append(
            LineTicket(
                line_id=line.id,
                marker_codes=marker_codes,
                points=points,
                control_points=control_rows,
                fingerprint=_hash(payload),
            )
        )

    if conflicts:
        return None, conflicts

    payload = {
        "assignment": assignment.fingerprint,
        "station_solutions": {
            key: solution.to_dict() for key, solution in assignment.station_choices.items()
        },
        "lines": [ticket.to_dict() for ticket in line_tickets],
    }
    return (
        HandoverTicket(
            assignment=assignment,
            station_solutions=dict(assignment.station_choices),
            lines=line_tickets,
            fingerprint=_hash(payload),
        ),
        conflicts,
    )


def survey_register(
    data: SurveyData,
    *,
    ell: Ellipsoid | None = None,
    tickets: Sequence[IdentityTicket] = (),
    max_alternatives: int = 2,
    combination_limit: int = 256,
    assignment_limit: int = 128,
) -> RegisterResult:
    """Reconcile a full survey packet into marker and line handovers."""

    if ell is None and data.ellipsoid:
        ell = resolve_ellipsoid(None) if data.ellipsoid == "wgs84" else Ellipsoid.from_name(data.ellipsoid)
    else:
        ell = resolve_ellipsoid(ell)

    working, applied, ticket_warnings, ticket_conflicts = apply_identity_tickets(data, tickets)
    stations = {station.code: station for station in working.stations}
    markers = {marker.id: marker for marker in working.markers}

    station_reports: dict[str, StationReport] = {}
    conflicts: list[Conflict] = list(ticket_conflicts)
    warnings: list[str] = list(ticket_warnings)
    notes: list[str] = []

    for station in working.stations:
        for generation in station.generations:
            key = _generation_key(station.code, generation.id)
            report = _station_report(working, station, generation, ell)
            station_reports[key] = report
            if report.conflict is not None:
                conflicts.append(report.conflict)
            if report.solutions:
                notes.append(
                    f"station {station.code} generation {generation.id}: "
                    f"{len(report.solutions)} accepted common profile/attitude combination(s)"
                )

    relevant_keys = _relevant_generation_keys(working, station_reports, conflicts)
    report_options: dict[str, list[AssignableSolution]] = {}
    for key in relevant_keys:
        report = station_reports[key]
        report_options[key] = list(report.solutions)
        if not report.solutions and report.conflict is not None and report.conflict not in conflicts:
            conflicts.append(report.conflict)

    combos, combos_truncated = _station_combinations(report_options, combination_limit)
    if combos_truncated:
        notes.append(
            f"station profile/attitude combination enumeration reached {combination_limit}; "
            "the remaining alternatives were not examined"
        )

    assessments: dict[str, MarkerAssessment] = {
        marker.id: MarkerAssessment(marker) for marker in working.markers
    }
    candidate_signatures: dict[str, set[tuple]] = {
        marker.id: set() for marker in working.markers
    }
    combo_conflicts: list[Conflict] = []
    assignments: list[Assignment] = []
    assignments_truncated = False

    if not relevant_keys:
        conflicts.append(
            Conflict(
                kind="no_observations",
                station_code="",
                generation="",
                marker_id="",
                observation_ids=[],
                sources=[],
                detail="the packet contains no participating base observation or control point",
            )
        )
        combos = []

    for combo in combos:
        options: dict[str, _MarkerOptions] = {}
        combo_failures: list[Conflict] = []
        for marker in working.markers:
            if marker.id not in {item.marker_id for item in working.observations if item.participates_in_base}:
                options[marker.id] = _MarkerOptions(marker)
                continue
            candidates, marker_conflicts = _marker_candidates_for_combo(
                working, marker, combo, station_reports, stations, ell
            )
            options[marker.id] = _MarkerOptions(marker, candidates)
            for candidate in candidates:
                signature = (
                    candidate.solution.signature(),
                    candidate.marker.code,
                    candidate.marker.photo,
                )
                if signature not in candidate_signatures[marker.id]:
                    candidate_signatures[marker.id].add(signature)
                    assessments[marker.id].candidates.append(candidate)
            combo_failures.extend(marker_conflicts)

        local_assignments, truncated, identity_conflicts = _enumerate_marker_choices(
            options, combo, assignment_limit
        )
        assignments_truncated = assignments_truncated or truncated
        assignments.extend(local_assignments)
        combo_conflicts.extend(identity_conflicts)
        if not local_assignments:
            combo_conflicts.extend(combo_failures)

    if assignments_truncated:
        notes.append(
            f"marker assignment enumeration reached {assignment_limit}; only the first "
            "complete explanations were kept"
        )

    handovers: list[HandoverTicket] = []
    handover_conflicts: list[Conflict] = []
    for assignment in assignments:
        handover, failures = _build_handover(working, assignment, ell)
        handover_conflicts.extend(failures)
        if handover is not None:
            handovers.append(handover)
        if len(handovers) >= max_alternatives:
            break

    distinct: list[HandoverTicket] = []
    seen_handovers: set[str] = set()
    for handover in handovers:
        if handover.fingerprint in seen_handovers:
            continue
        seen_handovers.add(handover.fingerprint)
        distinct.append(handover)
        if len(distinct) >= max_alternatives:
            break
    handovers = distinct

    if not handovers:
        conflicts.extend(combo_conflicts)
        conflicts.extend(handover_conflicts)
        if not combo_conflicts and not handover_conflicts:
            # Every marker may have had candidates but no complete whole-line
            # assignment survived the identity check.  Report the exact pins.
            for marker in working.markers:
                if any(item.participates_in_base for item in working.observations if item.marker_id == marker.id):
                    conflicts.extend(assessments[marker.id].conflicts)
    else:
        uncovered = [
            marker.id
            for marker in working.markers
            if marker.id not in handovers[0].assignment.choices
            and any(item.participates_in_base for item in working.observations if item.marker_id == marker.id)
        ]
        for marker_id in uncovered:
            conflicts.extend(assessments[marker_id].conflicts)
        if len(handovers) > 1:
            notes.append(
                f"{len(handovers)} complete whole-line handover results; both are kept"
            )

    if handovers:
        status = "confirmed" if len(handovers) == 1 else "ambiguous"
    elif conflicts:
        status = "conflict"
    else:
        status = "unresolved"

    selected = handovers[0].assignment.choices if handovers else {}

    relevant_station_codes = {key.split("\0", 1)[0] for key in report_options}
    selected_marker_ids = set(selected) if selected else set()

    identity_conflicts: list[Conflict] = []
    used_station_keys = set()
    if handovers:
        for handover in handovers:
            used_station_keys.update(handover.station_solutions)
    elif report_options:
        used_station_keys.update(report_options)
    for code, left, right, left_physical, right_physical in working.station_identity_conflicts:
        if code not in relevant_station_codes:
            continue
        used_pair = {f"{code}\0{left}", f"{code}\0{right}"} & used_station_keys
        if not used_pair:
            continue
        identity_conflicts.append(
            Conflict(
                kind="station_identity",
                station_code=code,
                generation=f"{left}/{right}",
                marker_id="",
                observation_ids=[],
                sources=[],
                detail=(
                    f"station code {code!r} names different physical stations "
                    f"({left_physical!r} and {right_physical!r}) in overlapping periods"
                ),
            )
        )
    for code, left, right in working.marker_code_conflicts:
        if not ({left, right} & selected_marker_ids):
            continue
        identity_conflicts.append(
            Conflict(
                kind="marker_identity",
                station_code="",
                generation="",
                marker_id=f"{left}/{right}",
                observation_ids=[],
                sources=[],
                detail=(
                    f"handover code {code!r} names physical markers {left!r} and "
                    f"{right!r} in the same period"
                ),
            )
        )
    conflicts.extend(identity_conflicts)

    unique_conflicts: list[Conflict] = []
    seen_conflicts: set[str] = set()
    for conflict in conflicts:
        fingerprint = _hash(conflict.to_dict())
        if fingerprint in seen_conflicts:
            continue
        seen_conflicts.add(fingerprint)
        unique_conflicts.append(conflict)

    return RegisterResult(
        status=status,
        markers=assessments,
        selected=selected,
        handovers=handovers,
        conflicts=unique_conflicts,
        warnings=warnings,
        station_reports=station_reports,
        notes=notes,
        tickets_applied=applied,
    )
