"""
The Loguru library provides a pre-instanced logger to facilitate dealing with logging in Python.

Just ``from loguru import logger``.
"""

import atexit as _atexit
import sys as _sys

from . import _defaults
from ._logger import Core as _Core
from ._logger import Logger as _Logger
from ._receipt import (
    DEFER,
    BLOCK,
    RAISE,
    DEFERRED,
    DELIVERED,
    FAILED,
    FILTERED,
    PENDING,
    TERMINAL_STATES,
    Admission,
    BackpressureDeferred,
    BackpressurePolicy,
    DeliveryStatus,
    DeliveryTracker,
    Destination,
    DestinationReport,
    EmitResult,
    EventRecord,
    FileSequence,
    Journal,
    JournalBroker,
    LegFailure,
    LegState,
    PendingItem,
    Receipt,
    ReceiptCancelled,
    ReceiptError,
    ReceiptResult,
    Waiter,
)

__version__ = "0.8.0"

__all__ = [
    "logger",
    "DeliveryTracker",
    "Receipt",
    "ReceiptResult",
    "Waiter",
    "EventRecord",
    "Destination",
    "DestinationReport",
    "LegState",
    "PendingItem",
    "LegFailure",
    "Admission",
    "EmitResult",
    "Journal",
    "FileSequence",
    "JournalBroker",
    "ReceiptError",
    "BackpressureDeferred",
    "ReceiptCancelled",
    "DeliveryStatus",
    "BackpressurePolicy",
    "PENDING",
    "DELIVERED",
    "FILTERED",
    "FAILED",
    "DEFERRED",
    "TERMINAL_STATES",
    "DEFER",
    "BLOCK",
    "RAISE",
]

logger = _Logger(
    core=_Core(),
    exception=None,
    depth=0,
    record=False,
    lazy=False,
    colors=False,
    raw=False,
    capture=True,
    patchers=[],
    extra={},
)

if _defaults.LOGURU_AUTOINIT and _sys.stderr:
    logger.add(_sys.stderr)

_atexit.register(logger.remove)
