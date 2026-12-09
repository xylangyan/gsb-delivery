"""Acceptance and regression tests for the GSB1109-PERSONAL-62414 cabinet system.

Run from the workspace root with the repository virtualenv:

    .venv/bin/python -m pytest tests/test_cabinet_isbn.py -o addopts="" -q

The ``-o addopts=""`` override avoids the upstream ``stdnum`` coverage/doctest
addopts that require pytest-cov and a full-suite coverage threshold.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cabinet_isbn.cli import main as cli_main
from cabinet_isbn.evidence import make_evidence
from cabinet_isbn.ledger import InventoryLedger
from cabinet_isbn.legacy import legacy_cross_aggregate
from cabinet_isbn.lists import ListAuthority
from cabinet_isbn.models import (
    BatchGrant,
    LibraryPolicy,
    Registration,
    Reservation,
    Ticket,
)
from cabinet_isbn.numbers import (
    CABINET_NEW,
    CABINET_OLD,
    inspect_number,
)
from cabinet_isbn.planner import Planner
from cabinet_isbn.scenario import (
    BAD_CHECKSUM_RAW,
    NC_CLASS,
    NC_NEW_RAW,
    NC_OLD_RAW,
    ONLY_979_RAW,
    TRAP_CLASS,
    TRAP_NEW_RAW,
    TRAP_OLD_RAW,
    acceptance_checks,
    build_coissue_rule_world,
    build_flagship_world,
    build_grant_contention_world,
    build_number_contention_world,
    build_source_choice_world,
    build_status_matrix_world,
    build_scope_violation_world,
    build_withdrawal_world,
    locality_probe,
    run_demo,
)


def planner_for(world):
    return Planner(
        world.ledger, world.grants, world.policies,
        authority=world.authority, clock="2026-12-10T08:00:00Z",
    )


def plan_world(world):
    return planner_for(world).plan(
        list(world.tickets.values()), world.reservations, case_id=world.case_id
    )


# ------------------------------------------------------------- number identity

def test_convertible_pair_shares_canonical_class():
    old = inspect_number(TRAP_OLD_RAW)
    new = inspect_number(TRAP_NEW_RAW)
    assert old.valid and new.valid
    assert old.generation.value == "ISBN10"
    assert new.generation.value == "ISBN13-978"
    assert old.canonical_key == new.canonical_key == TRAP_CLASS
    assert old.companion_compact == new.compact
    assert new.companion_compact == old.compact


def test_979_has_no_isbn10_counterpart():
    inspection = inspect_number(ONLY_979_RAW)
    assert inspection.valid
    assert inspection.generation.value == "ISBN13-979"
    assert inspection.canonical_key == ONLY_979_RAW
    assert inspection.companion_compact is None
    with pytest.raises(Exception):
        from stdnum import isbn as std_isbn
        std_isbn.to_isbn10(ONLY_979_RAW)


def test_invalid_checksum_is_classified():
    inspection = inspect_number(BAD_CHECKSUM_RAW)
    assert not inspection.valid
    assert inspection.error_code == "invalid_checksum"
    assert inspection.canonical_key is None


def test_cabinet_generation_gates():
    old_number = inspect_number(TRAP_OLD_RAW)
    new_number = inspect_number(TRAP_NEW_RAW)
    only_979 = inspect_number(ONLY_979_RAW)
    from cabinet_isbn.numbers import cabinet_accepts
    assert cabinet_accepts(CABINET_OLD, old_number)
    assert not cabinet_accepts(CABINET_OLD, new_number)
    assert cabinet_accepts(CABINET_NEW, new_number)
    assert cabinet_accepts(CABINET_NEW, only_979)
    assert not cabinet_accepts(CABINET_NEW, inspect_number(BAD_CHECKSUM_RAW))


# ------------------------------------------------------------------ evidence

def test_evidence_seal_detects_tampering():
    evidence = make_evidence("EV-1", "SRC-X", TRAP_OLD_RAW, "2026-09-01")
    registration = Registration(
        registration_id="R-1", raw_number=TRAP_OLD_RAW, source_id="SRC-X",
        edition_id="ED-1", cabinet_id=CABINET_OLD, registered_at="2026-09-02",
        publisher_literal="同字面出版方", evidence=[evidence],
    )
    from cabinet_isbn.evidence import check_evidence
    sufficient, matched, reasons = check_evidence(registration)
    assert sufficient and matched == ["EV-1"] and reasons == []

    evidence.seal = "0" * 64
    sufficient, _, reasons = check_evidence(registration)
    assert not sufficient
    assert any("封印校验失败" in reason for reason in reasons)


def test_evidence_from_other_source_is_insufficient():
    evidence = make_evidence("EV-1", "SRC-OTHER", TRAP_OLD_RAW, "2026-09-01")
    registration = Registration(
        registration_id="R-1", raw_number=TRAP_OLD_RAW, source_id="SRC-X",
        edition_id="ED-1", cabinet_id=CABINET_OLD, registered_at="2026-09-02",
        publisher_literal="x", evidence=[evidence],
    )
    from cabinet_isbn.evidence import check_evidence
    sufficient, _, reasons = check_evidence(registration)
    assert not sufficient
    assert any("签发源" in reason for reason in reasons)


# ------------------------------------------------------------- flagship story

def test_flagship_classifies_trap_as_edition_conflict():
    world = build_flagship_world()
    plan = plan_world(world)
    entries = {
        entry.registration_id: entry
        for cabinet in plan.lists.values() for entry in cabinet.entries
    }
    assert entries["R-TRAP-OLD"].status.value == "edition_conflict"
    assert entries["R-TRAP-NEW"].status.value == "edition_conflict"
    assert entries["R-TRAP-OLD"].conflict_edition_ids == ["ED-JIA", "ED-YI"]
    assert entries["R-TRAP-NEW"].conflict_edition_ids == ["ED-JIA", "ED-YI"]
    assert entries["R-QW-OLD"].status.value == "ready"
    assert entries["R-QW-NEW"].status.value == "ready"
    assert entries["R-979"].status.value == "ready"
    # Equal publisher literal never collapses the two stable editions.
    assert (entries["R-TRAP-OLD"].publisher_literal
            == entries["R-TRAP-NEW"].publisher_literal == "青梧出版传媒有限公司")


def test_two_lists_have_distinct_versioned_credentials():
    world = build_flagship_world()
    plan = plan_world(world)
    old = plan.lists[CABINET_OLD].to_dict()
    new = plan.lists[CABINET_NEW].to_dict()
    assert old["version"] != new["version"]
    assert old["credential"]["algorithm"] == "HMAC-SHA256"
    assert len(old["credential"]["digest"]) == 64
    authority = ListAuthority(world.authority.secret)
    assert authority.verify_list(old)
    assert authority.verify_list(new)


def test_flagship_fulfills_only_common_legal_complete_reservations():
    world = build_flagship_world()
    plan = plan_world(world)
    fulfilled = {item.reservation_id: item for item in plan.fulfillments}
    assert set(fulfilled) == {"RES-QW-CO", "RES-979"}

    coissue = fulfilled["RES-QW-CO"]
    assert coissue.kind == "coissue"
    assert coissue.edition_id == "ED-QW-STD"
    assert coissue.selected_source_id == "SRC-QW"
    assert {unit.registration_id for unit in coissue.units} == {
        "R-QW-OLD", "R-QW-NEW"}

    nine_seven_nine = fulfilled["RES-979"]
    assert nine_seven_nine.kind == "single"
    assert nine_seven_nine.units[0].registration_id == "R-979"
    assert nine_seven_nine.units[0].isbn_generation == "ISBN13-979"

    outcomes = {item.ticket_id: item for item in plan.ticket_outcomes}
    assert outcomes["T-QW-CO"].status.value == "committed"
    assert outcomes["T-979"].status.value == "committed"
    assert outcomes["T-TRAP-A"].status.value == "blocked_not_claimable"
    assert outcomes["T-TRAP-B"].status.value == "blocked_not_claimable"

    unfulfilled = {item.reservation_id: item for item in plan.unfulfilled}
    assert set(unfulfilled) == {"RES-JIA", "RES-YI"}
    assert unfulfilled["RES-JIA"].reason_code == "ticket_blocked_not_claimable"
    assert "R-TRAP-OLD: edition_conflict" in unfulfilled["RES-JIA"].reason

    # No fulfillment ever crosses stable editions.
    reservation_edition = {r.reservation_id: r.edition_id for r in world.reservations}
    for fulfillment in plan.fulfillments:
        assert fulfillment.edition_id == reservation_edition[fulfillment.reservation_id]
        for unit in fulfillment.units:
            assert unit.edition_id == fulfillment.edition_id

    # Every plan artifact is JSON serializable.
    json.dumps(plan.to_dict(), ensure_ascii=False)


def test_edition_conflict_is_registered_with_parties():
    world = build_flagship_world()
    plan = plan_world(world)
    records = [c for c in plan.conflicts if c.kind.value == "edition_conflict"]
    assert len(records) == 1
    record = records[0]
    assert record.resource == TRAP_CLASS
    party_editions = {edition for party in record.parties for edition in party.edition_ids}
    assert party_editions == {"ED-JIA", "ED-YI"}
    assert {party.ticket_id for party in record.parties} == {"T-TRAP-A", "T-TRAP-B"}


def test_legacy_aggregator_reproduces_the_narrative_misroute():
    world = build_flagship_world()
    trap_regs = [world.ledger.registrations[rid]
                 for rid in ("R-TRAP-OLD", "R-TRAP-NEW")]
    reservations = [r for r in world.reservations
                    if r.reservation_id in ("RES-JIA", "RES-YI")]
    misroutes = legacy_cross_aggregate(trap_regs, reservations)
    yroute = next(item for item in misroutes if item.reservation_id == "RES-YI")
    assert yroute.assigned_registration_id == "R-TRAP-OLD"
    assert yroute.assigned_edition_id == "ED-JIA"
    assert yroute.reservation_edition_id == "ED-YI"
    assert yroute.recorded_edition_id == "ED-YI"

    plan = plan_world(world)
    used_trap = {
        unit.registration_id
        for fulfillment in plan.fulfillments for unit in fulfillment.units
    }
    assert not (used_trap & {"R-TRAP-OLD", "R-TRAP-NEW"})


# ---------------------------------------------------------------- statuses

def test_status_matrix_covers_all_explicit_states():
    world = build_status_matrix_world()
    plan = plan_world(world)
    entries = {
        entry.registration_id: entry
        for cabinet in plan.lists.values() for entry in cabinet.entries
    }
    expected = {
        "R-ST-BAD": "invalid_isbn",
        "R-ST-WRONGCAB": "cabinet_format_rejected",
        "R-ST-NOEV": "missing_evidence",
        "R-ST-CA": "edition_conflict",
        "R-ST-CB": "edition_conflict",
        "R-ST-OKOLD": "ready",
        "R-ST-OK979": "ready",
    }
    for registration_id, status in expected.items():
        assert entries[registration_id].status.value == status, registration_id
    observed = {entry.status.value for entry in entries.values()}
    assert {
        "invalid_isbn", "cabinet_format_rejected", "missing_evidence",
        "edition_conflict", "ready",
    } <= observed


# ------------------------------------------------------------------ grants

def test_ticket_with_out_of_scope_source_is_rejected_atomically():
    world = build_scope_violation_world()
    plan = plan_world(world)
    outcome = plan.ticket_outcomes[0]
    assert outcome.status.value == "rejected_atomically"
    assert not outcome.committed_registration_ids
    assert any("SRC-INTRUDER" in error for error in outcome.errors)
    assert not plan.fulfillments
    assert plan.unfulfilled[0].reason_code == "ticket_rejected_scope"


def test_source_choice_picks_one_approved_source():
    world = build_source_choice_world()
    plan = plan_world(world)
    assert len(plan.fulfillments) == 1
    fulfillment = plan.fulfillments[0]
    assert fulfillment.reservation_id == "RES-CHOOSE"
    assert fulfillment.kind == "source_choice"
    assert fulfillment.selected_source_id == "SRC-C1"
    assert fulfillment.units[0].registration_id == "R-CH1"
    outcomes = {item.ticket_id: item for item in plan.ticket_outcomes}
    assert outcomes["T-CH1"].status.value == "committed"
    assert outcomes["T-CH2"].status.value == "alternative_not_selected"
    assert not [c for c in plan.conflicts if c.kind.value == "number_contention"]


def test_fixed_source_policy_rejects_other_sources():
    from cabinet_isbn.scenario import CLEAN_NEW_RAW
    ledger = InventoryLedger()
    regs = [
        Registration("R-A", TRAP_OLD_RAW, "SRC-A", "ED-X", CABINET_OLD,
                     "2026-10-01", "p",
                     [make_evidence("E1", "SRC-A", TRAP_OLD_RAW, "2026-09-01")]),
        Registration("R-B", CLEAN_NEW_RAW, "SRC-B", "ED-X", CABINET_NEW,
                     "2026-10-01", "p",
                     [make_evidence("E2", "SRC-B", CLEAN_NEW_RAW, "2026-09-01")]),
    ]
    for reg in regs:
        ledger.add_registration(reg)
    grant = BatchGrant("G-X", "g", "SRC-BOARD", ["SRC-A", "SRC-B"], ["ED-X"],
                       ["LIB"], "2026-10-01")
    tickets = [
        Ticket("T-A", "G-X", "LIB", ["R-A"], "2026-10-01",
               fulfills_reservation_id="RES-X"),
        Ticket("T-B", "G-X", "LIB", ["R-B"], "2026-10-01"),
    ]
    for ticket in tickets:
        ledger.attach_ticket(ticket.ticket_id, list(ticket.registration_ids))
    reservations = [Reservation("RES-X", "LIB", "ED-X", source_id="SRC-A")]
    planner = Planner(ledger, {"G-X": grant},
                     {"LIB": LibraryPolicy("LIB", "fixed")})
    plan = planner.plan(tickets, reservations, case_id="fixed-policy")
    assert len(plan.fulfillments) == 1
    assert plan.fulfillments[0].units[0].registration_id == "R-A"
    assert plan.fulfillments[0].selected_source_id == "SRC-A"
    outcomes = {item.ticket_id: item.status.value for item in plan.ticket_outcomes}
    assert outcomes["T-A"] == "committed"
    assert outcomes["T-B"] == "not_committed"


# -------------------------------------------------------------- contention

def test_number_contention_records_actual_conflict_and_maximum():
    world = build_number_contention_world()
    planner = planner_for(world)
    plan = planner.plan(
        list(world.tickets.values()), world.reservations, case_id=world.case_id
    )
    conflicts = [c for c in plan.conflicts if c.kind.value == "number_contention"]
    assert len(conflicts) == 1
    record = conflicts[0]
    assert record.resource == NC_CLASS
    assert record.winner_ticket_id == "T-NC-CO"
    assert record.blocked_ticket_ids == ["T-NC-SOLO"]
    assert record.solo_feasible is True
    assert plan.metrics["reservations_fulfilled"] == 1
    assert {f.reservation_id for f in plan.fulfillments} == {"RES-NC-CO"}
    outcomes = {item.ticket_id: item for item in plan.ticket_outcomes}
    assert outcomes["T-NC-SOLO"].status.value == "deferred_conflict"

    solo_co = planner.plan([world.tickets["T-NC-CO"]], [world.reservations[0]],
                           case_id="solo-co")
    solo_solo = planner.plan([world.tickets["T-NC-SOLO"]], [world.reservations[1]],
                             case_id="solo-solo")
    assert any(f.ticket_id == "T-NC-CO" for f in solo_co.fulfillments)
    assert any(f.ticket_id == "T-NC-SOLO" for f in solo_solo.fulfillments)


def test_grant_permission_contention_is_registered():
    world = build_grant_contention_world()
    plan = plan_world(world)
    conflicts = [c for c in plan.conflicts
                 if c.kind.value == "batch_permission_contention"]
    assert len(conflicts) == 1
    record = conflicts[0]
    assert record.resource == "BG-WHOLE"
    assert record.winner_ticket_id == "T-GA"
    assert record.blocked_ticket_ids == ["T-GB"]
    assert record.solo_feasible is True
    assert plan.metrics["reservations_fulfilled"] == 1


def test_convertible_halves_on_two_tickets_contend_for_same_class():
    ledger = InventoryLedger()
    registrations = [
        Registration("R-H1", NC_OLD_RAW, "SRC-H1", "ED-H", CABINET_OLD,
                     "2026-10-11", "同版出版方",
                     [make_evidence("EH1", "SRC-H1", NC_OLD_RAW, "2026-09-30")]),
        Registration("R-H2", NC_NEW_RAW, "SRC-H2", "ED-H", CABINET_NEW,
                     "2026-10-11", "同版出版方",
                     [make_evidence("EH2", "SRC-H2", NC_NEW_RAW, "2026-09-30")]),
    ]
    for registration in registrations:
        ledger.add_registration(registration)
    grants = {
        "G-H1": BatchGrant("G-H1", "g1", "SRC-H1", ["SRC-H1"], ["ED-H"],
                           ["LIB-H1"], "2026-10-12"),
        "G-H2": BatchGrant("G-H2", "g2", "SRC-H2", ["SRC-H2"], ["ED-H"],
                           ["LIB-H2"], "2026-10-12"),
    }
    tickets = [
        Ticket("T-H1", "G-H1", "LIB-H1", ["R-H1"], "2026-10-12",
               fulfills_reservation_id="RES-H1"),
        Ticket("T-H2", "G-H2", "LIB-H2", ["R-H2"], "2026-10-12",
               fulfills_reservation_id="RES-H2"),
    ]
    for ticket in tickets:
        ledger.attach_ticket(ticket.ticket_id, list(ticket.registration_ids))
    reservations = [
        Reservation("RES-H1", "LIB-H1", "ED-H", source_id="SRC-H1"),
        Reservation("RES-H2", "LIB-H2", "ED-H", source_id="SRC-H2"),
    ]
    planner = Planner(ledger, grants)
    joint = planner.plan(tickets, reservations, case_id="halves-contention")
    conflicts = [c for c in joint.conflicts
                 if c.kind.value == "number_contention"]
    assert len(conflicts) == 1
    assert conflicts[0].resource == NC_CLASS
    assert joint.metrics["reservations_fulfilled"] == 1
    solo_h1 = planner.plan([tickets[0]], [reservations[0]], case_id="solo-h1")
    solo_h2 = planner.plan([tickets[1]], [reservations[1]], case_id="solo-h2")
    assert solo_h1.fulfillments and solo_h2.fulfillments


def test_coissue_identity_mismatch_is_refused_and_recorded():
    world = build_coissue_rule_world()
    plan = plan_world(world)
    conflicts = [c for c in plan.conflicts
                 if c.kind.value == "coissue_identity_mismatch"]
    assert len(conflicts) == 1
    assert not plan.fulfillments
    assert plan.unfulfilled[0].reason_code == "coissue_identity_mismatch"
    # The pair itself is format-valid and evidence-sufficient for one edition.
    assert all(entry.status.value == "ready"
               for cabinet in plan.lists.values() for entry in cabinet.entries)


def test_shared_registration_capacity_yields_max_one_complete():
    ledger = InventoryLedger()
    reg = Registration("R-SOLE", TRAP_OLD_RAW, "SRC-A", "ED-SOLE", CABINET_OLD,
                      "2026-10-01", "p",
                      [make_evidence("E", "SRC-A", TRAP_OLD_RAW, "2026-09-01")])
    ledger.add_registration(reg)
    grant = BatchGrant("G-SOLE", "g", "SRC-A", ["SRC-A"], ["ED-SOLE"],
                       ["LIB"], "2026-10-01")
    ticket = Ticket("T-SOLE", "G-SOLE", "LIB", ["R-SOLE"], "2026-10-01")
    ledger.attach_ticket("T-SOLE", ["R-SOLE"])
    reservations = [
        Reservation("RES-A", "LIB", "ED-SOLE", source_id="SRC-A"),
        Reservation("RES-B", "LIB", "ED-SOLE", source_id="SRC-A"),
    ]
    plan = Planner(ledger, {"G-SOLE": grant}).plan(
        [ticket], reservations, case_id="shared-capacity")
    assert plan.metrics["max_complete_reservations"] == 1
    assert {f.reservation_id for f in plan.fulfillments} == {"RES-A"}


# --------------------------------------------------------------- withdrawal

def test_withdrawal_affects_only_true_closure_and_replans():
    world = build_withdrawal_world(unrelated=0)
    planner = planner_for(world)
    before = planner.plan(
        list(world.tickets.values()), world.reservations, case_id="wd-before")
    assert {f.reservation_id for f in before.fulfillments} == {
        "RES-WD-CO", "RES-WD-979", "RES-OTHER"}

    result = planner.withdraw_ticket("T-WD", world.tickets, before)
    assert set(result.affected_registration_ids) == {
        "R-WD-CO-O", "R-WD-CO-N", "R-WD-979"}
    assert set(result.reverted_reservation_ids) == {"RES-WD-CO", "RES-WD-979"}
    assert set(result.released_fulfillment_ids) == {
        "FUL-RES-WD-CO", "FUL-RES-WD-979"}
    assert world.tickets["T-WD"].status == "withdrawn"
    assert world.tickets["T-OTHER"].status == "approved"

    after = planner.plan(
        list(world.tickets.values()), world.reservations, case_id="wd-after")
    assert {f.reservation_id for f in after.fulfillments} == {"RES-OTHER"}
    other_outcome = next(o for o in after.ticket_outcomes
                         if o.ticket_id == "T-OTHER")
    assert other_outcome.status.value == "committed"


def test_ticket_closure_index_does_not_scan_catalog():
    world = build_withdrawal_world(unrelated=50_000)
    world.ledger.counters.reset()
    ids = world.ledger.registration_ids_for_ticket("T-WD")
    assert set(ids) == {"R-WD-CO-O", "R-WD-CO-N", "R-WD-979"}
    counters = world.ledger.counters.as_dict()
    assert counters["scans"] == 0
    assert counters["unrelated_inspected"] == 0
    assert world.ledger.unrelated_count() == 50_000


def test_locality_probe_reads_are_constant_to_50k():
    probe = locality_probe(sizes=(10, 1_000, 50_000))
    assert probe["read_volume_independent_of_unrelated_growth"] is True
    assert probe["withdrawal_peak_memory_bounded_kb_under_1mib"] is True
    inspected = [run["records_inspected"] for run in probe["runs"]]
    assert inspected == [3, 3, 3]
    assert all(run["unrelated_records_inspected"] == 0 for run in probe["runs"])
    assert all(run["full_scans"] == 0 for run in probe["runs"])
    assert all(run["other_ticket_still_committed"] for run in probe["runs"])
    largest = probe["runs"][-1]
    assert largest["unrelated_record_count"] == 50_000
    assert largest["plan_after_fulfilled"] == ["RES-OTHER"]


# ------------------------------------------------------- acceptance and demo

def test_acceptance_checks_all_pass():
    checks = acceptance_checks()
    failed = [check for check in checks if not check["ok"]]
    assert not failed, "\n".join(
        f"{check['id']}: {check['detail']}" for check in failed
    )
    assert len(checks) >= 17


def test_run_demo_writes_verified_artifacts(tmp_path: Path):
    evidence = run_demo(tmp_path)
    assert evidence["verification"]["all_passed"] is True
    assert (tmp_path / "DEMO_SUMMARY.md").exists()
    assert (tmp_path / "verification.json").exists()
    assert (tmp_path / "demo-evidence.json").exists()
    main_plan = json.loads((tmp_path / "main" / "plan.json").read_text("utf-8"))
    assert main_plan["case_id"] == "GSB1109-PERSONAL-62414-main"
    old_list = json.loads(
        (tmp_path / "main" / "old-cabinet-list.json").read_text("utf-8"))
    new_list = json.loads(
        (tmp_path / "main" / "new-cabinet-list.json").read_text("utf-8"))
    authority = ListAuthority(json.loads(
        (tmp_path / "authority.json").read_text("utf-8"))["secret"])
    assert authority.verify_list(old_list)
    assert authority.verify_list(new_list)
    locality = json.loads((
        tmp_path / "cases" / "withdrawal-locality" / "locality-evidence.json"
    ).read_text("utf-8"))
    assert locality["read_volume_independent_of_unrelated_growth"] is True
    for required in (
        "cases/number-contention/conflict-report.md",
        "cases/grant-contention/plan.json",
        "cases/coissue-rule/case-result.json",
        "main/legacy-comparison.md",
    ):
        assert (tmp_path / required).exists()


def test_cli_verify_returns_zero():
    assert cli_main(["verify"]) == 0
