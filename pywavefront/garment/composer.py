"""Composition entry points: planning, building and session workflow."""

from .builder import (ArchiveMaterial, AssemblyPlan, GarmentAssembly,
                      LoadedPiece, build_garment, load_archive,
                      load_loaded_piece, plan_assembly, write_assembly)
from .project import EditResult, GarmentProject, GarmentSession
from .demo import write_demo_project, make_degenerate_ticket

GarmentComposer = GarmentSession
compose_garment = build_garment

__all__ = [
    "LoadedPiece", "ArchiveMaterial", "AssemblyPlan", "GarmentAssembly",
    "load_loaded_piece", "plan_assembly", "write_assembly", "build_garment",
    "compose_garment", "load_archive",
    "GarmentProject", "GarmentSession", "GarmentComposer", "EditResult",
    "write_demo_project", "make_degenerate_ticket",
]
