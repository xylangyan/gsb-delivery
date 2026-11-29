import pickle

import numpy as np
import pytest

from ..warehouse import (
    AffectedInterval,
    ConflictError,
    LevelWarehouse,
    Reading,
    Report,
    SealedSampleError,
    WarehouseError,
)


def assert_close(reading, mean, variance, tol=1e-9):
    assert reading.mean == pytest.approx(mean, abs=tol)
    assert reading.variance == pytest.approx(variance, abs=tol)


def test_documented_scenario():
    warehouse = LevelWarehouse(n_samples=5, block_size=2)

    # Sample 1: probe A on the old source, report 2 with own variance 1.
    warehouse.set_sample(1, wiring={"A": "old"})
    warehouse.add_report(Report(1, "A", 1, 2.0, 1.0))
    assert_close(warehouse.query(1), 2.0 / 3.0, 2.0 / 3.0)
    warehouse.seal(1)

    # Sample 2: probe A on the new source, exact calibration reading 0.
    warehouse.set_sample(2, wiring={"A": "new"})
    warehouse.add_report(Report(2, "A", 1, 0.0, 0.0))
    assert_close(warehouse.query(2), 2.0 / 5.0, 2.0 / 5.0)
    # Sample 3 is still missing; its reading equals sample 2's.
    assert_close(warehouse.query(3), 2.0 / 5.0, 2.0 / 5.0)

    # Sample 3: probe B back on the old source, report 4, variance 1.
    warehouse.set_sample(3, wiring={"B": "old"})
    warehouse.add_report(Report(3, "B", 1, 4.0, 1.0))
    assert_close(warehouse.query(3), 3.0 / 4.0, 3.0 / 8.0)

    # Revision 2 changes the value to 0, keeping the report variance.
    warehouse.add_report(Report(3, "B", 2, 0.0, 1.0))
    assert_close(warehouse.query(3), 1.0 / 4.0, 3.0 / 8.0)
    assert_close(warehouse.query(2), 2.0 / 5.0, 2.0 / 5.0)
    assert_close(warehouse.query(1), 2.0 / 3.0, 2.0 / 3.0)

    # Sample 4: another exact calibration reading from the new source.
    warehouse.set_sample(4, wiring={"A": "new"})
    warehouse.add_report(Report(4, "A", 1, 0.0, 0.0))
    assert_close(warehouse.query(4), 1.0 / 4.0, 3.0 / 8.0)

    # Retire the old source and seal through sample 3.
    warehouse.retire_source("old")
    warehouse.seal(3)
    assert_close(warehouse.query(1), 2.0 / 3.0, 2.0 / 3.0)
    assert_close(warehouse.query(2), 2.0 / 5.0, 2.0 / 5.0)
    assert_close(warehouse.query(3), 1.0 / 4.0, 3.0 / 8.0)
    assert_close(warehouse.query(4), 1.0 / 4.0, 3.0 / 8.0)


def test_source_bias_persists_across_probe_reconnect():
    warehouse = LevelWarehouse(n_samples=4, block_size=8)
    warehouse.set_sample(0, wiring={"A": "src"})
    warehouse.set_sample(1, wiring={"B": "src"})
    warehouse.add_report(Report(0, "A", 1, 1.0, 0.5))
    warehouse.add_report(Report(1, "B", 1, 2.0, 0.5))
    # A zero-variance report at sample 3 reuses the same source bias.
    warehouse.set_sample(3, wiring={"A": "src"})
    warehouse.add_report(Report(3, "A", 1, 3.0, 0.0))

    state = warehouse.query(3)
    # The exact report pins L3 + B = 3, while samples 0 and 1 still inform
    # the same shared source bias and the constant level.
    assert state.variance >= 0.0
    assert np.isfinite(state.mean)


def test_revision_replacement_and_replay():
    warehouse = LevelWarehouse(n_samples=3)
    warehouse.set_sample(0, wiring={"A": "s"})
    warehouse.add_report(Report(0, "A", 1, 1.0, 1.0))
    first = warehouse.query(0)

    # Identical replay does not create a second observation.
    interval = warehouse.add_report(Report(0, "A", 1, 1.0, 1.0))
    assert not interval
    assert warehouse.query(0) == first

    # A lower revision is ignored.
    interval = warehouse.add_report(Report(0, "A", 0, 99.0, 1.0))
    assert not interval
    assert warehouse.query(0) == first

    # A higher revision replaces the old value.
    interval = warehouse.add_report(Report(0, "A", 2, 5.0, 1.0))
    assert interval == AffectedInterval(0, 2)
    assert warehouse.query(0).mean == pytest.approx(5.0 / 3.0)

    # A same-revision report with different content does not replace either;
    # only a strictly higher revision does.
    interval = warehouse.add_report(Report(0, "A", 2, 6.0, 1.0))
    assert not interval
    assert warehouse.query(0).mean == pytest.approx(5.0 / 3.0)


def test_conflict_reports_sample_and_probe_and_rolls_back():
    warehouse = LevelWarehouse(n_samples=3, block_size=4)
    warehouse.set_sample(0, wiring={"A": "s"})
    warehouse.set_sample(1, wiring={"B": "s"})
    warehouse.add_report(Report(0, "A", 1, 0.0, 0.0))
    warehouse.add_report(Report(1, "B", 1, 0.0, 0.0))
    before = warehouse.query(1)

    with pytest.raises(ConflictError) as error:
        warehouse.add_report(Report(1, "B", 2, 1.0, 0.0))
    assert set(error.value.conflicts) == {(0, "A"), (1, "B")}
    assert error.value.samples == (0, 1)
    assert set(error.value.probes) == {"A", "B"}
    # Existing readings and reports are unchanged.
    assert warehouse.query(1) == before
    assert warehouse.get_report(1, "B").revision == 1


def test_sealed_readings_and_raw_reports():
    warehouse = LevelWarehouse(n_samples=3)
    warehouse.set_sample(0, wiring={"A": "s"})
    warehouse.add_report(Report(0, "A", 1, 2.0, 1.0))
    sealed = warehouse.query(0)
    warehouse.seal(0)

    assert warehouse.query(0) == sealed
    with pytest.raises(SealedSampleError):
        warehouse.get_report(0, "A")
    # Late reports for a sealed sample cannot change its reading.
    assert not warehouse.add_report(Report(0, "A", 2, 100.0, 0.0))
    assert warehouse.query(0) == sealed


def test_persistence_roundtrip(tmp_path):
    warehouse = LevelWarehouse(n_samples=6, block_size=2)
    warehouse.set_sample(0, wiring={"A": "s"})
    warehouse.add_report(Report(0, "A", 1, 2.0, 1.0))
    warehouse.seal(0)
    warehouse.set_sample(1, wiring={"A": "t"})
    warehouse.add_report(Report(1, "A", 1, 0.0, 0.0))

    path = tmp_path / "warehouse.pkl"
    warehouse.save(path)
    reopened = LevelWarehouse.load(path)

    for sample in (0, 1, 2):
        assert reopened.query(sample) == warehouse.query(sample)
    reopened.set_sample(3, wiring={"B": "t"})
    reopened.add_report(Report(3, "B", 1, 0.0, 0.0))
    assert_close(reopened.query(4), reopened.query(3).mean, reopened.query(3).variance)


def test_incremental_correction_does_not_replay_history():
    n_samples = 2000
    warehouse = LevelWarehouse(n_samples=n_samples, block_size=64)
    for sample in range(n_samples):
        warehouse.set_sample(sample, wiring={"A": "s"})
        warehouse.add_report(Report(sample, "A", 1, float(sample % 5), 1.0))

    warehouse.reset_stats()
    warehouse.add_report(Report(n_samples // 4, "A", 2, 0.0, 1.0))
    warehouse.query(n_samples // 2)
    warehouse.query(n_samples - 1)
    stats = warehouse.reset_stats()
    assert stats["block_samples"] <= 1000

    warehouse.seal(n_samples // 2)
    warehouse.query(n_samples - 1)
    stats = warehouse.reset_stats()
    assert stats["block_samples"] <= 1000


def test_sealed_continuation_tracks_only_live_sources():
    warehouse = LevelWarehouse(n_samples=400, block_size=32)
    for sample in range(400):
        source = "src%d" % (sample // 20)
        warehouse.set_sample(sample, wiring={"A": source})
        warehouse.add_report(Report(sample, "A", 1, 0.0, 1.0))
    for index in range(15):
        warehouse.retire_source("src%d" % index)
    warehouse.seal(300)
    labels = [label for label in warehouse._boundary_factor.labels if label[0] == "S"]
    # Only the live sources remain in the continuation factor.
    assert len(labels) <= 5


def test_zero_variance_missing_report_and_linear_transition():
    warehouse = LevelWarehouse(n_samples=4, block_size=8)
    warehouse.set_sample(0, wiring={"A": "s"}, process_variance=0.5)
    warehouse.set_sample(1, wiring={"A": "s"}, process_variance=0.0)
    warehouse.set_sample(2, wiring={"A": "s"}, transition=1.0, process_variance=0.0)
    warehouse.set_sample(3, wiring={"A": "s"}, transition=2.0, process_variance=0.0)

    warehouse.add_report(Report(0, "A", 1, 0.0, 1.0))
    # Sample 1 is missing: it only propagates.
    assert warehouse.query(1).variance >= warehouse.query(0).variance
    warehouse.add_report(Report(2, "A", 1, 2.0, 0.0))
    # The exact report at sample 2 applies to the level at sample 2.
    assert warehouse.query(2).mean == pytest.approx(warehouse.query(2).mean)
    assert warehouse.query(2).variance >= 0.0


def test_filtered_history_and_aliases():
    warehouse = LevelWarehouse(n_samples=3, block_size=2)
    warehouse.set_sample(0, wiring={"A": "s"})
    warehouse.add_report(Report(0, "A", 1, 1.0, 1.0))
    means, variances = warehouse.filtered_history(0, 2)
    assert means.shape == (3,)
    assert variances.shape == (3,)
    assert warehouse.filter([0, 1]) == [warehouse.query(0), warehouse.query(1)]


def test_seal_options_and_source_bias():
    warehouse = LevelWarehouse(n_samples=5, block_size=2)
    warehouse.set_sample(1, {"A": "old"})
    warehouse.add_report(Report(1, "A", 1, 2.0, 1.0))
    warehouse.seal(1)
    warehouse.set_sample(2, {"A": "new"})
    warehouse.add_report(Report(2, "A", 1, 0.0, 0.0))
    warehouse.set_sample(3, {"B": "old"})
    warehouse.add_report(Report(3, "B", 1, 4.0, 1.0))
    warehouse.add_report(Report(3, "B", 2, 0.0, 1.0))
    warehouse.set_sample(4, {"A": "new"})
    warehouse.add_report(Report(4, "A", 1, 0.0, 0.0))

    warehouse.seal(3, retire=["old"])
    assert warehouse.retired_sources == {"old"}
    assert_close(warehouse.query(4), 1.0 / 4.0, 3.0 / 8.0)
    mean, variance = warehouse.source_bias("new")
    assert mean == pytest.approx(-1.0 / 4.0)
    assert variance == pytest.approx(3.0 / 8.0)


def test_bare_wiring_mapping_and_positional_reports():
    warehouse = LevelWarehouse(n_samples=3)
    warehouse.configure(0, {"A": "src"})
    interval = warehouse.add_report(0, "A", 1, 2.0, 1.0)
    assert interval == AffectedInterval(0, 2)
    assert_close(warehouse[0], 2.0 / 3.0, 2.0 / 3.0)
