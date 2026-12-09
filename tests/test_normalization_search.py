"""Tests for normalization-aware substring search."""

import random
import unittest

from pyunormalize import NFC, NFD, NFKC, NFKD, normalize
from pyunormalize.search import Match, Searcher, find, verify

FORMS = ("NFC", "NFD", "NFKC", "NFKD")
NORMALIZE = {"NFC": NFC, "NFD": NFD, "NFKC": NFKC, "NFKD": NFKD}


def utf8_lengths(text):
    return [len(char.encode("utf-8")) for char in text]


class TestMatchReporting(unittest.TestCase):

    def test_composed_hit_skips_non_contributing_mark(self):
        # "a" + U+0327 + U+0301 normalizes to "á" + U+0327 under NFC: the
        # hit for "á" comes from the bytes of "a" and U+0301 only; the
        # cedilla in between does not contribute.
        data = "á̧".encode("utf-8")

        (match,) = find("NFC", "á", data)

        self.assertEqual((match.norm_start, match.norm_end), (0, 1))
        self.assertEqual(match.spans, ((0, 1), (3, 5)))
        self.assertIsNone(match.extractable)
        self.assertFalse(match.is_extractable)

    def test_ligature_halves_share_one_source(self):
        # U+FB00 expands to "ff" under NFKC: both hits for "f" come from
        # the same original character, and no contiguous original slice
        # normalizes to a single "f".
        data = "ﬀ".encode("utf-8")

        first, second = find("NFKC", "f", data)

        self.assertEqual((first.norm_start, first.norm_end), (0, 1))
        self.assertEqual((second.norm_start, second.norm_end), (1, 2))
        self.assertEqual(first.spans, ((0, 3),))
        self.assertEqual(second.spans, ((0, 3),))
        self.assertIsNone(first.extractable)
        self.assertIsNone(second.extractable)

    def test_whole_ligature_is_extractable(self):
        data = "ﬀ".encode("utf-8")

        (match,) = find("NFKC", "ff", data)

        self.assertEqual(match.spans, ((0, 3),))
        self.assertEqual(match.extractable, (0, 3))
        self.assertTrue(match.is_extractable)

    def test_plain_hit_is_extractable(self):
        data = "x\u00E1y".encode("utf-8")

        (match,) = find("NFC", "\u00E1", data)

        self.assertEqual((match.norm_start, match.norm_end), (1, 2))
        self.assertEqual(match.spans, ((1, 3),))
        self.assertEqual(match.extractable, (1, 3))

    def test_extractable_hit_from_decomposed_source(self):
        # "a" + U+0301 composes to "á" under NFC; the contiguous slice
        # normalizes to exactly the hit.
        data = "á".encode("utf-8")

        (match,) = find("NFC", "á", data)

        self.assertEqual(match.spans, ((0, 3),))
        self.assertEqual(match.extractable, (0, 3))

    def test_adjacent_contributing_spans_are_coalesced(self):
        # Jamo L+V+T compose to one Hangul syllable: three adjacent
        # contributing ranges coalesce into one.
        data = "\u1112\u1161\u11AB".encode("utf-8")

        (match,) = find("NFC", "\uD55C", data)

        self.assertEqual(match.spans, ((0, 9),))
        self.assertEqual(match.extractable, (0, 9))

    def test_decomposed_hit_in_precomposed_text(self):
        # Searching under NFD with a decomposed term finds the precomposed
        # character.
        data = "\u00E9lev\u00E9".encode("utf-8")

        matches = find("NFD", "e\u0301", data)

        self.assertEqual([(m.norm_start, m.norm_end) for m in matches], [(0, 2), (5, 7)])
        self.assertTrue(all(m.is_extractable for m in matches))

    def test_equivalent_needles_find_same_hits(self):
        data = "café".encode("utf-8")

        self.assertEqual(
            find("NFC", "é", data),
            find("NFC", "é", data),
        )

    def test_no_match(self):
        self.assertEqual(find("NFC", "z", "café".encode("utf-8")), [])

    def test_str_input_matches_bytes_input(self):
        text = "désaﬃliât"

        self.assertEqual(find("NFKC", "affi", text), find("NFKC", "affi", text.encode("utf-8")))

    def test_spans_are_char_aligned(self):
        # Every reported span must start and end on a UTF-8 character
        # boundary of the original document.
        text = "́áﬀ한́x́"

        for form in FORMS:
            for needle in ("a", "f", "한", "́", "x"):
                data = text.encode("utf-8")
                for match in find(form, needle, data):
                    for start, end in match.spans:
                        data[:start].decode("utf-8")
                        data[start:end].decode("utf-8")
                        data[end:].decode("utf-8")


class TestNormalizedPositions(unittest.TestCase):

    def test_positions_match_normalized_text(self):
        text = "áéﬀ한́ á̧"
        needle = "f"

        for form in FORMS:
            normalized = NORMALIZE[form](text)
            term = NORMALIZE[form](needle)

            expected = []
            start = 0
            while (index := normalized.find(term, start)) >= 0:
                expected.append((index, index + len(term)))
                start = index + len(term)

            positions = [
                (m.norm_start, m.norm_end)
                for m in find(form, needle, text.encode("utf-8"))
            ]

            self.assertEqual(positions, expected, form)


class TestStreaming(unittest.TestCase):

    def test_arbitrary_chunking_matches_one_shot(self):
        text = (
            "À́á̧ﬀﬃ한각́x̧́"
            "௒ௗஓ̧²ｱ́"
        )
        data = text.encode("utf-8")
        rng = random.Random(20261210)

        for form in FORMS:
            for needle in ("á", "f", "한", "́", "²", "a"):
                expected = find(form, needle, data)

                for _ in range(15):
                    searcher = Searcher(form, needle)
                    collected = []

                    pos = 0
                    while pos < len(data):
                        step = rng.randint(1, 7)
                        collected.extend(searcher.feed(data[pos : pos + step]))
                        pos += step

                    collected.extend(searcher.finish())

                    self.assertEqual(collected, expected, (form, needle))

    def test_single_byte_chunks(self):
        data = "́áﬀ한".encode("utf-8")

        for form in FORMS:
            searcher = Searcher(form, "áf한")
            collected = []

            for byte in data:
                collected.extend(searcher.feed(bytes([byte])))

            collected.extend(searcher.finish())

            self.assertEqual(collected, find(form, "áf한", data))

    def test_stable_prefix_readable_while_tail_pending(self):
        searcher = Searcher("NFC", "á")

        # A lone trailing "a" may still compose with a forthcoming mark, so
        # the tail stays pending while earlier hits are already confirmed.
        first = searcher.feed("á á a".encode("utf-8"))

        self.assertTrue(searcher.pending)
        self.assertEqual([(m.norm_start, m.norm_end) for m in first], [(0, 1), (2, 3)])

        rest = searcher.feed("́".encode("utf-8"))
        last = searcher.finish()

        tail = first + rest + last
        self.assertEqual(
            [(m.norm_start, m.norm_end) for m in tail],
            [(0, 1), (2, 3), (4, 5)],
        )

    def test_pending_state_transitions(self):
        searcher = Searcher("NFC", "á")

        self.assertFalse(searcher.pending)

        searcher.feed("á".encode("utf-8")[:1])
        self.assertTrue(searcher.pending)  # incomplete UTF-8 sequence

        searcher.feed("\u00E1".encode("utf-8")[1:])
        self.assertTrue(searcher.pending)  # unfinalized trailing character

        searcher.feed("x".encode("utf-8"))
        self.assertTrue(searcher.pending)  # "á" finalized, "x" not yet

        searcher.finish()
        self.assertFalse(searcher.pending)

    def test_page_size_limits_delivery(self):
        data = "a a a a a".encode("utf-8")
        searcher = Searcher("NFC", "a", page_size=2)

        pages = []
        page = searcher.feed(data)
        while page:
            pages.append(page)
            page = searcher.feed(b"")
        pages.append(searcher.finish())

        self.assertTrue(all(len(page) <= 2 for page in pages))

        collected = [match for page in pages for match in page]
        self.assertEqual(collected, find("NFC", "a", data))

    def test_feed_after_finish_raises(self):
        searcher = Searcher("NFC", "a")
        searcher.finish()

        with self.assertRaises(RuntimeError):
            searcher.feed(b"a")

    def test_truncated_utf8_raises_on_finish(self):
        searcher = Searcher("NFC", "a")
        searcher.feed("á".encode("utf-8")[:1])

        with self.assertRaises(UnicodeDecodeError):
            searcher.finish()

    def test_invalid_utf8_raises(self):
        searcher = Searcher("NFC", "a")

        with self.assertRaises(UnicodeDecodeError):
            searcher.feed(b"\xff")

    def test_long_document_single_pass(self):
        # A long document streamed in one pass yields the same results as
        # the one-shot search, with a bounded search window.
        rng = random.Random(1109)
        pieces = ["á", "á", "ﬀ", "한", "x", "́", "̧", "á", " "]
        text = "".join(rng.choice(pieces) for _ in range(5000))
        data = text.encode("utf-8")

        searcher = Searcher("NFKC", "á")
        collected = []

        pos = 0
        while pos < len(data):
            step = rng.randint(1, 64)
            collected.extend(searcher.feed(data[pos : pos + step]))
            pos += step

        collected.extend(searcher.finish())

        self.assertEqual(collected, find("NFKC", "á", data))


class TestVerification(unittest.TestCase):

    def test_verify_round_trip(self):
        data = "á̧ ﬀ 한 á".encode("utf-8")

        for form in FORMS:
            for needle in ("á", "f", "한"):
                matches = find(form, needle, data)
                self.assertTrue(verify(form, needle, data, matches))

    def test_verify_detects_tampering(self):
        data = "á ﬀ".encode("utf-8")
        matches = find("NFC", "á", data)

        tampered = [Match(5, 6, matches[0].spans, matches[0].extractable)]
        self.assertFalse(verify("NFC", "á", data, tampered))

        other = "á á".encode("utf-8")
        self.assertFalse(verify("NFC", "á", other, matches))

    def test_extractable_slice_normalizes_to_hit(self):
        # Every extractable range reported must independently normalize to
        # the normalized needle when re-checked against the original bytes.
        text = "á̧ xá ﬀ 한 ́"
        data = text.encode("utf-8")

        for form in FORMS:
            for needle in ("á", "ff", "한", "a"):
                term = normalize(form, needle)
                for match in find(form, needle, data):
                    if not match.is_extractable:
                        continue
                    start, end = match.extractable
                    slice_text = data[start:end].decode("utf-8")
                    self.assertEqual(normalize(form, slice_text), term)


class TestInputValidation(unittest.TestCase):

    def test_invalid_form(self):
        with self.assertRaises(ValueError):
            find("NFCD", "a", b"a")

        with self.assertRaises(ValueError):
            Searcher("X", "a")

    def test_empty_needle(self):
        with self.assertRaises(ValueError):
            Searcher("NFC", "")

    def test_non_str_needle(self):
        with self.assertRaises(TypeError):
            Searcher("NFC", b"a")

    def test_invalid_page_size(self):
        with self.assertRaises(ValueError):
            Searcher("NFC", "a", page_size=0)


if __name__ == "__main__":
    unittest.main()
