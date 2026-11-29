"""Witness volumes for the "insufficient material" verdict.

When the surviving originals allow both percolating and non-percolating
fillings, one witness volume per case is filed. Large pieces usually miss
only a few thin segments while everything else is already determined, so a
witness covers only the bounding box of the undetermined voxels -- never a
full re-write of the whole volume per filling.

Each witness is a genuine MRC file (openable with :func:`mrcfile.open`)
plus a JSON sidecar. The sidecar records the lab placement, the filling
values and the provenance (which fine cells come from which registered
original) for duty review. :func:`verify_witness` reloads the MRC with
mrcfile, merges it with the determined cells and checks every original
coarse count and determined fine cell back.
"""

from __future__ import annotations

import json
from pathlib import Path

import mrcfile
import numpy as np

from .model import LabCoord, Lattice
from .solve import percolates, pore_set


def _bbox(voxels: list[LabCoord]) -> tuple[LabCoord, LabCoord]:
    origin = tuple(min(v[a] for v in voxels) for a in range(3))
    shape = tuple(max(v[a] for v in voxels) - origin[a] + 1 for a in range(3))
    return origin, shape


def write_witness(
    lattice: Lattice,
    filling: dict[LabCoord, int],
    case: str,
    path: str | Path,
    face_axis: int = 0,
    free_value: int = 0,
) -> Path:
    """Write one witness MRC plus its JSON sidecar; returns the MRC path.

    The volume holds the lab state (1=pore, 0=solid) of the bounding box
    of the undetermined voxels only. The MRC header carries the box origin
    in ``nxstart``/``nystart``/``nzstart`` and human-readable provenance in
    the labels.
    """
    path = Path(path)
    undetermined = sorted(filling)
    origin, box_shape = _bbox(undetermined)

    volume = np.zeros(box_shape, dtype=np.int8)
    determined_lookup = lattice.determined
    for lab in undetermined:
        local = tuple(lab[a] - origin[a] for a in range(3))
        volume[local] = filling[lab]
    # Determined voxels that fall inside the box keep their registered value.
    for lab in np.ndindex(box_shape):
        lab_coord = tuple(lab[a] + origin[a] for a in range(3))
        known = determined_lookup.get(lab_coord)
        if known is not None:
            volume[lab] = known[0]

    # MRC volumes are stored (z, y, x); the lab grid is (x, y, z).
    mrc_data = np.transpose(volume, (2, 1, 0))
    with mrcfile.new(path, mrc_data, overwrite=True) as mrc:
        mrc.set_volume()
        mrc.header.nxstart = origin[0]
        mrc.header.nystart = origin[1]
        mrc.header.nzstart = origin[2]
        mrc.add_label(f"porecheck witness case={case}")
        mrc.add_label(
            f"lab origin x={origin[0]} y={origin[1]} z={origin[2]} "
            f"(nxstart/nystart/nzstart)"
        )
        block_ids = sorted({b.block_id for b in lattice.blocks})
        mrc.add_label("registered originals: " + ",".join(block_ids)[:60])
        mrc.update_header_from_data()

    sources = lattice.voxel_sources()
    sidecar = {
        "case": case,
        "lab_shape": list(lattice.shape),
        "face_axis": face_axis,
        "bbox_origin": list(origin),
        "bbox_shape": list(box_shape),
        "mrc_axis_order": "mrc data axes (z, y, x) = lab axes (x, y, z) transposed",
        "free_value": free_value,
        "fills": [
            {
                "voxel": list(lab),
                "value": int(filling[lab]),
                "constrained_by": sources.get(lab, []),
            }
            for lab in undetermined
        ],
        "determined_cells": [
            {"voxel": list(lab), "value": value, "source": block_id}
            for lab, (value, block_id) in sorted(lattice.determined.items())
        ],
    }
    sidecar_path = path.with_suffix(path.suffix + ".json")
    sidecar_path.write_text(json.dumps(sidecar, indent=2))
    return path


def verify_witness(
    lattice: Lattice,
    path: str | Path,
    face_axis: int = 0,
) -> dict:
    """Reload a witness with mrcfile and check it against the registry.

    Rebuilds the full lab filling (determined cells plus the witness
    patch), then re-checks every registered coarse count, every determined
    fine cell and the claimed percolation case. Returns a report dict with
    an overall ``ok`` flag.
    """
    path = Path(path)
    sidecar = json.loads(path.with_suffix(path.suffix + ".json").read_text())
    origin = tuple(sidecar["bbox_origin"])

    with mrcfile.open(path) as mrc:
        mrc_data = np.asarray(mrc.data)
        starts = (
            int(mrc.header.nxstart),
            int(mrc.header.nystart),
            int(mrc.header.nzstart),
        )
    volume = np.transpose(mrc_data, (2, 1, 0))  # back to lab (x, y, z)

    report: dict = {"path": str(path), "checks": [], "ok": True}

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        report["ok"] = report["ok"] and ok

    check("header origin matches sidecar", starts == origin, f"{starts} vs {origin}")

    filling = {tuple(f["voxel"]): int(f["value"]) for f in sidecar["fills"]}
    for lab, value in filling.items():
        local = tuple(lab[a] - origin[a] for a in range(3))
        in_box = all(0 <= local[a] < volume.shape[a] for a in range(3))
        check(
            f"fill {lab} == {value}",
            in_box and int(volume[local]) == value,
            f"volume holds {int(volume[local]) if in_box else 'out of box'}",
        )

    # Rebuild the full lab state and re-check every original.
    pores = pore_set(lattice, filling, free_value=int(sidecar["free_value"]))
    state: dict[LabCoord, int] = {}
    for lab in np.ndindex(tuple(lattice.shape)):
        state[lab] = 1 if lab in pores else 0

    for block in lattice.blocks:
        if block.kind == "coarse":
            for index, voxels in block.iter_cells():
                total = sum(state[lab] for lab in voxels)
                check(
                    f"count {block.block_id}{index} == {int(block.data[index])}",
                    total == int(block.data[index]),
                    f"rebuilt {total}",
                )
        else:
            for index, voxels in block.iter_cells():
                for lab in voxels:
                    check(
                        f"fine {block.block_id}{lab} == {int(block.data[index])}",
                        state[lab] == int(block.data[index]),
                        f"rebuilt {state[lab]}",
                    )

    actual = percolates(pores, lattice.shape, face_axis)
    claimed = sidecar["case"] == "percolating"
    check(
        f"percolation case {sidecar['case']}",
        actual == claimed,
        f"recomputed percolates={actual}",
    )
    return report
