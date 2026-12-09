"""High-level entry point for formal multi-batch calibration.

This facade wires the records, the native Kalman scorer, the exact
constrained allocation engine and the persistent ledger into one call so
the surveying team can submit a batch of independently powered-on tracks
and receive the sealed formal output.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._allocation import AllocationEngine, NoFeasibleCombination
from ._ledger import CalibrationLedger, CalibrationRound
from ._models import (
    CalibrationInput,
    DeviceLicense,
    NoiseLevel,
    Ticket,
    Trajectory,
)
from ._scoring import AcceptanceInspection

__all__ = [
    "CalibrationOutput",
    "CalibrationService",
    "calibrate",
    "NoFeasibleCombination",
]


@dataclass(frozen=True)
class CalibrationOutput:
    """The sealed package handed back to the surveying team.

    It contains the actually approved shared (ticket) configuration, the
    original trajectories (never concatenated) and the provenance of every
    score.  Acceptance tracks appear only as standalone inspection results.
    """

    round: CalibrationRound
    input: CalibrationInput

    @property
    def shared_configuration(self):
        """Actually approved shared ticket configuration in use."""
        return self.round.shared_configuration

    @property
    def raw_trajectories(self) -> tuple[Trajectory, ...]:
        """The original tracks, untouched and kept individually separate."""
        return self.input.trajectories

    @property
    def acceptance_inspections(self) -> tuple[AcceptanceInspection, ...]:
        return self.round.acceptance

    @property
    def score_source(self) -> str:
        return self.round.source


class CalibrationService:
    """Stateful service wrapping a ledger and an allocation engine."""

    def __init__(
        self,
        ledger_path: str | None = None,
        engine: AllocationEngine | None = None,
    ) -> None:
        self.ledger = CalibrationLedger(path=ledger_path, engine=engine)

    def register_priority(self, *assignments) -> tuple:
        """Record the ledger-given combination priority used to break ties."""
        return self.ledger.register_priority(*assignments)

    def calibrate(
        self,
        calibration_input: CalibrationInput,
        fixed_assignment=None,
    ) -> CalibrationOutput:
        """Seal (or reopen) the formal combination for one input."""
        round_ = self.ledger.seal(
            calibration_input,
            fixed_assignment=fixed_assignment,
        )
        return CalibrationOutput(round=round_, input=calibration_input)

    def supplement(
        self,
        previous: CalibrationInput,
        new_tickets: tuple[Ticket, ...],
    ) -> CalibrationOutput:
        """Apply a supplementary ticket batch surgically."""
        round_ = self.ledger.supplement(previous, tuple(new_tickets))
        updated = CalibrationInput(
            levels=previous.levels,
            licenses=previous.licenses,
            tickets=tuple(previous.tickets) + tuple(new_tickets),
            trajectories=previous.trajectories,
        )
        return CalibrationOutput(round=round_, input=updated)


def calibrate(
    calibration_input: CalibrationInput,
    ledger_path: str | None = None,
    priority_assignments: tuple | None = None,
) -> CalibrationOutput:
    """Convenience wrapper for a one-shot formal calibration.

    Parameters
    ----------
    calibration_input : CalibrationInput
        The levels, licenses, tickets and trajectories of this round.
    ledger_path : str, optional
        Where to persist the signed ledger (in-memory when omitted).
    priority_assignments : tuple of mappings, optional
        Ledger-given combination priority order for breaking exact ties.
    """
    service = CalibrationService(ledger_path=ledger_path)
    if priority_assignments:
        service.register_priority(*priority_assignments)
    return service.calibrate(calibration_input)
