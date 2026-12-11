# -*- coding: utf-8 -*-
# Tests for seal-constrained float compaction (umsgpack.compact).
#
#   $ python3 test_compact.py

import io
import math
import struct
import unittest

import umsgpack
from umsgpack import compact as ucompact


P = 1.0000000298023224   # rounds to 1.0 in single precision (+u error)
M = 0.9999999701976776   # rounds to 1.0 in single precision (-u error)


def f32(value):
    return struct.unpack(">f", struct.pack(">f", value))[0]


class TestStory(unittest.TestCase):
    def setUp(self):
        # Three packets A, B, C, each originally a double-width float.
        self.values = [P, M, P]
        self.data = umsgpack.packb(self.values)
        self.original_len = len(self.data)

    def test_original_packets_are_double_width(self):
        self.assertEqual(self.data, b"\x93" +
                         b"\xcb" + struct.pack(">d", P) +
                         b"\xcb" + struct.pack(">d", M) +
                         b"\xcb" + struct.pack(">d", P))
        self.assertEqual(self.original_len, 1 + 3 * 9)

    def test_all_single_satisfies_both_seals_and_saves_12_bytes(self):
        compact_data, plan = ucompact.compact(
            self.data, groups=([0, 1], [1, 2]))

        # Every float narrowed: 3 * 4 bytes removed.
        self.assertEqual(plan.single_count, 3)
        self.assertEqual(plan.saved_bytes, 12)
        self.assertEqual(len(compact_data), self.original_len - 12)

        # Read back on both sides: each value now reads as 1.0.
        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(readback, [1.0, 1.0, 1.0])

        # Both seals audit against the exact original totals.
        self.assertEqual(plan.group_total([0, 1]), math.fsum([P, M]))
        self.assertEqual(plan.group_total([1, 2]), math.fsum([M, P]))
        self.assertEqual(math.fsum(readback[0:2]), math.fsum([P, M]))
        self.assertEqual(math.fsum(readback[1:3]), math.fsum([M, P]))

        # The output is standard single-precision MessagePack.
        expected = b"\x93" + b"".join(
            b"\xca" + struct.pack(">f", value) for value in self.values)
        self.assertEqual(compact_data, expected)

    def test_shrinking_only_a_and_b_cannot_satisfy_second_seal(self):
        # Force C to stay double. The B+C seal then forces B double as well,
        # and the A+B seal in turn forces A double: nothing can be narrowed, so
        # the whole message keeps its original width instead of producing a
        # half-shrunk message that fails a seal.
        compact_data, plan = ucompact.compact(
            self.data, groups=([0, 1], [1, 2]), locked=(2,))

        self.assertEqual(plan.single_count, 0)
        self.assertEqual(plan.saved_bytes, 0)
        self.assertEqual(compact_data, self.data)

    def test_locked_a_keeps_all_three_at_original_width(self):
        compact_data, plan = ucompact.compact(
            self.data, groups=([0, 1], [1, 2]), locked=(0,))

        self.assertEqual(plan.single_count, 0)
        self.assertEqual(plan.saved_bytes, 0)
        self.assertEqual([plan.width(i) for i in range(3)], [9, 9, 9])
        self.assertEqual(compact_data, self.data)

        # The exact original values survive the round trip.
        self.assertEqual(umsgpack.unpackb(compact_data), self.values)

    def test_widths_and_sizes_are_auditable_per_float(self):
        _, plan = ucompact.compact(
            self.data, groups=([0, 1], [1, 2]))
        self.assertEqual([plan.width(i) for i in range(3)], [5, 5, 5])
        self.assertEqual(plan.original_size, self.original_len)
        self.assertEqual(plan.compact_size, self.original_len - 12)
        self.assertEqual(plan.float_values(), self.values)


class TestMixedTicket(unittest.TestCase):
    def test_two_floats_narrow_while_integer_is_preserved(self):
        ticket = [P, M, 300]
        data = umsgpack.packb(ticket)

        compact_data, plan = ucompact.compact(data)
        self.assertEqual(plan.float_count, 2)
        self.assertEqual(plan.single_count, 2)
        self.assertEqual(plan.saved_bytes, 8)

        # The integer's exact bytes survive unchanged.
        self.assertIn(b"\xcd\x01\x2c", compact_data)

        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(readback, [1.0, 1.0, 300])
        self.assertIsInstance(readback[2], int)

    def test_compactb_roundtrip(self):
        ticket = [P, M, 300]
        compact_data, plan = ucompactb_compact(ticket)
        self.assertEqual(umsgpack.unpackb(compact_data), [1.0, 1.0, 300])
        self.assertEqual(plan.saved_bytes, 8)


def ucompactb_compact(obj):
    return ucompact.compactb(obj)


class TestNonFiniteAndOverflow(unittest.TestCase):
    def test_overflowing_float_cannot_be_narrowed(self):
        # The double itself is finite, but its single-precision rounding
        # overflows to infinity, so the float must keep its double width.
        value = 1e40
        self.assertTrue(math.isfinite(value))
        data = umsgpack.packb([value])
        compact_data, plan = ucompact.compact(data)
        self.assertEqual(plan.single_count, 0)
        self.assertEqual(compact_data, data)
        self.assertEqual(umsgpack.unpackb(compact_data)[0], value)

    def test_inf_and_nan_keep_original_width(self):
        for value in (float("inf"), float("-inf"), float("nan")):
            data = umsgpack.packb([value])
            compact_data, plan = ucompact.compact(data)
            self.assertEqual(plan.single_count, 0)
            self.assertEqual(compact_data, data)

    def test_seal_on_non_finite_float_is_unsatisfiable(self):
        data = umsgpack.packb([float("inf"), 1.0])
        with self.assertRaises(ucompact.UnsatisfiableSealException):
            ucompact.compact(data, groups=([0, 1],))

    def test_finite_neighbor_still_narrows(self):
        data = umsgpack.packb([1e40, 2.5])
        compact_data, plan = ucompact.compact(data)
        self.assertEqual(plan.is_single(0), False)
        self.assertEqual(plan.is_single(1), True)
        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(readback[0], 1e40)
        self.assertEqual(readback[1], 2.5)


class TestSignedZero(unittest.TestCase):
    def test_signed_zero_rounds_but_lock_keeps_width(self):
        data = umsgpack.packb([-0.0, 0.0])

        # Unlocked: -0.0 narrows and keeps its sign.
        compact_data, plan = ucompact.compact(data)
        self.assertEqual(plan.is_single(0), True)
        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(math.copysign(1.0, readback[0]), -1.0)
        self.assertEqual(math.copysign(1.0, readback[1]), 1.0)

        # Locked single point: the original double-width bytes are retained.
        locked_data, locked_plan = ucompact.compact(data, locked=(0,))
        self.assertEqual(locked_plan.is_single(0), False)
        self.assertEqual(locked_plan.width(0), 9)
        self.assertIn(b"\xcb\x80" + b"\x00" * 7, locked_data)

    def test_signed_zero_group_total(self):
        data = umsgpack.packb([-0.0, 0.0, 2.5])
        compact_data, plan = ucompact.compact(
            data, groups=([0, 1], [0, 1, 2]))
        self.assertEqual(plan.group_total([0, 1]), 0.0)
        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(math.fsum(readback[0:2]), 0.0)
        self.assertEqual(math.fsum(readback), 2.5)


class TestOverlappingGroupsAndTieBreak(unittest.TestCase):
    def test_overlapping_groups_share_floats(self):
        values = [P, M, P, M]
        data = umsgpack.packb(values)
        # Three overlapping seals; all-single still totals correctly.
        compact_data, plan = ucompact.compact(
            data, groups=([0, 1], [1, 2], [2, 3], [0, 3]))
        self.assertEqual(plan.single_count, 4)
        readback = umsgpack.unpackb(compact_data)
        for group in ([0, 1], [1, 2], [2, 3], [0, 3]):
            self.assertEqual(math.fsum(readback[i] for i in group),
                             math.fsum(values[i] for i in group))

    def test_earliest_float_keeps_double_width_on_tie(self):
        # Rounding errors: +u, -u, -u. All-single misses the total by u; the
        # two shortest feasible plans each narrow two floats, keeping one
        # double at index 1 or index 2. On that tie the earliest float keeps
        # its original (double) width, so the double lands at index 1.
        values = [P, M, M]
        data = umsgpack.packb(values)
        _, plan = ucompact.compact(data, groups=([0, 1, 2],))

        self.assertEqual(plan.single_count, 2)
        self.assertEqual(plan.saved_bytes, 8)
        self.assertEqual(
            [plan.is_single(i) for i in range(3)], [True, False, True])
        self.assertEqual(plan.width(1), 9)

    def test_duplicate_index_in_group_is_harmless(self):
        values = [P, M]
        data = umsgpack.packb(values)
        compact_data, plan = ucompact.compact(
            data, groups=([0, 0, 1, 1],))
        self.assertEqual(plan.single_count, 2)
        self.assertEqual(
            math.fsum(umsgpack.unpackb(compact_data)), math.fsum(values))


class TestStructurePreservation(unittest.TestCase):
    def test_nested_containers_and_opaque_bytes(self):
        blob = b"\xcb" + b"\xff" * 8 + b"\xca" + b"\x7f" * 4
        obj = [2.5, {"k": [1.25, 300, blob, umsgpack.Ext(5, blob)], -7: 0.5}]
        data = umsgpack.packb(obj)

        compact_data, plan = ucompact.compact(data)
        # Exactly the three real floats (2.5, 1.25, 0.5), none inside bytes.
        self.assertEqual(plan.float_count, 3)
        self.assertEqual(plan.single_count, 3)

        readback = umsgpack.unpackb(compact_data)
        self.assertEqual(readback, obj)
        self.assertEqual(readback[1]["k"][2], blob)
        self.assertEqual(readback[1]["k"][3].data, blob)
        self.assertIsInstance(readback[1]["k"][1], int)

    def test_order_and_ranges_preserved(self):
        values = [2.5, 3.5, 4.5, 5.5]
        data = umsgpack.packb(values)
        compact_data, _ = ucompact.compact(data)
        self.assertEqual(umsgpack.unpackb(compact_data), values)
        # Every record stays in its original order; only prefix codes shrink.
        self.assertEqual(compact_data,
                         b"\x94" + b"".join(
                             b"\xca" + struct.pack(">f", v) for v in values))

    def test_single_precision_input_is_left_untouched(self):
        data = umsgpack.packb(2.5, force_float_precision="single")
        compact_data, plan = ucompact.compact(data)
        self.assertEqual(plan.float_count, 1)
        self.assertEqual(plan.single_count, 0)
        self.assertEqual(plan.saved_bytes, 0)
        self.assertEqual(compact_data, data)

    def test_plan_reuse_across_same_layout_messages(self):
        values = [P, M, 2.5]
        plan = ucompact.plan_compaction(umsgpack.packb(values))
        for _ in range(5):
            other = umsgpack.packb(values)
            compact_data = ucompact.rewrite_compact(other, plan)
            self.assertEqual(umsgpack.unpackb(compact_data),
                             [1.0, 1.0, 2.5])

    def test_rewrite_rejects_wrong_length(self):
        plan = ucompact.plan_compaction(umsgpack.packb([P, M]))
        with self.assertRaises(ucompact.IncompatiblePackException):
            ucompact.rewrite_compact(umsgpack.packb([P]), plan)


class TestValidationAndLargeBatch(unittest.TestCase):
    def test_invalid_inputs(self):
        data = umsgpack.packb([P, M])

        with self.assertRaises(TypeError):
            ucompact.plan_compaction(u"not bytes")
        with self.assertRaises(ValueError):
            ucompact.plan_compaction(data, groups=([0, 2],))
        with self.assertRaises(ValueError):
            ucompact.plan_compaction(data, locked=(2,))
        with self.assertRaises(TypeError):
            ucompact.plan_compaction(data, groups=([0.5],))
        with self.assertRaises(TypeError):
            ucompact.plan_compaction(data, groups=(1,))

    def test_trailing_bytes_and_reserved_code(self):
        with self.assertRaises(ucompact.IncompatiblePackException):
            ucompact.plan_compaction(umsgpack.packb(1.0) + b"\x00")
        with self.assertRaises(ucompact.IncompatiblePackException):
            ucompact.plan_compaction(b"\xc1")

    def test_truncated_object_is_rejected(self):
        # A float64 header with only part of its 8-byte payload.
        with self.assertRaises(ucompact.IncompatiblePackException):
            ucompact.plan_compaction(b"\xcb\x3f\xf0")
        # An array announcing more elements than are present.
        with self.assertRaises(ucompact.IncompatiblePackException):
            ucompact.plan_compaction(b"\x93\xcb\x3f\xf0\x00\x00\x00\x00\x00\x00")

    def test_large_batch_shared_packs(self):
        # 200 seals over one shared pool of 60 exactly-representable floats.
        values = [float(i) + 0.5 for i in range(60)]
        data = umsgpack.packb(values)
        groups = []
        for start in range(200):
            base = start % 40
            groups.append(tuple(range(base, min(base + 20, 60))))

        plan = ucompact.plan_compaction(data, groups=groups)
        self.assertEqual(plan.float_count, 60)
        self.assertEqual(plan.single_count, 60)
        self.assertEqual(plan.saved_bytes, 240)

        # Per-message planning state stays one entry per float, no matter how
        # many candidate assignments the 200 seals force the search to weigh.
        self.assertEqual(len(plan._float_records), 60)

        # Normal reading still uses the standard format on every shared pack.
        for _ in range(200):
            compact_data = ucompact.rewrite_compact(data, plan)
            self.assertEqual(umsgpack.unpackb(compact_data), values)

    def test_streaming_pack_equivalent_layout(self):
        values = [P, M, P]
        fp = io.BytesIO()
        umsgpack.pack(values, fp)
        compact_data, plan = ucompact.compact(
            fp.getvalue(), groups=([0, 1], [1, 2]))
        self.assertEqual(plan.saved_bytes, 12)
        self.assertEqual(umsgpack.unpackb(compact_data), [1.0, 1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
