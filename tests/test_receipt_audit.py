from __future__ import annotations

import itertools

import pytest

from charset_normalizer import from_bytes
from charset_normalizer.models import CharsetMatches
from charset_normalizer.receipt_audit import (
    CandidateRecord,
    ReleasePlanNotFound,
    audit,
    audit_sources,
    build_matches,
    lookup,
    pairwise_verdicts,
    replay_appends,
    retained_records,
    select_release,
)

PAYLOAD = b"plain ascii ordering sample text"
DECODED = "plain ascii ordering sample text"


def records_abc() -> list[CandidateRecord]:
    return [
        CandidateRecord("A", "ASCII", 0.0, 0.4),
        CandidateRecord("B", "UTF-8", 0.004, 0.5),
        CandidateRecord("C", "Windows-1252", 0.008, 0.6),
    ]


def records_abcd() -> dict[str, CandidateRecord]:
    return {
        "A": CandidateRecord("A", "ASCII", 0.0, 0.4),
        "B": CandidateRecord("B", "UTF-8", 0.004, 0.5),
        "C": CandidateRecord("C", "Windows-1252", 0.008, 0.6),
        "D": CandidateRecord("D", "CP850", 0.008, 0.6),
    }


ABC_COSTS = {"A": 4, "B": 1, "C": 2, "D": 1}


def test_each_two_candidate_subset_has_exactly_one_winner():
    matches = build_matches(records_abc(), PAYLOAD, DECODED)
    verdicts = pairwise_verdicts(matches, ("A", "B", "C"))

    assert [(verdict.left, verdict.right, verdict.winner) for verdict in verdicts] == [
        ("A", "B", "B"),
        ("A", "C", "A"),
        ("B", "C", "C"),
    ]
    assert [verdict.is_tie for verdict in verdicts] == [False, False, False]

    for verdict in verdicts:
        assert verdict.left_before_right != verdict.right_before_left
        assert verdict.left_before_right or verdict.right_before_left


def test_three_candidate_receipt_contains_a_c_c_b_b_a_cycle():
    report = audit(records_abc(), PAYLOAD, DECODED)

    assert report.cycle is not None
    assert [edge.source for edge in report.cycle] == ["A", "C", "B"]
    assert report.order is None
    for edge in report.cycle:
        assert edge.source_before_target is True
        assert edge.target_before_source is False

    assert report.strict_edges["A"] == ("C",)
    assert report.strict_edges["C"] == ("B",)
    assert report.strict_edges["B"] == ("A",)


def test_native_best_does_not_imply_the_table_can_be_signed():
    container, _ = replay_appends(records_abc(), PAYLOAD, DECODED)

    assert container.best() is not None
    assert container.best().encoding == "cp1252"
    report = audit(records_abc(), PAYLOAD, DECODED)
    assert report.is_consistent is False
    assert report.order is None


@pytest.mark.parametrize(
    "intake, expected_best",
    [
        ("ABC", "cp1252"),
        ("ACB", "ascii"),
        ("BAC", "utf_8"),
        ("BCA", "ascii"),
        ("CAB", "utf_8"),
        ("CBA", "cp1252"),
    ],
)
def test_intake_order_changes_best_but_never_the_signed_table(intake, expected_best):
    records = {record.registration: record for record in records_abc()}
    container, _ = replay_appends(
        (records[registration] for registration in intake), PAYLOAD, DECODED
    )

    assert container.best() is not None
    assert container.best().encoding == expected_best

    report = audit(records_abc(), PAYLOAD, DECODED)
    assert report.order is None
    assert [(edge.source, edge.target) for edge in report.cycle or ()] == [
        ("A", "C"),
        ("C", "B"),
        ("B", "A"),
    ]


def test_abcd_intake_permutations_produce_different_bests_every_time():
    records = records_abcd()
    outcomes = {}
    for intake in itertools.permutations("ABCD"):
        container, _ = replay_appends(
            (records[registration] for registration in intake), PAYLOAD, DECODED
        )
        assert container.best() is not None
        outcomes[intake] = container.best().encoding
        assert len(container) == 3

    assert outcomes[("A", "B", "C", "D")] == "cp1252"
    assert outcomes[("A", "C", "B", "D")] == "ascii"
    assert outcomes[("D", "A", "B", "C")] == "utf_8"
    assert set(outcomes.values()) == {"ascii", "cp1252", "cp850", "utf_8"}
    for intake in itertools.permutations("ABCD"):
        report = audit(records_abc(), PAYLOAD, DECODED)
        assert report.order is None


def test_no_cycle_sample_keeps_ties_and_exact_threshold_with_a_checkable_order():
    records = [
        CandidateRecord("T1", "ASCII", 0.004, 0.5),
        CandidateRecord("T2", "Windows-1252", 0.004, 0.515625),
        CandidateRecord("S1", "UTF-8", 0.005, 0.8),
        CandidateRecord("S2", "CP850", 0.010, 0.4),
    ]
    matches = build_matches(records, PAYLOAD, DECODED)

    assert (matches["T1"] < matches["T2"]) is False
    assert (matches["T2"] < matches["T1"]) is False
    assert (matches["S1"] < matches["S2"]) is True
    assert (matches["S2"] < matches["S1"]) is False
    assert abs(records[2].chaos - records[3].chaos) == 0.005

    report = audit(records, PAYLOAD, DECODED)

    assert report.is_consistent is True
    assert report.ties == (("T1", "T2"),)
    assert report.order == ("S1", "T1", "T2", "S2")
    for verdict in report.verdicts:
        if verdict.is_tie:
            assert verdict.winner is None
        else:
            assert verdict.winner is not None

    for source, target in [
        ("S1", "T1"),
        ("S1", "T2"),
        ("S1", "S2"),
        ("T1", "S2"),
        ("T2", "S2"),
    ]:
        assert (matches[source] < matches[target]) is True


def test_tie_order_falls_back_to_registration_numbers():
    records = [
        CandidateRecord("B", "UTF-8", 0.004, 0.5),
        CandidateRecord("C", "ASCII", 0.004, 0.515625),
        CandidateRecord("A", "CP850", 0.004, 0.51953125),
    ]
    report = audit(records, PAYLOAD, DECODED, registration_order=["A", "B", "C"])

    assert report.registrations == ("A", "B", "C")
    assert report.ties == (("A", "B"), ("A", "C"), ("B", "C"))
    assert report.order == ("A", "B", "C")


def test_identical_decoded_text_does_not_merge_audit_comparison_scores():
    records = [
        CandidateRecord("X1", "ASCII", 0.004, 0.5),
        CandidateRecord("X2", "UTF-8", 0.004, 0.6),
        CandidateRecord("Y", "Windows-1252", 0.004, 0.515625),
    ]
    matches = build_matches(records, PAYLOAD, DECODED)

    assert str(matches["X1"]) == str(matches["X2"]) == str(matches["Y"])
    assert (matches["X1"] < matches["Y"]) is False
    assert (matches["Y"] < matches["X1"]) is False
    assert (matches["X2"] < matches["Y"]) is True
    assert (matches["Y"] < matches["X2"]) is False

    report = audit(records, PAYLOAD, DECODED)
    assert report.is_consistent is True
    assert report.ties == (("X1", "Y"),)
    assert report.order == ("X2", "X1", "Y")


def test_append_merges_same_text_and_same_score_into_a_submatch():
    records = [
        CandidateRecord("X1", "ASCII", 0.004, 0.5),
        CandidateRecord("X2", "UTF-8", 0.004, 0.6),
    ]
    container, originals = replay_appends(records, PAYLOAD, DECODED)

    assert len(container) == 1
    representative = container.best()
    assert representative is not None
    assert representative.encoding == "ascii"
    assert originals["X2"] in representative.submatch
    assert representative.could_be_from_charset == ["ascii", "utf_8"]


def test_second_independent_source_is_audited_after_a_contradiction():
    contradictory = records_abc()
    clean = [
        CandidateRecord("P", "ASCII", 0.004, 0.5),
        CandidateRecord("Q", "Windows-1252", 0.008, 0.52),
    ]

    reports = audit_sources(
        {
            "first.txt": (contradictory, PAYLOAD, DECODED),
            "second.txt": (
                clean,
                b"another plain ascii source",
                "another plain ascii source",
            ),
        }
    )

    assert reports["first.txt"].cycle is not None
    assert reports["first.txt"].order is None
    assert reports["second.txt"].cycle is None
    assert reports["second.txt"].order == ("Q", "P")


def test_report_names_original_candidates_and_the_actual_cycle():
    report = audit(records_abc(), PAYLOAD, DECODED)
    rendered = report.render()

    assert "A (ascii) vs C (cp1252): A < C [<:True >:False]" in rendered
    assert "B (utf_8) vs C (cp1252): C < B [<:False >:True]" in rendered
    assert "A (ascii) vs B (utf_8): B < A [<:False >:True]" in rendered
    assert "cycle: A -> C -> B -> A" in rendered
    assert "A < C: True (reverse C: False)" in rendered


def test_constructed_normal_matches_keep_the_ordinary_best():
    best_guess = from_bytes(b"plain ascii text. " * 100).best()
    assert best_guess is not None
    assert best_guess.encoding == "ascii"

    records = [
        CandidateRecord("utf8", "UTF-8", 0.05, 0.6),
        CandidateRecord("ascii", "ASCII", 0.0, 0.4),
    ]
    container, _ = replay_appends(records, PAYLOAD, DECODED)
    assert container.best() is not None
    assert container.best().encoding == "ascii"


def test_release_keeps_both_old_signatures_and_returns_a_checkable_order():
    records = records_abcd()
    plan = select_release(
        records,
        "ABCD",
        ABC_COSTS,
        PAYLOAD,
        {"UTF-8": "B", "CP850": "C"},
        DECODED,
    )

    assert plan.deferred == ("A",)
    assert plan.cost == 4
    assert plan.retained == ("B", "C", "D")
    assert plan.order == ("C", "D", "B")
    assert plan.report.is_consistent is True
    assert plan.report.ties == (("C", "D"),)

    assert plan.container.best() is not None
    assert plan.container.best().encoding == "cp1252"
    assert lookup(plan.container, "UTF-8") is plan.originals["B"]
    assert lookup(plan.container, "CP850") is plan.originals["C"]
    assert plan.originals["D"] in plan.container.best().submatch


def test_deferring_b_would_be_cheaper_but_breaks_the_utf8_signature():
    records = records_abcd()
    container, originals = replay_appends(
        (records[registration] for registration in "ACD"), PAYLOAD, DECODED
    )

    assert lookup(container, "UTF-8") is None
    assert lookup(container, "CP850") is originals["C"]
    assert audit(
        retained_records(records, "ACD", container), PAYLOAD, DECODED
    ).is_consistent

    plan = select_release(records, "ABCD", ABC_COSTS, PAYLOAD, {"UTF-8": "B"}, DECODED)
    assert plan.deferred == ("C", "D")
    assert plan.cost == 3


def test_deferring_only_c_leaves_the_original_a_b_d_cycle():
    records = records_abcd()
    container, _ = replay_appends(
        (records[registration] for registration in "ABD"), PAYLOAD, DECODED
    )
    kept = retained_records(records, "ABD", container)
    report = audit(kept, PAYLOAD, DECODED, registration_order=["A", "B", "D"])

    assert report.cycle is not None
    assert [(edge.source, edge.target) for edge in report.cycle] == [
        ("A", "D"),
        ("D", "B"),
        ("B", "A"),
    ]
    assert report.order is None


def test_no_release_plan_reports_remaining_signatures_and_irreducible_loop():
    records = records_abcd()

    with pytest.raises(ReleasePlanNotFound) as raised:
        select_release(
            records,
            "ABCD",
            ABC_COSTS,
            PAYLOAD,
            {"UTF-8": "B", "CP850": "C", "ASCII": "A"},
            DECODED,
        )

    assert raised.value.signed == {"UTF-8": "B", "CP850": "C", "ASCII": "A"}
    assert raised.value.residual_cycle is not None
    cycle = raised.value.residual_cycle
    assert [edge.source for edge in cycle] == ["A", "D", "B"]
    for edge in cycle:
        assert edge.source_before_target is True
        assert edge.target_before_source is False
    assert "A -> D -> B -> A" in str(raised.value)


def test_released_best_and_by_name_reads_are_really_from_the_container():
    records = records_abcd()
    original, _ = replay_appends(
        (records[registration] for registration in "ABCD"), PAYLOAD, DECODED
    )
    assert original.best() is not None
    assert original.best().encoding == "cp1252"

    plan = select_release(records, "ABCD", ABC_COSTS, PAYLOAD, {"UTF-8": "B"}, DECODED)
    assert plan.container.best() is not None
    assert plan.container.best().encoding == "utf_8"
    assert lookup(plan.container, "UTF-8") is plan.originals["B"]
    assert plan.order == ("B", "A")
    assert list(plan.retained) == ["A", "B"]


def test_deferred_c_is_removed_even_though_cp850_still_answers_cp1252():
    records = records_abcd()
    plan = select_release(records, "ABCD", ABC_COSTS, PAYLOAD, {"UTF-8": "B"}, DECODED)

    assert plan.deferred == ("C", "D")
    assert "C" not in plan.originals
    assert "D" not in plan.originals
    assert lookup(plan.container, "CP850") is None
    assert lookup(plan.container, "Windows-1252") is None
    assert lookup(plan.container, "ASCII") is plan.originals["A"]


def test_auditing_does_not_mutate_the_constructed_matches():
    matches = build_matches(records_abc(), PAYLOAD, DECODED)
    before = {
        registration: (match.encoding, match.chaos, match.coherence)
        for registration, match in matches.items()
    }

    audit(records_abc(), PAYLOAD, DECODED)

    after = {
        registration: (match.encoding, match.chaos, match.coherence)
        for registration, match in matches.items()
    }
    assert before == after


def test_alias_receipts_share_evidence_only_with_the_same_identity():
    shared = [
        CandidateRecord("R1", "UTF-8", 0.004, 0.5, identity="K1"),
        CandidateRecord("R2", "Windows-1252", 0.004, 0.5, identity="K1"),
    ]
    report = audit(shared, PAYLOAD, DECODED)

    assert report.registrations == ("K1",)
    assert report.groups["K1"].registrations == ("R1", "R2")
    assert report.groups["K1"].encodings == ("utf_8", "cp1252")
    assert report.groups["K1"].evidence_conflict is False
    assert report.order == ("K1",)

    separate = [
        CandidateRecord("R1", "UTF-8", 0.004, 0.5),
        CandidateRecord("R2", "Windows-1252", 0.004, 0.5),
    ]
    separate_report = audit(separate, PAYLOAD, DECODED)

    assert separate_report.registrations == ("R1", "R2")
    assert separate_report.ties == (("R1", "R2"),)
    assert separate_report.order == ("R1", "R2")


def test_alias_receipt_keeps_its_own_comparison_scores():
    records = [
        CandidateRecord("R1", "UTF-8", 0.004, 0.5, identity="K1"),
        CandidateRecord("R2", "Windows-1252", 0.004, 0.72, identity="K1"),
        CandidateRecord("S", "ASCII", 0.004, 0.51, identity="K2"),
    ]
    report = audit(records, PAYLOAD, DECODED)

    assert report.groups["K1"].evidence_conflict is True
    assert report.groups["K1"].evidence == records[0]
    assert report.strict_edges == {"K1": (), "K2": ()}
    assert report.ties == (("K1", "K2"),)
    assert report.order == ("K1", "K2")


def test_report_lists_every_candidate_and_its_own_verdict():
    records = [
        CandidateRecord("R1", "UTF-8", 0.004, 0.5, identity="K1"),
        CandidateRecord("R2", "Windows-1252", 0.004, 0.5, identity="K1"),
        CandidateRecord("S", "ASCII", 0.004, 0.51171875, identity="K2"),
    ]
    rendered = audit(records, PAYLOAD, DECODED).render()

    assert "K1 (utf_8) aliases=R1,R2" in rendered
    assert "K2 (ascii)" in rendered
    assert "K1 (utf_8) vs K2 (ascii): tie [<:False >:False]" in rendered
    assert "ties: K1=K2" in rendered


def test_every_permutation_has_the_same_pairwise_evidence():
    relations = set()
    for order in itertools.permutations(("A", "B", "C")):
        matches = build_matches(records_abc(), PAYLOAD, DECODED)
        for verdict in pairwise_verdicts(matches, order):
            relations.add(
                (
                    frozenset((verdict.left, verdict.right)),
                    verdict.winner,
                    verdict.is_tie,
                )
            )

    assert relations == {
        (frozenset(("A", "B")), "B", False),
        (frozenset(("A", "C")), "A", False),
        (frozenset(("B", "C")), "C", False),
    }


def test_charset_matches_best_remains_the_same_stock_operation():
    container, originals = replay_appends(records_abc(), PAYLOAD, DECODED)
    stock = CharsetMatches()
    stock.append(originals["B"])

    assert container.best() is not None
    assert container.best().encoding == "cp1252"
    assert stock.best() == originals["B"]
    assert [match.encoding for match in container] == [
        "cp1252",
        "utf_8",
        "ascii",
    ]
    assert [match.encoding for match in stock] == ["utf_8"]
