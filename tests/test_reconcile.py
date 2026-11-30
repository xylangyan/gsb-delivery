"""Tests for the strict registration reconciliation step.

These tests encode the supplier-roster scenario described in the reconciliation
brief.  They import :mod:`fingerprints.reconcile` directly so that they run even
when the native dependencies of fingerprint generation (PyICU/normality) are
not available in the environment.
"""

import pytest

from fingerprints.reconcile import (
    BLOCKED,
    REVIEW,
    WRITE,
    ENTITY_BOUND_ELSEWHERE,
    NO_REGISTRATION_MATCH,
    REGISTRATION_ALREADY_USED,
    RegistryEntry,
    RosterRow,
    Template,
    TemplateReading,
    reconcile,
)

BRAND_READING = TemplateReading(
    key="limited_in_brand",
    label="Trailing Limited stays in the brand",
    tail_forms=(),
)
FORM_READING = TemplateReading(
    key="limited_as_form",
    label="Trailing Limited is a registered form equivalent to Ltd",
    tail_forms=(("limited",),),
)

OLD_TEMPLATE = Template("tpl-old", [BRAND_READING, FORM_READING])
NEW_TEMPLATE = Template("tpl-new", [BRAND_READING, FORM_READING])
TEMPLATES = [OLD_TEMPLATE, NEW_TEMPLATE]

# Caller-supplied alias table: only tokens confirmed as registered forms are
# ever looked up here.
ALIASES = {"limited": "ltd"}


def entry(reg_id, text):
    tokens = text.split()
    return RegistryEntry(reg_id, text, [len(tokens) - 1])


REGISTRY = [
    entry("R1", "Nova Nova Ltd"),
    entry("R2", "Nova Nova Limited Ltd"),
    entry("R3", "Harbor Harbor Ltd"),
    entry("R4", "Harbor Harbor Limited Ltd"),
    entry("R5", "Vale Vale Limited Ltd"),
    entry("R6", "Nova Ltd"),
]


def s17_rows():
    # The same supplier reference S17 is reported once under each template
    # revision.  Both occurrences keep the same legal-entity number.
    return [
        RosterRow("S17-old", "E_NOVA", "tpl-old", "Nova Nova Limited"),
        RosterRow("S17-new", "E_NOVA", "tpl-new", "Nova Nova Limited"),
    ]


def s29_row():
    return RosterRow("S29", "E_HARBOR_A", "tpl-new", "Harbor Harbor Limited")


def s44_row():
    return RosterRow(
        "S44",
        "E_HARBOR_B",
        "tpl-new",
        "Harbor Harbor Limited Ltd",
        form_token_indices=[3],
    )


def s61_row():
    return RosterRow("S61", "E_VALE", "tpl-old", "Vale Vale Limited")


def destinations_for(result, row_id):
    decision = result.decision_for(row_id)
    return [destination.reg_id for destination in decision.destinations]


def test_stage_one_ambiguous_rows_are_review_with_all_destinations():
    rows = s17_rows() + [s29_row()]
    result = reconcile(rows, REGISTRY, TEMPLATES, ALIASES)

    for row_id in ("S17-old", "S17-new"):
        decision = result.decision_for(row_id)
        assert decision.status == REVIEW
        assert decision.reg_id is None
        assert destinations_for(result, row_id) == ["R1", "R2"]

    s29 = result.decision_for("S29")
    assert s29.status == REVIEW
    assert destinations_for(result, "S29") == ["R3", "R4"]


def test_loose_recall_candidates_are_not_strict_destinations():
    # R6 ("Nova Ltd") would collide on a loose fingerprint because repeated
    # words are de-duplicated there, but the strict brand comparison keeps the
    # repeated "Nova" and must never offer R6 for S17.
    result = reconcile(s17_rows(), REGISTRY, TEMPLATES, ALIASES)
    for row_id in ("S17-old", "S17-new"):
        assert "R6" not in destinations_for(result, row_id)


def test_each_destination_carries_simultaneously_satisfiable_evidence():
    result = reconcile(s17_rows() + [s29_row()], REGISTRY, TEMPLATES, ALIASES)
    s29 = result.decision_for("S29")

    by_reg = {destination.reg_id: destination for destination in s29.destinations}
    r3_evidence = by_reg["R3"].solution.evidence_for("S29")
    assert r3_evidence.reading_key == "limited_as_form"
    assert r3_evidence.brand_text == "Harbor Harbor"
    assert r3_evidence.form_text == "Limited"
    assert r3_evidence.form_token_indices == (2,)
    assert not r3_evidence.brand_only

    r4_evidence = by_reg["R4"].solution.evidence_for("S29")
    assert r4_evidence.reading_key == "limited_in_brand"
    assert r4_evidence.brand_text == "Harbor Harbor Limited"
    assert r4_evidence.form_text is None
    assert r4_evidence.form_token_indices == ()
    assert r4_evidence.brand_only

    # Every solution names the readings chosen for every template involved.
    for destination in s29.destinations:
        assert set(destination.solution.combination) == {"tpl-old", "tpl-new"}


def test_explicit_annotation_pins_harbor_and_clears_nova():
    rows = s17_rows() + [s29_row(), s44_row()]
    result = reconcile(rows, REGISTRY, TEMPLATES, ALIASES)

    assert result.decision_for("S44").status == WRITE
    assert result.decision_for("S44").reg_id == "R4"
    assert result.decision_for("S29").status == WRITE
    assert result.decision_for("S29").reg_id == "R3"
    for row_id in ("S17-old", "S17-new"):
        decision = result.decision_for(row_id)
        assert decision.status == WRITE
        assert decision.reg_id == "R1"
        assert destinations_for(result, row_id) == ["R1"]

    s44_evidence = (
        result.decision_for("S44").destinations[0].solution.evidence_for("S44")
    )
    assert s44_evidence.annotated is True
    assert s44_evidence.brand_text == "Harbor Harbor Limited"
    assert s44_evidence.form_text == "Ltd"
    assert s44_evidence.form_token_indices == (3,)


def test_conflicting_row_blocks_the_whole_connected_component():
    rows = s17_rows() + [s29_row(), s44_row(), s61_row()]
    result = reconcile(rows, REGISTRY, TEMPLATES, ALIASES)

    for row in rows:
        decision = result.decision_for(row.row_id)
        assert decision.status == BLOCKED
        assert decision.reg_id is None

    all_violations = [
        violation for decision in result.blocked for violation in decision.violations
    ]
    kinds = {violation.kind for violation in all_violations}
    assert NO_REGISTRATION_MATCH in kinds
    assert ENTITY_BOUND_ELSEWHERE in kinds
    assert REGISTRATION_ALREADY_USED in kinds

    # S61 can only reach R5 when "Limited" stays in the brand, which the old
    # template cannot offer once its reading is forced by the other rows.
    s61_violations = [
        violation
        for violation in result.decision_for("S61").violations
        if violation.kind == NO_REGISTRATION_MATCH
    ]
    assert s61_violations
    assert "S61" in s61_violations[0].row_ids

    entity_clash = next(
        violation
        for violation in all_violations
        if violation.kind == ENTITY_BOUND_ELSEWHERE
    )
    assert set(entity_clash.row_ids) <= {"S17-old", "S17-new"}
    assert set(entity_clash.reg_ids) == {"R1", "R2"}

    reg_clash = next(
        violation
        for violation in all_violations
        if violation.kind == REGISTRATION_ALREADY_USED
    )
    assert set(reg_clash.row_ids) == {"S29", "S44"}
    assert reg_clash.reg_ids == ("R4",)


def test_removing_the_conflicting_row_restores_the_writes():
    rows = s17_rows() + [s29_row(), s44_row(), s61_row()]
    blocked = reconcile(rows, REGISTRY, TEMPLATES, ALIASES)
    assert blocked.decision_for("S61").status == BLOCKED

    resolved = reconcile(
        [row for row in rows if row.row_id != "S61"],
        REGISTRY,
        TEMPLATES,
        ALIASES,
    )
    assert resolved.decision_for("S44").reg_id == "R4"
    assert resolved.decision_for("S29").reg_id == "R3"
    for row_id in ("S17-old", "S17-new"):
        assert resolved.decision_for(row_id).reg_id == "R1"


def test_conclusion_is_independent_of_submission_order():
    rows = s17_rows() + [s29_row(), s44_row()]

    def snapshot(result):
        return {
            decision.row_id: (decision.status, decision.reg_id)
            for decision in result.decisions
        }

    first = reconcile(rows, REGISTRY, TEMPLATES, ALIASES)
    reversed_rows = reconcile(list(reversed(rows)), REGISTRY, TEMPLATES, ALIASES)
    shuffled_rows = reconcile(
        [rows[2], rows[0], rows[3], rows[1]], REGISTRY, TEMPLATES, ALIASES
    )
    assert snapshot(first) == snapshot(reversed_rows) == snapshot(shuffled_rows)

    blocked_rows = rows + [s61_row()]
    blocked_a = reconcile(blocked_rows, REGISTRY, TEMPLATES, ALIASES)
    blocked_b = reconcile(list(reversed(blocked_rows)), REGISTRY, TEMPLATES, ALIASES)
    assert snapshot(blocked_a) == snapshot(blocked_b)
    assert all(decision.status == BLOCKED for decision in blocked_a.decisions)


def test_unrelated_records_still_write_when_another_component_blocks():
    other_template = Template(
        "tpl-other",
        [TemplateReading("ltd_form", "Trailing Ltd is the form", (("ltd",),))],
    )
    registry = REGISTRY + [entry("R7", "Acme Acme Ltd")]
    standalone = RosterRow("S70", "E_ACME", "tpl-other", "Acme Acme Ltd")
    rows = s17_rows() + [s29_row(), s44_row(), s61_row(), standalone]

    result = reconcile(rows, registry, TEMPLATES + [other_template], ALIASES)
    decision = result.decision_for("S70")
    assert decision.status == WRITE
    assert decision.reg_id == "R7"
    assert result.decision_for("S61").status == BLOCKED


def test_brand_comparison_ignores_case_and_surplus_whitespace_only():
    template = Template("tpl-x", [TemplateReading("plain", "No tail form", ())])
    registry = [entry("R10", "Alpha Beta Ltd")]

    spaced = RosterRow("Q1", "E1", "tpl-x", "  alpha   beta  ")
    result = reconcile([spaced], registry, [template], ALIASES)
    assert result.decision_for("Q1").reg_id == "R10"

    reordered = RosterRow("Q2", "E2", "tpl-x", "Beta Alpha")
    result = reconcile([reordered], registry, [template], ALIASES)
    decision = result.decision_for("Q2")
    assert decision.status == BLOCKED
    assert not decision.destinations
    assert decision.violations[0].kind == NO_REGISTRATION_MATCH

    duplicated = RosterRow("Q3", "E3", "tpl-x", "Alpha Alpha Beta")
    result = reconcile([duplicated], registry, [template], ALIASES)
    assert not result.decision_for("Q3").destinations


def test_punctuation_and_wording_are_preserved_in_brand():
    template = Template("tpl-x", [TemplateReading("plain", "No tail form", ())])
    registry = [entry("R10", "Alpha Beta Ltd")]
    punctuated = RosterRow("Q4", "E4", "tpl-x", "Alpha, Beta")
    result = reconcile([punctuated], registry, [template], ALIASES)
    decision = result.decision_for("Q4")
    assert decision.status == BLOCKED
    assert not decision.destinations
    assert decision.violations[0].kind == NO_REGISTRATION_MATCH


def test_alias_table_only_touches_confirmed_form_tokens():
    # "Limited" sits inside the brand here, so it must be compared literally
    # rather than rewritten to "ltd".
    template = Template(
        "tpl-x",
        [
            TemplateReading("brand", "Keep limited", ()),
            TemplateReading("form", "Take limited", (("limited",),)),
        ],
    )
    registry = [
        entry("R20", "Foo Limited Ltd"),
        entry("R21", "Foo Ltd"),
    ]
    row = RosterRow("Q5", "E5", "tpl-x", "Foo Limited")
    result = reconcile([row], registry, [template], ALIASES)
    assert destinations_for(result, "Q5") == ["R20", "R21"]

    brand_solution = next(
        destination.solution
        for destination in result.decision_for("Q5").destinations
        if destination.reg_id == "R20"
    )
    evidence = brand_solution.evidence_for("Q5")
    assert evidence.reading_key == "brand"
    assert evidence.brand_text == "Foo Limited"
    assert evidence.form_text is None

    form_solution = next(
        destination.solution
        for destination in result.decision_for("Q5").destinations
        if destination.reg_id == "R21"
    )
    evidence = form_solution.evidence_for("Q5")
    assert evidence.reading_key == "form"
    assert evidence.brand_text == "Foo"
    assert evidence.form_text == "Limited"


def test_one_template_reading_is_used_for_all_of_its_rows():
    # Two rows of one template and one legal entity.  Under the brand reading
    # the trailing Limited stays in the brand (R20); under the form reading it
    # becomes the registered form (R21).  Both readings apply uniformly to the
    # whole template and stay simultaneously feasible, so the rows remain in
    # review and every piece of evidence names exactly one reading.
    template = Template(
        "tpl-x",
        [
            TemplateReading("brand", "Keep limited", ()),
            TemplateReading("form", "Take limited", (("limited",),)),
        ],
    )
    registry = [
        entry("R20", "Foo Limited Ltd"),
        entry("R21", "Foo Ltd"),
    ]
    rows = [
        RosterRow("Q6", "E6", "tpl-x", "Foo Limited"),
        RosterRow("Q7", "E6", "tpl-x", "Foo Limited"),
    ]
    result = reconcile(rows, registry, [template], ALIASES)
    for row_id in ("Q6", "Q7"):
        decision = result.decision_for(row_id)
        assert decision.status == REVIEW
        assert [d.reg_id for d in decision.destinations] == ["R20", "R21"]
        for destination in decision.destinations:
            readings = {
                evidence.reading_key for evidence in destination.solution.assignments
            }
            assert readings == {destination.solution.combination["tpl-x"]}
            assert len(readings) == 1


def test_two_entity_numbers_never_share_one_registration():
    template = Template("tpl-x", [TemplateReading("plain", "No tail form", ())])
    registry = [entry("R30", "Gamma Ltd")]
    rows = [
        RosterRow("Q8", "E8", "tpl-x", "Gamma"),
        RosterRow("Q9", "E9", "tpl-x", "Gamma"),
    ]
    result = reconcile(rows, registry, [template], ALIASES)
    for row_id in ("Q8", "Q9"):
        assert result.decision_for(row_id).status == BLOCKED
    clash = next(
        violation
        for decision in result.decisions
        for violation in decision.violations
        if violation.kind == REGISTRATION_ALREADY_USED
    )
    assert set(clash.row_ids) == {"Q8", "Q9"}
    assert clash.reg_ids == ("R30",)


def test_same_entity_number_may_occupy_one_registration_more_than_once():
    template = Template("tpl-x", [TemplateReading("plain", "No tail form", ())])
    registry = [entry("R30", "Gamma Ltd")]
    rows = [
        RosterRow("Q8", "E8", "tpl-x", "Gamma"),
        RosterRow("Q9", "E8", "tpl-x", "Gamma"),
    ]
    result = reconcile(rows, registry, [template], ALIASES)
    for row_id in ("Q8", "Q9"):
        decision = result.decision_for(row_id)
        assert decision.status == WRITE
        assert decision.reg_id == "R30"


def test_unknown_template_and_bad_indices_are_rejected():
    registry = [entry("R1", "Nova Nova Ltd")]
    bad_template_row = RosterRow("Q0", "E0", "tpl-missing", "Nova Nova")
    with pytest.raises(ValueError):
        reconcile([bad_template_row], registry, TEMPLATES, ALIASES)

    bad_index_row = RosterRow(
        "Q0", "E0", "tpl-old", "Nova Nova", form_token_indices=[9]
    )
    with pytest.raises(ValueError):
        reconcile([bad_index_row], registry, TEMPLATES, ALIASES)


def test_registry_entry_without_a_form_matches_on_brand_only():
    # A registry name with no marked form is compared on brand alone, so a
    # roster row whose reading keeps everything in the brand still reaches it.
    template = Template("tpl-x", [TemplateReading("plain", "No tail form", ())])
    registry = [RegistryEntry("R40", "Solo Brand", [])]

    row = RosterRow("Q10", "E10", "tpl-x", "SOLO   brand")
    result = reconcile([row], registry, [template], ALIASES)
    decision = result.decision_for("Q10")
    assert decision.status == WRITE
    assert decision.reg_id == "R40"
    evidence = decision.destinations[0].solution.evidence_for("Q10")
    assert evidence.brand_only is True
    assert evidence.form_text is None


def test_longest_tail_form_wins_when_a_reading_lists_several():
    reading = TemplateReading(
        "company_ltd",
        "Company Limited tail",
        (("limited",), ("company", "limited")),
    )
    template = Template("tpl-x", [reading])
    # The registry marks the whole "Company Ltd" tail as the form, so the row
    # only matches when the longest template tail ("Company Limited") is taken.
    registry = [RegistryEntry("R50", "Acme Company Ltd", [1, 2])]

    row = RosterRow("Q11", "E11", "tpl-x", "Acme Company Limited")
    result = reconcile([row], registry, [template], ALIASES)
    decision = result.decision_for("Q11")
    assert decision.status == WRITE
    assert decision.reg_id == "R50"
    evidence = decision.destinations[0].solution.evidence_for("Q11")
    assert evidence.brand_text == "Acme"
    assert evidence.form_text == "Company Limited"
    assert evidence.form_token_indices == (1, 2)


def test_evidence_spans_keep_exact_original_substring():
    reading = TemplateReading("limited", "Limited as form", (("limited",),))
    template = Template("tpl-x", [reading])
    registry = [entry("R60", "Beta Gamma Ltd")]
    row = RosterRow("Q12", "E12", "tpl-x", "  Beta   Gamma   Limited  ")

    result = reconcile([row], registry, [template], ALIASES)
    evidence = result.decision_for("Q12").destinations[0].solution.evidence_for("Q12")
    # The span text quotes the original characters (including inner spacing),
    # while comparison itself only folds case and whitespace.
    assert evidence.brand_text == "Beta   Gamma"
    assert evidence.form_text == "Limited"
    assert evidence.brand_token_indices == (0, 1)
    assert evidence.form_token_indices == (2,)
