"""Tests for sparse, reference-safe cropping (the "short scroll" handoff)."""

import json
import tracemalloc

import h5py
import numpy as np
import pytest

import h5netcdf
from h5netcdf import (
    Annotation,
    CropError,
    InterruptCrop,
    PublishConflict,
)
from h5netcdf.crop import (
    ANNO_ATTR_PREFIX,
    ANNO_META_SUFFIX,
    DEFAULT_MEMORY_LIMIT,
    METADATA_TOLERANCE_BYTES,
    READ_AMPLIFICATION_FACTOR,
    SOURCE_PATH_ATTR,
    STATUS_ATTR,
    STATUS_INTERRUPTED,
    STATUS_PUBLISHED,
    crop_to_netcdf,
    get_denials,
    verify_crop,
)
from h5netcdf.tests import requires_h5py


pytestmark = requires_h5py


def _write_basic_source(path, nx=120, ny=80, seed=42):
    rng = np.random.default_rng(seed)
    data = rng.standard_normal((nx, ny))
    with h5netcdf.File(path, "w") as f:
        f.dimensions = {"x": nx, "y": ny}
        f.create_variable(
            "x", ("x",), data=np.arange(nx, dtype=np.float64) * 1.5
        )
        f.create_variable(
            "y", ("y",), data=np.arange(ny, dtype=np.float64) * 2.5
        )
        spec = f.create_variable(
            "spec",
            ("x", "y"),
            chunks=(16, 16),
            compression="gzip",
            data=data,
        )
        spec.attrs["units"] = "counts"
        f.create_variable("meta", (), data=np.float64(7.5))
    return data


def _attach_legacy_region_ref(path):
    """Attach a region reference attribute that must not be aliased."""
    with h5py.File(path, "r+") as h:
        space = h5py.h5s.create_simple(h["spec"].shape)
        space.select_hyperslab((0, 0), (4, 4))
        ref = h5py.h5r.create(
            h.id, b"spec", h5py.h5r.DATASET_REGION, space
        )
        from h5py import h5a, h5s, h5t

        attr = h5a.create(
            h["spec"].id,
            b"legacy_note",
            h5t.STD_REF_DSETREG,
            h5s.create(h5s.SCALAR),
        )
        attr.write(np.array(ref, dtype=object))


def _attach_same_named_ticks(path, nx, ny):
    """Attach one extra scale per axis, both sharing the scale NAME 'tick'."""
    with h5py.File(path, "r+") as h:
        tick_x = h.create_dataset("tick_x", data=np.arange(nx) * 10)
        tick_x.make_scale("tick")
        tick_y = h.create_dataset("tick_y", data=np.arange(ny) * 100)
        tick_y.make_scale("tick")
        h["spec"].dims[0].attach_scale(tick_x)
        h["spec"].dims[1].attach_scale(tick_y)


def test_crop_values_coordinates_and_scalar(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 120, 80
    data = _write_basic_source(src, nx, ny)

    selection = {
        "x": np.array([5, 6, 7, 25, 26, 27, 60, 61]),
        "y": slice(2, 12),
    }
    report = crop_to_netcdf(src, dst, selection)
    assert report.ok and report.attempt == 1

    with h5netcdf.File(dst, "r") as out:
        np.testing.assert_array_equal(
            out["x"][...], np.arange(nx)[selection["x"]] * 1.5
        )
        np.testing.assert_array_equal(
            out["y"][...], np.arange(ny)[2:12] * 2.5
        )
        expected = data[selection["x"], :][:, np.arange(2, 12)]
        np.testing.assert_array_equal(out["spec"][...], expected)
        np.testing.assert_equal(out["meta"][...], 7.5)
        assert out["spec"].shape == (8, 10)

    verification = verify_crop(dst, source=src)
    verification.raise_if_invalid()


def test_boolean_and_integer_index_selection(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 64, 48
    data = _write_basic_source(src, nx, ny, seed=1)

    x_mask = np.zeros(nx, dtype=bool)
    x_mask[[1, 3, 30, 31]] = True
    y_pick = np.array([4, 4, 10, 20])  # duplicates collapse
    report = crop_to_netcdf(src, dst, {"x": x_mask, "y": y_pick})
    assert report.ok

    unique_y = np.unique(y_pick)
    with h5netcdf.File(dst, "r") as out:
        assert out["spec"].shape == (4, unique_y.size)
        expected = data[np.flatnonzero(x_mask), :][:, unique_y]
        np.testing.assert_array_equal(out["spec"][...], expected)
    verify_crop(dst, source=src).raise_if_invalid()


def test_same_named_scales_both_axes_are_distinct_and_cropped(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 120, 80
    _write_basic_source(src, nx, ny)
    _attach_same_named_ticks(src, nx, ny)

    report = crop_to_netcdf(
        src, dst, {"x": slice(60, 70), "y": slice(10, 80)}
    )
    assert report.ok

    with h5py.File(dst, "r") as h:
        spec = h["spec"]
        axis0 = [scale.name for scale in spec.dims[0].values()]
        axis1 = [scale.name for scale in spec.dims[1].values()]
        assert axis0 == ["/x", "/tick_x"]
        assert axis1 == ["/y", "/tick_y"]
        # same NAME, but distinct real HDF5 objects, never an alias
        assert h["/tick_x"].id != h["/x"].id
        assert h["/tick_y"].id != h["/y"].id
        for path in ("/x", "/tick_x"):
            assert h[path].shape == (10,)
            assert h[path].attrs[SOURCE_PATH_ATTR]
        for path in ("/y", "/tick_y"):
            assert h[path].shape == (70,)
        np.testing.assert_array_equal(
            h["/tick_x"][...], np.arange(60, 70) * 10
        )
        np.testing.assert_array_equal(
            h["/tick_y"][...], np.arange(10, 80) * 100
        )
    verify_crop(dst, source=src).raise_if_invalid()


def test_dimension_references_stay_inside_destination(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 90, 60
    _write_basic_source(src, nx, ny)
    _attach_same_named_ticks(src, nx, ny)
    crop_to_netcdf(src, dst, {"x": slice(0, 20), "y": slice(0, 10)})

    with h5py.File(dst, "r") as h:
        spec = h["spec"]
        for axis in range(2):
            for scale in spec.dims[axis].values():
                assert scale.file.filename == h.filename
                assert scale.attrs[SOURCE_PATH_ATTR]
                assert scale.is_scale


def test_reference_attribute_is_dropped_and_recorded_not_aliased(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    _attach_legacy_region_ref(src)
    crop_to_netcdf(src, dst, {"x": slice(0, 10), "y": slice(0, 10)})

    with h5py.File(dst, "r") as h:
        spec = h["spec"]
        assert "legacy_note" not in spec.attrs
        skipped = json.loads(spec.attrs["h5netcdf_skipped_ref_attrs"])
        assert skipped == ["legacy_note"]
    verify_crop(dst, source=src).raise_if_invalid()


def test_annotation_accepted_partial_and_denied(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 120, 80
    _write_basic_source(src, nx, ny)
    annotations = [
        Annotation(
            "inside", "/spec",
            {"x": slice(10, 30), "y": slice(5, 20)}, origin="lab-A",
        ),
        Annotation(
            "crosses", "/spec",
            {"x": np.array([1, 25, 60, 99]), "y": slice(0, 10)},
            origin="lab-B",
        ),
        Annotation(
            "outside", "/spec",
            {"x": slice(70, 80), "y": slice(40, 50)}, origin="lab-C",
        ),
        Annotation("ghost", "/missing", {"x": slice(0, 2)}, origin="lab-D"),
    ]
    selection = {
        "x": np.array([5, 6, 7, 25, 26, 27, 60, 61]),
        "y": slice(2, 12),
    }
    report = crop_to_netcdf(
        src, dst, selection,
        annotations=annotations,
        authorization={"x": slice(0, 50), "y": slice(0, ny)},
    )

    inside = report.annotation("inside")
    assert inside.state == "partial"
    assert "region_exceeds_cropped_window" in inside.reasons

    crosses = report.annotation("crosses")
    assert crosses.state == "partial"
    assert "region_exceeds_authorization_boundary" in crosses.reasons
    # only source index 25 survives both the crop and authorization
    assert crosses.accepted_region_source["x"] == [25]
    assert crosses.accepted_region_dest["x"] == [3]
    # the denied remainder stays queryable with the exact rejected indices
    assert crosses.denied_region["x"] == [1, 60, 99]
    assert crosses.denied_region["y"] == [0, 1]

    outside = report.denial("outside")
    assert outside.state == "denied" and outside.reasons
    assert report.denial("ghost").reasons == [
        "target_not_retained_in_short_scroll"
    ]

    names = {payload["name"] for payload in get_denials(dst)}
    # fully denied plus the partial handoffs that carry a rejected remainder
    assert {"outside", "ghost", "inside", "crosses"} <= names
    assert {record.name for record in report.partials} == {"inside", "crosses"}
    assert {record.name for record in report.denials} == {"outside", "ghost"}
    rejected_names = {record.name for record in report.rejected}
    assert {"inside", "crosses", "outside", "ghost"} <= rejected_names

    with h5py.File(dst, "r") as h:
        spec = h["spec"]
        # accepted/partial notes carry real region references; denied do not
        assert ANNO_ATTR_PREFIX + "inside" in spec.attrs
        assert ANNO_ATTR_PREFIX + "crosses" in spec.attrs
        assert ANNO_ATTR_PREFIX + "outside" not in spec.attrs
        assert ANNO_ATTR_PREFIX + "ghost" not in spec.attrs
        for name in ("inside", "crosses"):
            ref = spec.attrs[ANNO_ATTR_PREFIX + name]
            space = h5py.h5r.get_region(ref, h.id)
            assert space.get_select_npoints() > 0
            assert h[ref].name == "/spec"
    verify_crop(dst, source=src).raise_if_invalid()


def test_region_reference_matches_actual_window_values(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 100, 100
    data = _write_basic_source(src, nx, ny, seed=3)
    annotation = Annotation(
        "note", "/spec", {"x": slice(40, 60), "y": slice(40, 50)},
        origin="lab",
    )
    crop_to_netcdf(
        src, dst, {"x": slice(30, 70), "y": slice(30, 60)},
        annotations=[annotation],
    )
    with h5py.File(dst, "r") as h:
        spec = h["spec"]
        ref = spec.attrs[ANNO_ATTR_PREFIX + "note"]
        space = h5py.h5r.get_region(ref, h.id)
        start_corner, end_corner = space.get_select_bounds()
        # source 40:60 / 40:50 maps to destination rows 10:30, cols 10:20
        assert start_corner == (10, 10)
        assert end_corner == (29, 19)
        referenced = spec[ref]
        np.testing.assert_array_equal(
            referenced, data[40:60, :][:, 40:50]
        )
    verify_crop(dst, source=src).raise_if_invalid()


def test_interrupt_resume_and_republish(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 300, 200
    rng = np.random.default_rng(7)
    data = rng.standard_normal((nx, ny))
    with h5netcdf.File(src, "w") as f:
        f.dimensions = {"x": nx, "y": ny}
        f.create_variable("x", ("x",), data=np.arange(nx, dtype="f8"))
        f.create_variable("y", ("y",), data=np.arange(ny, dtype="f8"))
        for name, factor in (("a", 1), ("b", 2), ("c", 3)):
            f.create_variable(
                name, ("x", "y"), chunks=(32, 32), compression="gzip",
                data=data * factor,
            )

    selection = {"x": slice(10, 120), "y": np.array([2, 3, 50, 51, 150])}

    def hook(dest_path, copied):
        if dest_path == "/b":
            raise InterruptCrop("stop after b")

    first = crop_to_netcdf(src, dst, selection, progress_hook=hook)
    assert first.interrupted and first.attempt == 1
    with h5py.File(dst, "r") as h:
        assert h.attrs[STATUS_ATTR] == STATUS_INTERRUPTED
        assert "c" not in h

    second = crop_to_netcdf(src, dst, selection)
    assert second.ok and second.attempt == 2
    with h5py.File(dst, "r") as h:
        assert h.attrs[STATUS_ATTR] == STATUS_PUBLISHED
    verify_crop(dst, source=src).raise_if_invalid()

    third = crop_to_netcdf(src, dst, selection)
    assert third.ok and third.attempt == 3

    with h5netcdf.File(dst, "r") as out:
        expected = data[10:120, :][:, selection["y"]]
        np.testing.assert_array_equal(out["c"][...], expected * 3)


def test_publish_conflicts(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    crop_to_netcdf(src, dst, {"x": slice(0, 10), "y": slice(0, 5)})

    with pytest.raises(PublishConflict):
        crop_to_netcdf(
            src, dst, {"x": slice(0, 10), "y": slice(0, 5)},
            publish_id="other-edition",
        )

    other = str(tmpdir.join("other.nc"))
    crop_to_netcdf(
        src, other, {"x": slice(0, 10), "y": slice(0, 5)},
        publish_id="fixed",
    )
    with pytest.raises(PublishConflict):
        crop_to_netcdf(
            src, other, {"x": slice(0, 20), "y": slice(0, 5)},
            publish_id="fixed",
        )


def test_read_budget_and_memory_peak(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    n = 1024
    rng = np.random.default_rng(11)
    with h5netcdf.File(src, "w") as f:
        f.dimensions = {"x": n, "y": n}
        f.create_variable("x", ("x",), data=np.arange(n, dtype="f8"))
        f.create_variable("y", ("y",), data=np.arange(n, dtype="f8"))
        big = f.create_variable(
            "spec", ("x", "y"), dtype="f8",
            chunks=(64, 64), compression="gzip",
        )
        for start in range(0, n, 64):
            big[start:start + 64, :] = rng.standard_normal((64, n))

    tracemalloc.start(25)
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        report = crop_to_netcdf(
            src, dst, {"x": slice(100, 110), "y": slice(200, 210)}
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    allowed = (
        READ_AMPLIFICATION_FACTOR * report.hit_compressed_bytes
        + METADATA_TOLERANCE_BYTES
    )
    assert report.bytes_read <= allowed
    assert report.within_read_budget()
    assert peak - baseline <= DEFAULT_MEMORY_LIMIT
    assert report.within_memory_budget()
    verify_crop(dst, source=src).raise_if_invalid()


def test_memory_limit_is_enforced(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src, nx=128, ny=128)
    with pytest.raises(CropError, match="memory limit"):
        crop_to_netcdf(
            src, dst, {"x": slice(0, 40), "y": slice(0, 40)},
            memory_limit_bytes=128,
        )


def test_subgroups_strings_and_fill_chunks(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    nx, ny = 64, 32
    with h5netcdf.File(src, "w") as f:
        f.dimensions = {"x": nx, "y": ny}
        f.create_variable("x", ("x",), data=np.arange(nx, dtype="i4"))
        f.create_variable("y", ("y",), data=np.arange(ny, dtype="i4"))
        group = f.create_group("grp")
        group.create_variable(
            "labels", ("y",),
            data=np.array([f"l{i}" for i in range(ny)], dtype="S4"),
        )
        sparse = group.create_variable(
            "sparse", ("x", "y"), dtype="f4",
            chunks=(16, 16), fillvalue=-1,
        )
        sparse[0:4, 0:4] = np.ones((4, 4), dtype="f4")

    report = crop_to_netcdf(
        src, dst, {"x": slice(2, 20), "y": np.array([0, 1, 30, 31])}
    )
    assert report.ok

    with h5netcdf.File(dst, "r") as out:
        np.testing.assert_array_equal(
            out["grp"]["labels"][...],
            np.array([f"l{i}" for i in (0, 1, 30, 31)], dtype="S4"),
        )
        sparse_out = out["grp"]["sparse"][...]
        assert sparse_out.shape == (18, 4)
        # unwritten chunks keep the fill value rather than being read as data
        assert (sparse_out[4:, :] == -1).all()

    stat = next(
        s for s in report.chunk_stats if s.source_path == "/grp/sparse"
    )
    assert stat.fill_hits >= 1
    verify_crop(dst, source=src).raise_if_invalid()


def test_unknown_selection_dimension_is_rejected(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    with pytest.raises(CropError, match="does not match any dimension scale"):
        crop_to_netcdf(src, dst, {"nonexistent": slice(0, 4)})


def test_three_dimensional_step_selection(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    shape = (48, 32, 24)
    rng = np.random.default_rng(5)
    data = rng.standard_normal(shape)
    with h5netcdf.File(src, "w") as f:
        f.dimensions = {"a": shape[0], "b": shape[1], "c": shape[2]}
        for dim, size in zip(("a", "b", "c"), shape):
            f.create_variable(dim, (dim,), data=np.arange(size, dtype="i4"))
        f.create_variable(
            "cube", ("a", "b", "c"), chunks=(8, 8, 8),
            compression="gzip", data=data,
        )

    report = crop_to_netcdf(
        src, dst,
        {"a": slice(2, 40, 3), "b": np.array([1, 7, 30]), "c": slice(0, 10)},
    )
    assert report.ok
    expected = data[2:40:3, :, :][:, np.array([1, 7, 30]), :][:, :, 0:10]
    with h5netcdf.File(dst, "r") as out:
        assert out["cube"].shape == expected.shape
        np.testing.assert_array_equal(out["cube"][...], expected)
    verify_crop(dst, source=src).raise_if_invalid()


def test_same_named_dimensions_in_different_groups_are_independent(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    n_a, n_b = 40, 60
    with h5netcdf.File(src, "w") as f:
        g_a = f.create_group("a")
        g_b = f.create_group("b")
        for group, size in ((g_a, n_a), (g_b, n_b)):
            group.dimensions = {"t": size, "z": 8}
            group.create_variable(
                "t", ("t",), data=np.arange(size, dtype="i4")
            )
            group.create_variable(
                "z", ("z",), data=np.arange(8, dtype="i4")
            )
            group.create_variable(
                "v", ("t", "z"),
                data=np.arange(size * 8, dtype="i4").reshape(size, 8),
            )

    # selecting "t" must crop each group on its own t, never merge them
    report = crop_to_netcdf(
        src, dst, {"t": slice(2, 10), "z": np.array([1, 3])}
    )
    assert report.ok
    with h5netcdf.File(dst, "r") as out:
        assert out["a"]["v"].shape == (8, 2)
        assert out["b"]["v"].shape == (8, 2)
        assert out["a"]["t"].shape == (8,)
        assert out["b"]["t"].shape == (8,)
        np.testing.assert_array_equal(
            out["a"]["t"][...], np.arange(2, 10, dtype="i4")
        )
        np.testing.assert_array_equal(
            out["b"]["t"][...], np.arange(2, 10, dtype="i4")
        )
    verify_crop(dst, source=src).raise_if_invalid()


def test_duplicate_annotation_names_are_rejected(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    annotations = [
        Annotation("n", "/spec", {"x": slice(0, 2)}, origin="a"),
        Annotation("n", "/spec", {"x": slice(2, 4)}, origin="b"),
    ]
    with pytest.raises(CropError, match="unique"):
        crop_to_netcdf(src, dst, {"x": slice(0, 8)}, annotations=annotations)


def test_unknown_annotation_dimension_is_denied_with_reason(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    annotation = Annotation(
        "bad", "/spec", {"nonexistent": slice(0, 2), "x": slice(0, 4)},
        origin="a",
    )
    report = crop_to_netcdf(
        src, dst, {"x": slice(0, 8), "y": slice(0, 8)},
        annotations=[annotation],
    )
    record = report.annotation("bad")
    assert record.state == "denied"
    assert any("unknown_dimension" in reason for reason in record.reasons)
    with h5py.File(dst, "r") as h:
        assert ANNO_ATTR_PREFIX + "bad" not in h["spec"].attrs


def test_manifest_records_are_json_complete(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    annotation = Annotation(
        "note", "/spec", {"x": slice(0, 4), "y": slice(0, 4)}, origin="x"
    )
    crop_to_netcdf(
        src, dst, {"x": slice(0, 8), "y": slice(0, 8)},
        annotations=[annotation],
    )
    with h5py.File(dst, "r") as h:
        raw = h["_h5netcdf_crop"]["records"][...]
        records = [json.loads(line) for line in raw]
    kinds = {record["kind"] for record in records}
    assert {"dataset", "annotation", "chunk_stat"} <= kinds
    dataset_records = [r for r in records if r["kind"] == "dataset"]
    for record in dataset_records:
        assert record["source_path"]
        assert isinstance(record["indices"], dict)
        for spec in record["indices"].values():
            assert spec["kind"] in ("slice", "array")


def test_annotation_meta_attribute_records_provenance(tmpdir):
    src = str(tmpdir.join("src.nc"))
    dst = str(tmpdir.join("short.nc"))
    _write_basic_source(src)
    annotation = Annotation(
        "provenance", "/spec",
        {"x": slice(0, 12), "y": slice(0, 6)}, origin="field-team-9",
    )
    crop_to_netcdf(
        src, dst, {"x": slice(0, 20), "y": slice(0, 10)},
        annotations=[annotation],
    )
    with h5py.File(dst, "r") as h:
        meta = json.loads(
            h["spec"].attrs[
                ANNO_ATTR_PREFIX + "provenance" + ANNO_META_SUFFIX
            ]
        )
    assert meta["origin"] == "field-team-9"
    assert meta["source_target"] == "/spec"
    assert meta["state"] == "accepted"
    assert meta["reasons"] == []
