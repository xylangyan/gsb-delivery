# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the offline ``RANGE<DATE>`` coverage handoff."""

import datetime
import json
import pathlib

import pytest

from google.cloud.bigquery.range_handoff import (
    DateRange,
    HandoffRecord,
    build_range_handoff,
    compare_range_handoffs,
    coverage_segments,
    decode_handoff_rows,
)

DATA_DIR = pathlib.Path(__file__).parent.parent / "data"
JAN = 2026


def _day(value):
    return datetime.date(JAN, 1, value)


def _record(
    item,
    start,
    end,
    suspensions=(),
    *,
    revision=1,
    published=3,
    warehouse="NORTH",
    voided=False,
    range_missing=False,
):
    effective = None if range_missing else DateRange(start, end)
    return HandoffRecord(
        warehouse=warehouse,
        item_id=item,
        revision=revision,
        effective_range=effective,
        suspensions=tuple(DateRange(*suspension) for suspension in suspensions),
        published_at=_day(published),
        voided=voided,
    )


def _load_sample():
    payload = json.loads((DATA_DIR / "range_handoff_sample.json").read_text())
    return decode_handoff_rows(payload["rows"], payload["schema"])


def _segments(handoff):
    return [
        (segment.range, tuple(supporter.item_id for supporter in segment.supporters))
        for segment in handoff.segments
    ]


def _build(records, start=2, end=10):
    (handoff,) = build_range_handoff(records, DateRange(_day(start), _day(end)))
    return handoff


def test_saved_rest_rows_decode_like_normal_row_iteration():
    records = _load_sample()
    assert [record.item_id for record in records] == ["A", "A", "B", "C"]
    # The first row carries the same suspension twice (a duplicated REPEATED
    # cell). It is one approved suspension, so the handoff keeps one source.
    assert records[0].suspensions == (DateRange(_day(4), _day(7)),)
    assert records[1].effective_range == DateRange(None, _day(8))
    assert records[2].suspensions == ()
    assert records[3].effective_range is None


def test_sample_handoff_matches_expected_coverage():
    handoff = _build(_load_sample())
    assert _segments(handoff) == [
        (DateRange(_day(2), _day(4)), ("A",)),
        (DateRange(_day(6), _day(7)), ("B",)),
        (DateRange(_day(7), _day(8)), ("A", "B")),
        (DateRange(_day(8), _day(9)), ("B",)),
    ]
    assert [(record.item_id, record.revision) for record in handoff.pending] == [
        ("C", 1)
    ]


def test_junction_supporters_per_half_open_day_ranges():
    handoff = _build(_load_sample())
    by_range = {segment.range: segment for segment in handoff.segments}
    assert [
        support.item_id for support in by_range[DateRange(_day(6), _day(7))].supporters
    ] == ["B"]
    assert [
        support.item_id for support in by_range[DateRange(_day(7), _day(8))].supporters
    ] == ["A", "B"]


def test_segment_provenance_cites_original_ranges_and_suspension_source():
    handoff = _build(_load_sample())
    payload = handoff.to_dict()["covered"][0]
    assert payload["range"] == "[2026-01-02, 2026-01-04)"
    supporter = payload["supporters"][0]
    assert supporter["item_id"] == "A"
    assert supporter["revision"] == 1
    assert supporter["effective_range"] == "[UNBOUNDED, 2026-01-08)"
    assert supporter["contributing_ranges"] == ["[2026-01-02, 2026-01-04)"]
    assert supporter["suspensions"] == [
        {
            "range": "[2026-01-04, 2026-01-07)",
            "source_item_id": "A",
            "source_revision": 1,
            "published_at": "2026-01-03",
        }
    ]
    assert any(
        endpoint["kind"] == "suspension_start" for endpoint in supporter["endpoints"]
    )


def test_sql_null_range_is_pending_not_arbitrary_period():
    records = [
        _record("A", None, _day(8), [(_day(4), _day(7))]),
        HandoffRecord(
            warehouse="NORTH",
            item_id="C",
            revision=1,
            effective_range=None,
            suspensions=(),
            published_at=_day(3),
        ),
    ]
    handoff = _build(records)
    assert [(record.item_id, record.effective_range) for record in handoff.pending] == [
        ("C", None)
    ]
    assert [segment.range for segment in handoff.segments] == [
        DateRange(_day(2), _day(4)),
        DateRange(_day(7), _day(8)),
    ]


def test_duplicate_resend_counts_once():
    base = _record("A", None, _day(8), [(_day(4), _day(7))])
    handoff = _build([base, base, _record("B", _day(6), _day(9))])
    assert {record.item_id for record in handoff.pending} == {"C"} - {"C"}
    assert handoff.conflicts == []
    assert _segments(handoff)[0] == (DateRange(_day(2), _day(4)), ("A",))


def test_reapproval_revokes_suspension_on_new_query():
    history = [
        _record("A", None, _day(8), [(_day(4), _day(7))], published=3),
        _record("A", None, _day(8), [], revision=2, published=4),
        _record("B", _day(6), _day(9), published=3),
    ]
    handoff = _build(history)
    assert _segments(handoff) == [
        (DateRange(_day(2), _day(6)), ("A",)),
        (DateRange(_day(6), _day(8)), ("A", "B")),
        (DateRange(_day(8), _day(9)), ("B",)),
    ]


def test_comparison_locates_source_change_even_when_coverage_is_equal():
    history = [
        _record("A", None, _day(8), [(_day(4), _day(7))], published=3),
        _record("B", _day(6), _day(9), published=3),
        _record("A", None, _day(8), [], revision=2, published=4),
    ]
    comparison = compare_range_handoffs(
        history,
        DateRange(_day(2), _day(10)),
        released_through=_day(3),
        current_as_of=_day(4),
    )
    warehouse = comparison["warehouses"][0]
    assert warehouse["old_covered"] == [
        "[2026-01-02, 2026-01-04)",
        "[2026-01-06, 2026-01-09)",
    ]
    assert warehouse["current_covered"] == ["[2026-01-02, 2026-01-09)"]


def test_shortened_revision_does_not_leave_old_interval():
    history = [
        _record("A", None, _day(8), [], published=3),
        _record("B", _day(6), _day(9), published=3),
        _record("B", _day(6), _day(7), revision=2, published=4),
    ]
    comparison = compare_range_handoffs(
        history,
        DateRange(_day(2), _day(10)),
        released_through=_day(3),
        current_as_of=_day(4),
    )
    warehouse = comparison["warehouses"][0]
    assert warehouse["current_covered"] == ["[2026-01-02, 2026-01-08)"]
    assert warehouse["segments"][-1]["range"] == "[2026-01-08, 2026-01-09)"
    assert warehouse["segments"][-1]["current_supporters"] == []


def test_voided_highest_revision_retires_instead_of_older_fallback():
    records = [
        _record("A", None, _day(8), published=3),
        _record("A", None, _day(8), revision=2, published=4, voided=True),
    ]
    handoff = _build(records)
    assert handoff.segments == []
    assert [(record.item_id, record.revision) for record in handoff.retired] == [
        ("A", 2)
    ]


def test_window_clips_unbounded_endpoints():
    handoff = _build(
        [_record("A", None, _day(5)), _record("B", _day(4), None)], start=2, end=6
    )
    assert [segment.range for segment in handoff.segments] == [
        DateRange(_day(2), _day(4)),
        DateRange(_day(4), _day(5)),
        DateRange(_day(5), _day(6)),
    ]
    assert handoff.coverage == [DateRange(_day(2), _day(6))]


def test_empty_suspension_array_is_definite_no_suspension():
    handoff = _build([_record("A", _day(2), _day(5), [])])
    assert [segment.range for segment in handoff.segments] == [
        DateRange(_day(2), _day(5))
    ]


def test_long_batch_uses_boundaries_not_days():
    span = 4000
    start = datetime.date(2026, 1, 1)
    records = [
        HandoffRecord(
            warehouse="NORTH",
            item_id=f"item-{index}",
            revision=1,
            effective_range=DateRange(
                start, start + datetime.timedelta(days=index + 2)
            ),
            suspensions=(),
            published_at=_day(3),
        )
        for index in range(8)
    ]
    window = DateRange(start, start + datetime.timedelta(days=span))
    (handoff,) = build_range_handoff(records, window)
    # Payloads are proportional to interval boundaries, not to ``span`` days.
    assert len(handoff.segments) <= 2 * len(records)
    assert not any(
        segment.range == DateRange(start, start + datetime.timedelta(days=1))
        for segment in handoff.segments
    )


def test_reversed_effective_range_is_no_coverage():
    handoff = _build([_record("A", _day(5), _day(3))])
    assert handoff.segments == []
    assert [record.item_id for record in handoff.excluded] == ["A"]


def test_warehouse_grouping_is_one_handoff_per_zone():
    records = [
        _record("A", _day(2), _day(8), warehouse="NORTH"),
        _record("Z", _day(2), _day(8), warehouse="SOUTH"),
    ]
    handoffs = build_range_handoff(records, DateRange(_day(2), _day(10)))
    assert [handoff.warehouse for handoff in handoffs] == ["NORTH", "SOUTH"]


def test_invalid_window_rejected():
    with pytest.raises(ValueError):
        build_range_handoff([], DateRange(None, _day(10)))


def test_compare_reports_source_added_even_if_union_equal():
    history = [
        _record("A", None, _day(6), published=3),
        _record("B", _day(6), _day(10), published=3),
        _record("D", None, _day(10), published=4),
    ]
    comparison = compare_range_handoffs(
        history,
        DateRange(_day(2), _day(10)),
        released_through=_day(3),
        current_as_of=_day(4),
    )
    warehouse = comparison["warehouses"][0]
    assert warehouse["coverage_changed"] is False
    assert warehouse["old_covered"] == ["[2026-01-02, 2026-01-10)"]
    assert warehouse["current_covered"] == ["[2026-01-02, 2026-01-10)"]
    assert [segment["range"] for segment in warehouse["segments"]] == [
        "[2026-01-02, 2026-01-06)",
        "[2026-01-06, 2026-01-10)",
    ]
    assert all(
        segment["source_changed"] and not segment["coverage_changed"]
        for segment in warehouse["segments"]
    )
    assert [
        supporter["item_id"]
        for supporter in warehouse["segments"][-1]["current_supporters"]
    ] == ["B", "D"]


def test_multiple_suspensions_are_per_record_only():
    records = [
        _record("A", _day(2), _day(10), [(_day(3), _day(4)), (_day(7), _day(8))]),
        _record("B", _day(2), _day(10)),
    ]
    handoff = _build(records)
    assert _segments(handoff) == [
        (DateRange(_day(2), _day(3)), ("A", "B")),
        (DateRange(_day(3), _day(4)), ("B",)),
        (DateRange(_day(4), _day(7)), ("A", "B")),
        (DateRange(_day(7), _day(8)), ("B",)),
        (DateRange(_day(8), _day(10)), ("A", "B")),
    ]
    assert handoff.coverage == [DateRange(_day(2), _day(10))]


def test_coverage_segments_empty_input():
    assert coverage_segments([], DateRange(_day(2), _day(10))) == []
