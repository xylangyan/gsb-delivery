# Shift-handover report (`analyze_shift`)

## Description

The shift-handover report (交工况报告) answers a practical question: some
cells of the sampling table still wait for calibration offsets from the night
shift — **which cut positions can be finalized (写定) right now, and which
must wait for the supplementary measurements?**

The inputs are:

- a time-ordered sampling table (e.g. pressure and flow rate, one row per
  reading, one column per channel);
- the cells affected by calibration offsets, each with a multiplier (the
  completed reading is `base + multiplier * offset`; the same offset takes a
  single value across the whole table);
- the allowed cut positions, a fixed number of segments and a minimum number
  of samples per segment;
- a calibration sheet: one or more alternative gears (档), each giving a
  closed interval per offset and optional linear relations between offsets.
  Gears may leave gaps (断档) between them.

Candidate segmentations are scored by the sum, over channels, of squared
errors to the segment mean, and all of them are compared on the same
completed table. Because the scores are quadratic polynomials in the offsets,
the report covers the **whole** allowed range exactly — it is *not* obtained
by sampling a few offset assignments, so its conclusions can be signed off.

For every allowed cut position, the report concludes:

- `"decidable"`: the cut belongs to every optimal segmentation of every
  feasible offset assignment — it can be written down now;
- `"pending"`: the cut belongs to some but not all optimal segmentations.
  The report provides complete optimal segmentations with and without the
  cut, the offsets used and the exact, verifiable costs. When both kinds of
  optimal segmentations are tied under a single assignment, a side-by-side
  evidence is reported; otherwise the report states that the two outcomes
  only appear under different supplementary measurements;
- `"never_optimal"`: the cut never enters any optimal segmentation (such
  candidate points remain queryable).

An infeasible calibration sheet (`status == "no_feasible_offset"`) and an
impossible segmentation (`status == "not_segmentable"`) are reported
separately. Tables whose readings are already fully determined can still be
segmented the usual way with `ShiftReport.segment`.

## Usage

```python
from ruptures.shiftreport import (
    CalibrationGear,
    CalibrationSheet,
    OffsetEffect,
    analyze_shift,
)

# 8 pressure readings; the flow rate is always 10 above the pressure
pressure = [-100, -100, 0, 0, 2, 2, 4, 4]
samples = [[p, p + 10] for p in pressure]

# readings 5 and 6 (0-based rows 4 and 5) get the same offset t, both channels
effects = [OffsetEffect("t", row, channel, 1) for row in (4, 5) for channel in (0, 1)]

# first calibration sheet: t in [-1, -0.5] or [0.5, 1]
sheet = CalibrationSheet([
    CalibrationGear({"t": (-1, "-0.5")}),
    CalibrationGear({"t": ("0.5", 1)}),
])

report = analyze_shift(
    samples,
    effects,
    allowed_positions=[2, 4, 6],  # cuts allowed after readings 2, 4 and 6
    n_segments=3,
    min_size=2,
    calibration=sheet,
)

assert report.status == "ok"
assert report.decidable_positions() == [2]      # can be finalized now
assert report.pending_positions() == [4, 6]     # wait for the night shift

conclusion = report.conclusion(4)
assert not conclusion.same_assignment_possible  # needs different measurements
print(conclusion.evidence_with.segmentation,    # (2, 4), optimal at t = 1/2
      conclusion.evidence_with.offsets,
      conclusion.evidence_with.cost)            # exact cost 9/2
```

With a continuous sheet `t in [-1, 1]`, the two optimal segmentations tie at
`t = 0` and `report.conclusion(4).side_by_side` provides the parallel
evidence. Tightening the sheet to `t in [0.75, 1]` leaves positions 2 and 4
decidable while position 6 becomes `"never_optimal"`. Passing the older sheet
object again reproduces that version's conclusions and evidence.

## Notes

- Calibration numbers are compared exactly: strings and `Decimal` are parsed
  as exact decimals (`"0.1"` is exactly one tenth), floats as their exact
  binary value.
- Exact coverage requires the intervals and linear relations of each gear to
  pin all but one offset; otherwise an
  `UnsupportedCalibrationError` is raised.
- `ShiftReport.evaluate(bkps, offsets)` recomputes the exact cost of a
  segmentation, so every cost in the report can be double-checked.
