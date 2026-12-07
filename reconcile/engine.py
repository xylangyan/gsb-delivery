"""Reconciliation engine: enumerate every internally consistent explanation.

An explanation (``World``) chooses one approved calibration offset per device
for the shift and a bijective receipt<->point assignment that satisfies:

* same business key (the bundle is already scoped to one key/shift);
* each point occupies exactly one receipt and vice versa;
* the corrected UTC moment re-encoded with the legacy bson codec has the
  same millisecond int64 as the archived receipt;
* for each device, its sheet points are assigned to receipts in original
  signing order (devices may interleave);
* every current evidence ticket holds inside the *same* explanation --
  interval tickets never mix corrected moments from different calibration
  choices.

The engine is a pure function of (bundle, current evidence): adding or
withdrawing a ticket simply recomputes from scratch, and the read-only
archive is never mutated.
"""
from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .model import (
    ATTRIBUTION,
    POINT_INTERVAL,
    RECEIPT_INTERVAL,
    CaseBundle,
    Ticket,
    parse_point_ref,
    point_ref,
    tickets_from_plain,
)
from .timebase import corrected_bson_ms, moment_datetime, base_datetime, to_iso


@dataclass(frozen=True)
class World:
    """One feasible calibration choice plus one complete correspondence."""

    wid: str
    calibration: dict[str, int]
    assignment: dict[str, str]
    point_actual_us: dict[str, int]
    receipt_actual_us: dict[str, int]
    receipt_bson_ms: dict[str, int]
    ticket_ids: tuple[str, ...] = ()

    def receipt_interval_us(self, frm_rid: str, to_rid: str) -> int:
        return self.receipt_actual_us[to_rid] - self.receipt_actual_us[frm_rid]

    def point_interval_us(self, frm_ref: str, to_ref: str) -> int:
        return self.point_actual_us[to_ref] - self.point_actual_us[frm_ref]

    def signature(self) -> str:
        return json.dumps(
            {"calibration": self.calibration, "assignment": self.assignment},
            sort_keys=True, ensure_ascii=False)

    def to_plain(self, case: CaseBundle) -> dict[str, Any]:
        rows = []
        base = base_datetime(case.base_iso)
        for receipt in case.ordered_receipts:
            ref = self.assignment[receipt.rid]
            did, pid = parse_point_ref(ref)
            device = case.device(did)
            point = device.point(pid)
            actual_us = self.receipt_actual_us[receipt.rid]
            rewritten_ms = self.receipt_bson_ms[receipt.rid]
            rows.append({
                "receipt_id": receipt.rid,
                "ordinal": receipt.ordinal,
                "archived_bson_ms": receipt.bson_ms,
                "point_ref": ref,
                "device_id": did,
                "device_label": device.label,
                "point_id": pid,
                "point_label": point.label or pid,
                "raw_us": point.raw_us,
                "calibration_offset_us": self.calibration[did],
                "actual_us": actual_us,
                "actual_utc_iso": to_iso(moment_datetime(base, actual_us)),
                "rewritten_bson_ms": rewritten_ms,
                "ms_consistent": rewritten_ms == receipt.bson_ms,
            })
        return {
            "wid": self.wid,
            "calibration": dict(self.calibration),
            "assignment": dict(self.assignment),
            "point_actual_us": dict(self.point_actual_us),
            "receipt_actual_us": dict(self.receipt_actual_us),
            "ticket_ids": list(self.ticket_ids),
            "rows": rows,
        }


@dataclass
class ReconciliationResult:
    case: CaseBundle
    tickets: tuple[Ticket, ...]
    worlds: list[World]
    diagnostics: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    @property
    def feasible(self) -> bool:
        return bool(self.worlds)

    def invariant_assignment(self) -> dict[str, str]:
        """Receipt->point edges that are identical in every feasible world."""
        if not self.worlds:
            return {}
        common = dict(self.worlds[0].assignment)
        for world in self.worlds[1:]:
            for rid in list(common):
                if world.assignment.get(rid) != common[rid]:
                    del common[rid]
        return common

    def invariant_calibration(self) -> dict[str, int] | None:
        if not self.worlds:
            return None
        common = dict(self.worlds[0].calibration)
        for world in self.worlds[1:]:
            for did, offset in list(common.items()):
                if world.calibration.get(did) != offset:
                    del common[did]
        return common if len(common) == len(self.case.devices) else None

    def invariant_receipt_us(self) -> dict[str, int]:
        if not self.worlds:
            return {}
        common = dict(self.worlds[0].receipt_actual_us)
        for world in self.worlds[1:]:
            for rid in list(common):
                if world.receipt_actual_us.get(rid) != common[rid]:
                    del common[rid]
        return common

    def receipt_interval_options(self, frm_rid: str, to_rid: str) -> list[int]:
        values = {w.receipt_interval_us(frm_rid, to_rid) for w in self.worlds}
        return sorted(values)

    def point_interval_options(self, frm_ref: str, to_ref: str) -> list[int]:
        values = {w.point_interval_us(frm_ref, to_ref) for w in self.worlds}
        return sorted(values)

    def world_by_index(self, index: int) -> World:
        if not self.worlds:
            raise KeyError("no feasible worlds")
        return self.worlds[index % len(self.worlds)]

    def to_plain(self) -> dict[str, Any]:
        return {
            "format": "gsb-reconcile-result/1",
            "business_key": self.case.business_key,
            "shift_id": self.case.shift_id,
            "base_iso": self.case.base_iso,
            "evidence": [t.to_plain() for t in self.tickets],
            "summary": {
                "feasible_world_count": len(self.worlds),
                "truncated": self.truncated,
                "determined_assignment": self.invariant_assignment(),
                "determined_calibration": self.invariant_calibration(),
                "determined_receipt_actual_us": self.invariant_receipt_us(),
            },
            "worlds": [w.to_plain(self.case) for w in self.worlds],
            "diagnostics": self.diagnostics,
        }


class ReconcileError(ValueError):
    """Raised when a bundle or ticket is structurally unusable."""


def _coerce_tickets(evidence: Sequence[Ticket | dict[str, Any]] | None) -> tuple[Ticket, ...]:
    if not evidence:
        return ()
    if all(isinstance(item, Ticket) for item in evidence):
        return tuple(evidence)  # type: ignore[return-value]
    return tickets_from_plain(evidence)  # type: ignore[arg-type]


def _validate_ticket_refs(case: CaseBundle, tickets: Sequence[Ticket]) -> list[str]:
    problems: list[str] = []
    receipt_ids = {r.rid for r in case.receipts}
    point_refs = {ref for device in case.devices for ref in device.point_refs()}
    for ticket in tickets:
        if ticket.kind == ATTRIBUTION:
            if ticket.receipt not in receipt_ids:
                problems.append(
                    f"票 {ticket.tid}: 收件 {ticket.receipt!r} 不属于本班 "
                    f"{case.business_key}/{case.shift_id}")
            if ticket.point not in point_refs:
                problems.append(
                    f"票 {ticket.tid}: 测点 {ticket.point!r} 不属于本班设备单")
        elif ticket.kind == RECEIPT_INTERVAL:
            for role, ref in (("起点", ticket.frm), ("终点", ticket.to)):
                if ref not in receipt_ids:
                    problems.append(
                        f"票 {ticket.tid}: {role}收件 {ref!r} 不属于本班")
        elif ticket.kind == POINT_INTERVAL:
            for role, ref in (("起点", ticket.frm), ("终点", ticket.to)):
                if ref not in point_refs:
                    problems.append(
                        f"票 {ticket.tid}: {role}测点 {ref!r} 不属于本班设备单")
    return problems


def _ticket_holds(ticket: Ticket, world: World) -> bool:
    if ticket.kind == RECEIPT_INTERVAL:
        return world.receipt_interval_us(ticket.frm, ticket.to) == ticket.delta_us  # type: ignore[arg-type]
    if ticket.kind == POINT_INTERVAL:
        return world.point_interval_us(ticket.frm, ticket.to) == ticket.delta_us  # type: ignore[arg-type]
    if ticket.kind == ATTRIBUTION:
        return world.assignment.get(ticket.receipt) == ticket.point
    return False


def solve(case: CaseBundle,
          evidence: Sequence[Ticket | dict[str, Any]] | None = None,
          max_worlds: int | None = None) -> ReconciliationResult:
    """Solve one bundle against the current evidence set.

    ``evidence`` may be :class:`Ticket` objects or plain mappings.  The call
    is deterministic and never touches the archive on disk.
    """
    tickets = _coerce_tickets(evidence)
    problems = _validate_ticket_refs(case, tickets)

    diagnostics: dict[str, Any] = {
        "business_key": case.business_key,
        "shift_id": case.shift_id,
        "receipt_count": len(case.receipts),
        "device_count": len(case.devices),
        "point_count": sum(len(d.points) for d in case.devices),
        "ticket_count": len(tickets),
        "problems": problems,
        "calibration_combos": 0,
        "structural_worlds": 0,
        "ticket_audit": [],
    }

    if problems:
        return ReconciliationResult(case=case, tickets=tickets, worlds=[],
                                    diagnostics=diagnostics)

    ordered_receipts = case.ordered_receipts
    device_ids = [device.did for device in case.devices]
    permit_choices = {
        device.did: tuple(sorted(set(int(offset) for offset in device.permits)))
        for device in case.devices
    }
    combo_values = [permit_choices[did] for did in device_ids]
    calibration_combos = [
        dict(zip(device_ids, values))
        for values in itertools.product(*combo_values)
    ]
    diagnostics["calibration_combos"] = len(calibration_combos)

    # Attribution tickets become hard fixed edges (with conflict detection).
    fixed_receipt: dict[str, str] = {}
    fixed_point: dict[str, str] = {}
    attribution_conflicts: list[str] = []
    for ticket in tickets:
        if ticket.kind != ATTRIBUTION:
            continue
        rid, pref = ticket.receipt, ticket.point
        if rid in fixed_receipt and fixed_receipt[rid] != pref:
            attribution_conflicts.append(
                f"收件 {rid} 被两张归属票指向不同测点: "
                f"{fixed_receipt[rid]} vs {pref}")
        if pref in fixed_point and fixed_point[pref] != rid:
            attribution_conflicts.append(
                f"测点 {pref} 被两张归属票指向不同收件: "
                f"{fixed_point[pref]} vs {rid}")
        fixed_receipt[rid] = pref
        fixed_point[pref] = rid
    if attribution_conflicts:
        diagnostics["problems"].extend(attribution_conflicts)
        return ReconciliationResult(case=case, tickets=tickets, worlds=[],
                                    diagnostics=diagnostics)

    ticket_audit = {
        ticket.tid: {"kind": ticket.kind, "satisfied": 0, "evaluated": 0}
        for ticket in tickets
    }

    candidates: list[World] = []
    truncated = False

    for calibration in calibration_combos:
        point_actual_us: dict[str, int] = {}
        point_ms: dict[str, int] = {}
        for device in case.devices:
            offset = calibration[device.did]
            for point in device.points:
                ref = point.ref(device.did)
                actual_us = point.raw_us + offset
                point_actual_us[ref] = actual_us
                point_ms[ref] = corrected_bson_ms(case.base_iso, actual_us)

        receipt_ms = {receipt.rid: receipt.bson_ms for receipt in ordered_receipts}

        # Backtracking over receipts in original order.  At each receipt the
        # only admissible point of a device is its next unplaced sheet point:
        # this is exactly the per-device signing-order constraint.
        assignment: dict[str, str] = {}
        used_points: set[str] = set()
        next_index = {device.did: 0 for device in case.devices}

        def search(position: int) -> None:
            nonlocal truncated
            if truncated:
                return
            if position == len(ordered_receipts):
                diagnostics["structural_worlds"] += 1
                world = World(
                    wid="",
                    calibration=dict(calibration),
                    assignment=dict(assignment),
                    point_actual_us=dict(point_actual_us),
                    receipt_actual_us={
                        rid: point_actual_us[assignment[rid]]
                        for rid in assignment
                    },
                    receipt_bson_ms={
                        rid: point_ms[assignment[rid]] for rid in assignment
                    },
                    ticket_ids=tuple(t.tid for t in tickets),
                )
                for ticket in tickets:
                    audit = ticket_audit[ticket.tid]
                    audit["evaluated"] += 1
                    if _ticket_holds(ticket, world):
                        audit["satisfied"] += 1
                if all(_ticket_holds(ticket, world) for ticket in tickets):
                    candidates.append(world)
                    if max_worlds is not None and len(candidates) >= max_worlds:
                        truncated = True
                return

            receipt = ordered_receipts[position]
            for device in case.devices:
                idx = next_index[device.did]
                if idx >= len(device.points):
                    continue
                point = device.points[idx]
                ref = point.ref(device.did)
                if ref in used_points:
                    continue
                if point_ms[ref] != receipt_ms[receipt.rid]:
                    continue
                if receipt.rid in fixed_receipt and fixed_receipt[receipt.rid] != ref:
                    continue
                if ref in fixed_point and fixed_point[ref] != receipt.rid:
                    continue

                assignment[receipt.rid] = ref
                used_points.add(ref)
                next_index[device.did] += 1
                search(position + 1)
                next_index[device.did] -= 1
                used_points.discard(ref)
                del assignment[receipt.rid]

        search(0)
        if truncated:
            break

    # Deterministic ordering and stable world ids.
    candidates.sort(key=lambda world: world.signature())
    worlds: list[World] = []
    for index, world in enumerate(candidates, start=1):
        worlds.append(World(
            wid=f"W{index}",
            calibration=world.calibration,
            assignment=world.assignment,
            point_actual_us=world.point_actual_us,
            receipt_actual_us=world.receipt_actual_us,
            receipt_bson_ms=world.receipt_bson_ms,
            ticket_ids=world.ticket_ids,
        ))

    diagnostics["ticket_audit"] = [
        {"tid": tid, **audit} for tid, audit in ticket_audit.items()
    ]
    diagnostics["feasible_worlds"] = len(worlds)
    return ReconciliationResult(case=case, tickets=tickets, worlds=worlds,
                                diagnostics=diagnostics, truncated=truncated)


def solve_many(bundles: Sequence[CaseBundle],
               evidence_by_key: dict[str, Sequence[Ticket | dict[str, Any]]] | None = None,
               max_worlds: int | None = None) -> list[ReconciliationResult]:
    """Reconcile independent bundles separately.

    Calibration combinations of unrelated shifts/devices are never joined
    into one global table; each bundle gets its own enumeration.
    """
    evidence_by_key = evidence_by_key or {}
    results = []
    for bundle in bundles:
        scope = f"{bundle.business_key}/{bundle.shift_id}"
        results.append(solve(bundle, evidence_by_key.get(scope, ()), max_worlds))
    return results
