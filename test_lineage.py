# coding=utf-8
"""Tests for the two-period community lineage reconciliation."""
import copy
import contextlib
import io
import json
import os
import tempfile
import unittest

import networkx as nx

from community.lineage import (
    Anchor,
    CommunityLineage,
    ISOLATED,
    OBSERVED,
    Period,
    Plan,
    UNOBSERVED,
)
from community.community_louvain import modularity


def relabeled_pair():
    """Same memberships, only the numeric labels changed."""
    previous = Period({1: 0, 2: 0, 3: 1, 4: 1}, name="week-1")
    current = Period({1: 7, 2: 7, 3: 9, 4: 9}, name="week-2")
    return previous, current


def split_pair():
    """Old 0 splits into two branches; one branch merges with old 1."""
    previous = Period({1: 0, 2: 0, 3: 0, 4: 0, 5: 1, 6: 1}, name="week-1")
    current = Period({1: 10, 2: 10, 3: 20, 4: 20, 5: 20, 6: 20},
                     name="week-2")
    return previous, current


class RelabelingTest(unittest.TestCase):
    def test_relabeling_is_not_new(self):
        previous, current = relabeled_pair()
        lineage = CommunityLineage(previous, current)
        self.assertTrue(lineage.relabeling_only())
        self.assertEqual(lineage.new_communities(), [])
        self.assertEqual(lineage.dissolved_communities(), [])
        continuations = {(r.old, r.new) for r in lineage.continuations()}
        self.assertEqual(continuations, {(0, 7), (1, 9)})
        summary = lineage.summary()
        self.assertEqual(len(summary["continuations"]), 2)
        self.assertEqual(summary["new_communities"], [])

    def test_same_number_different_group_is_collision(self):
        previous = Period({1: 0, 2: 0, 3: 0, 4: 1, 5: 1}, name="week-1")
        current = Period({1: 0, 2: 0, 3: 1, 4: 1, 5: 1}, name="week-2")
        lineage = CommunityLineage(previous, current)
        collisions = {c["label"]: c for c in lineage.label_collisions()}
        self.assertEqual(set(collisions), {0, 1})
        self.assertEqual(collisions[0]["shared"], 2)
        self.assertIn(collisions[0]["kind"], ("majority_carried",
                                              "different_group"))
        # Numeric reuse alone must not be reported as a continuation of all
        # members: only the actually shared members count.  Here old label 0
        # also lost a member to label 1, so it is a split instead.
        continuations = {r.old: r for r in lineage.continuations()}
        self.assertNotIn(0, continuations)
        relations = {(r.old, r.new): r for r in lineage.relations}
        self.assertEqual(relations[(0, 0)].shared, 2)
        self.assertEqual(relations[(0, 1)].shared, 1)


class SplitMergeTest(unittest.TestCase):
    def test_split_and_merge(self):
        previous, current = split_pair()
        lineage = CommunityLineage(previous, current)

        splits = lineage.splits()
        self.assertEqual(len(splits), 1)
        self.assertEqual(splits[0]["old"], 0)
        self.assertEqual(set(splits[0]["branches"]), {10, 20})

        merges = lineage.merges()
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]["new"], 20)
        self.assertEqual(set(merges[0]["parents"]), {0, 1})

        # Old 1 is absorbed into the merged group rather than continued.
        absorbed = lineage.absorbed_communities()
        self.assertEqual(absorbed, [{"old": 1, "into": 20}])
        # Old 0 has two material branches, so it is a split, not a
        # continuation.
        self.assertEqual({r.old for r in lineage.continuations()}, set())


class AnchorPlanTest(unittest.TestCase):
    def test_unique_plan_is_adopted(self):
        previous, current = relabeled_pair()
        anchors = [Anchor([0], 7, [1, 2], signed_by="alice"),
                   Anchor([1], 9, [3, 4], signed_by="bob")]
        lineage = CommunityLineage(previous, current, anchors=anchors)
        self.assertTrue(lineage.plans_are_unique())
        plans = lineage.optimal_plans()
        self.assertEqual(len(plans), 1)
        adopted = lineage.adopted_plan()
        self.assertEqual(adopted.mapping_dict, {0: 7, 1: 9})
        self.assertEqual(adopted.total_retained, 4)

    def test_tie_returns_two_complete_plans(self):
        previous = Period({1: 0, 2: 0, 3: 0, 4: 0}, name="week-1")
        current = Period({1: 10, 2: 10, 3: 20, 4: 20}, name="week-2")
        anchors = [Anchor([0], 10, [1, 2], signed_by="alice"),
                   Anchor([0], 20, [3, 4], signed_by="bob")]
        lineage = CommunityLineage(previous, current, anchors=anchors)
        self.assertFalse(lineage.plans_are_unique())
        plans = lineage.optimal_plans(limit=2)
        self.assertEqual(len(plans), 2)
        for plan in plans:
            self.assertEqual(plan.total_retained, 2)
            self.assertEqual(len(plan.mappings), 1)
        adopted = lineage.adopted_plan()
        self.assertIn(adopted.mapping_dict, ({0: 10}, {0: 20}))
        # A default chosen in a tie is still anchor compliant.
        self.assertEqual(adopted.total_retained, 2)

    def test_old_label_retained_by_one_branch_only(self):
        previous = Period({1: 0, 2: 0, 3: 0, 4: 0}, name="week-1")
        current = Period({1: 10, 2: 10, 3: 20, 4: 20}, name="week-2")
        # One single anchor allows old 0 for both branches at once, but the
        # work order still forbids keeping the same label twice.
        anchor = Anchor([0], 10, [1, 2])
        second = Anchor([0], 20, [3, 4])
        lineage = CommunityLineage(previous, current,
                                   anchors=[anchor, second])
        plan = lineage.adopted_plan()
        old_labels = [old for old, _ in plan.mappings]
        self.assertEqual(len(old_labels), len(set(old_labels)))
        new_labels = [new for _, new in plan.mappings]
        self.assertEqual(len(new_labels), len(set(new_labels)))

    def test_new_community_adopts_one_label_at_most(self):
        previous = Period({1: 0, 2: 0, 3: 1, 4: 1}, name="week-1")
        current = Period({1: 10, 2: 10, 3: 10, 4: 10}, name="week-2")
        anchors = [Anchor([0], 10, [1, 2]),
                   Anchor([1], 10, [3, 4])]
        lineage = CommunityLineage(previous, current, anchors=anchors)
        plans = lineage.optimal_plans(limit=4)
        self.assertEqual(len(plans), 2)
        for plan in plans:
            self.assertEqual(len(plan.mappings), 1)

    def test_adopted_must_satisfy_anchors(self):
        previous, current = relabeled_pair()
        anchors = [Anchor([0], 7, [1, 2])]
        lineage = CommunityLineage(previous, current, anchors=anchors,
                                   adopted={1: 9})
        with self.assertRaises(ValueError):
            lineage.adopted_plan()

    def test_adopted_priority_wins_in_tie(self):
        previous = Period({1: 0, 2: 0, 3: 0, 4: 0}, name="week-1")
        current = Period({1: 10, 2: 10, 3: 20, 4: 20}, name="week-2")
        anchors = [Anchor([0], 10, [1, 2]), Anchor([0], 20, [3, 4])]
        lineage = CommunityLineage(previous, current, anchors=anchors,
                                   adopted={0: 20})
        plan = lineage.adopted_plan()
        self.assertEqual(plan.mapping_dict, {0: 20})
        self.assertEqual(plan.total_retained, 2)

    def test_only_confirmed_members_count(self):
        previous = Period({1: 0, 2: 0, 3: 1, 4: 1}, name="week-1",
                          evidence={2: UNOBSERVED})
        current = Period({1: 10, 2: 10, 3: 20, 4: 20}, name="week-2",
                         evidence={4: UNOBSERVED})
        anchors = [Anchor([0], 10, [1, 2]),
                   Anchor([1], 20, [3, 4])]
        lineage = CommunityLineage(previous, current, anchors=anchors)
        plan = lineage.adopted_plan()
        self.assertEqual(plan.total_retained, 2)
        self.assertEqual(plan.retained_members(0, 10), frozenset({1}))
        self.assertEqual(plan.retained_members(1, 20), frozenset({3}))

    def test_unverified_anchor_is_ignored(self):
        previous, current = relabeled_pair()
        verified = Anchor([0], 7, [1, 2], verified=True)
        unverified = Anchor([1], 9, [3, 4], verified=False)
        lineage = CommunityLineage(previous, current,
                                   anchors=[verified, unverified])
        plan = lineage.adopted_plan()
        self.assertEqual(plan.mapping_dict, {0: 7})


class EvidenceTest(unittest.TestCase):
    def test_unobserved_is_not_isolated(self):
        previous = Period({1: 0, 2: 0}, name="week-1",
                          evidence={1: UNOBSERVED, 2: ISOLATED})
        current = Period({1: 10, 2: 10}, name="week-2")
        lineage = CommunityLineage(previous, current)
        missing = lineage.missing_evidence()
        self.assertEqual(missing["unobserved_nodes"], [1])
        self.assertEqual(missing["confirmed_isolated_nodes"], [2])
        self.assertNotEqual(missing["unobserved_nodes"],
                            missing["confirmed_isolated_nodes"])
        self.assertEqual(previous.unobserved_nodes, frozenset({1}))
        self.assertEqual(previous.confirmed_isolated_nodes, frozenset({2}))
        self.assertFalse(previous.is_confirmed(1))
        self.assertTrue(previous.is_confirmed(2))

    def test_unobserved_member_marks_relation_incomplete(self):
        previous = Period({1: 0, 2: 0, 3: 1}, name="week-1",
                          evidence={2: UNOBSERVED})
        current = Period({1: 10, 2: 10, 3: 20}, name="week-2")
        lineage = CommunityLineage(previous, current)
        relations = {(r.old, r.new): r for r in lineage.relations}
        self.assertFalse(relations[(0, 10)].evidence_complete)
        self.assertEqual(relations[(0, 10)].unobserved_shared, 1)
        self.assertTrue(relations[(1, 20)].evidence_complete)


class ConflictTest(unittest.TestCase):
    def test_conflict_only_affects_listed_group(self):
        previous, current = relabeled_pair()
        lineage = CommunityLineage(previous, current)
        conflict = lineage.raise_conflict([("old", 0)], note="duplicate vote")
        self.assertEqual(lineage.pending_groups(),
                         [{"kind": "old", "value": 0}])
        self.assertEqual(lineage.status(0), "pending")
        self.assertEqual(lineage.status(1), "confirmed")
        self.assertEqual(lineage.current_status(7), "confirmed")
        self.assertEqual(lineage.current_status(9), "confirmed")
        lineage.resolve_conflict(conflict.id)
        self.assertEqual(lineage.status(0), "confirmed")

    def test_old_conclusion_reopens_independently(self):
        previous, current = relabeled_pair()
        lineage = CommunityLineage(previous, current)
        lineage.raise_conflict([("old", 0)], note="duplicate vote")
        lineage.reopen(1)
        self.assertEqual(lineage.status(0), "pending")
        self.assertEqual(lineage.status(1), "reopened")
        self.assertEqual(len(lineage.pending_groups()), 1)


class RecheckTest(unittest.TestCase):
    def test_recheck_reopens_original_weights_and_score(self):
        graph = nx.karate_club_graph()
        period = Period.from_graph(graph, name="week-1", random_state=0)
        report = period.recheck(graph=graph, include_weights=True)
        self.assertTrue(report["score_matches"])
        self.assertAlmostEqual(report["native_score"],
                               modularity(period.partition, graph))
        self.assertEqual(len(report["edges"]), graph.number_of_edges())
        for entry in report["communities"].values():
            self.assertEqual(len(entry["members"]), len(set(entry["members"])))
        # raw results stay available independently of reconciliation.
        raw = period.raw_results()
        self.assertEqual(raw["partition"], period.partition)
        self.assertEqual(raw["native_score"], period.native_score)

    def test_weights_survive_copy(self):
        previous = Period({1: 0, 2: 0, 3: 1},
                          edges={(1, 2): 2.0, (2, 3): 1.0})
        weights = previous.weights()
        self.assertEqual(weights[frozenset((1, 2))], 2.0)
        modified = previous.weights()
        modified[frozenset((1, 2))] = 99.
        self.assertEqual(previous.weights()[frozenset((1, 2))], 2.0)


class EdgeCorrectionTest(unittest.TestCase):
    def make_period(self, size=100):
        partition = {node: node // 10 for node in range(size)}
        edges = {frozenset((node, (node + 1) % size)): 1.0
                 for node in range(size)}
        return Period(partition, edges=edges)

    def test_access_follows_affected_communities_and_anchors(self):
        previous = self.make_period()
        current = self.make_period()
        anchors = [Anchor([0], 0, list(range(10))),
                   Anchor([5], 5, [50, 51])]
        lineage = CommunityLineage(previous, current, anchors=anchors)
        result = lineage.apply_edge_correction(3, 4, 2.0)
        access = set(result.access)
        self.assertIn(("previous", "community", 0), access)
        self.assertIn(("current", "community", 0), access)
        self.assertIn(("previous", "anchor", 0), access)
        self.assertNotIn(("previous", "anchor", 1), access)
        self.assertNotIn(("previous", "community", 5), access)

    def test_unrelated_growth_does_not_expand_access(self):
        small = self.make_period()
        big_partition = {node: node // 10 for node in range(100)}
        big_partition.update({1000 + node: 100 + node // 10
                              for node in range(1000)})
        big_edges = {frozenset((node, (node + 1) % 100)): 1.0
                     for node in range(100)}
        for node in range(1000):
            for offset in range(1, 4):
                other = 1000 + (node + offset) % 1000
                big_edges[frozenset((1000 + node, other))] = 1.0
        big = Period(big_partition, edges=big_edges)

        small_lineage = CommunityLineage(small, self.make_period())
        big_lineage = CommunityLineage(big, Period(big.partition,
                                                   edges=big.weights()))
        small_access = set(
            small_lineage.apply_edge_correction(3, 4, 2.0).access)
        big_access = set(big_lineage.apply_edge_correction(3, 4, 2.0).access)
        self.assertEqual(small_access & {
            ("previous", "community", 0),
            ("current", "community", 0)}, {
            ("previous", "community", 0),
            ("current", "community", 0)})
        self.assertEqual(big_access & {
            ("previous", "community", 0),
            ("current", "community", 0)}, {
            ("previous", "community", 0),
            ("current", "community", 0)})
        # Every visited entity relates to the corrected edge, so a ten times
        # larger unrelated region never widens the access set.
        unrelated = {entity for entity in big_access
                     if entity[1] == "community" and entity[2] >= 100}
        self.assertEqual(unrelated, set())

    def test_only_affected_communities_change(self):
        previous = self.make_period()
        lineage = CommunityLineage(previous, self.make_period())
        before = previous.community_stats()
        result = lineage.apply_edge_correction(3, 4, 5.0)
        after = previous.community_stats()
        changed = {label for label in before
                   if before[label] != after[label]}
        self.assertEqual(changed, set(result.affected_previous))
        for label in set(before) - changed:
            self.assertEqual(before[label], after[label])

    def test_incremental_score_matches_full_modularity(self):
        graph = nx.karate_club_graph()
        period = Period.from_graph(graph, name="week-1", random_state=0)
        corrected = copy.deepcopy(graph)
        original_score = period.native_score
        for node_a, node_b in [(0, 1), (2, 3), (4, 6), (0, 32)]:
            old_weight = period.weights().get(frozenset((node_a, node_b)), 0.)
            if corrected.has_edge(node_a, node_b):
                corrected[node_a][node_b]["weight"] = old_weight + 0.7
            else:
                corrected.add_edge(node_a, node_b, weight=old_weight + 0.7)
            period.set_edge_weight(node_a, node_b, old_weight + 0.7)
        self.assertAlmostEqual(period.score(),
                               modularity(period.partition, corrected))
        self.assertEqual(period.native_score, original_score)


class SummaryAndCliTest(unittest.TestCase):
    def test_summary_classifies_both_periods(self):
        previous, current = split_pair()
        lineage = CommunityLineage(previous, current)
        summary = lineage.summary()
        for key in ("previous", "current", "continuations", "splits",
                    "merges", "new_communities", "dissolved_communities",
                    "missing_evidence", "plan", "conflicts"):
            self.assertIn(key, summary)
        self.assertEqual(summary["splits"][0]["old"], 0)
        self.assertEqual(summary["merges"][0]["new"], 20)
        self.assertFalse(summary["relabeling_only"])
        self.assertIn("native_score", summary["previous"])
        self.assertIn("current_score", summary["current"])

    def test_cli_round_trip(self):
        try:
            from community.lineage_cli import main
        except ImportError:  # pragma: no cover - Python 2 fallback
            self.skipTest("cli requires Python 3")
        previous = {
            "name": "week-1",
            "partition": {"1": 0, "2": 0, "3": 1, "4": 1},
            "edges": [[1, 2, 1.0], [3, 4, 1.0]],
            "anchors": [{"old_labels": [0], "new_community": 7,
                         "members": [1, 2]}],
        }
        current = {
            "name": "week-2",
            "partition": {"1": 7, "2": 7, "3": 9, "4": 9},
            "edges": [[1, 2, 1.0], [3, 4, 1.0]],
        }
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: [
            os.remove(path) for path in
            (os.path.join(directory, name) for name in
             ("previous.json", "current.json"))])
        paths = []
        for name, document in (("previous.json", previous),
                               ("current.json", current)):
            path = os.path.join(directory, name)
            with open(path, "w") as handle:
                json.dump(document, handle)
            paths.append(path)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            main(paths)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["plan"]["adopted"]["total_retained"], 2)
        self.assertEqual(len(report["continuations"]), 2)


if __name__ == "__main__":
    unittest.main()
