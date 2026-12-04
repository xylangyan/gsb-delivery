"""Catalog loading, versioned amendments, and recompute-scope diffing."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .geometry import clip_interval
from .model import Catalog, DirectedEdge, MaintSegment, Node, Region


def load_catalog(path: str | Path) -> Catalog:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return catalog_from_dict(raw)


def catalog_from_dict(raw: dict[str, Any]) -> Catalog:
    nodes = {
        node_id: Node(node_id=node_id, xy=(float(xy[0]), float(xy[1])))
        for node_id, node in raw["nodes"].items()
        for xy in [node["xy"]]
    }
    edges = {
        edge["id"]: DirectedEdge(
            edge_id=edge["id"],
            source=edge["source"],
            target=edge["target"],
            nodes=nodes,
        )
        for edge in raw["directed_edges"]
    }
    segments = [
        MaintSegment(
            segment_id=row["segment_id"],
            edge_id=row["edge"],
            start=float(row["start"]),
            end=float(row["end"]),
            region_id=row["region_id"],
        )
        for row in raw["maintenance_segments"]
    ]
    regions = {
        region_id: Region(
            region_id=region_id,
            name=meta["name"],
            owner=meta["owner"],
            admin_level=meta.get("admin_level", ""),
            canonical_edge=meta["canonical_edge"],
            canonical_interval=(float(meta["canonical_interval"][0]),
                               float(meta["canonical_interval"][1])),
            headline=bool(meta.get("headline", False)),
        )
        for region_id, meta in raw.get("regions", {}).items()
    }
    return Catalog(
        version=raw.get("catalog_version", "unknown"),
        nodes=nodes,
        edges=edges,
        segments=segments,
        regions=regions,
        raw=raw,
    )


def load_amendments(path: str | Path) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return raw.get("tickets", [])


def apply_ticket(catalog: Catalog, ticket: dict[str, Any], new_version: str) -> Catalog:
    """Return a new catalog with the approved ticket's interval changes applied.

    The route/chain is untouched; only the maintenance catalog version changes.
    Segment rows not listed in the ticket are carried over unchanged.
    """
    updated_segments = []
    changes_by_segment = {change["segment_id"]: change for change in ticket["segment_changes"]}
    for segment in catalog.segments:
        change = changes_by_segment.get(segment.segment_id)
        if change is None:
            updated_segments.append(segment)
        else:
            updated_segments.append(MaintSegment(
                segment_id=segment.segment_id,
                edge_id=segment.edge_id,
                start=float(change["new_start"]),
                end=float(change["new_end"]),
                region_id=segment.region_id,
            ))
    regions = copy.deepcopy(catalog.regions)
    changed_region_id = ticket.get("region_id")
    if changed_region_id in regions:
        region = regions[changed_region_id]
        canonical_change = next(
            (
                change for change in ticket["segment_changes"]
                if change["edge"] == region.canonical_edge
                and catalog.segments and any(
                    segment.segment_id == change["segment_id"]
                    and segment.region_id == changed_region_id
                    for segment in catalog.segments
                )
            ),
            None,
        )
        if canonical_change is not None:
            regions[changed_region_id] = Region(
                region_id=region.region_id,
                name=region.name,
                owner=region.owner,
                admin_level=region.admin_level,
                canonical_edge=region.canonical_edge,
                canonical_interval=(float(canonical_change["new_start"]),
                                   float(canonical_change["new_end"])),
                headline=region.headline,
            )
    new_raw = copy.deepcopy(catalog.raw)
    new_raw["catalog_version"] = new_version
    new_raw["amended_by_ticket"] = ticket["ticket_id"]
    return Catalog(
        version=new_version,
        nodes=catalog.nodes,
        edges=catalog.edges,
        segments=updated_segments,
        regions=regions,
        raw=new_raw,
    )


def edge_assignment_bands(catalog: Catalog, edge_id: str) -> list[dict[str, Any]]:
    """Partition an edge into atomic source-distance bands with their region assignment."""
    edge = catalog.edges[edge_id]
    boundaries = {0.0, edge.length_m}
    for segment in catalog.segments_on(edge_id):
        boundaries.add(segment.start)
        boundaries.add(segment.end)
    cuts = sorted(boundaries)
    bands: list[dict[str, Any]] = []
    for lo, hi in zip(cuts, cuts[1:]):
        if hi - lo <= 1e-9:
            continue
        mid = (lo + hi) / 2.0
        assigned = [
            segment.region_id for segment in catalog.segments_on(edge_id)
            if segment.start - 1e-9 <= mid < segment.end + 1e-9
        ]
        bands.append({
            "edge": edge_id,
            "start": round(lo, 9),
            "end": round(hi, 9),
            "region_ids": assigned,
        })
    return bands


def assignment_at(catalog: Catalog, edge_id: str, midpoint: float) -> list[str]:
    return [
        segment.region_id for segment in catalog.segments_on(edge_id)
        if segment.start - 1e-9 <= midpoint < segment.end + 1e-9
    ]


def diff_catalog_versions(old: Catalog, new: Catalog) -> dict[str, list[dict[str, Any]]]:
    """Atomic source-distance bands whose region assignment changed between versions.

    Bands are cut at the union of both catalog versions' interval boundaries, so
    e.g. a ``[3,7) -> [2,8)`` adjustment on a tiled edge yields exactly the
    added bands ``[2,3)`` and ``[7,8)`` as changed fragments.
    """
    affected: dict[str, list[dict[str, Any]]] = {}
    for edge_id in old.edges:
        length = old.edges[edge_id].length_m
        boundaries = {0.0, length}
        for catalog_version in (old, new):
            if edge_id in catalog_version.edges:
                boundaries.update(segment.start for segment in catalog_version.segments_on(edge_id))
                boundaries.update(segment.end for segment in catalog_version.segments_on(edge_id))
        cuts = sorted(boundaries)
        changed = []
        for lo, hi in zip(cuts, cuts[1:]):
            if hi - lo <= 1e-9:
                continue
            mid = (lo + hi) / 2.0
            old_regions = assignment_at(old, edge_id, mid)
            new_regions = assignment_at(new, edge_id, mid)
            if sorted(old_regions) != sorted(new_regions):
                changed.append({
                    "edge": edge_id,
                    "start": round(lo, 9),
                    "end": round(hi, 9),
                    "old_region_ids": old_regions,
                    "new_region_ids": new_regions,
                })
        if changed:
            affected[edge_id] = changed
    return affected


def pair_touches_bands(step_intervals: list[tuple[str, float, float]],
                       changed_bands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return changed bands actually overlapped by a pair's directed traversal intervals."""
    hits = []
    for edge_id, t_from, t_to in step_intervals:
        for band in changed_bands:
            if band["edge"] != edge_id:
                continue
            overlap = clip_interval(t_from, t_to, band["start"], band["end"])
            if overlap is not None:
                hits.append({
                    "edge": edge_id,
                    "traversal_interval": [round(t_from, 9), round(t_to, 9)],
                    "changed_band": [band["start"], band["end"]],
                    "overlap_m": round(overlap[1] - overlap[0], 9),
                    "old_region_ids": band["old_region_ids"],
                    "new_region_ids": band["new_region_ids"],
                })
    return hits
