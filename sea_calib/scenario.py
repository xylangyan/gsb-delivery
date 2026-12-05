"""The GSB1109-PERSONAL-60076 demonstration scenario.

Four narrative stages are modelled as independent directory states so every
expected answer is checkable exactly:

1. ``stage1_baseline``      three boards (0,0),(5,1),(10,0) all approved on
                             the whole leg; geometric switches at 2.6/7.4;
                             plus the old-index decoy with a large box and a
                             far real coordinate.
2. ``stage2_locked``        the middle board is approved only on closed [4,6];
                             transitions follow the approval boundaries.
3. ``stage3_renumber_twin`` middle board gets a smaller original number and a
                             same-coordinate twin is approved only at x=5 with
                             an even smaller number.
4. ``final_live``           the full current directory: stage-3 numbering, the
                             readable-but-far decoy and one unreadable cold
                             object that leaves a range undecided.
"""

from __future__ import annotations

import json
from pathlib import Path

from .coldstore import ColdStore
from .directory import build_directory
from .geometry import fr
from .model import Approval, BoardRecord, Segment, SurveySpec

PROFILE_ORDER = [
    "stage1_baseline",
    "stage2_locked",
    "stage3_renumber_twin",
    "final_live",
]

POINT_STATIONS: dict[str, list[str]] = {
    "stage1_baseline": ["0", "2.6", "2.59", "2.61", "5", "7.4", "7.39", "7.41", "10"],
    "stage2_locked": ["0", "3.99", "4", "4.01", "5", "6", "6.01", "10"],
    "stage3_renumber_twin": ["4", "4.99", "5", "5.01", "6"],
    "final_live": ["0", "4", "5", "6", "9", "9.85", "9.9", "10"],
}

SEGMENT = Segment.from_points((0, 0), (10, 0))

FULL = Approval(fr(0), fr(10), True, True)
LOCKED_MIDDLE = Approval(fr(4), fr(6), True, True)
POINT_FIVE = Approval(fr(5), fr(5), True, True)

BBOX_START = (-0.2, -0.2, 0.2, 0.2)
BBOX_MIDDLE = (4.8, 0.8, 5.2, 1.2)
BBOX_TWIN = (4.9, 0.9, 5.1, 1.1)
BBOX_END = (9.8, -0.2, 10.2, 0.2)
BBOX_DECOY = (0, 3, 10, 100)
BBOX_UNREADABLE = (8.3, -0.6, 9.7, 0.6)

COLD_COORDINATES = {
    100: (0, 0, "start-side calibration board"),
    200: (5, 1, "middle calibration board (original number 200)"),
    7: (5, 1, "middle calibration board after renumbering to 7"),
    3: (5, 1, "twin board approved only at station 5 (original number 3)"),
    300: (10, 0, "end-side calibration board"),
    404: (5, 97, "old-index decoy: large box, real point far from the leg"),
}


def _board(
    local_id: int,
    orig_id: int,
    bbox: tuple[object, ...],
    approval: Approval,
    role: str,
) -> BoardRecord:
    return BoardRecord(
        local_id=local_id,
        orig_id=orig_id,
        bbox=tuple(fr(value) for value in bbox),  # type: ignore[arg-type]
        approval=approval,
        role=role,
    )


def build_spec(profile: str) -> SurveySpec:
    if profile == "stage1_baseline":
        boards = [
            _board(1, 100, BBOX_START, FULL, "start-side board at (0,0)"),
            _board(2, 200, BBOX_MIDDLE, FULL, "middle board at (5,1)"),
            _board(3, 300, BBOX_END, FULL, "end-side board at (10,0)"),
            _board(4, 404, BBOX_DECOY, FULL, "legacy large-box decoy, real point far"),
        ]
        return SurveySpec(profile, SEGMENT, boards)

    if profile == "stage2_locked":
        boards = [
            _board(1, 100, BBOX_START, FULL, "start-side board at (0,0)"),
            _board(2, 200, BBOX_MIDDLE, LOCKED_MIDDLE, "middle board at (5,1), approved [4,6]"),
            _board(3, 300, BBOX_END, FULL, "end-side board at (10,0)"),
        ]
        return SurveySpec(profile, SEGMENT, boards)

    if profile == "stage3_renumber_twin":
        boards = [
            _board(1, 100, BBOX_START, FULL, "start-side board at (0,0)"),
            _board(2, 7, BBOX_MIDDLE, LOCKED_MIDDLE, "renumbered middle board at (5,1), approved [4,6]"),
            _board(3, 300, BBOX_END, FULL, "end-side board at (10,0)"),
            _board(5, 3, BBOX_TWIN, POINT_FIVE, "same-coordinate twin approved only at x=5"),
        ]
        return SurveySpec(profile, SEGMENT, boards)

    if profile == "final_live":
        boards = [
            _board(1, 100, BBOX_START, FULL, "start-side board at (0,0)"),
            _board(2, 7, BBOX_MIDDLE, LOCKED_MIDDLE, "renumbered middle board at (5,1), approved [4,6]"),
            _board(3, 300, BBOX_END, FULL, "end-side board at (10,0)"),
            _board(4, 404, BBOX_DECOY, FULL, "legacy large-box decoy, real point far"),
            _board(5, 3, BBOX_TWIN, POINT_FIVE, "same-coordinate twin approved only at x=5"),
            _board(6, 707, BBOX_UNREADABLE, FULL, "unreadable cold object with a straddling box"),
        ]
        return SurveySpec(
            profile,
            SEGMENT,
            boards,
            unreadable_orig_ids=(707,),
        )

    raise KeyError(f"unknown profile {profile!r}")


def write_fixture(spec: SurveySpec, data_dir: str | Path, backend: str = "auto") -> dict:
    """Write manifest, cold-store bodies and the R-tree directory for a profile."""
    data_path = Path(data_dir)
    cold_path = data_path / "cold"
    cold_path.mkdir(parents=True, exist_ok=True)

    manifest = {
        "profile": spec.profile,
        "segment": {
            "p0": [str(spec.segment.p0[0]), str(spec.segment.p0[1])],
            "p1": [str(spec.segment.p1[0]), str(spec.segment.p1[1])],
            "length": str(spec.segment.length),
            "parameter": "station distance along the leg; for this horizontal leg equals x",
        },
        "unreadable_orig_ids": list(spec.unreadable_orig_ids),
        "boards": [board.as_dict() for board in spec.boards],
    }
    (data_path / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    for board in spec.boards:
        coordinate = COLD_COORDINATES.get(board.orig_id)
        if coordinate is None:
            continue
        x, y, label = coordinate
        payload = {"orig_id": board.orig_id, "x": x, "y": y, "label": label}
        (cold_path / board.cold_object_name()).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    _directory, info = build_directory(spec.boards, data_path, backend=backend)
    return info


def load_fixture(data_dir: str | Path, backend: str = "auto") -> tuple[SurveySpec, object, ColdStore, dict]:
    """Load a written fixture: manifest -> spec, directory -> backend, cold store."""
    data_path = Path(data_dir)
    manifest = json.loads((data_path / "manifest.json").read_text(encoding="utf-8"))

    segment = Segment.from_points(manifest["segment"]["p0"], manifest["segment"]["p1"])
    boards = []
    for item in manifest["boards"]:
        boards.append(
            BoardRecord(
                local_id=int(item["local_id"]),
                orig_id=int(item["orig_id"]),
                bbox=tuple(fr(v) for v in item["bbox"]),  # type: ignore[arg-type]
                approval=Approval.parse(item["approval"]),
                role=item.get("role", ""),
                cold_key=item.get("cold"),
            )
        )
    spec = SurveySpec(
        profile=manifest["profile"],
        segment=segment,
        boards=boards,
        unreadable_orig_ids=tuple(manifest.get("unreadable_orig_ids", [])),
    )

    from .directory import RtreeDirectory, PureBoxDirectory, rtree_available

    info = {"requested": backend, "rtree_native_available": rtree_available()}
    use_rtree = backend == "rtree" or (backend == "auto" and info["rtree_native_available"])
    rtree_prefix = data_path / "rtree" / "boards"
    if use_rtree and rtree_prefix.with_suffix(".idx").exists():
        directory = RtreeDirectory.open(rtree_prefix, [_entry_from(board) for board in boards])
        info["served_by"] = directory.backend
    else:
        directory = PureBoxDirectory.from_json(data_path / "box_index.json")
        info["served_by"] = directory.backend
    cold_store = ColdStore(data_path / "cold", unreadable_orig_ids=spec.unreadable_orig_ids)
    return spec, directory, cold_store, info


def _entry_from(board: BoardRecord):
    from .directory import Entry

    return Entry(board.local_id, board.bbox)
