"""Compute directed-edge mileage and maintenance-region entry/exit attribution.

Accounting rules implemented here:

* Mileage is grouped between adjacent original observations (one ``Pair``); every
  ordered lattice state is one directed-edge traversal, including partial edge
  pieces from/to interior observation anchors.
* Maintenance fragments are half-open ``[start, end)`` intervals measured from
  the source end of the directed edge on which the catalog row is listed.
* Every traversal/fragment overlap becomes an independent ``PassRecord``;
  repeated passes over geographically identical fragments (same physical edge
  in either direction, even across zero-net-displacement pairs) are counted
  separately and gross length is summed -- opposite directions are never
  cancelled into a signed zero.
* Shared endpoints have zero length under the half-open convention; boundary
  events at the same route mileage are merged so a shared endpoint is accounted
  once.
* Broken chains produce gap records; maintenance fragments on missing connector
  edges are reported as ``unevidenced_gap`` instead of being attributed.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Optional

from .geometry import EPS, clip_interval
from .model import (
    BoundaryEvent,
    Catalog,
    Chain,
    EdgeMileageRow,
    EvidenceStatus,
    PairLedger,
    PassRecord,
    RegionAttribution,
)


def compute_pair_ledger(pair_id: str, chain: Chain, catalog: Catalog,
                        issues_by_pair: Optional[dict[str, list]] = None) -> PairLedger:
    pair = next(p for p in chain.pairs if p.pair_id == pair_id)
    states = chain.states(pair_id)
    issues = list((issues_by_pair or {}).get(pair_id, []))

    edge_rows: list[EdgeMileageRow] = []
    passes: list[PassRecord] = []
    boundary_events: list[BoundaryEvent] = []
    route_cursor = 0.0
    pass_counter = 0
    coverage_residual = 0.0

    for state in states:
        edge = catalog.edges[state.edge_id]
        step_length = state.step_length_m
        if step_length <= EPS:
            continue
        edge_rows.append(EdgeMileageRow(
            pair_id=pair_id,
            state_id=state.state_id,
            edge_id=state.edge_id,
            source_node=edge.source,
            target_node=edge.target,
            t_from=state.t_from,
            t_to=state.t_to,
            length_m=round(step_length, 9),
            kind="emitting_anchor" if state.is_emitting else "non_emitting_traversal",
        ))

        step_route_start = route_cursor
        step_route_end = route_cursor + step_length

        covered_length = 0.0
        for segment in catalog.segments_on(state.edge_id):
            overlap = clip_interval(state.t_from, state.t_to, segment.start, segment.end)
            if overlap is None:
                continue
            lo, hi = overlap
            fragment_length = hi - lo
            covered_length += fragment_length
            pass_counter += 1
            region = catalog.region(segment.region_id)
            route_lo = step_route_start + (lo - state.t_from)
            route_hi = step_route_start + (hi - state.t_from)
            entry_xy = edge.point_at(lo)
            exit_xy = edge.point_at(hi)
            orientation_sign = 1 if state.edge_id == region.canonical_edge else -1
            pass_id = f"{pair_id}#{state.state_id}#{segment.segment_id}"
            passes.append(PassRecord(
                pass_id=pass_id,
                pair_id=pair_id,
                state_id=state.state_id,
                pass_order_in_pair=pass_counter,
                edge_id=state.edge_id,
                edge_direction=f"{edge.source}->{edge.target}",
                region_id=region.region_id,
                region_name=region.name,
                owner=region.owner,
                admin_level=region.admin_level,
                segment_id=segment.segment_id,
                canonical_edge=region.canonical_edge,
                orientation_sign=orientation_sign,
                edge_interval=(round(lo, 9), round(hi, 9)),
                route_interval_pair=(round(route_lo, 9), round(route_hi, 9)),
                length_m=round(fragment_length, 9),
                entry_xy=tuple(round(v, 6) for v in entry_xy),
                exit_xy=tuple(round(v, 6) for v in exit_xy),
            ))
            boundary_events.append(BoundaryEvent(
                pair_id=pair_id,
                route_m=round(route_lo, 9),
                xy=tuple(round(v, 6) for v in entry_xy),
                event_kind="entry",
                edge_id=state.edge_id,
                region_id=region.region_id,
                segment_id=segment.segment_id,
            ))
            boundary_events.append(BoundaryEvent(
                pair_id=pair_id,
                route_m=round(route_hi, 9),
                xy=tuple(round(v, 6) for v in exit_xy),
                event_kind="exit",
                edge_id=state.edge_id,
                region_id=region.region_id,
                segment_id=segment.segment_id,
            ))

        coverage_residual += abs(step_length - covered_length)
        route_cursor = step_route_end

    edge_summary_map: dict[str, dict[str, Any]] = {}
    for row in edge_rows:
        summary = edge_summary_map.setdefault(row.edge_id, {
            "edge_id": row.edge_id,
            "direction": f"{row.source_node}->{row.target_node}",
            "passes": 0,
            "mileage_m": 0.0,
            "intervals": [],
        })
        summary["passes"] += 1
        summary["mileage_m"] = round(summary["mileage_m"] + row.length_m, 9)
        summary["intervals"].append([row.t_from, row.t_to])
    edge_summary = sorted(edge_summary_map.values(), key=lambda item: item["edge_id"])

    merged_events = merge_boundary_events(boundary_events)

    return PairLedger(
        pair_id=pair_id,
        from_obs=pair.from_obs,
        to_obs=pair.to_obs,
        title=pair.title,
        total_m=round(route_cursor, 9),
        edge_rows=edge_rows,
        edge_summary=edge_summary,
        passes=passes,
        boundary_events=merged_events,
        coverage_ok=coverage_residual < 1e-6,
        coverage_residual_m=round(coverage_residual, 9),
        issues=issues,
    )


def merge_boundary_events(events: list[BoundaryEvent], tol: float = 1e-7) -> list[BoundaryEvent]:
    """Merge boundary records sharing the same pair + route mileage (shared endpoints)."""
    grouped: dict[tuple[str, float], list[BoundaryEvent]] = defaultdict(list)
    for event in events:
        key = (event.pair_id, round(event.route_m / tol) * tol)
        grouped[key].append(event)
    merged: list[BoundaryEvent] = []
    for (pair_id, route_m), group in sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        first = group[0]
        regions = sorted({event.region_id for event in group})
        kinds = sorted({event.event_kind for event in group})
        merged.append(BoundaryEvent(
            pair_id=pair_id,
            route_m=round(route_m, 9),
            xy=first.xy,
            event_kind="/".join(kinds) if len(kinds) > 1 else kinds[0],
            edge_id=first.edge_id,
            region_id="|".join(regions),
            segment_id="|".join(sorted({event.segment_id for event in group})),
            shared_with=[event.region_id for event in group[1:]],
        ))
    return merged


def attribute_regions(pair_ledgers: list[PairLedger], catalog: Catalog) -> list[RegionAttribution]:
    by_region: dict[str, list[PassRecord]] = defaultdict(list)
    for ledger in pair_ledgers:
        for record in ledger.passes:
            by_region[record.region_id].append(record)
    attributions: list[RegionAttribution] = []
    for region_id, region in catalog.regions.items():
        records = sorted(by_region.get(region_id, []),
                         key=lambda record: (record.pair_id, record.route_interval_pair[0],
                                            record.state_id))
        gross = round(sum(record.length_m for record in records), 9)
        signed = round(sum(record.length_m * record.orientation_sign for record in records), 9)
        attributions.append(RegionAttribution(
            region_id=region_id,
            name=region.name,
            owner=region.owner,
            admin_level=region.admin_level,
            canonical_edge=region.canonical_edge,
            canonical_interval=region.canonical_interval,
            pass_count=len(records),
            gross_m=gross,
            signed_m=signed,
            passes=records,
        ))
    return sorted(attributions, key=lambda item: item.region_id)


def assess_evidence(chain: Chain, catalog: Catalog, gaps: list[dict[str, Any]],
                    pair_ledgers: list[PairLedger]) -> list[EvidenceStatus]:
    """Classify every region as traversed, not traversed, or unevidenced by a broken gap."""
    supported = {
        record.region_id: record.pass_id
        for ledger in pair_ledgers for record in ledger.passes
    }
    gap_edges = {edge_id for gap in gaps for edge_id in gap.get("missing_connector_edges", [])}
    gap_codes = {
        edge_id: [f"{gap['pair_id']}:{gap['after_state']}->{gap['before_state']}"]
        for gap in gaps for edge_id in gap.get("missing_connector_edges", [])
    }
    statuses: list[EvidenceStatus] = []
    for region_id, region in catalog.regions.items():
        if region_id in supported:
            statuses.append(EvidenceStatus(
                region_id=region_id,
                status="traversed",
                reason="冻结 lattice_best 链上存在实际经过记录",
                supporting_pass_ids=[pid for rid, pid in supported.items() if rid == region_id],
            ))
            continue
        region_edges = {segment.edge_id for segment in catalog.segments if segment.region_id == region_id}
        missing_hits = sorted(region_edges & gap_edges)
        if missing_hits:
            statuses.append(EvidenceStatus(
                region_id=region_id,
                status="unevidenced_gap",
                reason=f"该区域所在有向边 {missing_hits} 位于断开匹配链缺失的连接段上，"
                       f"没有实际经过证据，不能计里程/归属",
                gap_codes=[code for edge_id in missing_hits for code in gap_codes.get(edge_id, [])],
            ))
        else:
            statuses.append(EvidenceStatus(
                region_id=region_id,
                status="not_traversed",
                reason="本案例冻结链未经过该养护区域（地图档在册但无经过）",
            ))
    return statuses


def assemble_ledger_dict(chain: Chain, catalog: Catalog,
                         pair_ledgers: list[PairLedger],
                         gaps: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Assemble a ledger result from an explicit (possibly mixed-version) pair list."""
    attributions = attribute_regions(pair_ledgers, catalog)
    evidence = assess_evidence(chain, catalog, gaps or [], pair_ledgers)
    owner_totals: dict[str, dict[str, Any]] = defaultdict(lambda: {"owner": "", "gross_m": 0.0, "pass_count": 0})
    for attribution in attributions:
        bucket = owner_totals[attribution.owner]
        bucket["owner"] = attribution.owner
        bucket["gross_m"] = round(bucket["gross_m"] + attribution.gross_m, 9)
        bucket["pass_count"] += attribution.pass_count
    return {
        "case_id": chain.case_id,
        "catalog_version": catalog.version,
        "pair_ledgers": pair_ledgers,
        "region_attributions": attributions,
        "owner_totals": sorted(owner_totals.values(), key=lambda item: item["owner"]),
        "evidence": evidence,
        "gaps": gaps or [],
        "totals": {
            "route_m": round(sum(ledger.total_m for ledger in pair_ledgers), 9),
            "maintenance_gross_m": round(sum(a.gross_m for a in attributions), 9),
            "pass_records": sum(len(ledger.passes) for ledger in pair_ledgers),
        },
    }


def compute_ledger(chain: Chain, catalog: Catalog, issues_by_pair=None,
                   gaps: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    pair_ledgers = [
        compute_pair_ledger(pair.pair_id, chain, catalog, issues_by_pair)
        for pair in chain.pairs
    ]
    return assemble_ledger_dict(chain, catalog, pair_ledgers, gaps)
