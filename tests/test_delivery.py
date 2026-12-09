import json
import os

import fsspec
import numpy as np
import pytest
import ujson
import zarr
import zarr.storage

import kerchunk.delivery as delivery


def _make_zarr(path, *, consolidated=True):
    z = zarr.open_group(path, mode="w", zarr_format=2, attributes={"note": "source"})
    for name, shape in [("spectral", (2, 3)), ("other", (2, 3))]:
        arr = z.create_array(name, shape=shape, chunks=shape, dtype="<i4")
        arr[:] = np.arange(6).reshape(shape) + (name == "other")
        arr.attrs["_ARRAY_DIMENSIONS"] = ["row", "col"]
    for name in ("row", "col"):
        arr = z.create_array(name, shape=(2 if name == "row" else 3,), dtype="<i4")
        arr[:] = [0, 1] if name == "row" else [0, 1, 2]
        arr.attrs["_ARRAY_DIMENSIONS"] = [name]
    z.attrs["coordinates"] = "row col"
    if consolidated:
        zarr.consolidate_metadata(path)


def _refs_from(path):
    from kerchunk.zarr import single_zarr

    return single_zarr(path, inline_threshold=0)


def _open(group, name, consolidated):
    store = zarr.storage.FsspecStore(group, read_only=True)
    g = zarr.open_group(store, zarr_format=2, use_consolidated=consolidated, mode="r")
    return g[name][:]


def test_rename_both_native_zarr_modes(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out = delivery.rename_variable(refs, "spectral", "wave")

    assert delivery.verify_both_modes(out)["equal"] is True
    fs = fsspec.filesystem(
        "reference", fo=out, remote_protocol="file", asynchronous=True
    )
    store = zarr.storage.FsspecStore(fs, read_only=True)
    for consolidated in (True, False):
        g = zarr.open_group(
            store, zarr_format=2, use_consolidated=consolidated, mode="r"
        )
        assert (g["wave"][:] == np.arange(6).reshape(2, 3)).all()
        assert g["wave"].attrs["_ARRAY_DIMENSIONS"] == ["row", "col"]
        assert "spectral" not in g
        # coordinates still name the surviving variables
        assert g.attrs["coordinates"] == "row col"


def test_rename_repairs_stale_consolidated_metadata(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    stale = dict(refs["refs"])
    stale["wave/.zarray"] = stale.pop("spectral/.zarray")
    stale["wave/.zattrs"] = stale.pop("spectral/.zattrs")
    stale["wave/0.0"] = stale.pop("spectral/0.0")
    # .zmetadata was never touched: consolidated readers disagree
    assert delivery.verify_both_modes({"version": 1, "refs": stale})["equal"] is False

    fixed = delivery.rename_variables({"version": 1, "refs": stale}, {})
    assert delivery.verify_both_modes(fixed)["equal"] is True
    meta = ujson.loads(fixed["refs"][".zmetadata"])["metadata"]
    assert "wave/.zarray" in meta and "spectral/.zarray" not in meta


def test_unapproved_variables_are_not_prefetched(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)

    class CountingFS(fsspec.AbstractFileSystem):
        protocol = "counting"

        def __init__(self):
            super().__init__()
            self.reads = []

        def cat_file(self, path, start=None, end=None, **kwargs):
            self.reads.append(path)
            raise AssertionError(f"unexpected read of {path}")

        def _open(self, path, mode="rb", **kwargs):
            raise AssertionError(mode)

    fs = CountingFS()
    stats = {}
    out = delivery.rename_variable(
        refs, "spectral", "wave", approved=["spectral"], stats=stats
    )
    out["refs"]["other/0.0"] = [f"counting://{src}/other/0.0", 0, 24]
    # The rename itself must not touch the counting filesystem.
    assert stats["bytes_read"] == 0
    assert fs.reads == []


def test_publish_failure_leaves_previous_openable(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)

    before = open(out_url, "rb").read()
    with pytest.raises(KeyError):
        delivery.publish_renamed_references(
            out_url, {"missing": "nope"}, approved=["missing"]
        )
    assert open(out_url, "rb").read() == before
    # the previous file still opens its original endpoint and coordinates
    loaded = ujson.loads(before)
    assert delivery.verify_both_modes(loaded)["equal"] is True
    assert "spectral" in delivery.verify_both_modes(loaded)["consolidated"]["names"]


def test_publish_retry_is_idempotent(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)

    first = delivery.publish_renamed_references(
        out_url, {"spectral": "wave"}, approved=["spectral"], transaction_id="tx-1"
    )
    assert first["published"] is True
    data1 = open(out_url, "rb").read()
    # simulate another signed group whose chunk must keep its version
    loaded = ujson.loads(data1)
    loaded["refs"]["other/0.0"] = ["file:///signed/other-chunk", 7, 11]
    with open(out_url, "wt") as f:
        json.dump(loaded, f)
    data2 = open(out_url, "rb").read()

    second = delivery.publish_renamed_references(
        out_url, {"spectral": "wave"}, approved=["spectral"], transaction_id="tx-1"
    )
    assert second["already_applied"] is True and second["published"] is False
    assert open(out_url, "rb").read() == data2
    assert ujson.loads(open(out_url).read())["refs"]["other/0.0"] == [
        "file:///signed/other-chunk",
        7,
        11,
    ]

    with pytest.raises(delivery.DeliveryConflict):
        delivery.publish_renamed_references(
            out_url, {"spectral": "wave2"}, approved=["spectral"], transaction_id="tx-1"
        )
    assert open(out_url, "rb").read() == data2


def test_multiple_local_volumes_and_actual_values(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    # Put the two data variables on separate volume URLs with distinct
    # offset/lengths while keeping a single volume for coordinates.
    moved = dict(refs["refs"])
    for name in ("spectral", "other"):
        moved[f"{name}/0.0"] = ["file:///volumes/two.bin", 100 if name == "other" else 0, 24]
    combined = {"version": 1, "refs": moved}
    out = delivery.rename_variables(combined, {"spectral": "wave"})

    # Untouched sibling reference is byte-identical, including its version.
    assert out["refs"]["other/0.0"] == ["file:///volumes/two.bin", 100, 24]
    assert "spectral/0.0" not in out["refs"]

    fs = fsspec.filesystem(
        "reference", fo=out, remote_protocol="file", asynchronous=True
    )
    store = zarr.storage.FsspecStore(fs, read_only=True)
    for consolidated in (True, False):
        g = zarr.open_group(
            store, zarr_format=2, use_consolidated=consolidated, mode="r"
        )
        assert "wave" in g and "spectral" not in g
        assert g["other"].shape == (2, 3)
        assert g.attrs["coordinates"] == "row col"


def test_publish_reports_published_bytes(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)
    result = delivery.publish_renamed_references(
        out_url, {"spectral": "wave"}, approved={"variables": ["spectral"]}
    )
    assert result["bytes_read"] == 0
    assert result["renamed_keys"] == 3  # .zarray, .zattrs, 0.0
    assert "wave" in result["variables"] and "spectral" not in result["variables"]
    payload = open(out_url, "rb").read()
    assert json.loads(payload)["refs"]["wave/0.0"] == refs["refs"]["spectral/0.0"]


def test_rejects_without_consolidated_metadata_when_required(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    plain = {"version": 1, "refs": {k: v for k, v in refs["refs"].items() if k != ".zmetadata"}}
    # all metadata is inline, so a missing .zmetadata is built rather than
    # fetched; verify the rebuilt copy is available for both reader modes
    out = delivery.rename_variables(plain, {"spectral": "wave"})
    assert ".zmetadata" in out["refs"]
    assert "wave/.zarray" in ujson.loads(out["refs"][".zmetadata"])["metadata"]
    # an external metadata reference, however, cannot be materialised without
    # a read and must fail instead of silently leaving readers inconsistent
    external = {"version": 1, "refs": dict(plain["refs"])}
    external["refs"]["wave/.zattrs"] = ["file:///somewhere/meta", 0, 1]
    with pytest.raises(delivery.DeliveryError):
        delivery.rename_variables(external, {"spectral": "wave"})


def test_publish_never_leaves_temporary_files(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)
    delivery.publish_renamed_references(out_url, {"spectral": "wave"}, approved=["spectral"])
    left = sorted(p.name for p in tmp_path.iterdir() if ".tmp-" in p.name)
    assert left == []


def test_destination_collision_is_refused(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    with pytest.raises(delivery.DeliveryError):
        delivery.rename_variables(refs, {"spectral": "other"})


def test_metadata_only_consolidated_document(tmp_path):
    refs = {
        "version": 1,
        "refs": {
            ".zgroup": '{"zarr_format":2}',
            ".zmetadata": ujson.dumps(
                {
                    "metadata": {
                        ".zgroup": {"zarr_format": 2},
                        "a/.zarray": {
                            "shape": [3],
                            "chunks": [1],
                            "dtype": "<i4",
                            "filters": [{"id": "grib", "var": "a"}],
                            "compressor": None,
                            "fill_value": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "a/.zattrs": {"_ARRAY_DIMENSIONS": ["a"]},
                    },
                    "zarr_consolidated_format": 1,
                }
            ),
            "a/0": b"\x01",
            "a/1": ["file:///vol/a.bin", 10, 4],
            "a/2": ["file:///vol/a.bin", 20, 4],
        },
    }
    out = delivery.rename_variable(refs, "a", "b")
    meta = ujson.loads(out["refs"][".zmetadata"])["metadata"]
    assert meta["b/.zarray"]["filters"][0]["var"] == "b"
    assert meta["b/.zattrs"]["_ARRAY_DIMENSIONS"] == ["b"]
    # non-consolidated readers get the same metadata under per-key names
    assert ujson.loads(out["refs"]["b/.zarray"])["filters"][0]["var"] == "b"
    assert out["refs"]["b/1"] == ["file:///vol/a.bin", 10, 4]
    assert out["refs"]["b/2"] == ["file:///vol/a.bin", 20, 4]


def test_published_digest_matches_bytes(tmp_path):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)
    result = delivery.publish_renamed_references(
        out_url, {"spectral": "wave"}, approved=["spectral"]
    )
    payload = open(out_url, "rb").read()
    assert result["digest"] == __import__("hashlib").sha256(payload).hexdigest()
    published = ujson.loads(payload)
    assert "wave/.zarray" in published["refs"]
    assert published["refs"]["wave/0.0"] == refs["refs"]["spectral/0.0"]


def test_fully_metadata_only_set_opens_in_both_modes(tmp_path):
    data = {
        "version": 1,
        "refs": {
            ".zgroup": '{"zarr_format":2}',
            ".zmetadata": ujson.dumps(
                {
                    "metadata": {
                        ".zgroup": {"zarr_format": 2},
                        "a/.zarray": {
                            "shape": [2],
                            "chunks": [2],
                            "dtype": "<i4",
                            "compressor": None,
                            "fill_value": None,
                            "filters": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "a/.zattrs": {"_ARRAY_DIMENSIONS": ["x"]},
                        "x/.zarray": {
                            "shape": [2],
                            "chunks": [2],
                            "dtype": "<i4",
                            "compressor": None,
                            "fill_value": None,
                            "filters": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "x/.zattrs": {"_ARRAY_DIMENSIONS": ["x"]},
                    },
                    "zarr_consolidated_format": 1,
                }
            ),
            "a/0": b"\x01\x00\x00\x00",
            "x/0": b"\x00\x00\x00\x00",
        },
    }
    out = delivery.rename_variable(data, "a", "b")
    assert delivery.verify_both_modes(out)["equal"] is True
    assert sorted(out["refs"]) == [
        ".zgroup",
        ".zmetadata",
        "b/.zarray",
        "b/.zattrs",
        "b/0",
        "x/.zarray",
        "x/.zattrs",
        "x/0",
    ]


def test_failed_publish_intent_is_retried_not_reported(tmp_path, monkeypatch):
    src = str(tmp_path / "src.zarr")
    _make_zarr(src)
    refs = _refs_from(src)
    out_url = str(tmp_path / "out.json")
    with fsspec.open(out_url, "wt") as f:
        json.dump(refs, f)

    real_write = delivery._atomic_write_refs

    def fail_once(url, payload, storage_options):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(delivery, "_atomic_write_refs", fail_once)
    with pytest.raises(OSError):
        delivery.publish_renamed_references(
            out_url, {"spectral": "wave"}, approved=["spectral"], transaction_id="tx"
        )
    # previous destination is still untouched and openable
    loaded = ujson.loads(open(out_url).read())
    assert delivery.verify_both_modes(loaded)["equal"] is True

    monkeypatch.setattr(delivery, "_atomic_write_refs", real_write)
    retry = delivery.publish_renamed_references(
        out_url, {"spectral": "wave"}, approved=["spectral"], transaction_id="tx"
    )
    assert retry["published"] is True
    published = ujson.loads(open(out_url).read())
    assert "wave/.zarray" in published["refs"]


def test_no_prefetch_at_open_with_many_references(tmp_path, monkeypatch):
    fsspec = pytest.importorskip("fsspec")

    class VolumeFS(fsspec.AbstractFileSystem):
        protocol = "volume"
        calls = []

        def cat_file(self, path, start=None, end=None, **kwargs):
            VolumeFS.calls.append((path, start, end))
            return b"\0" * (10 if start is None else (end or 10) - start)

        def _open(self, path, mode="rb", **kwargs):
            raise AssertionError(f"opened {path} for {mode}")

    fsspec.register_implementation("volume", VolumeFS, clobber=True)

    # A large set of refs, only one of which is the migrated variable's chunk.
    refs = {
        "version": 1,
        "refs": {
            ".zgroup": '{"zarr_format":2}',
            ".zattrs": "{}",
            ".zmetadata": ujson.dumps(
                {
                    "metadata": {
                        ".zgroup": {"zarr_format": 2},
                        ".zattrs": {},
                        "spectral/.zarray": {
                            "shape": [1],
                            "chunks": [1],
                            "dtype": "<i4",
                            "compressor": None,
                            "fill_value": None,
                            "filters": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "spectral/.zattrs": {"_ARRAY_DIMENSIONS": ["row"]},
                        "row/.zarray": {
                            "shape": [1],
                            "chunks": [1],
                            "dtype": "<i4",
                            "compressor": None,
                            "fill_value": None,
                            "filters": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "row/.zattrs": {"_ARRAY_DIMENSIONS": ["row"]},
                        "other/.zarray": {
                            "shape": [50000],
                            "chunks": [1],
                            "dtype": "<i4",
                            "compressor": None,
                            "fill_value": None,
                            "filters": None,
                            "order": "C",
                            "zarr_format": 2,
                        },
                        "other/.zattrs": {"_ARRAY_DIMENSIONS": ["i"]},
                    },
                    "zarr_consolidated_format": 1,
                }
            ),
            "spectral/0": ["volume://vol1/spectral", 0, 4],
            "row/0": b"\x00\x00\x00\x00",
        },
    }
    for i in range(50000):
        refs["refs"][f"other/{i}"] = ["volume://vol2/other", i * 4, 4]

    VolumeFS.calls.clear()
    out = delivery.rename_variables(refs, {"spectral": "wave"}, approved=["spectral"])
    # Preparing the renamed set must not have touched either volume.
    assert VolumeFS.calls == []
    for use in (True, False):
        fs = fsspec.filesystem(
            "reference", fo=out, remote_protocol="volume", asynchronous=True
        )
        store = zarr.storage.FsspecStore(fs, read_only=True)
        g = zarr.open_group(store, zarr_format=2, use_consolidated=use, mode="r")
        assert "wave" in list(g)
    # Opening both readers fetched no chunk body (only metadata is local).
    assert VolumeFS.calls == []


def test_partial_publish_budget(tmp_path):
    """A one-variable rename must be a small fraction of a full recombine."""
    import time

    from kerchunk.combine import MultiZarrToZarr

    chunks = []
    for k in range(40):
        path = str(tmp_path / f"b{k}.zarr")
        z = zarr.open_group(path, mode="w", zarr_format=2)
        for i in range(6):
            arr = z.create_array(
                f"v{i}", shape=(50, 50), chunks=(5, 5), dtype="<f8"
            )
            arr[:] = np.arange(2500).reshape(50, 50)
            arr.attrs["_ARRAY_DIMENSIONS"] = ["x", "y"]
        for name in ("x", "y"):
            arr = z.create_array(name, shape=(50,), chunks=(50,), dtype="<i4")
            arr[:] = np.arange(50)
            arr.attrs["_ARRAY_DIMENSIONS"] = [name]
        zarr.consolidate_metadata(path)
        chunks.append(path)

    from kerchunk.zarr import single_zarr

    base = single_zarr(chunks[0], inline_threshold=0)
    url = str(tmp_path / "base.json")
    with open(url, "wt") as f:
        json.dump(base, f)

    start = time.perf_counter()
    MultiZarrToZarr([url], concat_dims=["x"]).translate()
    full = time.perf_counter() - start

    start = time.perf_counter()
    result = delivery.publish_renamed_references(
        url, {"v0": "spec0"}, approved=["v0"], url_out=str(tmp_path / "renamed.json")
    )
    partial = time.perf_counter() - start

    assert result["renamed_keys"] == 102
    assert partial < full * 0.3


def test_partial_rename_adds_under_64_mib_over_loaded_set():
    """Incremental memory for one rename stays well below 64 MiB."""
    import tracemalloc

    refs = {
        ".zgroup": '{"zarr_format":2}',
        ".zattrs": "{}",
        ".zmetadata": ujson.dumps(
            {"metadata": {".zgroup": {"zarr_format": 2}}, "zarr_consolidated_format": 1}
        ),
    }
    for g in range(20):
        refs[f"v{g}/.zarray"] = ujson.dumps(
            {
                "chunks": [1000],
                "compressor": None,
                "dtype": "<f8",
                "fill_value": None,
                "filters": None,
                "order": "C",
                "shape": [100000],
                "zarr_format": 2,
            }
        )
        refs[f"v{g}/.zattrs"] = '{"_ARRAY_DIMENSIONS":["x"]}'
        for i in range(15000):
            refs[f"v{g}/{i}"] = [f"file:///vol{g % 3}/f{g}.bin", i * 100, 100]
    loaded = {"version": 1, "refs": refs}
    del refs

    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    out = delivery.rename_variables(loaded, {"v0": "spec0"}, inplace=False)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert "spec0/.zarray" in out["refs"]
    # peak over the already-loaded set, not counting the input parse
    assert peak - base < 64 * 1024 * 1024
