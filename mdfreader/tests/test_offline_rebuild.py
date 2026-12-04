"""Tests for the offline CC type-6 panel reconstruction (GSB1109).

The worked numbers in the first tests are the exact short example from the
task brief; later tests cover the two-channel shared-offset contradiction,
the fixed mdfreader boundary semantics, reset/invalid handling, late joint
opinions, alias/export surface, scale (interval-only) behaviour and a small
brute-force cross-check of the interval solver.
"""

import itertools
import random
import time

import numpy as np

import mdfreader
import mdfreader.reconstruction as reconstruction_alias
import mdfreader.rebuild as rebuild_alias
from mdfreader.offline_rebuild import (
    INT32_MAX,
    INT32_MIN,
    ChannelSpec,
    ClockSegment,
    IntervalConversionTable,
    OfflineReconstruction,
    RebuildSpec,
    ReviewItem,
    build_worked_example,
    main,
    solve,
    two_channel_worked_example,
    verify_witness,
)
from mdfreader.mdf4reader import _value_range_to_value_table_conversion


ROWS = [(0, 1, 10), (1, 2, 20)]
DEFAULT = 30


def int_table(dtype=np.int32):
    return IntervalConversionTable(ROWS, DEFAULT, input_dtype=dtype, name="int")


def float_table(dtype=np.float64):
    return IntervalConversionTable(ROWS, DEFAULT, input_dtype=dtype, name="float")


def _three_seat_spec(*, review=True, records=(10, 10, 20), offsets=(0, 1),
                     rise=1, fall=1, resets=(), code_range=(0, 2)):
    channel = ChannelSpec(
        "ADC1", code_low=code_range[0], code_high=code_range[1],
        rise_max=rise, fall_max=fall, resets=resets,
    )
    segment = ClockSegment("clock-A", offsets=list(offsets))
    items = [
        ReviewItem("ADC1", "clock-A", 0, 10, item_id="spot-10")
    ] if review else []
    return RebuildSpec(
        seats=3,
        channels=[channel],
        int_table=int_table(),
        review_table=float_table(),
        integer_records={"ADC1": list(records)},
        review_items=items,
        segments=[segment],
    )


# ---------------------------------------------------------------------------
# The brief's exact three-seat example
# ---------------------------------------------------------------------------


def test_native_type6_boundary_semantics_match_fixed_mdfreader():
    cc_val = [0, 1, 10, 1, 2, 20, 30]
    int_out = _value_range_to_value_table_conversion(
        np.array([0, 1, 2], dtype=np.int32), list(cc_val)
    )
    float_out = _value_range_to_value_table_conversion(
        np.array([0.0, 1.0, 2.0], dtype=np.float64), list(cc_val)
    )
    assert int_out.tolist() == [10, 10, 20]      # closed [0,1] owns x=1 first
    assert float_out.tolist() == [10.0, 20.0, 30.0]  # half-open [1,2): x=1 -> 20, x=2 default


def test_inverse_sets_respect_dtype_boundaries_and_order():
    it = int_table()
    ft = float_table()
    assert it.inverse(10).intervals == ((0, 1),)   # integer closed row 0
    assert it.inverse(20).intervals == ((2, 2),)  # x=1 shadowed by first row
    assert ft.inverse(10).intervals == ((0, 0),)   # float half-open excludes 1
    assert ft.inverse(20).intervals == ((1, 1),)   # [1,2) contains 1 only
    # Default owns every integer code outside the union of row ranges.
    assert it.inverse(30).intervals == (
        (INT32_MIN, -1), (3, INT32_MAX),
    )
    assert ft.inverse(30).contains(2)              # x=2 misses both half-open rows
    assert not ft.inverse(30).contains(1)


def test_before_review_intervals_are_exactly_as_brief():
    result = solve(_three_seat_spec(review=False))
    assert result.ok
    assert result.interval_at("ADC1", 0).intervals == ((0, 1),)
    assert result.interval_at("ADC1", 1).intervals == ((1, 1),)
    assert result.interval_at("ADC1", 2).intervals == ((2, 2),)


def test_after_review_it_lands_on_first_beat_and_codes_are_0_1_2():
    spec = _three_seat_spec(review=True)
    result = solve(spec)
    assert result.ok
    assert result.feasible_offsets == {"clock-A": [0]}
    expected = [[(0, 0)], [(1, 1)], [(2, 2)]]
    for seat, parts in enumerate(expected):
        assert result.interval_at("ADC1", seat).intervals == tuple(parts)

    outcome = result.witness(channel="ADC1", seat=0, code=0, offsets={"clock-A": 0})
    assert outcome.ok, outcome.reason
    witness = outcome.witness
    assert witness.codes["ADC1"].tolist() == [0, 1, 2]
    assert witness.offsets == {"clock-A": 0}
    assert witness.placements[0].canonical_seat == 0


def test_witness_walks_native_type6_repair_position_and_resets():
    spec = build_worked_example(with_review=True)[0]
    result = solve(spec)
    outcome = result.witness(channel="ADC1", seat=0, code=0, offsets={"clock-A": 0})
    assert outcome.ok, outcome.reason
    witness = outcome.witness

    report = verify_witness(witness, spec)
    assert report.ok, "\n".join(str(c) for c in report.checks if not c.ok)
    assert report.native_integer["ADC1"].tolist() == [10, 10, 20]
    assert report.native_review["ADC1"].tolist() == [10.0, 20.0, 30.0]
    assert all(c.ok for c in report.checks)

    # Direct native re-pair of the delivered codes through both registered tables.
    int_repaired = spec.int_table.native_convert(witness.codes["ADC1"])
    rev_repaired = spec.review_table.native_convert(witness.codes["ADC1"])
    assert int_repaired.tolist() == [10, 10, 20]
    assert rev_repaired[witness.placements[0].canonical_seat] == 10


def test_impossible_code_or_offset_is_reported_explicitly():
    result = solve(_three_seat_spec(review=True))
    bad_code = result.witness(channel="ADC1", seat=0, code=1, offsets={"clock-A": 0})
    assert not bad_code.ok
    assert "outside the feasible projection" in bad_code.reason

    bad_offset = result.witness(offsets={"clock-A": 1})
    assert not bad_offset.ok
    assert "not jointly feasible" in bad_offset.reason or "no configuration" in bad_offset.reason

    combo = result.witness(channel="ADC1", seat=0, code=0, offsets={"clock-A": 1})
    assert not combo.ok
    assert combo.witness is None


# ---------------------------------------------------------------------------
# Two channels sharing one segment offset
# ---------------------------------------------------------------------------


def test_two_channels_report_no_common_offset():
    spec = two_channel_worked_example()
    result = solve(spec)
    assert not result.ok
    assert result.feasible_offsets == {"clock-A": []}
    assert result.channel_feasible_offsets["ADC1"]["clock-A"] == [0]
    assert result.channel_feasible_offsets["ADC2"]["clock-A"] == [1]
    diagnostics = "\n".join(result.diagnostics())
    assert "no common offset" in diagnostics
    assert "ADC1" in diagnostics and "ADC2" in diagnostics

    for requested in ({"clock-A": 0}, {"clock-A": 1}):
        outcome = result.witness(offsets=requested)
        assert not outcome.ok
        assert outcome.witness is None
        assert outcome.reason


def test_each_channel_alone_is_feasible_but_joint_is_not():
    """The brief's warning: per-channel picks must not be combined into a witness."""
    spec = two_channel_worked_example()
    adc1_only = RebuildSpec(
        seats=3, channels=[spec.channels[0]], int_table=spec.int_table,
        review_table=spec.review_table,
        integer_records={"ADC1": [10, 10, 20]},
        review_items=[spec.review_items[0]], segments=spec.segments,
    )
    adc2_only = RebuildSpec(
        seats=3, channels=[spec.channels[1]], int_table=spec.int_table,
        review_table=spec.review_table,
        integer_records={"ADC2": [20, 10, 10]},
        review_items=[spec.review_items[1]], segments=spec.segments,
    )
    assert solve(adc1_only).feasible_offsets == {"clock-A": [0]}
    assert solve(adc2_only).feasible_offsets == {"clock-A": [1]}
    assert not solve(spec).ok


# ---------------------------------------------------------------------------
# Resets and invalid items
# ---------------------------------------------------------------------------


def test_reset_point_allows_the_registered_jump_and_verification_checks_it():
    # Table maps code 0 -> 10 and code 10 -> 20 (integer closed).
    table = IntervalConversionTable([(0, 0, 10), (10, 10, 20)], default=30,
                                    input_dtype=np.int32)
    spec_no_reset = RebuildSpec(
        seats=3,
        channels=[ChannelSpec("CH", code_low=0, code_high=10, rise_max=1, fall_max=1)],
        int_table=table, review_table=float_table(),
        integer_records={"CH": [10, 10, 20]},
        segments=[ClockSegment("s", [0])],
    )
    assert not solve(spec_no_reset).ok  # jump 0 -> 10 between seats 1 and 2

    spec_reset = RebuildSpec(
        seats=3,
        channels=[ChannelSpec("CH", code_low=0, code_high=10, rise_max=1,
                              fall_max=1, resets=[2])],
        int_table=table, review_table=float_table(),
        integer_records={"CH": [10, None, 20]},  # middle item invalid, still a seat
        segments=[ClockSegment("s", [0])],
    )
    result = solve(spec_reset)
    assert result.ok
    outcome = result.witness(channel="CH", seat=0, code=0, offsets={"s": 0})
    assert outcome.ok, outcome.reason
    codes = outcome.witness.codes["CH"].tolist()
    assert codes == [0, 0, 10]  # invalid middle seat keeps continuity (0 -> 0)
    report = outcome.witness.verify(spec_reset)
    assert report.ok, "\n".join(str(c) for c in report.checks if not c.ok)
    continuity = next(c for c in report.checks if c.name == "continuity:CH")
    assert "1 reset edge(s) exempt" in continuity.detail
    occupancy = next(c for c in report.checks if c.name == "invalid_occupancy:CH")
    assert occupancy.ok


def test_invalid_review_item_does_not_restrict_offset():
    spec = _three_seat_spec(review=True)
    spec.review_items[0].value = None
    result = solve(spec)
    assert result.ok
    # With no valid review constraint both wiring offsets remain feasible.
    assert result.feasible_offsets == {"clock-A": [0, 1]}


# ---------------------------------------------------------------------------
# Late / additional opinions must be re-solved jointly
# ---------------------------------------------------------------------------


def test_two_late_opinions_each_feasible_alone_but_not_together():
    def build(extra=()):
        builder = OfflineReconstruction(3, int_table(), float_table(), name="late")
        builder.add_channel("ADC1", code_range=(0, 2), rise_max=1, fall_max=1)
        builder.set_integer_panel("ADC1", [10, 10, 20])
        builder.add_segment("clock-A", [0, 1])
        builder.add_review("ADC1", "clock-A", 0, 10, item_id="op-A")
        for item in extra:
            builder.add_review("ADC1", "clock-A", 0, item, item_id=f"op-{item}")
        return builder

    # Opinion B alone: float value 20 inverts to code 1; both placements viable.
    builder_b_only = OfflineReconstruction(3, int_table(), float_table())
    builder_b_only.add_channel("ADC1", code_range=(0, 2), rise_max=1, fall_max=1)
    builder_b_only.set_integer_panel("ADC1", [10, 10, 20])
    builder_b_only.add_segment("clock-A", [0, 1])
    builder_b_only.add_review("ADC1", "clock-A", 0, 20, item_id="op-B")
    assert builder_b_only.solve().ok

    # A alone yields the unique (0,1,2) / offset 0 result.
    result_a = build().solve()
    assert result_a.ok and result_a.feasible_offsets == {"clock-A": [0]}

    # Adding B on top of the accumulated A records triggers a full re-solve:
    # A pins seat0 code 0 (float 10), B pins seat0 code 1 (float 20) under d=0;
    # d=1 was already killed by A's continuity to seat2. Jointly impossible.
    joint = build(extra=(20,)).solve()
    assert not joint.ok
    assert joint.feasible_offsets == {"clock-A": []}
    outcome = joint.witness()
    assert not outcome.ok and outcome.reason


def test_late_table_swap_realigns_everything():
    builder = OfflineReconstruction(3, int_table(), float_table())
    builder.add_channel("ADC1", code_range=(0, 2), rise_max=1, fall_max=1)
    builder.set_integer_panel("ADC1", [10, 10, 20])
    builder.add_segment("clock-A", [0, 1])
    builder.add_review("ADC1", "clock-A", 0, 10)
    first = builder.solve()
    assert first.feasible_offsets == {"clock-A": [0]}

    # A late registered table with different boundary ownership changes the solve.
    new_int = IntervalConversionTable([(0, 2, 10), (1, 2, 20)], default=30,
                                      input_dtype=np.int32)
    builder.set_tables(int_table=new_int)
    second = builder.solve()
    # Under the overlapping integer table x=2 is owned by row 0 -> gear 10,
    # so the recorded [10,10,20] has no explaining code at seat 2.
    assert not second.ok


# ---------------------------------------------------------------------------
# Public surface / CLI
# ---------------------------------------------------------------------------


def test_alias_modules_and_package_exports_share_api():
    assert rebuild_alias.solve is solve
    assert reconstruction_alias.solve is solve
    assert mdfreader.solve is solve
    assert mdfreader.OfflineReconstruction is OfflineReconstruction


def test_demo_cli_runs_and_verifies():
    assert main(["--demo"]) == 0


def test_from_cc_val_roundtrip_and_native_use():
    table = IntervalConversionTable.from_cc_val(
        [0, 1, 10, 1, 2, 20, 30], input_dtype="int32", name="cc"
    )
    assert table.rows[0].low == 0
    assert table.rows[0].high == 1
    assert table.rows[0].output == 10
    assert table.default == 30
    assert table.cc_val == [0, 1, 10, 1, 2, 20, 30]
    assert table.native_convert([0, 1, 2]).tolist() == [10, 10, 20]


# ---------------------------------------------------------------------------
# Scale: interval endpoints only, no code expansion
# ---------------------------------------------------------------------------


def test_large_archive_interval_propagation_is_linear_and_exact():
    n_seats = 60_000
    n_channels = 32
    wide = IntervalConversionTable(
        [(INT32_MIN, INT32_MAX, 1)], default=30, input_dtype=np.int32
    )
    channels = [
        ChannelSpec(f"ch{c:02d}", code_low=INT32_MIN, code_high=INT32_MAX,
                    rise_max=10_000, fall_max=10_000)
        for c in range(n_channels)
    ]
    records = {ch.name: [1] * n_seats for ch in channels}
    segments = [ClockSegment("seg", [0])]
    items = [ReviewItem(ch.name, "seg", 10_000 + c, 1) for c, ch in enumerate(channels)]
    spec = RebuildSpec(n_seats, channels, wide, wide, records, items, segments)

    started = time.perf_counter()
    result = solve(spec)
    elapsed = time.perf_counter() - started
    assert result.ok
    assert elapsed < 30.0, f"scale solve took {elapsed:.1f}s"
    for ch in channels[:4]:
        low, high = result.bounds(ch.name)
        assert int(low[0]) == INT32_MIN and int(high[0]) == INT32_MAX
        assert int(low[n_seats // 2]) == INT32_MIN
        assert int(high[n_seats // 2]) == INT32_MAX
        assert result.fragmented_seats(ch.name) == {}


# ---------------------------------------------------------------------------
# Compact brute-force cross-check on random tiny instances (native ground truth)
# ---------------------------------------------------------------------------


def _brute_feasible(spec):
    n = spec.seats
    seg_ids = [s.segment_id for s in spec.segments]
    choices = [s.offset_choices for s in spec.segments]
    configs = list(itertools.product(*choices)) if choices else [()]
    joint = False
    seat_sets = {ch.name: [set() for _ in range(n)] for ch in spec.channels}
    off_sets = {sid: set() for sid in seg_ids}
    for cfg in configs:
        omap = dict(zip(seg_ids, cfg))
        placements = {}
        place_ok = True
        for item in spec.review_items:
            if not item.is_valid:
                continue
            seat = item.review_seat + omap[item.segment]
            if not 0 <= seat < n:
                place_ok = False
                break
            placements[id(item)] = seat
        if not place_ok:
            continue
        channel_ok = True
        for ch in spec.channels:
            int_tbl = ch.int_table or spec.int_table
            rev_tbl = ch.review_table or spec.review_table
            options = range(ch.code_low, ch.code_high + 1)
            any_traj = False
            int_records = spec.integer_records.get(ch.name, [None] * n)
            for traj in itertools.product(options, repeat=n):
                good = True
                for i, value in enumerate(int_records):
                    if value is None:
                        continue
                    out = int_tbl.native_convert(np.array([traj[i]], dtype=int_tbl.input_dtype))[0]
                    if float(out) != float(value):
                        good = False
                        break
                if not good:
                    continue
                for item in spec.review_items:
                    if item.channel != ch.name or not item.is_valid:
                        continue
                    seat = placements[id(item)]
                    out = rev_tbl.native_convert(np.array([traj[seat]], dtype=rev_tbl.input_dtype))[0]
                    if float(out) != float(item.value):
                        good = False
                        break
                if not good:
                    continue
                for i in range(1, n):
                    if i in ch.reset_seats:
                        continue
                    if traj[i] - traj[i - 1] > ch.rise_max:
                        good = False
                        break
                    if traj[i - 1] - traj[i] > ch.fall_max:
                        good = False
                        break
                if good:
                    any_traj = True
                    for i, code in enumerate(traj):
                        seat_sets[ch.name][i].add(code)
            channel_ok = channel_ok and any_traj
        if channel_ok:
            joint = True
            for sid, offset in zip(seg_ids, cfg):
                off_sets[sid].add(offset)
    return joint, seat_sets, off_sets


def test_random_tiny_cases_match_brute_force_native_truth():
    rng = random.Random(20261205)
    for trial in range(60):
        n = rng.randint(1, 4)
        n_channels = rng.randint(1, 2)
        int_tbl = IntervalConversionTable(
            _random_rows(rng), default=rng.choice([30, 99]),
            input_dtype=rng.choice([np.int32, np.int64]),
        )
        rev_tbl = IntervalConversionTable(
            _random_rows(rng), default=rng.choice([30, 99]),
            input_dtype=rng.choice([np.float64, np.float32]),
        )
        channels = []
        records = {}
        for c in range(n_channels):
            low = rng.choice([-2, -1, 0])
            high = rng.choice([1, 2, 3])
            if high < low:
                low, high = high, low
            resets = tuple(rng.sample(range(1, n), rng.randint(0, min(1, n - 1))))
            channels.append(ChannelSpec(
                f"c{c}", code_low=low, code_high=high,
                rise_max=rng.randint(0, 2), fall_max=rng.randint(0, 2), resets=resets,
            ))
            gear_pool = [row.output for row in int_tbl.rows] + [int_tbl.default]
            records[f"c{c}"] = [
                None if rng.random() < 0.15 else rng.choice(gear_pool) for _ in range(n)
            ]
        segments = [ClockSegment("s0", offsets=rng.sample(range(-1, 3), rng.randint(1, 3)))]
        items = []
        for j in range(rng.randint(0, 3)):
            gear_pool = [row.output for row in rev_tbl.rows] + [rev_tbl.default]
            items.append(ReviewItem(
                rng.choice(channels).name, "s0", rng.randint(-1, 2),
                None if rng.random() < 0.1 else rng.choice(gear_pool), item_id=f"r{j}",
            ))
        spec = RebuildSpec(n, channels, int_tbl, rev_tbl, records, items, segments)
        result = solve(spec)
        joint, seat_sets, off_sets = _brute_feasible(spec)
        assert result.ok == joint, f"trial {trial}: feasibility mismatch"
        for sid, expected in off_sets.items():
            assert set(result.feasible_offsets[sid]) == expected, f"trial {trial} offsets"
        if joint:
            for ch in channels:
                for seat in range(n):
                    got = set()
                    for low, high in result.interval_at(ch.name, seat).intervals:
                        got.update(range(low, high + 1))
                    assert got == seat_sets[ch.name][seat], (
                        f"trial {trial} {ch.name}@{seat}: {sorted(got)} vs {sorted(seat_sets[ch.name][seat])}"
                    )


def _random_rows(rng):
    endpoints = sorted(rng.sample(range(-3, 5), 2 * rng.randint(1, 3) + 2))
    rows = []
    for k in range(len(endpoints) // 2):
        low, high = endpoints[2 * k], endpoints[2 * k + 1]
        rows.append((low, high, rng.choice([10, 20, 30])))
    return rows
