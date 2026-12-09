"""Deterministic synthetic audit instance that mirrors the task scenario.

The generated instance contains, under ``root``::

    sources/photo_a.jpg, sources/photo_b.jpg     # signed source JPEGs with
                                                 # numbered corner markers
    history/vol-2026-11/h1_p4.jpg              # already-published historical
                                                 # volume (free quota reuse)
    existing/draft_L3.jpg                       # ready-made archive with the
                                                 # reversed corner-order defect
    audit.json                                 # base audit sheet (quota=3)
    audit_quota2.json                          # same sheet with a tight quota
    tickets/ticket_T1.json                     # late signed ticket (L2 only)

The geometry is designed so the optimal sharing structure is known and asserted
by the test suite.  Everything is produced with the toolkit's own lossless
cropper + piexif so the instance is internally consistent.
"""

from __future__ import annotations

import json
import os
from typing import Dict, Any

from PIL import Image, ImageDraw

from .exif_ops import write_orientation
from .jpeg_codec import lossless_crop_jpeg
from .manifest import sha256_file

# MCU-aligned rectangles on 256x256 4:2:0 sources (MCU 16x16).
P1 = [16, 16, 96, 96]    # plate shared by L1 (broad) and L2 (strict mirror)
P2 = [128, 128, 112, 112]  # plate for L3 (defective draft) and L5 (sharing)
P3 = [32, 32, 128, 128]  # alternative source photo-b for L4
P4 = [0, 160, 64, 64]    # photo-a alternative for L4; already in history H1

CORNER_COLORS = {
    "tl": (255, 0, 0),
    "tr": (0, 200, 0),
    "br": (0, 80, 255),
    "bl": (255, 220, 0),
}
CORNER_ROLE_FOR_LABEL = {"1": "tl", "2": "tr", "3": "br", "4": "bl"}
LABEL_FOR_ROLE = {v: k for k, v in CORNER_ROLE_FOR_LABEL.items()}


def _draw_plate(im: Image.Image, rect, tag: str) -> None:
    d = ImageDraw.Draw(im)
    x, y, w, h = rect
    d.rectangle([x, y, x + w - 1, y + h - 1], outline=(255, 255, 255), width=2)
    # A light internal grid makes crops visually non-trivial.
    for gx in range(x + 16, x + w, 16):
        d.line([(gx, y + 2), (gx, y + h - 3)], fill=(255, 255, 255), width=1)
    for gy in range(y + 16, y + h, 16):
        d.line([(x + 2, gy), (x + w - 3, gy)], fill=(255, 255, 255), width=1)
    corners = {
        "tl": (x, y), "tr": (x + w - 1, y),
        "br": (x + w - 1, y + h - 1), "bl": (x, y + h - 1),
    }
    for role, (cx, cy) in corners.items():
        color = CORNER_COLORS[role]
        d.rectangle([cx, cy, min(cx + 11, im.width - 1),
                     min(cy + 11, im.height - 1)], fill=color)
        d.text((cx + 2, cy + 1), f"{tag}{LABEL_FOR_ROLE[role]}", fill=(0, 0, 0))


def _make_source(path: str, plates, seed_shift: int) -> None:
    im = Image.new("RGB", (256, 256))
    px = im.load()
    for yy in range(256):
        for xx in range(256):
            px[xx, yy] = (
                (xx * 3 + seed_shift) % 256,
                (yy * 3 + seed_shift * 2) % 256,
                ((xx + yy) * 2 + seed_shift) % 256,
            )
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 255, 255], outline=(10, 10, 10), width=1)
    for i, rect in enumerate(plates):
        _draw_plate(im, rect, tag=chr(ord("A") + i))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    im.save(path, "JPEG", quality=92, subsampling=2)


def _corners_block() -> Dict[str, str]:
    return dict(CORNER_ROLE_FOR_LABEL)


def build_demo_instance(root: str) -> Dict[str, str]:
    os.makedirs(root, exist_ok=True)
    paths: Dict[str, str] = {}

    src_a = os.path.join(root, "sources", "photo_a.jpg")
    src_b = os.path.join(root, "sources", "photo_b.jpg")
    _make_source(src_a, [P1, P2, P4], seed_shift=0)
    _make_source(src_b, [P3], seed_shift=40)
    paths["source_a"] = src_a
    paths["source_b"] = src_b

    sha_a = sha256_file(src_a)
    sha_b = sha256_file(src_b)

    # Historical published volume H1 = P4 on photo-a, orientation 1.
    hist_dir = os.path.join(root, "history", "vol-2026-11")
    os.makedirs(hist_dir, exist_ok=True)
    h1_path = os.path.join(hist_dir, "h1_p4.jpg")
    h1_bytes = write_orientation(lossless_crop_jpeg(open(src_a, "rb").read(), *P4), 1)
    with open(h1_path, "wb") as fh:
        fh.write(h1_bytes)
    sha_h1 = sha256_file(h1_path)
    paths["h1"] = h1_path

    # Ready-made defective archive: P2 crop tagged with orientation 2, which
    # yields the mirrored corner order [2,1,4,3] instead of L3's [1,2,3,4].
    exist_dir = os.path.join(root, "existing")
    os.makedirs(exist_dir, exist_ok=True)
    draft_path = os.path.join(exist_dir, "draft_L3.jpg")
    draft_bytes = write_orientation(lossless_crop_jpeg(open(src_a, "rb").read(), *P2), 2)
    with open(draft_path, "wb") as fh:
        fh.write(draft_bytes)
    sha_draft = sha256_file(draft_path)
    paths["draft_l3"] = draft_path

    audit: Dict[str, Any] = {
        "schema": "gsb-crop-audit/v1",
        "batch_id": "GSB1109-PERSONAL-62368-demo",
        "note": "Faithful synthetic stand-in for the sealed audit sheet and signed JPEGs.",
        "quota_new_jpegs": 3,
        "coordinate_space": "stored",
        "sources": {
            "photo-a": {"path": "sources/photo_a.jpg", "sha256": sha_a},
            "photo-b": {"path": "sources/photo_b.jpg", "sha256": sha_b},
        },
        "crops": {
            "P1": {"source": "photo-a", "rect": P1, "corners": _corners_block()},
            "P2": {"source": "photo-a", "rect": P2, "corners": _corners_block()},
            "P3": {"source": "photo-b", "rect": P3, "corners": _corners_block()},
            "P4": {"source": "photo-a", "rect": P4, "corners": _corners_block()},
        },
        "layouts": [
            {
                "id": "L1", "book": "book-alpha", "page": "p01",
                "title": "通栏展示（允许旋转或镜像两种方向选择）",
                "source_id": "photo-a", "rect": P1, "corners": _corners_block(),
                "allowed_orientations": [1, 2],
            },
            {
                "id": "L2", "book": "book-alpha", "page": "p02",
                "title": "封面角序校验（只承认特定镜像角序 [1,4,3,2]，即 EXIF=5）",
                "source_id": "photo-a", "rect": P1, "corners": _corners_block(),
                "allowed_orientations": [1, 2, 3, 4, 5, 6, 7, 8],
                "corner_order": [[1, 4, 3, 2]],
            },
            {
                "id": "L3", "book": "book-alpha", "page": "p03",
                "title": "目录裁片（要求顺时针对角序 [1,2,3,4]，现成档此处角序反了）",
                "source_id": "photo-a", "rect": P2, "corners": _corners_block(),
                "allowed_orientations": [1],
                "corner_order": [[1, 2, 3, 4]],
            },
            {
                "id": "L4", "book": "book-beta", "page": "p01",
                "title": "同一版面准用两张原照（photo-b/P3 或 photo-a/P4；P4 已有历史卷 H1）",
                "candidates": [
                    {"source_id": "photo-b", "rect": P3, "corners": _corners_block(),
                     "allowed_orientations": [1], "corner_order": [[1, 2, 3, 4]]},
                    {"source_id": "photo-a", "rect": P4, "corners": _corners_block(),
                     "allowed_orientations": [1], "corner_order": [[1, 2, 3, 4]]},
                ],
            },
            {
                "id": "L5", "book": "book-beta", "page": "p02",
                "title": "跨页同裁片（与 L3 共用 P2/o1）",
                "source_id": "photo-a", "rect": P2, "corners": _corners_block(),
                "allowed_orientations": [1, 3, 6, 8],
                "chirality": "cw",
            },
        ],
        "historical_catalog": [
            {"id": "H1", "path": "history/vol-2026-11/h1_p4.jpg",
             "source_id": "photo-a", "rect": P4, "orientation": 1,
             "layouts": ["L4"], "sha256": sha_h1},
        ],
        "existing_archive": [
            {"path": "existing/draft_L3.jpg", "layout_id": "L3",
             "claimed_orientation": 1, "sha256": sha_draft},
        ],
        "tickets": [],
    }

    audit_path = os.path.join(root, "audit.json")
    with open(audit_path, "w", encoding="utf-8") as fh:
        json.dump(audit, fh, ensure_ascii=False, indent=2)
    paths["audit"] = audit_path

    tight = json.loads(json.dumps(audit))
    tight["quota_new_jpegs"] = 2
    tight_path = os.path.join(root, "audit_quota2.json")
    with open(tight_path, "w", encoding="utf-8") as fh:
        json.dump(tight, fh, ensure_ascii=False, indent=2)
    paths["audit_quota2"] = tight_path

    ticket = {
        "ticket_id": "T1-late-20261210",
        "issued_at": "2026-12-10T09:00:00+08:00",
        "affects": ["L2"],
        "patch": {"corner_order": [[2, 1, 4, 3]]},
        "note": "后到签票：L2 改认 [2,1,4,3]（EXIF=2），仅影响 L2 的许可。",
    }
    ticket_dir = os.path.join(root, "tickets")
    os.makedirs(ticket_dir, exist_ok=True)
    ticket_path = os.path.join(ticket_dir, "ticket_T1.json")
    with open(ticket_path, "w", encoding="utf-8") as fh:
        json.dump(ticket, fh, ensure_ascii=False, indent=2)
    paths["ticket"] = ticket_path
    return paths
