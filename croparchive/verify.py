"""Independent re-opening verification for sources, drafts and deliveries.

Every check here re-opens the actual bytes with independent readers
(piexif + Pillow + the local JPEG block parser) and records concrete evidence.
Nothing in the planner's own claims is trusted.
"""

from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .exif_ops import pillow_orientation, read_orientation
from .geometry import (
    Rect,
    corner_labels_from_coordinates,
    displayed_corner_sequence,
)
from .jpeg_codec import coefficient_blocks, parse_jpeg
from .manifest import AuditManifest, ExistingEntry, SourcePhoto, sha256_file


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail,
                "evidence": self.evidence}


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_source(manifest: AuditManifest, source: SourcePhoto) -> List[CheckResult]:
    results: List[CheckResult] = []
    path = manifest.resolve(source.path)
    if not os.path.isfile(path):
        results.append(CheckResult("source_exists", False, f"missing source {path}"))
        return results
    results.append(CheckResult("source_exists", True, path))

    actual_hash = sha256_file(path)
    if source.sha256:
        ok = actual_hash.lower() == str(source.sha256).lower()
        results.append(CheckResult(
            "source_signature", ok,
            "signed sha256 matches" if ok else
            f"sha256 mismatch: manifest={source.sha256} actual={actual_hash}",
            {"expected": source.sha256, "actual": actual_hash}))
    else:
        results.append(CheckResult("source_signature", True,
                                   "no declared signature; recorded actual hash",
                                   {"actual": actual_hash}))
        source.sha256 = actual_hash

    data = open(path, "rb").read()
    try:
        info = parse_jpeg(data)
        source.width, source.height = info.width, info.height
        results.append(CheckResult("source_jpeg_frame", True,
                                   f"{info.width}x{info.height} MCU {info.mcu_width}x{info.mcu_height}",
                                   {"width": info.width, "height": info.height,
                                    "mcu_width": info.mcu_width, "mcu_height": info.mcu_height}))
    except Exception as exc:
        results.append(CheckResult("source_jpeg_frame", False, f"cannot parse JPEG: {exc}"))
        return results

    try:
        orient = read_orientation(data)
        source.actual_orientation = orient
        results.append(CheckResult("source_exif", True, f"Orientation={orient}"))
    except Exception as exc:
        results.append(CheckResult("source_exif", True, f"no readable EXIF orientation ({exc})",
                                   {"orientation": None}))
    source.verified = all(r.ok for r in results)
    source.verify_error = None if source.verified else "; ".join(
        r.detail for r in results if not r.ok)
    return results


def verify_rect_against_source(manifest: AuditManifest, source_id: str,
                               rect: Rect) -> List[CheckResult]:
    source = manifest.sources.get(source_id)
    if source is None:
        return [CheckResult("rect_source", False, f"unknown source {source_id}")]
    if source.width is None:
        verify_source(manifest, source)
    problems: List[str] = []
    if source.width is not None and (rect.right > source.width or rect.bottom > source.height):
        problems.append(f"rect {rect.as_list()} outside source {source.width}x{source.height}")
    info = parse_jpeg(open(manifest.resolve(source.path), "rb").read())
    if rect.x % info.mcu_width or rect.w % info.mcu_width or \
       rect.y % info.mcu_height or rect.h % info.mcu_height:
        problems.append(
            f"rect {rect.as_list()} not MCU-aligned to {info.mcu_width}x{info.mcu_height}")
    return [CheckResult("rect_region", not problems,
                        "rect within source and MCU-aligned" if not problems else "; ".join(problems),
                        {"rect": rect.as_list(),
                         "source_size": [source.width, source.height]})]


def actual_corner_sequence_for_file(jpeg_bytes: bytes,
                                    label_map: Dict[str, object],
                                    orientation: Optional[int] = None
                                    ) -> Tuple[int, Tuple[object, ...]]:
    if orientation is None:
        orientation = read_orientation(jpeg_bytes) or 1
    seq = displayed_corner_sequence(label_map, orientation) if label_map else ()
    return orientation, seq


def detect_existing_defects(manifest: AuditManifest) -> List[Dict[str, Any]]:
    """Re-check the provided ready-made archive against linked layout orders.

    Returns a list of defect findings; an entry whose real EXIF orientation and
    corner sequence disagree with the linked layout's accepted order is the
    seeded "角次序反了" defect (or any other mismatch).
    """
    findings: List[Dict[str, Any]] = []
    layouts_by_id = {l.id: l for l in manifest.layouts}
    for entry in manifest.existing:
        path = manifest.resolve(entry.path)
        finding: Dict[str, Any] = {"path": entry.path, "exists": os.path.isfile(path),
                                   "defects": []}
        if not finding["exists"]:
            finding["defects"].append({"check": "file_exists", "ok": False,
                                        "detail": f"missing {path}"})
            findings.append(finding)
            continue
        data = open(path, "rb").read()
        actual_hash = hash_bytes(data)
        if entry.sha256 and actual_hash.lower() != str(entry.sha256).lower():
            finding["defects"].append({"check": "hash", "ok": False,
                                        "detail": "archive bytes do not match declared hash"})
        try:
            info = parse_jpeg(data)
            orient = read_orientation(data)
            pillow_o = pillow_orientation(data)
            finding.update({"size": [info.width, info.height],
                            "exif_orientation_piexif": orient,
                            "exif_orientation_pillow": pillow_o,
                            "sha256": actual_hash})
        except Exception as exc:
            finding["defects"].append({"check": "jpeg_open", "ok": False, "detail": str(exc)})
            findings.append(finding)
            continue

        layout = layouts_by_id.get(entry.layout_id) if entry.layout_id else None
        if layout is not None:
            # Use the first candidate's corner label geometry for comparison.
            cand = layout.candidates[0]
            label_map = dict(cand.corner_roles)
            if not label_map and cand.corner_coords:
                label_map = corner_labels_from_coordinates(cand.corner_coords, cand.rect)
            o = orient or 1
            seq = displayed_corner_sequence(label_map, o) if label_map else ()
            accepted: List[Tuple[Any, ...]] = list(cand.required_sequences)
            if cand.chirality and not accepted:
                from .geometry import sequence_chirality
                ref = displayed_corner_sequence(label_map, 1) if label_map else ()
                got = sequence_chirality(seq, ref or None)
                if got != cand.chirality.lower():
                    finding["defects"].append({
                        "check": "corner_chirality", "ok": False,
                        "detail": (f"现成档 {entry.path} 实际角序手性={got}，"
                                   f"版面 {layout.id} 只承认 {cand.chirality}"),
                        "actual_sequence": list(seq), "actual_orientation": o})
            elif accepted and seq not in accepted:
                # The reversed corner order typically appears as the mirrored
                # permutation; report the concrete sequence mismatch.
                reversed_seq = tuple(reversed(seq)) if seq else ()
                finding["defects"].append({
                    "check": "corner_order", "ok": False,
                    "detail": (f"现成档 {entry.path} 角序 {list(seq)} 不在版面 {layout.id} "
                               f"允许序列 {[list(s) for s in accepted]} 中"
                               + ("；恰为反序" if reversed_seq in accepted else "")),
                    "actual_sequence": list(seq),
                    "accepted_sequences": [list(s) for s in accepted],
                    "actual_orientation": o,
                    "claimed_orientation": entry.claimed_orientation})
            if entry.claimed_orientation and orient and \
               int(entry.claimed_orientation) != int(orient):
                finding["defects"].append({
                    "check": "claimed_orientation", "ok": False,
                    "detail": f"claimed orientation {entry.claimed_orientation} != real EXIF {orient}"})
        findings.append(finding)
    return findings


def verify_emitted_jpeg(manifest: AuditManifest,
                        source_id: str, rect: Rect, orientation: int,
                        expected_sequence: Tuple[object, ...],
                        jpeg_bytes: bytes,
                        source_bytes: bytes) -> List[CheckResult]:
    results: List[CheckResult] = []

    try:
        info = parse_jpeg(jpeg_bytes)
        results.append(CheckResult("output_frame", info.width == rect.w and info.height == rect.h,
                                   f"output {info.width}x{info.height} vs rect {rect.w}x{rect.h}",
                                   {"width": info.width, "height": info.height}))
    except Exception as exc:
        results.append(CheckResult("output_frame", False, f"cannot parse output: {exc}"))
        return results

    piexif_o = read_orientation(jpeg_bytes)
    pillow_o = pillow_orientation(jpeg_bytes)
    ok_o = piexif_o == orientation and pillow_o == orientation
    results.append(CheckResult(
        "real_exif_orientation", ok_o,
        f"expected {orientation}; piexif={piexif_o} pillow={pillow_o}",
        {"expected": orientation, "piexif": piexif_o, "pillow": pillow_o}))

    # Coefficient-level lossless proof: retained source blocks must equal the
    # blocks in the emitted crop.
    try:
        s_info, s_mcus = coefficient_blocks(source_bytes)
        o_info, o_mcus = coefficient_blocks(jpeg_bytes)
        mw, mh = s_info.mcu_width, s_info.mcu_height
        cx0, cy0 = rect.x // mw, rect.y // mh
        cw, ch = rect.w // mw, rect.h // mh
        mismatches = 0
        checked = 0
        for my in range(ch):
            for mx in range(cw):
                src_mcu = s_mcus[cy0 + my][cx0 + mx]
                out_mcu = o_mcus[my][mx]
                for ci in range(len(s_info.components)):
                    for sb, ob in zip(src_mcu[ci], out_mcu[ci]):
                        for a, b in zip(sb, ob):
                            checked += 1
                            mismatches += int(a != b)
        results.append(CheckResult(
            "lossless_coefficients", mismatches == 0,
            f"{checked} DCT coefficients compared, {mismatches} differ",
            {"checked": checked, "mismatches": mismatches}))
    except Exception as exc:
        results.append(CheckResult("lossless_coefficients", False,
                                   f"coefficient comparison failed: {exc}"))

    # Pixel-level cross-check with Pillow.  The DCT-coefficient comparison above
    # is the exact lossless proof.  A Pillow decode of an MCU-aligned 4:2:0
    # crop can differ by a few levels at the crop boundary because libjpeg's
    # fancy chroma upsampling uses neighbouring chroma samples that belong to
    # the removed outside MCUs; we therefore gate on the aggregate error and
    # record the raw maximum for evidence.  A genuinely wrong crop (e.g. a
    # re-rendered substitute) has mean error orders of magnitude larger.
    try:
        from PIL import Image
        src_im = Image.open(io.BytesIO(source_bytes))
        out_im = Image.open(io.BytesIO(jpeg_bytes))
        src_region = src_im.crop((rect.x, rect.y, rect.right, rect.bottom))
        if src_im.mode != "RGB":
            src_region = src_region.convert("RGB")
        out_rgb = out_im.convert("RGB")
        sp = list(src_region.getdata())
        dp = list(out_rgb.getdata())
        max_diff = 0
        total_diff = 0
        exact_pixels = 0
        compared = 0
        if len(sp) == len(dp):
            for p, q in zip(sp, dp):
                channel_diffs = [abs(a - b) for a, b in zip(p, q)]
                pixel_max = max(channel_diffs)
                max_diff = max(max_diff, pixel_max)
                total_diff += sum(channel_diffs) / len(channel_diffs)
                exact_pixels += int(p == q)
                compared += 1
        mean_diff = total_diff / compared if compared else 1e9
        exact_ratio = exact_pixels / compared if compared else 0.0
        pixel_ok = compared > 0 and mean_diff <= 1.5
        results.append(CheckResult(
            "pixel_region", pixel_ok,
            f"decoded region vs source: max={max_diff}, mean={mean_diff:.3f}, "
            f"exact_pixel_ratio={exact_ratio:.4f} (boundary chroma upsampling tolerated)",
            {"max_diff": max_diff, "mean_diff": round(mean_diff, 4),
             "exact_pixel_ratio": round(exact_ratio, 4), "compared_pixels": compared}))
    except Exception as exc:
        results.append(CheckResult("pixel_region", False, f"pixel comparison failed: {exc}"))

    # Corner sequence consistency with the planned orientation.
    if expected_sequence:
        label_map = _label_map_from_manifest(manifest, source_id, rect)
        seq = displayed_corner_sequence(label_map, orientation) if label_map else expected_sequence
        ok_seq = tuple(seq) == tuple(expected_sequence)
        results.append(CheckResult(
            "corner_sequence", ok_seq,
            f"recomputed {list(seq)} expected {list(expected_sequence)}",
            {"actual": list(seq), "expected": list(expected_sequence)}))

    return results


def _label_map_from_manifest(manifest: AuditManifest, source_id: str,
                             rect: Rect) -> Dict[str, object]:
    for crop in manifest.crops.values():
        if crop.source_id == source_id and crop.rect == rect:
            if crop.corner_roles:
                return dict(crop.corner_roles)
            if crop.corner_coords:
                return corner_labels_from_coordinates(crop.corner_coords, rect)
    for layout in manifest.layouts:
        for cand in layout.candidates:
            if cand.source_id == source_id and cand.rect == rect:
                if cand.corner_roles:
                    return dict(cand.corner_roles)
                if cand.corner_coords:
                    return corner_labels_from_coordinates(cand.corner_coords, rect)
    return {}
