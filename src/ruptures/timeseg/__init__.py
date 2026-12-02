r"""Real-time segmentation of irregular, interval-based chemical probes.

This module complements the sample-based estimators in
[`ruptures.detection`][ruptures.detection]. It segments a time range using the
*real time line* rather than equidistant sample indices. It is designed for two
independently reported probes whose readings are piecewise-constant, half-open
``[start, end)`` intervals.

The data model handles an accounting ("book") workflow:

* a channel reports *observations*, each a half-open constant interval;
* a *backfill* (补报) is simply a new observation filling a time that previously
  had no valid reading;
* a *correction* (更正) replaces a whole previous version of an observation,
  referenced by its identifier, including its start and end time;
* at any *book cutoff* only the newest version of each observation that has been
  received by then is visible, and the visible valid intervals of a channel are
  guaranteed not to overlap.

Given a whole time range, a set of admissible cut seconds, an exact number of
cuts and a per-segment, per-channel minimum valid coverage, the segmenter
enumerates every complete way of placing the cuts (a cut may fall in the middle
of an observation) and selects, among those that satisfy *all* coverage
constraints, the one with the lowest coverage-weighted squared error. Ties are
broken by the earliest set of cut points.

Costs are computed only on the time actually intersected by a segment: missing
readings are ignored while measured values of zero still contribute.
"""

from itertools import combinations
from typing import Optional, Union

from ruptures.exceptions import CoverageGap, NotEnoughCandidates

Number = Union[int, float]


class IntervalObservation:
    """One reported version of a half-open, piecewise-constant observation.

    Multiple versions may share the same ``obs_id``: the latest version received
    by a given book cutoff replaces the previous one entirely, including its
    ``start`` and ``end``.

    Attributes:
        obs_id (int): identifier of the observation this is a version of.
        start (float): inclusive start time, in seconds.
        end (float): exclusive end time, in seconds.
        value (float): constant measured value on ``[start, end)``.
        received_at (float): book time at which this version was received.
        channel (int): index of the reporting channel (0 or 1).
    """

    __slots__ = ("obs_id", "start", "end", "value", "received_at", "channel")

    def __init__(
        self,
        obs_id: int,
        start: Number,
        end: Number,
        value: Number,
        received_at: Number,
        channel: int,
    ) -> None:
        if end <= start:
            raise ValueError(
                "Observation {} must be a non-empty half-open interval "
                "(start={}, end={}).".format(obs_id, start, end)
            )
        self.obs_id = int(obs_id)
        self.start = float(start)
        self.end = float(end)
        self.value = float(value)
        self.received_at = float(received_at)
        self.channel = int(channel)

    def __repr__(self) -> str:
        return (
            "IntervalObservation(obs_id={}, [{:.3g}, {:.3g}), "
            "value={:.3g}, received_at={:.3g}, channel={})".format(
                self.obs_id,
                self.start,
                self.end,
                self.value,
                self.received_at,
                self.channel,
            )
        )


class ObservationLedger:
    """Append-only book of every reported observation version.

    The ledger never mutates a stored version. A historical book cutoff is
    reconstructed with [`view_as_of`][ruptures.timeseg.ObservationLedger.view_as_of],
    which keeps only the newest version of each identifier that had been
    received by that cutoff.
    """

    def __init__(self, n_channels: int = 2) -> None:
        if n_channels < 1:
            raise ValueError("n_channels must be a positive integer.")
        self.n_channels = int(n_channels)
        self._versions: list[IntervalObservation] = []

    def add(
        self,
        obs_id: int,
        start: Number,
        end: Number,
        value: Number,
        received_at: Number,
        channel: int,
    ) -> IntervalObservation:
        """Record one observation version.

        A new ``obs_id`` is a first report (a backfill if it fills a previously
        empty time). Reusing an ``obs_id`` registers a correction of the older
        version.

        Args:
            obs_id (int): observation identifier; reused for corrected versions.
            start (float): inclusive start time, in seconds.
            end (float): exclusive end time, in seconds.
            value (float): constant value on ``[start, end)``.
            received_at (float): book time at which this version was received.
            channel (int): index of the reporting channel.

        Returns:
            IntervalObservation: the stored observation version.
        """
        if not 0 <= int(channel) < self.n_channels:
            raise ValueError(
                "channel must be in [0, {}), got {}.".format(
                    self.n_channels, channel
                )
            )
        observation = IntervalObservation(
            obs_id=obs_id,
            start=start,
            end=end,
            value=value,
            received_at=received_at,
            channel=channel,
        )
        self._versions.append(observation)
        return observation

    def view_as_of(self, cutoff: Number) -> list[list[IntervalObservation]]:
        """Return the non-overlapping valid intervals visible at ``cutoff``.

        For every identifier, only the newest version whose ``received_at`` is
        not later than the cutoff is kept. The surviving intervals of each
        channel are sorted by start time and clipped to the half-open form.

        Args:
            cutoff (float): book cutoff time.

        Returns:
            list[list[IntervalObservation]]: one sorted list of valid intervals
            per channel.

        Raises:
            ValueError: if the surviving intervals of a channel overlap.
        """
        latest: dict[tuple[int, int], IntervalObservation] = {}
        for observation in self._versions:
            if observation.received_at > cutoff:
                continue
            key = (observation.channel, observation.obs_id)
            previous = latest.get(key)
            if previous is None or observation.received_at >= previous.received_at:
                latest[key] = observation

        channels: list[list[IntervalObservation]] = [
            [] for _ in range(self.n_channels)
        ]
        for observation in latest.values():
            channels[observation.channel].append(observation)

        for channel, intervals in enumerate(channels):
            intervals.sort(key=lambda obs: (obs.start, obs.end))
            for earlier, later in zip(intervals, intervals[1:]):
                if later.start < earlier.end:
                    raise ValueError(
                        "Valid intervals of channel {} overlap as of cutoff "
                        "{}: [{}, {}) and [{}, {}).".format(
                            channel,
                            cutoff,
                            earlier.start,
                            earlier.end,
                            later.start,
                            later.end,
                        )
                    )
        return channels


def _intersect(
    start: Number,
    end: Number,
    intervals: list[IntervalObservation],
) -> list[tuple[IntervalObservation, float, float]]:
    """Intersect a half-open segment with sorted non-overlapping intervals."""
    if not intervals:
        return []
    # binary search for the first interval that could reach ``start``
    low, high = 0, len(intervals)
    while low < high:
        middle = (low + high) // 2
        if intervals[middle].end <= start:
            low = middle + 1
        else:
            high = middle

    pieces: list[tuple[IntervalObservation, float, float]] = []
    for index in range(low, len(intervals)):
        observation = intervals[index]
        if observation.start >= end:
            break
        overlap_start = max(start, observation.start)
        overlap_end = min(end, observation.end)
        if overlap_end > overlap_start:
            pieces.append((observation, overlap_start, overlap_end))
    return pieces


def _segment_stats(
    start: Number,
    end: Number,
    intervals: list[IntervalObservation],
) -> dict:
    """Coverage-weighted mean and squared error of a segment for one channel.

    Only the time actually intersected by valid intervals contributes; gaps
    (missing readings) are simply absent from the sums. A measured value of
    zero is treated like any other value.

    Returns:
        dict: keys ``coverage``, ``mean`` (``None`` if there is no coverage),
        ``sse``, and ``pieces`` (list of
        ``(observation, overlap_start, overlap_end, duration)``).
    """
    pieces = _intersect(start, end, intervals)
    coverage = 0.0
    weighted_sum = 0.0
    weighted_squares = 0.0
    detailed: list[tuple[IntervalObservation, float, float, float]] = []
    for observation, overlap_start, overlap_end in pieces:
        duration = overlap_end - overlap_start
        coverage += duration
        weighted_sum += duration * observation.value
        weighted_squares += duration * observation.value * observation.value
        detailed.append((observation, overlap_start, overlap_end, duration))

    if coverage <= 0.0:
        mean: Optional[float] = None
        sse = 0.0
    else:
        mean = weighted_sum / coverage
        # sum_i w_i (x_i - mean)^2 = sum_i w_i x_i^2 - W mean^2
        sse = weighted_squares - coverage * mean * mean
        if sse < 0.0:  # guard against floating-point noise
            sse = 0.0
    return {
        "coverage": coverage,
        "mean": mean,
        "sse": sse,
        "pieces": detailed,
    }


class RealTimeSegmenter:
    """Exact segmentation of two irregular, interval-based probes in real time.

    The segmenter works from an
    [`ObservationLedger`][ruptures.timeseg.ObservationLedger] evaluated at a
    book cutoff, so the same ledger can be recomputed at several cutoffs to
    reproduce what was knowable at each book closing.

    The selection rule is, in order:

    1. every segment of every channel must reach its minimum valid coverage
       (missing readings do not count, measured zeros do);
    2. among the segmentations that use *exactly* the requested number of cuts
       and satisfy every coverage constraint, keep the lowest total weighted
       squared error;
    3. on equal cost, keep the lexicographically earliest set of cut points.
    """

    def __init__(
        self,
        ledger: ObservationLedger,
        time_range: tuple[Number, Number],
        cut_seconds: list[Number],
        n_cuts: int,
        min_coverage: Union[Number, list[Number], dict[int, Number]],
    ) -> None:
        """Configure a real-time segmentation problem.

        Args:
            ledger (ObservationLedger): book of all reported versions.
            time_range (tuple[float, float]): whole ``[start, end)`` range to
                segment, in seconds.
            cut_seconds (list[float]): admissible cut times; each must lie
                strictly inside ``time_range``.
            n_cuts (int): exact number of cuts to place.
            min_coverage: minimum valid seconds required in every segment of
                every channel. A scalar applies to both channels; a sequence or
                ``{channel: seconds}`` mapping sets a per-channel requirement.
        """
        range_start, range_end = time_range
        if range_end <= range_start:
            raise ValueError("time_range must be a non-empty half-open interval.")
        self.range_start = float(range_start)
        self.range_end = float(range_end)

        candidates = sorted({float(second) for second in cut_seconds})
        for second in candidates:
            if not (self.range_start < second < self.range_end):
                raise ValueError(
                    "Candidate cut {} is not strictly inside the time range "
                    "[{}, {}).".format(second, self.range_start, self.range_end)
                )
        self.candidates = candidates

        if n_cuts < 0:
            raise ValueError("n_cuts must be non-negative.")
        self.n_cuts = int(n_cuts)

        if self.n_cuts > len(self.candidates):
            raise NotEnoughCandidates(
                "Need {} cut(s) but only {} admissible candidate time(s) are "
                "available.".format(self.n_cuts, len(self.candidates))
            )

        self.n_channels = ledger.n_channels
        if isinstance(min_coverage, dict):
            requirements = [0.0] * self.n_channels
            for channel, seconds in min_coverage.items():
                requirements[int(channel)] = float(seconds)
        elif isinstance(min_coverage, (list, tuple)):
            if len(min_coverage) != self.n_channels:
                raise ValueError(
                    "min_coverage has {} entries for {} channels.".format(
                        len(min_coverage), self.n_channels
                    )
                )
            requirements = [float(seconds) for seconds in min_coverage]
        else:
            requirements = [float(min_coverage)] * self.n_channels
        if any(seconds < 0 for seconds in requirements):
            raise ValueError("min_coverage must be non-negative.")
        self.min_coverage = requirements
        self.ledger = ledger

    def _bounds(self, cuts: tuple[float, ...]) -> list[tuple[float, float]]:
        boundaries = [self.range_start, *cuts, self.range_end]
        return list(zip(boundaries[:-1], boundaries[1:]))

    def _evaluate(
        self,
        cuts: tuple[float, ...],
        channels: list[list[IntervalObservation]],
    ) -> dict:
        """Compute coverage gaps, cost and per-segment detail for one cut set."""
        segments = self._bounds(cuts)
        total_sse = 0.0
        gaps: list[dict] = []
        segment_report: list[dict] = []

        for segment_index, (seg_start, seg_end) in enumerate(segments):
            channel_report = []
            for channel, intervals in enumerate(channels):
                stats = _segment_stats(seg_start, seg_end, intervals)
                total_sse += stats["sse"]
                shortfall = (
                    self.min_coverage[channel] - stats["coverage"]
                )
                if shortfall > 0.0:
                    gaps.append(
                        {
                            "segment": segment_index,
                            "segment_range": [seg_start, seg_end],
                            "channel": channel,
                            "coverage": stats["coverage"],
                            "required": self.min_coverage[channel],
                            "missing": shortfall,
                        }
                    )
                channel_report.append(
                    {
                        "coverage": stats["coverage"],
                        "mean": stats["mean"],
                        "sse": stats["sse"],
                        "observations": [
                            {
                                "obs_id": piece[0].obs_id,
                                "start": piece[1],
                                "end": piece[2],
                                "seconds": piece[3],
                                "value": piece[0].value,
                            }
                            for piece in stats["pieces"]
                        ],
                    }
                )
            segment_report.append(
                {
                    "segment": segment_index,
                    "range": [seg_start, seg_end],
                    "channels": channel_report,
                }
            )

        return {
            "cuts": list(cuts),
            "feasible": not gaps,
            "gaps": gaps,
            "total_sse": total_sse,
            "segments": segment_report,
        }

    def fit_predict(self, cutoff: Number) -> dict:
        """Solve the segmentation on the book visible at ``cutoff``.

        Every complete combination of exactly ``n_cuts`` candidate times is
        evaluated. The feasible combination with the smallest total squared
        error wins; ties go to the lexicographically earliest cut set.

        Args:
            cutoff (float): book cutoff time; only versions received by then are
                visible.

        Returns:
            dict: ``cuts`` (list[float]), ``boundaries`` (list[float], including
            the range ends), ``total_sse`` (float) and ``segments``, each with
            per-channel coverage, mean, squared error and the exact observation
            slices (identifier, intersected ``[start, end)`` and seconds) used.

        Raises:
            NotEnoughCandidates: if fewer candidate times than required cuts
                exist (checked at construction).
            CoverageGap: if every complete cut combination leaves some segment
                of some channel under its minimum coverage. The exception's
                ``samples`` attribute holds review examples.
        """
        channels = self.ledger.view_as_of(cutoff)
        combinations_iter = combinations(self.candidates, self.n_cuts)

        best: Optional[dict] = None
        gap_samples: list[dict] = []
        n_combinations = 0

        for cuts in combinations_iter:
            n_combinations += 1
            result = self._evaluate(cuts, channels)
            if not result["feasible"]:
                # Keep the most informative (least broken) examples first.
                sample = {
                    "cuts": result["cuts"],
                    "gaps": result["gaps"],
                    "n_gaps": len(result["gaps"]),
                }
                gap_samples.append(sample)
                continue

            if best is None or result["total_sse"] < best["total_sse"]:
                best = result
            # ``combinations`` yields cut tuples in lexicographic order, so on an
            # equal cost the first (earliest) feasible combination is retained.

        if best is None:
            gap_samples.sort(key=lambda sample: (sample["n_gaps"], sample["cuts"]))
            review_samples = gap_samples[:3]
            raise CoverageGap(
                "All {} complete combination(s) of {} cut(s) leave a coverage "
                "gap; {} review sample(s) attached.".format(
                    n_combinations, self.n_cuts, len(review_samples)
                ),
                samples=review_samples,
                n_combinations=n_combinations,
            )

        return {
            "cuts": best["cuts"],
            "boundaries": [self.range_start, *best["cuts"], self.range_end],
            "total_sse": best["total_sse"],
            "segments": best["segments"],
        }
