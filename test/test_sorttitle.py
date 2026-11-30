# This file is part of pymarc. It is subject to the license terms in the
# LICENSE file found in the top-level directory of this distribution and at
# https://opensource.org/licenses/BSD-2-Clause. pymarc may be copied, modified,
# propagated, or distributed according to the terms contained in the LICENSE
# file.

import unicodedata
import unittest

from pymarc import Field, MARCReader, Record
from pymarc.sorttitle import (
    NORMALIZED_POLICY,
    ORIGINAL_POLICY,
    field_title_positions,
    recorded_nonfiling_count,
    sort_titles_for_field,
)


class SortTitleTest(unittest.TestCase):
    def _record(self, field):
        record = Record()
        record.add_field(field)
        return record

    def test_recorded_count_applied_to_original_characters(self):
        # E + combining acute + space, then the title body
        title = "É Livre de cuisine"
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", title, "b", " recettes /"],
        )
        candidates = sort_titles_for_field(field)
        self.assertEqual(len(candidates), 1)
        result = candidates[0]

        self.assertFalse(result.ambiguous)
        self.assertEqual(result.nonfiling_count, 3)
        self.assertEqual(result.count_policy, ORIGINAL_POLICY)
        # the three original characters are identified first ...
        self.assertEqual(result.skipped_text, "É ")
        # ... and the body's first letter is not swallowed
        self.assertEqual(result.filing_text, "Livre de cuisine recettes /")
        self.assertEqual(result.sort_key, "Livre de cuisine recettes /")

    def test_skipped_positions_point_into_original_field(self):
        title = "É Livre"
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", title, "b", "suite"],
        )
        result = sort_titles_for_field(field)[0]
        self.assertEqual(
            result.skipped_positions,
            [
                # kind, subfield index, offset inside the subfield, char
                field_title_positions(field)[2],
                field_title_positions(field)[3],
                field_title_positions(field)[4],
            ],
        )
        chars = [position.char for position in result.skipped_positions]
        self.assertEqual(chars, ["E", "́", " "])
        offsets = [position.offset for position in result.skipped_positions]
        self.assertEqual(offsets, [0, 1, 2])
        # the first filing position is the body's capital L
        self.assertEqual(result.filing_positions[0].char, "L")
        self.assertEqual(result.filing_positions[0].offset, 3)

    def test_sort_key_is_unicode_normalized(self):
        # filing portion kept in original (decomposed) form ...
        title = "Le École"
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", title],
        )
        result = sort_titles_for_field(field)[0]
        self.assertEqual(result.filing_text, "École")
        # ... but the sort key is NFC, with the accent composed
        self.assertEqual(result.sort_key, "École")
        self.assertEqual(
            result.sort_key, unicodedata.normalize("NFC", result.filing_text)
        )

    def test_field_display_form_is_left_untouched(self):
        title = "É Livre"
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", title, "b", "recettes"],
        )
        before = str(field)
        sort_titles_for_field(field)
        field_title_positions(field)
        self.assertEqual(str(field), before)
        self.assertEqual(field["a"], title)

    def test_positions_with_repeated_subfield_codes(self):
        field = Field(
            tag="245",
            indicators=["1", "2"],
            subfields=["a", "Un ", "a", "deux", "b", "trois"],
        )
        positions = field_title_positions(field)
        self.assertEqual(positions[0].kind, "indicator")
        self.assertEqual(positions[1].kind, "indicator")
        subfield_positions = [p for p in positions if p.kind == "subfield"]
        self.assertEqual(
            [(p.index, p.offset, p.char) for p in subfield_positions],
            [
                (0, 0, "U"),
                (0, 1, "n"),
                (0, 2, " "),
                (1, 0, "d"),
                (1, 1, "e"),
                (1, 2, "u"),
                (1, 3, "x"),
                (2, 0, "t"),
                (2, 1, "r"),
                (2, 2, "o"),
                (2, 3, "i"),
                (2, 4, "s"),
            ],
        )
        result = sort_titles_for_field(field)[0]
        self.assertEqual(result.skipped_text, "Un")
        self.assertEqual(result.filing_text, " deuxtrois")

    def test_repeated_245_fields_keep_their_occurrence_index(self):
        first = Field(
            tag="245",
            indicators=["1", "4"],
            subfields=["a", "The first title"],
        )
        second = Field(
            tag="245",
            indicators=["1", "0"],
            subfields=["a", "Another title"],
        )
        record = self._record(first)
        record.add_field(second)
        candidates = record.sort_titles()
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0].field_index, 0)
        self.assertEqual(candidates[0].sort_key, "first title")
        self.assertEqual(candidates[1].field_index, 1)
        self.assertEqual(candidates[1].sort_key, "Another title")

    def test_ambiguous_legacy_record_returns_both_candidates(self):
        # legacy data: a count exists but no rule says whether it was
        # measured in original or in normalized characters
        title = "É Livre ancien"
        field = Field(
            tag="245",
            indicators=["1", " "],
            subfields=["a", title],
        )
        self.assertIsNone(recorded_nonfiling_count(field))
        candidates = sort_titles_for_field(
            field, nonfiling_count=1, count_policy=None
        )
        self.assertEqual(len(candidates), 2)
        self.assertTrue(all(candidate.ambiguous for candidate in candidates))

        original = next(
            candidate
            for candidate in candidates
            if candidate.count_policy == ORIGINAL_POLICY
        )
        normalized = next(
            candidate
            for candidate in candidates
            if candidate.count_policy == NORMALIZED_POLICY
        )
        # original counting skips just the bare E, leaving the accent
        self.assertEqual(original.skipped_text, "E")
        self.assertEqual(original.filing_text, "́ Livre ancien")
        # normalized counting skips the whole composed E-acute unit
        self.assertEqual(normalized.skipped_text, "É")
        self.assertEqual(normalized.filing_text, " Livre ancien")
        self.assertEqual(normalized.sort_key, " Livre ancien")

    def test_ambiguous_policies_that_agree_return_one_candidate(self):
        field = Field(
            tag="245",
            indicators=["1", " "],
            subfields=["a", "The book"],
        )
        candidates = sort_titles_for_field(
            field, nonfiling_count=4, count_policy=None
        )
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0].ambiguous)
        self.assertEqual(candidates[0].skipped_text, "The ")

    def test_normalized_policy_maps_count_back_to_original(self):
        title = "É Livre"
        field = Field(
            tag="245",
            indicators=["1", "1"],
            subfields=["a", title],
        )
        result = sort_titles_for_field(
            field, nonfiling_count=1, count_policy=NORMALIZED_POLICY
        )[0]
        self.assertEqual(result.skipped_text, "É")
        self.assertEqual(len(result.skipped_positions), 2)
        self.assertEqual(result.filing_text, " Livre")
        self.assertEqual(result.sort_key, " Livre")

    def test_count_is_clamped_to_title_length(self):
        field = Field(
            tag="245",
            indicators=["1", "9"],
            subfields=["a", "Hi"],
        )
        result = sort_titles_for_field(field)[0]
        self.assertEqual(result.nonfiling_count, 9)
        self.assertEqual(result.skipped_text, "Hi")
        self.assertEqual(result.filing_text, "")
        self.assertEqual(result.sort_key, "")

    def test_zero_count_keeps_whole_title(self):
        field = Field(
            tag="245",
            indicators=["1", "0"],
            subfields=["a", "Title"],
        )
        result = sort_titles_for_field(field)[0]
        self.assertEqual(result.skipped_text, "")
        self.assertEqual(result.sort_key, "Title")

    def test_record_convenience_methods(self):
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", "The book"],
        )
        record = self._record(field)
        self.assertEqual(record.sort_title(), " book")
        result = record.sort_titles()[0]
        self.assertEqual(result.skipped_text, "The")

        empty = Record()
        self.assertEqual(empty.sort_titles(), [])
        self.assertIsNone(empty.sort_title())

    def test_roundtrip_through_marc_reader(self):
        field = Field(
            tag="245",
            indicators=["1", "3"],
            subfields=["a", "É Livre"],
        )
        record = self._record(field)
        record.leader = " " * 24
        record.force_utf8 = True
        reread = next(MARCReader(record.as_marc(), force_utf8=True))
        result = reread.sort_titles()[0]
        self.assertEqual(reread["245"].indicator2, "3")
        self.assertEqual(result.skipped_text, "É ")
        self.assertEqual(result.sort_key, "Livre")


def suite():
    test_suite = unittest.makeSuite(SortTitleTest, "test")
    return test_suite


if __name__ == "__main__":
    unittest.main()
