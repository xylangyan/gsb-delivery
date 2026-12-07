"""Tests for the local calibration replay entry point."""

import asyncio

import pytest

from aiostream.replay import (
    ReplayConflict,
    ReplayCorrection,
    ReplayReceipt,
    ReplaySchedule,
    ReplaySourceError,
    ReplayTimeline,
    replay,
    resolve_cutovers,
    resolve_periods,
)


def values(rows):
    return [(row.second, row.round, row.value) for row in rows]


def test_cycle_arithmetic_and_order():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    rows = timeline.rows((4, 10))
    assert [(row.second, row.round, row.value) for row in rows] == [
        (4, 0, "B"),
        (5, 1, "A"),
        (8, 0, "C"),
        (9, 1, "B"),
        (10, 2, "A"),
    ]
    assert timeline.count((4, 10)) == 5
    assert timeline.count((10**9, 10**9 + 1)) == 1
    assert timeline.lookup(10**8, 0).second == 5 * 10**8


def test_same_second_ties_follow_original_occurrence():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (5, 2, "C")], 5)
    rows = timeline.rows((4, 10))
    assert rows[0].value == "B"
    assert [(row.second, row.round, row.value) for row in rows[1:3]] == [
        (5, 0, "C"),
        (5, 1, "A"),
    ]


def test_equal_values_remain_distinct_occurrences():
    timeline = ReplayTimeline([(0, 0, "same"), (4, 1, "same")], 5)
    row = timeline.lookup(0, 0)
    assert row is not None and row.value == "same"
    assert row.occurrence == 0
    same_second = timeline.at(5)
    assert {row.occurrence for row in same_second} == {0}
    different_round = timeline.at(9)
    assert {row.occurrence for row in different_round} == {1}
    assert timeline.lookup(0, 0).value == "same"
    assert timeline.lookup(0, 1).second == 4


def test_correction_last_ledger_entry_wins():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    timeline.add_correction(ReplayCorrection(2, 1, 3, 4))
    assert values(timeline.rows((9, 9))) == [(9, 1, "B"), (9, 1, "C")]
    # A historical receipt can still see the pre-correction calendar.
    assert values(timeline.rows((9, 9), version=0)) == [(9, 1, "B")]
    timeline.add_correction(ReplayCorrection(2, 1, 1, 3))
    assert values(timeline.rows((9, 9))) == [(9, 1, "B")]
    assert values(timeline.rows((8, 8))) == [(8, 0, "C"), (8, 1, "C")]


def test_page_position_and_count_agree():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    page = timeline.page((4, 10), page=2, page_size=2)
    assert page.total == 5
    assert [row.value for row in page] == ["A"]
    assert page.has_more is False
    assert timeline.page((4, 10), page=3, page_size=2).rows == ()

    assert [row.value for row in timeline.rows((4, 10), offset=1, limit=2)] == [
        "A",
        "C",
    ]
    huge = timeline.page((0, 10**12), page=10**11, page_size=3)
    assert [row.value for row in huge] == ["C", "B", "A"]
    assert [row.second for row in huge] == [500000000003, 500000000004, 500000000005]


def test_period_receipts_keep_each_receipt_version():
    samples = [(0, 0, "A"), (4, 1, "B"), (8, 2, "C")]
    timeline = ReplayTimeline(samples, 5)
    zero = [
        ReplayReceipt((4, 4), 1, version=0),
        ReplayReceipt((8, 8), 3, version=0),
    ]
    resolution = resolve_periods(timeline, [4, 5], zero)
    assert resolution.feasible_periods == ()
    assert resolution.unambiguous is False

    corrected = ReplayTimeline(samples, 5)
    corrected.add_correction(ReplayCorrection(2, 1, 1, 3))
    corrected.add_correction(ReplayCorrection(0, 1, 1, 3))
    history = [
        ReplayReceipt((4, 4), 1, version=0),
        ReplayReceipt((8, 8), 3, version=2),
    ]
    resolution = resolve_periods(corrected, [4, 5], history)
    assert resolution.feasible_periods == (5,)
    assert [row.value for row in corrected.rows((8, 8))] == ["C", "A", "C"]


def test_period_resolution_page_keeps_identity_when_counts_tie():
    samples = [(0, 0, "A"), (4, 1, "B"), (8, 2, "C")]
    timeline = ReplayTimeline(samples, 5)
    resolution = resolve_periods(
        timeline,
        [4, 5],
        [ReplayReceipt((8, 8), 3, version=0)],
    )
    assert resolution.feasible_periods == (4,)
    page = resolution.current_page((8, 8), page_size=3)
    assert [row.occurrence for row in page] == [2, 1, 0]
    assert [row.round for row in page] == [0, 1, 2]


def test_cutover_receipts_and_common_page():
    samples = [(0, 0, "A"), (4, 1, "B"), (8, 2, "C")]
    timeline = ReplayTimeline(samples, 5)
    schedule = ReplaySchedule(timeline, [(1, 2), (2, 2), (3, 2)])
    first = schedule.resolve_cutovers([ReplayReceipt((7, 7), 1)])
    assert first.feasible_cutovers == (1,)
    second = schedule.resolve_cutovers([ReplayReceipt((10, 10), 1)])
    assert second.feasible_cutovers == (3,)
    no_common = schedule.resolve_cutovers(
        [ReplayReceipt((7, 7), 1), ReplayReceipt((10, 10), 1)]
    )
    assert no_common.feasible_cutovers == ()

    explained = schedule.resolve_cutovers(
        [ReplayReceipt((7, 7), 1), ReplayReceipt((10, 10), 0)]
    )
    assert explained.feasible_cutovers == (1,)
    common = schedule.rows((8, 13))
    assert [(row.second, row.round, row.value) for row in common] == [
        (8, 0, "C")
    ]


def test_two_one_item_receipts_have_no_common_cutover():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    schedule = ReplaySchedule(timeline, [(1, 2), (2, 2), (3, 2)])
    resolution = schedule.resolve_cutovers(
        [ReplayReceipt((7, 7), 1), ReplayReceipt((10, 10), 1)]
    )
    assert resolution.feasible_cutovers == ()
    with pytest.raises(ReplayConflict):
        resolution.cutover


def test_cutover_page_reporting():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    resolution = resolve_cutovers(
        timeline,
        [ReplayReceipt((7, 7), 1), ReplayReceipt((10, 10), 0)],
        [1, 2, 3],
        offset=2,
    )
    assert resolution.feasible_cutovers == (1,)
    page = resolution.timeline.with_shift((1, 2)).page((8, 13), page_size=3)
    assert [(row.second, row.round, row.value) for row in page] == [
        (8, 0, "C"),
        (11, 1, "B"),
        (12, 2, "A"),
    ]


def test_schedule_intersection_keeps_rows_shared_by_all_versions():
    timeline = ReplayTimeline([(0, 0, "A"), (4, 1, "B"), (8, 2, "C")], 5)
    schedule = ReplaySchedule(timeline, [(1, 2), (2, 2), (3, 2)])
    assert schedule.count((8, 13)) == 1
    assert schedule.rows((8, 13))[0].value == "C"


def test_count_and_page_for_uncertain_periods():
    samples = [(0, 0, "A"), (4, 1, "B"), (8, 2, "C")]
    timeline = ReplayTimeline(samples, 5)
    resolution = resolve_periods(timeline, [4, 5], [])
    assert resolution.feasible_periods == (4, 5)
    pages = resolution.current_page((8, 8), page_size=10)
    assert set(pages) == {4, 5}
    assert len(pages[4]) == 3
    assert len(pages[5]) == 1
    assert [row.occurrence for row in pages[5]] == [2]
    # A count-only receipt does not prove which occurrence was there.
    check = timeline.check_receipt(ReplayReceipt((8, 8), 1, version=0))
    assert check.count_matches
    assert check.identities_confirmed is False


@pytest.mark.asyncio
async def test_one_shot_source_is_opened_once_and_bad_volume_is_rejected():
    opens = []

    def opener():
        opens.append(1)
        if len(opens) > 1:
            raise RuntimeError("source cannot be reopened")

        async def source():
            yield (0, 0, "A")
            yield (4, 1, "B")

        return source()

    reader = replay(opener, 5)
    assert await reader.count((0, 100)) == 41
    first_rows = await reader.rows((4, 9))
    assert first_rows == await reader.rows((4, 9))
    assert len(opens) == 1

    broken = replay(
        lambda: _broken_source(),
        5,
    )
    with pytest.raises(ReplaySourceError):
        await broken.count((0, 1))
    assert broken.error is not None


async def _broken_source():
    yield (0, 0, "A")
    yield (4, 1)
    yield (3, 2, "C")


@pytest.mark.asyncio
async def test_cancelled_query_does_not_cancel_shared_drain():
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_source():
        yield (0, 0, "A")
        started.set()
        await release.wait()
        yield (4, 1, "B")

    reader = replay(slow_source, 5)
    cancelled = asyncio.create_task(reader.count((0, 100)))
    survivor = asyncio.create_task(reader.count((0, 100)))
    await started.wait()
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    assert await survivor == 41
    assert reader.open_count == 1
