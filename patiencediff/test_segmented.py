# Copyright (C) 2026 Breezy Developers
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA

"""Tests for the segmented, run-length aware auditing helpers."""

import itertools
import random
import time
import tracemalloc
import unittest

from patiencediff import segmented
from patiencediff._patiencediff_py import (
    MaxRecursionDepth,
    PatienceSequenceMatcher_py,
    recurse_matches_py,
)


def reference_pairs(
    a, b, maxrecursion=10
):
    """Return the line-level pairs, mirroring ``recurse_matches_py``."""
    answer = []
    try:
        recurse_matches_py(
            a, b, 0, 0, len(a), len(b), answer, maxrecursion
        )
    except MaxRecursionDepth:
        raise segmented.AuditFailure("depth")
    return answer


class TestRuns(unittest.TestCase):
    def test_encode_collapses_long_sections(self):
        runs = segmented.encode_runs(["a"] * 1000 + ["b"] + ["c"] * 5)
        self.assertEqual(3, len(runs.runs))
        self.assertEqual(1006, len(runs))
        self.assertEqual((0, "a", 1000), runs[0].as_tuple())
        self.assertEqual((1000, "b", 1), runs[1].as_tuple())
        self.assertEqual((1001, "c", 5), runs[2].as_tuple())

    def test_empty(self):
        runs = segmented.encode_runs([])
        self.assertEqual(0, len(runs))
        self.assertEqual([], runs.runs)

    def test_contiguity_is_required(self):
        with self.assertRaises(ValueError):
            segmented.Runs(
                [
                    segmented.Run(0, "a", 1),
                    segmented.Run(2, "b", 1),
                ]
            )

    def test_lookup(self):
        runs = segmented.encode_runs(["a", "a", "b", "c", "c", "c"])
        self.assertEqual("a", runs.value_at(1))
        self.assertEqual("b", runs.value_at(2))
        self.assertEqual(3, runs.run_start(4))
        self.assertEqual(6, runs.run_end(5))

    def test_slice_is_rebased(self):
        runs = segmented.encode_runs(["a", "a", "b", "b", "c"])
        # Slicing [1, 4) keeps one "a", both "b" lines and excludes "c".
        part = runs.slice(1, 4)
        self.assertEqual(3, len(part))
        self.assertEqual("a", part.value_at(0))
        self.assertEqual(1, part.run_end(0))
        self.assertEqual("b", part.value_at(1))
        self.assertEqual(3, part.run_end(1))

    def test_first_difference(self):
        self.assertIsNone(
            segmented.first_mismatch(["a", "b"], ["a", "b"])
        )
        self.assertEqual(1, segmented.first_mismatch(["a", "b"], ["a", "c"]))
        self.assertEqual(1, segmented.first_mismatch(["a", "b"], ["a"]))
        self.assertEqual(0, segmented.first_mismatch(["b"], ["a"]))


class TestRunMatching(unittest.TestCase):
    def assertSameAsLineMatcher(self, a, b):
        expected = reference_pairs(list(a), list(b))
        result = segmented.audit(list(a), list(b))
        self.assertEqual(expected, result.as_pairs())
        expected_blocks = [
            tuple(match)
            for match in PatienceSequenceMatcher_py(
                None, list(a), list(b)
            ).get_matching_blocks()
        ]
        actual_blocks = [
            (block.a, block.b, block.size) for block in result.blocks
        ]
        actual_blocks.append((len(a), len(b), 0))
        self.assertEqual(expected_blocks, actual_blocks)

    def test_exhaustive_short_ledgers(self):
        for n in range(0, 6):
            for m in range(0, 6):
                for a in itertools.product("ab", repeat=n):
                    for b in itertools.product("ab", repeat=m):
                        self.assertSameAsLineMatcher(a, b)

    def test_repeated_sections(self):
        rng = random.Random(1234)
        for _ in range(2000):
            a = []
            while len(a) < rng.randint(0, 20):
                a += [rng.choice("abcd")] * rng.randint(1, 8)
            b = []
            while len(b) < rng.randint(0, 20):
                b += [rng.choice("abcd")] * rng.randint(1, 8)
            self.assertSameAsLineMatcher(a, b)

    def test_million_line_repeated_section_stays_small(self):
        def ledger_a():
            yield "HEAD\n"
            for _ in range(1_000_000 - 2):
                yield "FILL\n"
            yield "TAIL\n"

        def ledger_b():
            yield "HEAD\n"
            for _ in range(998_000):
                yield "FILL\n"
            yield "TAIL\n"

        tracemalloc.start()
        try:
            start = time.perf_counter()
            a = segmented.encode_runs(ledger_a())
            b = segmented.encode_runs(ledger_b())
            result = segmented.audit(a, b)
            elapsed = time.perf_counter() - start
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(2, len(result.blocks))
        self.assertEqual((0, 0, 998001), tuple(result.blocks[0].__dict__.values()))
        self.assertEqual((999999, 998001, 1), tuple(result.blocks[1].__dict__.values()))
        self.assertLess(peak, 72 * 1024 * 1024)
        self.assertLess(elapsed, 30)


class TestSegments(unittest.TestCase):
    def test_pair_set_is_exact_for_any_anchor_choice(self):
        rng = random.Random(7)
        for _ in range(3000):
            a = []
            while len(a) < rng.randint(1, 25):
                a += [rng.choice("abcd")] * rng.randint(1, 4)
            b = []
            while len(b) < rng.randint(1, 25):
                b += [rng.choice("abcd")] * rng.randint(1, 4)
            result = segmented.audit(a, b)
            anchors = [
                (block.a, block.b) for block in result.blocks
            ] + [(block.a_end, block.b_end) for block in result.blocks]
            anchors.append((len(a), len(b)))
            count = rng.randint(0, min(4, len(anchors)))
            chosen = sorted(rng.sample(anchors, count))
            handovers = [
                segmented.Handover(x, y, i)
                for i, (x, y) in enumerate(chosen)
            ]
            page = segmented.segments_from_handovers(
                handovers, len(a), len(b)
            )
            distributed = segmented.distribute(result, page)
            pairs = []
            for blocks in distributed:
                for block in blocks:
                    pairs.extend(block.pairs())
            self.assertEqual(result.as_pairs(), pairs)


class TestPlanning(unittest.TestCase):
    def test_brute_force_agreement(self):
        rng = random.Random(11)
        for _ in range(1500):
            n = rng.randint(2, 7)
            inner = sorted(
                {
                    rng.randint(1, n - 1)
                    for _ in range(rng.randint(0, min(3, n - 1)))
                }
            )
            cuts = sorted({0, n} | set(inner))
            segments = [
                segmented.Segment(cuts[i], cuts[i + 1], cuts[i], cuts[i + 1])
                for i in range(len(cuts) - 1)
            ]
            handovers = [
                segmented.Handover(c, c, rng.randint(0, 4))
                for c in cuts[1:-1]
            ]
            capacity = rng.randint(1, n)
            try:
                plan = segmented.plan_machines(
                    segments, capacity, handovers
                )
            except segmented.LimitExceeded:
                self.assertIsNone(
                    self._brute(segments, handovers, capacity)
                )
                continue
            self.assertEqual(
                self._brute(segments, handovers, capacity),
                (plan.machine_count, plan.used_handovers),
            )

    def _brute(self, segments, handovers, capacity):
        points = {}
        orders = {}
        for segment in segments:
            points[segment.a_start] = segment.b_start
            points[segment.a_end] = segment.b_end
        for handover in handovers:
            points[handover.a_line] = handover.b_line
            orders[handover.a_line] = handover.order
        xs = sorted(points)
        best = None
        for mask in range(1 << (len(xs) - 1)):
            chosen = sorted(
                {0}
                | {i for i in range(1, len(xs) - 1) if mask >> (i - 1) & 1}
                | {len(xs) - 1}
            )
            feasible = True
            for left, right in zip(chosen, chosen[1:]):
                weight = max(
                    xs[right] - xs[left],
                    points[xs[right]] - points[xs[left]],
                )
                if weight > capacity:
                    feasible = False
                    break
            if not feasible:
                continue
            used = tuple(
                orders[xs[index]]
                for index in chosen[1:-1]
                if xs[index] in orders
            )
            key = (len(chosen) - 1, used)
            if best is None or key < best:
                best = key
        return best

    def test_limit_reports_line_and_size(self):
        segments = [segmented.Segment(0, 2, 0, 2), segmented.Segment(2, 4, 2, 4)]
        with self.assertRaises(segmented.LimitExceeded) as caught:
            segmented.plan_machines(segments, 1)
        error = caught.exception
        self.assertEqual(1, error.limit)
        self.assertEqual(2, error.required)
        self.assertEqual(0, error.first_line)

    def test_candidates_prefer_fewer_then_earlier(self):
        segments = [
            segmented.Segment(0, 3, 0, 3),
            segmented.Segment(3, 6, 3, 6),
            segmented.Segment(6, 9, 6, 9),
        ]
        candidate_a = [segmented.Handover(3, 3, 0)]
        candidate_b = [segmented.Handover(6, 6, 1)]
        # Both candidates can combine two 3-line segments, so both need
        # two machines; the earlier approved candidate wins.
        plan = segmented.plan_candidates(
            [candidate_a, candidate_b], segments, 4
        )
        self.assertEqual(0, plan.candidate)
        self.assertEqual(2, plan.machine_count)

        plan = segmented.plan_candidates(
            [candidate_b, candidate_a], segments, 4
        )
        self.assertEqual(0, plan.candidate)

        # Candidate A alone cannot combine the first two segments (it
        # can only cut at line 3), so it needs three machines.  Candidate
        # B can cut at line 6 and needs two; fewer machines wins.
        plan = segmented.plan_candidates(
            [candidate_a, candidate_b], segments, 3
        )
        self.assertEqual(1, plan.candidate)
        self.assertEqual(2, plan.machine_count)


class TestVerification(unittest.TestCase):
    def test_plan_reproduces_pairs(self):
        a = ["a", "b", "b", "c", "d", "e"]
        b = ["a", "b", "c", "b", "d", "x"]
        result = segmented.audit(a, b)
        plan = segmented.plan_machines(
            segmented.segments_from_handovers([], len(a), len(b)),
            4,
            [segmented.Handover(2, 2, 0), segmented.Handover(4, 4, 1)],
        )
        segmented.verify_plan(plan, result)

    def test_missing_pair_is_reported(self):
        result = segmented.audit(["a", "b", "c"], ["a", "b", "c"])
        plan = segmented.MachinePlan(
            chunks=[
                segmented.Segment(0, 1, 0, 1),
                segmented.Segment(1, 2, 2, 3),
            ]
        )
        with self.assertRaises(segmented.AuditMismatch) as caught:
            segmented.verify_plan(plan, result)
        self.assertIsNotNone(caught.exception.first_line)


class TestSignedPlan(unittest.TestCase):
    def setUp(self):
        self.plan = segmented.plan_machines(
            [
                segmented.Segment(0, 2, 0, 2),
                segmented.Segment(2, 4, 2, 4),
                segmented.Segment(4, 6, 4, 6),
            ],
            4,
            [segmented.Handover(2, 2, 1), segmented.Handover(4, 4, 2)],
        )

    def test_round_trip_without_key(self):
        data = segmented.SignedPlan(self.plan).to_bytes()
        self.assertEqual(self.plan, segmented.read_signed_plan(data))

    def test_tampering_is_detected(self):
        data = segmented.SignedPlan(self.plan).to_bytes()
        tampered = data.replace(b"[0,2,0,2]", b"[0,9,0,9]", 1)
        self.assertNotEqual(data, tampered)
        with self.assertRaises(segmented.SignatureError):
            segmented.read_signed_plan(tampered)

    def test_keyed_requires_key(self):
        key = b"secret"
        data = segmented.SignedPlan(self.plan).to_bytes(key)
        self.assertEqual(
            self.plan, segmented.read_signed_plan(data, key)
        )
        with self.assertRaises(segmented.SignatureError):
            segmented.read_signed_plan(data)
        with self.assertRaises(segmented.SignatureError):
            segmented.read_signed_plan(data, b"wrong")

    def test_read_back_does_not_need_the_ledgers(self):
        data = segmented.SignedPlan(self.plan).to_bytes()
        # No auditor, no ledgers: the stored assignment is self contained.
        self.assertEqual(self.plan, segmented.read_signed_plan(data))


class TestLocalAdjustment(unittest.TestCase):
    def test_local_is_cheaper_than_full_rechecks(self):
        rng = random.Random(2)
        base = []
        while len(base) < 8000:
            base += [f"L{rng.randint(0, 3000)}\n"] * rng.randint(1, 3)
        a = base
        b = list(a)
        for _ in range(200):
            op = rng.randrange(3)
            index = rng.randrange(len(b))
            if op == 0 and len(b) > 1:
                b.pop(index)
            elif op == 1:
                b.insert(index, f"NEW{rng.randint(0, 10**9)}\n")
            elif index < len(b) - 1:
                b[index + 1] = f"CHG{rng.randint(0, 10**9)}\n"
        auditor = segmented.SegmentedAuditor(a, b)
        anchors = [(block.a, block.b) for block in auditor.result.blocks]
        sets = []
        high = min(len(anchors), 80)
        low = min(10, high)
        for _ in range(10):
            chosen = sorted(rng.sample(anchors, rng.randint(low, high)))
            sets.append(
                [
                    segmented.Handover(x, y, i)
                    for i, (x, y) in enumerate(chosen)
                ]
            )
        start = time.perf_counter()
        for handovers in sets:
            auditor.redistribute(handovers)
        local = time.perf_counter() - start
        start = time.perf_counter()
        for _ in range(10):
            auditor.full_recheck()
        full = time.perf_counter() - start
        self.assertLess(local, full / 2)


class TestOutcomes(unittest.TestCase):
    def test_empty_is_distinct_from_failure(self):
        result = segmented.audit(["a"], ["b"])
        self.assertTrue(result.empty)
        self.assertEqual(0, result.pair_count)
        self.assertIsNone(result.first_pair)

    def test_failure_is_raised(self):
        with self.assertRaises(segmented.AuditFailure):
            segmented.audit(["a", "b"], ["b", "a"], maxrecursion=0)

    def test_recursion_limit_matches_reference(self):
        rng = random.Random(3)
        for _ in range(2000):
            a = [rng.choice("ab") for _ in range(rng.randint(0, 9))]
            b = [rng.choice("ab") for _ in range(rng.randint(0, 9))]
            limit = rng.choice([0, 1, 2, 3, 10])
            try:
                expected = reference_pairs(a, b, limit)
            except segmented.AuditFailure:
                with self.assertRaises(segmented.AuditFailure):
                    segmented.audit(a, b, maxrecursion=limit)
                continue
            self.assertEqual(
                expected, segmented.audit(a, b, maxrecursion=limit).as_pairs()
            )


if __name__ == "__main__":
    unittest.main()
