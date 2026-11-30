"""Command line entry point for a real hoop-change job.

Job specification (JSON) example
--------------------------------

{
  "completed_up_to": 12,
  "old_hoop": {
    "name": "small_frame",
    "format": "dst",
    "local_rect": [0, 0, 100, 120],
    "allowed_datums": [[0, 0]],
    "grid": {"step": 1.0, "origin_x": 0.0, "origin_y": 0.0}
  },
  "new_hoop": {
    "name": "large_frame",
    "format": "exp",
    "local_rect": [0, 0, 200, 150],
    "allowed_datums": [[0, 0], [-20, -20]],
    "grid": {"step": 1.0}
  }
}

The source may be any format pyembroidery can read.  Outputs are the two
machine files, matching CSV/JSON review copies, the stitch ledger, and a
round-trip verification report.
"""

import argparse
import json
import os
import sys

from pyembroidery import EmbPattern

from hoop_split.frame_split import (
    Grid,
    Hoop,
    SpliceConflict,
    split_design,
    verify_round_trip,
    write_segments,
)


def _grid(spec):
    if not spec:
        return Grid()
    return Grid(
        step=spec.get("step", 1.0),
        origin_x=spec.get("origin_x", 0.0),
        origin_y=spec.get("origin_y", 0.0),
    )


def _hoop(spec):
    return Hoop(
        name=spec["name"],
        output_format=spec["format"],
        local_rect=spec["local_rect"],
        allowed_datums=[tuple(d) for d in spec["allowed_datums"]],
        grid=_grid(spec.get("grid")),
    )


def run(source_path, job_path, outdir):
    with open(job_path, "r", encoding="utf-8") as stream:
        job = json.load(stream)

    pattern = EmbPattern(source_path)
    old_hoop = _hoop(job["old_hoop"])
    new_hoop = _hoop(job["new_hoop"])
    completed_up_to = int(job["completed_up_to"])

    try:
        segments, ledger = split_design(
            pattern, old_hoop, new_hoop, completed_up_to
        )
    except SpliceConflict as conflict:
        report_path = os.path.join(outdir, "splice_conflict.json")
        os.makedirs(outdir, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "ok": False,
                    "message": str(conflict),
                    "conflicts": conflict.conflicts,
                },
                stream,
                indent=2,
                ensure_ascii=False,
            )
        print("splice infeasible; conflict report: %s" % report_path)
        print(json.dumps(conflict.conflicts, indent=2, ensure_ascii=False))
        return 2

    report = verify_round_trip(
        segments, [old_hoop, new_hoop], ledger
    )
    written, ledger_path = write_segments(
        segments, [old_hoop, new_hoop], ledger, outdir
    )
    report_path = os.path.join(outdir, "round_trip_report.json")
    with open(report_path, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False)

    print("ledger: %s" % ledger_path)
    print("round trip report: %s" % report_path)
    for path in written:
        print("wrote", os.path.relpath(path, outdir))
    if not report["ok"]:
        print("verification errors:", report["errors"])
        return 3
    print("verification OK")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Split a partially sewn design across two hoops."
    )
    parser.add_argument("source", help="source embroidery file")
    parser.add_argument("job", help="job specification JSON")
    parser.add_argument(
        "outdir", nargs="?", default="hoop_job_output",
        help="output directory",
    )
    args = parser.parse_args(argv)
    return run(args.source, args.job, args.outdir)


if __name__ == "__main__":
    sys.exit(main())
