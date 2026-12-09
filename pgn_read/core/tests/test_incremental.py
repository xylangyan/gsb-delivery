# test_incremental.py
# Copyright 2026 Roger Marsh
# Licence: See LICENCE (BSD licence)

"""Tests for the incremental read entry points."""

import io
import os
import time
import tracemalloc
import unittest

from .. import parser
from .. import movetext_parser
from .. import tagpair_parser
from .. import game_strict_pgn


def _results(pgn, source, size, notification=None):
    return list(
        pgn.read_results(source, size=size, move_notification=notification)
    )


def _signature(results, moves=False):
    items = []
    for result in results:
        item = (
            tuple(result.game.pgn_text),
            result.game.state,
            result.char_range,
            result.first_error,
        )
        if moves:
            item += tuple(
                (
                    move.text,
                    move.char_range,
                    move.byte_range,
                    move.rav_depth,
                    move.index,
                )
                for move in result.moves
            )
        items.append(item)
    return items


class _Base(unittest.TestCase):
    """Compare results for chunk sizes against the full-chunk parse."""

    def pgn(self):
        raise NotImplementedError

    def assert_chunk_invariant(self, text, sizes, moves=False):
        reference = _signature(
            _results(self.pgn(), io.StringIO(text), 10000000), moves
        )
        for size in sizes:
            got = _signature(
                _results(self.pgn(), io.StringIO(text), size), moves
            )
            self.assertEqual(got, reference, msg=(text, size))


class StrictPGN(_Base):
    """Incremental reader using GameStrictPGN."""

    def pgn(self):
        return parser.PGN(game_class=game_strict_pgn.GameStrictPGN)

    def test_01_comment_with_termination_marker(self):
        text = (
            '[Event"Bad"]e4{comment with * and 1-0 inside}'
            'Nf3[Event"Good"]e4*'
        )
        self.assert_chunk_invariant(
            text, (1, 2, 3, 5, 17, 1000, 10000000)
        )

    def test_02_bad_game_then_good_game_ranges(self):
        text = '[Event"Bad"]e6[Event"Good"]e4*'
        boundary = len('[Event"Bad"]e6')
        for size in (1, 2, 3, 5, 10000000):
            results = _results(self.pgn(), io.StringIO(text), size)
            self.assertEqual(len(results), 2, msg=size)
            bad, good = results
            self.assertEqual(bad.char_range, (0, boundary))
            self.assertEqual(good.char_range, (boundary, len(text)))
            self.assertEqual(bad.first_error[0], text.index("e6"))
            self.assertIsNone(good.first_error)
            self.assertEqual(good.game.state, None)
            self.assertIsNotNone(bad.game.state)
            self.assertEqual(bad.game.game_offset, boundary)
            self.assertEqual(good.game.game_offset, len(text))

    def test_03_no_duplicate_move_notifications(self):
        text = '[Event"A"]e4e5Nf3Nc6(e5)Nf3*' '[Event"B"]d4d5c4e6*'
        reference = None
        for size in (1, 2, 3, 7, 64, 10000000):
            collected = []
            seen = set()

            def notify(move):
                collected.append(
                    (
                        move.text,
                        move.char_range,
                        move.byte_range,
                        move.rav_depth,
                        move.index,
                    )
                )
                seen.add(id(move))

            results = _results(
                self.pgn(), io.StringIO(text), size, notify
            )
            self.assertEqual(len(seen), len(collected))
            if reference is None:
                reference = collected
            self.assertEqual(collected, reference, msg=size)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].game.state, 8)
            self.assertIsNotNone(results[0].first_error)
            self.assertEqual(results[1].game.state, None)

    def test_04_bad_tag_starts_next_game_after_comment_ended(self):
        text = '[Event"A"]e4*{comment}[Bad"x]Nf3*[Event"B"]e4*'
        self.assert_chunk_invariant(text, (1, 2, 4, 9, 1000, 10000000))
        for size in (1, 10000000):
            results = _results(self.pgn(), io.StringIO(text), size)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].game.state, None)
            self.assertIsNotNone(results[1].first_error)

    def test_05_utf8_byte_ranges(self):
        text = '[Event"Café"]e4{naïve}*[Event"Ω"]d4*'
        raw = text.encode("utf-8")
        reference = None
        for size in (1, 2, 7, 10000000):
            results = _results(self.pgn(), io.BytesIO(raw), size)
            self.assertEqual(len(results), 2)
            for result in results:
                start, end = result.byte_range
                self.assertEqual(
                    raw[start:end],
                    text[
                        result.char_range[0] : result.char_range[1]
                    ].encode("utf-8"),
                )
            if reference is None:
                reference = _signature(results)
            self.assertEqual(_signature(results), reference)

    def test_06_comment_streaming_memory(self):
        size = 128 * 1024 * 1024
        text = '[Event"Big"]e4{' + "a" * size + "}1-0"

        class OneWay:
            def __init__(self, data):
                self._data = data
                self._position = 0

            def read(self, length=10000000):
                if self._position >= len(self._data):
                    return ""
                chunk = self._data[self._position : self._position + length]
                self._position += length
                return chunk

        import resource

        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        results = _results(self.pgn(), OneWay(text), 16 * 1024)
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0].game.state)
        self.assertEqual(results[0].char_range, (0, len(text)))
        # ru_maxrss is in bytes on macOS and kilobytes on Linux.
        delta = after - before
        if delta > 1024 * 1024:
            delta //= 1024
        self.assertLess(delta, 48 * 1024 * 1024)

    def test_07_chunk_size_time_bound(self):
        game = (
            '[Event"Long"]\n[Site"?"]\n[White"W"]\n[Black"B"]\n'
            '[Result"1-0"]\n'
            "1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6 5. O-O Be7 "
            "6. Re1 b5 7. Bb3 d6 8. c3 O-O 9. h3 Nb8 10. d4 Nbd7 1-0\n\n"
        )
        text = game * 2000

        def elapsed(size):
            best = None
            for _ in range(3):
                start = time.perf_counter()
                _results(self.pgn(), io.StringIO(text), size)
                duration = time.perf_counter() - start
                if best is None or duration < best:
                    best = duration
            return best

        large = elapsed(256 * 1024)
        small = elapsed(16 * 1024)
        self.assertLessEqual(small, large * 2)

    def test_08_published_fixtures_chunk_invariant(self):
        directory = os.path.join(os.path.dirname(__file__), "pgn_files")
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".pgn"):
                continue
            with open(
                os.path.join(directory, name), encoding="iso-8859-1"
            ) as source:
                text = source.read()
            self.assert_chunk_invariant(
                text, (3, 7, 16, 64, 256, 1024, 16384)
            )


class MoveText(_Base):
    """Incremental reader using MoveText."""

    def pgn(self):
        return movetext_parser.PGNMoveText(
            game_class=movetext_parser.MoveText
        )

    def test_01_comment_and_variation(self):
        text = (
            '[Event"A"]e4e5(1-0)Nf3{comment with *}'
            '[Event"B"]d4*'
        )
        self.assert_chunk_invariant(
            text, (1, 2, 3, 5, 1000, 10000000)
        )


class TagPair(_Base):
    """Incremental reader using GameCount."""

    def pgn(self):
        return tagpair_parser.PGNTagPair(
            game_class=tagpair_parser.GameCount
        )

    def test_01_tags_and_termination(self):
        text = '[Event"A"]e4{comment with *}1-0' '[Event"B"]d4*'
        self.assert_chunk_invariant(
            text, (1, 2, 3, 5, 1000, 10000000)
        )


if __name__ == "__main__":
    unittest.main()
