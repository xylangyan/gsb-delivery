import math

import numpy as np
import pytest

from kneed.data_generator import DataGenerator as dg
from kneed.knee_locator import KneeLocator
from kneed.receipts import (
    CommonSettings,
    CurveSensitivityProfile,
    ReceiptConflict,
    ReceiptReviewer,
    SensitivityReceipt,
)


def _native(x, y, S, online, curve, direction, **kwargs):
    return KneeLocator(
        x, y, S=S, curve=curve, direction=direction, online=online, **kwargs
    )


def _scalar(value):
    if value is None:
        return None
    if isinstance(value, np.generic):
        return value.item()
    return value


def _receipt_kwargs(locator):
    return dict(
        knee=_scalar(locator.knee),
        norm_knee=_scalar(locator.norm_knee),
        knee_y=_scalar(locator.knee_y),
        norm_knee_y=_scalar(locator.norm_knee_y),
        all_knees=tuple(_scalar(v) for v in locator.all_knees),
        all_norm_knees=tuple(_scalar(v) for v in locator.all_norm_knees),
        all_knees_y=tuple(_scalar(v) for v in locator.all_knees_y),
        all_norm_knees_y=tuple(_scalar(v) for v in locator.all_norm_knees_y),
    )


def _sensitivity_grid(profile):
    boundaries = sorted(
        {c.critical_S for c in profile.candidates if not c.dead}
    )
    grid = {0.0, 0.5, 1.0, 2.0, 7.0, 13.3, 100.0}
    for boundary in boundaries:
        grid.add(boundary)
        grid.add(np.nextafter(boundary, -np.inf))
        grid.add(np.nextafter(boundary, np.inf))
    return sorted(s for s in grid if math.isfinite(s) and s >= 0)


CURVES = [
    ("figure2", dg.figure2, "concave", "increasing", {}),
    ("bumpy", dg.bumpy, "convex", "decreasing", {}),
    ("bumpy-poly", dg.bumpy, "convex", "decreasing",
     {"interp_method": "polynomial"}),
]


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("name,loader,curve,direction,kwargs", CURVES)
def test_profile_matches_native_exactly(name, loader, curve, direction, kwargs, online):
    x, y = loader()
    profile = CurveSensitivityProfile(
        x, y, curve=curve, direction=direction, **kwargs
    )
    for S in _sensitivity_grid(profile):
        locator = _native(x, y, S, online, curve, direction, **kwargs)
        scalar = profile.evaluate(S, online)
        assert scalar.knee == _scalar(locator.knee)
        assert scalar.norm_knee == _scalar(locator.norm_knee)
        assert scalar.knee_y == _scalar(locator.knee_y)
        assert scalar.norm_knee_y == _scalar(locator.norm_knee_y)

        full = profile.evaluate(S, online, include_trajectory=True)
        assert full.all_knees == tuple(_scalar(v) for v in locator.all_knees)
        assert full.all_knees_y == tuple(
            _scalar(v) for v in locator.all_knees_y
        )
        assert full.all_norm_knees == tuple(
            _scalar(v) for v in locator.all_norm_knees
        )


def test_profile_all_orientations_match_native():
    x, y = dg.bumpy()
    for curve, direction in [
        ("convex", "decreasing"),
        ("convex", "increasing"),
        ("concave", "increasing"),
        ("concave", "decreasing"),
    ]:
        profile = CurveSensitivityProfile(x, y, curve=curve, direction=direction)
        for online in (False, True):
            for S in (0.0, 1.0, 5.0):
                locator = _native(x, y, S, online, curve, direction)
                assert profile.evaluate(S, online).knee == _scalar(locator.knee)


def test_intervals_partition_the_whole_line_with_exact_edges():
    x, y = dg.bumpy()
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    for online in (False, True):
        intervals = profile.intervals(online)
        assert intervals[0].lo == 0.0 and intervals[0].lo_inclusive
        assert intervals[-1].hi is None
        # no gaps and no overlaps: every grid point lands in exactly one
        for S in _sensitivity_grid(profile):
            containing = [iv for iv in intervals if iv.contains(S)]
            assert len(containing) == 1
            interval = containing[0]
            assert interval.contains(interval.witness)
            assert (
                profile.evaluate(interval.witness, online).knee
                == interval.selection.knee
            )
        # open edge really excludes the boundary float
        for interval in intervals:
            if interval.hi is not None and not interval.hi_inclusive:
                assert not interval.contains(interval.hi)
            if not interval.lo_inclusive:
                assert not interval.contains(interval.lo)


def test_adjacent_floats_are_distinguished():
    x, y = dg.bumpy()
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    intervals = profile.intervals(False)
    # pick a finite internal boundary where the selected knee actually changes
    boundary = None
    for left, right in zip(intervals, intervals[1:]):
        if left.hi is not None and left.selection.knee != right.selection.knee:
            boundary = float(left.hi)
            break
    assert boundary is not None
    below = float(np.nextafter(boundary, -np.inf))
    above = float(np.nextafter(boundary, np.inf))

    native_below = _scalar(
        _native(x, y, below, False, "convex", "decreasing").knee
    )
    native_boundary = _scalar(
        _native(x, y, boundary, False, "convex", "decreasing").knee
    )
    native_above = _scalar(
        _native(x, y, above, False, "convex", "decreasing").knee
    )
    # exact boundary and both representable neighbours match the native rule
    assert profile.evaluate(boundary, False).knee == native_boundary
    assert profile.evaluate(below, False).knee == native_below
    assert profile.evaluate(above, False).knee == native_above
    # at least one adjacent float is a different usable value
    assert native_above != native_below or native_boundary != native_below
    # no interval silently contains a float on the wrong side of its edge
    for interval in intervals:
        if interval.hi == boundary and not interval.hi_inclusive:
            assert not interval.contains(boundary)


def test_endpoint_pressed_peak_is_flagged():
    x, y = dg.bumpy()
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    endpoint_candidates = [c for c in profile.candidates if c.at_endpoint]
    assert endpoint_candidates
    candidate = endpoint_candidates[0]
    j_lo, j_hi = candidate.window
    assert j_hi == profile.N - 1
    # the endpoint-reaching peak fires at low sensitivity
    assert profile.endpoint_pressed(0.0)
    receipt = SensitivityReceipt(
        "ep", online=True, S=0.0, **_receipt_kwargs(
            _native(x, y, 0.0, True, "convex", "decreasing")
        )
    )
    verdict = profile.validate_receipt(receipt)
    assert verdict.endpoint_pressed
    assert isinstance(verdict.boundary_pressed, bool)


def test_empty_region_has_no_knee():
    rng = np.random.default_rng(0)
    x = np.arange(400)
    y = np.cumsum(rng.normal(0, 1, 400)) + np.linspace(0, 40, 400)
    profile = CurveSensitivityProfile(x, y, curve="concave", direction="increasing")
    for online in (False, True):
        empty = profile.empty_regions(online)
        if empty:
            interval = empty[0]
            assert interval.is_empty_region
            assert interval.selection.knee is None
            assert profile.evaluate(interval.witness, online).knee is None


def test_receipt_validation_and_correction():
    np.random.seed(23)
    x = np.arange(1, 1001)
    y = np.sort(np.random.gamma(0.5, 1.0, 1000))[::-1]
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")

    good_locator = _native(x, y, 1.0, False, "convex", "decreasing")
    good = SensitivityReceipt("good", online=False, S=1.0,
                              **_receipt_kwargs(good_locator))
    verdict = profile.validate_receipt(good)
    assert verdict.valid
    assert verdict.intervals
    assert all(iv.contains(1.0) for iv in verdict.intervals)

    # a receipt whose announced knee cannot be produced on this curve
    bad = SensitivityReceipt("bad", online=False, S=1.0, knee=999, norm_knee=0.999)
    bad_verdict = profile.validate_receipt(bad)
    assert not bad_verdict.valid
    assert not bad_verdict.intervals
    assert bad_verdict.mismatches

    # correcting only that receipt makes the batch reconcile
    fixed_locator = _native(x, y, 1.0, False, "convex", "decreasing")
    fixed = SensitivityReceipt("bad", online=False, S=1.0,
                               **_receipt_kwargs(fixed_locator))
    reviewer = ReceiptReviewer.from_curve(
        x, y, [good, bad], curve="convex", direction="decreasing"
    )
    corrected = reviewer.corrected(fixed)
    report = corrected.report()
    assert report.invalid_receipt_ids == ()


def test_common_settings_share_one_native_result():
    np.random.seed(23)
    x = np.arange(1, 1001)
    y = np.sort(np.random.gamma(0.5, 1.0, 1000))[::-1]
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    receipts = [
        SensitivityReceipt(
            f"r{S}", online=True, S=float(S),
            **_receipt_kwargs(_native(x, y, S, True, "convex", "decreasing")),
        )
        for S in (1.0, 5.0, 50.0)
    ]
    report = profile.reconcile(receipts)
    assert report.invalid_receipt_ids == ()
    for settings in report.common_settings:
        assert isinstance(settings, CommonSettings)
        # every member of a usable group selects the same native knee
        for receipt_id in settings.receipt_ids:
            receipt = next(r for r in receipts if r.receipt_id == receipt_id)
            assert receipt.knee == settings.knee
        # the recorded sensitivity lies inside a declared common interval
        for receipt_id in settings.receipt_ids:
            receipt = next(r for r in receipts if r.receipt_id == receipt_id)
            assert settings.contains(receipt.S)


def test_conflict_is_explained_with_candidate_peaks():
    x, y = dg.bumpy()
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    witnesses = {}
    for interval in profile.intervals(True):
        witnesses.setdefault(interval.selection.knee, interval.witness)
    distinct = list(witnesses.items())[:2]
    receipts = [
        SensitivityReceipt(
            f"r{knee}", online=True, S=S,
            **_receipt_kwargs(_native(x, y, S, True, "convex", "decreasing")),
        )
        for knee, S in distinct
    ]
    conflict = profile.explain_conflict(receipts)
    assert isinstance(conflict, ReceiptConflict)
    assert conflict.candidates
    for candidate in conflict.candidates:
        assert candidate.critical_S is not None or candidate.dead
    assert set(conflict.receipt_ids) == {r.receipt_id for r in receipts}
    for receipt_id in conflict.receipt_ids:
        assert receipt_id in conflict.message
    # distinct requested knees cannot share one sensitivity
    assert len(set(conflict.requested.values())) > 1


def test_mixed_mode_is_a_conflict():
    x, y = dg.figure2()
    profile = CurveSensitivityProfile(x, y, curve="concave", direction="increasing")
    off = SensitivityReceipt(
        "off", online=False, S=1.0,
        **_receipt_kwargs(_native(x, y, 1.0, False, "concave", "increasing")),
    )
    on = SensitivityReceipt(
        "on", online=True, S=1.0,
        **_receipt_kwargs(_native(x, y, 1.0, True, "concave", "increasing")),
    )
    conflict = profile.explain_conflict([off, on])
    assert conflict is not None
    assert "modes" in conflict.message


def test_native_audit_reproduces_original_batch():
    x, y = dg.bumpy()
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    receipts = [
        SensitivityReceipt(
            f"r{int(online)}-{S}", online=online, S=float(S),
            **_receipt_kwargs(
                _native(x, y, S, online, "convex", "decreasing")
            ),
        )
        for online in (False, True)
        for S in (0.0, 1.0, 4.0, 30.0)
    ]
    reviewer = ReceiptReviewer.from_curve(
        x, y, receipts, curve="convex", direction="decreasing"
    )
    report = reviewer.report()
    revalidated = reviewer.full_revalidation()
    assert report.valid_receipt_ids == revalidated.valid_receipt_ids
    for verdict, audit in zip(report.verdicts, revalidated.verdicts):
        assert verdict.receipt.receipt_id == audit.receipt.receipt_id
        assert verdict.native_selection.knee == audit.native_selection.knee


def test_reviewer_rejects_duplicate_and_unknown_ids():
    x, y = dg.figure2()
    receipt = SensitivityReceipt(
        "r", online=False, S=1.0,
        **_receipt_kwargs(_native(x, y, 1.0, False, "concave", "increasing")),
    )
    reviewer = ReceiptReviewer.from_curve(
        x, y, [receipt], curve="concave", direction="increasing"
    )
    with pytest.raises(ValueError):
        reviewer.append(receipt)
    with pytest.raises(KeyError):
        reviewer.corrected(
            SensitivityReceipt("missing", online=False, S=1.0)
        )


def test_receipt_serialization_roundtrip():
    x, y = dg.bumpy()
    locator = _native(x, y, 2.0, True, "convex", "decreasing")
    receipt = SensitivityReceipt("r", online=True, S=2.0,
                                 **_receipt_kwargs(locator))
    restored = SensitivityReceipt.from_dict(receipt.to_dict())
    assert restored == receipt


def test_invalid_sensitivity_rejected():
    with pytest.raises(ValueError):
        SensitivityReceipt("r", online=False, S=-1.0)
    with pytest.raises(ValueError):
        SensitivityReceipt("r", online=False, S=math.inf)


def test_large_curve_memory_bound():
    rng = np.random.default_rng(1)
    n = 100_000
    x = np.arange(1, n + 1, dtype=np.float64)
    y = np.sort(rng.gamma(0.5, 1.0, n))[::-1]
    profile = CurveSensitivityProfile(x, y, curve="convex", direction="decreasing")
    profile.intervals(True)
    profile.intervals(False)
    assert profile.memory_bytes() < 96 * 2**20


def test_incremental_recheck_beats_full_batch_revalidation():
    rng = np.random.default_rng(2)
    n = 12_000
    x = np.arange(1, n + 1, dtype=np.float64)
    y = np.sort(rng.gamma(0.5, 1.0, n))[::-1]
    receipts = []
    for k, S in enumerate((0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0)):
        locator = _native(x, y, S, True, "convex", "decreasing")
        receipts.append(
            SensitivityReceipt(f"r{k}", online=True, S=float(S),
                               **_receipt_kwargs(locator))
        )
    reviewer = ReceiptReviewer.from_curve(
        x, y, receipts, curve="convex", direction="decreasing"
    )
    extra_locator = _native(x, y, 10.0, True, "convex", "decreasing")
    extra = SensitivityReceipt("extra", online=True, S=10.0,
                               **_receipt_kwargs(extra_locator))

    import time

    start = time.perf_counter()
    for _ in range(5):
        reviewer.recheck_appended(extra)
    incremental = (time.perf_counter() - start) / 5

    start = time.perf_counter()
    reviewer.full_revalidation()
    full_batch = time.perf_counter() - start

    assert full_batch > 4.0 * incremental
