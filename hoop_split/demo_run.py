"""Demo data and scenarios for the hoop-change splitter.

The design is synthetic but mirrors the workshop case:

* two side motifs whose usable areas overlap the frame-change boundary;
* a small leaf whose needle path runs inside the old hoop, outside it, and
  back inside -- the return stitches are still pending and must not be
  deleted merely because their coordinates fall in the old hoop rectangle;
* a completed anchor sitting half a machine step off the new hoop's grid,
  which is repaired by moving the empty jump target rather than a needle
  point;
* an infeasible mounting case used to demonstrate the conflict report and
  the minimal contiguous re-sew ranges.

Units are the native 1/10 mm integer units used by DST/EXP/JEF.
"""

import json
import os

from pyembroidery import EmbPattern, JUMP, STITCH, END

from hoop_split.frame_split import (
    Grid,
    Hoop,
    SpliceConflict,
    split_design,
    verify_round_trip,
    write_segments,
)


def build_design():
    """Needle path with an explicit small leaf crossing the frame boundary."""
    pattern = EmbPattern()
    pattern.add_thread("rgb(0,120,200)")

    # First motif, fully inside the small hoop.
    first_motif = [
        (10, 10),
        (20, 10),
        (30, 20),
        (40, 20),
        (50, 30),
        (60, 30),
        (70, 40),
        (80, 40),
    ]
    for x, y in first_motif:
        pattern.add_stitch_absolute(STITCH, x, y)

    # Empty move to the boundary motif (no needle drop on the way).
    pattern.add_stitch_absolute(JUMP, 90, 30)
    # Second motif sits on the shared boundary; every point is still inside
    # the small hoop and is part of the completed front half.
    second_motif = [
        (90, 30),
        (95, 35),
        (98, 40),
        (92, 45),
    ]
    for x, y in second_motif:
        pattern.add_stitch_absolute(STITCH, x, y)

    # Small leaf: inside old hoop -> outside -> back inside.  Every leaf
    # stitch is pending after the frame change, including the two points
    # that geometrically return inside the old hoop rectangle.
    leaf = [
        (80, 60),    # inside the old hoop, but not sewn yet
        (160, 70),   # outside the old hoop
        (170, 90),   # outside the old hoop
        (70, 80),    # back inside the old hoop, still pending
        (60, 100),   # back inside the old hoop, still pending
    ]
    for x, y in leaf:
        pattern.add_stitch_absolute(STITCH, x, y)

    pattern.add_stitch_absolute(END, 60, 100)
    pattern.metadata("name", "two-motif-leaf-demo")
    return pattern


def index_of_last_second_motif_stitch(pattern):
    # Four second-motif STITCH commands follow the single JUMP; the leaf
    # comes after them.  Everything from the leaf onward stays pending.
    second_motif_size = 4
    seen_jump = False
    counted = 0
    for i, stitch in enumerate(pattern.stitches):
        command = stitch[2]
        if command == JUMP:
            seen_jump = True
            continue
        if command == STITCH and seen_jump:
            counted += 1
            if counted == second_motif_size:
                return i
    raise RuntimeError("second motif not found in design")


def build_hoops(grid_b=None):
    old_hoop = Hoop(
        name="small_frame",
        output_format="dst",
        local_rect=(0, 0, 100, 120),
        allowed_datums=[(0, 0)],
        grid=Grid(1.0),
    )
    new_hoop = Hoop(
        name="large_frame",
        output_format="exp",
        local_rect=(0, 0, 200, 150),
        # Station-permitted mount positions; the planner selects one.
        allowed_datums=[(0, 0), (-20, -20), (40, 0)],
        grid=grid_b if grid_b is not None else Grid(1.0),
    )
    return old_hoop, new_hoop


def scenario_feasible(outdir):
    pattern = build_design()
    completed_up_to = index_of_last_second_motif_stitch(pattern)
    old_hoop, new_hoop = build_hoops()

    segments, ledger = split_design(
        pattern, old_hoop, new_hoop, completed_up_to
    )
    report = verify_round_trip(segments, [old_hoop, new_hoop], ledger)
    written, ledger_path = write_segments(
        segments, [old_hoop, new_hoop], ledger, outdir, prefix="motif"
    )

    print("== feasible frame change ==")
    print("completed_up_to index:", completed_up_to)
    print("selected large-frame datum:",
          ledger["hoops"][1]["selected_datum"])
    print("splice anchor:", ledger["splice"])
    print("round trip report:", json.dumps(report, ensure_ascii=False))
    print("files:")
    for path in written:
        print("  ", os.path.relpath(path, outdir))
    return pattern, segments, ledger, report


def scenario_anchor_adjustment():
    """Coarse new-hoop grid: the anchor is half a step off-grid.

    All pending needle points stay on even (representable) coordinates, so
    only the empty jump target is snapped to the grid.
    """
    pattern = build_design()
    completed_up_to = index_of_last_second_motif_stitch(pattern)
    old_hoop, _ = build_hoops()
    coarse_new_hoop = Hoop(
        name="large_frame_coarse",
        output_format="exp",
        local_rect=(0, 0, 200, 150),
        allowed_datums=[(0, 0)],
        grid=Grid(2.0),
    )

    # Shift the completed anchor onto an odd coordinate while keeping every
    # pending penetration even.  The last completed stitch moves from 92 to
    # 93 on x (still inside both hoops); pending leaf points remain even.
    pattern.stitches[completed_up_to][0] = 93

    segments, ledger = split_design(
        pattern, old_hoop, coarse_new_hoop, completed_up_to
    )
    splice = ledger["splice"]
    print("== anchor adjustment on a step-2 grid ==")
    print("original anchor:", splice["anchor_original_global_point"])
    print("emitted jump target:",
          splice["anchor_emitted_global_point"])
    print("adjustment:", splice["anchor_adjusted"])

    pending_indices = [
        row["source_index"]
        for row in ledger["emissions"]
        if row["penetration"] and row["hoop"] == coarse_new_hoop.name
    ]
    for index in pending_indices:
        source = pattern.stitches[index]
        row = next(
            row for row in ledger["emissions"]
            if row["source_index"] == index and row["penetration"]
        )
        assert (row["global_x"], row["global_y"]) == (
            source[0], source[1]
        )
    print("pending needle points preserved exactly:", pending_indices)
    return ledger


def scenario_conflict():
    """No permitted mount can hold the outermost leaf stitches."""
    pattern = build_design()
    completed_up_to = index_of_last_second_motif_stitch(pattern)
    old_hoop, _ = build_hoops()
    cramped_hoop = Hoop(
        name="large_frame_cramped",
        output_format="exp",
        local_rect=(0, 0, 140, 150),
        allowed_datums=[(0, 0), (20, 0)],
        grid=Grid(1.0),
    )
    print("== infeasible frame change ==")
    try:
        split_design(pattern, old_hoop, cramped_hoop, completed_up_to)
    except SpliceConflict as conflict:
        for item in conflict.conflicts:
            print("conflict kind:", item["kind"])
            if item["kind"] == "back_hoop_infeasible":
                print("  conflicting stitch indices:",
                      item["conflict_stitch_indices"])
                print("  minimal re-sew ranges:",
                      item["minimal_resew_ranges"])
                for diag in item["diagnostics"]:
                    print("  datum", diag["datum"], "fails on",
                          [row["source_index"]
                           for row in diag["failing_points"]])
        return conflict
    raise AssertionError("expected a SpliceConflict")


def scenario_coarse_grid_conflict():
    """A pending needle point lands between representable grid lines."""
    pattern = build_design()
    completed_up_to = index_of_last_second_motif_stitch(pattern)
    old_hoop, _ = build_hoops()
    coarse_hoop = Hoop(
        name="large_frame_step2",
        output_format="exp",
        local_rect=(0, 0, 200, 150),
        allowed_datums=[(0, 0)],
        grid=Grid(2.0),
    )
    # Leaf contains odd coordinates (70, 80 has y=80 even but x=70 even;
    # force a definitely odd pending point).
    leaf_first_pending = completed_up_to + 1
    pattern.stitches[leaf_first_pending][0] = 81  # odd, off the step-2 grid
    print("== coarse grid conflict ==")
    try:
        split_design(pattern, old_hoop, coarse_hoop, completed_up_to)
    except SpliceConflict as conflict:
        for item in conflict.conflicts:
            if item["kind"] == "back_hoop_infeasible":
                print("  grid-failing stitch indices:",
                      item["conflict_stitch_indices"])
                print("  minimal re-sew ranges:",
                      item["minimal_resew_ranges"])
                for diag in item["diagnostics"]:
                    for row in diag["failing_points"]:
                        print("  index", row["source_index"],
                              "residual", row["grid_residual"],
                              "inside_rect", row["inside_rect"])
        return conflict
    raise AssertionError("expected a SpliceConflict")


def main():
    outdir = os.path.join(os.path.dirname(__file__), "..", "output")
    outdir = os.path.abspath(outdir)
    scenario_feasible(outdir)
    print()
    scenario_anchor_adjustment()
    print()
    scenario_conflict()
    print()
    scenario_coarse_grid_conflict()


if __name__ == "__main__":
    main()
