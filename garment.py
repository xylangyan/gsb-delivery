"""Top-level convenience entry point for the garment composition feature.

The implementation lives in :mod:`pywavefront.garment`; this module re-exports
its public API so both ``from pywavefront.garment import ...`` and
``import garment`` styles work from a source checkout.
"""

from pywavefront.garment import *  # noqa: F401,F403
from pywavefront.garment import (  # noqa: F401
    ArchiveReport,
    CornerRef,
    DegenerateFaceError,
    EditResult,
    GarmentAssembly,
    GarmentError,
    GarmentProject,
    GarmentSession,
    SeamPair,
    SeamTicket,
    SignatureError,
    SignedTransform,
    TicketError,
    TicketGeometryMismatchError,
    TicketReferenceError,
    build_garment,
    check_archive,
    inspect_archive,
    load_archive,
    plan_assembly,
    write_demo_project,
    make_degenerate_ticket,
)
