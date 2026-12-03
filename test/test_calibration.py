'''
Tests for multi-station calibration migrations between HdrHistogram stations.

Stations may use different significant figures or counter word sizes, several
source values may collapse into one target bucket, and both legs of one
traceable order are validated against their own station's current counts
before anything is committed. Concurrent migrations into the same target are
serialized, and every accepted order survives a real encode/decode check on
each station.
'''
import threading

import pytest

from hdrh.histogram import HdrHistogram
from hdrh.calibration import MigrationRejectedException
from hdrh.calibration import submit_migration


def non_empty_counts(histogram):
    return [(index, histogram.get_count_at_index(index))
            for index in range(histogram.counts_len)
            if histogram.get_count_at_index(index)]


def assert_round_trip(histogram):
    decoded = HdrHistogram.decode(histogram.encode())
    assert decoded.get_total_count() == histogram.get_total_count()
    assert decoded.get_max_value() == histogram.get_max_value()
    assert non_empty_counts(decoded) == non_empty_counts(histogram)


@pytest.mark.calibration
def test_migration_buckets_each_leg_with_its_own_station_config():
    source = HdrHistogram(1, 1024, 2, word_size=2)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 7)
    source.record_value(101, 5)
    # the two source values are distinct at 2 significant figures but collapse
    # into one bucket at 1 significant figure
    assert not source.values_are_equivalent(100, 101)
    assert target.values_are_equivalent(100, 101)

    result = submit_migration(
        source, target,
        [(100, 100, 7), (101, 101, 5)], ticket='MIG-COLLAPSE')

    assert source.get_count_at_value(100) == 0
    assert source.get_count_at_value(101) == 0
    assert source.get_total_count() == 0
    assert target.get_count_at_value(100) == 12
    assert target.get_total_count() == 12
    target_bucket = result.target_result.bucket_results[0]
    assert target_bucket.lowest_value == 100
    assert target_bucket.net_delta == 12
    assert source.has_work_order('MIG-COLLAPSE')
    assert target.has_work_order('MIG-COLLAPSE')
    assert_round_trip(source)
    assert_round_trip(target)


@pytest.mark.calibration
def test_target_overflow_rejects_the_whole_order_without_exiting_source():
    source = HdrHistogram(1, 1024, 1, word_size=4)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 100000)
    target.record_value(100, 65530)
    source_snapshot = source.encode()
    target_snapshot = target.encode()

    with pytest.raises(MigrationRejectedException) as exc_info:
        submit_migration(source, target,
                         [(100, 100, 10)], ticket='MIG-OVERFLOW')

    rejection = exc_info.value
    assert rejection.source_result.violations == []
    assert rejection.target_result.violations[0].final_count == 65540
    assert 'overflow' in rejection.target_result.violations[0].reason
    # a source-legal order must not perform the exit only
    assert source.encode() == source_snapshot
    assert target.encode() == target_snapshot
    assert source.get_count_at_value(100) == 100000
    assert target.get_count_at_value(100) == 65530
    assert not source.has_work_order('MIG-OVERFLOW')
    assert not target.has_work_order('MIG-OVERFLOW')


@pytest.mark.calibration
def test_source_over_exit_rejects_and_leaves_target_untouched():
    source = HdrHistogram(1, 1024, 1, word_size=2)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 3)

    with pytest.raises(MigrationRejectedException) as exc_info:
        submit_migration(source, target,
                         [(100, 100, 4)], ticket='MIG-OVEREXIT')

    assert exc_info.value.source_result.violations[0].final_count == -1
    assert source.get_count_at_value(100) == 3
    assert target.get_total_count() == 0
    assert not target.has_work_order('MIG-OVEREXIT')


@pytest.mark.calibration
def test_migration_ticket_is_idempotent_on_both_stations():
    source = HdrHistogram(1, 1024, 2, word_size=2)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 20)
    first = submit_migration(source, target,
                             [(100, 100, 8)], ticket='MIG-IDEM')

    replayed = submit_migration(source, target,
                                [(100, 100, 999)], ticket='MIG-IDEM')
    assert replayed == first
    assert source.get_total_count() == 12
    assert target.get_total_count() == 8
    assert source.get_work_order_result('MIG-IDEM') == first.source_result
    assert target.get_work_order_result('MIG-IDEM') == first.target_result


@pytest.mark.calibration
def test_different_word_sizes_enforce_each_station_counter_limit():
    source = HdrHistogram(1, 1024, 1, word_size=4)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 100000)
    target.record_value(100, 65000)

    with pytest.raises(MigrationRejectedException):
        submit_migration(source, target,
                         [(100, 100, 1000)], ticket='MIG-WS-BAD')

    result = submit_migration(source, target,
                              [(100, 100, 500)], ticket='MIG-WS-OK')
    assert source.get_count_at_value(100) == 99500
    assert target.get_count_at_value(100) == 65500
    assert result.target_result.violations == []
    assert_round_trip(source)
    assert_round_trip(target)


@pytest.mark.calibration
def test_concurrent_migrations_validate_against_live_target_counts():
    target = HdrHistogram(1, 1024, 1, word_size=2)
    target.record_value(100, 65535 - 25)
    thread_count = 5
    per_order_count = 10
    barrier = threading.Barrier(thread_count)
    outcomes = []
    outcomes_lock = threading.Lock()

    def worker(worker_id):
        source = HdrHistogram(1, 1024, 1, word_size=2)
        source.record_value(100, per_order_count)
        barrier.wait()
        try:
            submit_migration(source, target,
                             [(100, 100, per_order_count)],
                             ticket='MIG-CONC-%d' % worker_id)
            with outcomes_lock:
                outcomes.append(True)
        except MigrationRejectedException:
            with outcomes_lock:
                outcomes.append(False)

    threads = [threading.Thread(target=worker, args=(index,))
               for index in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    accepted = sum(outcomes)
    # only floor(25 / 10) = 2 orders fit; the other 3 must be rejected rather
    # than validated against the pre-submission target count
    assert accepted == 2
    assert outcomes.count(False) == 3
    assert target.get_count_at_value(100) == 65535 - 25 + accepted * per_order_count
    assert target.get_count_at_value(100) <= 65535
    assert target.get_total_count() == target.get_count_at_value(100)
    assert_round_trip(target)


@pytest.mark.calibration
def test_second_order_uses_counts_after_first_commit():
    target = HdrHistogram(1, 1024, 1, word_size=2)
    target.record_value(100, 65530)

    source_one = HdrHistogram(1, 1024, 1, word_size=2)
    source_one.record_value(100, 5)
    submit_migration(source_one, target,
                     [(100, 100, 5)], ticket='MIG-SEQ-1')
    assert target.get_count_at_value(100) == 65535

    source_two = HdrHistogram(1, 1024, 1, word_size=2)
    source_two.record_value(100, 1)
    with pytest.raises(MigrationRejectedException):
        submit_migration(source_two, target,
                         [(100, 100, 1)], ticket='MIG-SEQ-2')
    assert target.get_count_at_value(100) == 65535
    assert source_two.get_count_at_value(100) == 1


@pytest.mark.calibration
def test_mapping_order_independent_nets_per_station():
    mappings = [(100, 100, 4), (101, 101, 3), (102, 100, 2)]

    def run(order):
        source = HdrHistogram(1, 1024, 2, word_size=2)
        target = HdrHistogram(1, 1024, 1, word_size=2)
        source.record_value(100, 10)
        source.record_value(101, 10)
        source.record_value(102, 10)
        submit_migration(source, target, order, ticket='MIG-PERM')
        return non_empty_counts(source), non_empty_counts(target)

    reference_source, reference_target = run(list(mappings))
    for head in range(1, len(mappings)):
        permuted = mappings[head:] + mappings[:head]
        source_counts, target_counts = run(list(permuted))
        assert source_counts == reference_source
        assert target_counts == reference_target


@pytest.mark.calibration
def test_invalid_mapping_arguments():
    source = HdrHistogram(1, 1024, 1, word_size=2)
    target = HdrHistogram(1, 1024, 1, word_size=2)
    source.record_value(100, 5)
    with pytest.raises(ValueError):
        submit_migration(source, target, [(100, 100, 0)])
    with pytest.raises(ValueError):
        submit_migration(source, target, [(100, 100, -1)])
    with pytest.raises(ValueError):
        submit_migration(source, target, [(100, 100)])
