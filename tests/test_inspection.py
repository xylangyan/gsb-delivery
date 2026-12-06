import unittest

from strictyaml import (
    CommaSeparated,
    Int,
    Map,
    YAMLValidationError,
    inspect_comma_field,
    load,
)
from strictyaml.ruamel import YAMLError


SCHEMA = Map({"coils": CommaSeparated(Int())})

QUOTED = 'coils: "7\\u002C \\u006E\\u006F, no, 9"\n'

FOLDED = "coils: >-\n  7,\n  n\n  o,\n  9\n"


class QuotedInspectionTest(unittest.TestCase):
    def test_decoded_escape_splits_into_four_items(self):
        inspection = inspect_comma_field(QUOTED, "coils", Int())
        self.assertEqual(len(inspection), 4)
        self.assertEqual([item.text for item in inspection], ["7", "no", "no", "9"])
        self.assertEqual([item.value for item in inspection], [7, None, None, 9])

    def test_each_bad_item_has_its_own_message(self):
        bad = [item for item in inspect_comma_field(QUOTED, "coils", Int()) if not item.valid]
        self.assertEqual(len(bad), 2)
        self.assertTrue(all("integer" in item.message for item in bad))

    def test_first_bad_literal_is_the_two_unicode_escapes(self):
        first_bad = inspect_comma_field(QUOTED, "coils", Int()).items[1]
        self.assertEqual(first_bad.literal, "\\u006E\\u006F")
        self.assertEqual(
            QUOTED[slice(*first_bad.character_span(0))], "\\u006E"
        )
        self.assertEqual(
            QUOTED[slice(*first_bad.character_span(1))], "\\u006F"
        )

    def test_second_bad_literal_is_the_direct_text(self):
        second_bad = inspect_comma_field(QUOTED, "coils", Int()).items[2]
        self.assertEqual(second_bad.literal, "no")
        self.assertEqual(QUOTED[slice(*second_bad.character_span(0))], "n")
        self.assertEqual(QUOTED[slice(*second_bad.character_span(1))], "o")

    def test_good_items_remain_individually_queryable(self):
        items = inspect_comma_field(QUOTED, "coils", Int()).items
        self.assertEqual((items[0].literal, items[0].value), ("7", 7))
        self.assertEqual((items[3].literal, items[3].value), ("9", 9))

    def test_separators_are_never_part_of_a_literal(self):
        for item in inspect_comma_field(QUOTED, "coils", Int()):
            self.assertNotIn(",", item.literal)
            self.assertFalse(item.literal.startswith(" "))


class FoldedInspectionTest(unittest.TestCase):
    def test_folded_items_and_values(self):
        inspection = inspect_comma_field(FOLDED, "coils", Int())
        self.assertEqual([item.text for item in inspection], ["7", "n o", "9"])
        self.assertEqual([item.value for item in inspection], [7, None, 9])

    def test_bad_item_points_at_n_and_o_separately(self):
        bad = [item for item in inspect_comma_field(FOLDED, "coils", Int()) if not item.valid]
        self.assertEqual(len(bad), 1)
        item = bad[0]
        self.assertEqual(FOLDED[slice(*item.character_span(0))], "n")
        self.assertEqual(FOLDED[slice(*item.character_span(2))], "o")

    def test_fold_space_is_attributed_to_the_line_break(self):
        item = [
            item
            for item in inspect_comma_field(FOLDED, "coils", Int())
            if not item.valid
        ][0]
        self.assertEqual(item.text[1], " ")
        self.assertEqual(len(item.folded_spaces), 1)
        fold = item.folded_spaces[0]
        self.assertEqual(fold.position, 1)
        self.assertEqual(FOLDED[fold.start : fold.end], "\n")


class EvidenceIntegrityTest(unittest.TestCase):
    def test_ranges_are_half_open_slices_of_unchanged_text(self):
        for document in (QUOTED, FOLDED, "coils: 7, no, 9\n"):
            inspection = inspect_comma_field(document, "coils", Int())
            self.assertEqual(inspection.raw_text, document)
            for item in inspection:
                self.assertEqual(
                    document[item.start : item.end], item.literal
                )

    def test_all_bad_items_are_reported_not_just_the_first(self):
        document = 'coils: "a, b, c"\n'
        inspection = inspect_comma_field(document, "coils", Int())
        self.assertEqual([item.text for item in inspection], ["a", "b", "c"])
        self.assertFalse(any(item.valid for item in inspection))

    def test_empty_field_has_no_items(self):
        inspection = inspect_comma_field("coils: \n", "coils", Int())
        self.assertEqual(len(inspection), 0)


class StructureAndLoadTest(unittest.TestCase):
    def test_unparseable_document_raises_native_error(self):
        with self.assertRaises(YAMLError):
            inspect_comma_field("coils: [unclosed\n", "coils", Int())

    def test_unsupported_scalar_style_raises(self):
        with self.assertRaises(YAMLError):
            inspect_comma_field("coils: '7, no'\n", "coils", Int())

    def test_missing_field_raises(self):
        with self.assertRaises(YAMLError):
            inspect_comma_field("other: 1\n", "coils", Int())

    def test_top_level_sequence_raises(self):
        with self.assertRaises(YAMLError):
            inspect_comma_field("- 1\n- 2\n", "coils", Int())

    def test_duplicate_key_raises_native_error(self):
        with self.assertRaises(YAMLError):
            inspect_comma_field("coils: 1\ncoils: 2\n", "coils", Int())

    def test_normal_load_still_fails_on_first_bad_item_only(self):
        with self.assertRaises(YAMLValidationError):
            load(QUOTED, SCHEMA)
        with self.assertRaises(YAMLValidationError):
            load(FOLDED, SCHEMA)

    def test_repaired_quoted_values_match_native_load(self):
        repaired = 'coils: "7\\u002C 8, 6, 9"\n'
        native = load(repaired, SCHEMA).data["coils"]
        inspected = [
            item.value for item in inspect_comma_field(repaired, "coils", Int())
        ]
        self.assertEqual(native, inspected)
        self.assertEqual(native, [7, 8, 6, 9])

    def test_repaired_folded_values_match_native_load(self):
        repaired = "coils: >-\n  7,\n  8,\n  6,\n  9\n"
        native = load(repaired, SCHEMA).data["coils"]
        inspected = [
            item.value for item in inspect_comma_field(repaired, "coils", Int())
        ]
        self.assertEqual(native, inspected)
        self.assertEqual(native, [7, 8, 6, 9])

    def test_plain_scalar_parity_with_native_load(self):
        document = "coils: 1, 2, 3\n"
        native = load(document, SCHEMA).data["coils"]
        inspected = [
            item.value for item in inspect_comma_field(document, "coils", Int())
        ]
        self.assertEqual(native, inspected)
        self.assertEqual(inspected, [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
