# -*- coding: UTF-8 -*-
"""
dtaidistance.subsequence.jointsubsequence
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Joint subsequence matching for a single equipment run.

A run is represented by an archive of observed samples. Each observed sample
has an original sample number and an actual reading. Between two consecutive
observed samples there can be a boundary that is either a real stop or a
confirmed-running data gap (a reported interruption while the device kept
running). The number of missing points of a gap is computed from the original
sample numbers.

Given an ordered list of templates, this module finds one non-overlapping
measured interval per template, in template order, all inside the same run,
such that the sum of the per-template accumulated squared differences is
minimal. Each template is matched head-to-tail using the regular DTW steps
with the penalty set to zero; only actually observed points are used.

All dynamic programs are linear in the number of observed points times the
(small) gap budget; possible start and end points are never enumerated in
pairs.

:author: Wannes Meert
:copyright: Copyright 2021-2023 KU Leuven, DTAI Research Group.
:license: Apache License, Version 2.0, see LICENSE for details.

"""
import logging

from .. import util_numpy
from ..exceptions import JointSubsequenceException, NumpyException

try:
    if util_numpy.test_without_numpy():
        raise ImportError()
    import numpy as np
except ImportError:
    np = None


logger = logging.getLogger("be.kuleuven.dtai.distance")

# Above this many diagnostic gap channels the exact minimal required budget
# is not computed (it is reported as None) to keep memory usage bounded. The
# common case has only a handful of confirmed-running gaps.
MAX_DIAGNOSTIC_CHANNELS = 256
_INF = np.inf
_RANK_MAX = 2_000_000_000

__all__ = [
    "joint_subsequence_alignment",
    "JointSubsequenceAlignment",
    "JointSubsequenceMatch",
    "JointSubsequenceSegment",
    "JointSubsequenceNoMatch",
    "JointSubsequenceGapBudgetExceeded",
]


class JointSubsequenceNoMatch(JointSubsequenceException):
    """No placement of the full group of templates exists in a single run."""


class JointSubsequenceGapBudgetExceeded(JointSubsequenceException):
    """A valid placement exists, but the shared gap budget is insufficient.

    :attribute min_budget: Minimal total number of missing points that a
        valid placement (respecting all per-fragment conditions) needs. It is
        ``None`` when too many gap channels would be needed to compute the
        exact value.
    """

    def __init__(self, message, min_budget=None):
        super().__init__(message)
        self.min_budget = min_budget


class JointSubsequenceSegment:
    """One matched fragment of a :class:`JointSubsequenceMatch`.

    :attribute template_idx: Index of the template in the ordered list.
    :attribute value: Accumulated squared difference of this fragment.
    :attribute start_sample: Original sample number of the first observed point.
    :attribute end_sample: Original sample number of the last observed point.
    :attribute start: Index in the observed-point array of the first point.
    :attribute end: Index in the observed-point array of the last point.
    :attribute gap: Number of missing points of confirmed-running gaps that
        are crossed inside this fragment.
    :attribute path: Original sample number matched to each template point,
        in template order. Repeated sample numbers denote warping.
    """

    def __init__(self, template_idx, value, start, end, gap,
                 start_sample, end_sample, path):
        self.template_idx = template_idx
        self.value = value
        self.start = start
        self.end = end
        self.gap = gap
        self.start_sample = start_sample
        self.end_sample = end_sample
        self.path = path

    @property
    def segment(self):
        """Matched interval as ``[start_sample, end_sample]``."""
        return [self.start_sample, self.end_sample]

    def __str__(self):
        return (f"JointSubsequenceSegment(template={self.template_idx}, "
                f"value={self.value}, samples=[{self.start_sample}, "
                f"{self.end_sample}], gap={self.gap})")

    __repr__ = __str__


class JointSubsequenceMatch:
    """Result of a joint subsequence search.

    Iterating over the match yields the :class:`JointSubsequenceSegment`
    objects in template order.
    """

    def __init__(self, segments, total_value, total_gap):
        self._segments = list(segments)
        self.total_value = total_value
        self.total_gap = total_gap

    @property
    def segments(self):
        return self._segments

    def __iter__(self):
        return iter(self._segments)

    def __len__(self):
        return len(self._segments)

    def __getitem__(self, item):
        return self._segments[item]

    def __str__(self):
        return (f"JointSubsequenceMatch(total_value={self.total_value}, "
                f"total_gap={self.total_gap}, segments={self._segments})")

    __repr__ = __str__


class _GapArchive:
    """Boundary information between consecutive observed points.

    :attribute weight: Missing points of the boundary (``sample[t+1]-sample[t]-1``).
    :attribute crossable: ``True`` for confirmed-running gaps whose missing
        count does not exceed the single-gap limit.
    :attribute blocked: ``True`` for boundaries a fragment may never cross:
        actual stops, over-limit running gaps and unregistered boundaries
        that skip sample numbers. Adjacent observed samples without a
        registered boundary are not blocked.
    :attribute stop_like: ``True`` for boundaries that end a run: actual
        stops and unregistered boundaries that skip sample numbers. An
        over-limit confirmed-running gap does not end a run.
    :attribute total_crossable_missing: Sum of the weights of crossable gaps.
    """

    def __init__(self, sample_ids, gaps, max_gap):
        n = len(sample_ids)
        self.n = n
        if n < 2:
            self.weight = np.zeros(0, dtype=np.int64)
            self.crossable = np.zeros(0, dtype=bool)
            self.blocked = np.zeros(0, dtype=bool)
            self.stop_like = np.zeros(0, dtype=bool)
            self.total_crossable_missing = 0
            return
        missing = np.diff(sample_ids).astype(np.int64) - 1
        running = np.zeros(n - 1, dtype=bool)
        registered = np.zeros(n - 1, dtype=bool)
        if gaps is not None:
            for record in gaps:
                before, after, kind = record
                if isinstance(kind, str):
                    kind_l = kind.lower()
                    if kind_l in ("running", "confirmed", "confirmed_running",
                                  "confirmed-running", "gap"):
                        is_running = True
                    elif kind_l in ("stop", "stopped", "halt"):
                        is_running = False
                    else:
                        raise ValueError(
                            f"Unknown gap type '{kind}', use 'running' or 'stop'")
                else:
                    is_running = bool(kind)
                left = np.searchsorted(sample_ids, before)
                if left >= n or sample_ids[left] != before:
                    raise ValueError(
                        f"Gap boundary sample {before} is not an observed sample")
                if left + 1 >= n or sample_ids[left + 1] != after:
                    raise ValueError(
                        f"Gap boundary ({before}, {after}) does not connect two "
                        "consecutive observed samples")
                running[left] = is_running
                registered[left] = True
        self.weight = missing
        self.crossable = running & (missing <= max_gap)
        self.blocked = (~self.crossable) & (registered | (missing > 0))
        self.stop_like = (~running) & (registered | (missing > 0))
        self.total_crossable_missing = int(missing[self.crossable].sum())

    def blocks(self):
        """Inclusive ``(start, end)`` observed-index ranges of running blocks.

        Blocks are split at every boundary that carries missing points or that
        is explicitly blocked. Boundaries inside a block therefore connect
        adjacent observed samples without any missing points.
        """
        n = self.n
        if n == 0:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        split = np.flatnonzero(self.blocked | (self.weight > 0))
        starts = np.empty(len(split) + 1, dtype=np.int64)
        ends = np.empty(len(split) + 1, dtype=np.int64)
        starts[0] = 0
        ends[:-1] = split
        starts[1:] = split + 1
        ends[-1] = n - 1
        keep = starts <= ends
        return starts[keep], ends[keep]

    def runs(self):
        """Inclusive ``(start, end)`` observed-index ranges of equipment runs.

        A run is ended by every stop-like boundary. All fragments of one
        group must belong to the same run.
        """
        n = self.n
        if n == 0:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        split = np.flatnonzero(self.stop_like)
        starts = np.empty(len(split) + 1, dtype=np.int64)
        ends = np.empty(len(split) + 1, dtype=np.int64)
        starts[0] = 0
        ends[:-1] = split
        starts[1:] = split + 1
        ends[-1] = n - 1
        keep = starts <= ends
        return starts[keep], ends[keep]

    def run_ids(self):
        """Run index of every observed point."""
        n = self.n
        run_id = np.zeros(n, dtype=np.int32)
        if n >= 2:
            run_id[1:] = np.cumsum(self.stop_like)
        return run_id


def _left_choice(base_cost, local_cost, base_start=None):
    """Vectorized left-step recurrence returning values and source rows.

    When ``base_start`` is given, equal-cost ties are resolved toward the
    source row carrying the earlier fragment start.
    """
    length, channels = base_cost.shape
    inclusive = np.cumsum(local_cost)[:, None]
    x = base_cost - inclusive
    running = np.minimum.accumulate(x, axis=0)
    source = np.zeros((length, channels), dtype=np.int64)
    if length > 1:
        if base_start is None:
            improved = x[1:] < running[:-1]
        else:
            picked_start = np.take_along_axis(base_start, np.maximum.accumulate(
                np.where(x[1:] < running[:-1],
                         np.arange(1, length)[:, None], 0), axis=0), 0)
            improved = (x[1:] < running[:-1]) | (
                (x[1:] == running[:-1])
                & (base_start[1:] < picked_start))
        row_index = np.broadcast_to(
            np.arange(1, length)[:, None], (length - 1, channels))
        source[1:] = np.maximum.accumulate(
            np.where(improved, row_index, 0), axis=0)
    return running + inclusive, source


class JointSubsequenceAlignment:
    """See :func:`joint_subsequence_alignment`."""

    def __init__(self, queries, series, sample_ids=None, gaps=None,
                 max_values=None, max_gap=None, gap_budget=None):
        if np is None:
            raise NumpyException("Numpy is required for joint subsequence alignment")
        queries = [np.asarray(q, dtype=np.double).reshape(-1) for q in queries]
        if len(queries) == 0:
            raise ValueError("At least one template is required")
        if any(len(q) == 0 for q in queries):
            raise ValueError("Templates must be non-empty")
        series = np.asarray(series, dtype=np.double).reshape(-1)
        n = len(series)
        if sample_ids is None:
            sample_ids = np.arange(n, dtype=np.int64)
        else:
            sample_ids = np.asarray(sample_ids, dtype=np.int64).reshape(-1)
            if len(sample_ids) != n:
                raise ValueError("sample_ids and series must have the same length")
            if n > 1 and np.any(np.diff(sample_ids) <= 0):
                raise ValueError("sample_ids must be strictly increasing")
        if max_values is None or len(max_values) != len(queries):
            raise ValueError("One max accumulated squared difference per template "
                             "is required")
        max_values = [float(v) for v in max_values]
        if max_gap is None or max_gap < 0:
            raise ValueError("max_gap must be a non-negative integer")
        if gap_budget is None or gap_budget < 0:
            raise ValueError("gap_budget must be a non-negative integer")
        if n >= np.iinfo(np.int32).max:
            raise ValueError("Archives with more than 2**31 observed points "
                             "are not supported")
        self.queries = queries
        self.series = series
        self.sample_ids = sample_ids
        self.n = n
        self.max_values = max_values
        self.max_gap = int(max_gap)
        self.gap_budget = int(gap_budget)
        self.gap_archive = _GapArchive(sample_ids, gaps, self.max_gap)
        self.block_starts, self.block_ends = self.gap_archive.blocks()
        self.run_starts, self.run_ends = self.gap_archive.runs()
        self.run_ids = self.gap_archive.run_ids()
        self._match = None

    def align(self):
        if self._match is not None:
            return self._match
        budget = self.gap_budget
        layers = self._solve(budget)
        if layers is None:
            self._raise_failure(budget)
        final = layers[-1]
        at_most = np.minimum.accumulate(final["cost"], axis=1)[:, budget]
        if not np.isfinite(at_most).any():
            self._raise_failure(budget)
        best_cost = float(np.nanmin(at_most))
        tol = 1e-12 * max(1.0, abs(best_cost))
        candidate = (np.isfinite(final["cost"])
                     & (final["cost"] <= best_cost + tol))
        best_rank = final["rank"][candidate].min()
        end, channel = np.argwhere(candidate
                                   & (final["rank"] == best_rank))[0]
        chosen = self._reconstruct(layers, int(end), int(channel))
        self._match = self._build_match(chosen)
        return self._match

    @staticmethod
    def _shift(src, gap, cap, fill):
        out = np.full(cap + 1, fill)
        if gap <= cap:
            out[gap:] = src[:cap + 1 - gap]
        return out

    def _rank_layer(self, cost, end_grid, start, parent_rank):
        """Dense structural rank: order by cost, then end, start, parent rank."""
        rank = np.full(cost.shape, _RANK_MAX, dtype=np.int64)
        flat_cost = cost.reshape(-1)
        flat_end = end_grid.reshape(-1)
        flat_start = start.reshape(-1)
        flat_parent = parent_rank.reshape(-1)
        finite = np.isfinite(flat_cost)
        if not np.any(finite):
            return rank
        idx = np.flatnonzero(finite)
        order = np.lexsort((flat_parent[idx], flat_start[idx],
                            flat_end[idx], flat_cost[idx]))
        ranked = idx[order]
        out = np.empty(len(ranked), dtype=np.int64)
        distinct = -1
        prev = None
        for pos, fi in enumerate(ranked):
            key = (flat_cost[fi], flat_end[fi], flat_start[fi],
                   flat_parent[fi])
            if prev is None or key != prev:
                distinct += 1
                prev = key
            out[pos] = distinct
        rank.reshape(-1)[ranked] = out
        return rank

    def _seed(self, prev, cap):
        """Best prefix ending strictly before each column, within the same run."""
        n = self.n
        channels = cap + 1
        if prev is None:
            seed_cost = np.full((n, channels), _INF)
            seed_cost[:, 0] = 0.0
            seed_end = np.full((n, channels), -1, np.int32)
            seed_budget = np.full((n, channels), -1, np.int32)
            seed_budget[:, 0] = 0
            seed_rank = np.full((n, channels), _RANK_MAX, np.int64)
            seed_rank[:, 0] = 0
            return seed_cost, seed_end, seed_budget, seed_rank
        p_cost = prev["cost"]
        p_rank = prev["rank"]
        s_cost = np.full((n, channels), _INF)
        s_end = np.full((n, channels), -1, np.int32)
        s_budget = np.full((n, channels), -1, np.int32)
        s_rank = np.full((n, channels), _RANK_MAX, np.int64)
        channel_grid = np.broadcast_to(
            np.arange(channels, dtype=np.int32)[None, :], (n, channels))
        for a, z in zip(self.run_starts, self.run_ends):
            length = z - a + 1
            rc = p_cost[a:z + 1]
            rr = p_rank[a:z + 1]
            # Per-channel running optimum over rows seen so far, tracked
            # explicitly so the attaining row stays consistent with the cost.
            best_row = np.full((length, channels), -1, np.int32)
            run_cost = np.full(channels, _INF)
            run_rank = np.full(channels, _RANK_MAX, np.int64)
            run_row = np.full(channels, -1, np.int32)
            for t in range(length):
                finite = np.isfinite(rc[t])
                better = finite & (
                    (run_row < 0)
                    | (rc[t] < run_cost)
                    | ((rc[t] == run_cost) & (rr[t] < run_rank)))
                run_cost = np.where(better, rc[t], run_cost)
                run_rank = np.where(better, rr[t], run_rank)
                run_row = np.where(better, t, run_row)
                best_row[t] = run_row
            pref_cost = np.minimum.accumulate(rc, axis=0)
            cand_rank = np.where(rc <= pref_cost, rr, _RANK_MAX)
            pref_rank = np.minimum.accumulate(cand_rank, axis=0)
            # Output column j uses the prefix optimum over rows strictly < j.
            out_cost = np.full((length, channels), _INF)
            out_rank = np.full((length, channels), _RANK_MAX, np.int64)
            out_row = np.full((length, channels), -1, np.int32)
            out_cost[1:] = pref_cost[:-1]
            out_rank[1:] = pref_rank[:-1]
            out_row[1:] = best_row[:-1]
            valid = out_row >= 0
            picked = np.where(valid, out_row, 0)
            s_cost[a:z + 1] = np.where(valid, out_cost, _INF)
            s_rank[a:z + 1] = np.where(valid, out_rank, _RANK_MAX)
            s_end[a:z + 1] = np.where(valid, picked + a, -1).astype(np.int32)
            s_budget[a:z + 1] = np.where(valid, channel_grid[a:z + 1], -1)
        return s_cost, s_end, s_budget, s_rank

    def _run_template(self, k, cap, seed, ignore_gap_weights=False):
        """One template over the seeded prefix.

        Two cost arrays are kept in lockstep: ``cost`` is the total placement
        cost (prefix plus this fragment, used for optimization) and ``local``
        is the fragment's own accumulated squared difference (used for the
        per-template ``max_value`` limit). Transitions mirror
        :meth:`_fragment_table`.
        """
        n = self.n
        channels = cap + 1
        query = self.queries[k]
        max_value = self.max_values[k]
        m = len(query)
        point_index = np.arange(n, dtype=np.int32)
        weight = self.gap_archive.weight
        crossable = self.gap_archive.crossable
        seed_cost, seed_pe, seed_pb, seed_pr = seed

        def shift(src, gap, fill):
            return self._shift(src, gap, cap, fill)

        def merge(tot_dst, rank_dst, start_dst, tot_src, rank_src, start_src):
            take = (tot_src < tot_dst) | (
                (tot_src == tot_dst)
                & ((rank_src < rank_dst)
                   | ((rank_src == rank_dst) & (start_src < start_dst))))
            take &= np.isfinite(tot_src)
            return take

        first_cost = (query[0] - self.series) ** 2
        finite_seed = np.isfinite(seed_cost)
        # Layer 0: fragment occupies one observed column.
        l0_total = np.where(finite_seed, seed_cost + first_cost[:, None], _INF)
        l0_local = np.where(finite_seed, first_cost[:, None], _INF)
        l0_start = np.broadcast_to(point_index[:, None], (n, channels)).copy()
        l0_pe = seed_pe.copy()
        l0_pb = seed_pb.copy()
        l0_pr = seed_pr.copy()
        over = l0_local > max_value
        for arr, fill in ((l0_total, _INF), (l0_local, _INF), (l0_start, -1),
                          (l0_pe, -1), (l0_pb, -1), (l0_pr, _RANK_MAX)):
            arr[over] = fill
        l1_total = np.full((n, channels), _INF)
        l1_local = np.full((n, channels), _INF)
        l1_start = np.full((n, channels), -1, np.int32)
        l1_pe = np.full((n, channels), -1, np.int32)
        l1_pb = np.full((n, channels), -1, np.int32)
        l1_pr = np.full((n, channels), _RANK_MAX, np.int64)

        def fresh():
            return (np.full((n, channels), _INF),
                    np.full((n, channels), _INF),
                    np.full((n, channels), -1, np.int32),
                    np.full((n, channels), -1, np.int32),
                    np.full((n, channels), -1, np.int32),
                    np.full((n, channels), _RANK_MAX, np.int64))

        def block_merge(d, s, dloc, sloc, dr, sr, dpe, spe, dpb, spb,
                        dstart, sstart):
            take = merge(d, dr, dstart, s, sr, sstart)
            d[take] = s[take]
            dloc[take] = sloc[take]
            dr[take] = sr[take]
            dpe[take] = spe[take]
            dpb[take] = spb[take]
            dstart[take] = sstart[take]

        if m == 1:
            local_cost = first_cost
            for a, z in zip(self.block_starts, self.block_ends):
                cols = np.arange(a, z + 1)
                width = len(cols)
                cc = local_cost[cols]
                b_total = np.full((width, channels), _INF)
                b_local = np.full((width, channels), _INF)
                b_start = np.full((width, channels), -1, np.int32)
                b_pe = np.full((width, channels), -1, np.int32)
                b_pb = np.full((width, channels), -1, np.int32)
                b_pr = np.full((width, channels), _RANK_MAX, np.int64)
                boundary_gap = 0
                if a > 0 and crossable[a - 1]:
                    boundary_gap = 0 if ignore_gap_weights else int(weight[a - 1])
                    if boundary_gap <= cap:
                        for src_total, src_local, src_start, src_pe, src_pb, src_pr in (
                                (l1_total, l1_local, l1_start, l1_pe, l1_pb, l1_pr),
                                (l0_total, l0_local, l0_start, l0_pe, l0_pb, l0_pr)):
                            st = shift(src_total[a - 1], boundary_gap, _INF) + cc[0]
                            sl = shift(src_local[a - 1], boundary_gap, _INF) + cc[0]
                            block_merge(
                                b_total[0:1], st[None, :], b_local[0:1], sl[None, :],
                                b_pr[0:1], shift(src_pr[a - 1], boundary_gap, _RANK_MAX)[None, :],
                                b_pe[0:1], shift(src_pe[a - 1], boundary_gap, -1)[None, :],
                                b_pb[0:1], shift(src_pb[a - 1], boundary_gap, -1)[None, :],
                                b_start[0:1], shift(src_start[a - 1], boundary_gap, -1)[None, :])
                if width > 1:
                    b_total[1:] = l0_total[a:z] + cc[1:, None]
                    b_local[1:] = l0_local[a:z] + cc[1:, None]
                    b_start[1:] = l0_start[a:z]
                    b_pe[1:] = l0_pe[a:z]
                    b_pb[1:] = l0_pb[a:z]
                    b_pr[1:] = l0_pr[a:z]
                vals, source = _left_choice(b_total, cc, b_start)
                inclusive = np.cumsum(cc)[:, None]
                loc_vals = (np.take_along_axis(b_local, source, 0)
                            + inclusive - np.take_along_axis(inclusive, source, 0))
                fit = loc_vals <= max_value
                l1_total[cols] = np.where(fit, vals, _INF)
                l1_local[cols] = np.where(fit, loc_vals, _INF)
                l1_start[cols] = np.where(fit, np.take_along_axis(b_start, source, 0), -1)
                l1_pe[cols] = np.where(fit, np.take_along_axis(b_pe, source, 0), -1)
                l1_pb[cols] = np.where(fit, np.take_along_axis(b_pb, source, 0), -1)
                l1_pr[cols] = np.where(fit, np.take_along_axis(b_pr, source, 0), _RANK_MAX)
        else:
            # Build row-0 layer 1 by horizontal extension so that later rows
            # can take up/diagonal steps from a multi-column row-0 path,
            # including across crossable block boundaries.
            row0_cost = first_cost
            for a, z in zip(self.block_starts, self.block_ends):
                cols = np.arange(a, z + 1)
                width = len(cols)
                cc = row0_cost[cols]
                b_total = np.full((width, channels), _INF)
                b_local = np.full((width, channels), _INF)
                b_start = np.full((width, channels), -1, np.int32)
                b_pe = np.full((width, channels), -1, np.int32)
                b_pb = np.full((width, channels), -1, np.int32)
                b_pr = np.full((width, channels), _RANK_MAX, np.int64)
                boundary_gap = 0
                if a > 0 and crossable[a - 1]:
                    boundary_gap = 0 if ignore_gap_weights else int(weight[a - 1])
                    if boundary_gap <= cap:
                        for src in ((l1_total, l1_local, l1_start, l1_pe, l1_pb, l1_pr),
                                    (l0_total, l0_local, l0_start, l0_pe, l0_pb, l0_pr)):
                            st, sl, ss, spe, spb, sr = src
                            block_merge(
                                b_total[0:1],
                                shift(st[a - 1], boundary_gap, _INF)[None, :] + cc[0],
                                b_local[0:1],
                                shift(sl[a - 1], boundary_gap, _INF)[None, :] + cc[0],
                                b_pr[0:1],
                                shift(sr[a - 1], boundary_gap, _RANK_MAX)[None, :],
                                b_pe[0:1],
                                shift(spe[a - 1], boundary_gap, -1)[None, :],
                                b_pb[0:1],
                                shift(spb[a - 1], boundary_gap, -1)[None, :],
                                b_start[0:1],
                                shift(ss[a - 1], boundary_gap, -1)[None, :])
                if width > 1:
                    b_total[1:] = l0_total[a:z] + cc[1:, None]
                    b_local[1:] = l0_local[a:z] + cc[1:, None]
                    b_start[1:] = l0_start[a:z]
                    b_pe[1:] = l0_pe[a:z]
                    b_pb[1:] = l0_pb[a:z]
                    b_pr[1:] = l0_pr[a:z]
                vals, source = _left_choice(b_total, cc, b_start)
                inclusive = np.cumsum(cc)[:, None]
                loc_vals = (np.take_along_axis(b_local, source, 0)
                            + inclusive
                            - np.take_along_axis(inclusive, source, 0))
                fit = loc_vals <= max_value
                l1_total[cols] = np.where(fit, vals, _INF)
                l1_local[cols] = np.where(fit, loc_vals, _INF)
                l1_start[cols] = np.where(fit, np.take_along_axis(b_start, source, 0), -1)
                l1_pe[cols] = np.where(fit, np.take_along_axis(b_pe, source, 0), -1)
                l1_pb[cols] = np.where(fit, np.take_along_axis(b_pb, source, 0), -1)
                l1_pr[cols] = np.where(fit, np.take_along_axis(b_pr, source, 0), _RANK_MAX)

            for row in range(1, m):
                local_cost = (query[row] - self.series) ** 2
                n0_total = np.where(np.isfinite(l0_total),
                                    l0_total + local_cost[:, None], _INF)
                n0_local = np.where(np.isfinite(l0_local),
                                    l0_local + local_cost[:, None], _INF)
                n0_local[n0_local > max_value] = _INF
                n0_total[~np.isfinite(n0_local)] = _INF
                (n1_total, n1_local, n1_start, n1_pe, n1_pb,
                 n1_pr) = fresh()
                for a, z in zip(self.block_starts, self.block_ends):
                    cols = np.arange(a, z + 1)
                    width = len(cols)
                    cc = local_cost[cols]
                    b_total = np.full((width, channels), _INF)
                    b_local = np.full((width, channels), _INF)
                    b_start = np.full((width, channels), -1, np.int32)
                    b_pe = np.full((width, channels), -1, np.int32)
                    b_pb = np.full((width, channels), -1, np.int32)
                    b_pr = np.full((width, channels), _RANK_MAX, np.int64)
                    # Up from previous row layer 1.
                    block_merge(b_total, l1_total[cols], b_local, l1_local[cols],
                                b_pr, l1_pr[cols], b_pe, l1_pe[cols],
                                b_pb, l1_pb[cols], b_start, l1_start[cols])
                    # Diagonal.
                    d_total = np.full((width, channels), _INF)
                    d_local = np.full((width, channels), _INF)
                    d_start = np.full((width, channels), -1, np.int32)
                    d_pe = np.full((width, channels), -1, np.int32)
                    d_pb = np.full((width, channels), -1, np.int32)
                    d_pr = np.full((width, channels), _RANK_MAX, np.int64)
                    if width > 1:
                        for src in ((l1_total, l1_local, l1_start, l1_pe, l1_pb, l1_pr),
                                    (l0_total, l0_local, l0_start, l0_pe, l0_pb, l0_pr)):
                            st, sl, ss, spe, spb, sr = src
                            block_merge(d_total[1:], st[a:z], d_local[1:], sl[a:z],
                                        d_pr[1:], sr[a:z], d_pe[1:], spe[a:z],
                                        d_pb[1:], spb[a:z], d_start[1:], ss[a:z])
                    boundary_gap = 0
                    if a > 0 and crossable[a - 1]:
                        boundary_gap = 0 if ignore_gap_weights else int(weight[a - 1])
                        if boundary_gap <= cap:
                            for src in ((l1_total, l1_local, l1_start, l1_pe, l1_pb, l1_pr),
                                        (l0_total, l0_local, l0_start, l0_pe, l0_pb, l0_pr)):
                                st, sl, ss, spe, spb, sr = src
                                block_merge(
                                    d_total[0:1],
                                    shift(st[a - 1], boundary_gap, _INF)[None, :],
                                    d_local[0:1],
                                    shift(sl[a - 1], boundary_gap, _INF)[None, :],
                                    d_pr[0:1],
                                    shift(sr[a - 1], boundary_gap, _RANK_MAX)[None, :],
                                    d_pe[0:1],
                                    shift(spe[a - 1], boundary_gap, -1)[None, :],
                                    d_pb[0:1],
                                    shift(spb[a - 1], boundary_gap, -1)[None, :],
                                    d_start[0:1],
                                    shift(ss[a - 1], boundary_gap, -1)[None, :])
                    block_merge(b_total, d_total, b_local, d_local, b_pr, d_pr,
                                b_pe, d_pe, b_pb, d_pb, b_start, d_start)
                    b_total = b_total + cc[:, None]
                    b_local = b_local + cc[:, None]
                    # Horizontal from same row layer 0.
                    l_total = np.full((width, channels), _INF)
                    l_local = np.full((width, channels), _INF)
                    l_start = np.full((width, channels), -1, np.int32)
                    l_pe = np.full((width, channels), -1, np.int32)
                    l_pb = np.full((width, channels), -1, np.int32)
                    l_pr = np.full((width, channels), _RANK_MAX, np.int64)
                    if width > 1:
                        l_total[1:] = n0_total[a:z] + cc[1:, None]
                        l_local[1:] = n0_local[a:z] + cc[1:, None]
                        l_start[1:] = l0_start[a:z]
                        l_pe[1:] = l0_pe[a:z]
                        l_pb[1:] = l0_pb[a:z]
                        l_pr[1:] = l0_pr[a:z]
                    if a > 0 and crossable[a - 1] and boundary_gap <= cap:
                        l_total[0] = shift(n0_total[a - 1], boundary_gap, _INF) + cc[0]
                        l_local[0] = shift(n0_local[a - 1], boundary_gap, _INF) + cc[0]
                        l_start[0] = shift(l0_start[a - 1], boundary_gap, -1)
                        l_pe[0] = shift(l0_pe[a - 1], boundary_gap, -1)
                        l_pb[0] = shift(l0_pb[a - 1], boundary_gap, -1)
                        l_pr[0] = shift(l0_pr[a - 1], boundary_gap, _RANK_MAX)
                    block_merge(b_total, l_total, b_local, l_local, b_pr, l_pr,
                                b_pe, l_pe, b_pb, l_pb, b_start, l_start)
                    # Horizontal from same row layer 1 across boundary.
                    if a > 0 and crossable[a - 1] and boundary_gap <= cap:
                        cross_total = shift(n1_total[a - 1], boundary_gap, _INF) + cc[0]
                        cross_local = shift(n1_local[a - 1], boundary_gap, _INF) + cc[0]
                        block_merge(
                            b_total[0:1], cross_total[None, :],
                            b_local[0:1], cross_local[None, :],
                            b_pr[0:1],
                            shift(n1_pr[a - 1], boundary_gap, _RANK_MAX)[None, :],
                            b_pe[0:1],
                            shift(n1_pe[a - 1], boundary_gap, -1)[None, :],
                            b_pb[0:1],
                            shift(n1_pb[a - 1], boundary_gap, -1)[None, :],
                            b_start[0:1],
                            shift(n1_start[a - 1], boundary_gap, -1)[None, :])
                    vals, source = _left_choice(b_total, cc, b_start)
                    inclusive = np.cumsum(cc)[:, None]
                    loc_vals = (np.take_along_axis(b_local, source, 0)
                                + inclusive
                                - np.take_along_axis(inclusive, source, 0))
                    fit = loc_vals <= max_value
                    n1_total[cols] = np.where(fit, vals, _INF)
                    n1_local[cols] = np.where(fit, loc_vals, _INF)
                    n1_start[cols] = np.where(fit, np.take_along_axis(b_start, source, 0), -1)
                    n1_pe[cols] = np.where(fit, np.take_along_axis(b_pe, source, 0), -1)
                    n1_pb[cols] = np.where(fit, np.take_along_axis(b_pb, source, 0), -1)
                    n1_pr[cols] = np.where(fit, np.take_along_axis(b_pr, source, 0), _RANK_MAX)
                l0_total, l0_local = n0_total, n0_local
                l1_total, l1_local, l1_start, l1_pe, l1_pb, l1_pr = (
                    n1_total, n1_local, n1_start, n1_pe, n1_pb, n1_pr)

        end_grid = np.broadcast_to(np.arange(n, dtype=np.int64)[:, None],
                                   (n, channels)).copy()
        rank = self._rank_layer(l1_total, end_grid,
                                l1_start.astype(np.int64), l1_pr)
        return {"cost": l1_total, "start": l1_start,
                "parent_end": l1_pe, "parent_budget": l1_pb, "rank": rank}


    def _solve(self, cap, ignore_gap_weights=False):
        layers = []
        prev = None
        for k, query in enumerate(self.queries):
            if len(query) > self.n:
                return None
            seed = self._seed(prev, cap)
            layer = self._run_template(k, cap, seed, ignore_gap_weights)
            layers.append(layer)
            prev = layer
        return layers

    def _reconstruct(self, layers, end, channel):
        chosen = []
        cur_end, cur_channel = end, channel
        for k in range(len(layers) - 1, -1, -1):
            layer = layers[k]
            start = int(layer["start"][cur_end, cur_channel])
            parent_budget = int(layer["parent_budget"][cur_end, cur_channel])
            internal_gap = cur_channel - parent_budget
            chosen.append((start, cur_end, internal_gap))
            cur_end = int(layer["parent_end"][cur_end, cur_channel])
            cur_channel = parent_budget
        chosen.reverse()
        return chosen

    def _raise_failure(self, budget):
        feasible = self._solve(cap=0, ignore_gap_weights=True)
        if feasible is None or not np.isfinite(feasible[-1]["cost"]).any():
            raise JointSubsequenceNoMatch(
                "No placement of all templates exists in a single run that "
                "respects the per-fragment accumulated squared difference "
                "limits, the two-point minimum and the no-stop rule")
        min_budget = None
        total_missing = self.gap_archive.total_crossable_missing
        if 0 < total_missing <= MAX_DIAGNOSTIC_CHANNELS:
            diag = self._solve(total_missing)
            if diag is not None:
                # A channel is usable if some end is feasible at that exact
                # total budget; the first usable channel is the minimum budget.
                usable = np.isfinite(diag[-1]["cost"]).any(axis=0)
                finite_channels = np.flatnonzero(usable)
                if len(finite_channels):
                    min_budget = int(finite_channels[0])
        message = ("Valid placements exist but every placement needs more "
                   f"than {budget} missing points while the shared gap budget "
                   f"is {budget}")
        if min_budget is not None:
            message = ("Valid placements exist but every placement needs at "
                       f"least {min_budget} missing points while the shared "
                       f"gap budget is {budget}")
        raise JointSubsequenceGapBudgetExceeded(message, min_budget=min_budget)

    def _build_match(self, chosen):
        from .. import dtw as _dtw
        segments = []
        total_value = 0.0
        total_gap = 0
        for k, (start, end, internal_gap) in enumerate(chosen):
            fragment = self.series[start:end + 1]
            _, paths = _dtw.warping_paths(self.queries[k], fragment,
                                          penalty=0, use_c=False,
                                          keep_int_repr=True)
            path_pairs = _dtw.best_path(paths, penalty=0)
            value = float(paths[-1, -1])
            template_len = len(self.queries[k])
            matched = np.empty(template_len, dtype=np.int64)
            for template_i, local_j in path_pairs:
                matched[template_i] = self.sample_ids[start + local_j]
            segment = JointSubsequenceSegment(
                template_idx=k, value=value, start=start, end=end,
                gap=internal_gap,
                start_sample=int(self.sample_ids[start]),
                end_sample=int(self.sample_ids[end]),
                path=[int(v) for v in matched])
            segments.append(segment)
            total_value += value
            total_gap += internal_gap
        return JointSubsequenceMatch(segments, total_value, total_gap)


def joint_subsequence_alignment(queries, series, sample_ids=None, gaps=None,
                                max_values=None, max_gap=None,
                                gap_budget=None):
    """Find an ordered group of template fragments in one equipment run.

    Each template is matched head-to-tail against the observed readings using
    the regular DTW steps with the penalty set to zero and squared differences
    as inner distance; only observed points are used. The fragments of the
    ordered templates must all belong to the same run, occupy non-overlapping
    measured intervals in template order, and each contain at least two
    observed points.

    A gap between two consecutive observed samples is described by a record
    ``(sample_id_before, sample_id_after, kind)`` where ``kind`` is ``True``
    or ``'running'`` for a confirmed-running interruption, and ``False`` or
    ``'stop'`` for an actual stop. The number of missing points is derived
    from the original sample numbers (``after - before - 1``). A fragment may
    only cross a confirmed-running gap whose missing count is at most
    ``max_gap`` (equality is allowed); crossing a stop is never allowed.
    Unregistered boundaries with missing sample numbers are treated as stops.
    Only gaps crossed *inside* a fragment count against ``gap_budget``; gaps
    in the unused space between two fragments are ignored.

    The placement with the smallest sum of per-fragment accumulated squared
    differences is returned. Ties are broken by comparing, in template order,
    the original end sample numbers, and then the original start sample
    numbers, always preferring the earlier one.

    :param queries: Ordered list of one-dimensional templates.
    :param series: One-dimensional array of actual observed readings.
    :param sample_ids: Original sample numbers of the observed readings,
        strictly increasing. Defaults to ``0, 1, ...``.
    :param gaps: Iterable of ``(before, after, kind)`` boundary records.
    :param max_values: Per-template maximal accepted accumulated squared
        difference, equality is allowed.
    :param max_gap: Maximal number of missing points allowed for a single
        confirmed-running gap.
    :param gap_budget: Shared total number of missing points that may be
        crossed inside the fragments of the whole group.
    :return: :class:`JointSubsequenceMatch`
    :raises JointSubsequenceNoMatch: If no placement of all templates in a
        single run satisfies the per-fragment conditions.
    :raises JointSubsequenceGapBudgetExceeded: If such a placement exists but
        every placement exceeds the shared ``gap_budget``.
    """
    alignment = JointSubsequenceAlignment(
        queries, series, sample_ids=sample_ids, gaps=gaps,
        max_values=max_values, max_gap=max_gap, gap_budget=gap_budget)
    return alignment.align()
