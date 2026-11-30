from pytest import raises

from glom import glom, T, BadSpec
from glom.grouping import (Group, SegStats, SegStatsResult,
                           merge_seg_shards, finalize_seg_shards,
                           MISSING_READING)


THRESHOLD = 30
INTERVAL = 10
SPEC = Group({T['station']: SegStats(THRESHOLD, INTERVAL)})


def _row(station, ts, temp):
    return {'station': station, 'ts': ts, 'temp': temp}


def _run_shards(shard_rows):
    return [glom(rows, SPEC) for rows in shard_rows]


def _merge_left(shard_maps):
    acc = {}
    for shard in shard_maps:
        acc = merge_seg_shards(acc, shard)
    return finalize_seg_shards(acc)


def _merge_right(shard_maps):
    acc = shard_maps[-1]
    for shard in reversed(shard_maps[:-1]):
        acc = merge_seg_shards(shard, acc)
    return finalize_seg_shards(acc)


def _summary(result):
    return (result.segment_count, result.longest_length,
            result.longest_start, result.segment_max_average)


def test_worked_example_single_pass():
    # the prompt's station-A rows, read all at once
    rows = [_row('A', 0, 35), _row('A', 1, 31),
            _row('A', 2, MISSING_READING),
            _row('A', 3, 40), _row('A', 4, 37)]
    result = glom(rows, SPEC)['A'].finalize()

    assert _summary(result) == (2, 2, 0, 37.5)
    assert result.longest_start == 0  # the 35/31 segment starts earliest


def test_worked_example_three_shards():
    shard_one = [_row('A', 0, 35)]
    shard_two = [_row('A', 1, 31), _row('A', 2, MISSING_READING)]
    shard_three = [_row('A', 3, 40), _row('A', 4, 37)]
    shards = _run_shards([shard_one, shard_two, shard_three])

    reference = glom(shard_one + shard_two + shard_three,
                     SPEC)['A'].finalize()

    assert _merge_left(shards)['A'] == reference
    assert _merge_right(shards)['A'] == reference
    assert _summary(reference) == (2, 2, 0, 37.5)


def test_other_station_rows_do_not_break_segment():
    # B's rows interleave A's run; A's segment stays intact
    rows = [_row('A', 0, 35), _row('B', 1, 20),
            _row('B', 2, 21), _row('A', 3, 31),
            _row('A', 6, 33), _row('B', 7, 99)]
    result = glom(rows, SPEC)['A'].finalize()

    assert result.segment_count == 1
    assert result.longest_length == 3
    assert result.longest_start == 0
    assert result.segment_max_average == 35.0

    # same stream split so B lives entirely in the middle shard
    shards = _run_shards([
        [_row('A', 0, 35)],
        [_row('B', 1, 20), _row('B', 2, 21)],
        [_row('A', 3, 31), _row('A', 6, 33), _row('B', 7, 99)],
    ])
    merged = _merge_left(shards)
    assert merged['A'] == result
    assert merged['B'].segment_count == 1
    assert merged['B'].longest_length == 1


def test_normal_reading_breaks_segment():
    rows = [_row('A', 0, 35), _row('A', 1, 20),
            _row('A', 2, 40), _row('A', 3, 37)]
    result = glom(rows, SPEC)['A'].finalize()

    assert _summary(result) == (2, 2, 2, 37.5)


def test_missing_reading_breaks_segment():
    rows = [_row('A', 0, 35), _row('A', 1, MISSING_READING),
            _row('A', 2, 40), _row('A', 3, 37)]
    result = glom(rows, SPEC)['A'].finalize()

    assert _summary(result) == (2, 2, 2, 37.5)
    # a miss never starts a segment on its own
    only_missing = glom([_row('A', 0, MISSING_READING)], SPEC)['A'].finalize()
    assert only_missing.segment_count == 0
    assert only_missing.longest_length == 0
    assert only_missing.segment_max_average is None


def test_exceeded_interval_breaks_segment():
    rows = [_row('A', 0, 35), _row('A', 1, 31),
            _row('A', 12, 40), _row('A', 13, 37)]  # gap of 11 > 10
    result = glom(rows, SPEC)['A'].finalize()

    assert _summary(result) == (2, 2, 0, 37.5)

    # the same gap realized across a shard boundary
    shards = _run_shards([[_row('A', 0, 35), _row('A', 1, 31)],
                          [_row('A', 12, 40), _row('A', 13, 37)]])
    assert _merge_left(shards)['A'] == result
    assert _merge_right(shards)['A'] == result


def test_interval_boundary_is_inclusive():
    # delta exactly equal to the declared interval does not break
    rows = [_row('A', 0, 35), _row('A', 10, 31)]
    result = glom(rows, SPEC)['A'].finalize()
    assert result.segment_count == 1
    assert result.longest_length == 2


def test_half_segment_shard_and_missing_station():
    # a shard holding only the first half of one station's segment
    first_half = _run_shards([[_row('A', 0, 35), _row('A', 1, 34)]])[0]
    second_half = _run_shards([[_row('A', 2, 33)]])[0]
    merged = finalize_seg_shards(
        merge_seg_shards(first_half, second_half))

    assert merged['A'].segment_count == 1
    assert merged['A'].longest_length == 3
    assert merged['A'].segment_max_average == 35.0

    # station B never appears; empty shards must not invent a miss
    empty = glom([], SPEC)
    merged = merge_seg_shards(merge_seg_shards(empty, first_half), empty)
    assert 'B' not in merged
    assert finalize_seg_shards(merged)['A'].segment_count == 1


def test_open_segment_not_counted_until_finalize():
    result = glom([_row('A', 0, 35), _row('A', 1, 31)], SPEC)['A']
    assert result.segment_count == 0
    assert result.open_length == 2
    assert result.open_max == 35
    assert result.open_start == 0

    finalized = result.finalize()
    assert finalized.segment_count == 1
    assert finalized.open_length == 0
    assert _summary(finalized) == (1, 2, 0, 35.0)


def test_longest_tie_picks_earliest_start():
    rows = [_row('A', 0, 35), _row('A', 1, 31),   # length 2, start 0
            _row('A', 2, 20),                      # normal breaks
            _row('A', 3, 40), _row('A', 4, 37)]   # length 2, start 3
    result = glom(rows, SPEC)['A'].finalize()
    assert result.longest_length == 2
    assert result.longest_start == 0


def test_segment_max_average():
    rows = [_row('A', 0, 35), _row('A', 1, 33),   # max 35
            _row('A', 2, 20),
            _row('A', 3, 40)]                      # max 40
    result = glom(rows, SPEC)['A'].finalize()
    assert result.segment_max_average == 37.5


def test_shard_results_match_single_pass_directly():
    # "best to verify against the shard results themselves": raw
    # per-shard state is compared, not only finalized summaries
    rows = [_row('A', 0, 35), _row('B', 1, 32),
            _row('A', 2, MISSING_READING), _row('B', 3, 31),
            _row('A', 15, 40), _row('B', 4, 25),
            _row('A', 16, 37)]
    cuts = [2, 5]
    shard_rows = [rows[:cuts[0]], rows[cuts[0]:cuts[1]], rows[cuts[1]:]]
    shards = _run_shards(shard_rows)

    single_pass = glom(rows, SPEC)
    left = _merge_left(shards)
    right = _merge_right(shards)
    direct = finalize_seg_shards(single_pass)

    assert left == direct
    assert right == direct
    # per-station equality, including head/tail candidates
    for station in direct:
        assert left[station] == right[station] == direct[station]
        assert left[station].first == direct[station].first
        assert left[station].last == direct[station].last


def test_custom_specs_and_missing_marker():
    rows = [{'id': 'A', 'when': 0, 'reading': 35},
            {'id': 'A', 'when': 1, 'reading': None},
            {'id': 'A', 'when': 2, 'reading': 40}]
    spec = Group({T['id']: SegStats(
        T['limit'], INTERVAL, ts=T['when'], value=T['reading'],
        missing=None)})
    rows = [dict(row, limit=30) for row in rows]
    result = glom(rows, spec)['A'].finalize()
    assert result.segment_count == 2
    assert result.segment_max_average == 37.5


def test_threshold_equality_is_not_anomalous():
    # readings must exceed the threshold; equal is a normal reading
    rows = [_row('A', 0, THRESHOLD), _row('A', 1, THRESHOLD + 1)]
    result = glom(rows, SPEC)['A'].finalize()
    assert result.segment_count == 1
    assert result.longest_length == 1


def test_repr_and_bad_spec():
    seg = SegStats(30, 10)
    assert repr(seg) == 'SegStats(30, 10)'
    with raises(BadSpec):
        glom([_row('A', 0, 35)], seg)


def test_result_merge_is_associative_on_constructed_results():
    left = SegStatsResult(INTERVAL).add_row(0, 35, False, True)
    right = SegStatsResult(INTERVAL).add_row(5, 31, False, True)
    joined = SegStatsResult.merge(left, right)
    assert joined.open_length == 2
    assert joined.open_max == 35
    assert joined.first == (0, 35)
    assert joined.last == (5, 31)

    # adding via + is equivalent to ordered merge
    assert (left + right) == joined
