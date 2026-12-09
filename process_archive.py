"""Compatibility entry point for the process sampling archive.

The implementation lives in :mod:`psutil.sampling_archive`; this module
re-exports its full public API so the archive can also be imported as a
top-level module from the repository root.
"""

from psutil.sampling_archive import *  # noqa: F401,F403
from psutil.sampling_archive import (  # noqa: F401
    AmbiguousIdentityError,
    ArchiveReport,
    ArchiveVersion,
    CpuGrowth,
    EdgeVerdict,
    FieldCategory,
    FieldEvidence,
    GrowthVerdict,
    Identity,
    JsonlEvidenceStore,
    ParentEdge,
    PendingMatcher,
    ProcessArchive,
    ProcessRow,
    Sample,
    SamplingManifest,
    SamplingWindow,
    Seal,
    UnknownIdentityError,
    archive_samples,
    assemble_report,
    collect_window_samples,
    sample_from_process,
)
