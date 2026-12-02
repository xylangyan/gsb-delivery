"""Tests for the optional Babel shift-board (班牌) output.

The scenarios are the small en_GB / ``Hm`` page on the DST fall-back
workday 2024-11-03 in ``America/New_York`` described in the task:

* two rows 05:10-05:20Z and 05:20-05:30Z, each signed 10 minutes, sharing
  handover ``HB-01``; offsets may only sit on the first row's end or the
  second row's end;
* a third row 05:30-06:30Z with no signed duration whose two endpoints both
  print as ``01:30``; three rows and two shared handovers make the page
  unique without any offset.
"""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from babel import shiftboard
from babel.dates import format_interval
from babel.shift_board import ShiftBoard as SnakeShiftBoard
from babel.shiftboard import (
    END,
    START,
    EndpointRef,
    Handover,
    ShiftBoard,
    ShiftRow,
    enumerate_utc_candidates,
    format_numeric_offset,
    format_shift_board,
    parse_board_text,
    parse_endpoint_reading,
    publish_shift_board,
    reconcile_shift_board,
    verify_board_text,
    verify_shift_board,
)

WORKDAY = dt.date(2024, 11, 3)
ZONE = "America/New_York"
UTC = dt.timezone.utc
EN_DASH = "–"


def utc(hour: int, minute: int) -> dt.datetime:
    return dt.datetime(2024, 11, 3, hour, minute, tzinfo=UTC)


@pytest.fixture
def two_rows():
    return [
        ShiftRow(utc(5, 10), utc(5, 20), signed_minutes=10),
        ShiftRow(utc(5, 20), utc(5, 30), signed_minutes=10),
    ]


@pytest.fixture
def three_rows(two_rows):
    return two_rows + [ShiftRow(utc(5, 30), utc(6, 30))]


def ref(row: int, side: str) -> EndpointRef:
    return EndpointRef(row, side)


class TestCandidateEnumeration:
    def test_fallback_hour_has_two_utc_candidates(self):
        candidates = enumerate_utc_candidates(WORKDAY, ZONE, 1, 20)
        assert candidates == (utc(5, 20), utc(6, 20))

    def test_half_hour_repeated(self):
        candidates = enumerate_utc_candidates(WORKDAY, ZONE, 1, 30)
        assert candidates == (utc(5, 30), utc(6, 30))

    def test_earlier_and_later_round_offsets(self):
        zone = ZoneInfo(ZONE)
        early = utc(5, 20).astimezone(zone)
        late = utc(6, 30).astimezone(zone)
        assert early.utcoffset() == dt.timedelta(hours=-4)
        assert late.utcoffset() == dt.timedelta(hours=-5)

    def test_uses_workday_only_not_system_clock(self):
        with freeze_time("2026-12-03 12:00:00"):
            assert enumerate_utc_candidates(WORKDAY, ZONE, 1, 10) == (
                utc(5, 10),
                utc(6, 10),
            )


class TestTwoRowPage:
    def test_plain_page_is_ambiguous_between_two_rounds(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
            locale="en_GB",
            skeleton="Hm",
        )
        published = board.publish()
        assert published.status == "ambiguous"
        assert published.offset_positions == ()
        assert published.lines == ("01:10" + EN_DASH + "01:20", "01:20" + EN_DASH + "01:30")
        assert published.text == (
            "01:10" + EN_DASH + "01:20\n@HB-01\n01:20" + EN_DASH + "01:30"
        )
        assert len(published.interpretations) == 2

        early, late = published.interpretations
        assert early == {
            ref(0, START): utc(5, 10),
            ref(0, END): utc(5, 20),
            ref(1, START): utc(5, 20),
            ref(1, END): utc(5, 30),
        }
        assert late == {
            ref(0, START): utc(6, 10),
            ref(0, END): utc(6, 20),
            ref(1, START): utc(6, 20),
            ref(1, END): utc(6, 30),
        }
        assert set(published.unresolved) == set(board.slots)

    @pytest.mark.parametrize(
        ("allowed", "expected_annotated"),
        [
            ([ref(0, END), ref(1, END)], ref(0, END)),
            ([ref(1, END)], ref(1, END)),
        ],
    )
    def test_one_true_offset_disambiguates(
        self,
        two_rows,
        allowed,
        expected_annotated,
    ):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
        )
        published = board.publish(allowed_positions=allowed)
        assert published.status == "unique"
        assert published.offset_positions == (expected_annotated,)
        assert len(published.minimal_plans[0]) == 1
        assignment = published.interpretations[0]
        assert assignment == board.ground_truth_assignment()
        check = published.cross_check()
        assert check.matches_original
        assert check.mismatches == ()
        assert check.handover_correspondence["HB-01"] == (utc(5, 20),)

    def test_tie_can_choose_second_approved_end(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
        )
        published = board.publish(
            allowed_positions=[ref(0, END), ref(1, END)],
            tie="last",
        )
        assert published.offset_positions == (ref(1, END),)
        assert published.lines == (
            "01:10" + EN_DASH + "01:20",
            "01:20" + EN_DASH + "01:30-04:00",
        )
        assert published.cross_check().matches_original

    def test_minimal_plans_lists_both_equal_choices(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
        )
        published = board.publish(
            allowed_positions=[ref(0, END), ref(1, END)],
        )
        assert set(published.minimal_plans) == {
            (ref(0, END),),
            (ref(1, END),),
        }

    def test_format_shift_board_one_call_default_choice(self, two_rows):
        text = format_shift_board(
            two_rows,
            WORKDAY,
            ZONE,
            allowed_positions=[(0, "end"), (1, "end")],
            handover_numbers=["HB-01"],
        )
        assert text == ("01:10" + EN_DASH + "01:20-04:00\n@HB-01\n01:20" + EN_DASH + "01:30")

    def test_reconcile_from_published_wording(self, two_rows):
        result = reconcile_shift_board(
            two_rows,
            WORKDAY,
            ZONE,
            allowed_positions=[ref(0, END), ref(1, END)],
            handover_numbers=["HB-01"],
        )
        assert result.matches_original
        assert result.rechecked.status == "unique"
        # Re-parsing the exact published wording yields the original UTC page.
        reparsed = verify_board_text(
            result.published.text,
            workday=WORKDAY,
            timezone=ZONE,
            signed_minutes=[10, 10],
        )
        assert reparsed.status == "unique"
        assert reparsed.interpretations[0] == result.published.board.ground_truth_assignment()


class TestThreeRowPage:
    def test_two_identical_local_endpoints_stay_two_points(self, three_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=three_rows,
            handover_numbers=["HB-01", "HB-02"],
        )
        published = board.publish()
        assert published.status == "unique"
        assert published.offset_positions == ()
        assert published.lines[2] == "01:30" + EN_DASH + "01:30"
        assert published.lines == (
            "01:10" + EN_DASH + "01:20",
            "01:20" + EN_DASH + "01:30",
            "01:30" + EN_DASH + "01:30",
        )

    def test_unique_utc_assignment_crosses_fallback_round(self, three_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=three_rows,
            handover_numbers=["HB-01", "HB-02"],
        )
        published = board.publish()
        assignment = published.interpretations[0]
        assert assignment[ref(0, START)] == utc(5, 10)
        assert assignment[ref(0, END)] == assignment[ref(1, START)] == utc(5, 20)
        assert assignment[ref(1, END)] == assignment[ref(2, START)] == utc(5, 30)
        assert assignment[ref(2, END)] == utc(6, 30)
        assert published.cross_check().matches_original

    def test_verify_plain_three_row_text_without_offsets(self, three_rows):
        text = (
            "01:10" + EN_DASH + "01:20\n"
            "@HB-01\n"
            "01:20" + EN_DASH + "01:30\n"
            "@HB-02\n"
            "01:30" + EN_DASH + "01:30"
        )
        report = verify_shift_board(
            text,
            workday=WORKDAY,
            timezone=ZONE,
            signed_minutes=[10, 10, None],
        )
        assert report.status == "unique"
        assert report.unresolved == ()
        assert report.invalid == ()
        assignment = report.unique_assignment
        assert assignment[ref(2, START)] == utc(5, 30)
        assert assignment[ref(2, END)] == utc(6, 30)
        assert report.handover_instants() == {
            "HB-01": (utc(5, 20),),
            "HB-02": (utc(5, 30),),
        }

    def test_ordinary_interval_format_still_collapses_equal_readings(self):
        # The unchanged Babel behavior that the board output must not reuse.
        collapsed = format_interval(
            dt.datetime(2024, 11, 3, 1, 30),
            dt.datetime(2024, 11, 3, 1, 30),
            "Hm",
            locale="en_GB",
        )
        assert collapsed == "01:30"


class TestAmbiguousFallback:
    def test_no_approved_set_reports_two_correspondences_and_positions(self, two_rows):
        # No offsets are approved at all: the page keeps both rounds alive.
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handovers=[Handover("HB-01", [ref(0, END), ref(1, START)])],
        )
        published = board.publish(allowed_positions=[])
        assert published.status == "ambiguous"
        assert len(published.interpretations) == 2
        assert published.unresolved == tuple(sorted(board.slots))
        reconciliation = published.cross_check()
        assert not reconciliation.matches_original
        assert any("ambiguous" in message for message in reconciliation.mismatches)

    def test_unverifiable_offset_is_reported_not_guessed(self):
        text = "01:10" + EN_DASH + "01:20-03:00\n@HB-01\n01:20" + EN_DASH + "01:30"
        report = verify_board_text(
            text,
            workday=WORKDAY,
            timezone=ZONE,
            signed_minutes=[None, None],
        )
        assert report.invalid == (ref(0, END),)
        assert report.status == "inconsistent"

    def test_parser_round_trip_with_rfc_offset(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
            offset_format="rfc",
        )
        published = board.publish(allowed_positions=[ref(0, END)])
        assert "01:20-0400" in published.lines[0]
        row_wordings, seams = parse_board_text(published.text)
        assert seams == ((0, "HB-01"),)
        assert row_wordings[0][1] == "01:20-0400"
        report = published.verification()
        assert report.status == "unique"
        assert report.interpretations[0] == board.ground_truth_assignment()


class TestApiSurface:
    def test_snake_case_module_is_same_implementation(self):
        assert SnakeShiftBoard is ShiftBoard
        assert shiftboard.ShiftBoard is SnakeShiftBoard

    def test_dates_module_lazy_alias(self):
        from babel import dates

        assert dates.format_shift_board is format_shift_board
        assert dates.ShiftBoard is ShiftBoard

    def test_babel_top_level_exports(self):
        import babel

        assert babel.format_shift_board is format_shift_board
        assert babel.ShiftBoard is ShiftBoard
        assert babel.verify_shift_board is verify_shift_board

    def test_explicit_handover_groups(self, three_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=three_rows,
            handovers=[
                Handover("HB-01", [ref(0, END), ref(1, START)]),
                Handover("HB-02", [ref(1, END), ref(2, START)]),
            ],
        )
        published = publish_shift_board(
            three_rows,
            WORKDAY,
            ZONE,
            handovers=[
                Handover("HB-01", [ref(0, END), ref(1, START)]),
                Handover("HB-02", [ref(1, END), ref(2, START)]),
            ],
        )
        assert published.status == "unique"
        assert board.seam_numbers() == {0: "HB-01", 1: "HB-02"}

    def test_invalid_allowed_position_rejected(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handover_numbers=["HB-01"],
        )
        with pytest.raises(ValueError):
            board.publish(allowed_positions=[ref(9, START)])

    def test_handover_number_count_must_match_junctions(self, two_rows):
        with pytest.raises(ValueError):
            ShiftBoard(
                workday=WORKDAY,
                timezone=ZONE,
                rows=two_rows,
                handover_numbers=["ONLY-ONE", "TOO-MANY"],
            )

    def test_english_locale_uses_colon_time_format(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows[:1],
            locale="en_GB",
        )
        published = board.publish()
        assert published.lines == ("01:10" + EN_DASH + "01:20",)

    def test_no_current_clock_dependency_in_publish(self, three_rows):
        with freeze_time("2030-01-01 00:00:00"):
            published = ShiftBoard(
                workday=WORKDAY,
                timezone=ZONE,
                rows=three_rows,
                handover_numbers=["HB-01", "HB-02"],
            ).publish()
            assert published.status == "unique"
            assert published.lines[2] == "01:30" + EN_DASH + "01:30"

    def test_dict_rows_with_shared_handover_field(self):
        rows = [
            {"start": utc(5, 10), "end": utc(5, 20), "duration": 10, "handover": "HB-01"},
            {"start": utc(5, 20), "end": utc(5, 30), "duration": 10, "handover": "HB-01"},
        ]
        board = ShiftBoard(workday=WORKDAY, timezone=ZONE, rows=rows)
        assert board.handovers == (Handover("HB-01", [ref(0, END), ref(1, START)]),)
        published = board.publish(allowed_positions=[(0, "end"), (1, "end")])
        assert published.status == "unique"
        assert published.cross_check().matches_original

    def test_explicit_handover_seam_integer_shorthand(self, two_rows):
        board = ShiftBoard(
            workday=WORKDAY,
            timezone=ZONE,
            rows=two_rows,
            handovers=[("HB-01", 0)],
        )
        assert board.seam_numbers() == {0: "HB-01"}
        published = board.publish()
        assert published.status == "ambiguous"
        assert len(published.interpretations) == 2

    def test_signed_zero_row_may_read_as_single_point(self):
        # A row whose site-signed duration is zero may collapse to one point;
        # at the repeated 01:30 hour both rounds remain valid until an offset
        # at either endpoint pins the true (early) instant.
        row = ShiftRow(utc(5, 30), utc(5, 30), signed_minutes=0)
        board = ShiftBoard(workday=WORKDAY, timezone=ZONE, rows=[row])
        plain = board.publish()
        assert plain.status == "ambiguous"
        assert len(plain.interpretations) == 2
        for assignment in plain.interpretations:
            assert assignment[ref(0, START)] == assignment[ref(0, END)]
        assert {
            assignment[ref(0, START)] for assignment in plain.interpretations
        } == {utc(5, 30), utc(6, 30)}

        marked = board.publish(allowed_positions=[ref(0, START)])
        assert marked.status == "unique"
        assert marked.offset_positions == (ref(0, START),)
        assert marked.interpretations[0][ref(0, START)] == utc(5, 30)
        assert marked.cross_check().matches_original

    @pytest.mark.parametrize(
        ("offset", "iso", "rfc"),
        [
            (dt.timedelta(hours=-4), "-04:00", "-0400"),
            (dt.timedelta(hours=5, minutes=30), "+05:30", "+0530"),
            (dt.timedelta(0), "+00:00", "+0000"),
        ],
    )
    def test_numeric_offset_formatting(self, offset, iso, rfc):
        assert format_numeric_offset(offset) == iso
        assert format_numeric_offset(offset, style="rfc") == rfc
        hour, minute, parsed = parse_endpoint_reading(f"01:20{iso}")
        assert (hour, minute) == (1, 20)
        assert parsed == offset
