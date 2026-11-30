"""The first-warning query over a sharded location ledger.

The two numpy-backend helpers of :mod:`.npg_numpy.inventory` are checked here
against a brute-force scan that shares no code with them: it concatenates the
shards in their original order and walks every row, so a query that prunes
shards from their summaries is still measured against the whole ledger.  The
cases pin the things the scan alone does not make obvious - the out-of-order
intake, the shard that ends below the line after having reached it, a crossing
on the first row of a shard, and a bin that never reaches the line.
"""

import numpy as np
import pytest

import numpy_groupies as npg
from numpy_groupies import npg_numpy
from numpy_groupies.npg_numpy import ShardSummary, WarningHit, first_warning, summarize_shards


def _brute_force(group_idx, deltas, edges, ids, initial, threshold, location):
    """The independent specification: every row in original shard order, the
    running balance of every group kept by hand.  The first row not below the
    line wins, or ``None`` where none reaches it.
    """
    n_shards = edges.size - 1
    order = np.argsort(ids, kind="stable") if ids is not None else np.arange(n_shards)
    n_groups = int(group_idx.max()) + 1
    balance = np.full(n_groups, initial, dtype=np.float64)
    for block in order:
        lo, hi = int(edges[block]), int(edges[block + 1])
        shard_id = int(ids[block]) if ids is not None else int(block)
        for row in range(lo, hi):
            group = int(group_idx[row])
            balance[group] += deltas[row]
            if (location is None or group == location) and balance[group] >= threshold:
                return (shard_id, row, group, balance[group])
    return None


def _assert_matches_scan(got, want, exact):
    """A :class:`WarningHit` against the brute-force tuple, field by field."""
    if want is None:
        assert got is None
        return
    assert got is not None
    shard_id, row, group, balance = want
    assert got.shard_id == shard_id
    assert got.index == row
    assert got.group == group
    if exact:
        assert got.balance == balance
    else:
        assert np.isclose(float(got.balance), float(balance), rtol=1e-12, atol=1e-10)


def test_helpers_are_the_numpy_backend_and_root_exports():
    """The query lives on the numpy backend and is re-exported at the root."""
    assert npg.first_warning is npg_numpy.first_warning
    assert npg.summarize_shards is npg_numpy.summarize_shards
    assert npg_numpy.first_warning.__module__ == "numpy_groupies.npg_numpy.inventory"


def test_station_a_out_of_order_intake_names_the_earlier_order():
    """The headline case: station A starts at 5, the line is 10.

    The later shard (one receipt of 8) arrives first; the earlier shard
    receives 6 and then returns 7, so it ends at 4 but already stood at 11 on
    its first order.  The query must name that earlier original order and the
    actual stock of 11, not the later shard and not the shard-end balance.
    """
    group_idx = np.array([0, 0, 0])
    deltas = np.array([8, 6, -7])
    edges = np.array([0, 1, 3])
    shard_ids = np.array([1, 0])  # the physical blocks arrive late, early

    summaries = summarize_shards(group_idx, deltas, edges, shard_ids=shard_ids)
    # the answer is in original order: summary 0 is the earlier shard (id 0)
    assert summaries[0].net[0] == -1
    assert summaries[0].max_prefix[0] == 6
    assert summaries[0].min_prefix[0] == -1
    assert summaries[1].net[0] == 8 and summaries[1].max_prefix[0] == 8

    hit = first_warning(
        group_idx, deltas, 10, edges, initial=5, shard_ids=shard_ids, summaries=summaries, location=0
    )
    assert hit == WarningHit(shard_id=0, index=1, group=0, balance=np.int64(11))
    # building the summaries inside the call gives the same answer
    assert first_warning(group_idx, deltas, 10, edges, initial=5, shard_ids=shard_ids, location=0) == hit


def test_bin_that_never_reaches_the_line_answers_none():
    """A bin whose every prefix stays below the line has no first warning."""
    group_idx = np.array([1, 1, 1])
    deltas = np.array([2, -2, 1])
    edges = np.array([0, 2, 3])
    assert first_warning(group_idx, deltas, 10, edges, initial=5, location=1) is None


def test_crossing_on_the_first_row_of_a_shard_is_caught():
    """Reaching the line exactly, on the very first row of a shard, counts."""
    group_idx = np.array([1, 1, 1])
    deltas = np.array([2, -2, 5])  # shard 0 nets to zero; shard 1 opens at 5 + 5 = 10
    edges = np.array([0, 2, 3])
    hit = first_warning(group_idx, deltas, 10, edges, initial=5, location=1)
    assert hit == WarningHit(shard_id=1, index=2, group=1, balance=np.int64(10))


def test_interleaved_labels_keep_their_own_running_balances():
    """Two bins share a shard; only the one that reaches its line is reported."""
    # physical block 0 = later shard id 1 (group 0: +8)
    # physical block 1 = earlier shard id 0 (group 0: +6, group 1: +4, group 0: -7)
    group_idx = np.array([0, 0, 1, 0])
    deltas = np.array([8, 6, 4, -7])
    edges = np.array([0, 1, 4])
    shard_ids = np.array([1, 0])

    assert first_warning(group_idx, deltas, 10, edges, initial=5, shard_ids=shard_ids, location=0) == WarningHit(
        shard_id=0, index=1, group=0, balance=np.int64(11)
    )
    # group 1 only climbs 5 -> 9, below the line
    assert first_warning(group_idx, deltas, 10, edges, initial=5, shard_ids=shard_ids, location=1) is None
    # with no single bin named, the earliest crossing of any bin is the same one
    assert first_warning(group_idx, deltas, 10, edges, initial=5, shard_ids=shard_ids) == WarningHit(
        shard_id=0, index=1, group=0, balance=np.int64(11)
    )


def test_earlier_spike_that_recovers_is_pruned_from_its_summary():
    """A shard that cannot reach the line at any row is skipped unread, and the
    balance carried into the next shard is its net, not its transient peak."""
    group_idx = np.array([0, 0, 0])
    deltas = np.array([1, -4, 7])  # shard 0: 5 -> 6 -> 1 (net -3); shard 1 opens at 1 + 7
    edges = np.array([0, 2, 3])
    # line 10: shard 0 peaks at 6 and shard 1 reaches at most 8 - no warning
    assert first_warning(group_idx, deltas, 10, edges, initial=5, location=0) is None
    # line 9: only shard 1 can reach it, starting from the carried balance 2
    hit = first_warning(group_idx, deltas, 9, edges, initial=5, location=0)
    assert hit == WarningHit(shard_id=1, index=2, group=0, balance=np.int64(9))


def test_empty_shards_and_empty_ledger():
    """Zero-length shards carry nothing; an empty ledger has no warning."""
    assert summarize_shards(np.array([], dtype=int), np.array([], dtype=int), np.array([0, 0])) == ()
    assert first_warning(np.array([], dtype=int), np.array([], dtype=int), 1, np.array([0, 0])) is None

    group_idx = np.array([0])
    deltas = np.array([11])
    edges = np.array([0, 0, 1])  # an empty shard 0, then the row in shard 1
    hit = first_warning(group_idx, deltas, 10, edges, initial=0, location=0)
    assert hit == WarningHit(shard_id=1, index=0, group=0, balance=np.int64(11))


def test_float_deltas_match_the_scan_within_tolerance():
    """The query runs on floating receipts and returns the same crossing."""
    group_idx = np.array([0, 0])
    deltas = np.array([5.5, -0.5])
    edges = np.array([0, 1, 2])
    want = _brute_force(group_idx, deltas, edges, None, 0.0, 5.0, 0)
    got = first_warning(group_idx, deltas, 5.0, edges, initial=0.0, location=0)
    _assert_matches_scan(got, want, exact=False)
    assert got.shard_id == 0 and got.index == 0


def test_float_initial_over_integer_deltas_keeps_the_fraction():
    """A fractional opening stock is not truncated against the integer deltas."""
    group_idx = np.array([0, 0])
    deltas = np.array([1, 1])  # integer ledger
    edges = np.array([0, 1, 2])
    # 4.5 + 1 reaches 5.5 on the first row, exactly at the line, as a float
    hit = first_warning(group_idx, deltas, 5.5, edges, initial=4.5, location=0)
    assert hit == WarningHit(shard_id=0, index=0, group=0, balance=np.float64(5.5))
    assert isinstance(hit.balance, np.floating)
    # line 6.0 waits for the second integer: 4.5 -> 5.5 -> 6.5
    later = first_warning(group_idx, deltas, 6.0, edges, initial=4.5, location=0)
    assert later == WarningHit(shard_id=1, index=1, group=0, balance=np.float64(6.5))


@pytest.mark.parametrize("seed", range(40))
def test_random_ledgers_match_the_full_scan(rng, seed):
    """Random shards, intakes and lines: the pruning query equals the full scan.

    The implementation opens at most one shard; the brute force reads every
    row, so agreeing over many random ledgers is the proof that the summary
    pruning never skips a shard that actually crosses.
    """
    rng = np.random.default_rng(rng.integers(0, 2**32 - 1) + seed)
    n_groups = rng.integers(1, 5)
    n_rows = rng.integers(1, 40)
    group_idx = rng.integers(0, n_groups, size=n_rows)
    deltas = rng.integers(-6, 9, size=n_rows)

    internal = np.arange(1, n_rows)
    if internal.size:
        chosen = rng.choice(internal, size=rng.integers(0, internal.size + 1), replace=False)
    else:
        chosen = np.array([], dtype=int)
    edges = np.concatenate(([0], np.sort(chosen), [n_rows])).astype(np.intp)
    ids = rng.permutation(edges.size - 1)  # a shuffled intake order
    initial = int(rng.integers(0, 6))
    threshold = int(rng.integers(-2, 14))

    summaries = summarize_shards(group_idx, deltas, edges, shard_ids=ids)
    for location in [*range(n_groups), None]:
        want = _brute_force(group_idx, deltas, edges, ids, initial, threshold, location)
        got = first_warning(
            group_idx,
            deltas,
            threshold,
            edges,
            initial=initial,
            shard_ids=ids,
            summaries=summaries,
            location=location,
        )
        _assert_matches_scan(got, want, exact=True)
        # the same call without prebuilt summaries, and in physical order
        got_built = first_warning(group_idx, deltas, threshold, edges, initial=initial, location=location)
        want_in_order = _brute_force(group_idx, deltas, edges, None, initial, threshold, location)
        _assert_matches_scan(got_built, want_in_order, exact=True)


def test_summary_fields_match_an_independent_loop(rng):
    """Every summary field equals a per-shard, per-group prefix computation."""
    group_idx = rng.integers(0, 4, size=50)
    deltas = rng.integers(-5, 8, size=50)
    edges = np.array([0, 7, 19, 33, 50], dtype=np.intp)
    ids = np.array([3, 1, 0, 2])
    size = 6  # deliberately wider than the labels, so absent groups stay zero

    summaries = summarize_shards(group_idx, deltas, edges, shard_ids=ids, size=size)
    physical_order = np.argsort(ids, kind="stable")
    for logical, block in enumerate(physical_order):
        lo, hi = int(edges[block]), int(edges[block + 1])
        for group in range(size):
            rows = deltas[lo:hi][group_idx[lo:hi] == group]
            prefixes = np.cumsum(rows) if rows.size else np.array([0])
            summary = summaries[logical]
            assert summary.net[group] == prefixes[-1]
            assert summary.max_prefix[group] == prefixes.max()
            assert summary.min_prefix[group] == prefixes.min()
            assert summary.count[group] == rows.size
    assert isinstance(summaries[0], ShardSummary)


def test_daily_cumsum_is_unchanged():
    """The row-by-row cumulative aggregation keeps its original semantics."""
    group_idx = np.array([0, 1, 0, 1, 0])
    deltas = np.array([1, 2, 3, 4, 5])
    np.testing.assert_array_equal(npg.aggregate(group_idx, deltas, func="cumsum"), np.array([1, 2, 4, 6, 9]))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"shard_edges": np.array([1, 3])},  # does not start at 0
        {"shard_edges": np.array([0, 1])},  # does not end at the ledger length
        {"shard_edges": np.array([0, 3, 2])},  # leaves the ledger and backtracks
    ],
)
def test_bad_edges_are_refused(kwargs):
    group_idx = np.array([0, 0])
    deltas = np.array([1, 1])
    edges = kwargs["shard_edges"]
    with pytest.raises(ValueError):
        first_warning(group_idx, deltas, 1, edges, location=0)


def test_location_validation_and_absent_labels():
    group_idx = np.array([0, 0])
    deltas = np.array([1, 1])
    edges = np.array([0, 1, 2])
    with pytest.raises(ValueError):
        first_warning(group_idx, deltas, 1, edges, location=-1)
    # a label no row carries can never have a first crossing
    assert first_warning(group_idx, deltas, 1, edges, location=7) is None
    with pytest.raises(ValueError):
        summarize_shards(group_idx, deltas, edges, shard_ids=np.array([0, 0]))
    with pytest.raises(ValueError):
        first_warning(
            group_idx,
            deltas,
            1,
            edges,
            location=0,
            summaries=summarize_shards(group_idx, deltas, np.array([0, 2])),
        )
