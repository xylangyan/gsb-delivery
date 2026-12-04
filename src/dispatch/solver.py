"""Small-scope re-dispatch solver.

The search stays on the approved candidate board (A/B/C and the computed
cross-midnight slot); it never expands the whole library calendar day by
day.  Every approved candidate is first checked against the real UTC open
ranges and signed closures of the sender, receiver and the shared courier.
Then all assignments in the tiny candidate product are enumerated and ranked
by the mandated policy:

1. preserve originally committed times that remain acceptable;
2. minimise the number of rebooked orders (Hamming distance);
3. prefer the approved ordering / smaller displacement.

The naive "move only the directly affected order" repair is evaluated
explicitly so its courier conflict becomes a machine-readable proof.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import Any

from .ledger import MaterialLedger, Transfer, BoardWindow, CandidateSlot
from .time_windows import (
    Interval,
    AvailabilityEvidence,
    check_party_availability,
    courier_double_bookings,
    common_open_components,
    find_contiguous_slot,
    merge_components,
    parse_utc,
    to_local_wall,
)


@dataclass
class CandidateCheck:
    transfer_id: str
    window_id: str
    interval: Interval
    party_evidence: list[AvailabilityEvidence]
    courier_ok: bool
    courier_detail: str

    @property
    def ok(self) -> bool:
        return self.courier_ok and all(ev.ok for ev in self.party_evidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "transfer_id": self.transfer_id,
            "window_id": self.window_id,
            "interval_utc": self.interval.as_iso(),
            "all_parties_available_full_duration": self.ok,
            "courier_ok": self.courier_ok,
            "courier_detail": self.courier_detail,
            "parties": [ev.to_dict() for ev in self.party_evidence],
        }


def validate_board_candidate(
    ledger: MaterialLedger, transfer: Transfer, window: BoardWindow
) -> CandidateCheck:
    """Validate one (transfer, board window) against all three parties."""
    appt = window.interval
    sender = ledger.site(transfer.sender_site_id)
    receiver = ledger.site(transfer.receiver_site_id)

    sender_closures = [c.interval for c in ledger.closures_for_edge(
        transfer.id, "sender", sender.id)]
    receiver_closures = [c.interval for c in ledger.closures_for_edge(
        transfer.id, "receiver", receiver.id)]

    evidence = [
        check_party_availability(
            appt, "sender", sender.id, sender.tz,
            sender.open_intervals_utc(), sender_closures,
        ),
        check_party_availability(
            appt, "receiver", receiver.id, receiver.tz,
            receiver.open_intervals_utc(), receiver_closures,
        ),
    ]

    courier = ledger.courier(transfer.courier_id)
    courier_ok = any(av.contains(appt) for av in courier.availability)
    courier_detail = (
        "唯一运输员当班可用区间覆盖整段预约"
        if courier_ok
        else "运输员当班区间不覆盖整段预约"
    )
    return CandidateCheck(
        transfer_id=transfer.id,
        window_id=window.id,
        interval=appt,
        party_evidence=evidence,
        courier_ok=courier_ok,
        courier_detail=courier_detail,
    )


def validate_slot_candidate(
    ledger: MaterialLedger, transfer: Transfer, slot: CandidateSlot
) -> CandidateCheck:
    """Same validation for a computed (non-lettered) slot such as W-XMID-OK."""
    appt = slot.interval
    sender = ledger.site(transfer.sender_site_id)
    receiver = ledger.site(transfer.receiver_site_id)
    evidence = [
        check_party_availability(
            appt, "sender", sender.id, sender.tz, sender.open_intervals_utc()
        ),
        check_party_availability(
            appt, "receiver", receiver.id, receiver.tz, receiver.open_intervals_utc()
        ),
    ]
    courier = ledger.courier(transfer.courier_id)
    courier_ok = any(av.contains(appt) for av in courier.availability)
    return CandidateCheck(
        transfer_id=transfer.id,
        window_id=slot.id,
        interval=appt,
        party_evidence=evidence,
        courier_ok=courier_ok,
        courier_detail="运输员当班区间覆盖整段预约" if courier_ok else "运输员不可用",
    )


@dataclass
class AssignmentOption:
    assignment: dict[str, str]  # transfer_id -> window_id
    checks: dict[tuple[str, str], CandidateCheck]
    courier_conflicts: list[dict]
    feasible: bool
    preserved_count: int
    changed_count: int
    rank_key: tuple

    def to_dict(self) -> dict[str, Any]:
        return {
            "assignment": self.assignment,
            "feasible": self.feasible,
            "preserved_committed_acceptable": self.preserved_count,
            "rebooked_order_count": self.changed_count,
            "courier_conflicts": self.courier_conflicts,
            "edge_checks": {
                f"{tid}@{wid}": check.to_dict() for (tid, wid), check in self.checks.items()
            },
        }


def _committed_still_acceptable(
    ledger: MaterialLedger, transfer: Transfer, checks: dict[tuple[str, str], CandidateCheck]
) -> bool:
    if not transfer.committed_window:
        return False
    check = checks.get((transfer.id, transfer.committed_window))
    return check is not None and check.ok


def solve_tisha_board(ledger: MaterialLedger) -> dict[str, Any]:
    """Solve the A/B/C chain case (甲/乙) with the signed closure update."""
    board = {w.id: w for w in ledger.windows if w.board == "TISHA-5778-DISK"}
    transfers = [t for t in ledger.transfers if t.batch_id == "BATCH-TISHA-5778"]
    by_id = {t.id: t for t in transfers}

    # ---- real-time validation of every approved candidate ---------------
    all_checks: dict[tuple[str, str], CandidateCheck] = {}
    domain: dict[str, list[str]] = {}
    validation_table: list[dict[str, Any]] = []
    for transfer in transfers:
        ids = list(transfer.approved_windows)
        domain[transfer.id] = ids
        for wid in ids:
            check = validate_board_candidate(ledger, transfer, board[wid])
            all_checks[(transfer.id, wid)] = check
            validation_table.append(check.to_dict())

    # Baseline committed edges (including the now-sealed YI@B) are checked
    # too, so the old appointment and the closure reason stay queryable.
    baseline_checks: dict[tuple[str, str], CandidateCheck] = {}
    for transfer in transfers:
        if transfer.committed_window and transfer.committed_window in board:
            check = validate_board_candidate(
                ledger, transfer, board[transfer.committed_window]
            )
            baseline_checks[(transfer.id, transfer.committed_window)] = check

    # ---- explicit naive local repair: move only directly affected 乙 ----
    naive_assignment = {
        t.id: (t.committed_window if t.id == "XFER-JIA" else "A")
        for t in transfers
    }
    naive_tuples = [
        (tid, wid, board[wid].interval) for tid, wid in naive_assignment.items()
    ]
    naive_conflicts = courier_double_bookings(naive_tuples)
    naive_feasible = not naive_conflicts and all(
        all_checks.get((tid, wid), baseline_checks.get((tid, wid))) is not None
        and (all_checks.get((tid, wid)) or baseline_checks[(tid, wid)]).ok
        for tid, wid in naive_assignment.items()
    )

    # ---- exhaustive enumeration of the tiny approved-candidate product --
    options: list[AssignmentOption] = []
    for combo in product(*[domain[tid] for tid in domain]):
        assignment = dict(zip(domain.keys(), combo))
        tuples = [(tid, wid, board[wid].interval) for tid, wid in assignment.items()]
        conflicts = courier_double_bookings(tuples)
        edge_ok = all(all_checks[(tid, wid)].ok for tid, wid in assignment.items())
        feasible = edge_ok and not conflicts

        preserved = 0
        changed = 0
        for tid, wid in assignment.items():
            transfer = by_id[tid]
            if wid == transfer.committed_window and _committed_still_acceptable(
                ledger, transfer, {**all_checks, **baseline_checks}
            ):
                preserved += 1
            if wid != transfer.committed_window:
                changed += 1
        rank_key = (-preserved, changed)
        options.append(
            AssignmentOption(
                assignment=assignment,
                checks={k: all_checks[k] for k in [(t, w) for t, w in all_checks if t in assignment]},
                courier_conflicts=conflicts,
                feasible=feasible,
                preserved_count=preserved,
                changed_count=changed,
                rank_key=rank_key,
            )
        )

    feasible_options = [opt for opt in options if opt.feasible]
    feasible_options.sort(key=lambda opt: opt.rank_key)
    optimum = feasible_options[0] if feasible_options else None

    # ---- minimality proof: lower bound on rebooked orders ---------------
    yi = by_id["XFER-YI"]
    yi_committed_dead = not baseline_checks[(yi.id, yi.committed_window)].ok
    yi_only_slot = domain[yi.id] == ["A"]
    jia = by_id["XFER-JIA"]
    jia_committed_a = jia.committed_window == "A"
    lower_bound = 1 if yi_committed_dead else 0
    if yi_committed_dead and yi_only_slot and jia_committed_a:
        # YI must take A; the unique courier cannot keep JIA at A too.
        lower_bound = 2
    optimal_changes = optimum.changed_count if optimum else None
    minimal = optimal_changes == lower_bound

    return {
        "case": "TISHA_5778_CHAIN_A_B_C",
        "policy": ledger.policy,
        "board_utc": [w.interval.as_iso() | {"id": w.id} for w in ledger.windows if w.board == "TISHA-5778-DISK"],
        "candidate_validation": validation_table,
        "baseline_committed_checks": [c.to_dict() for c in baseline_checks.values()],
        "naive_local_repair": {
            "description": "只重排直接受影响的乙：乙 B->A，甲维持原约 A",
            "assignment": naive_assignment,
            "feasible": naive_feasible,
            "courier_conflicts": naive_conflicts,
            "why_stuck": (
                "乙在签单后唯一获准转 A；而 A 仍是甲一期已承诺的窗口，"
                "唯一运输员 CR-01 在同一绝对区间 [12:00,12:40)Z 被两单同时占用，"
                "重叠 40 分钟，故只动乙的局部修复无解。"
                if naive_conflicts
                else "naive repair unexpectedly feasible"
            ),
        },
        "all_assignment_options": [opt.to_dict() for opt in sorted(options, key=lambda o: (not o.feasible, o.rank_key))],
        "optimum": optimum.to_dict() if optimum else None,
        "minimality_proof": {
            "yi_committed_B_invalid_after_signoff": yi_committed_dead,
            "yi_approved_domain": domain["XFER-YI"],
            "yi_has_only_A": yi_only_slot,
            "jia_committed_window": jia.committed_window,
            "lower_bound_rebooked_orders": lower_bound,
            "optimal_rebooked_orders": optimal_changes,
            "achieves_lower_bound": minimal,
        },
    }


def solve_cross_midnight(ledger: MaterialLedger) -> dict[str, Any]:
    """Compute the common open range for the cross-midnight/timezone case."""
    transfer = next(t for t in ledger.transfers if t.batch_id == "BATCH-XMID-TZ-20261210")
    sender = ledger.site(transfer.sender_site_id)
    receiver = ledger.site(transfer.receiver_site_id)

    sender_open = sender.open_intervals_utc()
    receiver_open = receiver.open_intervals_utc()
    components = common_open_components([sender_open, receiver_open])

    duration = transfer.required_duration_min
    fitted = [comp for comp in components if comp.minutes >= duration]
    computed_slot = next(
        (slot for slot in ledger.case2_slots if slot.id == transfer.computed_approved_slot),
        None,
    )
    slot_check = validate_slot_candidate(ledger, transfer, computed_slot) if computed_slot else None

    decoy = next(slot for slot in ledger.case2_slots if slot.kind.startswith("NAIVE"))
    decoy_check = validate_slot_candidate(ledger, transfer, decoy)
    decoy_overlaps = []
    for comp in components:
        hit = decoy.interval.overlap(comp)
        if hit:
            decoy_overlaps.append({"component_utc": comp.as_iso(), "overlap_utc": hit.as_iso(), "minutes": hit.minutes})

    # What a naive fragment-stitch would claim: total pooled overlap.
    pooled_minutes = 0
    for comp in components:
        hit = decoy.interval.overlap(comp)
        if hit is not None:
            pooled_minutes += hit.minutes
    contiguous_fit = find_contiguous_slot(components, duration, preferred=computed_slot.interval)

    return {
        "case": "CROSS_MIDNIGHT_TIMEZONE_COMMON_OPEN",
        "transfer_id": transfer.id,
        "label": transfer.label,
        "sender": {"site_id": sender.id, "name": sender.name_zh, "tz": sender.tz,
                   "open_utc": [iv.as_iso() for iv in sender_open],
                   "open_local_note": sender.notes},
        "receiver": {"site_id": receiver.id, "name": receiver.name_zh, "tz": receiver.tz,
                     "open_utc": [iv.as_iso() for iv in receiver_open],
                     "open_local_note": receiver.notes},
        "common_open_components_utc": [
            comp.as_iso() | {
                "sender_wall": (
                    f"{to_local_wall(comp.start, sender.tz)} .. "
                    f"{to_local_wall(comp.end, sender.tz)}"
                ),
                "receiver_wall": (
                    f"{to_local_wall(comp.start, receiver.tz)} .. "
                    f"{to_local_wall(comp.end, receiver.tz)}"
                ),
                "minutes": comp.minutes,
            }
            for comp in components
        ],
        "required_duration_min": duration,
        "components_long_enough": [comp.as_iso() for comp in fitted],
        "contiguous_slot_found": contiguous_fit.as_iso() if contiguous_fit else None,
        "approved_slot_check": slot_check.to_dict() if slot_check else None,
        "naive_stitch_decoy": {
            "slot_id": decoy.id,
            "interval_utc": decoy.interval.as_iso(),
            "check": decoy_check.to_dict(),
            "overlap_by_component": decoy_overlaps,
            "pooled_overlap_minutes_if_stitching": pooled_minutes,
            "rejected": not decoy_check.ok,
            "rule": "40 分钟必须整段位于单个连续共同开放片段；两段零散重叠不得相加拼时。",
        },
    }


def build_final_appointments(ledger: MaterialLedger, tisha_result: dict, xmid_result: dict) -> list[dict[str, Any]]:
    """Assemble the current executable appointment list with full evidence."""
    optimum_assignment = tisha_result["optimum"]["assignment"]
    appointments: list[dict[str, Any]] = []

    for transfer in ledger.transfers:
        if transfer.batch_id == "BATCH-TISHA-5778":
            wid = optimum_assignment[transfer.id]
            window = ledger.window(wid)
            check = next(c for c in tisha_result["candidate_validation"]
                         if c["transfer_id"] == transfer.id and c["window_id"] == wid)
            appointments.append(_appt_dict(ledger, transfer, window.id, window.interval, check))
        elif transfer.batch_id == "BATCH-XMID-TZ-20261210":
            slot = next(s for s in ledger.case2_slots if s.id == transfer.computed_approved_slot)
            check = xmid_result["approved_slot_check"]
            appointments.append(_appt_dict(ledger, transfer, slot.id, slot.interval, check))

    # Whole-batch courier cross-check (all orders, all days).
    courier_tuples = [
        (
            appt["transfer_id"],
            appt["window_id"],
            Interval(parse_utc(appt["start_utc"]), parse_utc(appt["end_utc"])),
        )
        for appt in appointments
    ]
    whole_batch_courier_conflicts = courier_double_bookings(courier_tuples)
    appointments.sort(key=lambda a: a["start_utc"])
    return {
        "appointments": appointments,
        "whole_batch_courier_conflicts": whole_batch_courier_conflicts,
    }


def _appt_dict(ledger: MaterialLedger, transfer: Transfer, window_id: str,
              interval: Interval, check: dict[str, Any]) -> dict[str, Any]:
    sender = ledger.site(transfer.sender_site_id)
    receiver = ledger.site(transfer.receiver_site_id)
    return {
        "appointment_id": f"APPT-{transfer.id}-{window_id}",
        "transfer_id": transfer.id,
        "order_label": transfer.label,
        "original_event_id": transfer.original_event_id,
        "nominal_hebrew": transfer.nominal_hebrew,
        "nominal_index_trace": transfer.nominal_index_note,
        "batch_id": transfer.batch_id,
        "window_id": window_id,
        "start_utc": interval.start.isoformat().replace("+00:00", "Z"),
        "end_utc": interval.end.isoformat().replace("+00:00", "Z"),
        "duration_min": interval.minutes,
        "sender": {"site_id": sender.id, "name_zh": sender.name_zh, "tz": sender.tz,
                  "local_start": to_local_wall(interval.start, sender.tz),
                  "local_end": to_local_wall(interval.end, sender.tz)},
        "receiver": {"site_id": receiver.id, "name_zh": receiver.name_zh, "tz": receiver.tz,
                     "local_start": to_local_wall(interval.start, receiver.tz),
                     "local_end": to_local_wall(interval.end, receiver.tz)},
        "courier_id": transfer.courier_id,
        "activity_id": transfer.activity_id,
        "committed_window": transfer.committed_window,
        "rebooked_from": transfer.committed_window if transfer.committed_window != window_id else None,
        "all_parties_available_full_duration": check["all_parties_available_full_duration"],
        "party_evidence": check["parties"],
        "rationale_refs": _rationale_refs(transfer, window_id),
    }


def _rationale_refs(transfer: Transfer, window_id: str) -> list[str]:
    refs = [f"policy:{transfer.shift_policy}"]
    if transfer.id == "XFER-YI" and window_id == "A":
        refs.append("closure:CLOSE-SIGN-60032-TISHA-5778")
        refs.append("verify:TISHA-5778-nominal9-Sat-actual10")
    if transfer.id == "XFER-JIA" and window_id == "C":
        refs.append("proof:naive-YI-only-A-courier-conflict")
        refs.append("policy:preserve-first-then-min-changes")
    if transfer.id == "XFER-XMID":
        refs.append("query:Q2-common-open-components-F2-contiguous-40")
    return refs
