"""Tests for the SDMX stage-revision intake ledger (:mod:`sdmx.revision`).

The central scenario mirrors the task handover: one dataflow with North and
South series at dates 1 and 2 (North 7/8, South 12/13), a version 2 that
replaces only the North series with North day-2 = 9 (North day-1 withdrawn),
a date-only report that must keep 9 and 13 with series proof, an old
``information`` draft carrying North day-1 = 20 visible only in the review area,
and a late-arriving append with an older official issue number that must not
resurrect the withdrawn North day-1.
"""

from __future__ import annotations

import pandas as pd
import pandas.testing as pdt
import pytest

import sdmx
from sdmx.model import v21
from sdmx.model.common import ActionType
from sdmx.revision import (
    BatchNotReady,
    Handover,
    IssueOrder,
    PublicationLibrary,
    Rejection,
    RejectionReason,
    RevisionLedger,
    Scope,
    SheetRejected,
    WithdrawalReason,
    build_observation,
    canonical_key,
    render_audit_report,
)
from sdmx.revision_demo import (
    assert_scenario,
    build_scenario_ledger,
    demonstrate_atomic_rejections,
)

N1 = {"SERIES": "N", "TIME": "1"}
N2 = {"SERIES": "N", "TIME": "2"}
S1 = {"SERIES": "S", "TIME": "1"}
S2 = {"SERIES": "S", "TIME": "2"}

FULL_SCOPE = Scope.patterns({"SERIES": ["N", "S"], "TIME": ["1", "2"]})
NORTH_SCOPE = Scope.series([{"SERIES": "N"}])


def obs(value, day: str, series: str = "N") -> v21.Observation:
    return build_observation(value, {"SERIES": series}, {"TIME": day})


def seed_ledger() -> RevisionLedger:
    ledger = RevisionLedger(dataflow_id="DF-TEST", structure_version="1.0")
    ledger.receive(
        Handover.create(
            "replace",
            [obs(7, "1"), obs(8, "2"), obs(12, "1", "S"), obs(13, "2", "S")],
            FULL_SCOPE,
            issue_no="R-01",
            sheet_id="V1",
            structure_version="1.0",
        )
    )
    return ledger


# ---------------------------------------------------------------------------
# The prose scenario
# ---------------------------------------------------------------------------


def test_north_south_scenario_from_demo_builder() -> None:
    ledger = build_scenario_ledger()
    assert_scenario(ledger)
    demonstrate_atomic_rejections()


def test_scenario_values_and_withdrawal_reasons() -> None:
    ledger = build_scenario_ledger()

    assert ledger.current_value(N1) is None
    assert ledger.current_value(N2) == 9
    assert ledger.current_value(S1) == 12
    assert ledger.current_value(S2) == 13

    withdrawals = ledger.withdrawals_for(N1)
    assert len(withdrawals) == 1
    withdrawal = withdrawals[0]
    assert withdrawal.reason is WithdrawalReason.REPLACE_OMITTED
    assert withdrawal.receipt_id == "V2-NORTH-REPLACE"
    assert withdrawal.issue_label == "R-02"
    assert withdrawal.previous_value == 7
    assert withdrawal.previous_receipt_id == "V1-INIT"
    assert "replace" in withdrawal.detail


def test_each_version_is_inspectable_with_the_original_sdmx_model() -> None:
    ledger = build_scenario_ledger()

    v1 = ledger.version("V1-INIT")
    assert isinstance(v1.dataset, v21.DataSet)
    assert v1.dataset.action is ActionType.replace
    assert all(
        isinstance(observation, v21.Observation) for observation in v1.dataset.obs
    )
    for key, expected in ((N1, 7), (N2, 8), (S1, 12), (S2, 13)):
        entry = v1.get_entry(key)
        assert entry is not None and entry.observation.value == expected

    frame = sdmx.to_pandas(v1.dataset)
    expected = pd.Series(
        [7, 8, 12, 13],
        index=pd.MultiIndex.from_tuples(
            [("N", "1"), ("N", "2"), ("S", "1"), ("S", "2")],
            names=["SERIES", "TIME"],
        ),
        dtype="float64",
        name="value",
    )
    pdt.assert_series_equal(frame.sort_index(), expected.sort_index())

    v2 = ledger.version("V2-NORTH-REPLACE")
    assert v2.get_entry(N1) is None
    for key, expected in ((N2, 9), (S1, 12), (S2, 13)):
        entry = v2.get_entry(key)
        assert entry is not None and entry.observation.value == expected
    assert len(v2.withdrawals) == 1 and v2.withdrawals[0].key_text == "SERIES=N, TIME=1"


def test_date_only_page_keeps_both_day_two_records_with_series_proof() -> None:
    ledger = build_scenario_ledger()

    # The page is inspected right after 第 2 版, so project that version snapshot.
    page = ledger.project(["TIME"], version="V2-NORTH-REPLACE")
    assert page.rows and all(
        row.provenance.issue_no in {"R-01", "R-02"} for row in page.rows
    )
    day_two = page.rows_for(TIME="2")
    assert len(day_two) == 2

    proofs = {row.provenance.source_sheet: row for row in day_two}
    assert set(proofs) == {"V2-NORTH-REPLACE", "V1-INIT"}

    north_row = proofs["V2-NORTH-REPLACE"]
    assert north_row.value == 9
    assert north_row.display == {"TIME": "2"}
    assert north_row.hidden_dimensions == {"SERIES": "N"}
    assert north_row.full_key == tuple(sorted(N2.items()))
    assert north_row.provenance.series_dimensions == {"SERIES": "N"}
    assert north_row.provenance.observation_dimensions == {"TIME": "2"}

    south_row = proofs["V1-INIT"]
    assert south_row.value == 13
    assert south_row.hidden_dimensions == {"SERIES": "S"}
    assert south_row.provenance.series_dimensions == {"SERIES": "S"}

    # The projected display key TIME=2 is a collision of two distinct originals.
    collision_groups = list(page.collisions.values())
    assert len(collision_groups) == 1
    assert {row.key_text for row in collision_groups[0]} == {
        "SERIES=N, TIME=2",
        "SERIES=S, TIME=2",
    }

    frame = page.to_pandas()
    day_two_frame = frame[frame["TIME"] == "2"].set_index("full_key")
    assert day_two_frame.loc["SERIES=N, TIME=2", "value"] == 9
    assert day_two_frame.loc["SERIES=S, TIME=2", "value"] == 13


def test_full_key_identity_combines_series_key_and_observation_dimension() -> None:
    north_day_two = obs(9, "2", "N")
    south_day_two = obs(13, "2", "S")
    assert canonical_key(north_day_two) == tuple(sorted(N2.items()))
    assert canonical_key(south_day_two) == tuple(sorted(S2.items()))
    assert canonical_key(north_day_two) != canonical_key(south_day_two)

    # Same displayed date, same value shape, but different complete identity.
    assert north_day_two.key.TIME == "2" and south_day_two.key.TIME == "2"
    assert north_day_two.key.SERIES == "N"
    assert south_day_two.key.SERIES == "S"


def test_information_draft_is_confined_to_review_area() -> None:
    ledger = seed_ledger()
    versions_before = len(ledger.versions)

    ledger.receive(
        Handover.create(
            "information",
            [obs(20, "1")],
            Scope.exact([N1]),
            sheet_id="DRAFT",
            note="旧草案",
        )
    )

    assert ledger.current_value(N1) == 7  # published value untouched
    assert [version.receipt.sheet_id for version in ledger.versions] == ["V1"]
    assert len(ledger.versions) == versions_before

    review = ledger.review
    assert len(review.receipts) == 1
    assert review.observations[0].value == 20
    assert review.filter(key=N1, sheet_id="DRAFT")
    review_dataset = review.as_dataset()
    assert review_dataset.action is ActionType.information
    assert review_dataset.obs[0].value == 20

    # Information sheets are still bounded by their declared scope.
    bad_info = Handover.create(
        "information",
        [obs(20, "1"), obs(99, "2", "S")],
        Scope.exact([N1]),
        sheet_id="BAD-INFO-SCOPE",
    )
    rejection = ledger.try_receive(bad_info)
    assert isinstance(rejection, Rejection)
    assert rejection.reason.value == "scope_violation"
    assert len(ledger.review.receipts) == 1


def test_late_old_issue_append_is_replayed_by_issue_not_arrival() -> None:
    ledger = build_scenario_ledger()

    arrival_order = [receipt.sheet_id for receipt in ledger.receipts]
    assert arrival_order == [
        "V1-INIT",
        "V2-NORTH-REPLACE",
        "DRAFT-INFO-N1-20",
        "LATE-APPEND-R01A",
    ]

    issue_order = [receipt.sheet_id for receipt in ledger.result.ordered_receipts]
    assert issue_order.index("LATE-APPEND-R01A") < issue_order.index("V2-NORTH-REPLACE")
    assert issue_order[0] == "V1-INIT"

    # The withdrawn North day-1 is not resurrected by arrival order.
    assert ledger.current_value(N1) is None
    assert ledger.version("V2-NORTH-REPLACE").get_entry(N1) is None

    # The historical checkpoint at the late append's canonical position is
    # queryable and still shows the original North day-1 value 7 from V1.
    late_version = ledger.version("LATE-APPEND-R01A")
    assert late_version.seq == 2
    late_entry = late_version.get_entry(N1)
    assert late_entry is not None and late_entry.observation.value == 7
    assert late_version.receipt.arrival_seq == 4

    # The late sheet is an actual recorded receipt for reconciliation.
    late_receipt = next(r for r in ledger.receipts if r.sheet_id == "LATE-APPEND-R01A")
    assert late_receipt.arrival_seq == 4
    assert late_receipt.issue_label == "R-01a"
    assert ledger.is_before_stop("R-01a")
    assert not ledger.is_before_stop("R-02")


def test_issue_order_is_natural_and_total() -> None:
    def order(value: object) -> IssueOrder:
        coerced = IssueOrder.coerce(value)
        assert coerced is not None
        return coerced

    assert order("R-2") < order("R-10")
    assert order(2) < order("10")
    assert order("R-01") < order("R-01a") < order("R-02")
    assert order("2026-01-01") < order("2026-02-01")


# ---------------------------------------------------------------------------
# Atomic rejection
# ---------------------------------------------------------------------------


def test_out_of_scope_item_rejects_whole_sheet_and_keeps_old_versions() -> None:
    ledger = seed_ledger()
    snapshot = {
        key: entry.observation.value for key, entry in ledger.current_state().items()
    }

    bad = Handover.create(
        "replace",
        [obs(9, "2"), obs(13, "2", "S")],  # South item outside North-only scope
        NORTH_SCOPE,
        issue_no="R-02",
        sheet_id="BAD-SCOPE",
    )
    with pytest.raises(SheetRejected) as exc_info:
        ledger.receive(bad)

    rejection = exc_info.value.rejection
    assert rejection.reason is RejectionReason.SCOPE_VIOLATION
    assert any("SERIES=S, TIME=2" in item["key"] for item in rejection.offending)
    assert ledger.rejections[-1].sheet_id == "BAD-SCOPE"

    # Nothing from the sheet is booked; state and history unchanged.
    assert {
        key: entry.observation.value for key, entry in ledger.current_state().items()
    } == snapshot
    assert [version.receipt.sheet_id for version in ledger.versions] == ["V1"]
    v1_s2 = ledger.version("V1").get_entry(S2)
    assert v1_s2 is not None and v1_s2.observation.value == 13


def test_append_conflict_on_effective_key_rejects_whole_sheet() -> None:
    ledger = seed_ledger()

    # A clean append of a genuinely new key is accepted.
    ledger.receive(
        Handover.create(
            "append",
            [build_observation(15, {"SERIES": "N"}, {"TIME": "3"})],
            Scope.exact([{"SERIES": "N", "TIME": "3"}]),
            issue_no="R-02",
            sheet_id="APPEND-N3",
        )
    )
    assert ledger.current_value({"SERIES": "N", "TIME": "3"}) == 15

    # Conflicting key plus a brand-new key in the same sheet -> whole sheet out.
    bad = Handover.create(
        "append",
        [obs(10, "2"), build_observation(16, {"SERIES": "S"}, {"TIME": "3"})],
        Scope.patterns({"SERIES": ["N", "S"], "TIME": ["2", "3"]}),
        issue_no="R-03",
        sheet_id="BAD-APPEND",
    )
    result = ledger.try_receive(bad)
    assert isinstance(result, Rejection)
    assert result.reason.value == "append_key_conflict"
    assert any("SERIES=N, TIME=2" in item["key"] for item in result.offending)

    assert ledger.current_value(N2) == 8  # conflict key untouched
    assert (
        ledger.current_value({"SERIES": "S", "TIME": "3"}) is None
    )  # new key also not booked
    assert ledger.current_value({"SERIES": "N", "TIME": "3"}) == 15
    assert [r.sheet_id for r in ledger.receipts] == ["V1", "APPEND-N3"]
    v1_n1 = ledger.version("V1").get_entry(N1)
    assert v1_n1 is not None and v1_n1.observation.value == 7


def test_append_adds_only_brand_new_keys() -> None:
    ledger = seed_ledger()
    ledger.receive(
        Handover.create(
            "append",
            [
                build_observation(99, {"SERIES": "N"}, {"TIME": "3"}),
                build_observation(100, {"SERIES": "S"}, {"TIME": "3"}),
            ],
            Scope.patterns({"SERIES": ["N", "S"], "TIME": "3"}),
            issue_no="R-02",
            sheet_id="APPEND-DAY3",
        )
    )
    # Existing observations are untouched and the new complete keys are added.
    assert ledger.current_value(N1) == 7
    assert ledger.current_value(N2) == 8
    assert ledger.current_value(S1) == 12
    assert ledger.current_value(S2) == 13
    assert ledger.current_value({"SERIES": "N", "TIME": "3"}) == 99
    assert ledger.current_value({"SERIES": "S", "TIME": "3"}) == 100
    assert [v.receipt.sheet_id for v in ledger.versions] == ["V1", "APPEND-DAY3"]


def test_missing_issue_number_and_duplicate_keys_are_rejected() -> None:
    ledger = seed_ledger()

    no_issue = Handover.create(
        "append",
        [obs(1, "3")],
        Scope.exact([{"SERIES": "N", "TIME": "3"}]),
        sheet_id="NO-ISSUE",
    )
    rejection = ledger.try_receive(no_issue)
    assert isinstance(rejection, Rejection)
    assert rejection.reason.value == "missing_issue_no"

    duplicate_in_sheet = Handover.create(
        "replace",
        [obs(9, "2"), obs(10, "2")],
        NORTH_SCOPE,
        issue_no="R-02",
        sheet_id="DUP-KEYS",
    )
    rejection = ledger.try_receive(duplicate_in_sheet)
    assert isinstance(rejection, Rejection)
    assert rejection.reason.value == "duplicate_key_in_sheet"
    assert ledger.current_value(N2) == 8


# ---------------------------------------------------------------------------
# Delete semantics
# ---------------------------------------------------------------------------


def test_delete_by_complete_keys_records_reason() -> None:
    ledger = seed_ledger()
    ledger.receive(
        Handover.create(
            "delete",
            [obs(7, "1")],
            Scope.exact([N1]),
            issue_no="R-02",
            sheet_id="DEL-N1",
        )
    )

    assert ledger.current_value(N1) is None
    assert ledger.current_value(N2) == 8
    assert ledger.current_value(S1) == 12
    assert ledger.current_value(S2) == 13

    withdrawals = ledger.withdrawals_for(N1)
    assert len(withdrawals) == 1
    assert withdrawals[0].reason is WithdrawalReason.DELETE_COMPLETE_KEY
    assert withdrawals[0].receipt_id == "DEL-N1"
    assert withdrawals[0].previous_value == 7


def test_delete_by_explicit_series_range_with_empty_payload() -> None:
    ledger = seed_ledger()
    ledger.receive(
        Handover.create(
            "delete",
            [],
            Scope.series([{"SERIES": "S"}]),
            issue_no="R-02",
            sheet_id="DEL-SOUTH-RANGE",
        )
    )

    assert ledger.current_value(S1) is None
    assert ledger.current_value(S2) is None
    assert ledger.current_value(N1) == 7
    assert ledger.current_value(N2) == 8

    reasons = {w.key_text: w.reason for w in ledger.withdrawals}
    assert reasons["SERIES=S, TIME=1"] is WithdrawalReason.DELETE_SERIES_RANGE
    assert reasons["SERIES=S, TIME=2"] is WithdrawalReason.DELETE_SERIES_RANGE


# ---------------------------------------------------------------------------
# Correction batch completeness gate
# ---------------------------------------------------------------------------


def test_correction_batch_is_accepted_only_when_all_sheets_arrived() -> None:
    ledger = seed_ledger()
    batch = ledger.register_batch(
        "BATCH-V3",
        expected_sheet_ids={"B3-N", "B3-S"},
        version_label="V3",
        gate=True,
    )

    ledger.receive(
        Handover.create(
            "replace",
            [obs(90, "2")],
            NORTH_SCOPE,
            issue_no="R-03",
            sheet_id="B3-N",
            batch="BATCH-V3",
        )
    )
    assert not batch.ready
    assert [v.receipt.sheet_id for v in ledger.versions] == ["V1"]
    assert ledger.current_value(N2) == 8  # pending batch has no published effect

    with pytest.raises(BatchNotReady):
        ledger.release_batch("BATCH-V3")

    ledger.receive(
        Handover.create(
            "replace",
            [obs(130, "2", "S")],
            Scope.series([{"SERIES": "S"}]),
            issue_no="R-03",
            sheet_id="B3-S",
            batch="BATCH-V3",
        )
    )
    assert batch.ready
    released = ledger.release_batch("BATCH-V3")
    assert {version.receipt.sheet_id for version in released} == {"B3-N", "B3-S"}

    assert ledger.current_value(N2) == 90
    assert ledger.current_value(S2) == 130
    assert ledger.current_value(N1) is None  # B3-N omitted North day-1
    assert ledger.current_value(S1) is None  # B3-S omitted South day-1
    assert [v.receipt.sheet_id for v in ledger.versions] == ["V1", "B3-N", "B3-S"]


# ---------------------------------------------------------------------------
# Long-series segment queries and incremental identity
# ---------------------------------------------------------------------------


def test_segment_query_returns_part_and_adjacent_splice_points_without_rewrite() -> (
    None
):
    ledger = RevisionLedger(dataflow_id="DF-LONG", structure_version="1.0")
    long_series = [
        build_observation(100 + day, {"SERIES": "LONG"}, {"TIME": str(day)})
        for day in range(1, 21)
    ]
    other_series = [
        build_observation(1000 + day, {"SERIES": "OTHER"}, {"TIME": str(day)})
        for day in (1, 2)
    ]
    ledger.receive(
        Handover.create(
            "replace",
            long_series + other_series,
            Scope.everything(),
            issue_no="R-01",
            sheet_id="LONG-INIT",
        )
    )

    other_s2 = ledger.current_state()[
        tuple(sorted({"SERIES": "OTHER", "TIME": "2"}.items()))
    ]
    long_t9 = ledger.current_state()[
        tuple(sorted({"SERIES": "LONG", "TIME": "9"}.items()))
    ]
    other_obs_before = other_s2.observation
    long_t9_obs_before = long_t9.observation

    # A new sheet changes only the middle segment TIME 10..12 of the long series.
    segment_scope = Scope.patterns({"SERIES": "LONG", "TIME": ["10", "11", "12"]})
    ledger.receive(
        Handover.create(
            "replace",
            [
                build_observation(910, {"SERIES": "LONG"}, {"TIME": "10"}),
                build_observation(911, {"SERIES": "LONG"}, {"TIME": "11"}),
                build_observation(912, {"SERIES": "LONG"}, {"TIME": "12"}),
            ],
            segment_scope,
            issue_no="R-02",
            sheet_id="LONG-SEGMENT-10-12",
        )
    )

    segment = ledger.segment(
        series={"SERIES": "LONG"}, dimension="TIME", start="10", end="12", neighbors=2
    )
    roles = {(point.dimension_value, point.role) for point in segment.points}
    assert ("10", "segment") in roles
    assert ("11", "segment") in roles
    assert ("12", "segment") in roles
    assert ("9", "before_neighbor") in roles
    assert ("8", "before_neighbor") in roles
    assert ("13", "after_neighbor") in roles
    assert ("14", "after_neighbor") in roles
    before_splice = segment.before_splice
    after_splice = segment.after_splice
    assert before_splice is not None and after_splice is not None
    assert before_splice.dimension_value == "9"
    assert after_splice.dimension_value == "13"
    assert [point.value for point in segment.segment_points] == [910, 911, 912]
    assert before_splice.value == 109
    assert after_splice.value == 113

    segment_dataset = segment.dataset()
    assert len(segment_dataset.obs) == 7

    # The same segment query against the segment-update version snapshot works.
    versioned_segment = ledger.segment(
        series={"SERIES": "LONG"},
        dimension="TIME",
        start="10",
        end="12",
        neighbors=1,
        version="LONG-SEGMENT-10-12",
    )
    assert [point.value for point in versioned_segment.segment_points] == [
        910,
        911,
        912,
    ]
    assert versioned_segment.before_splice is not None
    assert versioned_segment.before_splice.dimension_value == "9"

    # Unrelated series and adjacent splice observations are the same model objects:
    # the segment update never rewrote them.
    assert (
        ledger.current_state()[
            tuple(sorted({"SERIES": "OTHER", "TIME": "2"}.items()))
        ].observation
        is other_obs_before
    )
    assert (
        ledger.current_state()[
            tuple(sorted({"SERIES": "LONG", "TIME": "9"}.items()))
        ].observation
        is long_t9_obs_before
    )
    assert ledger.current_value({"SERIES": "OTHER", "TIME": "1"}) == 1001
    assert ledger.current_value({"SERIES": "LONG", "TIME": "1"}) == 101
    assert ledger.current_value({"SERIES": "LONG", "TIME": "20"}) == 120


# ---------------------------------------------------------------------------
# Library routing and report
# ---------------------------------------------------------------------------


def test_publication_library_routes_by_dataflow() -> None:
    library = PublicationLibrary()
    library.receive(
        Handover.create(
            "replace",
            [obs(7, "1")],
            Scope.exact([N1]),
            issue_no="R-01",
            sheet_id="DF-A-1",
            dataflow_id="DF-A",
        )
    )
    library.receive(
        Handover.create(
            "replace",
            [build_observation(55, {"SERIES": "X"}, {"TIME": "1"})],
            Scope.exact([{"SERIES": "X", "TIME": "1"}]),
            issue_no="R-01",
            sheet_id="DF-B-1",
            dataflow_id="DF-B",
        )
    )

    assert set(library.ledgers) == {"DF-A", "DF-B"}
    assert library.ledger("DF-A").current_value(N1) == 7
    assert library.ledger("DF-B").current_value({"SERIES": "X", "TIME": "1"}) == 55
    report = library.render_report()
    assert "DF-A" in report and "DF-B" in report
    assert "DF-A-1" in report and "DF-B-1" in report


def test_report_contains_versions_withdrawals_and_review() -> None:
    report = render_audit_report(build_scenario_ledger())
    assert "各版观察" in report
    assert "SERIES=N, TIME=1" in report
    assert "replace_scope_omitted" in report
    assert "审校区" in report
    assert "DRAFT-INFO-N1-20" in report
    assert "LATE-APPEND-R01A" in report
