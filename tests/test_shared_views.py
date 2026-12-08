"""Tests for mrcfile.shared_views (shared-layout MRC view delivery)."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys

import numpy as np
import pytest

import mrcfile
from mrcfile import shared_views as sv
from mrcfile.shared_views import ConflictError, ViewSpec

MIB = 1024 * 1024
MEMORY_BUDGET = 96 * MIB


def make_source(path, nserials=8, sy=32, sx=48, mode=2, identical=()):  # noqa: PLR0913
    """Create a source volume; ``identical`` holds serial pairs forced equal."""
    dtype = sv.dtype_from_mode(mode)
    with mrcfile.new_mmap(str(path), shape=(nserials, sy, sx), mrc_mode=mode) as mrc:
        for i in range(nserials):
            arr = np.full((sy, sx), i, dtype=dtype)
            arr[0, 0] = i  # per-slice marker
            mrc.data[i] = arr
        for a, b in identical:
            mrc.data[b] = mrc.data[a]
        mrc.update_header_stats()
    return path


def read_data_bytes(path):
    with mrcfile.mmap(str(path), "r") as mrc:
        offset = 1024 + int(mrc.header.nsymbt)
        nbytes = mrc.data.size * mrc.data.dtype.itemsize
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(nbytes)


# ---------------------------------------------------------------------------
# Small batch: two different groupings over one shared body
# ---------------------------------------------------------------------------


def test_two_groupings_share_one_body(tmp_path):
    src = make_source(tmp_path / "src.mrc", identical=((3, 5),))
    out = tmp_path / "out"
    manifest = sv.build(
        src,
        [
            ViewSpec(name="recon", group_size=1),
            ViewSpec(name="accept", group_size=2, section_shape=(64, 48)),
        ],
        out,
        batch="t1",
    )
    man_path = out / "shared_views_manifest.json"
    assert man_path.exists()
    assert manifest["layout"]["shared"]

    # Both views open with the native reader and tell the truth.
    with mrcfile.open(str(out / "recon.mrc")) as mrc:
        assert mrc.data.shape == (8, 32, 48)
        assert mrc.data.dtype == np.float32
        assert float(mrc.header.dmin) == pytest.approx(float(mrc.data.min()))
        assert float(mrc.header.dmax) == pytest.approx(float(mrc.data.max()))
        assert float(mrc.header.dmean) == pytest.approx(float(mrc.data.mean()))
    with mrcfile.open(str(out / "accept.mrc")) as mrc:
        assert mrc.data.shape == (4, 64, 48)
        assert mrc.data.dtype == np.float32
        # acceptance section 1 = source serials 2 and 3 stacked
        np.testing.assert_array_equal(mrc.data[1][:32], mrcfile.read(str(src))[2])
        np.testing.assert_array_equal(mrc.data[1][32:], mrcfile.read(str(src))[3])

    # Identical bytes in both files' data regions: one shared body.
    assert read_data_bytes(out / "recon.mrc") == read_data_bytes(out / "accept.mrc")

    # Serials 3 and 5 are pixel-identical but remain separate serials.
    recon = next(v for v in manifest["views"] if v["name"] == "recon")
    serials = recon["serial_sha256"]
    assert len(serials) == 8
    assert serials[3] == serials[5]  # same pixels -> same hash...
    assert recon["groups"][3] == [3] and recon["groups"][5] == [5]  # ...not merged

    report = sv.verify(man_path)
    assert report["ok"], json.dumps(report, indent=2)


def test_native_validator_accepts_views(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    out = tmp_path / "out"
    sv.build(
        src,
        [ViewSpec(name="recon", group_size=1), ViewSpec(name="accept", group_size=4)],
        out,
    )
    for name in ("recon.mrc", "accept.mrc"):
        assert mrcfile.validate(str(out / name), print_file=io.StringIO())


def test_order_mismatch_reports_conflict_groups(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    out = tmp_path / "out"
    with pytest.raises(ConflictError) as excinfo:
        sv.build(
            src,
            [
                ViewSpec(name="recon", group_size=1),
                ViewSpec(name="accept", groups=[(1, 0), (2, 3), (4, 5), (6, 7)]),
            ],
            out,
        )
    report = excinfo.value.report
    conflict = report["conflicts"][0]
    assert conflict["type"] == "order_mismatch"
    assert conflict["conflicting_groups"]["recon"] == [0]
    assert conflict["conflicting_groups"]["accept"] == [1, 0]
    assert not out.exists()  # nothing written on conflict


def test_pixel_merge_attempt_is_rejected(tmp_path):
    src = make_source(tmp_path / "src.mrc", identical=((3, 5),))
    with pytest.raises(ConflictError) as excinfo:
        sv.build(
            src,
            [
                ViewSpec(name="recon", group_size=1),
                # serial 5 dropped because its pixels equal serial 3's
                ViewSpec(name="accept", groups=[(0, 1), (2, 3), (4,), (6, 7)]),
            ],
            tmp_path / "out",
        )
    conflict = excinfo.value.report["conflicts"][0]
    assert conflict["type"] == "serial_coverage"
    assert conflict["missing_serials"] == [5]


def test_mode_reinterpretation_view(tmp_path):
    src = make_source(tmp_path / "src.mrc", mode=1)  # int16
    with mrcfile.mmap(str(src), "r+") as mrc:
        mrc.data[0, 0, 1] = -1  # becomes 65535 when read as uint16
    out = tmp_path / "out"
    manifest = sv.build(
        src,
        [
            ViewSpec(name="recon", group_size=1, mode=1),
            ViewSpec(name="accept", group_size=1, mode=6),  # uint16 view
        ],
        out,
    )
    with mrcfile.open(str(out / "accept.mrc")) as mrc:
        assert mrc.data.dtype == np.uint16
        assert int(mrc.header.mode) == 6
        assert int(mrc.data[0, 0, 1]) == 65535
        assert float(mrc.header.dmax) == 65535.0
    accept = next(v for v in manifest["views"] if v["name"] == "accept")
    assert accept["stats"]["dmax"] == 65535.0
    assert sv.verify(out / "shared_views_manifest.json")["ok"]


def test_non_identity_order_builds_new_base(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    out = tmp_path / "out"
    order_groups = [(2,), (0,), (1,), (3,), (4,), (5,), (6,), (7,)]
    manifest = sv.build(
        src,
        [
            ViewSpec(name="recon", groups=order_groups),
            ViewSpec(name="accept", groups=[(2, 0), (1, 3), (4, 5), (6, 7)]),
        ],
        out,
    )
    assert not manifest["layout"]["identity_order"]
    with mrcfile.open(str(out / "recon.mrc")) as mrc:
        src_data = mrcfile.read(str(src))
        np.testing.assert_array_equal(mrc.data[0], src_data[2])
        np.testing.assert_array_equal(mrc.data[1], src_data[0])
    assert sv.verify(out / "shared_views_manifest.json")["ok"]


# ---------------------------------------------------------------------------
# Approved old view retention + late approved change
# ---------------------------------------------------------------------------


def test_old_view_folded_and_survives_late_change(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    old = tmp_path / "old_approved.mrc"
    shutil.copyfile(src, old)  # previously approved export, same body
    out = tmp_path / "out"
    manifest = sv.build(
        src,
        [ViewSpec(name="recon", group_size=1), ViewSpec(name="accept", group_size=2)],
        out,
        old_views=[{"name": "approved-q3", "file": str(old)}],
    )
    man_path = out / "shared_views_manifest.json"
    old_info = manifest["layout"]["old_views"][0]
    assert old_info["folded"]
    old_entry = next(v for v in manifest["views"] if v["name"] == "approved-q3")
    assert old_entry["frozen"]
    old_signoff = old_entry["signoff"]
    old_bytes_before = read_data_bytes(old)

    # Late approved change at one location: recon section 2 (serial 2).
    new_section = np.full((32, 48), 999.0, dtype=np.float32)
    change = sv.apply_approved_change(man_path, "recon", 2, new_section)
    assert change["serials"] == [2]
    assert "accept" in change["propagated_to"]
    assert change["skipped_frozen"] == ["approved-q3"]

    # Current views carry the change at serial 2's position.
    with mrcfile.open(str(out / "recon.mrc")) as mrc:
        np.testing.assert_array_equal(mrc.data[2], new_section)
    with mrcfile.open(str(out / "accept.mrc")) as mrc:
        np.testing.assert_array_equal(mrc.data[1][:32], new_section)

    # The frozen old view is untouched and still verifies against its sign-off.
    assert read_data_bytes(old) == old_bytes_before
    manifest2 = json.loads(man_path.read_text())
    old_entry2 = next(v for v in manifest2["views"] if v["name"] == "approved-q3")
    assert old_entry2["signoff"] == old_signoff
    report = sv.verify(man_path)
    assert report["ok"], json.dumps(report, indent=2)


def test_change_to_frozen_view_refused(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    old = tmp_path / "old.mrc"
    shutil.copyfile(src, old)
    out = tmp_path / "out"
    sv.build(
        src,
        [ViewSpec(name="recon", group_size=1)],
        out,
        old_views=[{"name": "old", "file": str(old)}],
    )
    with pytest.raises(ValueError, match="frozen"):
        sv.apply_approved_change(
            out / "shared_views_manifest.json", "old", 0, np.zeros((32, 48), np.float32)
        )


def test_verify_detects_tamper(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    out = tmp_path / "out"
    sv.build(src, [ViewSpec(name="recon", group_size=1)], out)
    man_path = out / "shared_views_manifest.json"
    assert sv.verify(man_path)["ok"]
    with open(out / "recon.mrc", "r+b") as f:
        f.seek(1024 + 100)
        f.write(b"\xaa")
    report = sv.verify(man_path)
    assert not report["ok"]
    failed = [c["check"] for c in report["views"][0]["checks"] if not c["ok"]]
    assert "data_sha256" in failed or "serials" in failed


def test_plan_selects_smallest_layout(tmp_path):
    src = make_source(tmp_path / "src.mrc")
    old = tmp_path / "old.mrc"
    shutil.copyfile(src, old)
    manifest = sv.build(
        src,
        [ViewSpec(name="recon", group_size=1), ViewSpec(name="accept", group_size=2)],
        tmp_path / "out",
        old_views=[{"name": "old", "file": str(old)}],
    )
    alts = manifest["layout"]["alternatives"]
    selected = [a for a in alts if a["selected"]]
    assert len(selected) == 1
    assert selected[0]["estimated_disk_bytes"] == min(
        a["estimated_disk_bytes"] for a in alts
    )
    assert selected[0]["id"] == "shared-fold-old"
    assert manifest["layout"]["estimated_disk_bytes"] < next(
        a["estimated_disk_bytes"] for a in alts if a["id"] == "separate-exports"
    )


def test_cli_roundtrip(tmp_path, capsys):
    src = make_source(tmp_path / "src.mrc")
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "batch": "cli",
                "views": [
                    {"name": "recon", "group_size": 1},
                    {"name": "accept", "group_size": 2, "section_shape": [64, 48]},
                ],
            }
        )
    )
    out = tmp_path / "out"
    assert sv.main(["plan", "--source", str(src), "--spec", str(spec)]) == 0
    assert (
        sv.main(
            ["build", "--source", str(src), "--spec", str(spec), "--out-dir", str(out)]
        )
        == 0
    )
    manifest = out / "shared_views_manifest.json"
    assert sv.main(["verify", "--manifest", str(manifest)]) == 0

    new_section = np.full((32, 48), 5.5, dtype=np.float32)
    np.save(tmp_path / "sec.npy", new_section)
    assert (
        sv.main(
            [
                "apply-change",
                "--manifest",
                str(manifest),
                "--view",
                "recon",
                "--section",
                "4",
                "--pixels",
                str(tmp_path / "sec.npy"),
            ]
        )
        == 0
    )
    assert sv.main(["verify", "--manifest", str(manifest)]) == 0

    # A conflicting spec exits with code 2 and prints a reviewable report.
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "views": [
                    {"name": "a", "group_size": 1},
                    {"name": "b", "groups": [[1, 0], [2, 3], [4, 5], [6, 7]]},
                ]
            }
        )
    )
    capsys.readouterr()  # drain earlier command output
    assert (
        sv.main(
            ["build", "--source", str(src), "--spec", str(bad), "--out-dir", str(out)]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "conflict"
    assert report["conflicts"][0]["conflicting_groups"]


# ---------------------------------------------------------------------------
# Large volume: disk and memory budgets
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_large_volume_budgets(tmp_path):
    nserials, sy, sx = 300, 512, 512
    src = make_source(
        tmp_path / "src.mrc", nserials=nserials, sy=sy, sx=sx, identical=((7, 42),)
    )
    data_bytes = nserials * sy * sx * 4  # 300 MiB
    old = tmp_path / "old_approved.mrc"
    shutil.copyfile(src, old)

    free_before = shutil.disk_usage(tmp_path).free
    manifest = sv.build(
        src,
        [
            ViewSpec(name="recon", group_size=1),
            ViewSpec(name="accept", group_size=3, section_shape=(3 * sy, sx)),
        ],
        tmp_path / "out",
        batch="large",
        old_views=[{"name": "approved-old", "file": str(old)}],
    )
    used = free_before - shutil.disk_usage(tmp_path).free

    # Disk: the whole batch (two new views + folded old view) must stay
    # within one approved copy of the data body.
    assert used <= data_bytes + 16 * MIB
    # Sharing actually happened: far less than one extra copy was added.
    assert used < data_bytes // 2

    man_path = tmp_path / "out" / "shared_views_manifest.json"
    assert sv.verify(man_path)["ok"]

    # Header statistics of each view check out against the shared body.
    with mrcfile.open(str(tmp_path / "out" / "accept.mrc")) as mrc:
        assert mrc.data.shape == (100, 3 * sy, sx)
        assert float(mrc.header.dmin) == pytest.approx(float(mrc.data.min()))
        assert float(mrc.header.dmax) == pytest.approx(float(mrc.data.max()))
        assert float(mrc.header.dmean) == pytest.approx(
            float(mrc.data.mean()), rel=1e-5
        )

    # Pixel-identical serials 7 and 42 are still distinct serials.
    recon = next(v for v in manifest["views"] if v["name"] == "recon")
    assert len(recon["serial_sha256"]) == nserials
    assert recon["serial_sha256"][7] == recon["serial_sha256"][42]

    # Memory: building + re-opening/verifying stays under 96 MiB extra RSS.
    runner = tmp_path / "memcheck.py"
    runner.write_text(
        "import json, resource, sys\n"
        "import numpy as np\n"
        "from mrcfile import shared_views as sv\n"
        "src, out = sys.argv[1], sys.argv[2]\n"
        "base = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "sv.build(src, [sv.ViewSpec(name='recon', group_size=1),"
        " sv.ViewSpec(name='accept', group_size=3, section_shape=(1536, 512))],"
        " out, batch='mem')\n"
        "report = sv.verify(sv.Path(out) / 'shared_views_manifest.json')\n"
        "assert report['ok']\n"
        "delta = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - base\n"
        "print(json.dumps({'delta': delta}))\n"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(runner), str(src), str(tmp_path / "out2")],
        capture_output=True,
        text=True,
        check=True,
    )
    delta = json.loads(proc.stdout.strip().splitlines()[-1])["delta"]
    assert delta < MEMORY_BUDGET, f"build+verify used {delta / MIB:.1f} MiB extra RSS"
