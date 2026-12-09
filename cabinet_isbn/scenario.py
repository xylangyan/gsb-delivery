"""Concrete GSB1109-PERSONAL-62414 scenario worlds and the offline demo.

Every narrative clause is encoded as deterministic fixtures with real
checksum-valid ISBNs. ``acceptance_checks`` is the executable acceptance plan
used by ``python -m cabinet_isbn.cli verify``, the pytest module and the demo
``verification.json``.
"""

from __future__ import annotations

import copy
import tracemalloc
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from stdnum import ean

from cabinet_isbn.evidence import make_evidence
from cabinet_isbn.ledger import InventoryLedger, UnrelatedBibliographicRecord
from cabinet_isbn.legacy import legacy_cross_aggregate
from cabinet_isbn.lists import ListAuthority
from cabinet_isbn.models import (
    BatchGrant,
    LibraryPolicy,
    Registration,
    Reservation,
    Ticket,
)
from cabinet_isbn.planner import Planner
from cabinet_isbn.numbers import CABINET_NEW, CABINET_OLD, inspect_number
from cabinet_isbn.reporting import (
    render_conflict_report,
    render_list_markdown,
    render_plan_markdown,
    write_json,
)

FIXED_CLOCK = "2026-12-10T08:00:00Z"
DEMO_SECRET = "gsb1109-cabinet-list-demo-secret"

# Concrete numbers (all checksum-verified against stdnum.isbn).
TRAP_OLD_RAW = "1-85798-218-5"            # ISBN-10
TRAP_NEW_RAW = "978-1-85798-218-3"         # its exact 978 conversion
TRAP_CLASS = "9781857982183"
CLEAN_OLD_RAW = "7-111-40000-3"
CLEAN_NEW_RAW = "978-7-111-40000-4"
CLEAN_CLASS = "9787111400004"
NC_OLD_RAW = "7-302-12345-4"
NC_NEW_RAW = "978-7-302-12345-3"
NC_CLASS = "9787302123453"
P4_OLD_RAW = "0-306-40615-2"
P4_NEW_RAW = "978-0-306-40615-7"
P5_OLD_RAW = "7-100-00001-7"
P5_NEW_RAW = "978-7-100-00001-7"
P6_OLD_RAW = "7-5000-0007-3"
P7_OLD_RAW = "7-89000-001-4"
P7_NEW_RAW = "978-7-89000-001-3"
ONLY_979_RAW = "9791234567896"            # provable 979-only new number
BAD_CHECKSUM_RAW = "9781857982184"        # flipped check digit


@dataclass
class World:
    case_id: str
    ledger: InventoryLedger
    grants: dict[str, BatchGrant]
    policies: dict[str, LibraryPolicy]
    tickets: dict[str, Ticket]
    reservations: list[Reservation]
    source_labels: dict[str, str] = field(default_factory=dict)
    authority: ListAuthority = field(
        default_factory=lambda: ListAuthority(DEMO_SECRET)
    )


def _registration(
    registration_id: str,
    raw_number: str,
    source_id: str,
    edition_id: str,
    cabinet_id: str,
    registered_at: str,
    publisher_literal: str,
    evidence_specs: list[tuple[str, str, str]] | None = None,
    note: str = "",
) -> Registration:
    evidence = [
        make_evidence(evidence_id, source_id, attests_number, issued_at)
        for evidence_id, attests_number, issued_at in (evidence_specs or [])
    ]
    return Registration(
        registration_id=registration_id,
        raw_number=raw_number,
        source_id=source_id,
        edition_id=edition_id,
        cabinet_id=cabinet_id,
        registered_at=registered_at,
        publisher_literal=publisher_literal,
        evidence=evidence,
        note=note,
    )


def _build_ledger(registrations: list[Registration]) -> InventoryLedger:
    ledger = InventoryLedger()
    for registration in registrations:
        ledger.add_registration(registration)
    return ledger


def _index_tickets(ledger: InventoryLedger, tickets: list[Ticket]) -> None:
    for ticket in tickets:
        ledger.attach_ticket(ticket.ticket_id, list(ticket.registration_ids))


# ---------------------------------------------------------------- flagship

def build_flagship_world() -> World:
    """The narrative world: the A/B edition trap, lawful co-issue and a 979."""
    publisher_trap = "青梧出版传媒有限公司"
    registrations = [
        _registration(
            "R-TRAP-OLD", TRAP_OLD_RAW, "SRC-A", "ED-JIA", CABINET_OLD,
            "2026-09-12", publisher_trap,
            [("EV-TRAP-A", TRAP_OLD_RAW, "2026-08-20")],
            note="两个来源对同一互转号类分别登记到甲版",
        ),
        _registration(
            "R-TRAP-NEW", TRAP_NEW_RAW, "SRC-B", "ED-YI", CABINET_NEW,
            "2026-09-13", publisher_trap,
            [("EV-TRAP-B", TRAP_NEW_RAW, "2026-08-21")],
            note="出版者字面与甲线完全相同，但登记到乙版",
        ),
        _registration(
            "R-QW-OLD", CLEAN_OLD_RAW, "SRC-QW", "ED-QW-STD", CABINET_OLD,
            "2026-09-05", "清梧出版有限公司",
            [("EV-QW-OLD", CLEAN_OLD_RAW, "2026-08-10")],
        ),
        _registration(
            "R-QW-NEW", CLEAN_NEW_RAW, "SRC-QW", "ED-QW-STD", CABINET_NEW,
            "2026-09-05", "清梧出版有限公司",
            [("EV-QW-NEW", CLEAN_NEW_RAW, "2026-08-10")],
        ),
        _registration(
            "R-979", ONLY_979_RAW, "SRC-979", "ED-979-ONLY", CABINET_NEW,
            "2026-09-20", "新号出版有限公司",
            [("EV-979", ONLY_979_RAW, "2026-09-01")],
            note="只有可证的 979 新号，无 ISBN-10 互转面",
        ),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-TRAP-A": BatchGrant(
            grant_id="BG-TRAP-A",
            title="跨馆批签·甲线旧柜",
            signing_source_id="SRC-A",
            approved_sources=["SRC-A"],
            applicable_editions=["ED-JIA"],
            scope_libraries=["LIB-EAST", "LIB-SOUTH"],
            issued_at="2026-09-28",
        ),
        "BG-TRAP-B": BatchGrant(
            grant_id="BG-TRAP-B",
            title="跨馆批签·乙线新柜",
            signing_source_id="SRC-B",
            approved_sources=["SRC-B"],
            applicable_editions=["ED-YI"],
            scope_libraries=["LIB-WEST", "LIB-NORTH"],
            issued_at="2026-09-28",
        ),
        "BG-QW": BatchGrant(
            grant_id="BG-QW",
            title="跨馆批签·清梧双柜联签",
            signing_source_id="SRC-QW",
            approved_sources=["SRC-QW", "SRC-979"],
            applicable_editions=["ED-QW-STD", "ED-979-ONLY"],
            scope_libraries=["LIB-CENTRAL", "LIB-NORTH"],
            issued_at="2026-09-28",
            note="可联用来源显式列出双源；适用书版显式列出两版",
        ),
    }
    tickets = [
        Ticket("T-TRAP-A", "BG-TRAP-A", "LIB-EAST", ["R-TRAP-OLD"],
               "2026-09-29", fulfills_reservation_id="RES-JIA"),
        Ticket("T-TRAP-B", "BG-TRAP-B", "LIB-WEST", ["R-TRAP-NEW"],
               "2026-09-29", fulfills_reservation_id="RES-YI"),
        Ticket("T-QW-CO", "BG-QW", "LIB-CENTRAL", ["R-QW-OLD", "R-QW-NEW"],
               "2026-09-29", fulfills_reservation_id="RES-QW-CO",
               note="旧新号同源于签源 SRC-QW、同书版，合法合发"),
        Ticket("T-979", "BG-QW", "LIB-NORTH", ["R-979"],
               "2026-09-29", fulfills_reservation_id="RES-979"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-JIA", "LIB-EAST", "ED-JIA", source_id="SRC-A"),
        Reservation("RES-YI", "LIB-WEST", "ED-YI", source_id="SRC-B"),
        Reservation("RES-QW-CO", "LIB-CENTRAL", "ED-QW-STD",
                    source_id="SRC-QW", coissue=True),
        Reservation("RES-979", "LIB-NORTH", "ED-979-ONLY", source_id="SRC-979"),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-main",
        ledger=ledger,
        grants=grants,
        policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
        source_labels={
            "SRC-A": "北麓旧档签发源",
            "SRC-B": "南阶新档签发源",
            "SRC-QW": "清梧书局签发源（批签签源）",
            "SRC-979": "九七九新号签发源",
        },
    )


# ------------------------------------------------------------- status matrix

def build_status_matrix_world() -> World:
    registrations = [
        _registration("R-ST-OKOLD", CLEAN_OLD_RAW, "SRC-ST1", "ED-ST-OK",
                      CABINET_OLD, "2026-10-01", "状态矩阵出版方",
                      [("EV-ST-1", CLEAN_OLD_RAW, "2026-09-01")]),
        _registration("R-ST-OK979", ONLY_979_RAW, "SRC-ST2", "ED-ST-979",
                      CABINET_NEW, "2026-10-01", "状态矩阵出版方",
                      [("EV-ST-2", ONLY_979_RAW, "2026-09-01")]),
        _registration("R-ST-BAD", BAD_CHECKSUM_RAW, "SRC-ST3", "ED-ST-BAD",
                      CABINET_NEW, "2026-10-01", "状态矩阵出版方", []),
        _registration("R-ST-NOEV", P4_OLD_RAW, "SRC-ST4", "ED-ST-NOEV",
                      CABINET_OLD, "2026-10-01", "状态矩阵出版方", []),
        _registration("R-ST-WRONGCAB", CLEAN_NEW_RAW, "SRC-ST1", "ED-ST-OK",
                      CABINET_OLD, "2026-10-01", "状态矩阵出版方",
                      [("EV-ST-5", CLEAN_NEW_RAW, "2026-09-01")],
                      note="合法 ISBN-13 登记到只收 ISBN-10 的旧柜"),
        _registration("R-ST-CA", TRAP_OLD_RAW, "SRC-STA", "ED-ST-CA",
                      CABINET_OLD, "2026-10-02", "同字面出版方",
                      [("EV-ST-CA", TRAP_OLD_RAW, "2026-09-01")]),
        _registration("R-ST-CB", TRAP_NEW_RAW, "SRC-STB", "ED-ST-CB",
                      CABINET_NEW, "2026-10-02", "同字面出版方",
                      [("EV-ST-CB", TRAP_NEW_RAW, "2026-09-01")]),
    ]
    ledger = _build_ledger(registrations)
    return World(
        case_id="GSB1109-PERSONAL-62414-status-matrix",
        ledger=ledger, grants={}, policies={}, tickets={}, reservations=[],
    )


# ------------------------------------------------------------ source choice

def build_source_choice_world() -> World:
    registrations = [
        _registration("R-CH1", NC_OLD_RAW, "SRC-C1", "ED-CHOOSE",
                      CABINET_OLD, "2026-10-02", "选书版出版方",
                      [("EV-CH1", NC_OLD_RAW, "2026-09-10")]),
        _registration("R-CH2", NC_NEW_RAW, "SRC-C2", "ED-CHOOSE",
                      CABINET_NEW, "2026-10-03", "选书版出版方",
                      [("EV-CH2", NC_NEW_RAW, "2026-09-10")]),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-CHOOSE": BatchGrant(
            grant_id="BG-CHOOSE",
            title="跨馆批签·多获准来源选一",
            signing_source_id="SRC-CONSORTIUM",
            approved_sources=["SRC-C1", "SRC-C2"],
            applicable_editions=["ED-CHOOSE"],
            scope_libraries=["LIB-CH"],
            issued_at="2026-10-04",
            note="馆方 LIB-CH 允许同一书版在两个获准来源中选其一",
        )
    }
    tickets = [
        Ticket("T-CH1", "BG-CHOOSE", "LIB-CH", ["R-CH1"], "2026-10-04",
               fulfills_reservation_id="RES-CHOOSE", choice_group_id="CG-CHOOSE"),
        Ticket("T-CH2", "BG-CHOOSE", "LIB-CH", ["R-CH2"], "2026-10-04",
               fulfills_reservation_id="RES-CHOOSE", choice_group_id="CG-CHOOSE"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-CHOOSE", "LIB-CH", "ED-CHOOSE", source_id=None),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-source-choice",
        ledger=ledger, grants=grants,
        policies={"LIB-CH": LibraryPolicy("LIB-CH", "any_approved")},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
        source_labels={"SRC-C1": "获准来源甲", "SRC-C2": "获准来源乙",
                       "SRC-CONSORTIUM": "跨馆批签签发方"},
    )


# --------------------------------------------------------- number contention

def build_number_contention_world() -> World:
    registrations = [
        _registration("R-NC-CO-O", NC_OLD_RAW, "SRC-NC-CO", "ED-NC",
                      CABINET_OLD, "2026-10-05", "争号书版出版方",
                      [("EV-NC-O", NC_OLD_RAW, "2026-09-15")]),
        _registration("R-NC-CO-N", NC_NEW_RAW, "SRC-NC-CO", "ED-NC",
                      CABINET_NEW, "2026-10-05", "争号书版出版方",
                      [("EV-NC-N", NC_NEW_RAW, "2026-09-15")]),
        _registration("R-NC-DUP", NC_NEW_RAW, "SRC-NC-DUP", "ED-NC",
                      CABINET_NEW, "2026-10-06", "争号书版出版方",
                      [("EV-NC-DUP", NC_NEW_RAW, "2026-09-16")],
                      note="另一票对同一号类的重复登记"),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-NC-CO": BatchGrant(
            "BG-NC-CO", "批签·合发票", "SRC-NC-CO", ["SRC-NC-CO"], ["ED-NC"],
            ["LIB-NC1"], "2026-10-07"),
        "BG-NC-SOLO": BatchGrant(
            "BG-NC-SOLO", "批签·单票", "SRC-NC-DUP", ["SRC-NC-DUP"], ["ED-NC"],
            ["LIB-NC2"], "2026-10-07"),
    }
    tickets = [
        Ticket("T-NC-CO", "BG-NC-CO", "LIB-NC1",
               ["R-NC-CO-O", "R-NC-CO-N"], "2026-10-07",
               fulfills_reservation_id="RES-NC-CO"),
        Ticket("T-NC-SOLO", "BG-NC-SOLO", "LIB-NC2", ["R-NC-DUP"], "2026-10-07",
               fulfills_reservation_id="RES-NC-SOLO"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-NC-CO", "LIB-NC1", "ED-NC", source_id="SRC-NC-CO",
                    coissue=True),
        Reservation("RES-NC-SOLO", "LIB-NC2", "ED-NC", source_id="SRC-NC-DUP"),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-number-contention",
        ledger=ledger, grants=grants, policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
    )


# --------------------------------------------------------- grant contention

def build_grant_contention_world() -> World:
    registrations = [
        _registration("R-GA", P5_OLD_RAW, "SRC-GA", "ED-GA", CABINET_OLD,
                      "2026-10-08", "甲馆书版方",
                      [("EV-GA", P5_OLD_RAW, "2026-09-20")]),
        _registration("R-GB", P6_OLD_RAW, "SRC-GB", "ED-GB", CABINET_OLD,
                      "2026-10-08", "乙馆书版方",
                      [("EV-GB", P6_OLD_RAW, "2026-09-20")]),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-WHOLE": BatchGrant(
            grant_id="BG-WHOLE",
            title="跨馆批签·单一整批许可",
            signing_source_id="SRC-BOARD",
            approved_sources=["SRC-GA", "SRC-GB"],
            applicable_editions=["ED-GA", "ED-GB"],
            scope_libraries=["LIB-G1", "LIB-G2"],
            issued_at="2026-10-09",
            exclusive_whole_batch=True,
            note="同一份整批许可只能支撑一张按票兑现的清单",
        )
    }
    tickets = [
        Ticket("T-GA", "BG-WHOLE", "LIB-G1", ["R-GA"], "2026-10-09",
               fulfills_reservation_id="RES-GA"),
        Ticket("T-GB", "BG-WHOLE", "LIB-G2", ["R-GB"], "2026-10-09",
               fulfills_reservation_id="RES-GB"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-GA", "LIB-G1", "ED-GA", source_id="SRC-GA"),
        Reservation("RES-GB", "LIB-G2", "ED-GB", source_id="SRC-GB"),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-grant-contention",
        ledger=ledger, grants=grants, policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
    )


# ------------------------------------------------------------- coissue rule

def build_coissue_rule_world() -> World:
    registrations = [
        _registration("R-CR-O", P7_OLD_RAW, "SRC-X", "ED-RULE", CABINET_OLD,
                      "2026-10-10", "合发规则书版方",
                      [("EV-CR-X", P7_OLD_RAW, "2026-09-25")]),
        _registration("R-CR-N", P7_NEW_RAW, "SRC-Y", "ED-RULE", CABINET_NEW,
                      "2026-10-10", "合发规则书版方",
                      [("EV-CR-Y", P7_NEW_RAW, "2026-09-25")]),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-RULE": BatchGrant(
            "BG-RULE", "跨馆批签·身份不合合发测试", "SRC-BOARD",
            ["SRC-X", "SRC-Y"], ["ED-RULE"], ["LIB-RULE"], "2026-10-11",
        )
    }
    tickets = [
        Ticket("T-RULE", "BG-RULE", "LIB-RULE", ["R-CR-O", "R-CR-N"],
               "2026-10-11", fulfills_reservation_id="RES-RULE-CO"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-RULE-CO", "LIB-RULE", "ED-RULE", coissue=True),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-coissue-rule",
        ledger=ledger, grants=grants, policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
    )


# ----------------------------------------------------------- scope violation

def build_scope_violation_world() -> World:
    registrations = [
        _registration("R-SV-OK", P4_OLD_RAW, "SRC-OK", "ED-OK", CABINET_OLD,
                      "2026-10-12", "范围测试出版方",
                      [("EV-SV-1", P4_OLD_RAW, "2026-09-28")]),
        _registration("R-SV-INTRUDER", P4_NEW_RAW, "SRC-INTRUDER", "ED-OK",
                      CABINET_NEW, "2026-10-12", "范围测试出版方",
                      [("EV-SV-2", P4_NEW_RAW, "2026-09-28")]),
    ]
    ledger = _build_ledger(registrations)
    grants = {
        "BG-SCOPE": BatchGrant(
            "BG-SCOPE", "批签·显式来源范围", "SRC-OK", ["SRC-OK"], ["ED-OK"],
            ["LIB-SV"], "2026-10-13",
        )
    }
    tickets = [
        Ticket("T-SCOPE", "BG-SCOPE", "LIB-SV",
               ["R-SV-OK", "R-SV-INTRUDER"], "2026-10-13",
               fulfills_reservation_id="RES-SCOPE"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-SCOPE", "LIB-SV", "ED-OK", source_id="SRC-OK"),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-scope-violation",
        ledger=ledger, grants=grants, policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
    )


# ------------------------------------------------------------- withdrawal

WITHDRAWAL_CLOSURE_IDS = ["R-WD-CO-O", "R-WD-CO-N", "R-WD-979"]


def _unrelated_isbn(index: int) -> str:
    body = "979" + f"{index:09d}"
    return body + ean.calc_check_digit(body)


def build_withdrawal_world(unrelated: int = 0) -> World:
    registrations = [
        _registration("R-WD-CO-O", P7_OLD_RAW, "SRC-WD", "ED-WD-CO",
                      CABINET_OLD, "2026-10-14", "撤票合发出版方",
                      [("EV-WD-O", P7_OLD_RAW, "2026-10-01")]),
        _registration("R-WD-CO-N", P7_NEW_RAW, "SRC-WD", "ED-WD-CO",
                      CABINET_NEW, "2026-10-14", "撤票合发出版方",
                      [("EV-WD-N", P7_NEW_RAW, "2026-10-01")]),
        _registration("R-WD-979", ONLY_979_RAW, "SRC-W9", "ED-WD-979",
                      CABINET_NEW, "2026-10-15", "撤票九七九出版方",
                      [("EV-WD-9", ONLY_979_RAW, "2026-10-02")]),
        _registration("R-OTHER", P4_OLD_RAW, "SRC-OTHER", "ED-OTHER",
                      CABINET_OLD, "2026-10-15", "无关他票出版方",
                      [("EV-OTHER", P4_OLD_RAW, "2026-10-02")]),
    ]
    ledger = _build_ledger(registrations)
    for index in range(unrelated):
        ledger.add_unrelated_record(
            UnrelatedBibliographicRecord(
                record_id=f"UNREL-{index:06d}",
                title=f"无关书目 {index:06d}",
                raw_isbn=_unrelated_isbn(index),
            )
        )
    grants = {
        "BG-WD": BatchGrant(
            "BG-WD", "跨馆批签·撤票目标", "SRC-WD", ["SRC-WD", "SRC-W9"],
            ["ED-WD-CO", "ED-WD-979"], ["LIB-WD"], "2026-10-16",
        ),
        "BG-OTHER": BatchGrant(
            "BG-OTHER", "跨馆批签·他票", "SRC-OTHER", ["SRC-OTHER"],
            ["ED-OTHER"], ["LIB-OTHER"], "2026-10-16",
        ),
    }
    tickets = [
        Ticket("T-WD", "BG-WD", "LIB-WD", WITHDRAWAL_CLOSURE_IDS,
               "2026-10-16"),
        Ticket("T-OTHER", "BG-OTHER", "LIB-OTHER", ["R-OTHER"],
               "2026-10-16", fulfills_reservation_id="RES-OTHER"),
    ]
    _index_tickets(ledger, tickets)
    reservations = [
        Reservation("RES-WD-CO", "LIB-WD", "ED-WD-CO",
                    source_id="SRC-WD", coissue=True),
        Reservation("RES-WD-979", "LIB-WD", "ED-WD-979", source_id="SRC-W9"),
        Reservation("RES-OTHER", "LIB-OTHER", "ED-OTHER", source_id="SRC-OTHER"),
    ]
    return World(
        case_id="GSB1109-PERSONAL-62414-withdrawal",
        ledger=ledger, grants=grants, policies={},
        tickets={ticket.ticket_id: ticket for ticket in tickets},
        reservations=reservations,
    )


def _planner(world: World) -> Planner:
    return Planner(
        world.ledger, world.grants, world.policies,
        authority=world.authority, clock=FIXED_CLOCK,
    )


def locality_probe(sizes: tuple[int, ...] = (100, 1_000, 50_000)) -> dict[str, Any]:
    """Measure withdrawal read volume / memory as unrelated catalog grows."""
    runs: list[dict[str, Any]] = []
    for size in sizes:
        world = build_withdrawal_world(unrelated=size)
        planner = _planner(world)
        plan_before = planner.plan(
            list(world.tickets.values()), world.reservations,
            case_id=f"withdraw-before-{size}",
        )
        world.ledger.counters.reset()
        tracemalloc.start(25)
        current_before = tracemalloc.get_traced_memory()[0]
        withdrawal = planner.withdraw_ticket("T-WD", world.tickets, plan_before)
        current_after, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        plan_after = planner.plan(
            list(world.tickets.values()), world.reservations,
            case_id=f"withdraw-after-{size}",
        )
        runs.append({
            "unrelated_record_count": size,
            "withdrawal_counter_delta": withdrawal.read_counters,
            "records_inspected": withdrawal.read_counters["records_inspected"],
            "unrelated_records_inspected": withdrawal.unrelated_records_inspected,
            "full_scans": withdrawal.full_scans,
            "closure_registration_count": len(withdrawal.affected_registration_ids),
            "affected_registration_ids": withdrawal.affected_registration_ids,
            "reverted_reservation_ids": withdrawal.reverted_reservation_ids,
            "current_memory_delta_kb": round(
                (current_after - current_before) / 1024, 2
            ),
            "withdrawal_peak_allocated_kb": round(peak / 1024, 2),
            "plan_after_fulfilled": [
                item.reservation_id for item in plan_after.fulfillments
            ],
            "other_ticket_still_committed": any(
                outcome.ticket_id == "T-OTHER"
                and outcome.status.value == "committed"
                for outcome in plan_after.ticket_outcomes
            ),
            "unrelated_catalog_size": withdrawal.unrelated_catalog_size,
        })
    read_independent = all(
        run["records_inspected"] == len(WITHDRAWAL_CLOSURE_IDS)
        and run["unrelated_records_inspected"] == 0
        and run["full_scans"] == 0
        for run in runs
    )
    peak_bounded = all(run["withdrawal_peak_allocated_kb"] < 1024 for run in runs)
    return {
        "schema": "gsb1109-locality-growth-probe/v1",
        "sizes": list(sizes),
        "runs": runs,
        "read_volume_independent_of_unrelated_growth": read_independent,
        "withdrawal_peak_memory_bounded_kb_under_1mib": peak_bounded,
        "rule": (
            "局部撤票只经 T-WD 的票索引读取真实牵连闭包（3 条登记）；"
            "无关书目放在独立清册字典中，撤票路径不扫描、不复制全册。"
        ),
    }


# ------------------------------------------------------------- acceptance

def _check(checks: list[dict], check_id: str, name: str, condition: bool,
           detail: str = "") -> bool:
    checks.append({
        "id": check_id,
        "name": name,
        "ok": bool(condition),
        "detail": detail,
    })
    return bool(condition)


def acceptance_checks() -> list[dict[str, Any]]:
    """Run every explicit requirement as an executable acceptance check."""
    checks: list[dict[str, Any]] = []

    # A01 number identity / conversion.
    trap_old = inspect_number(TRAP_OLD_RAW)
    trap_new = inspect_number(TRAP_NEW_RAW)
    _check(checks, "A01", "ISBN-10 与 978-13 互转号类同一",
           trap_old.valid and trap_new.valid
           and trap_old.canonical_key == trap_new.canonical_key == TRAP_CLASS
           and trap_old.generation.value == "ISBN10"
           and trap_new.generation.value == "ISBN13-978",
           f"keys={trap_old.canonical_key}/{trap_new.canonical_key}")

    # A02 979 only.
    only_979 = inspect_number(ONLY_979_RAW)
    from stdnum import isbn as std_isbn
    raised = False
    try:
        std_isbn.to_isbn10(ONLY_979_RAW)
    except Exception:
        raised = True
    _check(checks, "A02", "979 新号可证且无 ISBN-10 互转面",
           only_979.valid and only_979.generation.value == "ISBN13-979"
           and only_979.companion_compact is None and raised,
           f"generation={only_979.generation}")

    # A03 bad checksum.
    bad = inspect_number(BAD_CHECKSUM_RAW)
    _check(checks, "A03", "校验失败号码明确判为非法",
           (not bad.valid) and bad.error_code == "invalid_checksum",
           f"error={bad.error_code}")

    # A04 flagship list statuses.
    flagship = build_flagship_world()
    planner = _planner(flagship)
    plan = planner.plan(
        list(flagship.tickets.values()), flagship.reservations,
        case_id=flagship.case_id,
    )
    entries = {
        entry.registration_id: entry
        for cabinet in plan.lists.values() for entry in cabinet.entries
    }
    _check(
        checks, "A04", "叙事夹具状态：陷阱对=书版冲突，合发对与 979=可领",
        entries["R-TRAP-OLD"].status.value == "edition_conflict"
        and entries["R-TRAP-NEW"].status.value == "edition_conflict"
        and entries["R-TRAP-OLD"].conflict_edition_ids == ["ED-JIA", "ED-YI"]
        and entries["R-TRAP-NEW"].conflict_edition_ids == ["ED-JIA", "ED-YI"]
        and entries["R-QW-OLD"].status.value == "ready"
        and entries["R-QW-NEW"].status.value == "ready"
        and entries["R-979"].status.value == "ready",
        str({rid: entry.status.value for rid, entry in entries.items()}),
    )

    # A05 versions and credentials.
    old_list = plan.lists[CABINET_OLD].to_dict()
    new_list = plan.lists[CABINET_NEW].to_dict()
    authority = flagship.authority
    _check(
        checks, "A05", "两柜名单各有版本与可验凭据",
        old_list["version"] != new_list["version"]
        and authority.verify_list(old_list)
        and authority.verify_list(new_list)
        and len(old_list["credential"]["digest"]) == 64,
        f"old={old_list['version']} new={new_list['version']}",
    )
    tampered = copy.deepcopy(old_list)
    for entry in tampered["entries"]:
        if entry["status"] != "ready":
            entry["status"] = "ready"
            break
    _check(checks, "A05b", "篡改名单内容后凭据校验失败",
           not authority.verify_list(tampered), "digest mismatch detected")

    # A06 flagship plan.
    fulfilled = {item.reservation_id: item for item in plan.fulfillments}
    outcome_by_ticket = {item.ticket_id: item for item in plan.ticket_outcomes}
    edition_ok = all(
        item.edition_id == next(
            res.edition_id for res in flagship.reservations
            if res.reservation_id == item.reservation_id
        )
        for item in plan.fulfillments
    )
    coissue = fulfilled.get("RES-QW-CO")
    _check(
        checks, "A06", "正式成品只兑现两个合法完整预约且书版严格相合",
        set(fulfilled) == {"RES-QW-CO", "RES-979"}
        and edition_ok
        and coissue is not None and coissue.kind == "coissue"
        and {unit.registration_id for unit in coissue.units}
        == {"R-QW-OLD", "R-QW-NEW"}
        and coissue.selected_source_id == "SRC-QW"
        and fulfilled["RES-979"].units[0].registration_id == "R-979"
        and outcome_by_ticket["T-QW-CO"].status.value == "committed"
        and outcome_by_ticket["T-979"].status.value == "committed"
        and outcome_by_ticket["T-TRAP-A"].status.value == "blocked_not_claimable"
        and outcome_by_ticket["T-TRAP-B"].status.value == "blocked_not_claimable"
        and {item.reservation_id for item in plan.unfulfilled}
        == {"RES-JIA", "RES-YI"},
        f"fulfilled={sorted(fulfilled)}",
    )

    # A07 edition conflict record.
    edition_records = [c for c in plan.conflicts
                       if c.kind.value == "edition_conflict"]
    _check(
        checks, "A07", "书版冲突形成实际登记且写明同字面出版者",
        len(edition_records) == 1
        and edition_records[0].resource == TRAP_CLASS
        and {"ED-JIA", "ED-YI"} <= {
            edition for party in edition_records[0].parties
            for edition in party.edition_ids
        }
        and "青梧出版传媒有限公司" in edition_records[0].detail,
        edition_records[0].conflict_id if edition_records else "missing",
    )

    # A08 legacy defect contrast.
    trap_regs = [flagship.ledger.registrations[rid]
                 for rid in ("R-TRAP-OLD", "R-TRAP-NEW")]
    misroutes = legacy_cross_aggregate(
        trap_regs,
        [res for res in flagship.reservations
         if res.reservation_id in ("RES-JIA", "RES-YI")],
    )
    yroute = next((item for item in misroutes
                   if item.reservation_id == "RES-YI"), None)
    new_never_uses_trap = all(
        unit.registration_id not in {"R-TRAP-OLD", "R-TRAP-NEW"}
        for item in plan.fulfillments for unit in item.units
    )
    _check(
        checks, "A08", "旧汇总复现甲版书发乙版预约；新引擎不重犯",
        yroute is not None
        and yroute.assigned_registration_id == "R-TRAP-OLD"
        and yroute.assigned_edition_id == "ED-JIA"
        and yroute.reservation_edition_id == "ED-YI"
        and new_never_uses_trap,
        yroute.defect if yroute else "no legacy misroute",
    )

    # A09 status matrix covers every explicit state.
    matrix = build_status_matrix_world()
    matrix_plan = _planner(matrix).plan([], [], case_id=matrix.case_id)
    matrix_entries = {
        entry.registration_id: entry
        for cabinet in matrix_plan.lists.values() for entry in cabinet.entries
    }
    observed = {entry.status.value for entry in matrix_entries.values()}
    expected_mapping = {
        "R-ST-BAD": "invalid_isbn",
        "R-ST-WRONGCAB": "cabinet_format_rejected",
        "R-ST-NOEV": "missing_evidence",
        "R-ST-CA": "edition_conflict",
        "R-ST-CB": "edition_conflict",
        "R-ST-OKOLD": "ready",
        "R-ST-OK979": "ready",
    }
    mapping_ok = all(
        matrix_entries[rid].status.value == expected
        for rid, expected in expected_mapping.items()
    )
    _check(checks, "A09", "缺证/非法/柜世代不符/书版冲突/可领五态齐全且归位",
           {"invalid_isbn", "cabinet_format_rejected", "missing_evidence",
            "edition_conflict", "ready"} <= observed and mapping_ok,
           str({rid: e.status.value for rid, e in matrix_entries.items()}))

    # A10 atomic scope rejection.
    scope_world = build_scope_violation_world()
    scope_plan = _planner(scope_world).plan(
        list(scope_world.tickets.values()), scope_world.reservations,
        case_id=scope_world.case_id,
    )
    scope_outcome = scope_plan.ticket_outcomes[0]
    _check(
        checks, "A10", "批签来源/书版范围越界时整票原子拒绝",
        scope_outcome.status.value == "rejected_atomically"
        and not scope_plan.fulfillments
        and scope_plan.unfulfilled[0].reason_code == "ticket_rejected_scope"
        and any("SRC-INTRUDER" in error for error in scope_outcome.errors),
        "; ".join(scope_outcome.errors),
    )

    # A11 source choice.
    choice_world = build_source_choice_world()
    choice_plan = _planner(choice_world).plan(
        list(choice_world.tickets.values()), choice_world.reservations,
        case_id=choice_world.case_id,
    )
    choice_ful = choice_plan.fulfillments[0] if choice_plan.fulfillments else None
    choice_outcomes = {item.ticket_id: item for item in choice_plan.ticket_outcomes}
    _check(
        checks, "A11", "馆方 any_approved 时同一书版在获准来源中选其一",
        choice_ful is not None and choice_ful.reservation_id == "RES-CHOOSE"
        and choice_ful.kind == "source_choice"
        and choice_ful.selected_source_id == "SRC-C1"
        and choice_ful.units[0].registration_id == "R-CH1"
        and choice_outcomes["T-CH1"].status.value == "committed"
        and choice_outcomes["T-CH2"].status.value == "alternative_not_selected"
        and not [c for c in choice_plan.conflicts
                 if c.kind.value == "number_contention"],
        f"selected={choice_ful.selected_source_id if choice_ful else None}",
    )

    # A12 number contention.
    nc_world = build_number_contention_world()
    nc_planner = _planner(nc_world)
    nc_plan = nc_planner.plan(
        list(nc_world.tickets.values()), nc_world.reservations,
        case_id=nc_world.case_id,
    )
    nc_conflicts = [c for c in nc_plan.conflicts
                    if c.kind.value == "number_contention"]
    nc_record = nc_conflicts[0] if nc_conflicts else None
    solo_co = nc_planner.plan(
        [nc_world.tickets["T-NC-CO"]], [nc_world.reservations[0]],
        case_id="solo-nc-co",
    )
    solo_so = nc_planner.plan(
        [nc_world.tickets["T-NC-SOLO"]], [nc_world.reservations[1]],
        case_id="solo-nc-so",
    )
    _check(
        checks, "A12", "同号争用：分别可办、联合登记实际相冲并只兑现最大完整方案",
        len(nc_conflicts) == 1
        and nc_record.resource == NC_CLASS
        and set(nc_record.blocked_ticket_ids) == {"T-NC-SOLO"}
        and nc_record.winner_ticket_id == "T-NC-CO"
        and nc_record.solo_feasible is True
        and nc_plan.metrics["reservations_fulfilled"] == 1
        and {f.reservation_id for f in nc_plan.fulfillments} == {"RES-NC-CO"}
        and any(f.ticket_id == "T-NC-CO" for f in solo_co.fulfillments)
        and any(f.ticket_id == "T-NC-SOLO" for f in solo_so.fulfillments),
        f"conflict={nc_record.conflict_id if nc_record else None}",
    )

    # A13 grant permission contention.
    gc_world = build_grant_contention_world()
    gc_planner = _planner(gc_world)
    gc_plan = gc_planner.plan(
        list(gc_world.tickets.values()), gc_world.reservations,
        case_id=gc_world.case_id,
    )
    gc_conflicts = [c for c in gc_plan.conflicts
                    if c.kind.value == "batch_permission_contention"]
    gc_record = gc_conflicts[0] if gc_conflicts else None
    _check(
        checks, "A13", "整批许可争用：两张票单独可办，联合登记相冲",
        len(gc_conflicts) == 1
        and gc_record.resource == "BG-WHOLE"
        and gc_record.winner_ticket_id == "T-GA"
        and set(gc_record.blocked_ticket_ids) == {"T-GB"}
        and gc_record.solo_feasible is True
        and gc_plan.metrics["reservations_fulfilled"] == 1,
        gc_record.detail if gc_record else "missing",
    )

    # A14 coissue identity rule refusal.
    cr_world = build_coissue_rule_world()
    cr_plan = _planner(cr_world).plan(
        list(cr_world.tickets.values()), cr_world.reservations,
        case_id=cr_world.case_id,
    )
    cr_conflicts = [c for c in cr_plan.conflicts
                    if c.kind.value == "coissue_identity_mismatch"]
    _check(
        checks, "A14", "互转但来源身份不合的旧新号拒绝合发并登记",
        len(cr_conflicts) == 1
        and not cr_plan.fulfillments
        and cr_plan.unfulfilled[0].reason_code == "coissue_identity_mismatch"
        and all(e.status.value == "ready"
                for cabinet in cr_plan.lists.values() for e in cabinet.entries),
        cr_conflicts[0].detail if cr_conflicts else "missing",
    )

    # A15 withdrawal closure.
    wd_world = build_withdrawal_world(unrelated=0)
    wd_planner = _planner(wd_world)
    wd_plan = wd_planner.plan(
        list(wd_world.tickets.values()), wd_world.reservations,
        case_id=wd_world.case_id,
    )
    withdrawal = wd_planner.withdraw_ticket("T-WD", wd_world.tickets, wd_plan)
    wd_after = wd_planner.plan(
        list(wd_world.tickets.values()), wd_world.reservations,
        case_id=wd_world.case_id + "-after",
    )
    _check(
        checks, "A15", "撤票只影响真有关的 3 册与 2 个预约，他票不动",
        set(withdrawal.affected_registration_ids) == set(WITHDRAWAL_CLOSURE_IDS)
        and set(withdrawal.reverted_reservation_ids)
        == {"RES-WD-CO", "RES-WD-979"}
        and wd_world.tickets["T-WD"].status == "withdrawn"
        and wd_world.tickets["T-OTHER"].status == "approved"
        and {f.reservation_id for f in wd_after.fulfillments} == {"RES-OTHER"}
        and all(wd_world.ledger.registrations[rid].withdrawn
                for rid in WITHDRAWAL_CLOSURE_IDS)
        and not wd_world.ledger.registrations["R-OTHER"].withdrawn,
        f"reverted={withdrawal.reverted_reservation_ids}",
    )

    # A16 locality probe.
    probe = locality_probe()
    _check(
        checks, "A16", "五万无关书目下局部撤票读量恒定且不触无关清册",
        probe["read_volume_independent_of_unrelated_growth"]
        and probe["withdrawal_peak_memory_bounded_kb_under_1mib"],
        "runs=" + str([
            (run["unrelated_record_count"], run["records_inspected"],
             run["unrelated_records_inspected"], run["full_scans"],
             run["withdrawal_peak_allocated_kb"])
            for run in probe["runs"]
        ]),
    )

    return checks


# ------------------------------------------------------------- demo runner

def _write_case_bundle(directory: Path, world: World, plan: PlanResultLike,
                      case_title: str) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    plan_data = plan.to_dict()
    write_json(directory / "plan.json", plan_data)
    (directory / "plan.md").write_text(
        render_plan_markdown(plan), encoding="utf-8"
    )
    (directory / "conflict-report.md").write_text(
        render_conflict_report(plan), encoding="utf-8"
    )
    for cabinet_id, filename in ((CABINET_OLD, "old-cabinet-list.json"),
                                (CABINET_NEW, "new-cabinet-list.json")):
        list_data = plan.lists[cabinet_id].to_dict()
        write_json(directory / filename, list_data)
        (directory / filename.replace(".json", ".md")).write_text(
            render_list_markdown(list_data), encoding="utf-8"
        )
    summary = {
        "case_id": world.case_id,
        "title": case_title,
        "status": plan.status,
        "metrics": plan.metrics,
        "fulfillments": [item.to_dict() for item in plan.fulfillments],
        "unfulfilled": [item.to_dict() for item in plan.unfulfilled],
        "conflicts": [item.to_dict() for item in plan.conflicts],
        "ticket_outcomes": [item.to_dict() for item in plan.ticket_outcomes],
        "list_versions": plan.list_summaries(),
    }
    write_json(directory / "case-result.json", summary)
    return summary


# Type alias avoids importing PlanResult twice at runtime in annotations.
PlanResultLike = Any


def run_demo(out_dir: str | Path = "demo-output") -> dict[str, Any]:
    """Build every scenario, write all evidence artifacts and run checks."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "authority.json", {
        "issuer": "GSB1109-CabinetListAuthority",
        "algorithm": "HMAC-SHA256",
        "secret": DEMO_SECRET,
        "note": "演示用固定密钥；生产应由签发源密钥管理注入。",
    })

    evidence: dict[str, Any] = {"schema": "gsb1109-cabinet-demo-evidence/v1",
                                "clock": FIXED_CLOCK, "cases": {}}

    # Main flagship narrative.
    flagship = build_flagship_world()
    fp = _planner(flagship)
    trap_regs = [flagship.ledger.registrations[rid]
                 for rid in ("R-TRAP-OLD", "R-TRAP-NEW")]
    misroutes = legacy_cross_aggregate(
        trap_regs,
        [res for res in flagship.reservations
         if res.reservation_id in ("RES-JIA", "RES-YI")],
    )
    legacy_payload = {
        "schema": "gsb1109-legacy-misroute/v1",
        "note": "旧汇总缺陷复现（仅作回归对照，新引擎不使用）",
        "misroutes": [item.to_dict() for item in misroutes],
    }
    main_plan = fp.plan(
        list(flagship.tickets.values()), flagship.reservations,
        case_id=flagship.case_id, legacy_comparison=legacy_payload,
    )
    main_dir = out / "main"
    main_summary = _write_case_bundle(main_dir, flagship, main_plan,
                                      "主叙事：甲/乙书版陷阱 + 合法合发 + 979 新号")
    write_json(main_dir / "legacy-comparison.json", legacy_payload)
    legacy_md = [
        "# 旧汇总缺陷复现 vs 新引擎",
        "",
        "## 旧汇总（几份跨馆批签一起启用时的缺陷行为）",
        "",
    ]
    for item in misroutes:
        legacy_md.extend([
            f"- 预约 `{item.reservation_id}`（书版 `{item.reservation_edition_id}`）"
            f"被分配登记 `{item.assigned_registration_id}`，其真实书版是 "
            f"`{item.assigned_edition_id}`；旧汇总记录的汇总书版名是 "
            f"`{item.recorded_edition_id}`，号类 `{item.canonical_key}`，"
            f"出版者字面 `{item.publisher_literal}`。",
            f"  - 缺陷：{item.defect}",
        ])
    legacy_md.extend([
        "",
        "## 新引擎",
        "",
        "- 陷阱号类被判定 `edition_conflict`，T-TRAP-A/T-TRAP-B 按票整体阻断；",
        "- `RES-JIA`/`RES-YI` 均不兑现并给出明确原因；",
        "- 合法同源同版旧新号 `R-QW-OLD`/`R-QW-NEW` 在 T-QW-CO 内合发兑现 "
        "`RES-QW-CO`；979 新号 `R-979` 经 T-979 兑现 `RES-979`。",
    ])
    (main_dir / "legacy-comparison.md").write_text(
        "\n".join(legacy_md) + "\n", encoding="utf-8")
    evidence["cases"]["main"] = main_summary

    # Status matrix.
    matrix_world = build_status_matrix_world()
    matrix_plan = _planner(matrix_world).plan([], [], case_id=matrix_world.case_id)
    evidence["cases"]["status-matrix"] = _write_case_bundle(
        out / "cases" / "status-matrix", matrix_world, matrix_plan,
        "两柜重开名单的五态分类矩阵")

    # Source choice.
    choice_world = build_source_choice_world()
    choice_plan = _planner(choice_world).plan(
        list(choice_world.tickets.values()), choice_world.reservations,
        case_id=choice_world.case_id)
    evidence["cases"]["source-choice"] = _write_case_bundle(
        out / "cases" / "source-choice", choice_world, choice_plan,
        "同一书版在几个获准来源中选其一")

    # Number contention with solo evidence.
    nc_world = build_number_contention_world()
    nc_planner = _planner(nc_world)
    nc_plan = nc_planner.plan(
        list(nc_world.tickets.values()), nc_world.reservations,
        case_id=nc_world.case_id)
    nc_summary = _write_case_bundle(
        out / "cases" / "number-contention", nc_world, nc_plan,
        "同号争用：分别可办、联合相冲")
    solo_evidence = {}
    for ticket_id, reservation in (
        ("T-NC-CO", nc_world.reservations[0]),
        ("T-NC-SOLO", nc_world.reservations[1]),
    ):
        solo = nc_planner.plan([nc_world.tickets[ticket_id]], [reservation],
                               case_id=f"solo-{ticket_id}")
        solo_evidence[ticket_id] = {
            "status": solo.status,
            "fulfilled": [item.to_dict() for item in solo.fulfillments],
            "ticket_outcomes": [item.to_dict() for item in solo.ticket_outcomes],
        }
    write_json(out / "cases" / "number-contention" / "solo-evidence.json",
               solo_evidence)
    nc_summary["solo_evidence"] = solo_evidence
    evidence["cases"]["number-contention"] = nc_summary

    # Grant permission contention.
    gc_world = build_grant_contention_world()
    gc_plan = _planner(gc_world).plan(
        list(gc_world.tickets.values()), gc_world.reservations,
        case_id=gc_world.case_id)
    evidence["cases"]["grant-contention"] = _write_case_bundle(
        out / "cases" / "grant-contention", gc_world, gc_plan,
        "整批许可争用：两张跨馆票共用单一整批批签")

    # Coissue rule refusal.
    cr_world = build_coissue_rule_world()
    cr_plan = _planner(cr_world).plan(
        list(cr_world.tickets.values()), cr_world.reservations,
        case_id=cr_world.case_id)
    evidence["cases"]["coissue-rule"] = _write_case_bundle(
        out / "cases" / "coissue-rule", cr_world, cr_plan,
        "互转但签源身份不合的合发被拒绝并登记")

    # Withdrawal + locality probe.
    probe = locality_probe()
    write_json(out / "cases" / "withdrawal-locality" / "locality-evidence.json",
               probe)
    wd_world = build_withdrawal_world(unrelated=50_000)
    wd_planner = _planner(wd_world)
    wd_plan_before = wd_planner.plan(
        list(wd_world.tickets.values()), wd_world.reservations,
        case_id="withdrawal-50k-before")
    tracemalloc.start(25)
    mem_before = tracemalloc.get_traced_memory()[0]
    wd_result = wd_planner.withdraw_ticket("T-WD", wd_world.tickets,
                                           wd_plan_before)
    mem_current, mem_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    wd_result.memory_probe = {
        "unrelated_record_count": 50_000,
        "withdrawal_peak_allocated_kb": round(mem_peak / 1024, 2),
        "current_memory_delta_kb": round((mem_current - mem_before) / 1024, 2),
    }
    wd_plan_after = wd_planner.plan(
        list(wd_world.tickets.values()), wd_world.reservations,
        case_id="withdrawal-50k-after")
    wd_dir = out / "cases" / "withdrawal-locality"
    write_json(wd_dir / "withdrawal-result.json", wd_result.to_dict())
    write_json(wd_dir / "plan-after.json", wd_plan_after.to_dict())
    _write_case_bundle(wd_dir, wd_world, wd_plan_before,
                       "撤票前计划（含 50,000 无关书目）")
    evidence["cases"]["withdrawal-locality"] = {
        "withdrawal": wd_result.to_dict(),
        "plan_after_fulfilled": [
            item.reservation_id for item in wd_plan_after.fulfillments],
        "locality": probe,
    }

    checks = acceptance_checks()
    verification = {
        "schema": "gsb1109-verification/v1",
        "clock": FIXED_CLOCK,
        "checks": checks,
        "all_passed": all(check["ok"] for check in checks),
        "passed": sum(1 for check in checks if check["ok"]),
        "total": len(checks),
        "credential_checks": {
            "main_old": flagship.authority.verify_list(main_plan.lists[CABINET_OLD].to_dict()),
            "main_new": flagship.authority.verify_list(main_plan.lists[CABINET_NEW].to_dict()),
        },
    }
    write_json(out / "verification.json", verification)
    evidence["verification"] = verification

    summary_md = _render_demo_summary(evidence)
    (out / "DEMO_SUMMARY.md").write_text(summary_md, encoding="utf-8")
    write_json(out / "demo-evidence.json", evidence)
    return evidence


def _render_demo_summary(evidence: dict[str, Any]) -> str:
    verification = evidence["verification"]
    lines = [
        "# GSB1109-PERSONAL-62414 双柜 ISBN 兑现 · 离线演示结果",
        "",
        f"固定时钟：`{evidence['clock']}`；验收检查："
        f"**{verification['passed']}/{verification['total']} 通过**；"
        f"名单凭据校验：{verification['credential_checks']}",
        "",
        "## 场景矩阵",
        "",
        "| 场景 | 计划状态 | 兑现预约 | 冲突 | 关键事实 |",
        "| --- | --- | --- | --- | --- |",
    ]
    titles = {
        "main": "主叙事：甲乙书版陷阱/合法合发/979",
        "status-matrix": "两柜五态分类",
        "source-choice": "多获准来源选一",
        "number-contention": "同号争用相冲",
        "grant-contention": "整批许可争用",
        "coissue-rule": "合发身份规则拒绝",
        "withdrawal-locality": "局部撤票与读量局部性",
    }
    for key, title in titles.items():
        case = evidence["cases"][key]
        if key == "withdrawal-locality":
            locality = case["locality"]
            facts = (
                f"撤票闭包 {case['withdrawal']['affected_registration_ids']}；"
                f"回退预约 {case['withdrawal']['reverted_reservation_ids']}；"
                f"撤后兑现 {case['plan_after_fulfilled']}；"
                f"读量独立={locality['read_volume_independent_of_unrelated_growth']}"
            )
            status = "withdrawn-local"
            fulfilled = len(case["plan_after_fulfilled"])
            conflicts = 0
        else:
            metrics = case["metrics"]
            facts_parts = []
            if key == "main":
                facts_parts.append(
                    "陷阱对=edition_conflict 且 T-TRAP-A/B 整票阻断；"
                    "RES-QW-CO 同源合发、RES-979 兑现；旧汇总误路由 "
                    "RES-YI←R-TRAP-OLD(ED-JIA) 见 main/legacy-comparison.md")
            if key == "status-matrix":
                facts_parts.append("五态均有确定条目")
            if key == "source-choice":
                chosen = case["fulfillments"][0]
                facts_parts.append(
                    f"选定 {chosen['selected_source_id']} / {chosen['units'][0]['registration_id']}")
            if key == "number-contention":
                conflict = case["conflicts"][0]
                facts_parts.append(
                    f"{conflict['conflict_id']} 胜出 {conflict['winner_ticket_id']}；"
                    f"各方单独可办={conflict['solo_feasible']}")
            if key == "grant-contention":
                conflict = case["conflicts"][0]
                facts_parts.append(
                    f"{conflict['conflict_id']} 胜出 {conflict['winner_ticket_id']}")
            if key == "coissue-rule":
                facts_parts.append("COISSUE_IDENTITY_MISMATCH 登记并拒绝合发")
            facts = "；".join(facts_parts)
            status = case["status"]
            fulfilled = metrics["reservations_fulfilled"]
            conflicts = metrics["conflicts_total"]
        lines.append(
            f"| {title} | `{status}` | {fulfilled} | {conflicts} | {facts} |"
        )
    lines.extend([
        "",
        "## 产物索引",
        "",
        "- 主成品：`main/plan.json`、`main/plan.md`、"
        "`main/old-cabinet-list.json`、`main/new-cabinet-list.json`、"
        "`main/conflict-report.md`、`main/legacy-comparison.md`",
        "- 分场景：`cases/<case>/{plan.json,plan.md,case-result.json,"
        "old-cabinet-list.json,new-cabinet-list.json,conflict-report.md}`",
        "- 局部性证据：`cases/withdrawal-locality/locality-evidence.json`、"
        "`cases/withdrawal-locality/withdrawal-result.json`、"
        "`cases/withdrawal-locality/plan-after.json`",
        "- 验收回执：`verification.json`；汇总机器可读：`demo-evidence.json`",
        "- 复跑：`.venv/bin/python -m cabinet_isbn.cli demo --out demo-output` "
        "然后 `.venv/bin/python -m cabinet_isbn.cli verify`",
        "",
    ])
    return "\n".join(lines) + "\n"
