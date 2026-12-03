"""End-to-end checks for the correction-aware profile archive.

Run from the repository root:

    python -m profarchive.tests.test_archive
"""

import io
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import gprof2dot

from profarchive.archive import Archive
from profarchive.model import (
    ComputedProfile,
    Correction,
    RawProfile,
    apply_corrections,
    build_gprof2dot_profile,
    run_gprof2dot_pipeline,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def small_graph(with_r=False, keep_back_edge=True):
    self_time = {"A": 3, "B": 7}
    if with_r:
        self_time["R"] = 10
    edges = {("P", "A"): 1, ("A", "B"): 1, ("Q", "B"): 1}
    if keep_back_edge:
        edges[("B", "A")] = 1
    return RawProfile(self_time, edges)


def approx(actual, expected, tol=1e-12):
    return abs(actual - expected) <= tol


class SmallGraphTest(unittest.TestCase):
    def test_base_ratios_and_cycle(self):
        computed = ComputedProfile(small_graph())
        self.assertEqual(computed.total, 10)
        self.assertEqual(computed.cycles(), [["A", "B"]])
        self.assertTrue(approx(computed.function_total_ratio("P"), 0.5))
        self.assertTrue(approx(computed.function_total_ratio("Q"), 0.5))
        self.assertTrue(approx(computed.function_self_ratio("A"), 0.3))
        self.assertTrue(approx(computed.function_self_ratio("B"), 0.7))
        # Orphan-free self time of P/Q is zero, but A and B self time is the denominator.
        self.assertTrue(approx(computed.function_self_ratio("P"), 0.0))

    def test_full_correction_ratios(self):
        raw = small_graph(with_r=True, keep_back_edge=False)
        computed = ComputedProfile(raw)
        self.assertEqual(computed.total, 20)
        self.assertEqual(computed.cycles(), [])
        self.assertTrue(approx(computed.function_total_ratio("P"), 0.325))
        self.assertTrue(approx(computed.function_total_ratio("Q"), 0.175))
        self.assertTrue(approx(computed.edge_ratio("P", "A"), 0.325))
        self.assertTrue(approx(computed.edge_ratio("Q", "B"), 0.175))

    def test_pruning_thresholds(self):
        cases = [
            (small_graph(), {"P", "Q"}),
            (small_graph(with_r=True, keep_back_edge=False), {"P"}),
            (small_graph(keep_back_edge=False), {"P", "Q"}),
            (small_graph(with_r=True, keep_back_edge=True), set()),
        ]
        for raw, expected_entries in cases:
            view = ComputedProfile(raw).pruned_view(0.3, 0.0)
            entries = set(view.entry_nodes())
            self.assertEqual(entries, expected_entries)
        # Isolated self-time nodes still survive as nodes and denominator.
        r_only = ComputedProfile(small_graph(with_r=True, keep_back_edge=True))
        self.assertIn("R", r_only.pruned_view(0.3, 0.0).nodes)

    def test_zero_count_edge_never_exists(self):
        raw = RawProfile(
            {"A": 3, "B": 7},
            {("A", "B"): 1, ("B", "A"): 0},
        )
        self.assertNotIn(("B", "A"), raw.edge_counts)
        computed = ComputedProfile(raw)
        self.assertEqual(computed.cycles(), [])
        self.assertEqual(computed.edge_count("B", "A"), 0)
        with self.assertRaises(KeyError):
            computed.edge_ratio("B", "A")

    def test_correction_to_zero_removes_edge_and_breaks_cycle(self):
        base = small_graph()
        corrected = apply_corrections(base, [Correction(edges={("B", "A"): 0})])
        self.assertNotIn(("B", "A"), corrected.edge_counts)
        self.assertEqual(ComputedProfile(corrected).cycles(), [])

    def test_two_external_entries_into_same_cycle_member(self):
        # X and Y both enter the A<->B cycle through A.
        raw = RawProfile(
            {"A": 4, "B": 6, "X": 0, "Y": 0},
            {("X", "A"): 1, ("Y", "A"): 1, ("A", "B"): 1, ("B", "A"): 1},
        )
        computed = ComputedProfile(raw)
        self.assertEqual(computed.cycles(), [["A", "B"]])
        # External entry arrows split the cycle total by their incoming ratio.
        self.assertTrue(approx(computed.edge_call_ratio("X", "A"), 0.5))
        self.assertTrue(approx(computed.edge_call_ratio("Y", "A"), 0.5))
        self.assertTrue(approx(
            computed.function_total_ratio("X") + computed.function_total_ratio("Y"),
            computed.function_total_ratio("A"),
        ))
        # Component build must reproduce the cycle apportioning exactly.
        for fid in raw.function_ids():
            self.assertTrue(approx(
                computed.component_function_total_ratio(fid),
                computed.function_total_ratio(fid),
            ))

    def test_component_and_full_builds_match(self):
        raw = small_graph(with_r=True, keep_back_edge=False)
        computed = ComputedProfile(raw)
        for fid in raw.function_ids():
            self.assertTrue(approx(
                computed.component_function_total_ratio(fid),
                computed.function_total_ratio(fid),
            ))
        for pair in raw.edge_counts:
            self.assertTrue(approx(
                computed.component_edge_ratio(*pair),
                computed.edge_ratio(*pair),
            ))

    def test_denominator_only_change_isolated_self_time(self):
        base = ComputedProfile(small_graph())
        with_r = ComputedProfile(small_graph(with_r=True))
        # R is an isolated component: its component ratio is internal 1.0,
        # while its whole-profile ratio reflects the new denominator.
        self.assertTrue(approx(with_r.function_self_ratio("R"), 0.5))
        self.assertTrue(approx(with_r.function_total_ratio("R"), 0.5))
        # The P/Q component keeps identical internal values but rescales.
        self.assertTrue(approx(with_r.function_total_ratio("P"), 0.25))
        self.assertTrue(approx(base.function_total_ratio("P"), 0.5))

    def test_edge_threshold_pruning(self):
        # The corrected graph has edges of 0.325, 0.175 and 0.175.
        computed = ComputedProfile(small_graph(with_r=True, keep_back_edge=False))
        strict = computed.pruned_view(0.0, 0.2)
        self.assertEqual(strict.edges, [("P", "A")])
        loose = computed.pruned_view(0.0, 0.1)
        self.assertEqual(set(loose.edges), {("P", "A"), ("A", "B"), ("Q", "B")})

    def test_back_edge_restored_by_later_sheet(self):
        base = small_graph()
        removed = apply_corrections(base, [Correction(edges={("B", "A"): 0})])
        self.assertEqual(ComputedProfile(removed).cycles(), [])
        restored = apply_corrections(
            base,
            [Correction(edges={("B", "A"): 0}), Correction(edges={("B", "A"): 1})],
        )
        recomputed = ComputedProfile(restored)
        self.assertEqual(recomputed.cycles(), [["A", "B"]])
        for fid in base.function_ids():
            self.assertTrue(approx(
                recomputed.function_total_ratio(fid),
                ComputedProfile(base).function_total_ratio(fid),
            ))

    def test_denominator_only_change_reflected_at_query(self):
        base = ComputedProfile(small_graph())
        corrected = ComputedProfile(
            apply_corrections(small_graph(), [Correction(self_time={"R": 10})])
        )
        # No rebuild of the P/A/B/Q component is needed: self ratios divide by
        # the current whole-profile total directly.
        self.assertTrue(approx(base.function_self_ratio("A"), 0.3))
        self.assertTrue(approx(corrected.function_self_ratio("A"), 0.15))
        self.assertTrue(approx(corrected.function_self_ratio("R"), 0.5))
        affected = corrected.affected_components({"R"})
        self.assertEqual([set(part) for part in affected], [{"R"}])

    def test_localized_query_skips_unrelated_components(self):
        # Two components; a one-function query must integrate only its own
        # component and never run the full Tarjan/integration build.
        raw = RawProfile(
            {"A": 2, "B": 3, "R": 10},
            {("A", "B"): 1},
        )
        computed = ComputedProfile(raw)
        # A/B component self time is 5 of the whole total 15.
        self.assertTrue(approx(computed.function_total_ratio("A"), 5.0 / 15.0))
        self.assertTrue(approx(computed.edge_ratio("A", "B"), 3.0 / 15.0))
        self.assertIsNone(computed._full_profile)
        self.assertEqual(len(computed._component_cache), 1)
        cached_members = next(iter(computed._component_cache))
        self.assertEqual(set(cached_members), {"A", "B"})
        # Touching the second component builds only that one.
        self.assertTrue(approx(computed.function_total_ratio("R"), 10.0 / 15.0))
        self.assertEqual(len(computed._component_cache), 2)
        self.assertIsNone(computed._full_profile)

    def test_zero_self_component_does_not_crash(self):
        # P->A->B carries no self time; R provides the positive total.
        raw = RawProfile(
            {"R": 10},
            {("P", "A"): 1, ("A", "B"): 1},
        )
        computed = ComputedProfile(raw)
        self.assertEqual(computed.total, 10)
        for fid in ("P", "A", "B"):
            self.assertTrue(approx(computed.function_total_ratio(fid), 0.0))
            self.assertTrue(approx(computed.function_self_ratio(fid), 0.0))
        self.assertTrue(approx(computed.edge_ratio("P", "A"), 0.0))
        self.assertTrue(approx(computed.function_total_ratio("R"), 1.0))
        # Full graph build and pruning still work without raising.
        self.assertEqual(computed.cycles(), [])
        self.assertEqual(set(computed.pruned_view(0.0, 0.0).nodes), {"P", "A", "B", "R"})

    def test_matches_native_gprof2dot_pipeline(self):
        raw = small_graph(with_r=True)
        profile = run_gprof2dot_pipeline(build_gprof2dot_profile(raw))
        expected = {
            function.name: function[gprof2dot.TOTAL_TIME_RATIO]
            for function in profile.functions.values()
        }
        computed = ComputedProfile(raw)
        for fid, value in expected.items():
            self.assertTrue(approx(computed.function_total_ratio(fid), value))


class ArchiveWorkflowTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tempdir = tempfile.mkdtemp()
        self.archive = Archive(self.tempdir)

    def test_versions_immutable_and_diffable(self):
        snapshot = self.archive.add_snapshot(small_graph(), label="week0")
        sheet = Correction(
            self_time={"R": 10},
            edges={("B", "A"): 0},
            note="drop back edge and add isolated R",
        )
        correction = self.archive.add_correction(sheet, label="fix1")
        v1 = self.archive.commit_version(snapshot, [], label="original")
        v2 = self.archive.commit_version(snapshot, [correction], label="corrected")

        old = self.archive.view(v1)
        new = self.archive.view(v2)
        self.assertTrue(approx(old.computed.function_total_ratio("P"), 0.5))
        self.assertTrue(approx(new.computed.function_total_ratio("P"), 0.325))
        # Old signed version keeps its original ratios and pruning.
        old_entries = old.pruned_view(0.3, 0.0).entry_nodes()
        self.assertEqual(set(old_entries), {"P", "Q"})
        new_entries = new.pruned_view(0.3, 0.0).entry_nodes()
        self.assertEqual(set(new_entries), {"P"})
        # The isolated R node survives pruning and stays in the denominator,
        # but it is not an external entry into a call path.
        self.assertIn("R", new.pruned_view(0.3, 0.0).nodes)

        diff = old.diff(new)
        edge_change = next(item for item in diff.edge_changes
                           if item["caller"] == "B" and item["callee"] == "A")
        self.assertEqual((edge_change["old"], edge_change["new"], edge_change["kind"]),
                         (1, 0, "removed"))
        self_change = next(item for item in diff.self_time_changes if item["id"] == "R")
        self.assertEqual((self_change["old"], self_change["new"]), (0, 10))
        self.assertEqual(diff.old_total, 10)
        self.assertEqual(diff.new_total, 20)

    def test_reopen_archive(self):
        snapshot = self.archive.add_snapshot(small_graph())
        correction = self.archive.add_correction(Correction(self_time={"R": 10}))
        self.archive.commit_version(snapshot, [correction])
        reopened = Archive.open(self.tempdir)
        view = reopened.view(1)
        self.assertTrue(approx(view.computed.function_self_ratio("R"), 0.5))

    def test_localized_correction_touches_one_component(self):
        # Two disconnected components; a short-branch correction recomputes one.
        raw = RawProfile(
            {"A": 2, "B": 3, "C": 5},
            {("A", "B"): 1},
        )
        computed = ComputedProfile(raw)
        components = computed.components()
        self.assertEqual(len(components), 2)
        corrected = apply_corrections(raw, [Correction(self_time={"C": 9})])
        recomputed = ComputedProfile(corrected)
        affected = recomputed.affected_components({"C"})
        self.assertEqual(len(affected), 1)
        self.assertEqual(affected[0], {"C"})
        # The untouched A/B component internally keeps the same ratios.
        before = ComputedProfile(raw)
        for fid in ("A", "B"):
            self.assertTrue(approx(
                before.component_function_total_ratio(fid) * before.total,
                recomputed.component_function_total_ratio(fid) * recomputed.total,
            ))


class NativeIngestTest(unittest.TestCase):
    def test_json_ingest_and_dot_generation(self):
        from profarchive.ingest import parse_native
        sample = os.path.join(REPO_ROOT, "tests", "json", "diamond.json")
        raw = parse_native(sample, "json")
        self.assertGreater(raw.total, 0)
        computed = ComputedProfile(raw)
        # Rerunning the ordinary full graph generation still works.
        profile = run_gprof2dot_pipeline(build_gprof2dot_profile(raw))
        buffer = io.StringIO()
        gprof2dot.DotWriter(buffer).graph(profile, gprof2dot.themes["color"])
        self.assertIn("digraph", buffer.getvalue())
        # Archived integers reproduce the native derived ratios.
        for function in profile.functions.values():
            self.assertTrue(approx(
                computed.function_total_ratio(function.name),
                function[gprof2dot.TOTAL_TIME_RATIO],
            ))

    def test_native_formats_round_trip(self):
        from profarchive.ingest import parse_native
        samples = [
            ("callgrind", os.path.join(REPO_ROOT, "tests", "callgrind", "issue35.callgrind")),
            ("prof", os.path.join(REPO_ROOT, "tests", "prof", "cycle.prof")),
            ("collapse", os.path.join(REPO_ROOT, "tests", "collapse", "bom.collapse")),
        ]
        for fmt, sample in samples:
            with self.subTest(fmt=fmt):
                parser_cls = gprof2dot.formats[fmt]
                if getattr(parser_cls, "multipleInput", False):
                    native = parser_cls(sample).parse()
                else:
                    native = parser_cls(gprof2dot.openInput(sample)).parse()
                raw = parse_native(sample, fmt)
                self.assertGreater(raw.total, 0)
                computed = ComputedProfile(raw)
                native_cycles = [
                    sorted(str(member.id) for member in cycle.functions)
                    for cycle in native.cycles
                ]
                self.assertEqual(computed.cycles(), native_cycles)
                for function in native.functions.values():
                    self.assertTrue(approx(
                        computed.function_total_ratio(str(function.id)),
                        function[gprof2dot.TOTAL_TIME_RATIO],
                    ))

    def test_pstats_is_rejected(self):
        from profarchive.ingest import parse_native
        sample = os.path.join(REPO_ROOT, "tests", "pstats", "memtrail.pstats")
        with self.assertRaises(ValueError):
            parse_native(sample, "pstats")

    def test_pruning_matches_native_gprof2dot(self):
        from profarchive.ingest import parse_native
        sample = os.path.join(REPO_ROOT, "tests", "callgrind", "issue35.callgrind")
        computed = ComputedProfile(parse_native(sample, "callgrind"))
        for node_thres, edge_thres in [(0.5, 0.1), (0.3, 0.05), (0.1, 0.02), (0.0, 0.0)]:
            native = gprof2dot.CallgrindParser(gprof2dot.openInput(sample)).parse()
            native.prune(node_thres, edge_thres, None, False)
            native_nodes = {f.name for f in native.functions.values()}
            native_edges = {
                (f.name, native.functions[c].name)
                for f in native.functions.values() for c in f.calls
            }
            view = computed.pruned_view(node_thres, edge_thres)
            self.assertEqual(set(view.nodes), native_nodes)
            self.assertEqual(set(view.edges), native_edges)


if __name__ == "__main__":
    unittest.main()
