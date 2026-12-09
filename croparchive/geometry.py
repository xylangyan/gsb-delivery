"""Geometry, EXIF orientation transforms and corner-order (chirality) logic.

All pixel coordinates in the audit are interpreted in the JPEG *stored*
codestream grid unless the manifest declares ``coordinate_space: "display"``.
The orientation tables here are the canonical EXIF 1..8 stored-corner to
display-corner mappings; they are cross-checked against Pillow's
``ImageOps.exif_transpose`` in the test suite.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Corner roles in a stored crop grid and in the displayed image.
STORED_CORNERS = ("tl", "tr", "br", "bl")
DISPLAY_CORNERS = ("TL", "TR", "BR", "BL")  # clockwise from display top-left

# orientation -> {stored corner role: display corner position}
ORIENTATION_CORNER_MAP: Dict[int, Dict[str, str]] = {
    1: {"tl": "TL", "tr": "TR", "br": "BR", "bl": "BL"},
    2: {"tl": "TR", "tr": "TL", "br": "BL", "bl": "BR"},
    3: {"tl": "BR", "tr": "BL", "br": "TL", "bl": "TR"},
    4: {"tl": "BL", "tr": "BR", "br": "TR", "bl": "TL"},
    5: {"tl": "TL", "tr": "BL", "br": "BR", "bl": "TR"},
    6: {"tl": "TR", "tr": "BR", "br": "BL", "bl": "TL"},
    7: {"tl": "BR", "tr": "TR", "br": "TL", "bl": "BL"},
    8: {"tl": "BL", "tr": "TL", "br": "TR", "bl": "BR"},
}

# Whether an orientation is a proper rotation (chirality preserving) or a
# mirror (chirality reversing) in the dihedral group D4.
ORIENTATION_IS_MIRROR: Dict[int, bool] = {
    1: False, 2: True, 3: False, 4: True,
    5: True, 6: False, 7: True, 8: False,
}

VALID_ORIENTATIONS = tuple(range(1, 9))


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    def as_list(self) -> List[int]:
        return [self.x, self.y, self.w, self.h]

    def contains_point(self, px: int, py: int) -> bool:
        return self.x <= px < self.right and self.y <= py < self.bottom

    def corner_coords(self) -> Dict[str, Tuple[int, int]]:
        return {
            "tl": (self.x, self.y),
            "tr": (self.right - 1, self.y),
            "br": (self.right - 1, self.bottom - 1),
            "bl": (self.x, self.bottom - 1),
        }


def normalize_rect(value: Sequence[int] | Rect) -> Rect:
    if isinstance(value, Rect):
        return value
    if len(value) != 4:
        raise ValueError(f"rect must be [x, y, w, h], got {value!r}")
    x, y, w, h = (int(v) for v in value)
    return Rect(x, y, w, h)


def mcu_grid(rect: Rect, mcu_w: int, mcu_h: int) -> Tuple[int, int, int, int]:
    """Return (cx0, cy0, cw_mcu, ch_mcu) when the rect is MCU aligned."""
    if rect.x % mcu_w or rect.w % mcu_w or rect.y % mcu_h or rect.h % mcu_h:
        raise ValueError(
            f"rect {rect.as_list()} not aligned to MCU {mcu_w}x{mcu_h}"
        )
    return rect.x // mcu_w, rect.y // mcu_h, rect.w // mcu_w, rect.h // mcu_h


def invert_corner_map(orientation: int) -> Dict[str, str]:
    """Map display corner position -> stored corner role for an orientation."""
    mapping = ORIENTATION_CORNER_MAP[orientation]
    return {display: stored for stored, display in mapping.items()}


def displayed_corner_sequence(
    label_to_stored_corner: Dict[object, str],
    orientation: int,
    display_order: Sequence[str] = DISPLAY_CORNERS,
) -> Tuple[object, ...]:
    """Labels seen at display corners in clockwise order from display TL.

    ``label_to_stored_corner`` maps each numbered-corner label to its stored
    crop corner role (``tl``..``bl``), i.e. the audit's
    ``{"1": "tl", "2": "tr", ...}`` shape.  Labels bound to roles absent from
    the map are skipped.
    """
    role_to_label = {role: label for label, role in label_to_stored_corner.items()}
    inv = invert_corner_map(orientation)
    seq: List[object] = []
    for display_corner in display_order:
        stored_role = inv[display_corner]
        if stored_role in role_to_label:
            seq.append(role_to_label[stored_role])
    return tuple(seq)


def corner_labels_from_coordinates(
    labels: Dict[object, Sequence[int]], rect: Rect
) -> Dict[object, str]:
    """Assign labels given as source-pixel coordinates to crop corner roles.

    Returns a ``label -> role`` map for labels whose coordinate matches one of
    the rect's four corner pixels.  Labels elsewhere are ignored for corner
    order.
    """
    corners = rect.corner_coords()
    coord_to_role = {coord: role for role, coord in corners.items()}
    result: Dict[object, str] = {}
    for label, coord in labels.items():
        key = (int(coord[0]), int(coord[1]))
        if key in coord_to_role:
            result[label] = coord_to_role[key]
    return result


def sequence_chirality(sequence: Sequence[object],
                       reference: Optional[Sequence[object]] = None) -> str:
    """Classify a cyclic corner sequence as ``cw`` or ``ccw``.

    With no reference, the natural label order ``1,2,3,4`` around stored
    tl->tr->br->bl (clockwise in image coordinates) is the clockwise reference.
    Returns ``"cw"`` when the sequence is an even cyclic ordering of the
    reference, ``"ccw"`` when it is reversed (mirrored), and ``"unknown"``
    when the labels do not form the expected set.
    """
    seq = tuple(sequence)
    if reference is None:
        reference = (1, 2, 3, 4)
    ref = tuple(reference)
    if set(seq) != set(ref) or len(seq) != len(ref):
        return "unknown"
    n = len(ref)
    # Map each label to its index in the reference clockwise cycle.
    pos = {label: i for i, label in enumerate(ref)}
    indices = [pos[label] for label in seq]
    # Try cyclic rotations of indices and of reversed indices.
    for start in range(n):
        rotated = [indices[(start + k) % n] for k in range(n)]
        if rotated == list(range(n)):
            return "cw"
        if rotated == list(reversed(range(n))):
            return "ccw"
    return "unknown"


def orientation_choices_for_sequence(
    label_to_stored_corner: Dict[object, str],
    required_sequences: Iterable[Sequence[object]],
    allowed_orientations: Optional[Sequence[int]] = None,
) -> List[int]:
    """Return orientations whose displayed corner sequence is accepted."""
    required = {tuple(seq) for seq in required_sequences}
    choices: List[int] = []
    orientations = allowed_orientations or VALID_ORIENTATIONS
    for o in orientations:
        seq = displayed_corner_sequence(label_to_stored_corner, o)
        if seq in required:
            choices.append(o)
    return choices


def transform_display_rect_to_stored(rect: Rect, source_orientation: int) -> Rect:
    """Convert a rect given in the source's *displayed* view to stored coords.

    The audit normally uses stored coordinates; this is provided for manifests
    that quote positions as seen after the source's own EXIF orientation.
    Only axis-aligned rectangles under the 90-degree rotations are handled;
    mirrored orientations keep the same bounding rectangle dimensions.
    """
    o = source_orientation or 1
    if o in (1, 2, 3, 4):
        return rect  # same grid dimensions; mirroring does not move bounds
    # 90/270 rotations swap width and height.
    return Rect(rect.y, rect.x, rect.h, rect.w)
