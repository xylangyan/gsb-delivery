#!/usr/bin/env python3
"""Independent acceptance walkthrough for the sample_query deliverable.

It exercises the real public surface (and the unmodified gprof2dot parser /
CLI) against the hand-built trap scenario in ``traps.jsonl`` and then runs
the million-short-stack performance protocol.

Usage:
    python3 examples/sample_query/verify_demo.py            # full 1,000,000 bench
    python3 examples/sample_query/verify_demo.py --quick   # 200,000 bench only

Exit code is 0 only when every acceptance check passes.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

import sample_query as sq  # noqa: E402
import gprof2dot as gp  # noqa: E402

TRAPS = HERE / "traps.jsonl"
PERF = ROOT / "tests" / "perf" / "issue28.perf"

CHECKS = []


def check(name, condition, detail=""):
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print("[%s] %s%s" % (mark, name, (" -- " + detail) if detail else ""))
    if not condition:
        raise AssertionError(name + (" -- " + detail if detail else ""))


def load_source_records(path):
    """Independent re-parse used as the source of truth for provenance."""
    return {r.sample_id: r for r in sq.iter_samples(str(path))}


def main():
    quick = "--quick" in sys.argv
    workdir = tempfile.mkdtemp(prefix="sq-verify-")
    print("workdir: %s" % workdir)
    try:
        index = sq.Index.build(sq.iter_samples(str(TRAPS)))
        sources = load_source_records(TRAPS)
        check("trap fixture has 14 real samples", len(sources) == 14,
              "got %d" % len(sources))

        # ---- 1. Cross-thread stitching trap --------------------------------
        late_all = index.query(sq.FilterSpec(
            time_min=1010 * 10**6, time_max=1035 * 10**6,
            entries=["app::entry_a"]))
        check("late-window EntryA finds exactly the two T1 samples",
              [r["sample_id"] for r in late_all.rows]
              == ["t1-stitch-prefix", "t1-mid-late"])
        check("no reported segment reaches leaf::hot in the stitched window",
              all("leaf::hot" not in r["segment"] for r in late_all.rows))

        late_t2 = index.query(sq.FilterSpec(
            time_min=1010 * 10**6, time_max=1035 * 10**6,
            threads=["T2"], entries=["app::entry_a"]))
        check("EntryA + T2 in late window is empty (graph path was stitched)",
              late_t2.matched_samples == 0)

        early = index.query(sq.FilterSpec(
            time_min=1000 * 10**6, time_max=1006 * 10**6,
            entries=["app::entry_a"]))
        true_path = next(r for r in early.rows if r["sample_id"] == "t1-true-path")
        check("early window contains the genuine EntryA->leaf::hot fragment",
              true_path["segment"]
              == ["app::entry_a", "svc::mid", "work::step1", "leaf::hot"])

        # ---- 2. Every row is a contiguous fragment of its own source stack --
        all_entry_a = index.query(sq.FilterSpec(
            time_min=999 * 10**6, time_max=1101 * 10**6,
            entries=["app::entry_a"], entry_mode="all"))
        all_recur = index.query(sq.FilterSpec(
            time_min=999 * 10**6, time_max=1101 * 10**6,
            entries=["recur::loop"], entry_mode="all"))
        contiguous_ok = True
        provenance_ok = True
        for result in (all_entry_a, all_recur):
            for row in result.rows:
                src = sources[row["sample_id"]]
                if row["source"] != str(TRAPS) or row["source_line"] != src.line:
                    provenance_ok = False
                if row["segment"] != src.stack[row["entry_position"]:]:
                    contiguous_ok = False
                if row["segment"] != row["stack"][row["entry_position"]:]:
                    contiguous_ok = False
        check("all trace rows are exact contiguous entry->leaf suffixes",
              contiguous_ok)
        check("every row carries verifiable source file + line provenance",
              provenance_ok)

        # ---- 3. Recursion repetition is counted per real occurrence ----------
        check("recursion all-mode yields 3 samples / 6 occurrence fragments",
              (all_recur.matched_samples, all_recur.matched_segments) == (3, 6))
        rec3 = [r for r in all_recur.rows if r["sample_id"] == "t3-recurse3"]
        check("triple recursion produces three distinct contiguous suffixes",
              [r["segment"] for r in rec3] == [
                  ["recur::loop", "recur::loop", "recur::loop", "leaf::rec"],
                  ["recur::loop", "recur::loop", "leaf::rec"],
                  ["recur::loop", "leaf::rec"]])
        outer = index.query(sq.FilterSpec(
            time_min=999 * 10**6, time_max=1101 * 10**6,
            entries=["recur::loop"], entry_mode="outermost"))
        check("outermost occurrence keeps the full recursive chain once/sample",
              outer.matched_segments == 3
              and next(r for r in outer.rows if r["sample_id"] == "t3-recurse3")
              ["segment"].count("recur::loop") == 3)

        # ---- 4. Original weights + gprof2dot-acceptable samples and graph --
        outdir = Path(workdir) / "acceptance-out"
        summary = sq.write_query_outputs(
            index, all_entry_a, str(outdir), run_graph=True, render_svg=False)
        check("matched sample count is unique-sample caliber (7)",
              summary["result"]["matched_samples"] == 7)
        check("original weights sum to 12 (5+2 heavy counts preserved)",
              summary["result"]["total_weight"] == 12)
        collapse_text = (outdir / "samples.collapse").read_text(encoding="utf-8")
        collapse_lines = [ln for ln in collapse_text.splitlines() if ln.strip()]
        check("samples.collapse has exactly one line per matched sample",
              len(collapse_lines) == 7)
        profile = gp.CollapseParser(io.StringIO(collapse_text)).parse()
        check("unmodified gprof2dot parses export with total Samples = 12",
              profile[gp.SAMPLES] == 12,
              "profile[SAMPLES]=%s" % profile[gp.SAMPLES])
        check("gprof2dot keeps original heavy weight 7 on leaf::heavy",
              profile.functions["leaf::heavy"][gp.SAMPLES] == 7)
        dot_text = (outdir / "samples.dot").read_text(encoding="utf-8")
        check("derived samples.dot is a real gprof2dot graph with EntryA/heavy",
              "digraph" in dot_text and '"app::entry_a"' in dot_text
              and '"leaf::heavy"' in dot_text)
        seg_dot = (outdir / "segments.dot").read_text(encoding="utf-8")
        check("segment graph exists and contains the stitch-ending step1 node",
              "digraph" in seg_dot and '"work::step1"' in seg_dot)

        # Trace <-> collapse line linkage and provenance chain.
        trace_rows = [json.loads(l) for l in
                      (outdir / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
        link_ok = all(
            collapse_lines[r["samples_collapse_line"] - 1].endswith(
                " " + str(r["weight"]))
            and r["samples_collapse_line"] <= len(collapse_lines)
            for r in trace_rows)
        check("trace rows link 1:1 to samples.collapse lines and weights", link_ok)

        # ---- 5. Sequential filter changes and overlap dedup ---------------
        steps = [
            sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                          entries=["app::entry_a"]),
            sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                          threads=["T2"], entries=["app::entry_a"]),
            sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                          threads=["T1"], entries=["app::entry_a"]),
            sq.FilterSpec(time_min=1000 * 10**6, time_max=1006 * 10**6,
                          threads=["T1"], entries=["app::entry_a"]),
        ]
        sweep_report = sq.run_sweep(
            index, [s for s in steps],
            ["late-all", "late-T2", "late-T1", "early-T1"],
            str(Path(workdir) / "sweep"), graphs=False)
        comps = {(c["from"], c["to"]): c for c in sweep_report["comparisons"]}
        check("changing thread to T2 after the late window empties EntryA",
              comps[("late-all", "late-T2")]["only_in_from"] == 2
              and comps[("late-all", "late-T2")]["intersection_samples"] == 0)
        check("switching thread T2->T1 restores the same two T1 samples",
              comps[("late-T2", "late-T1")]["only_in_to"] == 2
              and comps[("late-T2", "late-T1")]["intersection_samples"] == 0)
        check("changing window late->early swaps the two EntryA samples",
              comps[("late-T1", "early-T1")]["intersection_samples"] == 0
              and comps[("late-T1", "early-T1")]["only_in_from"] == 2
              and comps[("late-T1", "early-T1")]["only_in_to"] == 2)

        t1 = index.query(sq.FilterSpec(threads=["T1"]))
        window = index.query(sq.FilterSpec(
            time_min=1000 * 10**6, time_max=1035 * 10**6))
        both = index.query(sq.FilterSpec(
            time_min=1000 * 10**6, time_max=1035 * 10**6, threads=["T1"]))
        overlap = set(t1.sample_keys()) & set(window.sample_keys())
        check("simultaneous time+thread query equals filter intersection, once",
              set(both.sample_keys()) == overlap and both.matched_samples == 4
              and both.total_weight == 4)

        # ---- 6. Real perf-script input through the same pipeline -----------
        perf_index = sq.Index.build(sq.iter_samples(str(PERF), "perf"))
        check("bundled perf fixture parses to 14 real events",
              perf_index.n == 14)
        perf_result = perf_index.query(sq.FilterSpec(entries=["perf_event_exec"]))
        perf_out = Path(workdir) / "perf-out"
        sq.write_query_outputs(perf_index, perf_result, str(perf_out),
                               run_graph=True, render_svg=False)
        perf_collapse = (perf_out / "samples.collapse").read_text(encoding="utf-8")
        perf_profile = gp.CollapseParser(io.StringIO(perf_collapse)).parse()
        check("perf-derived export is accepted by original gprof2dot",
              perf_profile[gp.SAMPLES] == perf_result.total_weight
              and (perf_out / "samples.dot").exists())

        # ---- 7. Million-short-stack performance protocol -------------------
        n_samples = 200_000 if quick else 1_000_000
        bench_args = sq.build_parser().parse_args([
            "bench", "--generate", str(n_samples),
            "--workdir", str(Path(workdir) / "bench"),
            "--reparse", "3" if quick else "5",
            "--windows", "15", "--max-results", "1000"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = sq.run_bench(bench_args)
        report = json.loads(buf.getvalue())
        ratio = report["ratio"]["query_over_parse_only"]
        qmed = report["query_switch"]["median_seconds"] * 1000
        pmed = report["reparse"]["parse_only_median_seconds"] * 1000
        mem_mib = report["memory"]["index_mib"]
        rss_mib = report["memory"]["child_peak_rss_mib"]
        max_matched = report["query_switch"]["max_matched"]
        check("bench exit code 0", rc == 0)
        check("switch median < 30%% of full re-parse median "
              "(%.1f ms vs %.1f ms, ratio %.3f)" % (qmed, pmed, ratio),
              ratio < 0.30, "ratio=%.4f" % ratio)
        check("results stay <= 1000 per window (max=%d)" % max_matched,
              max_matched <= 1000)
        check("index extra memory <= 96 MiB",
              mem_mib <= 96 and (rss_mib is None or rss_mib <= 96),
              "index=%.1f MiB probe_rss=%s MiB" % (mem_mib, rss_mib))
        check("bench acceptance flags all true",
              report["acceptance"]["all_pass"] is True,
              json.dumps(report["acceptance"]))

        print("\n==== ACCEPTANCE SUMMARY ====")
        passed = sum(1 for _, ok, _ in CHECKS if ok)
        print("%d/%d checks passed" % (passed, len(CHECKS)))
        print("bench numbers: parse median %.1f ms | switch median %.1f ms "
              "| ratio %.4f | index %.1f MiB | probe RSS %s MiB"
              % (pmed, qmed, ratio, mem_mib, rss_mib))
        return 0 if passed == len(CHECKS) else 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
