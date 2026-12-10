# Coastal Survey Inventory (`Geocoder::Survey`)

A locally replayable inventory for survey trips whose receipts only record
eight-way compass directions. Every bearing is reduced on this machine with
`Geocoder::Calculations`; no network service is contacted.

## Domain mapping

| Survey term | Code object |
| --- | --- |
| 回单 (receipt), eight-way bearing, optional 回望 (back-look) | `Geocoder::Survey::Receipt` |
| 日卷 (daily journal) | `Geocoder::Survey::Journal` |
| 设备代际, with its own bearing calibration | `Geocoder::Survey::Device` (`:linear` / `:spherical`) |
| 原发生候选 (origin registration candidates for one displayed point) | `Geocoder::Survey::Origin`, held in `OriginRegistry` |
| 同一趟行程, revisits and the closed loop (闭环) | `Geocoder::Survey::Route` |
| 大卷独立路线的历史结果, never re-reduced | `Geocoder::Survey::FrozenLedger` |
| 方位复算台 | `Geocoder::Survey::BearingOffice` |
| 盘点结果, witnesses and pre-correction reports | `Geocoder::Survey::Audit`, `AuditReport`, `Witness` |
| 地点更正 | `Geocoder::Survey::Correction`, applied via `Dossier#apply_correction` |
| 可重放档案 | `Geocoder::Survey::Dossier` |

## What the audit proves

1. Each receipt's octant is recomputed for every device and every pair of
   origin registrations of its endpoint places.
2. Backtracking searches for trip-wide stories that use **one device for the
   whole trip** and keep every registration chosen for one place at the
   **identical displayed coordinate**. Registrations sharing coordinates
   (e.g. `B1` and `B3` in the fixture) are both retained as usable origins.
3. When no joint story exists, a greedy minimal unsat core names the smallest
   set of receipts that cannot hold together, with every recomputed road
   segment quoted as the witness. When the route is a closed loop the loop is
   retained on the witness.
4. Frozen ledger legs are checked against history but never re-reduced.
5. A correction returns a new dossier; old registrations and the
   pre-correction report remain available for comparison. A receipt can be
   reopened and re-reduced under the exact device calibration that confirmed
   it (`Dossier#reopen`).

## Replaying

```sh
# native replay, full JSON report
ruby bin/survey_audit test/fixtures/survey/coastal_dossier.json

# apply every later correction and keep all reports in one JSON file
ruby bin/survey_audit test/fixtures/survey/coastal_dossier.json \
  --apply-corrections --save report.json

# worked example with narrative output
ruby -Ilib examples/survey_replay.rb

# rake tasks (need the full development Gemfile)
rake survey:audit[test/fixtures/survey/coastal_dossier.json]
rake survey:replay[test/fixtures/survey/coastal_dossier.json]
```

Tests live in `test/unit/survey_test.rb` and run with
`ruby -Itest test/unit/survey_test.rb`.

## Fixture narrative (`test/fixtures/survey/coastal_dossier.json`)

- Crossing the date line, the linear device prints `W` and the spherical
  device prints `E` for the same pair of points.
- Each of the three journals is explainable on its own, but no single device
  explains the whole trip: receipt `r6` only holds under the linear device
  while `r3` only holds under the spherical device. The witness names exactly
  those two receipts and retains the closed loop.
- Receipt `r5` is frozen from an independent large roll: its historical
  result stands and is not recomputed.
- The 1889 correction adds origin `D2`; replaying then yields one complete
  spherical explanation, while the infeasible pre-correction report stays on
  file.
