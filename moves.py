"""Compatibility entry point (``moves`` / 跨表移位) re-exporting Cangpan."""

from cangpan import *  # noqa: F401,F403
from cangpan import (  # noqa: F401
    MoveRegistry,
    MoveOrder,
    MoveState,
    Signature,
    SignRole,
    SignDecision,
    MoveCoordinator,
    MoveManager,
    MoveLedger,
    CangpanSystem,
)

__all__ = [name for name in dir() if not name.startswith("_")]
