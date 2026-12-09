"""Field survey reconciliation and handover support.

The subsystem turns WGS84 marker positions, raw station observations and
field-approved attitudes into a marker register and reproducible handover
tickets.  It builds on the coordinate transforms in :mod:`pymap3d` and keeps
antimeridian and polar origins in the field frame.
"""

from __future__ import annotations

from .model import (
    Attitude,
    AxisProfile,
    ControlPoint,
    Geodetic,
    IdentityTicket,
    Line,
    Marker,
    Observation,
    Station,
    StationGeneration,
    SurveyData,
    SurveyDataError,
    axis_profile_candidates,
    dump_survey,
    load_survey,
)
from .reconcile import (
    Assignment,
    Conflict,
    HandoverTicket,
    LineTicket,
    MarkerAssessment,
    MarkerCandidate,
    RegisterResult,
    apply_identity_tickets,
    survey_register,
)
from .geometry import (
    angular_difference,
    body_reading_to_enu,
    enu_at_origin,
    enu_from_axis_reading,
    enu_to_axis_reading,
    enu_to_body_reading,
    geodetic_at_offset,
    longitude_near,
    position_distance,
    reading_to_enu,
    wrap_longitude,
)
from .attitude import evaluate_observation, resolve_attitude


def __getattr__(name: str):
    """Load document helpers lazily so ``python -m ...handover`` runs cleanly."""

    if name in {
        "document_conflicts",
        "document_register",
        "list_versions",
        "reopen_version",
        "reissue_version",
        "write_handover",
    }:
        from . import handover

        return getattr(handover, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "Assignment",
    "Attitude",
    "AxisProfile",
    "Conflict",
    "ControlPoint",
    "Geodetic",
    "HandoverTicket",
    "IdentityTicket",
    "Line",
    "LineTicket",
    "Marker",
    "MarkerAssessment",
    "MarkerCandidate",
    "Observation",
    "RegisterResult",
    "Station",
    "StationGeneration",
    "SurveyData",
    "SurveyDataError",
    "apply_identity_tickets",
    "angular_difference",
    "axis_profile_candidates",
    "body_reading_to_enu",
    "dump_survey",
    "enu_at_origin",
    "enu_from_axis_reading",
    "enu_to_axis_reading",
    "enu_to_body_reading",
    "evaluate_observation",
    "geodetic_at_offset",
    "document_conflicts",
    "document_register",
    "list_versions",
    "reopen_version",
    "reissue_version",
    "write_handover",
    "load_survey",
    "longitude_near",
    "position_distance",
    "reading_to_enu",
    "resolve_attitude",
    "survey_register",
    "wrap_longitude",
]
