import unittest
import uuid

import uuid6
from uuid6.materials import (
    IdentityConflict,
    LegacyRow,
    OfficialEntry,
    Reference,
    UnsatisfiableConflict,
    read_back,
    reconcile_materials,
    resolve_reference,
)

FRAME_HEX = "C232AB00-9414-11EC-8001-9F6BDECED846"
FRAME_TIME = 0x1EC9414C232AB00


def legacy(source, row, clock_seq=1, node=0x9F6BDECED846):
    value = 0x01B21DD213814000 + row * 10**7 + (1 << 48)
    value &= ~(0x3FFF << 48)
    value |= (0x8000 | (clock_seq & 0x3FFF)) << 48
    value &= ~((1 << 48) - 1)
    value |= node
    value &= ~(0xF << 76)
    value |= 1 << 76
    return LegacyRow(source, row, uuid.UUID(int=value))


def v6_int(timestamp, clock_seq, node, version_threshold=0):
    value = (timestamp >> 12) << 80
    value |= (timestamp & 0xFFF) << 64
    value |= clock_seq << 48
    value |= node
    return value


def v6_for(template, clock_seq):
    value = template.int
    value &= ~(0x3FFF << 48)
    value |= clock_seq << 48
    return uuid6.UUID(int=value, version=6)


def with_node(template, node):
    value = template.int
    value &= ~((1 << 48) - 1)
    value |= node
    return uuid6.UUID(int=value, version=6)


class TestReconciliation(unittest.TestCase):
    def setUp(self):
        self.base = uuid.UUID(hex=FRAME_HEX)
        self.a = LegacyRow("A", 1, self.base)
        self.b = LegacyRow("B", 1, self.base)

    def test_ab_minimum_change_and_tie_small_number(self):
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): (1, 2), ("B", 1): 1},
        )
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 2)
        self.assertEqual(result.uuid_for("B", 1).clock_seq, 1)
        self.assertEqual(result.uuid_for("B", 1), self.b.baseline)
        self.assertTrue(result.assignments[("A", 1)].changed)

    def test_time_and_node_survive_conversion(self):
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): (1, 2), ("B", 1): 1},
        )
        self.assertEqual(result.uuid_for("A", 1).time, self.a.time)
        self.assertEqual(result.uuid_for("A", 1).node, self.a.node)
        self.assertEqual(result.uuid_for("B", 1).time, self.b.time)
        self.assertEqual(result.uuid_for("B", 1).node, self.b.node)
        self.assertEqual(read_back(result.uuid_for("A", 1)).time, self.base.time)
        self.assertEqual(read_back(result.uuid_for("A", 1)).node, self.base.node)

    def test_official_same_seq_different_time_is_a_different_entity(self):
        later = uuid6.UUID(int=v6_int(FRAME_TIME + 1, 1, self.a.node), version=6)
        result = reconcile_materials(
            [[self.a]],
            {("A", 1): 1},
            official=[OfficialEntry(later)],
        )
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 1)
        official_entries = [entry for entry in result.entries if entry.official]
        self.assertEqual(len(official_entries), 1)
        self.assertNotEqual(result.uuid_for("A", 1), later)

    def test_official_same_frame_seq_exhausts(self):
        official = OfficialEntry(v6_for(self.a.baseline, 2))
        with self.assertRaises(UnsatisfiableConflict) as caught:
            reconcile_materials(
                [[self.a], [self.b]],
                {("A", 1): (1, 2), ("B", 1): 1},
                official=[official],
            )
        self.assertEqual(caught.exception.rows, (("A", 1), ("B", 1)))

    def test_official_same_frame_is_detected_even_when_prefix_sorts_later(self):
        later = uuid6.UUID(
            int=v6_int(FRAME_TIME, 2, self.a.node),
            version=6,
        )
        with self.assertRaises(UnsatisfiableConflict):
            reconcile_materials([[self.a]], {("A", 1): 2}, official=[OfficialEntry(later)])

    def test_official_different_node_same_seq_is_ignored(self):
        official = OfficialEntry(with_node(self.a.baseline, self.a.node ^ 1))
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): (1, 2), ("B", 1): 1},
            official=[official],
        )
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 2)
        self.assertEqual(result.uuid_for("B", 1).clock_seq, 1)
        self.assertEqual(result.uuid_for("A", 1).node, self.a.node)
        self.assertEqual(result.uuid_for("B", 1).node, self.b.node)

    def test_merge_shares_one_v6_and_resolves_references(self):
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): (1, 2), ("B", 1): 1},
            identity_merges=[(("A", 1), ("B", 1))],
        )
        self.assertEqual(result.uuid_for("A", 1), result.uuid_for("B", 1))
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 1)
        reference = Reference("refs", 1, ("A", 1))
        self.assertEqual(resolve_reference(result, reference), result.uuid_for("A", 1))
        mirrored = Reference("refs", 2, ("B", 1))
        self.assertEqual(resolve_reference(result, mirrored), result.uuid_for("A", 1))

    def test_official_claimed_material_is_preserved_byte_for_byte(self):
        official = OfficialEntry(v6_for(self.a.baseline, 1))
        result = reconcile_materials(
            [[self.a]],
            {("A", 1): 1},
            official=[OfficialEntry(official.parsed, ("A", 1))],
        )
        self.assertEqual(result.uuid_for("A", 1), official.parsed)
        self.assertFalse(result.assignments[("A", 1)].changed)

    def test_claimed_official_outside_allowed_range_conflicts(self):
        official = OfficialEntry(v6_for(self.a.baseline, 5))
        with self.assertRaises(UnsatisfiableConflict):
            reconcile_materials(
                [[self.a]],
                {("A", 1): 3},
                official=[OfficialEntry(official.parsed, ("A", 1))],
            )

    def test_claimed_official_with_wrong_time_conflicts(self):
        other = uuid.UUID(hex="FFFFFFFF-FFFF-11EE-8001-9F6BDECED846")
        official = OfficialEntry(v6_for(uuid6.uuid1_to_uuid6(other), 1))
        with self.assertRaises(IdentityConflict):
            reconcile_materials(
                [[self.a]],
                {("A", 1): 1},
                official=[OfficialEntry(official.parsed, ("A", 1))],
            )

    def test_merge_of_different_frames_is_conflict(self):
        other = legacy("B", 1, clock_seq=1, node=1)
        with self.assertRaises(IdentityConflict) as caught:
            reconcile_materials(
                [[self.a], [other]],
                {("A", 1): 1, ("B", 1): 1},
                identity_merges=[(("A", 1), ("B", 1))],
            )
        self.assertEqual(set(caught.exception.rows), {("A", 1), ("B", 1)})

    def test_range_specs_union(self):
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): [3, (6, 7)], ("B", 1): 1},
        )
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 3)
        self.assertEqual(result.uuid_for("B", 1).clock_seq, 1)

    def test_missing_range_is_unrestricted(self):
        result = reconcile_materials([[self.a], [self.b]], {})
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 0)
        self.assertEqual(result.uuid_for("B", 1).clock_seq, 1)

    def test_generated_uuid_sorts_and_reads_back(self):
        result = reconcile_materials(
            [[self.a], [self.b]],
            {("A", 1): (1, 2), ("B", 1): 1},
        )
        self.assertEqual(list(result.sorted_uuids()), sorted(result.sorted_uuids()))
        for assignment in result.assignments.values():
            self.assertEqual(assignment.uuid6.version, 6)
            self.assertEqual(read_back(assignment.uuid6).version, 1)

    def test_one_identity_cannot_have_two_official_values(self):
        first = v6_for(self.a.baseline, 1)
        second = v6_for(self.a.baseline, 2)
        with self.assertRaises(IdentityConflict):
            reconcile_materials(
                [[self.a]],
                {("A", 1): (1, 2)},
                official=[
                    OfficialEntry(first, ("A", 1)),
                    OfficialEntry(second, ("A", 1)),
                ],
            )

    def test_unclaimed_official_is_not_a_material(self):
        result = reconcile_materials(
            [[self.a]],
            {("A", 1): 1},
            official=[OfficialEntry(v6_for(self.a.baseline, 9))],
        )
        official_entries = [entry for entry in result.entries if entry.official]
        self.assertEqual(len(official_entries), 1)
        self.assertEqual(official_entries[0].materials, ())
        self.assertEqual(result.uuid_for("A", 1).clock_seq, 1)


if __name__ == "__main__":
    unittest.main()
