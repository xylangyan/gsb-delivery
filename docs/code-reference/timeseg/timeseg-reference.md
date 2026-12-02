# Real-time interval segmentation

This module segments two irregular, interval-based chemical probes on the real
time line. It is independent of the sample-based estimators: observations are
half-open constant intervals, the two channels report on their own schedule and
cuts may fall in the middle of an observation.

An [`ObservationLedger`][ruptures.timeseg.ObservationLedger] keeps every reported
version. A backfill is a new observation filling an empty time; a correction
reuses an observation identifier to replace an older version (including its
start and end). `view_as_of(cutoff)` reconstructs the non-overlapping valid
intervals visible at a book cutoff, so the same ledger can be recomputed at
several cutoffs.

[`RealTimeSegmenter`][ruptures.timeseg.RealTimeSegmenter] enumerates every
complete combination of the requested number of cuts, keeps only those
satisfying every per-segment, per-channel minimum coverage, then minimizes the
coverage-weighted squared error with the earliest cut set as the tie-breaker.

## Ledger and observations

::: ruptures.timeseg.IntervalObservation
    rendering:
        show_root_heading: true

::: ruptures.timeseg.ObservationLedger
    rendering:
        show_root_heading: true

## Segmenter

::: ruptures.timeseg.RealTimeSegmenter
    rendering:
        show_root_heading: true
