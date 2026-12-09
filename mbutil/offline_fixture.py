"""Deterministic offline-map fixture, spec and patch helpers.

Scenario
--------
z0 has one world image (body ``W``) with a four-quadrant UTFGrid.

z1 has three present tiles and one hole:

* ``z1/0/0`` and ``z1/1/0`` use the *same* image body ``P`` but carry
  different UTFGrids.  Their pixels are identical, yet a click on each
  must report that tile's own cells.
* ``z1/0/1`` uses body ``B`` with a real (all blank) grid; ``z1/1/1`` is
  absent and falls back to the z0 world image.

z2 adds:

* native ``z2/0/0`` and ``z2/1/0`` (body ``C``, different grids);
* native ``z2/0/1`` (body ``B``, blank grid) and ``z2/1/1`` (body ``B``,
  *no grid at all*), so "real blank" and "no grid" are distinguishable;
* four absent right-half children sampling the four quadrants of the
  single ``z1/1/0`` image ``P``;
* four absent lower-left children sampling four crops of the blank-grid
  ``z1/0/1`` image ``B``;
* four absent lower-right children falling two levels onto four distinct
  crops of the z0 world image ``W``.

z3 has native ``z3/0/0`` (body ``C``, no grid) and ``z3/1/0`` (body ``C``,
grid ``childR``), plus holes falling one level to z2 crops and, in the
lower-right, three levels onto ``W`` crops.  The approved patch replaces
exactly ``z3/1/0``.

The spec emitted next to the archive is generated from the design tables,
independently of the resolver, so read-back checks compare two paths.
"""

import json
import os

from . import offline_build as mbt
from . import png

TILE = 256
PALETTE = [
    (26, 42, 58),      # 0 ocean
    (222, 228, 196),   # 1 land
    (192, 210, 164),   # 2 land shade
    (188, 228, 236),   # 3 water shade
    (255, 255, 255),   # 4 roads
    (64, 78, 94),      # 5 coast
    (250, 236, 170),   # 6 sand
    (86, 138, 74),     # 7 forest
    (148, 176, 120),   # 8 meadow
    (120, 164, 200),   # 9 river
    (236, 120, 96),    # 10 city
    (240, 196, 80),    # 11 city light
]

BODY_NAMES = ("W", "P", "B", "C", "D")


def _world_index(x, y):
    if x < 4 or y < 4 or x >= TILE - 4 or y >= TILE - 4:
        return 5
    quadrant = (1 if y >= TILE // 2 else 0) * 2 + (1 if x >= TILE // 2 else 0)
    base = (0, 1, 2, 3)[quadrant]
    if ((x // 16) + (y // 16)) % 5 == 0:
        return 4
    if ((x // 32) * 3 + (y // 32)) % 7 == 0:
        return 8
    return base


def _parent_index(x, y):
    if x < 4 or y < 4 or x >= TILE - 4 or y >= TILE - 4:
        return 5
    quadrant = (1 if y >= TILE // 2 else 0) * 2 + (1 if x >= TILE // 2 else 0)
    base = (1, 2, 3, 6)[quadrant]
    if ((x // 16) + (y // 16)) % 4 == 0:
        return 4
    if ((x // 8) * 5 + (y // 8)) % 11 == 0:
        return 5
    return base


def _shared_index(x, y):
    if x < 3 or y < 3 or x >= TILE - 3 or y >= TILE - 3:
        return 5
    if (x // 32 + y // 32) % 2:
        return 9
    if ((x // 16) + (y // 16)) % 3 == 0:
        return 3
    return 11


def _child_index(x, y):
    if x < 2 or y < 2 or x >= TILE - 2 or y >= TILE - 2:
        return 5
    if (x // 16 + y // 16) % 4 == 0:
        return 4
    if (x // 8 + y // 8) % 5 == 0:
        return 8
    return 7


def _patched_index(x, y):
    if x < 2 or y < 2 or x >= TILE - 2 or y >= TILE - 2:
        return 10
    if (x // 24 + y // 24) % 3 == 0:
        return 11
    return 10


_INDEX_FUNCS = {
    "W": _world_index,
    "P": _parent_index,
    "B": _shared_index,
    "C": _child_index,
    "D": _patched_index,
}


_BODY_CACHE = {}


def body(name):
    """Render one designed image body (256x256 palette PNG)."""
    if name in _BODY_CACHE:
        return _BODY_CACHE[name]
    func = _INDEX_FUNCS[name]
    indices = bytearray(TILE * TILE)
    for y in range(TILE):
        base = y * TILE
        for x in range(TILE):
            indices[base + x] = func(x, y)
    data = png.encode_palette(TILE, TILE, indices, PALETTE)
    _BODY_CACHE[name] = data
    return data


_BODY_KEY_CACHE = {}


def body_key(name):
    if name not in _BODY_KEY_CACHE:
        _BODY_KEY_CACHE[name] = mbt.image_identity(body(name))[0]
    return _BODY_KEY_CACHE[name]


def expected_rgba(name, x, y):
    return tuple(PALETTE[_INDEX_FUNCS[name](x, y)])


GRID_QUADRANTS = {
    "world": ("world-nw", "world-ne", "world-sw", "world-se"),
    "left": ("left-nw", "left-ne", "left-sw", "left-se"),
    "right": ("right-alpha", "right-beta", "right-gamma", "right-delta"),
    "childL": ("childL-a", "childL-b", "childL-c", "childL-d"),
    "childR": ("childR-a", "childR-b", "childR-c", "childR-d"),
    "childA": ("childA-a", "childA-b", "childA-c", "childA-d"),
}


def grid_rows(keys):
    """Return encoded grid + values for four quadrant keys (NW,NE,SW,SE)."""
    codes = [mbt.grid_char(i) for i in range(1, 5)]
    rows = []
    for gy in range(mbt.GRID_CELLS):
        qy = 1 if gy >= mbt.GRID_CELLS // 2 else 0
        line = []
        for gx in range(mbt.GRID_CELLS):
            qx = 1 if gx >= mbt.GRID_CELLS // 2 else 0
            line.append(codes[qy * 2 + qx])
        rows.append("".join(line))
    quadrants = {name: "%d%d" % (index % 2, index // 2)
                 for index, name in enumerate(keys)}
    data = {name: {"name": name, "quadrant": quadrants[name]}
            for name in keys}
    return mbt.encode_grid(rows, [""] + list(keys)), data


def blank_grid_spec():
    return mbt.encode_grid([" " * mbt.GRID_CELLS] * mbt.GRID_CELLS, [""]), {}


class Scene(object):
    def __init__(self):
        self.maps = {}           # (z,x,y) -> (body_name, grid_name or None)
        self.grids = {}          # grid_name -> (encoded, data)
        self.grid_ids = {}       # grid_name -> grid id
        self.image_keys = {name: body_key(name) for name in BODY_NAMES}

    def add(self, z, x, y, body_name, grid_name=None):
        self.maps[(z, x, y)] = (body_name, grid_name)

    def resolve_design(self, z, x, y):
        """Design-level nearest image lookup, independent of the reader."""
        for az in range(z, -1, -1):
            delta = z - az
            ax, ay = x >> delta, y >> delta
            entry = self.maps.get((az, ax, ay))
            if entry is None:
                continue
            body_name, grid_name = entry
            if body_name is None:
                continue
            size = TILE >> delta
            return {
                "image": body_name,
                "image_key": self.image_keys[body_name],
                "image_zoom": az,
                "image_column": ax,
                "image_row": ay,
                "src_x": (x - (ax << delta)) * size,
                "src_y": (y - (ay << delta)) * size,
                "src_size": size,
                "scale": 1 << delta,
                "grid": grid_name,
            }
        return None


def make_scene(patched=False):
    scene = Scene()
    # z0 world image with a four-quadrant grid.
    scene.add(0, 0, 0, "W", "world")
    # z1: identical bodies P reused with two different grids, one blank-grid
    # tile, and one hole that falls back to the world.
    scene.add(1, 0, 0, "P", "left")
    scene.add(1, 1, 0, "P", "right")
    scene.add(1, 0, 1, "B", "blank")
    # z2 native tiles.
    scene.add(2, 0, 0, "C", "childL")
    scene.add(2, 1, 0, "C", "childR")
    scene.add(2, 0, 1, "B", "blank")
    scene.add(2, 1, 1, "B", None)
    # z3 native tiles.  The approved patch replaces exactly one location,
    # z3/1/0, and leaves every other map row untouched.
    scene.add(3, 0, 0, "C", None)
    if patched:
        scene.add(3, 1, 0, "D", "right")
    else:
        scene.add(3, 1, 0, "C", "childR")

    scene.grids["world"] = grid_rows(GRID_QUADRANTS["world"])
    scene.grids["left"] = grid_rows(GRID_QUADRANTS["left"])
    scene.grids["right"] = grid_rows(GRID_QUADRANTS["right"])
    scene.grids["childL"] = grid_rows(GRID_QUADRANTS["childL"])
    scene.grids["childR"] = grid_rows(GRID_QUADRANTS["childR"])
    scene.grids["blank"] = blank_grid_spec()
    return scene


def deletion_scene():
    """The z2/1/0 tile is removed; its z3 children now share one parent crop."""
    scene = make_scene()
    del scene.maps[(2, 1, 0)]
    return scene




def expected_probe(scene, probe, grid_override=None):
    """Compute the expected read-back result from the design tables.

    ``grid_override`` maps a tile position to a replacement grid name and
    is used only to describe deliberately broken counterfactual archives.
    """
    z, x, y, px, py = probe["zoom"], probe["tile"][0], probe["tile"][1], probe["pixel"][0], probe["pixel"][1]
    design = scene.resolve_design(z, x, y)
    if design is None:
        return {"status": "missing-image"}
    sx = design["src_x"] + min(design["src_size"] - 1, px * design["src_size"] // TILE)
    sy = design["src_y"] + min(design["src_size"] - 1, py * design["src_size"] // TILE)
    rgba = expected_rgba(design["image"], sx, sy)
    grid_name = design["grid"]
    if grid_override is not None:
        grid_name = grid_override.get((z, x, y), grid_name)
    if grid_name is None:
        return {"rgba": rgba, "status": "missing", "key": None,
                "grid_present": False, "image": design["image_key"],
                "image_zoom": design["image_zoom"],
                "image_column": design["image_column"],
                "image_row": design["image_row"],
                "grid": None, "value": None,
                "src": [sx, sy], "src_rect": [design["src_x"], design["src_y"],
                                              design["src_size"], design["src_size"]]}
    encoded, data = scene.grids[grid_name]
    gx = min(mbt.GRID_CELLS - 1, sx * mbt.GRID_CELLS // TILE)
    gy = min(mbt.GRID_CELLS - 1, sy * mbt.GRID_CELLS // TILE)
    char = encoded["grid"][gy][gx]
    key = encoded["keys"][ord(char) - 32]
    status = "hit" if key else "blank"
    return {"rgba": rgba, "status": status, "key": key or None,
            "grid_present": True, "image": design["image_key"],
            "image_zoom": design["image_zoom"],
            "image_column": design["image_column"],
            "image_row": design["image_row"],
            "grid": grid_name,
            "value": dict(data[key]) if key else None,
            "src": [sx, sy], "src_rect": [design["src_x"], design["src_y"],
                                          design["src_size"], design["src_size"]]}


def probes():
    """Fixed click set covering zoom levels, edges, crops and grid states."""
    return [
        # z0 world, edges included.
        {"id": "z0-world-center", "zoom": 0, "tile": [0, 0], "pixel": [128, 128]},
        {"id": "z0-world-corner", "zoom": 0, "tile": [0, 0], "pixel": [255, 255]},

        # z1 identical body P, two distinct grids.
        {"id": "z1-left-nw", "zoom": 1, "tile": [0, 0], "pixel": [10, 10]},
        {"id": "z1-left-ne", "zoom": 1, "tile": [0, 0], "pixel": [200, 10]},
        {"id": "z1-left-sw", "zoom": 1, "tile": [0, 0], "pixel": [10, 200]},
        {"id": "z1-left-se", "zoom": 1, "tile": [0, 0], "pixel": [200, 200]},
        {"id": "z1-left-edge", "zoom": 1, "tile": [0, 0], "pixel": [255, 127]},
        {"id": "z1-right-nw", "zoom": 1, "tile": [1, 0], "pixel": [10, 10]},
        {"id": "z1-right-ne", "zoom": 1, "tile": [1, 0], "pixel": [200, 10]},
        {"id": "z1-right-sw", "zoom": 1, "tile": [1, 0], "pixel": [10, 200]},
        {"id": "z1-right-se", "zoom": 1, "tile": [1, 0], "pixel": [200, 200]},
        {"id": "z1-blank-grid", "zoom": 1, "tile": [0, 1], "pixel": [64, 64]},

        # z1 hole -> z0 world at the same zoom, four quadrant crops.
        {"id": "z1-world-fallback-nw", "zoom": 1, "tile": [1, 1], "pixel": [32, 32]},
        {"id": "z1-world-fallback-ne", "zoom": 1, "tile": [1, 1], "pixel": [220, 32]},
        {"id": "z1-world-fallback-sw", "zoom": 1, "tile": [1, 1], "pixel": [32, 220]},
        {"id": "z1-world-fallback-se", "zoom": 1, "tile": [1, 1], "pixel": [220, 220]},

        # z2 native children and their edges.
        {"id": "z2-native-nw", "zoom": 2, "tile": [0, 0], "pixel": [40, 40]},
        {"id": "z2-native-se", "zoom": 2, "tile": [1, 0], "pixel": [210, 210]},
        {"id": "z2-native-edge0", "zoom": 2, "tile": [0, 0], "pixel": [0, 0]},
        {"id": "z2-native-edge255", "zoom": 2, "tile": [0, 0], "pixel": [255, 255]},

        # z2 blank-grid native vs no-grid native (same body B).
        {"id": "z2-blank-grid", "zoom": 2, "tile": [0, 1], "pixel": [127, 127]},
        {"id": "z2-no-grid", "zoom": 2, "tile": [1, 1], "pixel": [127, 127]},

        # z2 right half: four crops of the one z1/1/0 image P.
        {"id": "z2-parent-crop-nw", "zoom": 2, "tile": [2, 0], "pixel": [32, 8]},
        {"id": "z2-parent-crop-ne", "zoom": 2, "tile": [3, 0], "pixel": [32, 8]},
        {"id": "z2-parent-crop-sw", "zoom": 2, "tile": [2, 1], "pixel": [32, 8]},
        {"id": "z2-parent-crop-se", "zoom": 2, "tile": [3, 1], "pixel": [32, 8]},
        {"id": "z2-crop-edge-inside", "zoom": 2, "tile": [2, 0], "pixel": [255, 255]},
        {"id": "z2-crop-edge-outside", "zoom": 2, "tile": [2, 0], "pixel": [0, 255]},

        # z2 lower-left: four crops of the blank-grid z1/0/1 image B.
        {"id": "z2-blank-parent-nw", "zoom": 2, "tile": [0, 2], "pixel": [64, 64]},
        {"id": "z2-blank-parent-ne", "zoom": 2, "tile": [1, 2], "pixel": [64, 64]},
        {"id": "z2-blank-parent-sw", "zoom": 2, "tile": [0, 3], "pixel": [64, 64]},
        {"id": "z2-blank-parent-se", "zoom": 2, "tile": [1, 3], "pixel": [220, 220]},

        # z2 lower-right: two levels onto the z0 world W, four crops.
        {"id": "z2-world-crop-nw", "zoom": 2, "tile": [2, 2], "pixel": [64, 64]},
        {"id": "z2-world-crop-ne", "zoom": 2, "tile": [3, 2], "pixel": [64, 64]},
        {"id": "z2-world-crop-sw", "zoom": 2, "tile": [2, 3], "pixel": [64, 64]},
        {"id": "z2-world-crop-se", "zoom": 2, "tile": [3, 3], "pixel": [64, 64]},

        # Cross-zoom pairs: same world pixel, same parent crop, different
        # zoom.  Each click alone is correct; the pair exposes a sequence
        # conflict if ancestor cropping is wrong.
        {"id": "xzoom-z2-native-p64", "zoom": 2, "tile": [1, 0], "pixel": [64, 64]},
        {"id": "xzoom-z3-child-p128", "zoom": 3, "tile": [2, 0], "pixel": [128, 128]},
        {"id": "xzoom-z2-p-right-p64", "zoom": 2, "tile": [3, 0], "pixel": [64, 64]},
        {"id": "xzoom-z3-p-right-p128", "zoom": 3, "tile": [6, 0], "pixel": [128, 128]},
        {"id": "xzoom-z2-blank-p64", "zoom": 2, "tile": [0, 2], "pixel": [64, 64]},
        {"id": "xzoom-z3-blank-p128", "zoom": 3, "tile": [0, 4], "pixel": [128, 128]},
        {"id": "xzoom-z2-world-p64", "zoom": 2, "tile": [2, 2], "pixel": [64, 64]},
        {"id": "xzoom-z3-world-p128", "zoom": 3, "tile": [4, 4], "pixel": [128, 128]},

        # z3 native, one gridless and one gridded (identical bodies).
        {"id": "z3-native-no-grid", "zoom": 3, "tile": [0, 0], "pixel": [32, 32]},
        {"id": "z3-native-grid", "zoom": 3, "tile": [1, 0], "pixel": [32, 32]},

        # z3 holes -> one level to z2 C crops (left half) and B blanks (left
        # lower), plus the z2 B no-grid tile at [1,1].
        {"id": "z3-parent-crop-nw", "zoom": 3, "tile": [0, 1], "pixel": [17, 17]},
        {"id": "z3-parent-crop-ne", "zoom": 3, "tile": [1, 1], "pixel": [240, 17]},
        {"id": "z3-parent-crop-sw", "zoom": 3, "tile": [0, 1], "pixel": [17, 240]},
        {"id": "z3-parent-crop-se", "zoom": 3, "tile": [1, 1], "pixel": [240, 240]},
        {"id": "z3-crop-edge", "zoom": 3, "tile": [1, 1], "pixel": [255, 255]},
        {"id": "z3-crop-scale", "zoom": 3, "tile": [0, 0], "pixel": [254, 1]},
        {"id": "z3-no-grid-parent", "zoom": 3, "tile": [2, 3], "pixel": [40, 40]},
        {"id": "z3-blank-parent", "zoom": 3, "tile": [0, 3], "pixel": [40, 40]},

        # z3 lower-right: three levels onto the z0 world W, four crops.
        {"id": "z3-world-crop-nw", "zoom": 3, "tile": [4, 4], "pixel": [64, 64]},
        {"id": "z3-world-crop-ne", "zoom": 3, "tile": [5, 4], "pixel": [64, 64]},
        {"id": "z3-world-crop-sw", "zoom": 3, "tile": [4, 5], "pixel": [64, 64]},
        {"id": "z3-world-crop-se", "zoom": 3, "tile": [5, 5], "pixel": [64, 64]},
    ]


def deletion_probes():
    """Clicks inside and around the deleted z2/1/0 tile and its z3 children."""
    return [
        {"id": "deleted-area-z2-nw", "zoom": 2, "tile": [1, 0], "pixel": [64, 64]},
        {"id": "deleted-area-z2-sw", "zoom": 2, "tile": [1, 0], "pixel": [64, 192]},
        {"id": "deleted-children-nw", "zoom": 3, "tile": [2, 0], "pixel": [32, 32]},
        {"id": "deleted-children-ne", "zoom": 3, "tile": [3, 0], "pixel": [224, 32]},
        {"id": "deleted-children-sw", "zoom": 3, "tile": [2, 1], "pixel": [32, 224]},
        {"id": "deleted-children-se", "zoom": 3, "tile": [3, 1], "pixel": [224, 224]},
        {"id": "deleted-neighbor", "zoom": 2, "tile": [0, 0], "pixel": [140, 140]},
    ]


def _control_spec(scene):
    """Expected results for deliberate counterfactual archives.

    The counterfactual fixes a shared image to one of its tiles' grids, the
    way an image-keyed cache would.  Its expected hit keys therefore follow
    the first tile that painted each body, not each tile's own grid.
    """
    first = {}
    for (z, x, y), (body_name, grid_name) in sorted(scene.maps.items()):
        key = (body_name, grid_name)
        first.setdefault(body_name, grid_name)
    override = {}
    for (z, x, y), (body_name, grid_name) in sorted(scene.maps.items()):
        override[(z, x, y)] = first[body_name]
    broken = []
    for probe in probes():
        design = scene.resolve_design(probe["zoom"], probe["tile"][0],
                                      probe["tile"][1])
        if design is None or design["grid"] is None:
            continue
        intended = expected_probe(scene, probe)
        actual = expected_probe(scene, probe, grid_override=override)
        if intended.get("key") != actual.get("key"):
            broken.append({
                "id": probe["id"],
                "zoom": probe["zoom"],
                "tile": probe["tile"],
                "pixel": probe["pixel"],
                "rgba": list(intended["rgba"]),
                "intended_key": intended.get("key"),
                "image_keyed_key": actual.get("key"),
                "intended_grid": design["grid"],
                "image_keyed_grid": first[design["image"]],
            })
    return {
        "image_keyed_grid": {
            "shared_image": scene.image_keys["P"],
            "conflicts": broken,
            "exact": {
                "click_a": {"zoom": 1, "tile": [0, 0], "pixel": [200, 10],
                            "pixel_rgba": [255, 255, 255],
                            "hit": "left-ne"},
                "click_b": {"zoom": 1, "tile": [1, 0], "pixel": [200, 10],
                            "pixel_rgba": [255, 255, 255],
                            "hit": "right-beta",
                            "wrong_hit": "left-ne"},
                "why": "same world pixels from one shared image, different grids",
            },
            "explanation": (
                "z1/0/0 and z1/1/0 have identical P pixels but distinct "
                "grids left/right.  Binding the grid to the shared body "
                "makes clicks on z1/1/0 report left cells."),
        },
        "cached_parent_crop": {
            "pair": ["z2-parent-crop-nw", "z2-parent-crop-se"],
            "pixels": [[32, 8], [32, 8]],
            "tiles": [[2, 0], [3, 1]],
            "source_pixels": [[16, 4], [144, 132]],
            "rgba": [list(expected_probe(scene, probe)["rgba"])
                     for probe in probes() if probe["id"] in
                     ("z2-parent-crop-nw", "z2-parent-crop-se")],
            "explanation": (
                "Both clicks are in one P body but different quadrants. "
                "A cached whole-parent render uses the same source pixel "
                "for both and reports identical bytes, while the correct "
                "crops differ."),
        },
    }


def _deletion_shared_parent(scene):
    """Describe the parent crop window after the deletion.

    The four z3 leaves over the removed z2/1/0 tile all fall back to the
    z1/1/0 image P.  Their 64px crops are at the four quadrants of that
    parent, so one viewport can compare them and report any overlap.
    """
    shots = []
    for tile in ([2, 0], [2, 1], [3, 0], [3, 1]):
        design = scene.resolve_design(3, tile[0], tile[1])
        if design is None:
            continue
        shots.append({
            "tile": tile,
            "image": design["image"],
            "src_rect": [design["src_x"], design["src_y"], design["src_size"],
                         design["src_size"]],
            "pixel": [32, 32],
        })
    return {
        "tiles": shots,
        "note": "four leaf crops of one shared parent image; checked in one viewport",
    }


def build(path, spec_path=None, scene=None):
    scene = scene or make_scene()
    if os.path.exists(path):
        os.remove(path)
    con = mbt.connect_new(path)
    used = sorted(set(body_name for body_name, _ in scene.maps.values()))
    for name in used:
        mbt.add_image(con, body(name))
    for grid_name, (encoded, data) in sorted(scene.grids.items()):
        scene.grid_ids[grid_name] = mbt.store_grid(con, encoded, data)
    for (z, x, y), (body_name, grid_name) in sorted(scene.maps.items()):
        grid_id = scene.grid_ids[grid_name] if grid_name else None
        mbt.add_map(con, z, x, y, scene.image_keys[body_name], grid_id)
    mbt.set_metadata(con, {
        "name": "offline-zoom-fallback",
        "format": "png",
        "minzoom": "0",
        "maxzoom": "3",
        "bounds": "-180,-85.0511,180,85.0511",
        "type": "baselayer",
        "version": "1.0",
        "description": "shared parent images, identical child bodies, UTFGrid crops",
    })
    mbt.close(con)
    records = []
    for probe in probes():
        record = dict(probe)
        record["expected"] = expected_probe(scene, probe)
        records.append(record)
    spec = {
        "name": "offline-zoom-fallback",
        "rows": "xyz",
        "probes": records,
        "deletion": {
            "removed": [2, 1, 0],
            "probes": [dict(p, expected=expected_probe(deletion_scene(), p))
                       for p in deletion_probes()],
            "shared_parent": _deletion_shared_parent(deletion_scene()),
        },
        "patched": {
            "zoom": 3, "tile": [1, 0],
            "old_behavior": {"image": scene.image_keys["C"], "grid": "childR"},
            "new_behavior": {"image": body_key("D"), "grid": "right"},
            "probes": ([dict(p, expected=expected_probe(make_scene(patched=True), p))
                        for p in probes()]
                       + [dict(p, expected=expected_probe(make_scene(patched=True), p))
                          for p in patched_probes()]),
        },
        "grid_keys": {name: list(scene.grids[name][0]["keys"])
                      for name in sorted(scene.grids)},
        "grid_names": {scene.grid_ids[name]: name
                       for name in sorted(scene.grid_ids)},
        "inventory": {
            "%d/%d/%d" % (z, x, y): {"body": body_name, "grid": grid_name}
            for (z, x, y), (body_name, grid_name) in sorted(scene.maps.items())
        },
        "controls": {},
        "manifest": {
            "map_rows": len(scene.maps),
            "distinct_bodies": len(set(scene.image_keys[n] for n in
                                       set(b for b, _ in scene.maps.values()))),
            "grids": len(scene.grids),
            "ordered_layers": sorted(set(z for z, _, _ in scene.maps)),
        },
        "image_keys": scene.image_keys,
        "image_bytes": {
            name: len(mbt.image_identity(body(name))[1])
            for name in sorted(set(body_name for body_name, _
                                   in scene.maps.values()))},
    }
    spec["controls"] = _control_spec(scene)
    if spec_path:
        with open(spec_path, "w") as handle:
            json.dump(spec, handle, indent=2, sort_keys=True)
            handle.write("\n")
    return spec


def image_keyed_grid_control(source, destination):
    """Copy ``source`` and bind grids by image body instead of by tile.

    This models a cache keyed on ``tile_id`` for both pixels and hits.  Map
    rows and pixels are unchanged; clicks on two identical-looking children
    land on the same cached grid, so their hit cells swap.
    """
    con = mbt.open_copy(source, destination)
    rows = con.execute(
        "SELECT zoom_level, tile_column, tile_row, tile_id FROM map "
        "ORDER BY zoom_level, tile_column, tile_row").fetchall()
    first_grid = {}
    for zoom, column, tms_row, image in rows:
        existing = con.execute(
            "SELECT grid_id FROM map WHERE zoom_level=? AND tile_column=? "
            "AND tile_row=?", (zoom, column, tms_row)).fetchone()
        if image not in first_grid:
            first_grid[image] = existing[0] if existing else None
        con.execute(
            "UPDATE map SET grid_id=? WHERE zoom_level=? AND tile_column=? "
            "AND tile_row=?", (first_grid[image], zoom, column, tms_row))
    con.commit()
    mbt.close(con)



def remove_approved(source, destination):
    """Copy ``source`` and delete exactly the z2/1/0 map row (XYZ addressing)."""
    con = mbt.open_copy(source, destination)
    tms = (1 << 2) - 1 - 0
    con.execute("DELETE FROM map WHERE zoom_level=? AND tile_column=? "
                "AND tile_row=?", (2, 1, tms))
    con.commit()
    mbt.close(con)


def patched_probes():
    """Clicks on the one location replaced by the approved patch."""
    return [
        {"id": "patch-new-nw", "zoom": 3, "tile": [1, 0], "pixel": [10, 10]},
        {"id": "patch-new-ne", "zoom": 3, "tile": [1, 0], "pixel": [240, 10]},
        {"id": "patch-new-sw", "zoom": 3, "tile": [1, 0], "pixel": [10, 240]},
        {"id": "patch-new-se", "zoom": 3, "tile": [1, 0], "pixel": [240, 240]},
    ]


def patch_approved(source, destination):
    """Copy ``source`` and replace only the approved z3/1/0 map row."""
    con = mbt.open_copy(source, destination)
    key = mbt.add_image(con, body("D"))
    encoded, data = grid_rows(GRID_QUADRANTS["right"])
    grid_id = mbt.store_grid(con, encoded, data)
    mbt.add_map(con, 3, 1, 0, key, grid_id)
    mbt.close(con)
    return key
