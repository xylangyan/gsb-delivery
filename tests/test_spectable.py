# Copyright (c) 2026
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the above copyright notice and
# this list of conditions are retained.

import json

import h5py
import numpy as np
import pytest

import hdf5storage
import hdf5storage.spectable as st


rng = np.random.default_rng(2026)


def make_rule(name, version, wave_dtype, gain_dtype, axis_order, calibrations=()):
    fields = (
        st.FieldSpec("wave", np.dtype(wave_dtype), (2, 3)),
        st.FieldSpec("gain", np.dtype(gain_dtype)),
        st.FieldSpec("flag", np.dtype("u1")),
    )
    return st.Rule(name, version, fields, tuple(axis_order), tuple(calibrations))


def record_dtype(rule):
    return np.dtype(
        [
            (spec.name, spec.dtype, spec.subshape)
            if spec.subshape
            else (spec.name, spec.dtype)
            for spec in rule.fields
        ]
    )


def make_record(rid, rule, *, empty=False, pending=False, reason="", wave=None):
    if empty or pending:
        return st.Record(
            rid, rule, None, empty=empty, pending=pending, pending_reason=reason
        )
    values = (
        rng.random((2, 3)).astype(rule.field_map["wave"].dtype)
        if wave is None
        else wave,
        np.array(3.5, dtype=rule.field_map["gain"].dtype),
        np.uint8(1),
    )
    return st.Record(
        rid, rule, np.array([values], dtype=record_dtype(rule))[0]
    )


@pytest.fixture()
def rules():
    calibration = st.Calibration("cal-a", np.linspace(0.0, 1.0, 6, dtype="f8"))
    rule_a = make_rule(
        "A", 1, "<f4", "<f8", (0, 1), calibrations=(calibration,)
    )
    # Same visible shapes, but field widths swapped and axes reversed, on a
    # different calibration/version: a genuinely different composition rule.
    calibration_b = st.Calibration("cal-b", np.arange(6, dtype="f8"))
    rule_b = make_rule(
        "B", 2, "<f8", "<f4", (1, 0), calibrations=(calibration_b,)
    )
    rule_a_v2 = make_rule("A", 2, "<f4", "<f8", (0, 1), calibrations=(calibration,))
    return calibration, rule_a, rule_b, rule_a_v2


def pack(tmp_path, records, budget=st.PEAK_MEMORY_BUDGET, table="/spectra"):
    path = str(tmp_path / "table.h5")
    with st.SpectablePacker(path, budget=budget, table=table) as packer:
        packer.write(records)
    return path


def test_same_shape_rules_have_distinct_signatures(rules):
    _, rule_a, rule_b, rule_a_v2 = rules
    assert rule_a.signature != rule_b.signature
    assert rule_a.signature != rule_a_v2.signature
    # Identical composition must hash identically.
    assert make_rule("A", 1, "<f4", "<f8", (0, 1)).signature == st.Rule(
        "A",
        1,
        (
            st.FieldSpec("wave", np.dtype("<f4"), (2, 3)),
            st.FieldSpec("gain", np.dtype("<f8")),
            st.FieldSpec("flag", np.dtype("u1")),
        ),
        (0, 1),
    ).signature


def test_minimal_contiguous_segments_and_layout(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    records = [make_record(f"a{i}", rule_a) for i in range(5)]
    records += [make_record(f"b{i}", rule_b) for i in range(4)]
    path = pack(tmp_path, records)

    with st.SpectableReader(path) as reader:
        segments = reader.segment_names()
    assert len(segments) == 2  # one run per rule, no fragmentation

    with h5py.File(path, "r") as handle:
        group_a = handle["spectra/segments"][segments[0]]
        group_b = handle["spectra/segments"][segments[1]]
        assert group_a.attrs["MATLAB_class"] == b"struct"
        assert group_b.attrs["MATLAB_class"] == b"struct"
        # Plain datasets, one per field; axis order and width honored.
        assert group_a["wave"].shape == (5, 2, 3)
        assert group_a["wave"].dtype == np.float32
        assert group_b["wave"].shape == (4, 3, 2)  # reversed axes
        assert group_b["wave"].dtype == np.float64  # swapped width
        assert group_a["gain"].dtype == np.float64
        assert group_b["gain"].dtype == np.float32


def test_reopen_with_h5py_and_legacy_port(tmp_path, rules):
    _, rule_a, _, _ = rules
    records = [make_record(f"a{i}", rule_a) for i in range(3)]
    path = pack(tmp_path, records)

    with h5py.File(path, "r") as handle:
        segment = next(iter(handle["spectra/segments"]))
        assert handle["spectra/segments"][segment]["wave"].shape[0] == 3

    legacy = hdf5storage.read(filename=path, path="/spectra/segments")
    assert legacy.dtype.names is not None
    assert set(legacy.dtype.names) == set(
        h5py.File(path, "r")["spectra/segments"].keys()
    )


def test_each_record_appears_once_and_roundtrips_values(tmp_path, rules):
    _, rule_a, _, _ = rules
    records = [make_record(f"a{i}", rule_a) for i in range(6)]
    source = {record.rid: record for record in records}
    path = pack(tmp_path, records)

    with st.SpectableReader(path) as reader:
        seen = []
        for segment in reader.segment_names():
            result = reader.verify_segment(
                segment,
                source_provider=lambda rid: source.get(rid),
                batch_rows=2,
            )
            assert result["signed"], result["mismatches"]
        for rid, _row, state, _hash in reader.iter_records(batch_rows=3):
            seen.append(rid)
    assert sorted(seen) == sorted(source)
    assert len(seen) == len(set(seen)) == len(records)


def test_duplicate_id_in_same_table_rejected(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    # Same id under two different rules/versions must not mix in one table.
    records = [make_record("dup", rule_a), make_record("dup", rule_b)]
    with pytest.raises(ValueError):
        pack(tmp_path, records)


def test_same_id_allowed_in_two_tables(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    path = str(tmp_path / "two.h5")
    with st.SpectablePacker(path, table="/table_one") as packer:
        packer.write([make_record("shared", rule_a)])
    with st.SpectablePacker(path, mode="r+", table="/table_two") as packer:
        packer.write([make_record("shared", rule_b)])
    with h5py.File(path, "r") as handle:
        assert "table_one" in handle and "table_two" in handle
        assert handle["table_one/segments"] and handle["table_two/segments"]


def test_true_vacancy_and_pending_records_have_results(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    records = [
        make_record("real", rule_a),
        make_record("vacant", rule_a, empty=True),
        make_record("held", rule_b, pending=True, reason="awaiting review"),
    ]
    path = pack(tmp_path, records)

    with st.SpectableReader(path) as reader:
        states = {rid: state for rid, _r, state, _h in reader.iter_records()}
        assert states["real"] == st.STATE_SIGNED
        assert states["vacant"] == st.STATE_EMPTY
        pending = reader.pending()
    assert pending["rid"].tolist() == [b"held"]
    assert pending["reason"].tolist() == [b"awaiting review"]


def test_same_value_different_rule_needs_readback_to_distinguish(tmp_path, rules):
    _, rule_a, _rule_b, rule_a_v2 = rules
    wave = np.arange(6, dtype="f4").reshape(2, 3)
    first = make_record("r1", rule_a, wave=wave)
    second = make_record("r2", rule_a_v2, wave=wave)
    path = pack(tmp_path, [first, second])
    with st.SpectableReader(path) as reader:
        hashes = [
            rule_hash for _rid, _row, _state, rule_hash in reader.iter_records()
        ]
    assert hashes[0] != hashes[1]


def test_calibration_must_be_approved(tmp_path, rules):
    calibration, rule_a, _, _ = rules
    path = str(tmp_path / "cal.h5")
    with st.SpectablePacker(path) as packer:
        packer.register_calibration(calibration)
        packer.write([make_record("ok", rule_a)])
    with st.SpectableReader(path) as reader:
        approved = reader.approved_calibrations()
    assert approved["cal-a"] == calibration.content_hash

    altered = st.Calibration("cal-a", np.ones(6, dtype="f8"))
    with st.SpectablePacker(path, mode="r+") as packer:
        with pytest.raises(ValueError):
            packer.register_calibration(altered)


def test_tampering_is_detected_after_reopen(tmp_path, rules):
    _, rule_a, _, _ = rules
    records = [make_record(f"a{i}", rule_a) for i in range(4)]
    path = pack(tmp_path, records)
    with h5py.File(path, "r+") as handle:
        segment = next(iter(handle["spectra/segments"]))
        handle["spectra/segments"][segment]["wave"][0, 0, 0] = np.float32(-9.0)
    with st.SpectableReader(path) as reader:
        result = reader.verify_segment(reader.segment_names()[0])
    assert not result["signed"]
    assert any("readback hash mismatch" in item for item in result["mismatches"])


def test_source_cross_check_flags_drift(tmp_path, rules):
    _, rule_a, _, _ = rules
    records = [make_record(f"a{i}", rule_a) for i in range(3)]
    path = pack(tmp_path, records)

    def wrong_source(rid):
        record = records[int(rid[1:])]
        if rid == "a1":
            drifted = make_record(rid, rule_a, wave=np.zeros((2, 3), dtype="f4"))
            return drifted
        return record

    with st.SpectableReader(path) as reader:
        result = reader.verify_segment(
            reader.segment_names()[0], source_provider=wrong_source
        )
    assert not result["signed"]
    assert any("a1.wave" in item for item in result["mismatches"])


def test_replace_segment_keeps_other_signatures(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    first_run = [make_record(f"a{i}", rule_a) for i in range(4)]
    second_run = [make_record(f"b{i}", rule_b) for i in range(3)]
    path = pack(tmp_path, first_run + second_run)

    with st.SpectableReader(path) as reader:
        original_segments = reader.segment_names()
        untouched_hash = reader.verify_segment(original_segments[1])["segment_hash"]
        corrected = [
            make_record("a0", rule_a, wave=np.zeros((2, 3), dtype="f4"))
        ] + first_run[1:]
        new_name = reader.replace_segment(
            original_segments[0], corrected, budget=4 * 1024 * 1024
        )
        assert new_name != original_segments[0]
        assert original_segments[0] not in reader.segment_names()
        assert (
            reader.verify_segment(original_segments[1])["segment_hash"]
            == untouched_hash
        )
        assert reader.verify_segment(new_name)["signed"]


def test_memory_is_bounded_independent_of_volume(tmp_path, rules):
    _, rule_a, _, _ = rules
    budget = 256 * 1024
    # Align both volumes to full batches so the measured peak reflects batch
    # sizing only, never a smaller, volume-dependent trailing batch.
    probe = st.SpectablePacker(str(tmp_path / "probe.h5"), budget=budget)
    batch_rows = probe._batch_rows(rule_a)
    probe.close()
    small = [make_record(f"s{i}", rule_a) for i in range(batch_rows)]
    large = [
        make_record(f"l{i}", rule_a) for i in range(batch_rows * 12)
    ]

    path_small = str(tmp_path / "small.h5")
    with st.SpectablePacker(path_small, budget=budget) as packer:
        packer.write(small)
        small_peak = packer.budget.peak

    path_large = str(tmp_path / "large.h5")
    with st.SpectablePacker(path_large, budget=budget) as packer:
        packer.write(large)
        large_peak = packer.budget.peak

    assert 0 < small_peak <= budget
    assert 0 < large_peak <= budget
    # A 12x volume with identical full batches must not move the peak at all.
    assert large_peak == small_peak

    with st.SpectableReader(path_large) as reader:
        for segment in reader.segment_names():
            assert reader.verify_segment(segment, batch_rows=64)["signed"]
        assert 0 < reader.budget.peak <= budget


def test_rule_layout_metadata_is_persisted(tmp_path, rules):
    _, rule_a, rule_b, _ = rules
    path = pack(tmp_path, [make_record("a", rule_a), make_record("b", rule_b)])
    with st.SpectableReader(path) as reader:
        for segment in reader.segment_names():
            layout = reader.rule_of(segment)
            assert layout["signature"] == json.loads(
                reader._segments[segment].attrs["spectable.rule"]
            )["signature"]
            for spec in layout["fields"]:
                assert spec["width"] == np.dtype(spec["dtype"]).itemsize


def test_pending_only_table_reopens(tmp_path, rules):
    _, rule_a, _, _ = rules
    path = str(tmp_path / "pending_only.h5")
    with st.SpectablePacker(path) as packer:
        packer.write(
            [make_record("held", rule_a, pending=True, reason="not reviewed")]
        )
    with st.SpectableReader(path) as reader:
        assert reader.segment_names() == []
        pending = reader.pending()
        assert pending["rid"].tolist() == [b"held"]
        assert list(reader.iter_records()) == []


def test_byte_order_is_canonical_but_width_and_axes_differ():
    big_endian = st.Rule(
        "E", 1, (st.FieldSpec("v", np.dtype(">f4"), (3,)),), (0,), ()
    )
    little_endian = st.Rule(
        "E", 1, (st.FieldSpec("v", np.dtype("<f4"), (3,)),), (0,), ()
    )
    wider = st.Rule(
        "E", 1, (st.FieldSpec("v", np.dtype("<f8"), (3,)),), (0,), ()
    )
    reversed_axes = st.Rule(
        "E", 1, (st.FieldSpec("m", np.dtype("<f4"), (2, 3)),), (1, 0), ()
    )
    assert big_endian.signature == little_endian.signature
    assert little_endian.signature != wider.signature
    assert reversed_axes.axis_order == (1, 0)
