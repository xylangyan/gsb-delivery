"""Batch reconciliation tests for GSB1109-PERSONAL-60049.

Every trajectory assertion goes through the real public
``slugify(algorithm='modern')`` pipeline via ``slugify.batch_review`` or the
scenario registry in ``tools/gsb60049_scenario.py``.
"""

from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path

from slugify import slugify as public_slugify
from slugify.batch_review import (
    ApprovedConfig,
    ArchiveItem,
    BatchRegistry,
    analyze_selection,
    plan_release,
    repeat_application,
    shortest_conflict_replay,
    trace_chain,
)
from tools.gsb60049_scenario import (
    OLD_HOLD_CHOICES,
    ORIGINAL_CHEAPEST_CHOICES,
    SWITCHED_HOLD_CHOICES,
    build_hold_pair_registry,
    build_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPORT_MODULE_PATH = REPO_ROOT / "tools" / "gsb60049_batch_report.py"


def load_report_module():
    spec = importlib.util.spec_from_file_location("gsb60049_batch_report", REPORT_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def make_registry(items, configs, aliases=frozenset()):
    return BatchRegistry(
        question_id="test-batch",
        configs={config.config_id: config for config in configs},
        items=tuple(items),
        signed_aliases=frozenset(aliases),
    )


class HoldTransitWitnessTests(unittest.TestCase):
    def test_green_chain_moves_original_to_hold_then_green_with_real_slugify(self):
        registry = build_registry()
        config = registry.config("cfg-green-hold")
        archive = registry.item("A-GREEN")

        # Direct public entry with the recorded knobs reproduces every edge.
        self.assertEqual(
            public_slugify(
                archive.initial,
                algorithm="modern",
                replacements=list(config.replacements),
                stopwords=list(config.stopwords),
                max_length=config.max_length,
                replacement_stage=config.replacement_stage,
            ),
            "hold",
        )
        self.assertEqual(config.review("hold"), "green")
        self.assertEqual(config.review("green"), "green")

        trace = trace_chain(archive.item_id, config, archive.initial)
        self.assertEqual(trace.status, "stable")
        self.assertEqual(trace.stable_name, "green")
        self.assertEqual(trace.nodes, ("gsb-g7-green", "hold", "green"))
        self.assertEqual([call.output for call in trace.calls], ["hold", "green", "green"])

    def test_blue_old_chain_uses_hold_then_blue(self):
        registry = build_registry()
        config = registry.config("cfg-blue-hold")
        trace = trace_chain("A-BLUE", config, registry.item("A-BLUE").initial)
        self.assertEqual(trace.status, "stable")
        self.assertEqual(trace.stable_name, "blue")
        self.assertEqual(trace.nodes, ("gsb-b2-blue", "hold", "blue"))
        self.assertEqual([call.output for call in trace.calls], ["hold", "blue", "blue"])
        self.assertEqual(repeat_application("hold", config, 3), ("blue", "blue", "blue"))

    def test_blue_alternative_chain_uses_distinct_wait_transit(self):
        registry = build_registry()
        config = registry.config("cfg-blue-wait")
        trace = trace_chain("A-BLUE", config, "gsb-b2-blue")
        self.assertEqual(trace.nodes, ("gsb-b2-blue", "wait", "blue"))
        self.assertEqual(trace.stable_name, "blue")
        self.assertEqual([call.output for call in trace.calls], ["wait", "blue", "blue"])


class HoldConflictReplayTests(unittest.TestCase):
    def test_old_transit_plan_has_shortest_two_station_conflict_replay(self):
        pair = build_hold_pair_registry()
        analysis = analyze_selection(pair, OLD_HOLD_CHOICES)
        self.assertFalse(analysis.safe)
        self.assertEqual(analysis.min_conflict_depth, 2)
        self.assertEqual(
            [(hit.kind, hit.name) for hit in analysis.hits], [("pair", "hold")]
        )

        replay = shortest_conflict_replay(pair, OLD_HOLD_CHOICES)
        self.assertIsNotNone(replay)
        assert replay is not None
        self.assertEqual(replay.depth, 2)
        self.assertEqual(replay.hit.name, "hold")
        self.assertEqual(
            [(step.station, step.item_id, step.source, step.target) for step in replay.steps],
            [
                ("WS-1", "A-GREEN", "gsb-g7-green", "hold"),
                ("WS-2", "A-BLUE", "gsb-b2-blue", "hold"),
            ],
        )
        self.assertFalse(replay.steps[0].collision)
        self.assertTrue(replay.steps[1].collision)
        self.assertIn("hold", replay.steps[1].collision_detail)
        # The BFS shortest depth agrees with the pairwise index-sum depth.
        self.assertEqual(replay.depth, analysis.min_conflict_depth)

        # Re-execute every witnessed edge through the real public entry.
        for step in replay.steps:
            config = pair.config(step.config_id)
            self.assertEqual(config.review(step.source), step.target)

    def test_switched_wait_plan_is_jointly_releasable(self):
        pair = build_hold_pair_registry()
        analysis = analyze_selection(pair, SWITCHED_HOLD_CHOICES)
        self.assertTrue(analysis.safe, [hit for hit in analysis.hits])
        self.assertIsNone(analysis.min_conflict_depth)
        self.assertIsNone(shortest_conflict_replay(pair, SWITCHED_HOLD_CHOICES))
        stable = {trace.item_id: trace.stable_name for trace in analysis.traces}
        self.assertEqual(stable, {"A-GREEN": "green", "A-BLUE": "blue"})


class AlphaBetaCycleTests(unittest.TestCase):
    def test_cycle_config_is_a_real_alpha_beta_two_cycle(self):
        registry = build_registry()
        cycle_config = registry.config("cfg-alpha-cycle")

        # Independent direct check against the public slugify entry.
        kwargs = dict(
            algorithm="modern",
            replacements=list(cycle_config.replacements),
            stopwords=list(cycle_config.stopwords),
            max_length=cycle_config.max_length,
            replacement_stage=cycle_config.replacement_stage,
        )
        self.assertEqual(public_slugify("alpha", **kwargs), "beta")
        self.assertEqual(public_slugify("beta", **kwargs), "alpha")

        trace = trace_chain("A-ALPHA", cycle_config, "alpha")
        self.assertEqual(trace.status, "cycle")
        self.assertEqual(trace.cycle_nodes, ("alpha", "beta"))
        self.assertIsNone(trace.stable_name)

        repeats = repeat_application("alpha", cycle_config, 8)
        self.assertEqual(
            repeats,
            ("beta", "alpha", "beta", "alpha", "beta", "alpha", "beta", "alpha"),
        )
        from_beta = repeat_application("beta", cycle_config, 4)
        self.assertEqual(from_beta, ("alpha", "beta", "alpha", "beta"))

    def test_repeating_each_single_config_has_distinct_result(self):
        registry = build_registry()
        cycle = registry.config("cfg-alpha-cycle")
        settle = registry.config("cfg-alpha-settle")
        self.assertEqual(
            repeat_application("alpha", cycle, 4), ("beta", "alpha", "beta", "alpha")
        )
        self.assertEqual(repeat_application("alpha", settle, 6), ("omega",) * 6)
        trace = trace_chain("A-ALPHA", settle, "alpha")
        self.assertEqual(trace.status, "stable")
        self.assertEqual(trace.stable_name, "omega")


class FullBatchPlannerTests(unittest.TestCase):
    def test_minimum_cost_safe_plan_matches_required_switch(self):
        registry = build_registry()
        result = plan_release(registry)

        self.assertTrue(result.analysis.safe)
        self.assertEqual(result.assignments_evaluated, 16)
        self.assertEqual(result.cost_distinct, 14)
        self.assertEqual(result.cost_per_use, 18)
        chosen = {choice.item_id: choice.config_id for choice in result.choices}
        self.assertEqual(
            chosen,
            {
                "A-GREEN": "cfg-green-hold",
                "A-BLUE": "cfg-blue-wait",
                "A-ALPHA": "cfg-alpha-settle",
                "A-CORAL": "cfg-gsb-color",
                "A-DUNE": "cfg-gsb-color",
                "A-EMERALD": "cfg-gsb-color",
                "A-HARBOR": "cfg-harbor-direct",
                "A-MIST-1": "cfg-mist-distinct",
                "A-MIST-2": "cfg-mist-shared",
                "A-FROST": "cfg-frost-stop",
            },
        )
        stable = {trace.item_id: trace.stable_name for trace in result.analysis.traces}
        self.assertEqual(
            stable,
            {
                "A-GREEN": "green",
                "A-BLUE": "blue",
                "A-ALPHA": "omega",
                "A-CORAL": "coral",
                "A-DUNE": "dune",
                "A-EMERALD": "emerald",
                "A-HARBOR": "harbor",
                "A-MIST-1": "mist-one",
                "A-MIST-2": "mist",
                "A-FROST": "frost",
            },
        )

    def test_original_cheapest_assignment_is_diagnosed_with_all_obstructions(self):
        registry = build_registry()
        analysis = analyze_selection(registry, ORIGINAL_CHEAPEST_CHOICES)
        self.assertFalse(analysis.safe)
        self.assertFalse(analysis.chains_stable)
        observed = {(hit.kind, hit.name, hit.depth) for hit in analysis.hits}
        self.assertIn(("alias", "signed-harbor", 1), observed)
        self.assertIn(("pair", "hold", 2), observed)
        self.assertIn(("pair", "mist", 2), observed)
        cycle_traces = [trace for trace in analysis.traces if trace.status == "cycle"]
        self.assertEqual(
            [(trace.item_id, trace.cycle_nodes) for trace in cycle_traces],
            [("A-ALPHA", ("alpha", "beta"))],
        )

        replay = shortest_conflict_replay(registry, ORIGINAL_CHEAPEST_CHOICES)
        self.assertIsNotNone(replay)
        assert replay is not None
        # The full original plan's shortest clash is the one-step alias trap.
        self.assertEqual(replay.depth, 1)
        self.assertEqual(replay.hit.kind, "alias")
        self.assertEqual(replay.steps[0].item_id, "A-HARBOR")
        self.assertEqual(replay.steps[0].target, "signed-harbor")


class OccupancySemanticsTests(unittest.TestCase):
    def test_same_final_name_is_occupancy_conflict(self):
        same = ApprovedConfig(
            config_id="cfg-same",
            replacements=(("p0", "same"),),
            max_length=16,
            replacement_stage="post",
            license_cost=1,
        )
        same_other = ApprovedConfig(
            config_id="cfg-same-other",
            replacements=(("q0", "same"),),
            max_length=16,
            replacement_stage="post",
            license_cost=1,
        )
        registry = make_registry(
            [
                ArchiveItem("P", "p", "p0", ("cfg-same",), station="WS-1"),
                ArchiveItem("Q", "q", "q0", ("cfg-same-other",), station="WS-2"),
            ],
            [same, same_other],
        )
        analysis = analyze_selection(registry, {"P": "cfg-same", "Q": "cfg-same-other"})
        self.assertFalse(analysis.safe)
        self.assertEqual(analysis.hits[0].name, "same")
        self.assertEqual(analysis.hits[0].depth, 2)
        replay = shortest_conflict_replay(
            registry, {"P": "cfg-same", "Q": "cfg-same-other"}
        )
        assert replay is not None
        self.assertEqual(replay.depth, 2)

    def test_never_left_initial_name_still_counts_as_occupancy(self):
        fixed = ApprovedConfig(
            config_id="cfg-fixed",
            replacements=(("fixed", "fixed"),),
            max_length=16,
            replacement_stage="post",
        )
        arrives = ApprovedConfig(
            config_id="cfg-arrives-fixed",
            replacements=(("s0", "fixed"),),
            max_length=16,
            replacement_stage="post",
        )
        registry = make_registry(
            [
                ArchiveItem("R", "r", "fixed", ("cfg-fixed",), station="WS-1"),
                ArchiveItem("S", "s", "s0", ("cfg-arrives-fixed",), station="WS-2"),
            ],
            [fixed, arrives],
        )
        analysis = analyze_selection(
            registry, {"R": "cfg-fixed", "S": "cfg-arrives-fixed"}
        )
        hit = next(hit for hit in analysis.hits if hit.name == "fixed")
        # R stays at node 0 (its initial, a fixed point); S reaches it at node 1.
        self.assertEqual((hit.item_id_a, hit.node_index_a, hit.depth), ("R", 0, 1))

    def test_identical_initial_names_clash_at_depth_zero(self):
        config = ApprovedConfig(
            config_id="cfg-identity",
            replacements=(),
            max_length=0,
        )
        registry = make_registry(
            [
                ArchiveItem("P", "p", "dup", ("cfg-identity",), station="WS-1"),
                ArchiveItem("Q", "q", "dup", ("cfg-identity",), station="WS-2"),
            ],
            [config],
        )
        analysis = analyze_selection(registry, {"P": "cfg-identity", "Q": "cfg-identity"})
        self.assertEqual(analysis.min_conflict_depth, 0)
        replay = shortest_conflict_replay(
            registry, {"P": "cfg-identity", "Q": "cfg-identity"}
        )
        assert replay is not None
        self.assertEqual(replay.depth, 0)
        self.assertEqual(replay.steps, ())

    def test_signed_alias_is_forbidden_at_any_chain_node(self):
        via_alias = ApprovedConfig(
            config_id="cfg-via-alias",
            replacements=(("t0", "taken-alias"),),
            max_length=16,
            replacement_stage="post",
        )
        registry = make_registry(
            [ArchiveItem("T", "t", "t0", ("cfg-via-alias",), station="WS-1")],
            [via_alias],
            aliases={"taken-alias"},
        )
        analysis = analyze_selection(registry, {"T": "cfg-via-alias"})
        self.assertFalse(analysis.safe)
        self.assertEqual(analysis.hits[0].kind, "alias")
        replay = shortest_conflict_replay(registry, {"T": "cfg-via-alias"})
        assert replay is not None
        self.assertEqual(replay.depth, 1)
        self.assertEqual(replay.steps[0].target, "taken-alias")

    def test_reused_config_license_is_counted_once(self):
        shared = ApprovedConfig(
            config_id="cfg-shared-color",
            replacements=(("p0", "plum"), ("q0", "quartz")),
            stopwords=("batch",),
            max_length=24,
            license_cost=5,
            replacement_stage="post",
        )
        registry = make_registry(
            [
                ArchiveItem("P", "p", "batch-p0", ("cfg-shared-color",), station="WS-1"),
                ArchiveItem("Q", "q", "batch-q0", ("cfg-shared-color",), station="WS-2"),
            ],
            [shared],
        )
        result = plan_release(registry)
        self.assertTrue(result.analysis.safe)
        self.assertEqual(result.cost_distinct, 5)
        self.assertEqual(result.cost_per_use, 10)
        self.assertEqual(result.distinct_config_ids, ("cfg-shared-color",))


class PlanningEfficiencyTests(unittest.TestCase):
    def test_many_shared_prefix_items_plan_without_order_enumeration(self):
        count = 40
        rules = tuple((f"pref-{index:02d}-code", f"name-{index:02d}") for index in range(count))
        config = ApprovedConfig(
            config_id="cfg-prefix-family",
            replacements=rules,
            stopwords=("gsb",),
            max_length=24,
            license_cost=1,
            replacement_stage="post",
        )
        items = tuple(
            ArchiveItem(
                item_id=f"P-{index:02d}",
                title=f"prefix item {index}",
                initial=f"gsb-pref-{index:02d}-code",
                option_config_ids=("cfg-prefix-family",),
                station="WS-1" if index % 2 == 0 else "WS-2",
            )
            for index in range(count)
        )
        registry = make_registry(items, [config])

        started = time.perf_counter()
        result = plan_release(registry)
        elapsed = time.perf_counter() - started

        self.assertTrue(result.analysis.safe)
        self.assertEqual(result.assignments_evaluated, 1)
        self.assertLess(elapsed, 2.0)
        stable_names = {trace.stable_name for trace in result.analysis.traces}
        self.assertEqual(len(stable_names), count)
        self.assertTrue(all(name.startswith("name-") for name in stable_names))


class PublicEntryCompatibilityTests(unittest.TestCase):
    def test_default_slugify_entry_and_legacy_shape_are_unchanged(self):
        import slugify as slugify_package

        self.assertIs(slugify_package.slugify, public_slugify)
        # Default remains the frozen legacy pipeline (entity quote handling).
        self.assertEqual(public_slugify("a&#39;b"), "ab")
        # Explicit modern opt-in keeps the newer word behavior.
        self.assertEqual(public_slugify("a&#39;b", algorithm="modern"), "a-b")
        # The batch layer is exported but does not alter the default call.
        self.assertTrue(hasattr(slugify_package, "plan_release"))
        self.assertEqual(public_slugify("Hello World!"), "hello-world")

    def test_report_generator_self_checks_and_renders_key_witnesses(self):
        module = load_report_module()
        evidence, _objects = module.build_evidence()
        module.self_check(evidence)
        markdown = module.render_markdown(evidence)
        for fragment in (
            "最短冲突长度为 **2 步**",
            "`gsb-g7-green` → `hold` → `green`",
            "`gsb-b2-blue` → `wait` → `blue`",
            "beta` → `alpha` → `beta`",
            "GSB1109-PERSONAL-60049",
        ):
            self.assertIn(fragment, markdown, fragment)
        jsonable = module.jsonable(evidence)
        self.assertEqual(jsonable["question_id"], "GSB1109-PERSONAL-60049")


if __name__ == "__main__":
    unittest.main()
