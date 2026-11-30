# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License").
# You may not use this file except in compliance with the License.
# A copy of the License is located at:
#
#    http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS
# OF ANY KIND, either express or implied. See the License for the
# specific language governing permissions and limitations under the
# License.

from datetime import datetime, timedelta, timezone

import pytest

import amazon.ion.simpleion as ion
from amazon.ion.archive import (
    ArchiveClassifier,
    InvestigationWindow,
    Observation,
    Receipt,
    Site,
    SiteCatalog,
    Verdict,
    classify_observation,
    classify_observations,
    classify_timestamp,
    dump_receipts,
    dumps_receipts,
    load_receipts,
    loads_observations,
    loads_receipts,
    receipt_from_struct,
    reclassify_receipt,
)
from amazon.ion.core import TimestampPrecision

UTC = timezone.utc
NY = 'America/New_York'
NY_SITE = Site('NY-01', NY, basis='site catalog 2026-11')


def _ts(text):
    return ion.loads(text)


def _window(start, end):
    return InvestigationWindow(_ts(start), _ts(end))


def _catalog():
    return SiteCatalog({'NY-01': NY_SITE, 'NY-02': NY}, basis='site catalog 2026-11')


class TestWindow:

    def test_start_inclusive(self):
        window = _window('2020-11-01T05:30:00Z', '2020-11-01T06:00:00Z')
        receipt = classify_timestamp(_ts('2020-11-01T05:30:00Z'), window)
        assert receipt.verdict is Verdict.DEFINITE

    def test_end_exclusive(self):
        window = _window('2020-11-01T05:00:00Z', '2020-11-01T05:30:00Z')
        receipt = classify_timestamp(_ts('2020-11-01T05:30:00Z'), window)
        assert receipt.verdict is Verdict.EXCLUDED

    def test_naive_boundaries_are_utc(self):
        window = InvestigationWindow(datetime(2020, 11, 1, 5), datetime(2020, 11, 1, 6))
        assert window.start == datetime(2020, 11, 1, 5, tzinfo=UTC)
        assert window.end == datetime(2020, 11, 1, 6, tzinfo=UTC)

    def test_empty_window_rejected(self):
        with pytest.raises(ValueError):
            InvestigationWindow(_ts('2020-11-01T05:00:00Z'), _ts('2020-11-01T05:00:00Z'))

    def test_tuple_window_accepted(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T05:30:00Z'),
            (_ts('2020-11-01T05:00:00Z'), _ts('2020-11-01T06:00:00Z')))
        assert receipt.verdict is Verdict.DEFINITE


class TestKnownOffset:

    def test_known_offset_is_exact_and_ignores_site(self):
        # 01:30-04:00 is 05:30Z, whichever site (or no site) is attached.
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-04:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        assert receipt.offset_known is True
        assert receipt.candidates == (datetime(2020, 11, 1, 5, 30, tzinfo=UTC),)
        assert receipt.offset == timedelta(hours=-4)

    def test_known_offset_without_site(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-05:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        assert receipt.verdict is Verdict.EXCLUDED
        assert receipt.offset_known is True

    def test_unknown_offset_without_site(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        assert receipt.verdict is Verdict.SITE_UNRESOLVED
        assert receipt.offset_known is False
        assert receipt.candidates == ()


class TestFallBack:

    def test_repeated_wall_time_retains_two_instants(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T04:00:00Z', '2020-11-01T08:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        assert receipt.candidates == (
            datetime(2020, 11, 1, 5, 30, tzinfo=UTC),
            datetime(2020, 11, 1, 6, 30, tzinfo=UTC),
        )
        assert receipt.candidate_offsets == (timedelta(hours=-4), timedelta(hours=-5))

    def test_window_containing_one_of_two_is_possible(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.POSSIBLE
        assert len(receipt.candidates) == 2

    def test_window_containing_neither_is_excluded(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T07:00:00Z', '2020-11-01T08:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.EXCLUDED

    def test_explicit_offset_on_second_record_uses_one_instant(self):
        observations = [
            Observation(_ts('2020-11-01T01:30:00-00:00'), 'NY-01', 'amb-1'),
            Observation(_ts('2020-11-01T01:30:00-05:00'), 'NY-01', 'explicit-1'),
        ]
        receipts = classify_observations(
            observations,
            _window('2020-11-01T05:00:00Z', '2020-11-01T07:00:00Z'),
            _catalog())
        assert receipts[0].verdict is Verdict.DEFINITE
        assert receipts[1].verdict is Verdict.DEFINITE
        assert receipts[1].candidates == (datetime(2020, 11, 1, 6, 30, tzinfo=UTC),)

    def test_explicit_offset_can_exclude_where_ambiguous_is_definite(self):
        observations = [
            Observation(_ts('2020-11-01T01:30:00-00:00'), 'NY-01', 'amb-1'),
            Observation(_ts('2020-11-01T01:30:00-05:00'), 'NY-01', 'explicit-1'),
        ]
        receipts = classify_observations(
            observations,
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            _catalog())
        assert receipts[0].verdict is Verdict.POSSIBLE
        assert receipts[1].verdict is Verdict.EXCLUDED


class TestSpringGap:

    def test_gap_is_distinct_from_missing_site(self):
        window = _window('2020-03-08T00:00:00Z', '2020-03-09T00:00:00Z')
        gap = classify_timestamp(_ts('2020-03-08T02:30:00-00:00'), window, 'NY-01', _catalog())
        no_site = classify_timestamp(_ts('2020-03-08T02:30:00-00:00'), window)
        assert gap.verdict is Verdict.GAP
        assert no_site.verdict is Verdict.SITE_UNRESOLVED
        assert gap.verdict is not no_site.verdict

    def test_gap_never_delivers_candidates(self):
        receipt = classify_timestamp(
            _ts('2020-03-08T02:30:00-00:00'),
            _window('2020-03-08T00:00:00Z', '2020-03-09T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.GAP
        assert receipt.candidates == ()
        assert receipt.ranges == ()
        assert receipt.verdict.has_utc_interpretation is False
        assert receipt.verdict.is_deliverable is False

    def test_explicit_offset_is_not_a_gap(self):
        receipt = classify_timestamp(
            _ts('2020-03-08T02:30:00Z'),
            _window('2020-03-08T00:00:00Z', '2020-03-09T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        assert receipt.candidates == (datetime(2020, 3, 8, 2, 30, tzinfo=UTC),)


class TestMinutePrecision:

    def test_minute_precision_is_a_one_minute_range(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30-00:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01', _catalog())
        assert receipt.precision is TimestampPrecision.MINUTE
        assert receipt.verdict is Verdict.POSSIBLE
        assert receipt.ranges[0].start == datetime(2020, 11, 1, 5, 30, tzinfo=UTC)
        assert receipt.ranges[0].end == datetime(2020, 11, 1, 5, 31, tzinfo=UTC)

    def test_known_offset_minute_precision(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30-05:00'),
            _window('2020-11-01T06:30:00Z', '2020-11-01T07:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        assert receipt.ranges[0].start == datetime(2020, 11, 1, 6, 30, tzinfo=UTC)
        assert receipt.ranges[0].end == datetime(2020, 11, 1, 6, 31, tzinfo=UTC)


class TestMonthPrecision:

    def test_month_covers_local_calendar_month(self):
        receipt = classify_timestamp(
            _ts('2020-03T'),
            _window('2020-03-01T00:00:00Z', '2020-04-01T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.POSSIBLE
        assert receipt.ranges == (
            type(receipt.ranges[0])(
                datetime(2020, 3, 1, 5, 0, tzinfo=UTC),
                datetime(2020, 4, 1, 4, 0, tzinfo=UTC)),
        )

    def test_month_fully_inside_window_is_definite(self):
        receipt = classify_timestamp(
            _ts('2020-11T'),
            _window('2020-10-15T00:00:00Z', '2020-12-15T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE

    def test_month_outside_window_is_excluded(self):
        receipt = classify_timestamp(
            _ts('2020-03T'),
            _window('2020-05-01T00:00:00Z', '2020-06-01T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.EXCLUDED

    def test_month_containing_fall_back_is_one_contiguous_range(self):
        receipt = classify_timestamp(
            _ts('2020-11T'),
            _window('2020-11-01T00:00:00Z', '2020-12-31T00:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        # The local month starts at 04:00Z (EDT) and ends at 05:00Z on Dec 1
        # (EST).  A fall-back crunch does not split the range.
        assert receipt.ranges == (
            type(receipt.ranges[0])(
                datetime(2020, 11, 1, 4, 0, tzinfo=UTC),
                datetime(2020, 12, 1, 5, 0, tzinfo=UTC)),
        )

    def test_month_boundary_uses_the_offset_in_force_locally(self):
        receipt = classify_timestamp(
            _ts('2020-03T'),
            _window('2020-03-01T00:00:00Z', '2020-04-01T00:00:00Z'),
            'NY-01', _catalog())
        # March begins in EST and ends in EDT, so the UTC range is not
        # expressible as a single fixed-offset pair of a whole number of days.
        assert receipt.ranges[0].start == datetime(2020, 3, 1, 5, 0, tzinfo=UTC)
        assert receipt.ranges[0].end == datetime(2020, 4, 1, 4, 0, tzinfo=UTC)

    def test_day_precision_distinguishes_dst_days(self):
        receipt = classify_timestamp(
            _ts('2020-03-08T'),
            _window('2020-03-08T00:00:00Z', '2020-03-09T00:00:00Z'),
            'NY-01', _catalog())
        # The local day runs 2020-03-08T05:00Z to 2020-03-09T04:00Z; the window
        # does not contain all of it.
        assert receipt.verdict is Verdict.POSSIBLE

    def test_month_with_known_offset_uses_offset(self):
        # -00:00 gives an unknown offset; an explicit offset range is fixed.
        receipt = classify_timestamp(
            _ts('2020-03-01T00:00:00-05:00'),
            _window('2020-03-01T04:00:00Z', '2020-03-01T06:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE


class TestReceipt:

    def test_receipt_retains_original_timestamp(self):
        timestamp = _ts('2020-11-01T01:30:00-00:00')
        receipt = classify_timestamp(
            timestamp,
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01', _catalog())
        assert receipt.timestamp is timestamp
        assert receipt.precision is TimestampPrecision.SECOND
        assert receipt.offset_known is False
        assert receipt.site_basis == 'site catalog 2026-11'
        assert receipt.timezone == NY

    def test_reclassify_with_new_window(self):
        timestamp = _ts('2020-11-01T01:30:00-00:00')
        receipt = classify_timestamp(
            timestamp,
            _window('2020-11-01T04:00:00Z', '2020-11-01T08:00:00Z'),
            'NY-01', _catalog())
        assert receipt.verdict is Verdict.DEFINITE
        narrower = receipt.reclassify(
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        assert narrower.verdict is Verdict.POSSIBLE
        restored = reclassify_receipt(narrower, _window('2020-11-01T04:00:00Z', '2020-11-01T08:00:00Z'))
        assert restored.verdict is Verdict.DEFINITE

    def test_text_round_trip(self):
        receipt = classify_timestamp(
            _ts('2020-03T'),
            _window('2020-03-01T00:00:00Z', '2020-04-01T00:00:00Z'),
            'NY-01', _catalog())
        text = dumps_receipts([receipt], binary=False)
        assert '2020-03T' in text
        [loaded] = loads_receipts(text)
        assert loaded.verdict is Verdict.POSSIBLE
        assert loaded.timestamp.precision is TimestampPrecision.MONTH
        assert loaded.timestamp.tzinfo is None
        assert loaded.ranges == receipt.ranges

    def test_binary_round_trip_preserves_precision_and_offset(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-04:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01', _catalog())
        binary = dumps_receipts([receipt])
        [loaded] = loads_receipts(binary)
        assert loaded.verdict is Verdict.DEFINITE
        assert loaded.timestamp.precision is TimestampPrecision.SECOND
        assert loaded.timestamp.utcoffset() == timedelta(hours=-4)

    def test_round_trip_can_use_a_completed_catalog(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'NY-01')
        assert receipt.verdict is Verdict.SITE_UNRESOLVED
        struct = receipt.to_struct()
        assert struct['site'] == 'NY-01'
        rebuilt = receipt_from_struct(struct)
        assert rebuilt.verdict is Verdict.SITE_UNRESOLVED
        resolved = receipt.reclassify(catalog=_catalog())
        assert resolved.verdict is Verdict.POSSIBLE
        [from_ion] = loads_receipts(dumps_receipts([receipt], binary=False),
                                    catalog=_catalog())
        assert from_ion.verdict is Verdict.POSSIBLE
        assert from_ion.site_id == 'NY-01'

    def test_dump_receipts_to_stream(self):
        import io
        receipt = classify_timestamp(
            _ts('2020-11-01T05:30:00Z'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        stream = io.BytesIO()
        dump_receipts([receipt], stream, binary=True)
        stream.seek(0)
        [loaded] = load_receipts(stream)
        assert loaded.verdict is Verdict.DEFINITE


class TestObservations:

    def test_loads_observations_with_site_symbol(self):
        data = ('$ion_1_0 '
                '{timestamp:2020-11-01T01:30:00-00:00,site:\'NY-01\',record_id:"r1"} '
                '{timestamp:2020-03T,site:\'NY-01\',record_id:"r2"}')
        observations = loads_observations(data)
        assert len(observations) == 2
        assert observations[0].record_id == 'r1'
        receipts = classify_observations(
            observations,
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            _catalog())
        assert [receipt.verdict for receipt in receipts] == [Verdict.POSSIBLE, Verdict.EXCLUDED]

    def test_loads_observations_with_inline_site_struct(self):
        data = ('$ion_1_0 '
                '{timestamp:2020-11-01T01:30:00-00:00,'
                ' site:{site_id:"S9",timezone:"America/New_York",basis:"field sheet"}}')
        [observation] = loads_observations(data)
        assert observation.site == Site('S9', NY, 'field sheet')
        receipt = classify_observation(
            observation,
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        assert receipt.verdict is Verdict.POSSIBLE
        assert receipt.site_basis == 'field sheet'

    def test_classifier_binds_catalog(self):
        classifier = ArchiveClassifier(_catalog())
        receipt = classifier.classify(
            Observation(_ts('2020-11-01T01:30:00-00:00'), 'NY-01'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'))
        assert receipt.verdict is Verdict.POSSIBLE

    def test_unknown_site_is_unresolved(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T01:30:00-00:00'),
            _window('2020-11-01T05:00:00Z', '2020-11-01T06:00:00Z'),
            'MISSING', _catalog())
        assert receipt.verdict is Verdict.SITE_UNRESOLVED
        assert 'not present' in receipt.detail


class TestFractionalSeconds:

    def test_fraction_does_not_lose_precision(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T00:00:00.0000005Z'),
            _window('2020-11-01T00:00:00Z', '2020-11-01T00:00:00.000001Z'))
        assert receipt.verdict is Verdict.DEFINITE

    def test_fraction_outside_window(self):
        receipt = classify_timestamp(
            _ts('2020-11-01T00:00:00.000002Z'),
            _window('2020-11-01T00:00:00Z', '2020-11-01T00:00:00.000001Z'))
        assert receipt.verdict is Verdict.EXCLUDED
