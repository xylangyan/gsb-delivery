import unittest
from pathlib import Path

from diff_book import (
    BUCKET_BASIS,
    BUCKET_DECISION,
    BUCKET_UNCHANGED,
    FORM_PATH,
    FORM_STR,
    NO_MATCH_KIND,
    RULE_KIND,
    QueryTemplate,
    build_argument,
    build_diff_book,
    iter_template_requests,
    render_report,
    validate_relative_name,
)
from gitignore_parser import parse_gitignore_str

ROOT = "/proj"


def entry_by(book, name, form):
    for entries in book.entries.values():
        for entry in entries:
            if entry.name == name and entry.form == form:
                return entry
    raise KeyError((name, form))


class SmallSampleTest(unittest.TestCase):
    def setUp(self):
        self.old_text = "*.tmp\na.tmp\n"
        self.new_text = "*.tmp\na.tmp\n!unrelated.txt\n"
        self.book = build_diff_book(
            self.old_text,
            self.new_text,
            ROOT,
            [
                QueryTemplate("a.tmp", forms=(FORM_STR, FORM_PATH)),
                QueryTemplate("b.tmp", forms=(FORM_STR, FORM_PATH)),
            ],
        )

    def test_native_booleans_match_frozen_parser(self):
        old_matcher = parse_gitignore_str(self.old_text, base_dir=ROOT)
        new_matcher = parse_gitignore_str(self.new_text, base_dir=ROOT)
        for name in ("a.tmp", "b.tmp"):
            for form in (FORM_STR, FORM_PATH):
                argument = build_argument(ROOT, name, form)
                entry = entry_by(self.book, name, form)
                self.assertEqual(
                    entry.old.ignored, bool(old_matcher(argument))
                )
                self.assertEqual(
                    entry.new.ignored, bool(new_matcher(argument))
                )

    def test_a_tmp_still_ignored_but_basis_moves_to_second_line(self):
        entry = entry_by(self.book, "a.tmp", FORM_STR)
        self.assertTrue(entry.old.ignored)
        self.assertTrue(entry.new.ignored)
        self.assertEqual(entry.bucket, BUCKET_BASIS)
        self.assertEqual(entry.old.line, 1)
        self.assertEqual(entry.old.pattern, "*.tmp")
        self.assertEqual(entry.new.line, 2)
        self.assertEqual(entry.new.pattern, "a.tmp")
        self.assertNotEqual(entry.old.reg_id, entry.new.reg_id)

    def test_b_tmp_keeps_first_line_basis(self):
        entry = entry_by(self.book, "b.tmp", FORM_STR)
        self.assertTrue(entry.old.ignored)
        self.assertTrue(entry.new.ignored)
        self.assertEqual(entry.bucket, BUCKET_UNCHANGED)
        self.assertEqual(entry.old.line, 1)
        self.assertEqual(entry.new.line, 1)
        self.assertEqual(entry.old.reg_id, entry.new.reg_id)
        self.assertEqual(entry.old.pattern, "*.tmp")

    def test_new_negation_is_registered_as_added_rule(self):
        added = self.book.added_reg_ids
        self.assertEqual(len(added), 1)
        record = self.book.registry[added[0]]
        self.assertEqual(record.pattern, "!unrelated.txt")
        self.assertTrue(record.negation)
        self.assertIsNone(record.old_line)
        self.assertEqual(record.new_line, 3)
        self.assertEqual(self.book.removed_reg_ids, [])

    def test_str_and_path_forms_are_separate_requests(self):
        names = {
            (entry.name, entry.form)
            for entries in self.book.entries.values()
            for entry in entries
        }
        self.assertEqual(
            names,
            {
                ("a.tmp", FORM_STR),
                ("a.tmp", FORM_PATH),
                ("b.tmp", FORM_STR),
                ("b.tmp", FORM_PATH),
            },
        )


class DirectoryNegationFormsTest(unittest.TestCase):
    def setUp(self):
        text = "bin/\n!bin/\n"
        self.book = build_diff_book(
            text,
            text,
            ROOT,
            [QueryTemplate("bin/", forms=(FORM_STR, FORM_PATH))],
        )

    def test_trailing_slash_string_gets_explicit_allow(self):
        entry = entry_by(self.book, "bin/", FORM_STR)
        self.assertFalse(entry.old.ignored)
        self.assertFalse(entry.new.ignored)
        self.assertEqual(entry.old.kind, RULE_KIND)
        self.assertTrue(entry.old.negation)
        self.assertEqual(entry.old.pattern, "!bin/")
        self.assertEqual(entry.old.line, 2)
        self.assertEqual(entry.bucket, BUCKET_UNCHANGED)

    def test_path_argument_is_still_ignored(self):
        entry = entry_by(self.book, "bin/", FORM_PATH)
        self.assertTrue(entry.old.ignored)
        self.assertTrue(entry.new.ignored)
        self.assertEqual(entry.old.pattern, "bin/")
        self.assertFalse(entry.old.negation)
        self.assertEqual(entry.old.line, 1)
        self.assertEqual(entry.bucket, BUCKET_UNCHANGED)

    def test_two_forms_are_recorded_separately_with_mixed_decisions(self):
        string_entry = entry_by(self.book, "bin/", FORM_STR)
        path_entry = entry_by(self.book, "bin/", FORM_PATH)
        self.assertNotEqual(
            string_entry.old.ignored, path_entry.old.ignored
        )


class AllowWithdrawnTest(unittest.TestCase):
    def test_only_basis_changes_when_default_allow_replaces_negation(self):
        book = build_diff_book(
            "*.log\n!keep.tmp\n",
            "*.log\n",
            ROOT,
            [QueryTemplate("keep.tmp", forms=(FORM_STR,))],
        )
        entry = entry_by(book, "keep.tmp", FORM_STR)
        self.assertFalse(entry.old.ignored)
        self.assertFalse(entry.new.ignored)
        self.assertEqual(entry.bucket, BUCKET_BASIS)
        self.assertEqual(entry.old.kind, RULE_KIND)
        self.assertTrue(entry.old.negation)
        self.assertEqual(entry.old.pattern, "!keep.tmp")
        self.assertEqual(entry.new.kind, NO_MATCH_KIND)
        self.assertIsNone(entry.new.reg_id)
        self.assertIsNone(entry.new.pattern)
        self.assertEqual(book.removed_reg_ids, [entry.old.reg_id])

    def test_no_match_is_distinct_from_negation_allow(self):
        book = build_diff_book(
            "keep\n!keep\n",
            "other\n",
            ROOT,
            [QueryTemplate("keep", forms=(FORM_STR,))],
        )
        entry = entry_by(book, "keep", FORM_STR)
        self.assertEqual(entry.old.kind, RULE_KIND)
        self.assertTrue(entry.old.negation)
        self.assertFalse(entry.old.ignored)
        self.assertEqual(entry.new.kind, NO_MATCH_KIND)
        self.assertFalse(entry.new.ignored)
        self.assertEqual(entry.bucket, BUCKET_BASIS)


class DecisionChangeTest(unittest.TestCase):
    def test_decision_bucket_when_boolean_flips(self):
        book = build_diff_book(
            "x\n",
            "x\n!x\n",
            ROOT,
            [QueryTemplate("x", forms=(FORM_STR, FORM_PATH))],
        )
        for form in (FORM_STR, FORM_PATH):
            entry = entry_by(book, "x", form)
            self.assertTrue(entry.old.ignored)
            self.assertFalse(entry.new.ignored)
            self.assertEqual(entry.bucket, BUCKET_DECISION)


class RegistryTest(unittest.TestCase):
    def test_line_shift_keeps_registration_id(self):
        book = build_diff_book(
            "# header\n*.tmp\n",
            "# header\n# another comment\n*.tmp\n",
            ROOT,
            [QueryTemplate("a.tmp", forms=(FORM_STR,))],
        )
        entry = entry_by(book, "a.tmp", FORM_STR)
        self.assertEqual(entry.old.reg_id, entry.new.reg_id)
        self.assertEqual(entry.old.line, 2)
        self.assertEqual(entry.new.line, 3)
        self.assertEqual(entry.bucket, BUCKET_UNCHANGED)
        record = book.registry[entry.old.reg_id]
        self.assertEqual(record.pattern, "*.tmp")
        self.assertEqual(record.old_line, 2)
        self.assertEqual(record.new_line, 3)

    def test_duplicate_patterns_are_distinct_occurrences(self):
        book = build_diff_book(
            "x\nx\n",
            "x\nx\n!x\n",
            ROOT,
            [QueryTemplate("x", forms=(FORM_STR,))],
        )
        entry = entry_by(book, "x", FORM_STR)
        self.assertEqual(entry.old.pattern, "x")
        self.assertEqual(entry.new.pattern, "!x")
        ids = [
            record.reg_id
            for record in book.registry.values()
            if record.pattern == "x"
        ]
        self.assertEqual(len(ids), 2)


class TemplateExpansionTest(unittest.TestCase):
    def test_lazy_streaming_with_charset_and_padded_range(self):
        template = QueryTemplate(
            "seg{n}/sub/{c}.log",
            forms=(FORM_STR,),
            charset="ab",
            number_range=(7, 10),
        )
        requests = list(iter_template_requests([template]))
        self.assertEqual(len(requests), 8)
        names = [name for name, _ in requests]
        self.assertIn("seg07/sub/a.log", names)
        self.assertIn("seg10/sub/b.log", names)
        self.assertEqual(len(names), len(set(names)))

    def test_default_width_derived_from_upper_bound(self):
        template = QueryTemplate(
            "f{n}", number_range=(0, 12)
        )
        names = list(template.iter_names())
        self.assertEqual(names[0], "f00")
        self.assertEqual(names[-1], "f12")
        self.assertEqual(len(names), 13)

    def test_explicit_width(self):
        template = QueryTemplate(
            "f{n}", number_range=(1, 2), width=4
        )
        self.assertEqual(list(template.iter_names()), ["f0001", "f0002"])

    def test_invalid_templates_are_rejected(self):
        with self.assertRaises(ValueError):
            QueryTemplate("a{z}")
        with self.assertRaises(ValueError):
            QueryTemplate("{n}/{n}")
        with self.assertRaises(ValueError):
            QueryTemplate("f", forms=())
        with self.assertRaises(ValueError):
            QueryTemplate("f", number_range=(5, 1))
        with self.assertRaises(ValueError):
            QueryTemplate("{c}", charset="aa")

    def test_requests_are_generators_not_eager_lists(self):
        import types

        template = QueryTemplate(
            "f{n}", number_range=(0, 10 ** 6)
        )
        self.assertIsInstance(template.iter_names(), types.GeneratorType)
        self.assertIsInstance(
            iter_template_requests([template]), types.GeneratorType
        )


class SafetyTest(unittest.TestCase):
    def test_relative_name_validation(self):
        for bad in ("", "/etc/passwd", "../secret", "a/../../b", "a/../.."):
            with self.assertRaises(ValueError):
                validate_relative_name(bad)
        validate_relative_name("a/b/c")
        validate_relative_name("bin/")

    def test_absolute_names_rejected_for_both_forms(self):
        with self.assertRaises(ValueError):
            build_argument(ROOT, "/tmp/x", FORM_STR)
        with self.assertRaises(ValueError):
            build_argument(ROOT, "../x", FORM_PATH)

    def test_book_builds_without_touching_the_filesystem(self):
        nonexistent_root = "/no/such/root/anywhere-gsb"
        book = build_diff_book(
            "*.tmp\n!keep.tmp\n",
            "*.tmp\n",
            nonexistent_root,
            [QueryTemplate("keep.tmp", forms=(FORM_STR, FORM_PATH))],
        )
        entry = entry_by(book, "keep.tmp", FORM_PATH)
        self.assertEqual(entry.root, nonexistent_root)
        self.assertIsInstance(
            build_argument(nonexistent_root, "keep.tmp", FORM_PATH), Path
        )

    def test_argument_forms_preserve_trailing_slash_semantics(self):
        string_arg = build_argument(ROOT, "bin/", FORM_STR)
        path_arg = build_argument(ROOT, "bin/", FORM_PATH)
        self.assertTrue(string_arg.endswith("/bin/"))
        self.assertIsInstance(path_arg, Path)
        self.assertFalse(str(path_arg).endswith("/"))


class StreamingBookTest(unittest.TestCase):
    def test_counts_exact_while_retention_is_capped(self):
        template = QueryTemplate(
            "d{n}/{c}.tmp", charset="ab", number_range=(0, 199)
        )
        old_text = "*.tmp\n"
        new_text = "*.tmp\n!d042/a.tmp\n"
        book = build_diff_book(
            old_text, new_text, ROOT, [template], cap=10
        )
        total = sum(book.counts.values())
        self.assertEqual(total, 400)
        self.assertEqual(book.counts[BUCKET_DECISION], 1)
        self.assertEqual(book.counts[BUCKET_UNCHANGED], 399)
        retained = sum(len(entries) for entries in book.entries.values())
        self.assertEqual(retained, 11)
        self.assertEqual(
            sum(book.overflow.values()), total - retained
        )
        target = entry_by(book, "d042/a.tmp", FORM_STR)
        self.assertEqual(target.bucket, BUCKET_DECISION)
        self.assertTrue(target.old.ignored)
        self.assertFalse(target.new.ignored)

    def test_every_traced_decision_agrees_with_native_matcher(self):
        template = QueryTemplate(
            "d{n}/{c}.tmp", charset="abc", number_range=(0, 49)
        )
        old_text = "*.tmp\n"
        new_text = "*.tmp\n!d010/b.tmp\nd020/\n"
        book = build_diff_book(
            old_text, new_text, ROOT, [template], cap=100
        )
        old_matcher = parse_gitignore_str(old_text, base_dir=ROOT)
        new_matcher = parse_gitignore_str(new_text, base_dir=ROOT)
        seen = 0
        for entries in book.entries.values():
            for entry in entries:
                old_native, new_native = book.replay(entry)
                self.assertEqual(old_native, entry.old.ignored)
                self.assertEqual(new_native, entry.new.ignored)
                argument = build_argument(ROOT, entry.name, entry.form)
                self.assertEqual(
                    entry.old.ignored, bool(old_matcher(argument))
                )
                self.assertEqual(
                    entry.new.ignored, bool(new_matcher(argument))
                )
                seen += 1
        self.assertEqual(seen, 100)
        self.assertEqual(sum(book.counts.values()), 150)

    def test_report_and_dict_render(self):
        book = build_diff_book(
            "*.tmp\na.tmp\n",
            "*.tmp\na.tmp\n!unrelated.txt\n",
            ROOT,
            [QueryTemplate("a.tmp", forms=(FORM_STR,))],
        )
        report = render_report(book)
        self.assertIn("rule registry:", report)
        self.assertIn("a.tmp", report)
        payload = book.to_dict()
        self.assertEqual(payload["root"], ROOT)
        self.assertEqual(
            set(payload["buckets"]),
            {BUCKET_DECISION, BUCKET_BASIS, BUCKET_UNCHANGED},
        )
        self.assertEqual(
            payload["buckets"][BUCKET_BASIS]["count"], 1
        )


if __name__ == "__main__":
    unittest.main()
