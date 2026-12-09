"""Ticket-driven composition of OBJ cut pieces into one archived garment.

Public entry points::

    from pywavefront.garment import (
        GarmentSession, SeamTicket, SeamPair, CornerRef, SignedTransform,
        build_garment, plan_assembly, load_archive, inspect_archive,
        write_demo_project, make_degenerate_ticket, DegenerateFaceError,
    )

The composer welds only the original corners enumerated by signed seam
tickets, preserves per-corner UV/normal/material boundaries at shared
positions, corrects winding for mirrored pieces, keeps same-display-name
materials with different configurations as distinct materials, and writes a
standard OBJ+MTL archive plus a provenance manifest that ordinary OBJ readers
(e.g. :class:`pywavefront.Wavefront`) can open.
"""

from .errors import (ArchiveError, DegenerateFaceError, GarmentError,
                     ProjectError, SignatureError, TicketError,
                     TicketGeometryMismatchError, TicketReferenceError)
from .model import (CornerRef, ProjectManifest, SeamPair, SeamRef, SeamTicket,
                    SignedTransform, PieceSpec, sign_payload, verify_signature,
                    fingerprint, canonical_json)
from .source import (FaceCorner, FaceRecord, MaterialConfig, SourceDocument,
                     read_mtl, read_obj_document, trace_reads)
from .builder import (ArchiveMaterial, AssemblyPlan, GarmentAssembly,
                      LoadedPiece, build_garment, load_archive, plan_assembly,
                      write_assembly, load_loaded_piece)
from .project import EditResult, GarmentProject, GarmentSession
from .inspect import ArchiveReport, inspect_archive, check_archive
from .demo import (DEFAULT_DEMO_SECRET, build_demo_manifest,
                   build_demo_ticket, make_degenerate_ticket,
                   write_demo_project, write_solid_png)

GarmentComposer = GarmentSession
compose_garment = build_garment

__all__ = [
    # errors
    "GarmentError", "TicketError", "TicketReferenceError",
    "TicketGeometryMismatchError", "DegenerateFaceError", "SignatureError",
    "ArchiveError", "ProjectError",
    # model
    "CornerRef", "SeamPair", "SeamTicket", "SignedTransform", "PieceSpec",
    "SeamRef", "ProjectManifest", "sign_payload", "verify_signature",
    "fingerprint", "canonical_json",
    # source
    "FaceCorner", "FaceRecord", "MaterialConfig", "SourceDocument",
    "read_obj_document", "read_mtl", "trace_reads",
    # builder
    "LoadedPiece", "ArchiveMaterial", "AssemblyPlan", "GarmentAssembly",
    "load_loaded_piece", "plan_assembly", "write_assembly", "build_garment",
    "load_archive",
    # project / session
    "GarmentProject", "GarmentSession", "EditResult",
    # inspection
    "ArchiveReport", "inspect_archive", "check_archive",
    # demo scenario
    "DEFAULT_DEMO_SECRET", "write_demo_project", "build_demo_manifest",
    "build_demo_ticket", "make_degenerate_ticket", "write_solid_png",
    # convenience aliases
    "GarmentComposer", "compose_garment",
]

__version__ = "1.0.0"
