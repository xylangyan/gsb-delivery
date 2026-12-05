"""Compatibility alias for :mod:`pyvisgraph.occlusion`.

The angular occlusion table / original-map sign-off lives in
:mod:`pyvisgraph.occlusion`; this module re-exports its public API so the
feature is also importable as ``pyvisgraph.occlusion_table``.
"""
from pyvisgraph.occlusion import (  # noqa: F401
    MapCoord,
    MapEdge,
    Contour,
    ContactEvidence,
    RayVerdict,
    BoundaryRow,
    BandRow,
    ArchiveRange,
    OcclusionSignoff,
    OcclusionTable,
    build_occlusion_table,
    build_signoff_table,
    certify_occlusion,
    ray_first_contact,
    polygons_from_graph,
    load_map_file,
    trace_ray,
    ray_edge_contact,
    validate_supported_input,
)

__all__ = [
    "MapCoord", "MapEdge", "Contour", "ContactEvidence", "RayVerdict",
    "BoundaryRow", "BandRow", "ArchiveRange", "OcclusionSignoff",
    "OcclusionTable", "build_occlusion_table", "build_signoff_table",
    "certify_occlusion", "ray_first_contact", "polygons_from_graph",
    "load_map_file", "trace_ray", "ray_edge_contact",
    "validate_supported_input",
]
