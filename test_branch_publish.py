# -*- coding: utf-8 -*-
"""Tests for branch-wise layer selection publishing.

The small archive under ``archive/small`` is the exact fixture from the task
statement (devices A..E, six original entries, two saved Louvain levels).
These tests pin the published weights, the device->item contract, provenance
partition, conflict reporting, the whole-level cross-check against
``partition_at_level`` + ``induced_graph``, and the branch-only incremental
expansion access pattern.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import networkx as nx

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))

import community as co  # noqa: E402
from community import branch_cli  # noqa: E402
from community.branch_publish import (  # noqa: E402
    Archive,
    BranchPublication,
    IncompleteSelection,
    ItemRef,
    SelectionConflict,
    UnknownItemError,
    build_view,
    crosscheck_level,
    parse_item_spec,
    write_release,
)

SMALL_ARCHIVE = REPO_ROOT / "archive" / "small"
LARGE_ARCHIVE = REPO_ROOT / "archive" / "large"

RELEASE_01_SPECS = ["L1#0", "L0#2", "L0#3"]
RELEASE_02_SPECS = ["L0#0", "L0#1", "L0#2", "L0#3"]

EXPECTED_R1 = {
    ("L1#0", "L1#0"): 9,
    ("L0#2", "L1#0"): 5,
    ("L0#3", "L1#0"): 1,
    ("L0#2", "L0#3"): 7,
}
EXPECTED_R2 = {
    ("L0#0", "L0#0"): 5,
    ("L0#0", "L0#1"): 4,
    ("L0#1", "L0#2"): 5,
    ("L0#2", "L0#3"): 7,
    ("L0#0", "L0#3"): 1,
}


class SmallArchiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = Archive.load(SMALL_ARCHIVE, name="small-test")

    def test_saved_levels_match_statement(self):
        self.assertEqual(self.archive.devices, ["A", "B", "C", "D", "E"])
        self.assertEqual(self.archive.dendrogram[0], {"A": 0, "B": 0, "C": 1, "D": 2, "E": 3})
        self.assertEqual(self.archive.dendrogram[1], {0: 0, 1: 0, 2: 1, 3: 1})
        self.assertEqual(sorted(self.archive.members_of_group(1, 0)), ["A", "B", "C"])
        self.assertEqual(sorted(self.archive.members_of_group(1, 1)), ["D", "E"])
        self.assertEqual(
            [ref.key for ref in self.archive.child_refs(ItemRef("layer", 1, 0))],
            ["L0#0", "L0#1"],
        )

    def test_spec_parsing_and_level_qualified_keys(self):
        self.assertEqual(parse_item_spec("L1#0").key, "L1#0")
        self.assertEqual(parse_item_spec("L0#0").key, "L0#0")
        self.assertNotEqual(parse_item_spec("L1#0").key, parse_item_spec("L0#0").key)
        self.assertEqual(parse_item_spec((1, 0)).key, "L1#0")
        self.assertEqual(parse_item_spec({"level": 0, "group": 2}).key, "L0#2")
        self.assertEqual(parse_item_spec("DEV:A").key, "DEV:A")
        self.assertEqual(parse_item_spec("device=B").device, "B")
        self.assertEqual(parse_item_spec("A", devices=["A", "B"]).kind, "device")
        with self.assertRaises(UnknownItemError):
            parse_item_spec("bogus-spec")


class ReleaseOneTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = Archive.load(SMALL_ARCHIVE)
        cls.view = build_view(cls.archive, RELEASE_01_SPECS)

    def test_exact_finished_weights(self):
        for (item_a, item_b), weight in EXPECTED_R1.items():
            agg = self.view.find_pair(item_a, item_b)
            self.assertIsNotNone(agg, "missing edge {0}-{1}".format(item_a, item_b))
            self.assertEqual(agg.weight, weight)
        self.assertEqual(len(self.view.pairs), len(EXPECTED_R1))

    def test_self_loop_provenance_groups_three_entries(self):
        loop = self.view.find_pair("L1#0", "L1#0")
        self.assertTrue(loop.is_self_loop)
        self.assertEqual(loop.weight, 9)
        self.assertEqual(loop.source_edge_ids, ["E01", "E02", "E03"])
        cross_d2 = self.view.find_pair("L0#2", "L1#0")
        self.assertEqual(cross_d2.source_edge_ids, ["E04"])
        cross_d3 = self.view.find_pair("L0#3", "L1#0")
        self.assertEqual(cross_d3.source_edge_ids, ["E06"])
        between_bottom = self.view.find_pair("L0#2", "L0#3")
        self.assertEqual(between_bottom.source_edge_ids, ["E05"])

    def test_every_device_lands_in_exactly_one_item(self):
        rows = self.view.device_rows()
        self.assertEqual([row["device"] for row in rows], ["A", "B", "C", "D", "E"])
        owners = {row["device"]: row["output_item"] for row in rows}
        self.assertEqual(
            owners,
            {"A": "L1#0", "B": "L1#0", "C": "L1#0", "D": "L0#2", "E": "L0#3"},
        )
        for row in rows:
            self.assertIn(row["output_item"], self.view.item_by_key)

    def test_provenance_partitions_all_original_entries_once(self):
        audit = self.view.provenance_audit()
        self.assertTrue(audit["each_original_edge_exactly_once"], audit)
        totals = self.view.weight_totals()
        self.assertTrue(totals["weight_conserved"])
        self.assertEqual(totals["published_weight_total"], 22)

    def test_graph_is_plain_networkx_with_qualified_node_ids(self):
        self.assertIsInstance(self.view.graph, nx.Graph)
        self.assertEqual(set(self.view.graph.nodes()), {"L1#0", "L0#2", "L0#3"})
        loop_data = self.view.graph.get_edge_data("L1#0", "L1#0")
        self.assertEqual(loop_data["weight"], 9)
        self.assertTrue(loop_data["is_self_loop"])


class ReleaseTwoIncrementalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = Archive.load(SMALL_ARCHIVE)

    def test_explicit_bottom_level_matches_statement(self):
        view = build_view(self.archive, RELEASE_02_SPECS)
        for (item_a, item_b), weight in EXPECTED_R2.items():
            agg = view.find_pair(item_a, item_b)
            self.assertIsNotNone(agg)
            self.assertEqual(agg.weight, weight)
        loop0 = view.find_pair("L0#0", "L0#0")
        self.assertEqual(loop0.source_edge_ids, ["E01", "E02"])
        self.assertEqual(loop0.weight, 5)
        new_link = view.find_pair("L0#0", "L0#1")
        self.assertEqual(new_link.weight, 4)
        self.assertEqual(new_link.source_edge_ids, ["E03"])

    def test_incremental_expansion_matches_full_rebuild_and_reads_only_branch(self):
        archive = Archive.load(SMALL_ARCHIVE)
        publication = BranchPublication(archive, RELEASE_01_SPECS)
        view, report = publication.expand_one("L1#0")

        self.assertEqual(report["original_entries_read_for_branch"], 5)
        self.assertEqual(
            report["touching_edge_ids"], ["E01", "E02", "E03", "E04", "E06"]
        )
        self.assertEqual(report["entries_not_read"], 1)
        reused = {tuple(sorted((p["item_a"], p["item_b"]))) for p in report["reused_output_pairs"]}
        self.assertIn(("L0#2", "L0#3"), reused)

        full = build_view(archive, RELEASE_02_SPECS)
        self.assertEqual(
            {p: (agg.weight, tuple(agg.source_edge_ids)) for p, agg in view.pairs.items()},
            {p: (agg.weight, tuple(agg.source_edge_ids)) for p, agg in full.pairs.items()},
        )
        self.assertTrue(view.provenance_audit()["each_original_edge_exactly_once"])

    def test_expanding_to_device_items_is_possible(self):
        archive = Archive.load(SMALL_ARCHIVE)
        publication = BranchPublication(archive, ["L0#0", "L0#1", "L0#2", "L0#3"])
        view, report = publication.expand_one("L0#0")
        keys = set(view.item_by_key)
        self.assertTrue({"DEV:A", "DEV:B"} <= keys)
        self.assertNotIn("L0#0", keys)
        owners = view.owner_map()
        self.assertEqual(owners["A"], "DEV:A")
        self.assertEqual(owners["B"], "DEV:B")
        self.assertEqual(owners["C"], "L0#1")


class ConflictAndCoverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = Archive.load(SMALL_ARCHIVE)

    def assertConflict(self, specs, overlap):
        with self.assertRaises(SelectionConflict) as context:
            build_view(self.archive, specs)
        reports = context.exception.reports
        self.assertTrue(any(set(overlap) <= set(r["overlap_devices"]) for r in reports), reports)
        message = str(context.exception)
        self.assertIn("重叠", message)

    def test_parent_and_child_group_conflict(self):
        self.assertConflict(["L1#0", "L0#0"], ["A", "B"])
        self.assertConflict(["L1#0", "L0#1"], ["C"])

    def test_group_and_named_device_conflict(self):
        self.assertConflict(["L1#0", "DEV:A"], ["A"])
        self.assertConflict(["L0#0", "DEV:B"], ["B"])

    def test_duplicate_item_conflict(self):
        self.assertConflict(["L0#0", "L0#0"], ["A", "B"])

    def test_cross_branch_mix_is_valid(self):
        view = build_view(self.archive, ["L1#0", "L0#2", "L0#3"])
        self.assertEqual(len(view.items), 3)
        view2 = build_view(self.archive, ["L1#0", "L1#1"])
        self.assertEqual(len(view2.items), 2)

    def test_incomplete_selection_reports_missing_devices(self):
        with self.assertRaises(IncompleteSelection) as context:
            build_view(self.archive, ["L1#0"])
        self.assertEqual(set(context.exception.missing), {"D", "E"})

    def test_unknown_level_group_device(self):
        with self.assertRaises(UnknownItemError):
            build_view(self.archive, ["L2#0"])
        with self.assertRaises(UnknownItemError):
            build_view(self.archive, ["L0#9"])
        with self.assertRaises(UnknownItemError):
            build_view(self.archive, ["DEV:Z"])


class CrosscheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = Archive.load(SMALL_ARCHIVE)

    def test_whole_levels_match_legacy_functions(self):
        for level, expected in {
            0: {"0|0": 5, "0|1": 4, "1|2": 5, "2|3": 7, "0|3": 1},
            1: {"0|0": 9, "0|1": 6, "1|1": 7},
        }.items():
            report = crosscheck_level(self.archive, level)
            self.assertTrue(
                report["matches_partition_at_level_and_induced_graph"], report["differences"]
            )
            self.assertEqual(report["induced_edges"], expected)
            self.assertEqual(report["branch_edges"], expected)

    def test_package_exports_new_api(self):
        self.assertTrue(hasattr(co, "build_view"))
        self.assertTrue(hasattr(co, "BranchPublication"))
        self.assertTrue(hasattr(co, "SelectionConflict"))


class ReleaseFilesAndCliTest(unittest.TestCase):
    def test_write_release_roundtrip_and_cli_trace(self):
        archive = Archive.load(SMALL_ARCHIVE)
        view = build_view(archive, RELEASE_01_SPECS)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "release"
            paths = write_release(view, out, name="test-release")
            for key in ("graphml", "node_link_json", "device_csv", "edge_csv",
                        "original_csv", "manifest"):
                self.assertTrue(paths[key].is_file(), key)

            graph = nx.read_graphml(str(paths["graphml"]))
            self.assertEqual(graph.number_of_nodes(), 3)
            self.assertEqual(graph.get_edge_data("L1#0", "L1#0")["weight"], 9)
            partition = co.best_partition(graph, weight="weight", random_state=0)
            self.assertEqual(set(partition), set(graph.nodes()))
            self.assertGreaterEqual(co.modularity(partition, graph, weight="weight"), -1.0)

            node_link = json.loads(paths["node_link_json"].read_text(encoding="utf-8"))
            self.assertEqual(nx.node_link_graph(node_link).number_of_edges(), 4)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = branch_cli.main([
                    "publish", "--archive", str(SMALL_ARCHIVE),
                    "--spec", "L1#0", "--spec", "L0#2", "--spec", "L0#3",
                    "--out", str(out / "cli-release"), "--name", "cli",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["provenance_audit"]["each_original_edge_exactly_once"])

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = branch_cli.main([
                    "trace", "--release", str(out / "cli-release"),
                    "--pair", "L1#0,L1#0", "--archive", str(SMALL_ARCHIVE),
                ])
            self.assertEqual(rc, 0)
            trace_payload = json.loads(stdout.getvalue())
            trace = trace_payload["traces"][0]
            self.assertEqual(trace["published_weight"], 9)
            self.assertEqual([e["edge_id"] for e in trace["original_entries"]],
                             ["E01", "E02", "E03"])

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = branch_cli.main([
                    "conflict-check", "--archive", str(SMALL_ARCHIVE),
                    "--spec", "L1#0", "--spec", "L0#0",
                ])
            self.assertEqual(rc, 2)

    def test_shipped_small_outputs_carry_exact_numbers(self):
        release_dir = REPO_ROOT / "out" / "small" / "release-01-mixed-upper0-bottom23"
        if not (release_dir / "edge_provenance.csv").is_file():
            self.skipTest("generated out/small artifacts are not present")
        import csv

        with (release_dir / "edge_provenance.csv").open(encoding="utf-8", newline="") as fh:
            rows = {
                (row["item_a"], row["item_b"]): row for row in csv.DictReader(fh)
            }
        loop = rows[("L1#0", "L1#0")]
        self.assertEqual(int(loop["weight"]), 9)
        self.assertEqual(loop["source_edge_ids"], "E01;E02;E03")
        self.assertEqual(int(rows[("L0#2", "L1#0")]["weight"]), 5)
        self.assertEqual(int(rows[("L0#3", "L1#0")]["weight"]), 1)
        self.assertEqual(int(rows[("L0#2", "L0#3")]["weight"]), 7)


@unittest.skipUnless(LARGE_ARCHIVE.is_dir(), "large archive fixture not built")
class LargeDutyTest(unittest.TestCase):
    def test_single_branch_expansion_is_selective_and_exact(self):
        archive = Archive.load(LARGE_ARCHIVE)
        publication = BranchPublication.from_top_level(archive)
        top_view = publication.snapshot()
        top_level = len(archive.dendrogram) - 1
        candidates = []
        for item in top_view.items:
            children = archive.child_refs(item.ref)
            candidates.append((len(children), item.key))
        candidates.sort(key=lambda row: (-row[0], row[1]))
        branch_key = candidates[0][1]

        archive.reset_read_counter()
        view, report = publication.expand_one(branch_key)

        self.assertEqual(report["original_entries_read_for_branch"],
                         len(report["touching_edge_ids"]))
        self.assertLess(report["original_entries_read_for_branch"], len(archive.edges))
        self.assertGreater(report["entries_not_read"], 0)
        full = publication.full_view()
        self.assertEqual(
            {p: (agg.weight, tuple(agg.source_edge_ids)) for p, agg in view.pairs.items()},
            {p: (agg.weight, tuple(agg.source_edge_ids)) for p, agg in full.pairs.items()},
        )
        self.assertTrue(view.provenance_audit()["each_original_edge_exactly_once"])
        self.assertTrue(view.weight_totals()["weight_conserved"])
        # Every original device still maps to exactly one output item.
        owners = view.owner_map()
        self.assertEqual(set(owners), set(archive.devices))
        self.assertEqual(len(owners), len(archive.devices))
        # Unrelated top-level pairs survived the cache unchanged.
        self.assertTrue(report["reused_output_pairs"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
