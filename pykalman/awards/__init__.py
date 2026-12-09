"""Ticket-constrained, native-Kalman-scored multi-batch calibration.

This subpackage implements the formal calibration workflow used for several
independently powered-on batches of surveying devices:

* :class:`NoiseLevel`      - one approved observation-noise setting,
* :class:`DeviceLicense`   - per-device permitted settings,
* :class:`Ticket`          - shared authorization (covered groups +
  simultaneous-use allowance per level),
* :class:`Trajectory`      - one independently powered-on track with its own
  initial state, scored on its raw observations (never concatenated),
* :class:`CalibrationInput` - the full incoming paperwork,
* :class:`TrajectoryScorer`- native :math:`p(y)` via
  :meth:`pykalman.KalmanFilter.loglikelihood`,
* :class:`AllocationEngine`- exact MILP allocation under every ticket
  constraint, maximizing the joint native log-likelihood,
* :class:`CalibrationLedger` - append-only, crash-safe, order-independent
  signed record book with a bounded per-track score cache and surgical
  supplementary tickets,
* :class:`CalibrationService` / :func:`calibrate` - one-call entry points.

Acceptance archive trajectories (``acceptance=True``) never enter fitting or
the joint objective; they only receive standalone inspection results.
"""

from ._allocation import (
    AllocationEngine,
    NoFeasibleCombination,
    TicketUsage,
    configuration_key,
)
from ._ledger import (
    CalibrationLedger,
    CalibrationRound,
    canonical_input_digest,
    trajectory_digest,
)
from ._models import (
    CalibrationInput,
    DeviceLicense,
    NoiseLevel,
    Ticket,
    Trajectory,
)
from ._scoring import AcceptanceInspection, TrajectoryScorer
from ._service import CalibrationOutput, CalibrationService, calibrate

__all__ = [
    "AllocationEngine",
    "AcceptanceInspection",
    "CalibrationInput",
    "CalibrationLedger",
    "CalibrationOutput",
    "CalibrationRound",
    "CalibrationService",
    "Ticket",
    "TicketUsage",
    "DeviceLicense",
    "NoiseLevel",
    "NoFeasibleCombination",
    "Trajectory",
    "TrajectoryScorer",
    "calibrate",
    "canonical_input_digest",
    "configuration_key",
]
