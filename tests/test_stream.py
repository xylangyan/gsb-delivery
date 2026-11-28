"""Streaming modern slugify: boundary re-checks against the one-shot pipeline."""
import itertools
import random
import unittest

from slugify import SlugPiece, SlugStream, slugify, stream_slugify


def modern(text, **kwargs):
    kwargs.setdefault('allow_unicode', True)
    return slugify(text, algorithm='modern', **kwargs)


def run(chunks, **options):
    stream = SlugStream(**options)
    pieces = []
    for chunk in chunks:
        pieces.extend(stream.feed(chunk))
    pieces.extend(stream.finish())
    return pieces


CORPUS = (
    '',
    'Hello World',
    'Café au lait',
    'नमस्ते दुनिया',
    'ශ්‍රී ලංකාව',
    'می‌خواهم',
    "Baby's café",
    'a&#39;b &eacute; &#x41;',
    '&#65; &#99999999999999999999; &#66;',
    '&#x41; &#x110000; &#xDFFF;',
    '1,234—5',
    '1º 1ª 𝐚́́𝕒́',
    'one--two--three',
    'a\'\'b',
    'ΟΣ ΣΑΣ Σ',
)

OPTION_SETS = (
    {},
    {'lowercase': False},
    {'separator': '::'},
    {'separator': ''},
    {'max_length': 1},
    {'max_length': 8},
    {'max_length': 8, 'word_boundary': True},
    {'max_length': 8, 'word_boundary': True, 'save_order': True},
    {'max_length': 17, 'word_boundary': True, 'separator': '::'},
    {'entities': False},
    {'decimal': False},
    {'hexadecimal': False},
    {'replacements': [('é', 'e')], 'replacement_stage': 'post'},
    {'replacements': [('a', 'aa')]},
    {'replacements': [('ab', 'y'), ('y', 'q')], 'replacement_stage': 'pre'},
)


class StreamBoundaryRecheckTests(unittest.TestCase):
    """One boundary re-check: every chunk boundary must reproduce the one-shot slug."""

    def test_every_two_chunk_split_matches_one_shot(self):
        for text, options in itertools.product(CORPUS, OPTION_SETS):
            data = text.encode('utf-8')
            expected = modern(text, **options)
            for cut in range(len(data) + 1):
                with self.subTest(text=text, options=options, cut=cut):
                    pieces = run([data[:cut], data[cut:]], **options)
                    self.assertEqual(''.join(piece.text for piece in pieces), expected)

    def test_byte_at_a_time_matches_one_shot(self):
        for text, options in itertools.product(CORPUS, OPTION_SETS):
            data = text.encode('utf-8')
            with self.subTest(text=text, options=options):
                pieces = run([bytes([byte]) for byte in data], **options)
                self.assertEqual(''.join(piece.text for piece in pieces), modern(text, **options))

    def test_random_chunkings_match_one_shot(self):
        rng = random.Random(20261129)
        alphabet = list('abz ABZ019\',&;#xX-_,.') + [
            'é', '́', '्', '‌', '‍', '你', 'ß', 'İ', 'Σ', '٤', '²', 'ก', 'ำ',
            'ᄀ', 'ᅡ', 'ᆨ', '가', 'ﾡ', '&amp;', '&#65;', '&#x4A;', '&#55296;', '&beta;',
        ]
        for _ in range(300):
            text = ''.join(rng.choice(alphabet) for _ in range(rng.randint(0, 30)))
            options = dict(
                separator=rng.choice(('-', '::', '', 'x')),
                max_length=rng.choice((0, 1, 3, 8, 20)),
                word_boundary=rng.choice((False, True)),
                save_order=rng.choice((False, True)),
                lowercase=rng.choice((False, True)),
            )
            data = text.encode('utf-8')
            chunks, index = [], 0
            while index < len(data):
                step = rng.randint(1, 9)
                chunks.append(data[index:index + step])
                index += step
            with self.subTest(text=text, options=options):
                pieces = run(chunks, **options)
                self.assertEqual(''.join(piece.text for piece in pieces), modern(text, **options))

    def test_invalid_utf8_matches_one_shot_bytes(self):
        rng = random.Random(20261129)
        for _ in range(300):
            data = bytes(rng.randrange(256) for _ in range(rng.randint(0, 30)))
            options = dict(separator=rng.choice(('-', '::', '')), max_length=rng.choice((0, 3, 8)))
            chunks, index = [], 0
            while index < len(data):
                step = rng.randint(1, 5)
                chunks.append(data[index:index + step])
                index += step
            with self.subTest(data=data, options=options):
                pieces = run(chunks, **options)
                self.assertEqual(''.join(piece.text for piece in pieces), modern(data, **options))

    def test_str_chunks_match_bytes_chunks(self):
        for text, options in itertools.product(CORPUS, OPTION_SETS):
            with self.subTest(text=text, options=options):
                by_str = ''.join(piece.text for piece in run([text], **options))
                by_bytes = ''.join(piece.text for piece in run([text.encode('utf-8')], **options))
                self.assertEqual(by_str, by_bytes)


class StreamCommitmentTests(unittest.TestCase):
    def test_committed_prefix_is_never_retracted(self):
        text = 'Café 12345 &amp; ශ්‍රී ලංකාව oversized tail'
        options = dict(replacements=[('é-12345', 'e12345')], replacement_stage='post',
                       max_length=40, word_boundary=True)
        data = text.encode('utf-8')
        stream = SlugStream(**options)
        committed = ''
        for index in range(len(data)):
            committed += ''.join(piece.text for piece in stream.feed(data[index:index + 1]))
            self.assertLessEqual(len(committed), 40)
        final = committed + ''.join(piece.text for piece in stream.finish())
        self.assertEqual(final, modern(text, **options))
        self.assertTrue(final.startswith(committed))

    def test_combining_mark_base_is_not_committed_early(self):
        # The library folds the accented e plus the old call number into a short
        # alias; the rule applies after normalization. A chunk ending right after
        # the base 'e' must not commit that 'e': the combining mark and the call
        # number are still on their way.
        options = dict(replacements=[('é-12345', 'e12345')], replacement_stage='post')
        stream = SlugStream(**options)
        first = stream.feed('Cafe'.encode('utf-8'))
        committed = ''.join(piece.text for piece in first)
        self.assertNotIn('e', committed)
        self.assertNotIn('é', committed)
        self.assertGreater(stream.pending, 0)
        rest = stream.feed('́ 12345'.encode('utf-8')) + stream.finish()
        final = committed + ''.join(piece.text for piece in rest)
        self.assertEqual(final, modern('Café 12345', **options))
        self.assertEqual(final, 'cafe12345')

    def test_entity_spanning_chunks_commits_nothing_early(self):
        # A hexadecimal reference cut across three chunks resolves only once the
        # semicolon arrives; before that nothing from the reference is committed.
        stream = SlugStream()
        self.assertEqual(stream.feed(b'a&#'), [])
        self.assertEqual(stream.feed(b'xE'), [])
        self.assertEqual([piece.text for piece in stream.feed(b'9;b')], ['a'])
        pieces = stream.finish()
        self.assertEqual([piece.text for piece in pieces], ['é', 'b'])
        self.assertEqual(pieces[0].source_start, 1)
        self.assertEqual(pieces[0].source_end, 7)  # the whole '&#xE9;' reference
        self.assertEqual(modern('a&#xE9;b'), 'aéb')

    def test_two_character_separator_is_committed_atomically(self):
        # A long first word, a short word, and a two-character separator in one
        # small budget: the separator must never be half committed.
        for save_order, expected in ((False, 'a::b'), (True, 'over')):
            with self.subTest(save_order=save_order):
                pieces = run([b'overs', b'ized a ', b'b'], max_length=4,
                             word_boundary=True, save_order=save_order, separator='::')
                self.assertEqual(''.join(piece.text for piece in pieces), expected)
                self.assertEqual(modern('oversized a b', max_length=4, word_boundary=True,
                                        save_order=save_order, separator='::'), expected)
                for piece in pieces:
                    self.assertNotIn(piece.text, (':',))
        pieces = run([b'oversized a b'], max_length=4, word_boundary=True, separator='::')
        self.assertEqual([piece.text for piece in pieces], ['a', '::b'])

    def test_clean_input_commits_as_it_reads(self):
        stream = SlugStream()
        committed = ''
        for chunk in (b'hello ', b'world ', b'again'):
            committed += ''.join(piece.text for piece in stream.feed(chunk))
            self.assertLessEqual(stream.pending, 8)
            self.assertTrue('hello-world-again'.startswith(committed))
        committed += ''.join(piece.text for piece in stream.finish())
        self.assertEqual(committed, 'hello-world-again')
        self.assertEqual(stream.pending, 0)

    def test_pending_stays_bounded_for_clean_input(self):
        stream = SlugStream()
        title = b'the-quick-brown-fox-jumps-over-the-lazy-dog-' * 20
        for index in range(0, len(title), 7):
            stream.feed(title[index:index + 7])
            self.assertLessEqual(stream.pending, 8)
        self.assertEqual(stream.source_position, len(title))
        stream.finish()
        self.assertEqual(stream.pending, 0)

    def test_pathological_fragments_are_pending_but_resolve(self):
        # A long combining sequence and a huge numeric reference may hold
        # unbounded pending fragments; they still resolve to the one-shot result.
        text = 'e' + '́' * 500 + ' &#' + '9' * 500 + '; tail'
        pieces = run([text.encode('utf-8')[:600], text.encode('utf-8')[600:]])
        self.assertEqual(''.join(piece.text for piece in pieces), modern(text))


class StreamSourceMapTests(unittest.TestCase):
    def test_pieces_carry_ordered_output_and_source_spans(self):
        data = 'Café au lait &amp; 影師嗎'.encode('utf-8')
        pieces = run([data[:10], data[10:23], data[23:]])
        output = 0
        source = 0
        for piece in pieces:
            self.assertIsInstance(piece, SlugPiece)
            self.assertEqual(piece.output_start, output)
            self.assertEqual(piece.output_end, output + len(piece.text))
            self.assertGreaterEqual(piece.source_start, source)
            self.assertLessEqual(piece.source_start, piece.source_end)
            self.assertLessEqual(piece.source_end, len(data))
            output = piece.output_end
            source = piece.source_start
        self.assertEqual(''.join(piece.text for piece in pieces), modern(data.decode('utf-8')))

    def test_output_interval_maps_back_to_real_source_bytes(self):
        data = 'Café au lait'.encode('utf-8')
        pieces = run([data])
        # 'au' is the second word; find its piece and read the source bytes back.
        text = ''.join(piece.text for piece in pieces)
        start = text.index('au')
        covering = [piece for piece in pieces
                    if piece.output_start <= start < piece.output_end]
        self.assertEqual(len(covering), 1)
        piece = covering[0]
        self.assertEqual(data[piece.source_start:piece.source_end].decode('utf-8'), 'au')

    def test_dropped_source_regions_appear_in_no_piece(self):
        # A leading invalid byte and characters cut by the length budget stay
        # consumed but unmapped; emitted pieces map to real source bytes.
        data = b'\xffab cdTAIL'
        stream = SlugStream(max_length=4)
        pieces = []
        pieces.extend(stream.feed(data[:5]))
        pieces.extend(stream.feed(data[5:]))
        pieces.extend(stream.finish())
        self.assertEqual(''.join(piece.text for piece in pieces), modern(data, max_length=4))
        self.assertEqual(stream.source_position, len(data))
        covered = set()
        for piece in pieces:
            covered.update(range(piece.source_start, piece.source_end))
        self.assertNotIn(0, covered)  # invalid byte
        for offset in range(5, len(data)):
            self.assertNotIn(offset, covered)  # truncated tail

    def test_spans_may_enclose_dropped_bytes(self):
        # A span is a covering range: bytes dropped between two emitted
        # characters (here an invalid byte between two words) fall inside the
        # enclosing piece's span, which still reads back as real source bytes.
        data = b'ab \xff cd'
        pieces = run([data])
        self.assertEqual(''.join(piece.text for piece in pieces), 'ab-cd')
        separator = [piece for piece in pieces if piece.text == '-']
        self.assertEqual(len(separator), 1)
        self.assertEqual(data[separator[0].source_start:separator[0].source_end], b' \xff ')

    def test_replacement_piece_maps_to_matched_source(self):
        data = 'Café 12345'.encode('utf-8')
        pieces = run([data], replacements=[('é-12345', 'e12345')], replacement_stage='post')
        alias = [piece for piece in pieces if piece.text == 'e12345']
        self.assertEqual(len(alias), 1)
        self.assertEqual(data[alias[0].source_start:alias[0].source_end].decode('utf-8'), 'é 12345')


class StreamContractTests(unittest.TestCase):
    def test_argument_validation_matches_modern(self):
        with self.assertRaises(TypeError):
            SlugStream(max_length=True)
        with self.assertRaises(TypeError):
            SlugStream(max_length=1.5)
        with self.assertRaises(TypeError):
            SlugStream(separator=None)
        with self.assertRaises(ValueError):
            SlugStream(replacement_stage='invalid')
        with self.assertRaises(ValueError):
            SlugStream(replacements=[('a', 'b', 'c')])
        with self.assertRaises(TypeError):
            SlugStream(replacements=[(1, 'b')])

    def test_feed_contracts(self):
        stream = SlugStream()
        for data in (None, 123, 1.2, [], {}, object()):
            with self.subTest(data=type(data)), self.assertRaisesRegex(TypeError, 'data must be'):
                stream.feed(data)
        stream.finish()
        with self.assertRaises(ValueError):
            stream.feed(b'late')
        self.assertEqual(stream.finish(), [])

    def test_empty_input(self):
        self.assertEqual(run([]), [])
        self.assertEqual(run([b'']), [])
        self.assertEqual(stream_slugify([]), '')

    def test_stream_slugify_helper(self):
        self.assertEqual(stream_slugify([b'Caf\xc3', b'\xa9 au lait']), 'café-au-lait')

    def test_entity_flags_are_independent(self):
        text = '&beta; &#65; &#x42;'
        self.assertEqual(stream_slugify([text], entities=False, decimal=False, hexadecimal=False),
                         modern(text, entities=False, decimal=False, hexadecimal=False))
        self.assertEqual(stream_slugify([text], entities=False, decimal=True, hexadecimal=False),
                         'beta-a-x42')
        self.assertEqual(stream_slugify([text], entities=False, decimal=False, hexadecimal=True),
                         'beta-65-b')

    def test_replacement_stages_match_modern(self):
        for stage, expected in (('both', 'aaaa'), ('pre', 'aa'), ('post', 'aa')):
            with self.subTest(stage=stage):
                pieces = run([b'a'], replacements=iter([('a', 'aa')]), replacement_stage=stage)
                self.assertEqual(''.join(piece.text for piece in pieces), expected)
        pieces = run([b'a'], replacements=[('', 'x')], replacement_stage='pre')
        self.assertEqual(''.join(piece.text for piece in pieces), 'xax')


if __name__ == '__main__':
    unittest.main()
