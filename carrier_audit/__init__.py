"""Carrier-presence reconstruction for RFC2217 serial record windows.

The package turns an archived connection window (bridge modem-state messages,
byte positions on one time axis, bridge pin-read slots, mask changes and the
meter-sheet ordering) into determinate carrier classifications, correction
offset resolution and per-byte clock/carrier evidence.

Only the Python standard library is required; the RFC2217 wire constants and
the native bridge state machine come from :mod:`serial.rfc2217`.
"""

from .model import (
    CaseError,
    Gate,
    CorrectionSpec,
    PinRead,
    Window,
    load_window,
    load_correction,
    load_bundle,
)
from .process import AuditResult, classify_window, check_witness, simulate_chain
from .protocol import predict_read as simulate_read
from .correction import CorrectionResult, resolve_correction, listed_offsets
from .roll import ByteEvidence, build_roll_evidence, segment_accounting
from .bridge import BridgeReplay, replay_window

__all__ = [
    "CaseError",
    "Gate",
    "CorrectionSpec",
    "PinRead",
    "Window",
    "load_window",
    "load_correction",
    "load_bundle",
    "AuditResult",
    "classify_window",
    "check_witness",
    "simulate_read",
    "CorrectionResult",
    "resolve_correction",
    "listed_offsets",
    "ByteEvidence",
    "build_roll_evidence",
    "segment_accounting",
    "BridgeReplay",
    "replay_window",
]

__version__ = "1.0.0"
