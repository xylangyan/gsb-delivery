"""Find the original order that first lifts a bin's running stock over a
warning line, across shards that are stored separately and may arrive out of
order.

The location ledger is sharded by the original order number: every shard
holds one contiguous range of orders, with both receipts (positive deltas)
and returns (negative ones), and the shards need not arrive in their original
order.  Two questions are answered here, both on the numpy backend:

- :func:`summarize_shards` reduces every shard to the net change and the
  highest prefix of every group, so a query can prove a shard cannot cross
  the line from its summary alone, without reading its rows again.
- :func:`first_warning` walks the shards in their original order, keeps the
  running balance of every group from the shard nets, and reads the rows of
  only the first shard whose summary says the line can be reached.

The row-by-row running stock stays the business of the cumulative
aggregations (``aggregate(..., func="cumsum")``); these helpers answer the
order-level question the cumulative array cannot name on its own.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np
import numpy.typing as npt

from numpy_groupies.npg_numpy.cumulative import _group_cumsum_sorted
from numpy_groupies.npg_numpy.steps import group_bounds, group_order

# a number the warning line and the initial stock are given as
AScalarLike = int | float | np.number


class ShardSummary(NamedTuple):
    """The cheap summary of one shard, one value per group label.

    ``net`` is the sum of the shard's deltas of a group - the amount its
    balance moves over the shard.  ``max_prefix`` is the largest prefix sum
    of those deltas in their stored order (the smallest is ``min_prefix``),
    so the highest balance a group reaches on an actual row is its balance at
    the shard's start plus ``max_prefix``.  ``count`` is the number of the
    group's rows in the shard; a group that does not occur has ``count`` zero
    and cannot reach anything in this shard, whatever the balance it enters
    with.  The prefix fields of such a group stay zero.
    """

    net: npt.NDArray[np.number]
    max_prefix: npt.NDArray[np.number]
    min_prefix: npt.NDArray[np.number]
    count: npt.NDArray[np.integer]


class WarningHit(NamedTuple):
    """The first order that reaches the warning line for the queried bin.

    ``shard_id`` is the original sequence number of the shard the order lives
    in, ``index`` its position in the flat ledger, ``group`` the bin label and
    ``balance`` the running stock right after that order - the first value of
    the bin not below the warning line.
    """

    shard_id: int
    index: int
    group: int
    balance: np.number


def _check_ledger(
    group_idx: npt.NDArray[np.integer], deltas: npt.NDArray[np.number], edges: npt.NDArray[np.intp]
) -> None:
    """The shared shape contract: a flat 1-D ledger and shard edges that
    partition it without gaps or overlaps."""
    if group_idx.ndim != 1 or deltas.ndim != 1:
        raise ValueError("group_idx and deltas must be one-dimensional")
    if group_idx.shape != deltas.shape:
        raise ValueError("group_idx and deltas must have the same length")
    if edges.ndim != 1 or edges.size < 2:
        raise ValueError("shard_edges must be one-dimensional with at least two edges")
    if int(edges[0]) != 0 or int(edges[-1]) != group_idx.size:
        raise ValueError("shard_edges must start at 0 and end at the length of the ledger")
    if np.any(np.diff(edges) < 0):
        raise ValueError("shard_edges must be non-decreasing")
    if np.any(edges < 0) or np.any(edges > group_idx.size):
        raise ValueError("shard_edges must stay within the ledger")


def _resolve_ids(edges: npt.NDArray[np.intp], shard_ids: npt.NDArray[np.integer] | None) -> npt.NDArray[np.integer]:
    """The original sequence number of every physical shard.

    Without explicit ids the physical order is the original one.  The ids name
    the original order, so they must be unique - a shard number cannot occur
    twice.
    """
    n_shards = edges.size - 1
    if shard_ids is None:
        return np.arange(n_shards)
    ids = np.asarray(shard_ids)
    if ids.shape != (n_shards,):
        raise ValueError("shard_ids must hold one id per shard")
    if np.unique(ids).size != n_shards:
        raise ValueError("shard_ids must be unique")
    return ids


def _accumulator_dtype(deltas: npt.NDArray[np.number]) -> np.dtype:
    """The dtype a running sum of ``deltas`` accumulates in, matching
    ``np.cumsum``'s promotion without doing the work."""
    return np.cumsum(deltas[:0]).dtype


def summarize_shards(
    group_idx: npt.NDArray[np.integer],
    deltas: npt.NDArray[np.number],
    shard_edges: npt.NDArray[np.integer],
    *,
    shard_ids: npt.NDArray[np.integer] | None = None,
    size: int | None = None,
) -> tuple[ShardSummary, ...]:
    """Summarize every shard of a ledger, in the original order of the shards.

    ``shard_edges`` partitions the flat ledger into physical shards, the edges
    ``[lo, hi)`` of each.  ``shard_ids`` gives the original sequence number of
    every physical shard and carries the out-of-order arrival: where it is
    absent the physical order is taken as the original one.  The answer is
    ordered by those sequence numbers, so its ``k``-th summary describes the
    ``k``-th shard in original order whatever the intake order was.

    Only the rows of each shard are read; the summary is what a warning query
    needs to decide whether the shard can cross a line without reading those
    rows again.
    """
    group_idx = np.asarray(group_idx)
    deltas = np.asarray(deltas)
    edges = np.asarray(shard_edges, dtype=np.intp)
    _check_ledger(group_idx, deltas, edges)
    ids = _resolve_ids(edges, shard_ids)
    if group_idx.size == 0:
        return ()

    if size is None:
        size = int(group_idx.max()) + 1
    acc_dtype = _accumulator_dtype(deltas)

    physical: list[ShardSummary] = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        net = np.zeros(size, dtype=acc_dtype)
        max_prefix = np.zeros(size, dtype=acc_dtype)
        min_prefix = np.zeros(size, dtype=acc_dtype)
        count = np.zeros(size, dtype=np.intp)
        if hi > lo:
            block_groups = group_idx[lo:hi]
            block_values = deltas[lo:hi].astype(acc_dtype, copy=False)
            order = group_order(block_groups, block_values)
            prefix = _group_cumsum_sorted(order.group_idx, order.values)
            starts, counts_in_block = group_bounds(order.group_idx)
            labels = order.group_idx[starts]
            # assign the present labels only: an absent group keeps count zero
            # and must not look like it held a zero prefix
            net[labels] = prefix[starts + counts_in_block - 1]
            max_prefix[labels] = np.maximum.reduceat(prefix, starts)
            min_prefix[labels] = np.minimum.reduceat(prefix, starts)
            count[labels] = counts_in_block
        physical.append(ShardSummary(net, max_prefix, min_prefix, count))

    logical_order = np.argsort(ids, kind="stable")
    return tuple(physical[int(block)] for block in logical_order)


def _summary_size(summaries: tuple[ShardSummary, ...], n_groups: int) -> int:
    """The per-group length the summaries agree on, which must cover every
    label of the ledger."""
    sizes = {summary.net.shape[0] for summary in summaries}
    if len(sizes) != 1:
        raise ValueError("the summaries must all span the same number of groups")
    summary_size = sizes.pop()
    if summary_size < n_groups:
        raise ValueError("the summaries span fewer groups than the ledger labels")
    return summary_size


def first_warning(
    group_idx: npt.NDArray[np.integer],
    deltas: npt.NDArray[np.number],
    threshold: AScalarLike,
    shard_edges: npt.NDArray[np.integer],
    *,
    initial: AScalarLike = 0,
    shard_ids: npt.NDArray[np.integer] | None = None,
    summaries: tuple[ShardSummary, ...] | None = None,
    location: int | None = None,
) -> WarningHit | None:
    """The first order that brings ``location``'s running stock to the line.

    The shards are walked in their original order (the order of
    ``shard_ids``), not in intake order.  The running balance of every group
    starts at ``initial`` and moves by each shard's net; a shard is opened
    only when its summary shows the queried bin reaching ``threshold`` -
    ``start_balance + max_prefix >= threshold``.  Every shard before that one
    is provably below the line at every row and is skipped from its summary
    alone, so the rows of at most one shard are read.  Where no shard reaches
    the line, the answer is ``None``.

    Pass ``summaries`` from :func:`summarize_shards` to reuse them across
    queries; without them the summaries are built once for this call.  With
    ``location=None`` every group is watched and the first crossing of any
    group is returned.
    """
    group_idx = np.asarray(group_idx)
    deltas = np.asarray(deltas)
    edges = np.asarray(shard_edges, dtype=np.intp)
    _check_ledger(group_idx, deltas, edges)
    ids = _resolve_ids(edges, shard_ids)
    if group_idx.size == 0:
        return None

    n_groups = int(group_idx.max()) + 1
    if location is not None and int(location) < 0:
        raise ValueError("location must be a non-negative group label")
    if location is not None and int(location) >= n_groups:
        # no row carries this label, so there is no order that could be the
        # first to cross the line
        return None
    if summaries is None:
        summaries = summarize_shards(group_idx, deltas, edges, shard_ids=ids, size=n_groups)
    if len(summaries) != edges.size - 1:
        raise ValueError("one summary per shard is needed")
    size = _summary_size(summaries, n_groups)

    # widen for a floating initial stock so it is not truncated against the
    # integer accumulator of the deltas
    acc_dtype = np.result_type(_accumulator_dtype(deltas), np.asarray(initial).dtype)
    max_prefixes = np.stack([summary.max_prefix for summary in summaries])
    nets = np.stack([summary.net for summary in summaries])
    present = np.stack([summary.count > 0 for summary in summaries])
    logical_order = np.argsort(ids, kind="stable")
    ordered_ids = ids[logical_order]

    balance = np.full(size, initial, dtype=acc_dtype)
    candidate: int | None = None
    for logical in range(edges.size - 1):
        if location is None:
            reaches = present[logical] & (balance + max_prefixes[logical] >= threshold)
            found = bool(np.any(reaches))
        else:
            found = bool(
                present[logical, location] and balance[location] + max_prefixes[logical, location] >= threshold
            )
        if found:
            candidate = logical
            break
        balance += nets[logical]

    if candidate is None:
        return None

    block = int(logical_order[candidate])
    lo, hi = int(edges[block]), int(edges[block + 1])
    order = group_order(group_idx[lo:hi], deltas[lo:hi].astype(acc_dtype, copy=False))
    prefix = _group_cumsum_sorted(order.group_idx, order.values)
    running = balance[order.group_idx] + prefix
    crossing = np.flatnonzero(running >= threshold)
    if location is not None:
        crossing = crossing[order.group_idx[crossing] == location]
    if crossing.size == 0:
        raise RuntimeError("the shard summary promised a crossing that its rows do not contain")

    first_in_block = int(crossing[np.argmin(order.sortidx[crossing])])
    index = lo + int(order.sortidx[first_in_block])
    return WarningHit(
        shard_id=int(ordered_ids[candidate]),
        index=index,
        group=int(group_idx[index]),
        balance=running[first_in_block],
    )
