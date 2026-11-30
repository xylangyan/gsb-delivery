"""Tests for the provenance-aware :mod:`graphtage.lineage` report.

Every test builds documents in memory. The source of truth for a relocation is a stable rule identity, never a
similarity score; the ambiguous tests deliberately make identity unavailable so that the report has to fall back on
the fact that the scope difference is independent of which copy is paired with which.
"""

import json
import subprocess
import sys
from io import StringIO
from unittest import TestCase

import graphtage
from graphtage.lineage import (
    AcceptanceReport,
    AmbiguousScopeChange,
    ContentChange,
    LineageOptions,
    LineageReport,
    Relocation,
    Scope,
    acceptance_report,
    build_report,
    lineage_report,
)
from graphtage.printer import Printer

MONTHS = ("2026-01", "2026-02")


def document(default_rules, months=None, **sections):
    """Builds a rule document with a default section and the given month sections.

    Args:
        default_rules: The rules in the default section.
        months: The month names to create empty sections for. Defaults to :data:`MONTHS`.
        **sections: Additional sections, keyed by section name, whose values are rule lists.

    Returns:
        dict: The document.

    """
    if months is None:
        months = MONTHS
    result = {"default": {"rules": list(default_rules)}}
    for month in months:
        result[month] = {"months": [month], "rules": list(sections.pop(month, ()))}
    result.update(sections)
    return result


def rule(rule_id, condition="drop blank lines", action="drop"):
    """Builds a rule mapping."""
    return {"id": rule_id, "condition": condition, "action": action}


class TestRelocationByIdentity(TestCase):
    """A stable identity, not similarity, decides which copy moved."""

    def test_only_the_moved_twin_is_a_relocation(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        report = lineage_report(before, after)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        move = report.relocations[0]
        self.assertEqual(("default",), move.from_section)
        self.assertEqual(("2026-01",), move.to_section)
        self.assertEqual(("2026-01", "2026-02"), move.from_scope.months)
        self.assertEqual(("2026-01",), move.to_scope.months)
        self.assertEqual((), move.added_months)
        self.assertEqual(("2026-02",), move.removed_months)
        self.assertEqual("identity", move.matched_by)

    def test_the_stationary_twin_keeps_its_provenance(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        report = lineage_report(before, after)

        self.assertEqual([], report.added)
        self.assertEqual([], report.removed)
        self.assertNotIn("R2", {move.rule_id for move in report.relocations})
        before_r2 = [record for record in report.from_rules if record.identity == "R2"]
        after_r2 = [record for record in report.to_rules if record.identity == "R2"]
        self.assertEqual(1, len(before_r2))
        self.assertEqual(1, len(after_r2))
        self.assertEqual(("default",), before_r2[0].section_path)
        self.assertEqual(("default",), after_r2[0].section_path)
        self.assertEqual(("2026-01", "2026-02"), before_r2[0].scope.months)
        self.assertEqual(("2026-01", "2026-02"), after_r2[0].scope.months)

    def test_a_twin_with_an_edited_body_is_still_matched_by_identity(self):
        """The edited copy is the far more natural match; similarity alone would prefer the untouched twin."""
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1", condition="drop blank lines and comments")]})
        report = lineage_report(before, after)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        self.assertEqual([("R1", "condition")], [(change.rule_id, change.field) for change in report.content_changes])

    def test_a_relocation_lists_months_added_as_well_as_removed(self):
        """Moving from a narrower section into the default section widens the set of months that are read."""
        before = document([], **{"2026-01": [rule("R1")]})
        after = document([rule("R1")])
        report = lineage_report(before, after)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        move = report.relocations[0]
        self.assertEqual(("2026-01",), move.from_scope.months)
        self.assertEqual(("2026-01", "2026-02"), move.to_scope.months)
        self.assertEqual(("2026-02",), move.added_months)
        self.assertEqual((), move.removed_months)

    def test_months_can_come_from_a_range(self):
        before = {
            "default": {"rules": [rule("R1")]},
            "2026-Q1": {"months": ["2026-01..2026-02"], "rules": []},
            "2026-03": {"months": ["2026-03"], "rules": []},
        }
        after = {
            "default": {"rules": []},
            "2026-Q1": {"months": ["2026-01..2026-02"], "rules": [rule("R1")]},
            "2026-03": {"months": ["2026-03"], "rules": []},
        }
        report = lineage_report(before, after)

        move = report.relocations[0]
        self.assertEqual(("2026-01", "2026-02"), move.to_scope.months)
        self.assertEqual(("2026-01", "2026-02", "2026-03"), move.from_scope.months)
        self.assertEqual(("2026-03",), move.removed_months)

    def test_a_section_named_for_a_month_supplies_its_scope(self):
        before = {"default": {"rules": [rule("R1")]}, "2026-01": {"rules": []}}
        after = {"default": {"rules": []}, "2026-01": {"rules": [rule("R1")]}}
        report = lineage_report(before, after)

        move = report.relocations[0]
        self.assertEqual(("2026-01",), move.to_scope.months)
        self.assertEqual("section_name", move.to_scope.source)


class TestDocumentLayouts(TestCase):
    """Rule documents take several common shapes; the report handles the structural ones generically."""

    def test_a_list_of_named_sections(self):
        before = {"partitions": [
            {"name": "default", "rules": [rule("R1"), rule("R2")]},
            {"name": "2026-01", "months": ["2026-01"], "rules": []},
            {"name": "2026-02", "months": ["2026-02"], "rules": []},
        ]}
        after = {"partitions": [
            {"name": "default", "rules": [rule("R2")]},
            {"name": "2026-01", "months": ["2026-01"], "rules": [rule("R1")]},
            {"name": "2026-02", "months": ["2026-02"], "rules": []},
        ]}
        report = lineage_report(before, after)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        self.assertEqual(("default",), report.relocations[0].from_section)
        self.assertEqual(("2026-01",), report.relocations[0].to_section)

    def test_a_rule_field_named_for_a_section_key_is_still_a_rule(self):
        """A rule may carry its own ``months`` field; that must not reclassify it as a section."""
        before = document([{**rule("R1"), "months": ["2026-01"]}])
        after = document([{**rule("R1"), "months": ["2026-02"]}])
        report = lineage_report(before, after)

        self.assertEqual(1, len(report.from_rules))
        self.assertEqual(1, len(report.to_rules))

    def test_rules_keyed_by_name(self):
        """``{"rules": {"strip-blank-lines": {...}}}`` uses the mapping key as the rule identity."""
        before = {"sections": [
            {"name": "default", "rules": {"R1": {"condition": "x"}, "R2": {"condition": "x"}}},
            {"name": "2026-01", "months": ["2026-01"]},
            {"name": "2026-02", "months": ["2026-02"]},
        ]}
        after = {"sections": [
            {"name": "default", "rules": {"R2": {"condition": "x"}}},
            {"name": "2026-01", "months": ["2026-01"], "rules": {"R1": {"condition": "x"}}},
            {"name": "2026-02", "months": ["2026-02"]},
        ]}
        report = lineage_report(before, after)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        self.assertEqual(("2026-02",), report.relocations[0].removed_months)
        self.assertEqual(["R2"], [record.identity for record in report.provenance if not record.relocated])

    def test_a_rule_scope_field_is_not_a_content_change(self):
        before = document([{**rule("R1"), "months": ["2026-01"]}])
        after = document([{**rule("R1"), "months": ["2026-02"]}])
        report = lineage_report(before, after)

        self.assertEqual([], report.content_changes)
        self.assertEqual(1, len(report.scope_changes))

    def test_a_section_name_that_is_a_month_supplies_the_scope(self):
        before = {"default": {"rules": [rule("R1")]}, "2026-01": {"rules": []}, "2026-02": {"rules": []}}
        after = {"default": {"rules": []}, "2026-01": {"rules": []}, "2026-02": {"rules": [rule("R1")]}}
        move = lineage_report(before, after).relocations[0]

        self.assertEqual(("2026-02",), move.to_scope.months)
        self.assertEqual(("2026-01",), move.removed_months)


class TestContentChanges(TestCase):
    """Attribute changes are reported separately from placement changes."""

    def test_a_field_change_is_reported_once(self):
        before = document([rule("R1", action="drop")])
        after = document([rule("R1", action="warn")])
        report = lineage_report(before, after)

        self.assertEqual(1, len(report.content_changes))
        change = report.content_changes[0]
        self.assertIsInstance(change, ContentChange)
        self.assertEqual("action", change.field)
        self.assertEqual("drop", change.before)
        self.assertEqual("warn", change.after)
        self.assertEqual([], report.relocations)

    def test_nested_field_changes_use_a_dotted_path(self):
        before = document([{"id": "R1", "when": {"day": 1}}])
        after = document([{"id": "R1", "when": {"day": 2}}])
        change = lineage_report(before, after).content_changes[0]

        self.assertEqual("when.day", change.field)
        self.assertEqual(1, change.before)
        self.assertEqual(2, change.after)

    def test_an_added_field_has_no_old_value(self):
        before = document([{"id": "R1", "action": "drop"}])
        after = document([{"id": "R1", "action": "drop", "priority": "INFO"}])
        change = lineage_report(before, after).content_changes[0]

        self.assertEqual("priority", change.field)
        self.assertIsNone(change.before)
        self.assertEqual("INFO", change.after)

    def test_placement_and_identity_fields_are_not_content(self):
        """A rule that only moved must not also look like a content edit."""
        before = document([{"id": "R1", "section": "old", "condition": "x"}])
        after = document([], **{"2026-01": [{"id": "R1", "section": "new", "condition": "x"}]})
        report = lineage_report(before, after)

        self.assertEqual([], report.content_changes)
        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])

    def test_an_attribute_change_and_a_relocation_share_a_report(self):
        """Each finding stays anchored to the concrete rule node on both sides."""
        before = document([rule("R1", action="drop"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1", action="warn")]})
        report = lineage_report(before, after)

        self.assertEqual(1, len(report.content_changes))
        self.assertEqual(1, len(report.relocations))
        change = report.content_changes[0]
        move = report.relocations[0]
        self.assertEqual("rule:R1", _anchor(change.from_node))
        self.assertEqual("rule:R1", _anchor(change.to_node))
        self.assertEqual("rule:R1", _anchor(move.from_node))
        self.assertEqual("rule:R1", _anchor(move.to_node))
        self.assertEqual(("default", "rules", 0), change.from_path)
        self.assertEqual(("2026-01", "rules", 0), move.to_path)

    def test_paths_distinguish_multiple_identical_twins(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R1"), rule("R2", action="warn")])
        change = lineage_report(before, after).content_changes[0]

        self.assertEqual(("default", "rules", 1), change.from_path)
        self.assertEqual(("default", "rules", 1), change.to_path)


class TestAmbiguity(TestCase):
    """Without a reliable identity, equal pairings must not be resolved by similarity."""

    def test_two_identical_rules_on_each_side_do_not_produce_a_move(self):
        before = document([_anonymous(), _anonymous()])
        after = document([], **{"2026-01": [_anonymous(), _anonymous()]})
        report = lineage_report(before, after)

        self.assertEqual([], report.relocations)
        self.assertEqual(1, len(report.ambiguous_scope_changes))
        change = report.ambiguous_scope_changes[0]
        self.assertIsInstance(change, AmbiguousScopeChange)
        self.assertEqual(4, change.candidate_pairs)
        self.assertEqual((), change.added_months)
        self.assertEqual(("2026-02",), change.removed_months)
        self.assertEqual(("2026-01", "2026-02"), change.from_months)
        self.assertEqual(("2026-01",), change.to_months)

    def test_an_ambiguous_change_stays_scope_only_even_with_an_attribute_edit(self):
        before = document([_anonymous(), _anonymous()])
        after = document([], **{"2026-01": [_anonymous(action="warn"), _anonymous()]})
        report = lineage_report(before, after)

        self.assertEqual([], report.relocations)
        self.assertEqual([], report.content_changes)
        self.assertEqual(("2026-02",), report.ambiguous_scope_changes[0].removed_months)

    def test_disabling_identity_makes_a_duplicated_identity_ambiguous(self):
        """Two rules carrying the same id are as undecidable as two rules carrying none."""
        before = document([rule("R1"), rule("R1")])
        after = document([], **{"2026-01": [rule("R1"), rule("R1")]})
        report = lineage_report(before, after)

        self.assertEqual([], report.relocations)
        self.assertEqual(1, len(report.ambiguous_scope_changes))

    def test_trusting_duplicate_identities_resolves_them(self):
        before = document([rule("R1"), rule("R1")])
        after = document([], **{"2026-01": [rule("R1"), rule("R1")]})
        report = lineage_report(before, after, options=LineageOptions(trust_duplicate_identities=True))

        self.assertEqual(2, len(report.relocations))
        self.assertEqual([], report.ambiguous_scope_changes)

    def test_an_ambiguous_example_never_names_a_specific_rule(self):
        before = document([_anonymous(), _anonymous()])
        after = document([], **{"2026-01": [_anonymous(), _anonymous()]})
        report = lineage_report(before, after)

        rendered = report.render()
        self.assertIn("individual moves are not asserted", rendered)
        self.assertNotIn(" moved ", rendered)

    def test_a_single_pair_of_anonymous_rules_is_a_definite_move(self):
        """Exactly one candidate pair on each side is not an ambiguous pairing, even without an identity."""
        before = document([_anonymous()])
        after = document([], **{"2026-01": [_anonymous()]})
        report = lineage_report(before, after)

        self.assertEqual(["drop blank lines"], [move.rule_id for move in report.relocations])
        self.assertEqual("content", report.relocations[0].matched_by)

    def test_require_identity_for_moves_downgrades_a_content_pair(self):
        before = document([_anonymous()])
        after = document([], **{"2026-01": [_anonymous()]})
        report = lineage_report(before, after, options=LineageOptions(require_identity_for_moves=True))

        self.assertEqual([], report.relocations)
        self.assertEqual(("2026-02",), report.scope_changes[0].removed_months)


class TestScope(TestCase):
    """The scope is the set of source partitions a rule is read for."""

    def test_default_sections_are_read_for_every_month(self):
        report = lineage_report(document([rule("R1")]), document([rule("R1")]))
        record = report.from_rules[0]
        self.assertEqual(("2026-01", "2026-02"), record.scope.months)
        self.assertEqual("root", record.scope.source)

    def test_a_child_section_inherits_its_parent_scope(self):
        before = {"2026-Q1": {"months": ["2026-01", "2026-02"], "sub": {"rules": [rule("R1")]}}}
        after = {"2026-Q1": {"months": ["2026-01", "2026-02"], "sub": {"rules": [rule("R1")]}}}
        report = lineage_report(before, after)
        record = report.from_rules[0]

        self.assertEqual(("2026-01", "2026-02"), record.scope.months)
        self.assertEqual("declared", record.scope.source)

    def test_a_child_section_may_narrow_its_parent_scope(self):
        before = {"2026": {"months": ["2026-01", "2026-02"], "end": {"months": ["2026-02"], "rules": [rule("R1")]}}}
        after = {"2026": {"months": ["2026-01", "2026-02"], "end": {"months": ["2026-02"], "rules": [rule("R1")]}}}
        report = lineage_report(before, after)
        record = report.from_rules[0]

        self.assertEqual(("2026-02",), record.scope.months)

    def test_a_rule_own_scope_field_wins(self):
        before = document([{**rule("R1"), "months": ["2026-02"]}])
        after = document([{**rule("R1"), "months": ["2026-02"]}])
        report = lineage_report(before, after)
        record = report.from_rules[0]

        self.assertEqual(("2026-02",), record.scope.months)
        self.assertEqual("declared", record.scope.source)

    def test_a_scope_change_without_a_move_is_reported(self):
        before = document([{**rule("R1"), "months": ["2026-01"]}])
        after = document([{**rule("R1"), "months": ["2026-02"]}])
        report = lineage_report(before, after)

        self.assertEqual([], report.relocations)
        self.assertEqual(1, len(report.scope_changes))
        self.assertEqual(("2026-02",), report.scope_changes[0].added_months)
        self.assertEqual(("2026-01",), report.scope_changes[0].removed_months)

    def test_a_document_without_months_uses_a_universal_scope(self):
        before = {"rules": [rule("R1")]}
        after = {"rules": [rule("R1")]}
        report = lineage_report(before, after)
        record = report.from_rules[0]

        self.assertEqual(("*",), record.scope.months)
        self.assertTrue(record.scope.universal)

    def test_a_scope_can_be_supplied_by_a_callback(self):
        before = {"groups": {"g1": {"members": [rule("R1")]}}}
        after = {"groups": {"g1": {"members": [rule("R1")]}}}
        options = LineageOptions(
            identity=("id",),
            is_rule=lambda mapping, path: "id" in mapping,
            scope=lambda mapping, path, section_path: ("2026-01",) if "members" in mapping else None,
        )
        report = lineage_report(before, after, options=options)
        record = report.from_rules[0]

        self.assertEqual(("2026-01",), record.scope.months)

    def test_scope_comparison_is_order_insensitive(self):
        self.assertEqual(Scope(("2026-02", "2026-01")), Scope(("2026-01", "2026-02")))
        self.assertEqual(((), ()), Scope(("2026-01",)).difference(Scope(("2026-01",))))


class TestReportApi(TestCase):
    """The report is usable as a library and serializes without Graphtage-specific types."""

    def test_the_documented_aliases_are_the_same_type(self):
        self.assertIs(LineageReport, AcceptanceReport)
        report = acceptance_report(document([]), document([]))
        self.assertIsInstance(report, LineageReport)
        self.assertEqual(LineageReport, type(build_report(document([]), document([]))))

    def test_an_unchanged_pair_is_clean(self):
        report = lineage_report(document([rule("R1")]), document([rule("R1")]))
        self.assertTrue(report.is_clean)
        self.assertFalse(report.has_changes)
        self.assertEqual([], list(report))

    def test_json_is_machine_readable(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1", action="warn")]})
        payload = json.loads(lineage_report(before, after).to_json())

        self.assertEqual(["R1"], [move["identity"] for move in payload["relocations"]])
        self.assertEqual(["action"], [change["field"] for change in payload["content_changes"]])
        self.assertEqual(["2026-02"], payload["relocations"][0]["removed_months"])
        self.assertEqual("$", payload["relocations"][0]["from_path"].split(".")[0])

    def test_the_human_report_is_rendered_and_printed(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1", action="warn")]})
        report = lineage_report(before, after)

        self.assertIn("R1 moved default -> 2026-01", report.render())
        stream = StringIO()
        report.print(Printer(out_stream=stream, ansi_color=False, quiet=True))
        self.assertIn("R1 moved default -> 2026-01", stream.getvalue())

    def test_a_file_path_is_accepted(self):
        from graphtage.utils import Tempfile
        before = json.dumps(document([rule("R1"), rule("R2")])).encode("utf-8")
        after = json.dumps(document([rule("R2")], **{"2026-01": [rule("R1")]})).encode("utf-8")
        with Tempfile(before, suffix=".json") as from_path, Tempfile(after, suffix=".json") as to_path:
            report = lineage_report(from_path, to_path)

        self.assertEqual(["R1"], [move.rule_id for move in report.relocations])
        self.assertIsNotNone(report.from_source)

    def test_content_keys_restrict_what_counts_as_content(self):
        before = document([{"id": "R1", "condition": "x", "updated": "2026-01-01"}])
        after = document([{"id": "R1", "condition": "y", "updated": "2026-02-01"}])
        report = lineage_report(before, after, options=LineageOptions(content_keys=("condition",)))

        self.assertEqual(["condition"], [change.field for change in report.content_changes])

    def test_a_key_reordered_rule_has_no_content_change(self):
        before = document([{"id": "R1", "condition": "x", "action": "drop"}])
        after = document([{"action": "drop", "condition": "x", "id": "R1"}])
        self.assertEqual([], lineage_report(before, after).content_changes)


class TestOrdinaryDiffIsUnaffected(TestCase):
    """The report is additive; the ordinary diff call keeps its behavior."""

    def test_diff_still_reports_removal_and_insertion_for_a_move(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        from_tree = graphtage.json.build_tree(before)
        to_tree = graphtage.json.build_tree(after)
        diff = from_tree.diff(to_tree)

        self.assertGreater(diff.edited_cost(), 0)
        self.assertFalse(hasattr(diff, "relocations"))
        self.assertFalse(any(hasattr(node, "lineage") for node in diff.dfs()))

    def test_reporting_does_not_annotate_the_inputs(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        from_tree = graphtage.json.build_tree(before)
        to_tree = graphtage.json.build_tree(after)
        lineage_report(from_tree, to_tree)

        self.assertFalse(from_tree.edited)
        self.assertFalse(to_tree.edited)
        self.assertFalse(any(node.edited for node in from_tree.dfs()))
        self.assertFalse(any(node.edited for node in to_tree.dfs()))

    def test_the_cli_diff_path_is_unchanged(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        from graphtage.utils import Tempfile
        with Tempfile(json.dumps(before).encode(), suffix=".json") as from_path, \
                Tempfile(json.dumps(after).encode(), suffix=".json") as to_path:
            result = subprocess.run(
                [sys.executable, "-m", "graphtage", "--no-status", from_path, to_path],
                capture_output=True,
            )
        self.assertEqual(1, result.returncode, result.stderr.decode())
        self.assertNotIn(b"relocation", result.stdout.lower())


class TestCli(TestCase):
    """The ``graphtage-lineage`` entry point is a thin wrapper around the library report."""

    @staticmethod
    def run_cli(before, after, *args):
        from graphtage.utils import Tempfile
        with Tempfile(json.dumps(before).encode(), suffix=".json") as from_path, \
                Tempfile(json.dumps(after).encode(), suffix=".json") as to_path:
            return subprocess.run(
                [sys.executable, "-m", "graphtage.lineage", *args, from_path, to_path],
                capture_output=True,
            )

    def test_cli_prints_a_report_and_returns_one_for_a_move(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        result = self.run_cli(before, after)

        self.assertEqual(1, result.returncode, result.stderr.decode())
        self.assertIn(b"R1 moved default -> 2026-01", result.stdout)
        self.assertNotIn(b"R2 moved", result.stdout)

    def test_cli_json_contains_the_machine_readable_report(self):
        before = document([rule("R1")])
        after = document([], **{"2026-01": [rule("R1", action="warn")]})
        result = self.run_cli(before, after, "--json")

        payload = json.loads(result.stdout)
        self.assertEqual(["R1"], [move["identity"] for move in payload["relocations"]])
        self.assertEqual(["action"], [change["field"] for change in payload["content_changes"]])

    def test_cli_returns_zero_for_identical_documents(self):
        same = document([rule("R1")])
        result = self.run_cli(same, same)
        self.assertEqual(0, result.returncode, result.stderr.decode())

    def test_the_stable_cli_module_reexports_the_report_api(self):
        from graphtage.lineage import LineageReport
        from graphtage.lineage_cli import LineageReport as CliLineageReport

        self.assertIs(LineageReport, CliLineageReport)

    def test_the_main_cli_lineage_mode_is_opt_in(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        from graphtage.utils import Tempfile
        with Tempfile(json.dumps(before).encode(), suffix=".json") as from_path, \
                Tempfile(json.dumps(after).encode(), suffix=".json") as to_path:
            result = subprocess.run(
                [sys.executable, "-m", "graphtage", "--no-status", "--lineage", from_path, to_path],
                capture_output=True,
            )
        self.assertEqual(1, result.returncode, result.stderr.decode())
        self.assertIn(b"R1 moved default -> 2026-01", result.stdout)
        self.assertNotIn(b'"rules"', result.stdout)

    def test_the_main_cli_lineage_json_mode_emits_json(self):
        before = document([rule("R1")])
        after = document([], **{"2026-01": [rule("R1")]})
        from graphtage.utils import Tempfile
        with Tempfile(json.dumps(before).encode(), suffix=".json") as from_path, \
                Tempfile(json.dumps(after).encode(), suffix=".json") as to_path:
            result = subprocess.run(
                [sys.executable, "-m", "graphtage", "--no-status", "--lineage-json", from_path, to_path],
                capture_output=True,
            )
        payload = json.loads(result.stdout)
        self.assertEqual(["R1"], [move["identity"] for move in payload["relocations"]])


def _anonymous(condition="drop blank lines", action="drop"):
    """Builds a rule with no identity field."""
    return {"condition": condition, "action": action}


def _anchor(node):
    """Returns a stable label for a rule node captured by the report."""
    if isinstance(node, dict):
        return f"rule:{node.get('id')}"
    return repr(node)


def _rules(report):
    """Returns both sides of every paired finding in a report, for provenance assertions."""
    return [*report.content_changes, *report.relocations, *report.scope_changes]


class _Pairs:
    """A lightweight view over both sides of a finding."""

    def __init__(self, finding):
        self.rule_id = finding.rule_id
        self.from_section = finding.from_section
        self.from_scope = finding.from_scope
        self.to_scope = finding.to_scope
        self.to_section = finding.to_section


class TestReportFindings(TestCase):
    """Sanity checks on the finding containers themselves."""

    def test_a_relocation_exposes_both_sides(self):
        before = document([rule("R1")])
        after = document([], **{"2026-01": [rule("R1")]})
        move = lineage_report(before, after).relocations[0]

        self.assertIsInstance(move, Relocation)
        self.assertEqual(("default",), move.from_section)
        self.assertEqual(("2026-01",), move.to_section)

    def test_provenance_covers_unchanged_rules_too(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        report = lineage_report(before, after)
        by_identity = {record.identity: record for record in report.provenance}

        self.assertEqual({"R1", "R2"}, set(by_identity))
        self.assertTrue(by_identity["R1"].relocated)
        self.assertFalse(by_identity["R2"].relocated)
        self.assertEqual(("default",), by_identity["R2"].from_sections)
        self.assertEqual(("default",), by_identity["R2"].to_sections)
        self.assertEqual(("2026-01", "2026-02"), by_identity["R2"].from_months)
        self.assertEqual(("2026-01", "2026-02"), by_identity["R2"].to_months)

    def test_an_ambiguous_group_is_not_recorded_as_matched(self):
        before = document([_anonymous(), _anonymous()])
        after = document([], **{"2026-01": [_anonymous(), _anonymous()]})
        report = lineage_report(before, after)
        record = report.provenance[0]

        self.assertFalse(record.matched)
        self.assertTrue(record.ambiguous)
        self.assertEqual(2, len(record.from_rules))
        self.assertEqual(2, len(record.to_rules))
        self.assertEqual(("2026-02",), record.removed_months)

    def test_a_duplicate_identity_is_not_treated_as_certain(self):
        before = document([rule("R1"), rule("R1")])
        after = document([], **{"2026-01": [rule("R1"), rule("R1")]})
        report = lineage_report(before, after)

        self.assertEqual([], report.relocations)
        self.assertEqual("R1", report.provenance[0].identity)
        self.assertTrue(report.provenance[0].ambiguous)

    def test_provenance_is_serialized(self):
        before = document([rule("R1"), rule("R2")])
        after = document([rule("R2")], **{"2026-01": [rule("R1")]})
        payload = json.loads(lineage_report(before, after).to_json())

        records = {record["identity"]: record for record in payload["provenance"]}
        self.assertTrue(records["R1"]["relocated"])
        self.assertFalse(records["R2"]["relocated"])
        self.assertEqual(["2026-02"], records["R1"]["removed_months"])

    def test_the_aliases_expose_the_same_lists(self):
        before = document([rule("R1")])
        after = document([], **{"2026-01": [rule("R1")]})
        report = lineage_report(before, after)

        self.assertIs(report.moves, report.relocations)
        self.assertIs(report.changes, report.content_changes)
        self.assertIs(report.ambiguous, report.ambiguous_scope_changes)


# ``_rules`` above returns findings, not RuleRecords. These helpers keep the provenance assertions readable without
# exposing the private walker from the public API.
def _paired_records(report):
    """Returns ``(rule_id, from_section, to_section, from_scope, to_scope)`` for every finding."""
    return [
        (finding.rule_id, finding.from_section, finding.to_section, finding.from_scope, finding.to_scope)
        for finding in _rules(report)
    ]
