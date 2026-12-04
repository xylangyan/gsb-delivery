"""Clock generation audits of Received relay evidence."""

import datetime

import pytest
from work_budget import bounded_text_work

import mailparser
from mailparser import clock_audit
from mailparser.clock_audit import (
    BoundaryOption,
    ClockGeneration,
    ClockVisa,
    audit_clocks,
    build_evidence,
    extract_hop_clocks,
)
from mailparser.exceptions import MailParserAuditError

STAMP = "Thu, 01 Oct 2026 12:{minute:02d}:{second:02d} +0000"


def _hop(sender, receiver, minute, second, *, tail=""):
    """Build one Received body with an observable two-hop second value."""
    return (
        f"from {sender} by {receiver} with ESMTP{tail}; "
        + STAMP.format(minute=minute, second=second)
    )


def _three_mail_evidence():
    """A->B, B->C, C->A mails with one-second observed clock rollback."""
    mails = [
        ("A", 15, [_hop("x", "a", 1, 10), _hop("a", "b", 1, 9)]),
        ("B", 16, [_hop("x", "b", 2, 10), _hop("b", "c", 2, 9)]),
        ("C", 20, [_hop("x", "c", 3, 10), _hop("c", "a", 3, 9)]),
    ]
    return [build_evidence(mid, seq, raws) for mid, seq, raws in mails]


def _generations():
    return {
        "a": [
            ClockGeneration("old", (-2, 2)),
            ClockGeneration("new", (-2, 2)),
        ],
        "b": [ClockGeneration("old", (-2, 2))],
        "c": [ClockGeneration("old", (-2, 2))],
    }


def test_physical_by_appearance_is_the_receiving_clock():
    """A ``by`` inside a hostname or comment cannot select the receiver."""
    raw = (
        "from derby.example (note by relay) by mx.example with ESMTP; "
        + STAMP.format(minute=1, second=0)
    )
    hop = extract_hop_clocks(raw)
    assert hop.host == "mx.example"
    assert raw[hop.by_span[0] : hop.by_span[1]] == "by"
    assert raw[hop.stamp_span[0] :].strip().startswith("Thu")
    assert hop.stamp == datetime.datetime(
        2026, 10, 1, 12, 1, 0, tzinfo=datetime.timezone.utc
    )
    assert hop.reason is None


def test_by_span_points_at_original_folded_bytes():
    """The offsets remain valid on the original evidence, including folding."""
    raw = (
        "from sender.example by\r\n mx.example\twith ESMTP; "
        + STAMP.format(minute=1, second=0)
    )
    hop = extract_hop_clocks(raw)
    assert hop.host == "mx.example"
    assert raw[hop.by_span[0] : hop.by_span[1]] == "by"


def test_extraction_is_linear_in_header_length():
    """One bounded scanner pass locates the receiver and stamp."""
    padding = "x" * 4000
    raw = (
        f"from {padding}.example by mx.example with ESMTP; "
        + STAMP.format(minute=1, second=0)
    )
    with bounded_text_work(
        clock_audit, ("split_received",), len(raw), factor=8
    ):
        hop = extract_hop_clocks(raw)
    assert hop.host == "mx.example"


def test_undatable_headers_are_listed_without_fabricated_edges():
    """Missing stamps or by-clauses never become direct relay edges."""
    evidence = build_evidence(
        "W",
        22,
        [
            "from x by a with ESMTP",
            _hop("a", "b", 1, 10),
            "from z with ESMTP; " + STAMP.format(minute=1, second=11),
        ],
    )
    assert evidence.edges == []
    assert [hop.reason for hop in evidence.undatable] == [
        "missing-stamp",
        "missing-by-clause",
    ]
    assert all("edge omitted" in item for item in evidence.warnings)


def test_unbalanced_header_fails_closed():
    """Ambiguous lexical delimiters keep the header out of the edge set."""
    hop = extract_hop_clocks(
        "from x by a (unclosed; " + STAMP.format(minute=1, second=0)
    )
    assert hop.stamp is None
    assert hop.reason == "unclosed-comment"
    evidence = build_evidence("W", 1, ["from x by a (unclosed"])
    assert evidence.edges == []
    assert evidence.undatable[0].reason == "unclosed-comment"


def test_all_old_generation_is_a_single_three_edge_conflict():
    """The shared A->B->C->A inequalities cannot hold on one generation."""
    result = audit_clocks(
        _three_mail_evidence(),
        {host: [ClockGeneration("old", (-2, 2))] for host in "abc"},
        {},
        [],
    )
    assert result.feasible is False
    assert len(result.conflicts) == 1
    assert [edge["mail_id"] for edge in result.conflicts[0]["edges"]] == [
        "A",
        "B",
        "C",
    ]


def test_visa_and_boundary_select_only_the_early_change():
    """Only boundary 17 with a -3 s jump satisfies the three mails."""
    boundaries = {
        "a": [
            BoundaryOption(17, "new"),
            BoundaryOption(23, "new"),
        ]
    }
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    result = audit_clocks(
        _three_mail_evidence(), _generations(), boundaries, [visa]
    )
    assert result.feasible is True
    assert result.boundaries == {"a": 17}
    corrections = {
        (item.host, item.generation): item.correction
        for item in result.assignments
    }
    assert corrections[("a", "new")] - corrections[("a", "old")] == -3
    assert result.ambiguity["feasible_boundary_count"] == 1
    assert result.ambiguity["alternative_boundaries"] == []
    assert result.ambiguity["ambiguous_corrections"]  # values not unique


def test_visa_anchors_the_new_generation_at_its_sequence():
    """A boundary later than the visa sequence is rejected outright."""
    boundaries = {"a": [BoundaryOption(23, "new")]}
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    result = audit_clocks(
        _three_mail_evidence(), _generations(), boundaries, [visa]
    )
    assert result.feasible is False
    assert result.conflicts[0]["visas"] == [
        {"host": "a", "sequence": 20, "difference": (-3, -3)}
    ]


def test_shared_boundary_cannot_be_picked_per_message():
    """Favouring a new clock for C but not D is impossible with one record."""
    evidence = _three_mail_evidence()
    evidence.append(
        build_evidence(
            "D",
            21,
            [_hop("x", "a", 4, 10), _hop("a", "b", 4, 9)],
        )
    )
    boundaries = {
        "a": [
            BoundaryOption(17, "new"),
            BoundaryOption(23, "new"),
        ]
    }
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    result = audit_clocks(evidence, _generations(), boundaries, [visa])
    assert result.feasible is False
    conflict = result.conflicts[0]
    ids = {edge["mail_id"] for edge in conflict["edges"]}
    assert "D" in ids
    assert conflict["visas"]  # the shared visa stays reviewable


def test_conflict_shrinking_ignores_disjoint_evidence():
    """Feasible edges on separate hosts are excluded from the conflict."""
    def local_hop(sender, receiver, second):
        return _hop(sender, receiver, 5, second)

    cycle = _three_mail_evidence()
    disjoint = build_evidence(
        "separate",
        22,
        [local_hop("p", "q", 10), local_hop("q", "r", 11)],
    )
    generations = {
        host: [ClockGeneration("old", (-2, 2))] for host in "abc"
    }
    generations.update(
        {
            "p": [ClockGeneration("old", (-2, 2))],
            "q": [ClockGeneration("old", (-2, 2))],
            "r": [ClockGeneration("old", (-2, 2))],
        }
    )
    result = audit_clocks(cycle + [disjoint], generations, {}, [])
    assert result.feasible is False
    assert len(result.conflicts) == 1
    ids = {edge["mail_id"] for edge in result.conflicts[0]["edges"]}
    assert ids == {"A", "B", "C"}


def test_same_host_and_date_stay_distinct_across_generations():
    """Sequence position, not hostname or date, selects the generation."""
    evidence = _three_mail_evidence()
    boundaries = {"a": [BoundaryOption(17, "new")]}
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    result = audit_clocks(evidence, _generations(), boundaries, [visa])
    assert result.feasible is True
    # Mail A (15) uses a/old; mail C (20) uses a/new under one boundary.
    mail_a = next(item for item in evidence if item.mail_id == "A")
    mail_c = next(item for item in evidence if item.mail_id == "C")
    assert mail_a.hops[0].host == mail_c.hops[1].host == "a"


def test_unrelated_devices_are_never_expanded():
    """A large irrelevant reference population does not enter the solve."""
    generations = _generations()
    generations.update(
        {
            f"unused-{index}": [
                ClockGeneration("old", (-2, 2)),
                ClockGeneration("new", (-2, 2)),
            ]
            for index in range(50)
        }
    )
    boundaries = {
        "a": [
            BoundaryOption(17, "new"),
            BoundaryOption(23, "new"),
        ]
    }
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    result = audit_clocks(
        _three_mail_evidence(), generations, boundaries, [visa]
    )
    assert result.feasible is True
    assert {item.host for item in result.assignments} == {"a", "b", "c"}


def test_adding_a_visa_reuses_extracted_evidence():
    """A new visa re-runs only the solver, not the message parsing."""
    evidence = _three_mail_evidence()
    boundaries = {
        "a": [
            BoundaryOption(17, "new"),
            BoundaryOption(23, "new"),
        ]
    }
    without_visa = audit_clocks(evidence, _generations(), boundaries, [])
    visa = ClockVisa("a", 20, "old", "new", difference=-3)
    with_visa = audit_clocks(
        evidence, _generations(), boundaries, [visa]
    )
    assert without_visa.evidence is with_visa.evidence or (
        without_visa.evidence == with_visa.evidence
    )
    assert with_visa.boundaries == {"a": 17}


def test_allowed_corrections_restrict_the_domain():
    """An explicit correction set overrides the full numeric range."""
    generations = {
        "a": [
            ClockGeneration("old", (-2, 2), frozenset({2})),
            ClockGeneration("new", (-2, 2), frozenset({-2})),
        ],
        "b": [ClockGeneration("old", (-2, 2))],
        "c": [ClockGeneration("old", (-2, 2))],
    }
    boundaries = {"a": [BoundaryOption(17, "new")]}
    visa = ClockVisa("a", 20, "old", "new", difference=-4)
    result = audit_clocks(
        _three_mail_evidence(), generations, boundaries, [visa]
    )
    assert result.feasible is True
    corrections = {
        (item.host, item.generation): item.correction
        for item in result.assignments
    }
    assert corrections[("a", "old")] == 2
    assert corrections[("a", "new")] == -2


def test_reference_validation_fails_closed():
    """Damaged reference data raises instead of guessing a generation."""
    evidence = _three_mail_evidence()
    with pytest.raises(MailParserAuditError, match="duplicate boundary"):
        audit_clocks(
            evidence,
            _generations(),
            {"a": [BoundaryOption(17, "new"), BoundaryOption(17, "new")]},
            [],
        )
    with pytest.raises(MailParserAuditError, match="no boundary record"):
        audit_clocks(evidence, _generations(), {}, [])
    with pytest.raises(MailParserAuditError, match="exceeds"):
        audit_clocks(
            evidence,
            {host: [ClockGeneration("old", (-3, 2))] for host in "abc"},
            {},
            [],
        )
    with pytest.raises(MailParserAuditError, match="invalid visa"):
        audit_clocks(
            evidence,
            _generations(),
            {},
            [
                ClockVisa(
                    "a",
                    20,
                    "old",
                    "new",
                    difference_min=1,
                    difference_max=0,
                )
            ],
        )


def test_mailparser_exposes_byte_preserved_audit_evidence():
    """The public parser keeps raw octets and physical spans in sync."""
    raw = (
        b"Date: Thu, 01 Oct 2026 12:00:00 +0000\r\n"
        b"From: alice@example.com\r\nTo: bob@example.com\r\n"
        b"Received: from x by a with ESMTP; "
        b"Thu, 01 Oct 2026 12:01:10 +0000\r\n"
        b"Received: from a by\r\n b with ESMTP; "
        b"Thu, 01 Oct 2026 12:01:09 +0000\r\n\r\nbody"
    )
    mail = mailparser.parse_from_bytes(raw)
    evidence = mail.clock_audit_evidence("mail-1", 15)
    assert evidence.undatable == []
    edge = evidence.edges[0]
    assert (edge.sender, edge.receiver, edge.transit_seconds) == (
        "a",
        "b",
        -1,
    )
    second_hop = evidence.hops[1]
    assert second_hop.raw[
        second_hop.by_span[0] : second_hop.by_span[1]
    ] == "by"
