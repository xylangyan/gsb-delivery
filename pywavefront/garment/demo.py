"""Generate the canonical two-panel garment scenario.

The generated project is the worked example from the task statement:

* ``panel_left`` is placed by an identity signed transform;
* ``panel_right`` is authored with the same local pattern and placed by a signed
  mirror across the center seam, so its winding is corrected on export;
* ticket ``seam_center`` pairs exactly the two true seam endpoint corners
  (left#v2 <-> right#v2 and left#v3 <-> right#v3), whose UVs differ;
* the middle seam corners (``v5`` on both pieces) coincide after mirroring but
  are deliberately **not** ticketed and therefore keep separate position ids;
* both MTLs define a material with display name ``fabric`` but different
  configurations (red vs blue, different shininess/map).

The helper :func:`make_degenerate_ticket` returns a new ticket that welds two
corners of one real triangle, for the failure/history reopen scenario.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Any, Dict, Optional

from .model import (CornerRef, ProjectManifest, SeamPair, SeamTicket,
                    PieceSpec, SeamRef, SignedTransform)
from .builder import atomic_write_text

DEFAULT_DEMO_SECRET = "gsb-garment-demo-secret"

LEFT_OBJ = """# Panel left - local pattern coordinates in cm.
# Center seam edge is the line x=0 (v2-v5-v3).
o PanelLeft
mtllib panel_left.mtl
usemtl fabric
v -2 0 0
v 0 0 0
v 0 2 0
v -2 2 0
v 0 1 0
vt 0.0 0.0
vt 1.0 0.0
vt 1.0 1.0
vt 0.0 1.0
vt 1.0 0.5
vn 0 0 1
f 1/1/1 2/2/1 5/5/1
f 1/1/1 5/5/1 4/4/1
f 5/5/1 3/3/1 4/4/1
"""

RIGHT_OBJ = """# Panel right - same local pattern, different UV sheet and material.
# The signed mirror-x placement maps the local x=-2 outer edge to world x=+2
# and keeps the x=0 seam edge coincident with panel_left.
o PanelRight
mtllib panel_right.mtl
usemtl fabric
v -2 0 0
v 0 0 0
v 0 2 0
v -2 2 0
v 0 1 0
vt 0.10 0.10
vt 0.50 0.00
vt 0.50 1.00
vt 0.00 1.00
vt 0.50 0.50
vn 0 0 1
f 1/1/1 2/2/1 5/5/1
f 1/1/1 5/5/1 4/4/1
f 5/5/1 3/3/1 4/4/1
"""

LEFT_MTL = """# Left panel material: display name "fabric", red configuration.
newmtl fabric
Ka 0.20 0.05 0.05
Kd 0.85 0.20 0.18
Ks 0.20 0.20 0.20
Ns 12.0
illum 1
map_Kd textures/fabric_red.png
"""

RIGHT_MTL = """# Right panel material: same display name "fabric", blue configuration.
newmtl fabric
Ka 0.05 0.08 0.20
Kd 0.18 0.35 0.85
Ks 0.40 0.40 0.50
Ns 80.0
illum 2
map_Kd textures/fabric_blue.png
"""


def write_solid_png(path: Path, rgb: tuple, size: int = 4) -> Path:
    """Write a tiny valid solid-color 8-bit RGB PNG (no external image libs)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    width = height = size
    raw = bytearray()
    for _ in range(height):
        raw.append(0)  # filter type 0 for each scanline
        for _ in range(width):
            raw.extend((int(rgb[0]), int(rgb[1]), int(rgb[2])))
    compressed = zlib.compress(bytes(raw), level=9)

    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + chunk_type + data
                + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", compressed)
           + chunk(b"IEND", b""))
    path.write_bytes(png)
    return path


def build_demo_manifest(secret: str = DEFAULT_DEMO_SECRET) -> ProjectManifest:
    left_transform = SignedTransform.identity(units="cm").sign(secret, "pattern-room")
    right_transform = SignedTransform.mirror(
        axis="x", translation=(0.0, 0.0, 0.0), units="cm").sign(secret, "pattern-room")
    return ProjectManifest(
        project_id="GSB1109-PERSONAL-62419-demo",
        name="Two-panel garment with signed center seam",
        units="cm",
        pieces=[
            PieceSpec(piece_id="panel_left", obj_path="pieces/panel_left.obj",
                      mtl_path="pieces/panel_left.mtl", role="left-panel",
                      display_name="Left panel", transform=left_transform),
            PieceSpec(piece_id="panel_right", obj_path="pieces/panel_right.obj",
                      mtl_path="pieces/panel_right.mtl", role="right-panel",
                      display_name="Right panel", transform=right_transform),
        ],
        seams=[SeamRef(seam_id="seam_center", ticket_path="tickets/seam_center.json")],
        metadata={"scenario": "two-panels-mirror-colliding-materials"},
    )


def build_demo_ticket(secret: str = DEFAULT_DEMO_SECRET,
                      ticket_id: str = "TKT-center-001") -> SeamTicket:
    ticket = SeamTicket(
        ticket_id=ticket_id, seam_id="seam_center", version=1,
        name="Signed center seam pairs", signed_by="pattern-room",
        metadata={"units": "cm", "note": "Only the two true seam endpoints are ticketed."},
        pairs=[
            SeamPair(id="S1-bottom",
                     first=CornerRef("panel_left", 2),
                     second=CornerRef("panel_right", 2),
                     note="bottom seam endpoint; shared position, distinct UVs"),
            SeamPair(id="S2-top",
                     first=CornerRef("panel_left", 3),
                     second=CornerRef("panel_right", 3),
                     note="top seam endpoint; shared position, distinct UVs"),
        ])
    return ticket.sign(secret, "pattern-room")


def make_degenerate_ticket(secret: Optional[str] = None,
                           seam_id: str = "seam_center",
                           ticket_id: str = "TKT-bad-degenerate") -> SeamTicket:
    """A new ticket that welds two corners of left triangle face #1.

    ``panel_left`` face 1 is ``f 1/1/1 2/2/1 5/5/1``; pairing v1 with v2 maps
    three corners onto two position groups, so the face degenerates.  The pair
    also carries the two non-coincident source coordinates, which the error
    reports as the conflicting geometry source.
    """
    ticket = SeamTicket(
        ticket_id=ticket_id, seam_id=seam_id, version=2,
        name="Bad ticket collapsing a real triangle",
        pairs=[
            SeamPair(id="S1-bottom",
                     first=CornerRef("panel_left", 2),
                     second=CornerRef("panel_right", 2)),
            SeamPair(id="S2-top",
                     first=CornerRef("panel_left", 3),
                     second=CornerRef("panel_right", 3)),
            SeamPair(id="S3-bad-collapse",
                     first=CornerRef("panel_left", 1),
                     second=CornerRef("panel_left", 2),
                     note="welds two corners of the same real face F001"),
        ])
    if secret is not None:
        ticket.sign(secret, "pattern-room")
    return ticket


def write_demo_project(target_dir: Any, secret: str = DEFAULT_DEMO_SECRET) -> Path:
    """Materialize the complete demo project and return its root path."""
    root = Path(target_dir)
    (root / "pieces" / "textures").mkdir(parents=True, exist_ok=True)
    (root / "tickets").mkdir(parents=True, exist_ok=True)
    (root / "history").mkdir(parents=True, exist_ok=True)
    (root / "archive").mkdir(parents=True, exist_ok=True)
    (root / "versions").mkdir(parents=True, exist_ok=True)

    atomic_write_text(root / "pieces" / "panel_left.obj", LEFT_OBJ)
    atomic_write_text(root / "pieces" / "panel_left.mtl", LEFT_MTL)
    atomic_write_text(root / "pieces" / "panel_right.obj", RIGHT_OBJ)
    atomic_write_text(root / "pieces" / "panel_right.mtl", RIGHT_MTL)
    write_solid_png(root / "pieces" / "textures" / "fabric_red.png", (200, 51, 46))
    write_solid_png(root / "pieces" / "textures" / "fabric_blue.png", (46, 89, 217))

    manifest = build_demo_manifest(secret)
    atomic_write_text(root / "project.json", manifest.to_json())
    ticket = build_demo_ticket(secret)
    atomic_write_text(root / "tickets" / "seam_center.json", ticket.to_json())
    history = root / "history" / "session.jsonl"
    if not history.exists():
        history.touch()
    return root
