import time

import numpy as np
import pytest

from ruptures.detection import Window
from ruptures.inspection import (
    ALARM,
    DEVICE_CONFIGS,
    N_TAIL_SAMPLES,
    PERFORMANCE_N_SAMPLES,
    QUANTITY,
    TAIL_LENGTH,
    InspectionLedger,
    Observation,
    Preview,
    ReportEdition,
    TailSample,
    build_editions,
    build_performance_streams,
    build_tail_samples,
    l2_reconstruction_gain,
    measure_preview,
    memory_peak_preview,
    pairwise_mutually_exclusive,
    time_preview,
)

DEVICE_IDS = ("device-A", "device-B")
MEMORY_LIMIT_BYTES = 128 * 1024**2
PREVIEW_TIME_LIMIT_S = 3.0


def make_tiny_sample(
    sample_id: str,
    change_indices: tuple[int, int],
    n_samples: int = 60,
    tail_length: int = 20,
    mark_end_of_log: bool = True,
) -> TailSample:
    rng = np.random.default_rng(42)
    prefixes, tails = [], []
    tail_start = n_samples - tail_length
    for change_index in change_indices:
        values = rng.normal(0.0, 0.05, size=n_samples)
        values[change_index:] += 5.0
        observations = [
            Observation(value=float(value), timestamp=f"t-{index:04d}")
            for index, value in enumerate(values)
        ]
        if mark_end_of_log:
            marked = observations[-1]
            observations[-1] = Observation(
                value=marked.value,
                timestamp=marked.timestamp,
                end_of_log=True,
            )
        prefixes.append(tuple(observations[:tail_start]))
        tails.append(tuple(observations[tail_start:]))
    return TailSample(
        sample_id=sample_id,
        device_ids=DEVICE_IDS,
        prefix_observations=(prefixes[0], prefixes[1]),
        tail_observations=(tails[0], tails[1]),
        tail_starts=(tail_start, tail_start),
    )


@pytest.fixture()
def ledger():
    samples = build_tail_samples()
    editions = build_editions(n_bkps=1, pen=50.0)
    return InspectionLedger(editions, samples)


def test_scenario_matches_work_order_shape():
    samples = build_tail_samples()
    assert len(samples) == N_TAIL_SAMPLES == 16
    for sample in samples.values():
        assert sample.tail_length == TAIL_LENGTH == 20
        assert len(sample.tail_observations) == 2
        assert all(len(seq) == 20 for seq in sample.tail_observations)
        assert sample.device_ids == DEVICE_IDS
        for device_index in range(2):
            reopened = sample.observations(device_index)
            assert len(reopened) == 400
            assert reopened[: sample.tail_starts[device_index]] == (
                sample.prefix_observations[device_index]
            )


def test_device_configs_stay_within_field_ranges():
    assert len(DEVICE_CONFIGS) == 3
    for config in DEVICE_CONFIGS:
        assert 32 <= config["width"] <= 128
        assert 1 <= config["jump"] <= 4
        assert 4 <= config["min_size"] <= 16


def test_edition_construction_rules():
    with pytest.raises(ValueError):
        ReportEdition(edition=QUANTITY, width=32, jump=1, min_size=4)
    with pytest.raises(ValueError):
        ReportEdition(edition=ALARM, width=32, jump=1, min_size=4)
    with pytest.raises(ValueError):
        ReportEdition(
            edition=QUANTITY, width=32, jump=1, min_size=4, n_bkps=1, pen=1.0
        )
    with pytest.raises(ValueError):
        ReportEdition(
            edition=ALARM, width=32, jump=1, min_size=4, n_bkps=1, pen=1.0
        )
    with pytest.raises(ValueError):
        ReportEdition(edition=QUANTITY, width=16, jump=1, min_size=4, n_bkps=1)
    with pytest.raises(ValueError):
        ReportEdition(edition=QUANTITY, width=32, jump=5, min_size=4, n_bkps=1)
    with pytest.raises(ValueError):
        ReportEdition(edition=QUANTITY, width=32, jump=1, min_size=2, n_bkps=1)


def test_editions_use_independent_existing_configs():
    editions = build_editions(n_bkps=1, pen=50.0)
    assert set(editions) == {QUANTITY, ALARM}
    for edition in editions.values():
        estimator = edition.estimator()
        assert isinstance(estimator, Window)
        assert estimator.cost.model == "l2"
    assert editions[QUANTITY].n_bkps == 1 and editions[QUANTITY].pen is None
    assert editions[ALARM].pen == 50.0 and editions[ALARM].n_bkps is None


def test_boundary_timestamp_uses_new_segment_sample():
    sample = make_tiny_sample("tiny", change_indices=(30, 30))
    assert sample.boundary_timestamp(0, 30) == "t-0030"
    end_index = len(sample.observations(0)) - 1
    assert sample.boundary_timestamp(0, end_index) is None


def test_common_timestamp_needs_both_devices_on_same_sample():
    aligned = make_tiny_sample("aligned", change_indices=(30, 30))
    disagreeing = make_tiny_sample("disagreeing", change_indices=(30, 45))
    editions = build_editions(n_bkps=1, pen=50.0)
    local_ledger = InspectionLedger(
        editions, {"aligned": aligned, "disagreeing": disagreeing}
    )
    aligned_common = local_ledger.common_possible_timestamps(QUANTITY, "aligned")
    assert aligned_common == frozenset({"t-0030"})
    assert local_ledger.common_possible_timestamps(QUANTITY, "disagreeing") == frozenset()


def test_preview_is_unsigned_and_scoped_to_edition_and_source(ledger):
    quantity_preview = ledger.make_preview(QUANTITY, "tail-00", visibility="crew-a")
    alarm_preview = ledger.make_preview(ALARM, "tail-00", visibility="crew-b")
    assert isinstance(quantity_preview, Preview)
    assert quantity_preview.signed is False
    assert quantity_preview.sample_id == "tail-00"
    assert quantity_preview.visibility == "crew-a"
    assert quantity_preview.source_excluded is False
    assert alarm_preview.preview_id != quantity_preview.preview_id
    assert alarm_preview.edition == ALARM
    assert quantity_preview.common_timestamps == frozenset({"t-0200"})
    with pytest.raises(ValueError):
        ledger.make_preview(QUANTITY, "tail-00")


def test_mutually_exclusive_shift_evidence_cannot_be_signed(ledger):
    preview = ledger.make_preview(QUANTITY, "tail-00", preview_id="shift-handoff")
    assert preview.common_timestamps == frozenset({"t-0200"})
    incompatible = pairwise_mutually_exclusive(ledger, QUANTITY)
    assert frozenset(("tail-00", "tail-08")) in incompatible
    assert ledger.cross_sample_common_timestamps(QUANTITY) == frozenset()
    with pytest.raises(ValueError):
        ledger.sign_preview("shift-handoff")
    assert ledger.previews["shift-handoff"].signed is False


def test_excluding_samples_keeps_old_preview_traceable(ledger):
    preview = ledger.make_preview(ALARM, "tail-08", preview_id="stale-preview")
    ledger.exclude_sample("tail-08")
    stale = ledger.previews["stale-preview"]
    assert stale.signed is False
    assert stale.source_excluded is True
    assert stale.visibility == "shift"
    assert stale.sample_id == "tail-08"
    with pytest.raises(ValueError):
        ledger.make_preview(ALARM, "tail-08")
    with pytest.raises(ValueError):
        ledger.sign_preview("stale-preview")
    with pytest.raises(ValueError):
        ledger.official_report(ALARM, "tail-08")
    assert "tail-08" not in ledger.allowed_samples()


def test_signed_item_survives_every_allowed_sample_after_exclusion(ledger):
    preview = ledger.make_preview(QUANTITY, "tail-01", preview_id="robust-sign")
    for order in range(8, 16):
        ledger.exclude_sample(f"tail-{order:02d}")
    assert ledger.cross_sample_common_timestamps(QUANTITY) == frozenset({"t-0200"})
    signed = ledger.sign_preview("robust-sign")
    assert signed.signed is True
    assert signed.common_timestamps.issubset(
        ledger.cross_sample_common_timestamps(QUANTITY)
    )
    reconciliation = ledger.reconcile(QUANTITY)
    assert reconciliation["consistent"] is True
    assert all(
        timestamps == frozenset({"t-0200"})
        for timestamps in reconciliation["official_common_timestamps"].values()
    )


def test_official_report_reopens_full_shift_deterministically(ledger):
    sample_id = "tail-00"
    first_left, first_right = ledger.official_report(QUANTITY, sample_id)
    second_left, second_right = ledger.official_report(QUANTITY, sample_id)
    assert first_left.bkps == second_left.bkps
    assert first_right.bkps == second_right.bkps
    sample = ledger.samples[sample_id]
    for result in (first_left, first_right):
        assert result.bkps[-1] == len(sample.observations(0))
        assert all(isinstance(index, int) for index in result.bkps)
        assert result.change_timestamps == frozenset({"t-0200"})
    preview = ledger.make_preview(QUANTITY, sample_id, preview_id="reopen-check")
    assert preview.device_results[0].bkps == first_left.bkps
    assert preview.device_results[1].bkps == first_right.bkps


def test_alarm_edition_uses_penalty_gate():
    weak_pen = build_editions(n_bkps=1, pen=1.0)
    strong_pen = build_editions(n_bkps=1, pen=10.0**9)
    sample = build_tail_samples()["tail-00"]
    signal = sample.signal(0)
    triggered = weak_pen[ALARM].predict(signal)
    silent = strong_pen[ALARM].predict(signal)
    assert len(triggered) == 2
    assert silent == [signal.shape[0]]
    gain = l2_reconstruction_gain(signal, triggered)
    assert gain > 1.0
    assert gain < 10.0**9


def test_performance_streams_shape_and_acceptance_budget():
    streams = build_performance_streams()
    assert set(streams) == set(DEVICE_IDS)
    for signal in streams.values():
        assert signal.shape == (PERFORMANCE_N_SAMPLES,)
    slowest = DEVICE_CONFIGS[0]
    start = time.perf_counter()
    for signal in streams.values():
        elapsed, bkps = time_preview(signal, slowest, n_bkps=1)
        assert elapsed < PREVIEW_TIME_LIMIT_S
        assert bkps[-1] == PERFORMANCE_N_SAMPLES
    two_device_elapsed = time.perf_counter() - start
    assert two_device_elapsed < PREVIEW_TIME_LIMIT_S
    for config in DEVICE_CONFIGS:
        for signal in streams.values():
            peak = memory_peak_preview(signal, config, n_bkps=1)
            assert peak < MEMORY_LIMIT_BYTES
            _, peak, _ = measure_preview(signal, config, pen=50.0)
            assert peak < MEMORY_LIMIT_BYTES


def test_quantity_edition_respects_signed_bkp_count():
    editions = build_editions(n_bkps=2, pen=50.0)
    sample = build_tail_samples()["tail-00"]
    for device_index in range(2):
        result = InspectionLedger(editions, {"tail-00": sample}).run_device(
            QUANTITY, sample, device_index
        )
        assert len(result.bkps) == 3


def test_preliminary_preview_before_tail_returns():
    pending = build_tail_samples(tail_returned=False)
    ledger = InspectionLedger(build_editions(n_bkps=1, pen=50.0), pending)
    assert ledger.complete_samples() == {}
    preview = ledger.make_preview(QUANTITY, "tail-00", preview_id="early")
    assert preview.signed is False
    assert preview.preliminary is True
    assert preview.common_timestamps == frozenset()
    assert preview.provisional_common_timestamps
    assert all(
        len(result.bkps) >= 1 for result in preview.device_results
    )
    with pytest.raises(ValueError):
        ledger.common_possible_timestamps(QUANTITY, "tail-00")
    with pytest.raises(ValueError):
        ledger.sign_preview("early")
    with pytest.raises(ValueError):
        ledger.official_report(QUANTITY, "tail-00")
    assert ledger.cross_sample_common_timestamps(QUANTITY) == frozenset()


def test_returned_tail_upgrades_preview_and_reconciles():
    pending = build_tail_samples(tail_returned=False)
    ledger = InspectionLedger(build_editions(n_bkps=1, pen=50.0), pending)
    early = ledger.make_preview(ALARM, "tail-00", preview_id="early")
    ledger.exclude_sample("tail-00")
    stale = ledger.previews["early"]
    assert stale.source_excluded is True and stale.signed is False
    assert stale.preliminary is True
    assert stale.provisional_common_timestamps
    with pytest.raises(ValueError):
        ledger.mark_tail_returned("tail-00")

    fresh = {"tail-00": build_tail_samples()["tail-00"]}
    local = InspectionLedger(build_editions(n_bkps=1, pen=50.0), fresh)
    pending_sample = local.samples["tail-00"]
    local.samples["tail-00"] = TailSample(
        sample_id=pending_sample.sample_id,
        device_ids=pending_sample.device_ids,
        prefix_observations=pending_sample.prefix_observations,
        tail_observations=pending_sample.tail_observations,
        tail_starts=pending_sample.tail_starts,
        tail_returned=False,
    )
    preliminary = local.make_preview(QUANTITY, "tail-00", preview_id="pre")
    assert preliminary.preliminary is True
    local.mark_tail_returned("tail-00")
    final_preview = local.make_preview(QUANTITY, "tail-00", preview_id="final")
    assert final_preview.preliminary is False
    assert final_preview.common_timestamps == frozenset({"t-0200"})
    signed = local.sign_preview("final")
    assert signed.signed is True
    report_left, report_right = local.official_report(QUANTITY, "tail-00")
    assert report_left.change_timestamps & report_right.change_timestamps == frozenset(
        {"t-0200"}
    )
    reconciliation = local.reconcile(QUANTITY)
    assert reconciliation["consistent"] is True
    assert reconciliation["official_common_timestamps"] == {
        "tail-00": frozenset({"t-0200"})
    }
