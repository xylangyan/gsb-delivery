"""Tests for batch excerpt selection from original UTF-8 page bytes."""

import unittest

from pyunormalize import (
    Excerpt,
    ExcerptConflict,
    NoUsableExcerpt,
    batch_excerpt,
)


def voucher(text, candidates, form="NFKC"):
    return {"text": text, "form": form, "candidates": candidates}


def excerpt_tuple(result):
    return [
        (item.page, item.start, item.end, item.cost, item.excerpt)
        for item in result
    ]


class TestBatchExcerpt(unittest.TestCase):

    def test_ligature_and_literal_ffi_with_overlapping_fi(self):
        # Page characters: ﬃ (U+FB03, 3 bytes), f, f, i. Total 6 UTF-8 bytes.
        pages = {"p": "ﬃffi"}

        first = voucher(
            "ffi",
            [("p", 0, 3, 2), ("p", 3, 6, 1)],
        )
        second = voucher("fi", [("p", 4, 6, 0)])

        result = batch_excerpt(pages, [first])

        self.assertEqual(result.total_cost, 1)
        self.assertEqual(
            excerpt_tuple(result),
            [("p", 3, 6, 1, b"ffi")],
        )

        result = batch_excerpt(pages, [first, second])

        self.assertEqual(result.total_cost, 2)
        self.assertEqual(
            excerpt_tuple(result),
            [
                ("p", 0, 3, 2, b"\xef\xac\x83"),
                ("p", 4, 6, 0, b"fi"),
            ],
        )

    def test_whole_page_normalization_is_not_used_as_context(self):
        # The page normalizes as "á", but the approved interval covers only
        # the combining acute accent. Independently normalized, it is U+0301.
        pages = {"p": "á"}

        piece = voucher("ok", [("p", 0, 3, 0)])
        result = batch_excerpt(
            pages,
            [{"text": "́", "form": "NFC", "candidates": [("p", 1, 3, 5)]}],
        )

        self.assertEqual(result.total_cost, 5)
        self.assertEqual(result[0].excerpt, b"\xcc\x81")
        self.assertEqual(result[0].source_text, "́")

        self.assertRaises(NoUsableExcerpt, batch_excerpt, pages, [piece])

    def test_mid_character_interval_is_invalid(self):
        pages = {"p": "ﬃffi"}

        result = batch_excerpt(
            pages,
            [
                voucher(
                    "fi",
                    [
                        ("p", 4, 5, 0),
                        ("p", 4, 6, 1),
                    ],
                )
            ],
        )

        self.assertEqual(excerpt_tuple(result), [("p", 4, 6, 1, b"fi")])

    def test_no_usable_and_joint_conflict_are_distinct(self):
        pages = {"p": "ﬃffi"}

        with self.assertRaises(NoUsableExcerpt) as raised:
            batch_excerpt(
                pages,
                [voucher("zzz", [("p", 0, 2, 0)])],
            )

        self.assertEqual(raised.exception.status, "no_usable_excerpt")

        shared = voucher("fi", [("p", 4, 6, 1)])
        with self.assertRaises(ExcerptConflict) as raised:
            batch_excerpt(pages, [shared, shared])

        self.assertEqual(raised.exception.status, "allocation_conflict")

    def test_same_bytes_on_different_pages_are_distinct(self):
        pages = {"p": "fi", "q": "fi"}
        first = voucher("fi", [("p", 0, 2, 1), ("q", 0, 2, 2)])
        second = voucher("fi", [("p", 0, 2, 1), ("q", 0, 2, 2)])

        result = batch_excerpt(pages, [first, second])

        self.assertEqual(result.total_cost, 3)
        self.assertEqual(
            [(item.page, item.start, item.end) for item in result],
            [("p", 0, 2), ("q", 0, 2)],
        )

    def test_minimum_total_cost_beats_local_choices(self):
        # Voucher 0 could cheaply take the bytes voucher 2 needs, but the
        # batch optimum is cheaper overall with voucher 0 on the other copy.
        pages = {"p": "ab--cd--ab"}

        result = batch_excerpt(
            pages,
            [
                voucher("ab", [("p", 0, 2, 10), ("p", 8, 10, 0)]),
                voucher("cd", [("p", 4, 6, 0)]),
                voucher("ab", [("p", 0, 2, 0)]),
            ],
        )

        self.assertEqual(result.total_cost, 0)
        self.assertEqual(
            [(item.start, item.end) for item in result],
            [(8, 10), (4, 6), (0, 2)],
        )

    def test_equal_cost_prefers_earlier_voucher_then_page_then_start(self):
        pages = {"p": "fi", "q": "fi"}

        result = batch_excerpt(
            pages,
            [
                voucher("fi", [("q", 0, 2, 0), ("p", 0, 2, 0)]),
                voucher("fi", [("p", 5, 7, 1), ("q", 0, 2, 0)]),
            ],
        )

        self.assertEqual(
            [(item.voucher_index, item.page, item.start, item.end) for item in result],
            [(0, "p", 0, 2), (1, "q", 0, 2)],
        )

    def test_grouped_candidates_and_single_page_fallbacks(self):
        pages = {"p": "ﬃffi"}

        grouped = [
            {
                "text": "ffi",
                "form": "NFKC",
                "approved": {"p": [(0, 3, 2), (3, 6, 1)]},
            },
            {
                "text": "fi",
                "form": "NFKC",
                "approved": {"p": [(4, 6, 0)]},
            },
        ]

        result = batch_excerpt(pages, grouped)
        self.assertEqual(result.total_cost, 2)

        single = batch_excerpt(
            pages["p"],
            [
                voucher("ffi", [(0, 3, 2), (3, 6, 1)]),
                voucher("fi", [(4, 6, 0)]),
            ],
        )
        self.assertEqual(single.total_cost, 2)

    def test_result_contains_original_bytes_and_interval(self):
        result = batch_excerpt(
            {"p": "ﬃffi"},
            [voucher("ffi", [("p", 3, 6, 1)])],
        )

        item = result[0]
        self.assertIsInstance(item, Excerpt)
        self.assertEqual(item.interval, (3, 6))
        self.assertEqual(item.excerpt, b"ffi")
        self.assertEqual(item.source_text, "ffi")
        self.assertEqual(item["raw"], b"ffi")
        self.assertEqual(item["form"], "NFKC")
        self.assertEqual(item.target, "ffi")


if __name__ == "__main__":
    unittest.main()
