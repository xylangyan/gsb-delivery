'''
Tests for signed correction work orders on HdrHistogram.

Covers the delayed dashboard scenario: grouped positive/negative corrections
bucketed with the histogram's current configuration, validated on the final
per-bucket net count against the counter word size range, with idempotent
tickets, reject details that never mutate the histogram, and native
encode/decode round trips on the committed non-empty buckets.
'''
import itertools

import pytest

from hdrh.histogram import HdrHistogram
from hdrh.workorder import WorkOrderItem
from hdrh.workorder import WorkOrderRejectedException
from hdrh.workorder import get_work_order_result
from hdrh.workorder import submit_work_order

LOWEST = 1
HIGHEST = 1024
FIGURES = 1
WORD_SIZE = 2
COUNTER_LIMIT = 65535


def build_base_histogram():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 65534)
    histogram.record_value(104, 3)
    return histogram


def recorded_buckets(histogram):
    return [(item.value_iterated_to, item.count_added_in_this_iter_step)
            for item in histogram.get_recorded_iterator()]


def non_empty_counts(histogram):
    return [(index, histogram.get_count_at_index(index))
            for index in range(histogram.counts_len)
            if histogram.get_count_at_index(index)]


@pytest.mark.workorder
def test_grouped_order_nets_into_actual_buckets():
    histogram = build_base_histogram()
    assert histogram.values_are_equivalent(100, 101)
    assert histogram.values_are_equivalent(101, 103)
    assert not histogram.values_are_equivalent(103, 104)

    result = histogram.submit_work_order(
        [(101, 2), (103, -1), (104, -3)], ticket='WO-CANONICAL')

    assert result.accepted and result.applied
    assert histogram.get_count_at_value(100) == 65535
    assert histogram.get_count_at_value(104) == 0
    assert histogram.get_total_count() == 65535
    assert histogram.get_max_value() == 103
    assert histogram.get_min_value() == 100

    bucket_100 = result.bucket_results[0]
    assert (bucket_100.base_count, bucket_100.net_delta,
            bucket_100.final_count) == (65534, 1, 65535)
    assert bucket_100.lowest_value == 100
    assert bucket_100.highest_value == 103
    assert bucket_100.values == [101, 103]
    bucket_104 = result.bucket_results[1]
    assert (bucket_104.base_count, bucket_104.net_delta,
            bucket_104.final_count) == (3, -3, 0)


@pytest.mark.workorder
def test_native_encode_decode_matches_committed_non_empty_buckets():
    histogram = build_base_histogram()
    histogram.submit_work_order([(101, 2), (103, -1), (104, -3)],
                                ticket='WO-ENCODE')

    blob = histogram.encode()
    decoded = HdrHistogram.decode(blob)
    assert decoded.get_total_count() == 65535
    assert decoded.get_max_value() == 103
    assert decoded.get_count_at_value(100) == 65535
    assert decoded.get_count_at_value(104) == 0
    assert non_empty_counts(decoded) == non_empty_counts(histogram)
    assert recorded_buckets(decoded) == recorded_buckets(histogram)
    assert recorded_buckets(histogram) == [(103, 65535)]


@pytest.mark.workorder
def test_first_correction_alone_overflows_and_is_rejected():
    histogram = build_base_histogram()
    snapshot = histogram.encode()
    with pytest.raises(WorkOrderRejectedException) as exc_info:
        histogram.submit_work_order([(101, 2)])

    rejection = exc_info.value.result
    assert not rejection.applied
    violation = rejection.violations[0]
    assert violation.base_count == 65534
    assert violation.net_delta == 2
    assert violation.final_count == 65536
    assert violation.lowest_value == 100
    assert 'overflow' in violation.reason
    # histogram and its encoding are untouched: the wrap is never written
    assert histogram.get_count_at_value(100) == 65534
    assert histogram.get_total_count() == 65537
    assert histogram.encode() == snapshot


@pytest.mark.workorder
def test_over_withdrawal_rejected_even_if_total_stays_positive():
    histogram = build_base_histogram()
    snapshot = histogram.encode()
    with pytest.raises(WorkOrderRejectedException) as exc_info:
        submit_work_order(histogram, [(104, -4)])

    violation = exc_info.value.result.violations[0]
    assert violation.base_count == 3
    assert violation.final_count == -1
    assert 'negative' in violation.reason
    assert histogram.get_count_at_value(104) == 3
    assert histogram.get_total_count() == 65537
    assert histogram.encode() == snapshot


@pytest.mark.workorder
def test_delivery_order_does_not_change_net_bucket_result():
    items = [(101, 2), (103, -1), (104, -3)]
    reference = build_base_histogram()
    reference.submit_work_order(items, ticket='WO-REF')
    reference_counts = non_empty_counts(reference)

    for permutation in itertools.permutations(items):
        histogram = build_base_histogram()
        histogram.submit_work_order(list(permutation), ticket='WO-PERM')
        assert histogram.get_total_count() == 65535
        assert non_empty_counts(histogram) == reference_counts


@pytest.mark.workorder
def test_mid_order_overflow_offset_later_in_same_order_is_accepted():
    histogram = build_base_histogram()
    # replaying the first item alone would wrap to 0, but the second item
    # withdraws 2, so the bucket ends at its original 65534
    result = submit_work_order(histogram, [(101, 2), (103, -2)])
    assert result.accepted
    assert histogram.get_count_at_value(100) == 65534
    assert histogram.get_total_count() == 65537


@pytest.mark.workorder
def test_repeated_ticket_is_idempotent_and_traceable():
    histogram = build_base_histogram()
    items = [WorkOrderItem(0, 'SIGNED-X', 101, 1),
             WorkOrderItem(1, 'SIGNED-X', 103, -1),
             (104, -3, 'SIGNED-X')]
    result = histogram.submit_work_order(items, ticket='WO-IDEM')

    replayed = histogram.submit_work_order([(101, 99999)], ticket='WO-IDEM')
    assert replayed is result
    assert histogram.has_work_order('WO-IDEM')
    assert get_work_order_result(histogram, 'WO-IDEM') is result
    # +1 and -1 cancel in the 100-103 bucket, only the 104 bucket is emptied
    assert histogram.get_total_count() == 65534
    assert histogram.get_count_at_value(100) == 65534
    assert histogram.get_count_at_value(104) == 0

    bucket = next(bucket for bucket in result.bucket_results
                  if bucket.lowest_value == 100)
    assert bucket.tickets == ['SIGNED-X']
    assert [(item.value, item.delta, item.ticket) for item in bucket.items] == \
        [(101, 1, 'SIGNED-X'), (103, -1, 'SIGNED-X')]


@pytest.mark.workorder
def test_several_values_and_duplicate_tickets_share_one_bucket():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 10)
    result = histogram.submit_work_order(
        [{'value': 101, 'delta': 5, 'ticket': 'A'},
         {'value': 102, 'delta': 2, 'ticket': 'A'},
         (103, -3, 'B')],
        ticket='WO-MULTI')
    bucket = result.bucket_results[0]
    assert bucket.final_count == 14
    assert bucket.values == [101, 102, 103]
    assert bucket.tickets == ['A', 'B']
    assert histogram.get_count_at_value(100) == 14


@pytest.mark.workorder
def test_plain_entry_below_limit_round_trips_stats_and_encoding():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(50, 10)
    histogram.record_value(60, 4)
    result = histogram.submit_work_order([(52, 5), (60, -2), (60, 1)])

    assert result.accepted
    assert histogram.get_total_count() == 18
    # 50-51 and 52-53 are distinct buckets at 1 significant figure
    assert histogram.get_count_at_value(50) == 10
    assert histogram.get_count_at_value(52) == 5
    assert histogram.get_count_at_value(60) == 3

    decoded = HdrHistogram.decode(histogram.encode())
    assert decoded.get_total_count() == histogram.get_total_count()
    assert decoded.get_max_value() == histogram.get_max_value()
    assert decoded.get_min_value() == histogram.get_min_value()
    assert non_empty_counts(decoded) == non_empty_counts(histogram)
    assert recorded_buckets(decoded) == recorded_buckets(histogram)


@pytest.mark.workorder
def test_long_order_keeps_repeated_count_as_one_original_line():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 10)
    result = histogram.submit_work_order(
        [{'value': 100, 'delta': 5000, 'ticket': 'BULK'}])
    assert len(result.items) == 1
    assert result.items[0].delta == 5000
    assert histogram.get_count_at_value(100) == 5010
    assert histogram.get_total_count() == 5010


@pytest.mark.workorder
def test_withdrawing_everything_resets_extrema_and_encodes_empty():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 7)
    histogram.submit_work_order([(103, -7)])
    assert histogram.get_total_count() == 0
    assert histogram.get_max_value() == 0
    assert non_empty_counts(histogram) == []
    decoded = HdrHistogram.decode(histogram.encode())
    assert decoded.get_total_count() == 0
    assert non_empty_counts(decoded) == []


@pytest.mark.workorder
@pytest.mark.parametrize('word_size,limit', [(2, 65535), (4, 4294967295),
                                             (8, 18446744073709551615)])
def test_counter_limit_follows_word_size(word_size, limit):
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=word_size)
    histogram.record_value(100, limit - 1)
    accepted = histogram.submit_work_order([(101, 1)])
    assert accepted.bucket_results[0].final_count == limit

    histogram2 = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=word_size)
    histogram2.record_value(100, limit)
    with pytest.raises(WorkOrderRejectedException) as exc_info:
        submit_work_order(histogram2, [(101, 1)])
    assert exc_info.value.result.violations[0].final_count == limit + 1
    assert histogram2.get_count_at_value(100) == limit


@pytest.mark.workorder
def test_rejection_reports_every_violating_bucket_with_base_and_items():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 65535)
    histogram.record_value(200, 2)
    with pytest.raises(WorkOrderRejectedException) as exc_info:
        histogram.submit_work_order([(101, 1), (200, -3), (300, -1)])

    result = exc_info.value.result
    assert len(result.violations) == 3
    by_index = {v.counts_index: v for v in result.violations}
    assert by_index[histogram._counts_index_for(100)].reason.startswith(
        'counter overflow')
    assert by_index[histogram._counts_index_for(200)].final_count == -1
    missing_bucket = by_index[histogram._counts_index_for(300)]
    assert missing_bucket.base_count == 0 and missing_bucket.final_count == -1
    assert histogram.get_total_count() == 65537


@pytest.mark.workorder
def test_out_of_range_value_is_rejected_without_mutation():
    histogram = HdrHistogram(LOWEST, HIGHEST, FIGURES, word_size=WORD_SIZE)
    histogram.record_value(100, 5)
    with pytest.raises(WorkOrderRejectedException):
        histogram.submit_work_order([(999999, 1)])
    assert histogram.get_total_count() == 5


@pytest.mark.workorder
def test_invalid_items_raise_value_error():
    histogram = build_base_histogram()
    with pytest.raises(ValueError):
        histogram.submit_work_order([(100, 0)])
    with pytest.raises(ValueError):
        histogram.submit_work_order([('100', 1)])
    with pytest.raises(ValueError):
        histogram.submit_work_order([(100,)])
