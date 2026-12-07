"""
Append-only streaming encoders for COBS and COBS/R.

Unit Tests

This version is for Python 3.x.
"""

import pickle
import random
import unittest

from .. import cobs as cobs
from .. import cobsr as cobsr
from .._stream import (
    _CHECKPOINT_MAGIC,
    _CHECKPOINT_SIZE,
    CobsStreamEncoder,
    CobsrStreamEncoder,
)


def _common_prefix(byte_strings):
    prefix = byte_strings[0]
    for other in byte_strings[1:]:
        limit = min(len(prefix), len(other))
        index = 0
        while index < limit and prefix[index] == other[index]:
            index += 1
        prefix = prefix[:index]
    return prefix


def _maximal_prefix(encode, source):
    candidates = [encode(source)]
    for value in range(256):
        candidates.append(encode(source + bytes([value])))
    return _common_prefix(candidates)


def _run(encoder_class, source, chunk_sizes):
    encoder = encoder_class()
    output = bytearray()
    offset = 0
    for chunk_size in chunk_sizes:
        output += encoder.feed(source[offset:offset + chunk_size])
        offset += chunk_size
    assert offset == len(source)
    output += encoder.finish()
    return bytes(output)


def _random_chunk_sizes(length):
    sizes = []
    remaining = length
    while remaining:
        size = min(random.randint(1, 60), remaining)
        sizes.append(size)
        remaining -= size
    if not sizes:
        sizes.append(0)
    return sizes


class StreamBoundaryExamplesTests(unittest.TestCase):
    initial_byte = b'\x42'

    def test_cobs_waits_for_late_zero(self):
        prefix = self.initial_byte * 253 + b'\xff'
        encoder = CobsStreamEncoder()
        first = encoder.feed(prefix)
        self.assertEqual(first, b'\xff' + self.initial_byte * 253 + b'\xff')
        self.assertEqual(encoder.finish(), b'')

    def test_cobsr_holds_back_last_byte_until_a_following_zero(self):
        prefix = self.initial_byte * 253 + b'\xff'
        encoder = CobsrStreamEncoder()
        first = encoder.feed(prefix)
        self.assertEqual(first, b'\xff' + self.initial_byte * 253)
        self.assertEqual(encoder.finish(), b'')

    def test_cobsr_resume_after_end_cannot_emit_held_byte(self):
        prefix = self.initial_byte * 253 + b'\xff'
        encoder = CobsrStreamEncoder()
        encoder.feed(prefix)
        self.assertEqual(encoder.finish(), b'')
        self.assertEqual(encoder.emitted, 254)
        self.assertEqual(encoder.feed(b''), b'')

    def test_cobsr_zero_confirms_held_byte_then_end_adds_second_zero_code(self):
        prefix = self.initial_byte * 253 + b'\xff'
        encoder = CobsrStreamEncoder()
        first = encoder.feed(prefix)
        second = encoder.feed(b'\x00')
        third = encoder.finish()
        self.assertEqual(first, b'\xff' + self.initial_byte * 253)
        self.assertEqual(second, b'\xff\x01')
        self.assertEqual(third, b'\x01')
        self.assertEqual(
            first + second + third,
            cobsr.encode(prefix + b'\x00'),
        )

    def test_cobsr_fe_confirms_full_block_while_waiting(self):
        prefix = self.initial_byte * 253 + b'\xfe'
        encoder = CobsrStreamEncoder()
        first = encoder.feed(prefix)
        self.assertEqual(first, b'\xff' + self.initial_byte * 253 + b'\xfe')
        self.assertEqual(len(first), 255)
        self.assertEqual(encoder.finish(), b'')

    def test_empty_frame_waits_for_explicit_end(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            encoder = encoder_class()
            self.assertEqual(encoder.feed(b''), b'')
            self.assertEqual(encoder.finish(), b'\x01')

    def test_short_frame_does_not_preempt_finish_code(self):
        encoder = CobsStreamEncoder()
        self.assertEqual(encoder.feed(b'\x41'), b'')
        self.assertEqual(encoder.finish(), b'\x02\x41')

        encoder = CobsrStreamEncoder()
        self.assertEqual(encoder.feed(b'\x41'), b'')
        self.assertEqual(encoder.finish(), b'\x41')


class StreamMaximalPrefixTests(unittest.TestCase):
    def test_feed_matches_maximal_prefix_after_every_chunk(self):
        random.seed(11)
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            for _ in range(120):
                length = random.randint(0, 900)
                source = bytes(random.randrange(256) for _ in range(length))
                encoder = encoder_class()
                output = bytearray()
                offset = 0
                for chunk_size in _random_chunk_sizes(length):
                    output += encoder.feed(source[offset:offset + chunk_size])
                    offset += chunk_size
                    expected = _maximal_prefix(encode, source[:offset])
                    self.assertLessEqual(len(output), len(expected))
                    self.assertTrue(expected.startswith(bytes(output)))
                    self.assertEqual(bytes(output), expected)


class StreamFinishAgreementTests(unittest.TestCase):
    def test_finish_matches_native_encode(self):
        random.seed(13)
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            for length in list(range(520)) + [1000, 2000]:
                source = bytes(random.randrange(256) for _ in range(length))
                expected = encode(source)
                self.assertEqual(
                    _run(encoder_class, source, _random_chunk_sizes(length)),
                    expected,
                )

    def test_all_zero_and_all_non_zero_frames(self):
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            for length in range(700):
                for source in (b'\x00' * length, b'\x42' * length):
                    self.assertEqual(
                        _run(encoder_class, source, _random_chunk_sizes(length)),
                        encode(source),
                    )


class StreamCheckpointTests(unittest.TestCase):
    def test_checkpoint_is_fixed_size_bytes(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            encoder = encoder_class()
            encoder.feed(b'\x42' * 300)
            checkpoint = encoder.checkpoint
            self.assertIsInstance(checkpoint, bytes)
            self.assertEqual(len(checkpoint), _CHECKPOINT_SIZE)
            self.assertEqual(checkpoint[:len(_CHECKPOINT_MAGIC)], _CHECKPOINT_MAGIC)
            self.assertEqual(checkpoint, checkpoint())
            self.assertEqual(bytes(checkpoint), encoder.getstate())

    def test_resume_from_checkpoint_reproduces_native_bytes(self):
        random.seed(17)
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            for _ in range(150):
                length = random.randint(0, 1200)
                source = bytes(random.randrange(256) for _ in range(length))
                split = random.randint(0, length)

                first = encoder_class()
                head = first.feed(source[:split])
                checkpoint = first.checkpoint

                resumed = encoder_class.from_checkpoint(checkpoint)
                tail = resumed.feed(source[split:]) + resumed.finish()
                self.assertEqual(head + tail, encode(source))
                self.assertEqual(resumed.consumed, length)
                self.assertEqual(resumed.emitted, len(encode(source)))

    def test_resume_branches_emit_exact_remaining_prefix(self):
        random.seed(19)
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            for _ in range(100):
                length = random.randint(0, 600)
                source = bytes(random.randrange(256) for _ in range(length))
                split = random.randint(0, length)

                first = encoder_class()
                head = first.feed(source[:split])
                checkpoint = first.checkpoint

                for next_byte in (0x00, 0x01, 0x41, 0xfe, 0xff):
                    resumed = encoder_class.from_checkpoint(checkpoint)
                    extended = source[:split] + bytes([next_byte])
                    branch = resumed.feed(bytes([next_byte]))
                    expected = _maximal_prefix(encode, extended)
                    self.assertTrue(expected.startswith(head))
                    self.assertEqual(head + branch, expected)
                    self.assertEqual(
                        head + branch + resumed.finish(),
                        encode(extended),
                    )

    def test_checkpoint_does_not_repeat_emitted_bytes(self):
        random.seed(23)
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            length = 900
            source = bytes(random.randrange(256) for _ in range(length))
            first = encoder_class()
            head = first.feed(source[:254])
            checkpoint = first.checkpoint
            resumed = encoder_class.from_checkpoint(checkpoint)
            tail = resumed.feed(source[254:]) + resumed.finish()
            self.assertEqual(head + tail, encode(source))
            self.assertEqual(first.emitted, len(head))
            self.assertEqual(resumed.emitted, len(encode(source)))

    def test_pickle_round_trip(self):
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            source = b'\x01\x00\x02\x03\x00'
            encoder = encoder_class()
            head = encoder.feed(source)
            restored = pickle.loads(pickle.dumps(encoder))
            self.assertEqual(restored.feed(b''), b'')
            self.assertEqual(head + restored.finish(), encode(source))

    def test_checkpoint_from_wrong_variant_is_rejected(self):
        cobs_encoder = CobsStreamEncoder()
        cobs_encoder.feed(b'\x42')
        with self.assertRaises(ValueError):
            CobsrStreamEncoder.from_checkpoint(cobs_encoder.checkpoint)

    def test_corrupt_checkpoint_is_rejected(self):
        encoder = CobsStreamEncoder()
        checkpoint = bytearray(encoder.checkpoint)
        checkpoint[0] ^= 0xff
        with self.assertRaises(ValueError):
            CobsStreamEncoder.from_checkpoint(bytes(checkpoint))

    def test_bounded_state_for_large_frames(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            encoder = encoder_class()
            encoder.feed(bytes(range(1, 256)) * 400)
            self.assertLessEqual(encoder.pending, 255)
            self.assertEqual(len(encoder.checkpoint), _CHECKPOINT_SIZE)


class StreamApiBehaviourTests(unittest.TestCase):
    def test_input_must_be_bytes_like(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            with self.assertRaises(TypeError):
                encoder_class().feed('text')

    def test_buffer_protocol_input(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            encoder = encoder_class()
            self.assertEqual(encoder.feed(bytearray(b'\x01\x02')),
                             encoder_class().feed(b'\x01\x02'))

    def test_finished_encoder_rejects_more_data(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            encoder = encoder_class()
            encoder.finish()
            self.assertEqual(encoder.feed(b''), b'')
            with self.assertRaises(ValueError):
                encoder.feed(b'\x01')
            self.assertEqual(encoder.finish(), b'')
            self.assertTrue(encoder.finished)

    def test_method_aliases(self):
        for encoder_class in (CobsStreamEncoder, CobsrStreamEncoder):
            direct = encoder_class()
            aliased = encoder_class()
            self.assertEqual(aliased.encode(b'\x41'), direct.feed(b'\x41'))
            self.assertEqual(aliased.update(b''), direct.feed(b''))
            self.assertEqual(aliased.append(b'\x00'), direct.feed(b'\x00'))
            self.assertEqual(aliased.finalize(), direct.finish())

    def test_one_call_helpers(self):
        for encoder_class, encode in (
            (CobsStreamEncoder, cobs.encode),
            (CobsrStreamEncoder, cobsr.encode),
        ):
            source = b'\x01\x00\x02\x03'
            self.assertEqual(
                encoder_class.encode_incremental([source[:2], source[2:]]),
                encode(source),
            )
            self.assertEqual(
                encoder_class.prefix_after([source]),
                _maximal_prefix(encode, source),
            )


def runtests():
    unittest.main()


if __name__ == '__main__':
    runtests()
