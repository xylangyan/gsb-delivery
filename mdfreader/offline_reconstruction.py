"""Alias entry point for the offline panel reconstruction.

The implementation lives in :mod:`mdfreader.offline_rebuild`; this module
re-exports the public API so that
``from mdfreader.offline_reconstruction import solve`` and friends work.
"""

from .offline_rebuild import *  # noqa: F401,F403
from .offline_rebuild import (  # noqa: F401
    ChannelSpec,
    ClockSegment,
    IntervalConversionTable,
    IntSet,
    OfflineReconstruction,
    RebuildSpec,
    ReviewItem,
    ReconstructionResult,
    Witness,
    WitnessOutcome,
    build_witness,
    rebuild,
    rebuild_from_dict,
    reconstruct,
    solve,
    spec_from_dict,
    verify_witness,
)
