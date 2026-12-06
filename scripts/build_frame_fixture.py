#!/usr/bin/env python3
"""Build the local GSB1109 frame-collection fixture and index manifests.

Run with the project virtualenv::

    .venv/bin/python scripts/build_frame_fixture.py

Outputs land in ``fixtures/frame_collection/``:

* ``frame_collection.thrift`` -- IDL used to write and decode the frames;
* ``primary-roll.bin`` -- the original overlapping dump with damaged middle;
* ``corrected-roll.bin`` -- the corrected roll containing the CF_MID slice;
* ``handoff.json`` / ``handoff-withdrawn.json`` -- signed boundaries and
  fragment byte ranges, with and without the correction evidence;
* ``conflict-roll-a.bin`` / ``conflict-roll-b.bin`` /
  ``conflict-handoff.json`` -- same-level conflicting evidence scenario;
* ``index.json`` / ``index-withdrawn.json`` / ``index-conflict.json`` --
  re-indexed manifests with provenance and real byte ranges;
* ``walkthrough.json`` -- query reports demonstrating every required fact.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from thriftpy2.frameindex import build_index  # noqa: E402
from thriftpy2.frameindex_scenario import (  # noqa: E402
    FIXTURE_DIR,
    build_collection_scenario,
    write_scenario_files,
)


def main() -> int:
    scenario = build_collection_scenario(write_files=False)
    out_dir = write_scenario_files(scenario, FIXTURE_DIR)

    idl_path = out_dir / "frame_collection.thrift"

    index = build_index(out_dir / "handoff.json", idl=idl_path)
    index.save(out_dir / "index.json")

    withdrawn = build_index(out_dir / "handoff-withdrawn.json", idl=idl_path)
    withdrawn.save(out_dir / "index-withdrawn.json")

    conflict = build_index(out_dir / "conflict-handoff.json", idl=idl_path)
    conflict.save(out_dir / "index-conflict.json")

    walkthrough = {
        "adopted": {
            "summary": index.summary(),
            "queries": {fid: index.locate(fid) for fid in
                        ("F0001", "F0002", "F0003")},
        },
        "withdrawn": {
            "summary": withdrawn.summary(),
            "queries": {fid: withdrawn.locate(fid) for fid in
                        ("F0001", "F0002", "F0003")},
        },
        "conflict": {
            "summary": conflict.summary(),
            "queries": {fid: conflict.locate(fid) for fid in
                        ("F0001", "F0002", "F0003")},
        },
        "fragment_geometry": scenario.notes,
    }
    (out_dir / "walkthrough.json").write_text(
        json.dumps(walkthrough, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")

    print(f"fixture written to {out_dir}")
    print("\n== adopted index ==")
    for frame in index.summary()["frames"]:
        print(f"  {frame['frame_id']} {frame['status']:20s} "
              f"{str(frame['protocol']):18s} method={frame['method']} "
              f"msg_seq={frame['seqid']} outer_seq={frame['outer_seq']} "
              f"range={frame['frame_range']}")
    print("\n== correction withdrawn ==")
    for frame in withdrawn.summary()["frames"]:
        print(f"  {frame['frame_id']} {frame['status']:20s} "
              f"reason={frame['reason']}")
    print("\n== same-level conflict ==")
    for frame in conflict.summary()["frames"]:
        print(f"  {frame['frame_id']} {frame['status']:20s} "
              f"reason={frame['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
