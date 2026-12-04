"""Tests for approval-driven deprecated parameter refactoring."""

from __future__ import annotations

import pytest

import mwparserfromhell
from mwparserfromhell.refactor import (
    Approval,
    ApprovalTable,
    FieldStatus,
    RefactorEngine,
    RequiredField,
)


def _engine(approvals, required=None):
    return RefactorEngine(ApprovalTable(approvals, required))


def _only(report):
    assert len(report.templates) == 1
    return report.templates[0]


class TestApprovalValidation:
    def test_bad_kind(self):
        with pytest.raises(ValueError):
            Approval("T", "rename", 0)

    def test_explicitize_requires_key(self):
        with pytest.raises(ValueError):
            Approval("T", "explicitize", 0)

    def test_delete_rejects_key(self):
        with pytest.raises(ValueError):
            Approval("T", "delete", 0, "1")

    def test_negative_occurrence(self):
        with pytest.raises(ValueError):
            Approval("T", "delete", -1)

    def test_duplicate_delete_rejected(self):
        with pytest.raises(ValueError):
            ApprovalTable(
                [Approval("T", "delete", 0), Approval("T", "delete", 0)]
            )

    def test_delete_and_explicitize_overlap_rejected(self):
        with pytest.raises(ValueError):
            ApprovalTable(
                [
                    Approval("T", "delete", 1),
                    Approval("T", "explicitize", 1, "1"),
                ]
            )


class TestParserSemantics:
    def test_implicit_numbering_and_last_wins(self):
        template = mwparserfromhell.parse("{{Item|A|2=B|C|D}}").filter_templates()[0]
        # C is the second keyless parameter, hence key 2; D the third, key 3.
        assert str(template.get("2").value) == "C"
        assert str(template.get("3").value) == "D"
        # The explicit 2=B is shadowed by the later keyless C under last-wins.
        hit = template.get("2")
        position = [p is hit for p in template.params].index(True)
        assert position == 2

    def test_explicit_numeric_key_does_not_consume_implicit_number(self):
        template = mwparserfromhell.parse("{{T|2=B|C}}").filter_templates()[0]
        # C is the first keyless parameter, so it is key 1, not 2.
        assert str(template.get("2").value) == "B"
        assert str(template.get("1").value) == "C"


class TestCanonicalItem:
    TEXT = "{{Item|A|2=B|C|D}}"

    def test_delete_alone_is_infeasible(self):
        engine = _engine(
            [Approval("Item", "delete", 0)],
            [RequiredField("Item", "2"), RequiredField("Item", "3")],
        )
        report = engine.refactor_page(self.TEXT)
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert result.final_wikitext is None
        assert result.affected_fields == ["2", "3"]
        # An infeasible template leaves the page untouched.
        assert report.page == self.TEXT

    def test_full_explicitize_fix(self):
        engine = _engine(
            [
                Approval("Item", "delete", 0),
                Approval("Item", "explicitize", 2, "2"),
                Approval("Item", "explicitize", 3, "3"),
            ],
            [RequiredField("Item", "2"), RequiredField("Item", "3")],
        )
        report = engine.refactor_page(self.TEXT)
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.final_wikitext == "{{Item|2=B|2=C|3=D}}"
        assert result.deleted_occurrences == (0,)
        assert result.explicitized == ((2, "2"), (3, "3"))
        assert result.required == [("2", "C", 2), ("3", "D", 3)]

    def test_partial_explicitize_is_infeasible(self):
        engine = _engine(
            [
                Approval("Item", "delete", 0),
                Approval("Item", "explicitize", 2, "2"),
            ],
            [RequiredField("Item", "2"), RequiredField("Item", "3")],
        )
        report = engine.refactor_page(self.TEXT)
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert "3" in result.affected_fields
        assert report.page == self.TEXT

    def test_no_renumber_means_no_explicit_keys_added(self):
        engine = _engine(
            [
                Approval("M", "delete", 2),
                Approval("M", "explicitize", 1, "1"),
            ],
            [RequiredField("M", "1"), RequiredField("M", "2")],
        )
        report = engine.refactor_page("{{M|x|y|z}}")
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.final_wikitext == "{{M|x|y}}"
        assert result.explicitized == ()
        assert result.required == [("1", "x", 0), ("2", "y", 1)]

    def test_unneeded_explicitize_approval_is_skipped(self):
        engine = _engine(
            [Approval("M", "explicitize", 2, "3")],
            [RequiredField("M", "1"), RequiredField("M", "2")],
        )
        report = engine.refactor_page("{{M|x|y|z}}")
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.explicitized == ()
        assert report.page == "{{M|x|y|z}}"


class TestIdentityNotValue:
    def test_same_valued_occurrences_tracked_by_identity(self):
        # Two parameters render to "Z"; a value-based index would pick the
        # first, but the real get("2") hit is the later keyless occurrence.
        engine = _engine(
            [
                Approval("T", "delete", 0),
                Approval("T", "explicitize", 2, "2"),
            ],
            [RequiredField("T", "2")],
        )
        report = engine.refactor_page("{{T|Z|2=W|Z}}")
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.final_wikitext == "{{T|2=W|2=Z}}"
        assert result.required == [("2", "Z", 2)]

    def test_shadowing_explicitize_is_rejected(self):
        # "{{U|2=B|D}}": get(2) is B (D is the first keyless param, key 1).
        # Explicitizing D to 2 would shadow B, so the empty subset wins.
        engine = _engine(
            [Approval("U", "explicitize", 1, "2")],
            [RequiredField("U", "2")],
        )
        report = engine.refactor_page("{{U|2=B|D}}")
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.explicitized == ()
        assert result.required == [("2", "B", 0)]


class TestScopeAndIsolation:
    def test_cross_template_occurrence_numbers_are_independent(self):
        engine = _engine(
            [
                Approval("Item", "delete", 0),
                Approval("Item", "explicitize", 1, "2"),
            ],
            [RequiredField("Item", "2")],
        )
        page = "{{Item|A|C|X}} and {{Item|A|C|Y}}"
        report = engine.refactor_page(page)
        assert len(report.templates) == 2
        for result in report.templates:
            assert result.status is FieldStatus.OK
            assert result.deleted_occurrences == (0,)
            assert result.required == [("2", "C", 1)]
        assert report.page == "{{Item|2=C|X}} and {{Item|2=C|Y}}"

    def test_nested_template_refactored_in_place(self):
        engine = _engine(
            [Approval("Inner", "delete", 2)],
            [RequiredField("Inner", "1"), RequiredField("Inner", "2")],
        )
        page = "{{Outer|keep={{Inner|a|b|c}}|tail}}"
        report = engine.refactor_page(page)
        assert len(report.templates) == 1
        inner = report.templates[0]
        assert inner.name == "Inner"
        assert inner.page_index == 1
        assert inner.status is FieldStatus.OK
        assert inner.final_wikitext == "{{Inner|a|b}}"
        assert report.page == "{{Outer|keep={{Inner|a|b}}|tail}}"

    def test_ungoverned_templates_are_untouched(self):
        engine = _engine(
            [Approval("Gov", "delete", 1)],
            [RequiredField("Gov", "1")],
        )
        page = "{{Other|p}}{{Gov|g|h}}"
        report = engine.refactor_page(page)
        assert len(report.templates) == 1
        assert report.page == "{{Other|p}}{{Gov|g}}"

    def test_surrounding_prose_and_whitespace_preserved(self):
        engine = _engine(
            [Approval("Item", "delete", 1)],
            [RequiredField("Item", "1")],
        )
        page = "Before {{Item|x|y}} after."
        report = engine.refactor_page(page)
        assert report.page == "Before {{Item|x}} after."

    def test_deleted_param_containing_nested_template(self):
        # Removing the param also removes the nested template inside its value,
        # which shifts the page-wide template count; per-template verification
        # must not rely on global template indices.
        engine = _engine(
            [Approval("T", "delete", 1)],
            [RequiredField("T", "1")],
        )
        report = engine.refactor_page("{{T|keep|{{Nested|n}}}}")
        result = _only(report)
        assert result.status is FieldStatus.OK
        assert result.final_wikitext == "{{T|keep}}"
        assert result.required == [("1", "keep", 0)]

    def test_outer_and_nested_use_independent_occurrences(self):
        engine = _engine(
            [
                Approval("Inner", "delete", 1),
                Approval("Outer", "delete", 1),
            ],
            [RequiredField("Inner", "1"), RequiredField("Outer", "1")],
        )
        report = engine.refactor_page("{{Outer|{{Inner|a|b}}|x}}")
        assert report.ok
        assert report.page == "{{Outer|{{Inner|a}}}}"
        outer, inner = report.templates
        assert outer.name == "Outer"
        assert outer.deleted_occurrences == (1,)
        assert outer.required[0][2] == 0
        assert inner.name == "Inner"
        assert inner.deleted_occurrences == (1,)
        assert inner.required == [("1", "a", 0)]


class TestInfeasible:
    def test_required_provider_itself_deleted(self):
        engine = _engine(
            [Approval("N", "delete", 1)],
            [RequiredField("N", "name"), RequiredField("N", "1")],
        )
        report = engine.refactor_page("{{N|a|name=foo|b}}")
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert result.affected_fields == ["name"]

    def test_missing_required_key(self):
        engine = _engine(
            [Approval("N", "delete", 0)],
            [RequiredField("N", "9")],
        )
        report = engine.refactor_page("{{N|a}}")
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert result.affected_fields == ["9"]

    def test_approval_out_of_range(self):
        engine = _engine([Approval("N", "delete", 5)])
        report = engine.refactor_page("{{N|a}}")
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert "occurrence 5" in result.reason

    def test_explicitize_on_already_keyed_param(self):
        engine = _engine([Approval("N", "explicitize", 0, "1")])
        report = engine.refactor_page("{{N|1=a|b}}")
        result = _only(report)
        assert result.status is FieldStatus.INFEASIBLE
        assert "explicit key" in result.reason


class TestVerification:
    def test_delivered_fields_are_reparsed(self):
        engine = _engine(
            [
                Approval("Item", "delete", 0),
                Approval("Item", "explicitize", 2, "2"),
                Approval("Item", "explicitize", 3, "3"),
            ],
            [RequiredField("Item", "2"), RequiredField("Item", "3")],
        )
        report = engine.refactor_page("{{Item|A|2=B|C|D}}")
        # Independently re-parse the delivered page and confirm the hits.
        template = mwparserfromhell.parse(report.page).filter_templates()[0]
        assert str(template.get("2").value) == "C"
        assert str(template.get("3").value) == "D"
        assert report.ok

    def test_report_marks_page_index_distinct_from_occurrence(self):
        page = "{{Other|p}}{{Gov|g|h}}"
        engine = _engine(
            [Approval("Gov", "delete", 1)],
            [RequiredField("Gov", "1")],
        )
        report = engine.refactor_page(page)
        result = _only(report)
        assert result.page_index == 1
        assert result.deleted_occurrences == (1,)
