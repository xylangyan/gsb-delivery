# -*- coding: utf-8 -*-
from unittest import TestCase

from normality import squash_spaces

import fingerprints
from fingerprints import fingerprint as fp
from fingerprints import fingerprint_trace
from fingerprints.corrections import (
    NameEdit,
    apply_name_edit,
    preview_correction,
    preview_roster_corrections,
    trace_roster,
)

NAME = "Fóo (Depot) Foo International Limited"
NAME_BYTES = NAME.encode("utf-8")


def ranges_of(trace, word):
    for entry in trace.words:
        if entry.word == word:
            return [(span.start, span.end) for span in entry.sources]
    return []


def all_word_ranges(trace):
    ranges = []
    for entry in trace.words:
        for span in entry.sources:
            ranges.append((span.start, span.end))
    return ranges


def assert_valid_ranges(test_case, trace, raw):
    for entry in trace.words:
        # The occurrences listed for one result word never overlap.
        test_case.assertEqual(
            len(entry.sources), len(set(entry.sources))
        )
        seen = []
        for span in entry.sources:
            test_case.assertLessEqual(0, span.start)
            test_case.assertLess(span.start, span.end)
            test_case.assertLessEqual(span.end, len(raw))
            test_case.assertEqual(
                raw[span.start : span.end].decode("utf-8"), span.text
            )
            for other_start, other_end in seen:
                test_case.assertFalse(
                    span.start < other_end and other_start < span.end,
                    "overlapping source ranges",
                )
            seen.append((span.start, span.end))
    for span in trace.deletions:
        test_case.assertEqual(raw[span.start : span.end].decode("utf-8"), span.text)


class TracingReceiptTest(TestCase):
    def test_fingerprint_value_matches_existing_api(self):
        for keep_order in (False, True):
            for keep_brackets in (False, True):
                trace = fingerprint_trace(
                    NAME, keep_order=keep_order, keep_brackets=keep_brackets
                )
                self.assertEqual(
                    trace.fingerprint,
                    fp(NAME, keep_order=keep_order, keep_brackets=keep_brackets),
                )

    def test_sorted_dedup_keeps_every_occurrence(self):
        trace = fingerprint_trace(NAME)
        self.assertEqual(trace.fingerprint, "foo intl ltd")
        self.assertEqual(
            [entry.word for entry in trace.words], ["foo", "intl", "ltd"]
        )
        self.assertEqual(ranges_of(trace, "foo"), [(0, 4), (13, 16)])
        self.assertEqual(ranges_of(trace, "intl"), [(17, 30)])
        self.assertEqual(ranges_of(trace, "ltd"), [(31, 38)])
        assert_valid_ranges(self, trace, NAME_BYTES)

    def test_keep_order_keeps_duplicate_words_separate(self):
        trace = fingerprint_trace(NAME, keep_order=True)
        self.assertEqual(trace.fingerprint, "foo foo intl ltd")
        self.assertEqual(
            [entry.word for entry in trace.words], ["foo", "foo", "intl", "ltd"]
        )
        self.assertEqual(ranges_of(trace, "foo"), [(0, 4)])
        foo_entries = [entry for entry in trace.words if entry.word == "foo"]
        self.assertEqual(len(foo_entries), 2)
        self.assertEqual(
            [span.text for entry in foo_entries for span in entry.sources],
            ["Fóo", "Foo"],
        )
        self.assertNotEqual(foo_entries[0].sources, foo_entries[1].sources)

    def test_bracket_deletion_range_without_keep_brackets(self):
        trace = fingerprint_trace(NAME)
        bracket_spans = [
            span for span in trace.deletions if span.reason == "brackets"
        ]
        self.assertEqual(len(bracket_spans), 1)
        self.assertEqual(
            (bracket_spans[0].start, bracket_spans[0].end), (5, 12)
        )
        self.assertEqual(bracket_spans[0].text, "(Depot)")
        self.assertEqual(ranges_of(trace, "depot"), [])

    def test_keep_brackets_adds_depot_with_own_range(self):
        trace = fingerprint_trace(NAME, keep_brackets=True)
        self.assertEqual(trace.fingerprint, "depot foo intl ltd")
        self.assertEqual(ranges_of(trace, "depot"), [(6, 11)])
        self.assertEqual(ranges_of(trace, "foo"), [(0, 4), (13, 16)])
        self.assertEqual(
            [span.reason for span in trace.deletions if span.start in (5, 11)],
            ["cleaning", "cleaning"],
        )
        assert_valid_ranges(self, trace, NAME_BYTES)

    def test_keep_order_and_brackets(self):
        trace = fingerprint_trace(NAME, keep_order=True, keep_brackets=True)
        self.assertEqual(trace.fingerprint, "foo depot foo intl ltd")
        self.assertEqual(
            [entry.word for entry in trace.words],
            ["foo", "depot", "foo", "intl", "ltd"],
        )
        self.assertEqual(ranges_of(trace, "depot"), [(6, 11)])

    def test_traces_are_isolated_between_names(self):
        first = fingerprint_trace(NAME)
        second = fingerprint_trace("Foo Limited")
        self.assertEqual(second.fingerprint, "foo ltd")
        first_foo = ranges_of(first, "foo")
        second_foo = ranges_of(second, "foo")
        self.assertEqual(first_foo, [(0, 4), (13, 16)])
        self.assertEqual(second_foo, [(0, 3)])
        for entry in second.words:
            for span in entry.sources:
                self.assertLessEqual(span.end, len("Foo Limited".encode("utf-8")))
        self.assertEqual(ranges_of(second, "intl"), [])
        assert_valid_ranges(self, second, "Foo Limited".encode("utf-8"))

    def test_short_input_without_words(self):
        for value in ("...", "!!!", "()"):
            trace = fingerprint_trace(value)
            self.assertIsNotNone(trace)
            self.assertIsNone(trace.fingerprint)
            self.assertEqual(trace.words, ())
            self.assertTrue(len(trace.notes))
            self.assertTrue(any("fingerprint words" in note for note in trace.notes))
            self.assertEqual(fp(value), None)

    def test_none_and_empty(self):
        self.assertIsNone(fingerprint_trace(None))
        self.assertIsNone(fingerprint_trace("   "))
        self.assertIsNone(fp(None))

    def test_old_api_unchanged(self):
        self.assertEqual(fp("Mr. Boaty McBoatface"), "boaty mcboatface")
        self.assertEqual(fp("Foo Limited"), "foo ltd")
        self.assertEqual(fp("Foo International Limited"), "foo intl ltd")
        self.assertEqual(fp("Foo (Bar) CORPORATION"), "corp foo")

    def test_prefix_and_multi_word_company_forms(self):
        person = fingerprint_trace("Mr. Boaty McBoatface")
        self.assertEqual(
            [span.reason for span in person.deletions], ["prefix"]
        )
        self.assertEqual(
            (person.deletions[0].start, person.deletions[0].end), (0, 4)
        )
        self.assertEqual(ranges_of(person, "boaty"), [(4, 9)])

        company = fingerprint_trace("Acme Limited Liability Company")
        self.assertEqual(company.fingerprint, "acme llc")
        llc_entry = next(entry for entry in company.words if entry.word == "llc")
        self.assertEqual(
            [(span.start, span.end) for span in llc_entry.sources], [(5, 30)]
        )
        self.assertEqual(llc_entry.sources[0].text, "Limited Liability Company")

    def test_multi_word_canonical_form_shares_one_occurrence(self):
        trace = fingerprint_trace("Foo Cia Ltda")
        self.assertEqual(trace.fingerprint, "co foo ltd")
        co_entry = next(entry for entry in trace.words if entry.word == "co")
        ltd_entry = next(entry for entry in trace.words if entry.word == "ltd")
        self.assertEqual(
            [span.text for span in co_entry.sources], ["Cia Ltda"]
        )
        self.assertEqual(
            [span.text for span in ltd_entry.sources], ["Cia Ltda"]
        )

    def test_transliterated_latin_ranges_are_byte_accurate(self):
        trace = fingerprint_trace("Fóo Bar")
        self.assertEqual(trace.fingerprint, "bar foo")
        self.assertEqual(ranges_of(trace, "foo"), [(0, 4)])
        foo_entry = next(entry for entry in trace.words if entry.word == "foo")
        self.assertEqual(
            foo_entry.sources[0].text.encode("utf-8"), "Fóo".encode("utf-8")
        )

    def test_per_character_transliteration_matches_whole_pipeline(self):
        from fingerprints.cleanup import clean_name_ascii
        from fingerprints.tracing import _ascii_fragment

        examples = [
            NAME,
            "Fóo Bar",
            "Æther Öko Straße",
            "Johnson's Coffee-Shop",
            "Acme Limited Liability Company",
        ]
        for example in examples:
            whole = clean_name_ascii(example.lower())
            rebuilt = squash_spaces(
                "".join(_ascii_fragment(char) for char in example.lower())
            )
            self.assertEqual(
                rebuilt,
                whole,
                "per-character transliteration diverged for %r" % example,
            )

    def test_invariants_across_examples(self):
        examples = [
            "Mr. Sherlock Holmes",
            "Open S.A.R.L.",
            "Johnson's Coffee Shop",
            "New York, New York",
            "S.R.L. \"Magic-Arrow\" ICS",
            "Acme Limited Liability Company",
            "Foo Cia Ltda",
            "Foo (Bar) CORPORATION",
            "РАДИК ІВАН ЛЬВОВИЧ",
            "FUAD ALIYEV ƏHMƏD OĞLU",
        ]
        for example in examples:
            raw = example.encode("utf-8")
            for keep_order in (False, True):
                for keep_brackets in (False, True):
                    trace = fingerprint_trace(
                        example,
                        keep_order=keep_order,
                        keep_brackets=keep_brackets,
                    )
                    self.assertEqual(
                        trace.fingerprint,
                        fp(
                            example,
                            keep_order=keep_order,
                            keep_brackets=keep_brackets,
                        ),
                    )
                    result_words = (
                        trace.fingerprint.split(" ")
                        if trace.fingerprint is not None
                        else []
                    )
                    self.assertEqual(
                        [entry.word for entry in trace.words], result_words
                    )
                    assert_valid_ranges(self, trace, raw)

    def test_to_dict_is_plain_data(self):
        trace = fingerprint_trace(NAME)
        data = trace.to_dict()
        self.assertEqual(data["name"], NAME)
        self.assertEqual(data["fingerprint"], "foo intl ltd")
        self.assertEqual(data["words"][0]["sources"][0], {
            "start": 0,
            "end": 4,
            "text": "Fóo",
        })
        import json

        json.dumps(data, ensure_ascii=False)


class CorrectionPreviewTest(TestCase):
    def test_apply_byte_range_edit(self):
        edited = apply_name_edit("Foo Foo Limited", NameEdit(0, 4, ""))
        self.assertEqual(edited, "Foo Limited")
        with self.assertRaises(ValueError):
            apply_name_edit("Fóo", NameEdit(0, 2, ""))
        with self.assertRaises(ValueError):
            apply_name_edit("Foo", NameEdit(0, 99, ""))
        with self.assertRaises(ValueError):
            apply_name_edit("Foo", NameEdit(0, 3, "Foo"))

    def test_remove_repeated_text_shifts_neighbouring_words(self):
        name = "Foo Foo Limited"
        preview = preview_correction(name, 0, 4, "")
        self.assertEqual(preview.old.fingerprint, "foo ltd")
        self.assertEqual(preview.new.fingerprint, "foo ltd")
        self.assertEqual(preview.text_removed.text, "Foo ")
        changes = {change.word: change for change in preview.word_changes}
        self.assertEqual(
            [(s.start, s.end) for s in changes["foo"].old_sources],
            [(0, 3), (4, 7)],
        )
        self.assertEqual(
            [(s.start, s.end) for s in changes["foo"].new_sources], [(0, 3)]
        )
        # The untouched suffix is re-checked because its byte position moved.
        self.assertIn("ltd", changes)
        self.assertEqual(
            [(s.start, s.end) for s in changes["ltd"].old_sources], [(8, 15)]
        )
        self.assertEqual(
            [(s.start, s.end) for s in changes["ltd"].new_sources], [(4, 11)]
        )

    def test_partial_edit_of_folded_multi_word_suffix(self):
        name = "Acme Limited Liability Company"
        # Replace the "Limited " part of the suffix folded into "llc".
        start = name.index("Limited ")
        end = start + len("Limited ")
        preview = preview_correction(name, start, end, "")
        self.assertEqual(preview.old.fingerprint, "acme llc")
        self.assertEqual(preview.new.fingerprint, "acme co liability")
        changes = {change.word: change for change in preview.word_changes}
        self.assertNotIn("acme", changes)
        self.assertIn("llc", changes)
        self.assertEqual(changes["llc"].new_sources, ())
        self.assertEqual(
            [span.text for span in changes["llc"].old_sources],
            ["Limited Liability Company"],
        )
        # "Company" used to feed llc; after the edit it is its own "co" word.
        self.assertEqual(
            [span.text for span in changes["co"].new_sources], ["Company"]
        )
        self.assertIn("liability", changes)

    def test_old_receipt_is_retained_across_bracket_switch(self):
        name = "Foo (Depot) Limited"
        without_brackets = preview_correction(
            name, name.index("Limited"), len(name.encode("utf-8")), "Corporation"
        )
        with_brackets = preview_correction(
            name,
            name.index("Limited"),
            len(name.encode("utf-8")),
            "Corporation",
            keep_brackets=True,
        )
        self.assertEqual(without_brackets.old.fingerprint, "foo ltd")
        self.assertEqual(without_brackets.new.fingerprint, "corp foo")
        self.assertEqual(with_brackets.old.fingerprint, "depot foo ltd")
        self.assertEqual(with_brackets.new.fingerprint, "corp depot foo")
        # The earlier receipt is not mutated by the later switch setting.
        self.assertEqual(without_brackets.old.fingerprint, "foo ltd")
        old_bracket_deletions = [
            span
            for span in without_brackets.old.deletions
            if span.reason == "brackets"
        ]
        self.assertEqual(
            [(span.start, span.end) for span in old_bracket_deletions], [(4, 11)]
        )
        self.assertEqual(
            [span.reason for span in with_brackets.old.deletions],
            ["cleaning", "cleaning"],
        )

    def test_keep_order_correction_merges_duplicate_occurrences(self):
        name = "Foo Foo Limited"
        preview = preview_correction(name, 0, 4, "", keep_order=True)
        changes = {change.word: change for change in preview.word_changes}
        self.assertEqual(
            [(span.start, span.end) for span in changes["foo"].old_sources],
            [(0, 3), (4, 7)],
        )
        self.assertEqual(
            [(span.start, span.end) for span in changes["foo"].new_sources],
            [(0, 3)],
        )
        self.assertEqual(preview.old.fingerprint, "foo foo ltd")
        self.assertEqual(preview.new.fingerprint, "foo ltd")

    def test_roster_only_rechecks_edited_names(self):
        roster = [
            "Foo Limited",
            "Bar GmbH",
            "Acme Limited Liability Company",
        ]
        edits = {
            "Foo Limited": NameEdit(4, 11, "Corporation"),
        }
        previews = preview_roster_corrections(roster, edits)
        self.assertEqual(set(previews), {"Foo Limited"})
        self.assertEqual(previews["Foo Limited"].new.fingerprint, "corp foo")
        traces = trace_roster(roster)
        self.assertEqual(set(traces), set(roster))
        with self.assertRaises(ValueError):
            preview_roster_corrections(roster, {"Missing Name": NameEdit(0, 1)})

    def test_public_api_exports(self):
        for name in (
            "fingerprint_trace",
            "NameTrace",
            "WordTrace",
            "SourceSpan",
            "DeletionSpan",
            "NameEdit",
            "WordChange",
            "CorrectionPreview",
            "apply_name_edit",
            "preview_correction",
            "trace_roster",
            "preview_roster_corrections",
        ):
            self.assertTrue(hasattr(fingerprints, name))
