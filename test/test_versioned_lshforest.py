import pickle
import unittest
from unittest import mock

import numpy as np

from datasketch import MinHash, MinHashLSHForest, ReleaseMatch, ReleaseTicket
from datasketch.lshforest import Release, _hash_segment
from datasketch.weighted_minhash import WeightedMinHashGenerator


def explicit_minhash(values, scheme="affine32"):
    """Build a MinHash whose hash values are exactly the given integers."""
    dtype = np.uint32 if scheme == "affine32" else np.uint64
    return MinHash(
        hashvalues=np.array(list(values), dtype=dtype),
        scheme=scheme,
    )


class TestReleasePointScenario(unittest.TestCase):
    """The exact local scenario from the task brief (l=2, four values)."""

    def setUp(self):
        self.forest = MinHashLSHForest(num_perm=4, l=2)
        self.a_old = explicit_minhash([1, 2, 3, 4])
        self.r = explicit_minhash([1, 5, 6, 7])
        self.a_query = explicit_minhash([1, 2, 3, 4])
        self.forest.add("A", self.a_old)
        self.forest.add("R", self.r)
        self.old_ticket = self.forest.publish_release()

    def test_old_ticket_does_not_see_later_draft_b(self):
        self.assertEqual(self.old_ticket.version, 1)
        # Draft B has a signature identical to A and lands in A's old buckets.
        self.forest.add("B", explicit_minhash([1, 2, 3, 4]))

        matches = self.old_ticket.query(self.a_query, 10)
        keys = [match.key for match in matches]
        self.assertEqual(keys, ["A", "R"])
        self.assertNotIn("B", keys)

        a_match = next(match for match in matches if match.key == "A")
        self.assertEqual(a_match.version, 1)
        self.assertEqual(a_match.generation, 1)
        self.assertEqual(a_match.seq, 1)
        self.assertEqual(a_match.prefix_length, 2)
        self.assertEqual(a_match.band, 0)
        self.assertEqual(a_match.prefix_values, (1, 2))
        self.assertEqual(a_match.bucket, _hash_segment(np.array([1, 2], dtype=np.uint32)))
        self.assertEqual(a_match.bucket_hex, "0000000100000002")
        # A matches the full depth of both bands; both original buckets are
        # reported in the per-band detail.
        self.assertEqual(
            [(hit.band, hit.prefix_length, hit.prefix_values) for hit in a_match.bands],
            [(0, 2, (1, 2)), (1, 2, (3, 4))],
        )
        r_match = next(match for match in matches if match.key == "R")
        self.assertEqual(r_match.prefix_length, 1)
        self.assertEqual(r_match.prefix_values, (1,))

    def test_b_becomes_visible_only_after_a_new_release(self):
        self.forest.add("B", explicit_minhash([1, 2, 3, 4]))
        # The old ticket stays blind to B even though the draft is staged.
        self.assertNotIn("B", self.old_ticket.query_keys(self.a_query, 10))

        new_ticket = self.forest.publish_release()
        self.assertEqual(new_ticket.version, 2)
        matches = new_ticket.query(self.a_query, 10)
        keys = [match.key for match in matches]
        # A and B share the identical signature and the same deepest prefix;
        # the tie is resolved by actual registration order in release v2.
        self.assertEqual(keys[:2], ["A", "B"])
        self.assertIn("R", keys)
        by_key = {match.key: match for match in matches}
        self.assertEqual((by_key["A"].version, by_key["A"].generation, by_key["A"].seq),
                         (2, 1, 1))
        self.assertEqual((by_key["B"].version, by_key["B"].generation, by_key["B"].seq),
                         (2, 1, 3))
        self.assertEqual(by_key["B"].prefix_length, 2)

    def test_approved_replacement_changes_generation_only_in_new_release(self):
        self.forest.add("B", explicit_minhash([1, 2, 3, 4]))
        self.forest.publish_release()  # v2 with A, R, B

        # Replacement without approval is an explicit rejection and changes
        # nothing.
        with self.assertRaises(ValueError):
            self.forest.replace_key("A", explicit_minhash([8, 8, 9, 9]))

        self.forest.replace_key("A", explicit_minhash([8, 8, 9, 9]), approved=True)
        new_ticket = self.forest.publish_release()  # v3
        self.assertEqual(new_ticket.version, 3)

        # Querying the new release with A's OLD value: A's new bands are
        # [8,8] and [9,9], which share no prefix start with [1,2]/[3,4] at
        # any depth, so the current generation of A cannot be reached via
        # the old buckets; B (same old signature) is still found.
        old_value_matches = new_ticket.query(self.a_query, 10)
        old_value_keys = [match.key for match in old_value_matches]
        self.assertNotIn("A", old_value_keys)
        self.assertIn("B", old_value_keys)

        # Querying v3 with A's NEW value finds A at generation 2.
        new_value_query = explicit_minhash([8, 8, 9, 9])
        new_value_matches = new_ticket.query(new_value_query, 10)
        self.assertEqual([match.key for match in new_value_matches], ["A"])
        a_new = new_value_matches[0]
        self.assertEqual((a_new.version, a_new.generation, a_new.seq), (3, 2, 1))
        self.assertEqual(a_new.prefix_length, 2)
        self.assertEqual(a_new.prefix_values, (8, 8))
        self.assertEqual(a_new.bucket_hex, "0000000800000008")

        # The v1 ticket still queries the original A generation as before.
        old_matches = self.old_ticket.query(self.a_query, 10)
        self.assertEqual([match.key for match in old_matches], ["A", "R"])
        a_old = next(match for match in old_matches if match.key == "A")
        self.assertEqual((a_old.version, a_old.generation), (1, 1))
        self.assertEqual(a_old.prefix_values, (1, 2))

        # The v1 manifest still records A at generation 1 with the old value.
        manifest_v1 = {entry.key: entry for entry in self.forest.release_manifest(1)}
        self.assertEqual((manifest_v1["A"].generation, manifest_v1["A"].status), (1, "active"))
        self.assertEqual(
            manifest_v1["A"].segments[0],
            _hash_segment(np.array([1, 2], dtype=np.uint32)),
        )
        manifest_v3 = {entry.key: entry for entry in self.forest.release_manifest(3)}
        self.assertEqual((manifest_v3["A"].generation, manifest_v3["A"].status), (2, "active"))
        self.assertEqual(
            manifest_v3["A"].segments[0],
            _hash_segment(np.array([8, 8], dtype=np.uint32)),
        )

    def test_different_permutation_scheme_is_explicitly_rejected(self):
        legacy_query = explicit_minhash([1, 2, 3, 4], scheme="legacy")
        affine64_query = explicit_minhash([1, 2, 3, 4], scheme="affine64")

        with self.assertRaises(ValueError) as context:
            self.old_ticket.query(legacy_query, 10)
        self.assertIn("scheme", str(context.exception))
        with self.assertRaises(ValueError):
            self.old_ticket.query(affine64_query, 10)

        # The forest-level default entry and the staging entry enforce the
        # same scheme boundary.
        self.forest.publish_release()
        with self.assertRaises(ValueError):
            self.forest.query_release(legacy_query, 10)
        with self.assertRaises(ValueError):
            self.forest.add("X", explicit_minhash([1, 2, 3, 4], scheme="affine64"))
        with self.assertRaises(ValueError):
            self.forest.replace_key("R", legacy_query, approved=True)

    def test_new_queries_default_to_latest_release(self):
        latest = self.forest.publish_release()
        self.assertIs(self.forest.ticket(), latest)
        matches = self.forest.query_release(self.a_query, 10)
        self.assertEqual([match.version for match in matches], [latest.version] * len(matches))
        self.assertEqual(
            self.forest.query_release_keys(self.a_query, 10),
            latest.query_keys(self.a_query, 10),
        )
        # Explicit version selection returns the old ticket's edition.
        v1_matches = self.forest.query_release(self.a_query, 10, version=1)
        self.assertEqual({match.version for match in v1_matches}, {1})


class TestReleaseParityWithOriginalForest(unittest.TestCase):
    """Cross-check reachable published prefixes against the original entry."""

    def _build_pair(self, num_perm, l, signatures):
        oracle = MinHashLSHForest(num_perm=num_perm, l=l)
        versioned = MinHashLSHForest(num_perm=num_perm, l=l)
        for key, values in signatures.items():
            sketch = explicit_minhash(values)
            oracle.add(key, sketch)
            versioned.add(key, sketch)
        oracle.index()
        ticket = versioned.publish_release()
        return oracle, ticket

    def test_per_depth_reachable_prefixes_match_forest_entry(self):
        configs = [
            (4, 2, {"A": [1, 2, 3, 4], "R": [1, 5, 6, 7], "B": [1, 2, 3, 4]}),
            (6, 2, {
                "k1": [1, 2, 3, 4, 5, 6],
                "k2": [1, 2, 9, 4, 5, 6],
                "k3": [7, 8, 9, 10, 11, 12],
                "k4": [1, 2, 3, 4, 9, 9],
            }),
            (6, 3, {
                "k1": [1, 2, 3, 4, 5, 6],
                "k2": [1, 2, 3, 4, 5, 7],
                "k3": [9, 9, 9, 9, 9, 9],
            }),
            (8, 4, {
                "k1": [1, 2, 3, 4, 5, 6, 7, 8],
                "k2": [1, 2, 3, 4, 5, 6, 7, 9],
                "k3": [8, 8, 8, 8, 8, 8, 8, 8],
            }),
        ]
        for num_perm, l, signatures in configs:
            with self.subTest(num_perm=num_perm, l=l):
                k = int(num_perm / l)
                oracle, ticket = self._build_pair(num_perm, l, signatures)
                first_values = next(iter(signatures.values()))
                queries = [
                    *signatures.values(),
                    [value + 1 for value in first_values],
                    [0] * num_perm,
                ]
                for values in queries:
                    padded = list(values) + [0] * max(0, num_perm - len(values))
                    query = explicit_minhash(padded[:num_perm])
                    for depth in range(1, k + 1):
                        expected = set(oracle._query(query, depth, l))
                        actual = ticket.reachable_keys(query, depth)
                        self.assertEqual(
                            expected, actual,
                            msg=f"depth={depth} values={values} config=({num_perm},{l})",
                        )
                    # The full ticket ranking (large k) reaches exactly the
                    # same candidate set as the original Forest.query descent.
                    ticket_keys = set(ticket.query_keys(query, 1000))
                    forest_keys = set(oracle.query(query, 1000))
                    self.assertEqual(ticket_keys, forest_keys)
                    # Reported prefix length is the deepest reachable depth.
                    reachable_by_depth = {
                        depth: ticket.reachable_keys(query, depth)
                        for depth in range(1, k + 1)
                    }
                    for match in ticket.query(query, 1000):
                        deepest = max(
                            depth
                            for depth in range(1, k + 1)
                            if match.key in reachable_by_depth[depth]
                        )
                        self.assertEqual(match.prefix_length, deepest)


class TestTicketIndexReuse(unittest.TestCase):
    def test_tickets_and_indexes_are_frozen_and_reused_across_rounds(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        forest.add("A", explicit_minhash([1, 2, 3, 4]))
        forest.add("R", explicit_minhash([1, 5, 6, 7]))
        first_ticket = forest.publish_release()

        release_one = first_ticket.release
        sorted_id = id(release_one.band_sorted[0])
        buckets_id = id(release_one.band_buckets[0])

        build_versions = []
        original_build = Release._build_indexes

        def counting_build(self):
            build_versions.append(self.version)
            return original_build(self)

        with mock.patch.object(Release, "_build_indexes", counting_build):
            for round_index in range(1, 6):
                forest.add(
                    f"extra{round_index}",
                    explicit_minhash([10 + round_index, 11 + round_index,
                                      12 + round_index, 13 + round_index]),
                )
                forest.publish_release()

        # Each catalog round builds exactly its own new release index once;
        # old versions are never rebuilt as part of later rounds.
        self.assertEqual(build_versions, [2, 3, 4, 5, 6])

        # The cached ticket for v1 is the same object and its index structures
        # were not replaced or rebuilt.
        self.assertIs(forest.release_ticket(1), first_ticket)
        self.assertEqual(id(first_ticket.release.band_sorted[0]), sorted_id)
        self.assertEqual(id(first_ticket.release.band_buckets[0]), buckets_id)
        self.assertIsNot(
            first_ticket.release.band_sorted[0],
            forest.release_ticket(6).release.band_sorted[0],
        )

        # The old ticket still answers with the v1 manifest only.
        self.assertEqual(
            first_ticket.query_keys(explicit_minhash([1, 2, 3, 4]), 10),
            ["A", "R"],
        )
        # The latest ticket sees every round's keys.
        latest_keys = set(forest.ticket().query_keys(
            explicit_minhash([10 + 1, 11 + 1, 12 + 1, 13 + 1]), 100))
        self.assertIn("extra1", latest_keys)
        self.assertNotIn("extra1", first_ticket.query_keys(
            explicit_minhash([11, 12, 13, 14]), 100))

    def test_query_before_any_release_raises(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        forest.add("A", explicit_minhash([1, 2, 3, 4]))
        with self.assertRaises(RuntimeError):
            forest.release_ticket()
        with self.assertRaises(RuntimeError):
            forest.query_release(explicit_minhash([1, 2, 3, 4]), 10)
        with self.assertRaises(KeyError):
            forest.release_ticket(99)


class TestTieOrdering(unittest.TestCase):
    def test_ties_follow_registration_order_within_approved_release(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        identical = explicit_minhash([7, 7, 7, 7])
        for key in ("c", "a", "b"):
            forest.add(key, identical)
        ticket = forest.publish_release()

        matches = ticket.query(explicit_minhash([7, 7, 7, 7]), 10)
        self.assertEqual([match.key for match in matches], ["c", "a", "b"])
        self.assertEqual([match.seq for match in matches], [1, 2, 3])
        self.assertTrue(all(match.prefix_length == 2 for match in matches))

        top_two = ticket.query(explicit_minhash([7, 7, 7, 7]), 2)
        self.assertEqual([match.key for match in top_two], ["c", "a"])


class TestRevocationGenerations(unittest.TestCase):
    def test_revoked_key_kept_on_old_ticket_and_tombstoned_on_new_manifest(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        forest.add("X", explicit_minhash([1, 2, 3, 4]))
        forest.add("Y", explicit_minhash([1, 5, 6, 7]))
        ticket_v1 = forest.publish_release()

        with self.assertRaises(ValueError):
            forest.revoke_key("X")

        forest.revoke_key("X", approved=True)
        ticket_v2 = forest.publish_release()

        query = explicit_minhash([1, 2, 3, 4])
        self.assertIn("X", ticket_v1.query_keys(query, 10))
        self.assertNotIn("X", ticket_v2.query_keys(query, 10))
        self.assertIn("Y", ticket_v2.query_keys(query, 10))

        manifest_v1 = {entry.key: entry for entry in forest.release_manifest(1)}
        manifest_v2 = {entry.key: entry for entry in forest.release_manifest(2)}
        self.assertEqual((manifest_v1["X"].generation, manifest_v1["X"].status), (1, "active"))
        self.assertIsNotNone(manifest_v1["X"].segments)
        self.assertEqual((manifest_v2["X"].generation, manifest_v2["X"].status), (2, "revoked"))
        self.assertIsNone(manifest_v2["X"].segments)

        y_match = ticket_v2.query(query, 10)[-1]
        self.assertEqual(y_match.key, "Y")
        self.assertEqual(y_match.version, 2)
        self.assertEqual(y_match.generation, 1)

    def test_replace_unknown_key_raises(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        with self.assertRaises(KeyError):
            forest.replace_key("ghost", explicit_minhash([1, 2, 3, 4]), approved=True)
        with self.assertRaises(KeyError):
            forest.revoke_key("ghost", approved=True)


class TestLegacyEntriesRemainAvailable(unittest.TestCase):
    def test_original_add_index_query_keep_their_live_semantics(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        forest.add("A", explicit_minhash([1, 2, 3, 4]))
        forest.add("R", explicit_minhash([1, 5, 6, 7]))
        forest.index()
        query = explicit_minhash([1, 2, 3, 4])
        self.assertEqual(set(forest.query(query, 10)), {"A", "R"})

        # Draft B lands in A's existing bucket; the untouched legacy entry
        # keeps its original live-bucket behavior (the release ticket is the
        # entry that guards against this leak).
        forest.add("B", explicit_minhash([1, 2, 3, 4]))
        self.assertEqual(set(forest.query(query, 10)), {"A", "R", "B"})

        # Ordinary duplicate rejection and index/query still work.
        with self.assertRaises(ValueError):
            forest.add("A", explicit_minhash([1, 2, 3, 4]))
        forest.index()
        self.assertFalse(forest.is_empty())
        self.assertIn("A", forest)
        self.assertEqual(
            forest.get_minhash_hashvalues("A").tolist(),
            [1, 2, 3, 4],
        )

    def test_ticket_pickles_and_stays_queryable(self):
        forest = MinHashLSHForest(num_perm=4, l=2)
        forest.add("A", explicit_minhash([1, 2, 3, 4]))
        ticket = forest.publish_release()
        restored = pickle.loads(pickle.dumps(ticket))
        self.assertIsInstance(restored, ReleaseTicket)
        query = explicit_minhash([1, 2, 3, 4])
        self.assertEqual(restored.version, ticket.version)
        self.assertEqual(restored.query_keys(query, 10), ticket.query_keys(query, 10))
        match = restored.query(query, 10)[0]
        self.assertIsInstance(match, ReleaseMatch)
        self.assertEqual(match.key, "A")


class TestWeightedMinHashTicket(unittest.TestCase):
    def test_weighted_signatures_work_through_ticket(self):
        generator = WeightedMinHashGenerator(dim=20, sample_size=128, seed=7)
        frequencies = [
            np.random.RandomState(1).randint(1, 100, 20),
            np.random.RandomState(2).randint(1, 100, 20),
        ]
        first = generator.minhash(frequencies[0])
        second = generator.minhash(frequencies[1])
        forest = MinHashLSHForest(num_perm=128, l=8)
        forest.add("w1", first)
        forest.add("w2", second)
        ticket = forest.publish_release()
        matches = ticket.query(first, 5)
        self.assertTrue(matches)
        self.assertEqual(matches[0].key, "w1")
        self.assertEqual(matches[0].version, 1)
        self.assertGreaterEqual(matches[0].prefix_length, 1)


if __name__ == "__main__":
    unittest.main()
