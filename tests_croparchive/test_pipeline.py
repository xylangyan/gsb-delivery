"""End-to-end and unit tests for the croparchive toolkit.

The tests build the deterministic faithful instance from
``croparchive.fixture`` (signed-style corner-marked JPEGs, a defective ready
archive, a historical volume, a tight quota and a late ticket) and verify every
clause of the audit scenario.
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest
from PIL import Image, ImageOps

from croparchive.cli import main as cli_main
from croparchive.fixture import (
    P1, P2, P3, P4, build_demo_instance,
)
from croparchive.geometry import (
    ORIENTATION_CORNER_MAP,
    displayed_corner_sequence,
    invert_corner_map,
)
from croparchive.jpeg_codec import (
    coefficient_blocks,
    lossless_crop_jpeg,
    parse_jpeg,
)
from croparchive.exif_ops import pillow_orientation, read_orientation, write_orientation
from croparchive.manifest import (
    Ticket,
    apply_ticket,
    load_manifest,
    manifest_from_dict,
    sha256_file,
)
from croparchive.planner import build_historical_sigs, plan
from croparchive.producer import build_bundle, catalog_from_delivery
from croparchive.verify import detect_existing_defects

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def instance(tmp_path_factory):
    root = str(tmp_path_factory.mktemp("gsb-instance"))
    paths = build_demo_instance(root)
    return root, paths


@pytest.fixture()
def audit(instance):
    root, paths = instance
    return load_manifest(paths["audit"])


# ---------------------------------------------------------------------------
# JPEG codec / EXIF / geometry
# ---------------------------------------------------------------------------

def test_lossless_crop_preserves_coefficients_and_pixels(instance):
    root, paths = instance
    data_a = open(paths["source_a"], "rb").read()
    info = parse_jpeg(data_a)
    assert (info.width, info.height) == (256, 256)
    assert info.mcu_width == 16 and info.mcu_height == 16

    out = lossless_crop_jpeg(data_a, *P1)
    out_info = parse_jpeg(out)
    assert (out_info.width, out_info.height) == (P1[2], P1[3])

    src_info, src_mcus = coefficient_blocks(data_a)
    dst_info, dst_mcus = coefficient_blocks(out)
    cx0, cy0 = P1[0] // 16, P1[1] // 16
    cw, ch = P1[2] // 16, P1[3] // 16
    checked = mismatches = 0
    for my in range(ch):
        for mx in range(cw):
            a = src_mcus[cy0 + my][cx0 + mx]
            b = dst_mcus[my][mx]
            for ci in range(len(src_info.components)):
                for block_a, block_b in zip(a[ci], b[ci]):
                    for x, y in zip(block_a, block_b):
                        checked += 1
                        mismatches += (x != y)
    assert mismatches == 0 and checked > 0

    # Pillow can open the crop and the retained region is the source region
    # (4:2:0 boundary upsampling may add tiny edge differences).
    src_im = Image.open(io.BytesIO(data_a)).convert("RGB")
    dst_im = Image.open(io.BytesIO(out)).convert("RGB")
    region = src_im.crop((P1[0], P1[1], P1[0] + P1[2], P1[1] + P1[3]))
    sp = list(region.getdata())
    dp = list(dst_im.getdata())
    mean_diff = sum(max(abs(a - b) for a, b in zip(p, q)) for p, q in zip(sp, dp)) / len(sp)
    assert mean_diff < 1.5


def test_misaligned_rect_is_rejected(instance):
    root, paths = instance
    data_a = open(paths["source_a"], "rb").read()
    with pytest.raises(Exception):
        lossless_crop_jpeg(data_a, 1, 1, 30, 30)


@pytest.mark.parametrize("orientation", range(1, 9))
def test_exif_orientation_roundtrip_all_values(instance, orientation):
    root, paths = instance
    data_a = open(paths["source_a"], "rb").read()
    crop = lossless_crop_jpeg(data_a, *P2)
    tagged = write_orientation(crop, orientation)
    assert read_orientation(tagged) == orientation
    assert pillow_orientation(tagged) == orientation
    with Image.open(io.BytesIO(tagged)) as im:
        assert im.getexif()[274] == orientation


def test_corner_map_matches_pillow_exif_transpose():
    # 64x64 image with large flat colour blocks at each stored corner so JPEG
    # compression cannot confuse colour classification.
    from PIL import ImageDraw
    colors = {"tl": (255, 0, 0), "tr": (0, 200, 0),
              "br": (0, 80, 255), "bl": (255, 255, 255)}
    im = Image.new("RGB", (64, 64), (0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 19, 19], fill=colors["tl"])
    d.rectangle([44, 0, 63, 19], fill=colors["tr"])
    d.rectangle([44, 44, 63, 63], fill=colors["br"])
    d.rectangle([0, 44, 19, 63], fill=colors["bl"])
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=100, subsampling=0)
    raw = buf.getvalue()

    def nearest_role(rgb):
        best_role, best_dist = None, None
        for role, ref in colors.items():
            dist = sum((a - b) ** 2 for a, b in zip(rgb, ref))
            if best_dist is None or dist < best_dist:
                best_role, best_dist = role, dist
        return best_role

    sample_points = {"TL": (8, 8), "TR": (55, 8), "BR": (55, 55), "BL": (8, 55)}
    for o in range(1, 9):
        tagged = write_orientation(raw, o)
        with Image.open(io.BytesIO(tagged)) as opened:
            transposed = ImageOps.exif_transpose(opened)
            tp = transposed.load()
            observed = {display: nearest_role(tp[x, y])
                        for display, (x, y) in sample_points.items()}
            expected = invert_corner_map(o)
            assert observed == expected, (o, observed, expected)

    # The audit sequence for labels 1..4 bound to tl..bl matches the designed
    # conflict values used by the fixture.
    label_map = {1: "tl", 2: "tr", 3: "br", 4: "bl"}
    assert displayed_corner_sequence(label_map, 1) == (1, 2, 3, 4)
    assert displayed_corner_sequence(label_map, 5) == (1, 4, 3, 2)
    assert displayed_corner_sequence(label_map, 2) == (2, 1, 4, 3)
    assert ORIENTATION_CORNER_MAP[6]["tl"] == "TR"


# ---------------------------------------------------------------------------
# Planner semantics
# ---------------------------------------------------------------------------

def _verified_historical(manifest):
    sigs = build_historical_sigs(manifest)
    # The fixture H1 file exists and its declared hash was produced by the
    # generator; verify via the producer's verification path implicitly by
    # checking the file hash matches the manifest entry.
    h1 = manifest.historical[0]
    assert os.path.isfile(manifest.resolve(h1.path))
    from croparchive.manifest import sha256_file
    assert sha256_file(manifest.resolve(h1.path)) == h1.sha256
    return sigs


def test_base_plan_minimum_sharing_and_assignment(audit):
    sigs = _verified_historical(audit)
    p = plan(audit, historical_sigs=sigs)
    assert p.quota_ok is True
    assert p.min_new_count == 3
    assert len(p.new_sig_ids) == 3
    assert len(p.historical_sig_ids) == 1

    by_layout = {a.layout_id: a for a in p.assignments}
    assert by_layout["L1"].orientation == 1 and by_layout["L1"].rect == list(P1)
    assert by_layout["L2"].orientation == 5 and by_layout["L2"].rect == list(P1)
    assert by_layout["L3"].orientation == 1 and by_layout["L3"].rect == list(P2)
    assert by_layout["L5"].orientation == 1 and by_layout["L5"].rect == list(P2)
    assert by_layout["L4"].reused_historical == "H1"
    assert by_layout["L4"].emits_new_file is False
    assert by_layout["L3"].sig_id == by_layout["L5"].sig_id  # shared physical file

    clash_pairs = [c.details.get("non_shareable_pairs", []) for c in p.conflicts
                   if c.kind == "quota_exceeded"]
    assert clash_pairs == []  # quota 3 is sufficient
    kind_messages = [c.message for c in p.conflicts if c.kind == "share_clash"]
    assert any("L1" in m and "L2" in m for m in kind_messages)


def test_tight_quota_reports_conflicting_permissions(instance):
    root, paths = instance
    manifest = load_manifest(paths["audit_quota2"])
    sigs = _verified_historical(manifest)
    p = plan(manifest, historical_sigs=sigs)
    assert manifest.quota == 2
    assert p.min_new_count == 3
    assert p.quota_ok is False
    quota_conflicts = [c for c in p.conflicts if c.kind == "quota_exceeded"]
    assert len(quota_conflicts) == 1
    details = quota_conflicts[0].details
    assert details["shortfall"] == 1
    pairs = [tuple(pair) for pair in details["non_shareable_pairs"]]
    assert ("L1", "L2") in pairs


def test_defective_ready_archive_is_detected(audit):
    findings = detect_existing_defects(audit)
    assert len(findings) == 1
    finding = findings[0]
    assert finding["path"].endswith("draft_L3.jpg")
    checks = {d["check"]: d for d in finding["defects"]}
    assert checks["corner_order"]["ok"] is False
    assert checks["corner_order"]["actual_sequence"] == [2, 1, 4, 3]
    assert any("反序" in d["detail"] or "不在版面" in d["detail"]
               for d in finding["defects"])


# ---------------------------------------------------------------------------
# Producer bundle + CLI
# ---------------------------------------------------------------------------

def test_build_v1_bundle_and_verify(tmp_path, audit, instance):
    root, paths = instance
    out = str(tmp_path / "release_v1")
    result = build_bundle(audit, out)
    assert result.ok is True, [c.message for c in result.plan.conflicts
                                if c.kind in ("infeasible_layout",)]
    assert result.delivery["counts"]["new_jpegs"] == 3
    assert result.delivery["counts"]["historical_reused"] == 1
    assert all(f["all_ok"] for f in result.delivery["verification"])

    for name in ["delivery_manifest.json", "provenance.json", "conflicts.json",
                 "verify_report.json", "report.md"]:
        assert os.path.isfile(os.path.join(out, name))

    jpegs = sorted(os.listdir(os.path.join(out, "jpegs")))
    assert len(jpegs) == 3
    for fname in jpegs:
        data = open(os.path.join(out, "jpegs", fname), "rb").read()
        assert read_orientation(data) is not None
        with Image.open(io.BytesIO(data)) as im:
            assert im.size[0] > 0 and im.size[1] > 0

    # Source signed bytes are untouched by production.
    assert open(paths["source_a"], "rb").read().__len__() > 0
    from croparchive.manifest import sha256_file
    assert sha256_file(paths["source_a"]) == audit.sources["photo-a"].sha256

    # Provenance covers every layout with a concrete artifact reference.
    prov = json.load(open(os.path.join(out, "provenance.json"), encoding="utf-8"))["provenance"]
    assert {p["layout_id"] for p in prov} == {"L1", "L2", "L3", "L4", "L5"}
    l4 = next(p for p in prov if p["layout_id"] == "L4")
    assert l4["artifact"]["kind"] == "historical_volume"
    l3 = next(p for p in prov if p["layout_id"] == "L3")
    assert l3["artifact"]["kind"] == "new_jpeg"
    assert l3["source_sha256"] == audit.sources["photo-a"].sha256

    # CLI verify-bundle re-opens the frozen bundle.
    rc = cli_main(["verify-bundle", "--bundle", out])
    assert rc == 0


def test_cli_build_tight_quota_exits_nonzero_and_writes_conflicts(tmp_path, instance):
    root, paths = instance
    out = str(tmp_path / "tight")
    rc = cli_main(["build", "--audit", paths["audit_quota2"], "--out", out])
    assert rc == 2
    conflicts = json.load(open(os.path.join(out, "conflicts.json"), encoding="utf-8"))
    assert conflicts["quota_ok"] is False
    assert any(c["kind"] == "quota_exceeded" for c in conflicts["conflicts"])
    # The minimal archive is still produced so the clash is inspectable.
    assert len(os.listdir(os.path.join(out, "jpegs"))) == 3


def test_late_ticket_is_scoped_and_incremental(tmp_path, audit, instance):
    root, paths = instance
    v1_dir = str(tmp_path / "release_v1")
    r1 = build_bundle(audit, v1_dir)
    assert r1.ok

    v1_files = {f: open(os.path.join(v1_dir, "jpegs", f), "rb").read()
                for f in os.listdir(os.path.join(v1_dir, "jpegs"))}

    ticket_raw = json.load(open(paths["ticket"], encoding="utf-8"))
    ticket = Ticket(id=ticket_raw["ticket_id"], affects=ticket_raw["affects"],
                    patch=ticket_raw["patch"])
    amended = apply_ticket(audit, ticket)

    # Only L2's permission changed; every other layout keeps its constraints.
    l2 = next(l for l in amended.layouts if l.id == "L2")
    assert l2.candidates[0].required_sequences == ((2, 1, 4, 3),)
    l3 = next(l for l in amended.layouts if l.id == "L3")
    assert l3.candidates[0].required_sequences == ((1, 2, 3, 4),)

    amended.historical.extend(catalog_from_delivery(
        os.path.join(v1_dir, "delivery_manifest.json"), v1_dir))

    v2_dir = str(tmp_path / "release_v2")
    r2 = build_bundle(amended, v2_dir)
    assert r2.ok
    assert r2.delivery["counts"]["new_jpegs"] == 1
    new_files = os.listdir(os.path.join(v2_dir, "jpegs"))
    assert new_files == ["crop_photo-a_x16-y16-w96-h96_o2.jpg"]
    new_bytes = open(os.path.join(v2_dir, "jpegs", new_files[0]), "rb").read()
    assert read_orientation(new_bytes) == 2

    prov = {p["layout_id"]: p for p in
            json.load(open(os.path.join(v2_dir, "provenance.json"), encoding="utf-8"))["provenance"]}
    # L1 and the amended L2 share the single new O=2 file.
    assert prov["L1"]["artifact"]["file"].endswith("_o2.jpg")
    assert prov["L2"]["artifact"]["file"].endswith("_o2.jpg")
    # Unaffected L3/L5 keep referencing the already-issued v1 P2 file.
    assert prov["L3"]["artifact"]["kind"] == "historical_volume"
    assert "release_v1" in prov["L3"]["artifact"]["resolved_path"] or \
           "release_v1" in str(prov["L3"]["artifact"].get("ref", ""))
    assert prov["L5"]["artifact"]["kind"] == "historical_volume"
    # L4 still reuses the original historical volume H1.
    assert prov["L4"]["artifact"]["historical_id"] == "H1"

    # Published v1 bytes and catalog remain untouched and queryable.
    for fname, data in v1_files.items():
        assert open(os.path.join(v1_dir, "jpegs", fname), "rb").read() == data
    assert os.path.isfile(os.path.join(v1_dir, "delivery_manifest.json"))
    assert os.path.isfile(paths["source_a"])


# ---------------------------------------------------------------------------
# Tolerant Chinese-schema loader
# ---------------------------------------------------------------------------

def test_chinese_field_aliases(tmp_path, instance):
    root, paths = instance
    cn_audit = {
        "限额": 2,
        "坐标空间": "stored",
        "原照": [
            {"编号": "a", "路径": os.path.join(root, "sources", "photo_a.jpg"),
             "签名": sha256_file(os.path.join(root, "sources", "photo_a.jpg"))},
        ],
        "版面": [
            {"版面号": "X1", "册": "书", "页": "1",
             "原照": "a", "像素位置": P1,
             "允许的EXIF方向": [1, 2], "编号角": {"1": "tl", "2": "tr", "3": "br", "4": "bl"}},
            {"版面号": "X2", "册": "书", "页": "2",
             "原照": "a", "像素位置": P1,
             "允许的EXIF方向": [5], "角序": [[1, 4, 3, 2]],
             "编号角": {"1": "tl", "2": "tr", "3": "br", "4": "bl"}},
        ],
    }
    manifest = manifest_from_dict(cn_audit, root)
    assert manifest.quota == 2
    assert set(manifest.sources) == {"a"}
    p = plan(manifest)
    assert p.min_new_count == 2  # X1 choices {o1,o2}, X2 forced o5 -> no share
    assert p.quota_ok is True     # quota 2 meets the minimum
    clashes = [c for c in p.conflicts if c.kind == "share_clash"]
    assert any("X1" in c.message and "X2" in c.message for c in clashes)
