#!/usr/bin/env python3
"""Tests for sample_query: forensic entry->leaf tracing over raw samples.

Run:
    .venv/bin/python tests/test_sample_query.py
or:
    .venv/bin/python -m unittest tests.test_sample_query -v
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sample_query as sq  # noqa: E402
import gprof2dot as gp  # noqa: E402

TRAPS = ROOT / "examples" / "sample_query" / "traps.jsonl"
PERF_FIXTURE = ROOT / "tests" / "perf" / "issue28.perf"
GPROF2DOT = ROOT / "gprof2dot.py"


def write_temp(content: str, suffix: str = ".jsonl") -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False,
                                         encoding="utf-8")
    handle.write(content)
    handle.close()
    return handle.name


class ReaderTests(unittest.TestCase):
    def test_traps_fixture_records(self):
        samples = list(sq.iter_samples(str(TRAPS)))
        self.assertEqual(len(samples), 14)
        first = samples[0]
        self.assertEqual(first.sample_id, "t1-true-path")
        self.assertEqual(first.thread, "T1")
        self.assertEqual(first.tid, 101)
        self.assertEqual(first.weight, 1)
        self.assertEqual(first.ts_us, 1001 * 1_000_000)
        # canonical orientation: root first, sampled leaf last
        self.assertEqual(first.stack[0], "app::main")
        self.assertEqual(first.stack[-1], "leaf::hot")
        self.assertEqual(first.source, str(TRAPS))
        self.assertEqual(first.line, 1)

    def test_jsonl_aliases_and_string_stack(self):
        path = write_temp(
            '{"sample_id":"x1","timestamp":12.5,"thread_id":"W7",'
            '"os_tid":4242,"count":3,"callchain":"root;a;leaf"}\n'
            '{"id":"x2","ts":"2026-12-09T00:00:00Z","thread":"T",'
            '"weight":1,"stack":["r","b","L"]}\n')
        try:
            samples = list(sq.iter_samples(path, "jsonl"))
            self.assertEqual(samples[0].stack, ["root", "a", "leaf"])
            self.assertEqual(samples[0].ts_us, 12_500_000)
            self.assertEqual(samples[0].thread, "W7")
            self.assertEqual(samples[0].tid, 4242)
            self.assertEqual(samples[0].weight, 3)
            self.assertIsNotNone(samples[1].ts_us)
        finally:
            os.unlink(path)

    def test_collapse_reader_with_bom_and_comments(self):
        content = "﻿# comment\nroot;a;leaf 4\nr;b 2\n"
        path = write_temp(content, ".collapse")
        try:
            samples = list(sq.iter_samples(path, "collapse"))
            self.assertEqual([s.weight for s in samples], [4, 2])
            self.assertEqual(samples[0].stack, ["root", "a", "leaf"])
        finally:
            os.unlink(path)

    def test_perf_fixture_header_and_orientation(self):
        samples = list(sq.iter_samples(str(PERF_FIXTURE), "perf"))
        self.assertEqual(len(samples), 14)
        first = samples[0]
        self.assertEqual(first.ts_us, int(136526.798940 * 1_000_000))
        self.assertEqual(first.thread, "perf")
        self.assertEqual(first.tid, 12426)
        self.assertEqual(first.weight, 1)  # upstream caliber: one event
        self.assertTrue(first.stack)
        # perf lists leaf-first; the parser must reverse to root->leaf.
        self.assertIn("perf_event_exec", first.stack[-1])
        self.assertEqual(first.stack[0], "7f5c8a79bb97")

    def test_legacy_perf_header_without_timestamp(self):
        # tests/perf/xwax.perf uses the old "comm pid event:" header shape.
        path = ROOT / "tests" / "perf" / "xwax.perf"
        samples = list(sq.iter_samples(str(path), "perf"))
        self.assertEqual(len(samples), 7300)  # matches upstream PerfParser
        first = samples[0]
        self.assertIsNone(first.ts_us)
        self.assertEqual(first.thread, "xwax")
        self.assertEqual(first.tid, 1896)
        self.assertTrue(first.stack)

    def test_format_sniffing(self):
        self.assertEqual(sq.sniff_format(str(TRAPS)), "jsonl")
        self.assertEqual(sq.sniff_format(str(PERF_FIXTURE)), "perf")
        collapse_path = write_temp("a;b;c 1\n", ".txt")
        try:
            self.assertEqual(sq.sniff_format(collapse_path), "collapse")
        finally:
            os.unlink(collapse_path)


class TrapSemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = sq.Index.build(sq.iter_samples(str(TRAPS)))

    def query(self, **kwargs):
        return self.index.query(sq.FilterSpec(**kwargs))

    def test_cross_thread_stitch_is_not_a_contiguous_path(self):
        # Late window, all threads, EntryA: only the two T1 samples that
        # really contain EntryA in that window.  Their segments end at
        # work::step1 / leaf::midonly -- never leaf::hot, even though the
        # merged graph over the window stitches the T2 suffix.
        result = self.query(time_min=1010 * 1_000_000,
                            time_max=1035 * 1_000_000,
                            entries=["app::entry_a"])
        self.assertEqual(result.matched_samples, 2)
        self.assertEqual([r["sample_id"] for r in result.rows],
                         ["t1-stitch-prefix", "t1-mid-late"])
        for row in result.rows:
            self.assertNotIn("leaf::hot", row["segment"])
            self._assert_contiguous(row)

        # Adding the T2 thread filter for the same entry yields nothing:
        # the EntryA->...->leaf::hot path exists only as a graph stitching
        # of two different threads.
        t2 = self.query(time_min=1010 * 1_000_000,
                        time_max=1035 * 1_000_000,
                        threads=["T2"], entries=["app::entry_a"])
        self.assertEqual(t2.matched_samples, 0)

    def test_early_window_has_real_entry_to_leaf_path(self):
        result = self.query(time_min=1000 * 1_000_000,
                            time_max=1006 * 1_000_000,
                            entries=["app::entry_a"])
        self.assertEqual(result.matched_samples, 2)
        true_path = next(r for r in result.rows
                         if r["sample_id"] == "t1-true-path")
        self.assertEqual(
            true_path["segment"],
            ["app::entry_a", "svc::mid", "work::step1", "leaf::hot"])
        self.assertEqual(true_path["entry_occurrence"], 1)
        self._assert_contiguous(true_path)

    def test_weights_follow_original_caliber_and_count_once(self):
        result = self.query(time_min=999 * 1_000_000,
                            time_max=1101 * 1_000_000,
                            entries=["app::entry_a"])
        self.assertEqual(result.matched_samples, 7)
        self.assertEqual(result.total_weight, 12)  # 1+1+1+5+2+1+1
        heavy = [r for r in result.rows if r["stack"][-1] == "leaf::heavy"]
        self.assertEqual({r["sample_id"]: r["weight"] for r in heavy},
                         {"t1-heavy-5": 5, "t1-heavy-2": 2})

    def test_recursive_symbol_occurrences(self):
        all_modes = self.query(time_min=999 * 1_000_000,
                               time_max=1101 * 1_000_000,
                               entries=["recur::loop"], entry_mode="all")
        self.assertEqual(all_modes.matched_samples, 3)
        self.assertEqual(all_modes.matched_segments, 6)
        by_sample = {}
        for row in all_modes.rows:
            by_sample.setdefault(row["sample_id"], []).append(row)
            self._assert_contiguous(row)
        self.assertEqual(
            [r["segment"] for r in by_sample["t3-recurse3"]],
            [["recur::loop", "recur::loop", "recur::loop", "leaf::rec"],
             ["recur::loop", "recur::loop", "leaf::rec"],
             ["recur::loop", "leaf::rec"]])
        self.assertEqual([r["entry_occurrence"] for r in by_sample["t3-recurse3"]],
                         [1, 2, 3])

        outer = self.query(time_min=999 * 1_000_000,
                            time_max=1101 * 1_000_000,
                            entries=["recur::loop"], entry_mode="outermost")
        self.assertEqual(outer.matched_segments, 3)
        rec3 = next(r for r in outer.rows if r["sample_id"] == "t3-recurse3")
        self.assertEqual(rec3["segment"],
                         ["recur::loop", "recur::loop", "recur::loop", "leaf::rec"])

        inner = self.query(time_min=999 * 1_000_000,
                           time_max=1101 * 1_000_000,
                           entries=["recur::loop"], entry_mode="innermost")
        rec3_inner = next(r for r in inner.rows if r["sample_id"] == "t3-recurse3")
        self.assertEqual(rec3_inner["segment"], ["recur::loop", "leaf::rec"])

    def test_thread_glob_and_numeric_tid(self):
        glob_result = self.query(threads=["T*"], entries=["recur::loop"])
        self.assertEqual(glob_result.matched_samples, 3)
        tid_result = self.query(threads=["303"], entries=["recur::loop"])
        self.assertEqual(tid_result.matched_samples, 3)
        t1_only = self.query(threads=["T1"], entries=["app::entry_a"])
        self.assertEqual(t1_only.matched_samples, 7)

    def test_time_bounds_are_inclusive(self):
        at_low = self.query(time_min=1000 * 1_000_000,
                            time_max=1000 * 1_000_000)
        self.assertEqual([r["sample_id"] for r in at_low.rows],
                         ["t2-boundary-low"])
        at_high = self.query(time_min=1035 * 1_000_000,
                             time_max=1035 * 1_000_000)
        self.assertEqual([r["sample_id"] for r in at_high.rows],
                         ["t3-boundary-high"])

    def test_overlap_filters_are_intersection_counted_once(self):
        by_thread = self.query(threads=["T1"])
        by_window = self.query(time_min=1000 * 1_000_000,
                               time_max=1035 * 1_000_000)
        combined = self.query(time_min=1000 * 1_000_000,
                              time_max=1035 * 1_000_000, threads=["T1"])
        intersection = set(by_thread.sample_keys()) & set(by_window.sample_keys())
        self.assertEqual(set(combined.sample_keys()), intersection)
        self.assertEqual(combined.matched_samples, 4)
        self.assertEqual(combined.total_weight, 4)

    def test_entry_match_modes(self):
        glob = self.query(entries=["app::entry_?"], entry_match="glob")
        self.assertEqual(glob.matched_samples, 9)  # entry_a 7 + entry_b 2
        regex = self.query(entries=r"entry_[ab]$", entry_match="regex")
        self.assertEqual(regex.matched_samples, 9)
        exact = self.query(entries=["app::entry_a"], entry_match="exact")
        self.assertEqual(exact.matched_samples, 7)
        bad = sq.FilterSpec(entries=["x"], entry_match="nope")
        with self.assertRaises(ValueError):
            bad.validate()

    def _assert_contiguous(self, row):
        full = row["stack"]
        pos = row["entry_position"]
        self.assertEqual(row["segment"], full[pos:])
        self.assertEqual(row["segment_orientation"], "root-to-leaf")


class IndexPersistenceTests(unittest.TestCase):
    def test_save_open_mmap_matches_memory(self):
        index = sq.Index.build(sq.iter_samples(str(TRAPS)))
        tmpdir = tempfile.mkdtemp(prefix="sq-test-")
        try:
            index_path = os.path.join(tmpdir, "t.sqi")
            index.save(index_path)
            reopened = sq.Index.open(index_path)
            specs = [
                sq.FilterSpec(entries=["app::entry_a"]),
                sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                              threads=["T2"], entries=["app::entry_a"]),
                sq.FilterSpec(entries=["recur::loop"], entry_mode="all"),
                sq.FilterSpec(threads=["T1"]),
            ]
            for spec in specs:
                mem_rows = index.query(spec).rows
                mm_rows = reopened.query(spec).rows
                self.assertEqual(
                    [(r["sample_key"], r["entry_position"], tuple(r["segment"]))
                     for r in mem_rows],
                    [(r["sample_key"], r["entry_position"], tuple(r["segment"]))
                     for r in mm_rows])
            reopened.close()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class OutputAndGraphTests(unittest.TestCase):
    def test_exports_are_accepted_by_original_gprof2dot_with_weights(self):
        index = sq.Index.build(sq.iter_samples(str(TRAPS)))
        result = index.query(sq.FilterSpec(
            time_min=999 * 10**6, time_max=1101 * 10**6,
            entries=["app::entry_a"]))
        tmpdir = tempfile.mkdtemp(prefix="sq-out-")
        try:
            summary = sq.write_query_outputs(index, result, tmpdir,
                                              run_graph=True, render_svg=False)
            self.assertEqual(summary["result"]["matched_samples"], 7)
            samples_collapse = Path(tmpdir) / "samples.collapse"
            trace = Path(tmpdir) / "trace.jsonl"
            samples_dot = Path(tmpdir) / "samples.dot"
            segments_dot = Path(tmpdir) / "segments.dot"
            self.assertTrue(samples_collapse.exists())
            self.assertTrue(trace.exists())
            self.assertTrue(samples_dot.exists())
            self.assertTrue(segments_dot.exists())

            # Every collapse line corresponds to exactly one matched sample.
            collapse_lines = samples_collapse.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(collapse_lines), 7)
            trace_rows = [json.loads(line) for line in
                          trace.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(trace_rows), 7)
            for row in trace_rows:
                self.assertIsNotNone(row["samples_collapse_line"])
                self.assertEqual(
                    collapse_lines[row["samples_collapse_line"] - 1].rsplit(" ", 1)[-1],
                    str(row["weight"]))

            # The UNMODIFIED upstream parser must accept the export and keep
            # the original sampling weights.
            profile = gp.CollapseParser(
                io.StringIO(samples_collapse.read_text(encoding="utf-8"))).parse()
            self.assertEqual(profile[gp.SAMPLES], 12)
            self.assertEqual(profile.functions["leaf::heavy"][gp.SAMPLES], 7)
            # Only t1-true-path (weight 1) is an EntryA sample ending at
            # leaf::hot; the other leaf::hot records belong to EntryB or to
            # the thread-stitched suffix and must be filtered out.
            self.assertEqual(profile.functions["leaf::hot"][gp.SAMPLES], 1)

            dot_text = samples_dot.read_text(encoding="utf-8")
            self.assertIn("digraph", dot_text)
            self.assertIn('"app::entry_a"', dot_text)
            self.assertIn('"leaf::heavy"', dot_text)
            cmd = summary["graph"]["samples_graph"]["command"]
            self.assertTrue(str(GPROF2DOT) in cmd)
            self.assertEqual(summary["graph"]["samples_graph"]["returncode"], 0)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_sweep_writes_comparison(self):
        index = sq.Index.build(sq.iter_samples(str(TRAPS)))
        steps = [
            sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                          entries=["app::entry_a"]),
            sq.FilterSpec(time_min=1010 * 10**6, time_max=1035 * 10**6,
                          threads=["T2"], entries=["app::entry_a"]),
        ]
        tmpdir = tempfile.mkdtemp(prefix="sq-sweep-")
        try:
            report = sq.run_sweep(index, steps, ["a", "b"], tmpdir, graphs=False)
            comp = report["comparisons"][0]
            self.assertEqual(comp["intersection_samples"], 0)
            self.assertEqual(comp["only_in_from"], 2)
            self.assertEqual(comp["only_in_to"], 0)
            self.assertTrue((Path(tmpdir) / "sweep.json").exists())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class CliAndBenchTests(unittest.TestCase):
    def test_cli_build_query_and_json(self):
        import contextlib
        tmpdir = tempfile.mkdtemp(prefix="sq-cli-")
        try:
            index_path = Path(tmpdir) / "t.sqi"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = sq.main(["build", str(TRAPS), "-o", str(index_path)])
                self.assertEqual(rc, 0)
                outdir = Path(tmpdir) / "out"
                rc = sq.main(["query", "--index", str(index_path),
                              "--time-min", "1010", "--time-max", "1035",
                              "--entry", "app::entry_a", "--no-graph",
                              "--json", "-o", str(outdir)])
            self.assertEqual(rc, 0)
            summary = json.loads((outdir / "summary.json").read_text())
            self.assertEqual(summary["result"]["matched_samples"], 2)
            self.assertTrue((outdir / "trace.jsonl").exists())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_bench_small_protocol_passes(self):
        import contextlib
        tmpdir = tempfile.mkdtemp(prefix="sq-bench-test-")
        try:
            args = sq.build_parser().parse_args([
                "bench", "--generate", "5000", "--workdir", tmpdir,
                "--reparse", "1", "--windows", "3", "--max-results", "1000"])
            with contextlib.redirect_stdout(io.StringIO()):
                report = sq.run_bench(args)
            self.assertEqual(report, 0)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
