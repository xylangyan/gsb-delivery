import json
import os
import random
import tempfile
import unittest

from pyrad.metering import (
    INPUT,
    OUTPUT,
    FacilityWitness,
    INFEASIBLE,
    MeteringArchive,
    OPTIMAL,
    PENDING,
    Reading,
    Segment,
    UNBOUNDED,
    _StreamGraph,
)


def reading(record_id, low, direction=INPUT, high=None, order=0, **kwargs):
    return Reading(
        record_id=record_id,
        device="nas",
        session="session",
        direction=direction,
        low=low,
        high=high,
        order=order,
        **kwargs,
    )


class ReadingTests(unittest.TestCase):
    def testRejectsLowOutsideCounterWidth(self):
        with self.assertRaises(ValueError):
            reading("bad", 256, counter_width=8)

    def testRejectsNegativeWidthAndHigh(self):
        with self.assertRaises(ValueError):
            reading("bad", 1, counter_width=0)
        with self.assertRaises(ValueError):
            reading("bad", 1, high=-1)

    def testFullValueCombinesHighAndLow(self):
        self.assertEqual(
            reading("r", 5, high=1).value, 2**32 + 5
        )
        self.assertIsNone(reading("r", 5).value)


class SegmentTests(unittest.TestCase):
    def testExactGrowthFromFullCountersAcrossGigawordWrap(self):
        archive = MeteringArchive()
        archive.add_reading(
            reading("a", 2**32 - 10, high=0, order=0)
        )
        archive.add_reading(reading("b", 5, high=1, order=1))
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 1000)
        )
        report = archive.report()
        self.assertEqual(report.status, OPTIMAL)
        result = report.segments[0]
        self.assertEqual(result.min_growth, 15)
        self.assertEqual(result.max_growth, 15)

    def testExactGrowthExceedingSignedMaximumConflicts(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 10, high=0, order=0))
        archive.add_reading(reading("b", 20, high=1, order=1))
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 100)
        )
        report = archive.report()
        self.assertEqual(report.status, INFEASIBLE)
        self.assertFalse(report.segments[0].feasible)
        self.assertEqual(
            report.conflicts[0].kind, "signed-maximum-exceeded"
        )

    def testLowOnlyWrapGivesModularMinimumAndSignedMaximum(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 250, counter_width=8, order=0))
        archive.add_reading(reading("b", 10, counter_width=8, order=1))
        archive.add_segment(
            Segment("wrap", "nas", "session", INPUT, "a", "b", 100)
        )
        result = archive.report().segments[0]
        self.assertEqual(result.min_growth, 16)
        self.assertEqual(result.max_growth, 100)
        self.assertTrue(result.bounded)

    def testLowOnlyWithoutMaximumStaysUnbounded(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 250, counter_width=8, order=0))
        archive.add_reading(reading("b", 10, counter_width=8, order=1))
        archive.add_segment(
            Segment("wrap", "nas", "session", INPUT, "a", "b")
        )
        report = archive.report()
        self.assertEqual(report.status, UNBOUNDED)
        self.assertFalse(report.bounded)
        result = report.segments[0]
        self.assertEqual(result.min_growth, 16)
        self.assertIsNone(result.max_growth)
        self.assertEqual(result.reasons, ("no-finite-upper-bound",))

    def testCounterWidthMismatchConflicts(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 250, counter_width=8, order=0))
        archive.add_reading(reading("b", 10, counter_width=16, order=1))
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 100)
        )
        report = archive.report()
        self.assertEqual(report.status, INFEASIBLE)
        self.assertEqual(report.conflicts[0].kind, "counter-width-mismatch")


class PacketEventTests(unittest.TestCase):
    def testRetransmitIsDetectedAndSupportsTrueZero(self):
        archive = MeteringArchive()
        for order, record_id in enumerate(("a", "b", "c")):
            archive.add_reading(
                reading(record_id, 7, high=1, order=order)
            )
        archive.add_segment(
            Segment("z", "nas", "session", INPUT, "a", "c", 10)
        )
        report = archive.report()
        self.assertEqual(
            report.retransmits, (("a", "b"), ("b", "c"))
        )
        self.assertEqual(report.zero_growth, ("z",))
        self.assertEqual(report.segments[0].min_growth, 0)

    def testGenerationBreakIsPendingNotGrowth(self):
        archive = MeteringArchive()
        archive.add_reading(
            reading("a", 100, generation=0, order=0)
        )
        archive.add_reading(
            reading("b", 5, generation=1, order=1)
        )
        archive.add_segment(
            Segment("handover", "nas", "session", INPUT, "a", "b", 1000)
        )
        report = archive.report()
        self.assertEqual(report.status, PENDING)
        self.assertFalse(report.segments[0].feasible)
        self.assertEqual(
            report.segments[0].reasons, ("generation-change",)
        )
        self.assertEqual(
            report.generation_breaks, (("a", "b", 0, 1),)
        )
        self.assertEqual(report.conflicts[0].kind, "generation-change")

    def testGenerationBreakInsideSpanIsPending(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 10, generation=0, order=0))
        archive.add_reading(reading("b", 20, generation=0, order=1))
        archive.add_reading(reading("c", 2, generation=1, order=2))
        archive.add_reading(reading("d", 8, generation=1, order=3))
        archive.add_segment(
            Segment("across", "nas", "session", INPUT, "a", "d", 1000)
        )
        report = archive.report()
        self.assertEqual(report.status, PENDING)
        self.assertEqual(
            report.segments[0].reasons, ("generation-change",)
        )
        self.assertEqual(
            report.conflicts[0].record_ids, ("b", "c")
        )

    def testFullCounterDecreaseConflicts(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 100, high=2, order=0))
        archive.add_reading(reading("b", 5, high=2, order=1))
        archive.add_segment(
            Segment("dec", "nas", "session", INPUT, "a", "b")
        )
        report = archive.report()
        self.assertEqual(report.status, INFEASIBLE)
        self.assertEqual(report.conflicts[0].kind, "counter-decrease")

    def testMissingRecordIsPending(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 1, order=0))
        archive.add_segment(
            Segment("m", "nas", "session", INPUT, "a", "ghost", 10)
        )
        report = archive.report()
        self.assertEqual(report.status, PENDING)
        self.assertEqual(report.missing_records, ("ghost",))
        self.assertEqual(
            report.segments[0].reasons, ("missing-record",)
        )


class WitnessTests(unittest.TestCase):
    def _twoWrappableSegments(self):
        archive = MeteringArchive()
        for order, (record_id, low) in enumerate(
            (("a", 250), ("b", 10), ("c", 20))
        ):
            archive.add_reading(
                reading(record_id, low, counter_width=8, order=order)
            )
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 100)
        )
        archive.add_segment(
            Segment("s2", "nas", "session", INPUT, "b", "c", 100)
        )
        return archive

    def testSeparatelyWrappableSegmentsHaveNoCommonGrowth(self):
        archive = self._twoWrappableSegments()
        archive.add_witness(
            FacilityWitness(
                "paper", "nas", "session", INPUT, "a", "c", 0, 20
            )
        )
        report = archive.report()
        self.assertEqual(report.status, INFEASIBLE)
        conflict = report.conflicts[-1]
        self.assertEqual(conflict.kind, "no-common-growth")
        self.assertIn("segment:s1", conflict.origins)
        self.assertIn("segment:s2", conflict.origins)
        self.assertIn("witness:paper", conflict.origins)
        self.assertEqual(set(report.conflicts[-1].record_ids), {"a", "b", "c"})
        credential = report.endpoint_credentials[0]
        self.assertFalse(credential.feasible)
        self.assertEqual(credential.reasons, ("conflict",))

    def testOverlappingWitnessesTightenTheCommonBounds(self):
        archive = MeteringArchive()
        for order, (record_id, low) in enumerate(
            (("a", 0), ("b", 5), ("c", 9))
        ):
            archive.add_reading(
                reading(record_id, low, counter_width=8, order=order)
            )
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 100)
        )
        archive.add_segment(
            Segment("s2", "nas", "session", INPUT, "b", "c", 100)
        )
        archive.add_witness(
            FacilityWitness(
                "w1", "nas", "session", INPUT, "a", "c", 10, 10
            )
        )
        report = archive.report()
        self.assertEqual(report.status, OPTIMAL)
        results = {item.segment_id: item for item in report.segments}
        self.assertEqual(results["s1"].min_growth, 5)
        self.assertEqual(results["s1"].max_growth, 6)
        self.assertEqual(results["s2"].min_growth, 4)
        self.assertEqual(results["s2"].max_growth, 5)
        for credential in report.endpoint_credentials:
            self.assertTrue(credential.feasible)
            self.assertTrue(credential.bounded)
            self.assertEqual(credential.value, 10)
            self.assertEqual(
                sum(credential.assignment.values()), 10
            )
            for segment_id, value in credential.assignment.items():
                result = results[segment_id]
                self.assertGreaterEqual(value, result.min_growth)
                self.assertLessEqual(value, result.max_growth)

    def testWitnessWithoutUpperBoundLeavesOpenUpperCredential(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 0, counter_width=8, order=0))
        archive.add_reading(reading("b", 5, counter_width=8, order=1))
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b")
        )
        archive.add_witness(
            FacilityWitness(
                "open", "nas", "session", INPUT, "a", "b", 5, None
            )
        )
        report = archive.report()
        self.assertEqual(report.status, UNBOUNDED)
        lower, upper = report.endpoint_credentials
        self.assertEqual(lower.endpoint, "lower")
        self.assertEqual(lower.value, 5)
        self.assertTrue(lower.bounded)
        self.assertEqual(upper.endpoint, "upper")
        self.assertIsNone(upper.value)
        self.assertFalse(upper.bounded)
        self.assertTrue(upper.feasible)

    def testIntervalListsOnlyCoveringWitnesses(self):
        archive = MeteringArchive()
        for order, (record_id, low) in enumerate(
            (("a", 0), ("b", 5), ("c", 9))
        ):
            archive.add_reading(
                reading(record_id, low, counter_width=8, order=order)
            )
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 100)
        )
        archive.add_segment(
            Segment("s2", "nas", "session", INPUT, "b", "c", 100)
        )
        archive.add_witness(
            FacilityWitness("wide", "nas", "session", INPUT, "a", "c", 0, 100)
        )
        archive.add_witness(
            FacilityWitness("tail", "nas", "session", INPUT, "b", "c", 0, 100)
        )
        results = {
            item.segment_id: item for item in archive.report().segments
        }
        self.assertEqual(results["s1"].witness_ids, ("wide",))
        self.assertEqual(results["s2"].witness_ids, ("tail", "wide"))

    def testWitnessRejectsInvertedBounds(self):
        with self.assertRaises(ValueError):
            FacilityWitness(
                "bad", "nas", "session", INPUT, "a", "b", 10, 9
            )


class StreamSeparationTests(unittest.TestCase):
    def testDirectionsAreSolvedIndependently(self):
        archive = MeteringArchive()
        archive.add_reading(
            reading("in-a", 250, INPUT, counter_width=8, order=0)
        )
        archive.add_reading(
            reading("in-b", 10, INPUT, counter_width=8, order=1)
        )
        archive.add_reading(
            reading("out-a", 3, OUTPUT, counter_width=8, order=0)
        )
        archive.add_reading(
            reading("out-b", 4, OUTPUT, counter_width=8, order=1)
        )
        archive.add_segment(
            Segment("in", "nas", "session", INPUT, "in-a", "in-b", 100)
        )
        archive.add_segment(
            Segment("out", "nas", "session", OUTPUT, "out-a", "out-b", 100)
        )
        archive.add_witness(
            FacilityWitness(
                "paper-in", "nas", "session", INPUT,
                "in-a", "in-b", 0, 16,
            )
        )
        report = archive.report()
        self.assertEqual(report.status, OPTIMAL)
        results = {item.segment_id: item for item in report.segments}
        self.assertEqual(results["in"].max_growth, 16)
        self.assertEqual(results["out"].max_growth, 100)


class VersioningTests(unittest.TestCase):
    def _archive(self):
        archive = MeteringArchive()
        archive.add_reading(
            reading("a", 250, counter_width=8, order=0, version=1)
        )
        archive.add_reading(
            reading("b", 10, counter_width=8, order=1, version=1)
        )
        archive.add_segment(
            Segment(
                "wrap", "nas", "session", INPUT, "a", "b",
                max_growth=None, version=1,
            )
        )
        return archive

    def testSignedListReopensAtEarlierVersion(self):
        archive = self._archive()
        first = archive.report(1)
        self.assertEqual(first.status, UNBOUNDED)
        archive.add_witness(
            FacilityWitness(
                "paper", "nas", "session", INPUT, "a", "b",
                16, 16, version=2,
            )
        )
        reopened = archive.report(1)
        self.assertIs(reopened, first)
        self.assertEqual(reopened.status, UNBOUNDED)
        self.assertEqual(archive.report(2).status, OPTIMAL)

    def testLateMaterialOnlyTouchesConnectedStream(self):
        archive = self._archive()
        archive.add_reading(
            reading("other-a", 1, OUTPUT, order=0, version=1)
        )
        archive.add_reading(
            reading("other-b", 2, OUTPUT, order=1, version=1)
        )
        archive.add_segment(
            Segment(
                "other", "nas", "session", OUTPUT,
                "other-a", "other-b", 100, version=1,
            )
        )
        before = archive.report(1)
        archive.add_witness(
            FacilityWitness(
                "paper", "nas", "session", INPUT, "a", "b",
                16, 16, version=2,
            )
        )
        after = archive.report(2)
        before_other = next(
            item for item in before.segments if item.segment_id == "other"
        )
        after_other = next(
            item for item in after.segments if item.segment_id == "other"
        )
        self.assertEqual(before_other, after_other)


class DifferenceConstraintTests(unittest.TestCase):
    def _random_graph(self, rng):
        node_count = rng.randint(2, 3)
        graph = _StreamGraph(("nas", "session", INPUT), node_count)
        edge_count = rng.randint(1, node_count * 2)
        for index in range(edge_count):
            u = rng.randrange(node_count)
            v = rng.randrange(node_count)
            if u == v:
                continue
            weight = rng.randint(-8, 8)
            origin = ("edge", index, u, v)
            if rng.choice((True, False)):
                graph.add_lower(u, v, weight, origin)
            else:
                graph.add_upper(u, v, weight, origin)
        # Pin every node to a finite window off node 0 so every difference has
        # both a lower and an upper bound, matching the enumeration box.
        for node in range(1, node_count):
            graph.add_lower(0, node, -20, ("bound-lower", node))
            graph.add_upper(0, node, 20, ("bound-upper", node))
        return graph

    def _feasible_labelings(self, graph, bound=20):
        node_count = len(graph.nodes)

        def generate(position, labels):
            if position == node_count:
                for u, v, weight, _ in graph.edges:
                    if labels[v] - labels[u] < weight:
                        return
                yield tuple(labels)
                return
            for value in range(-bound, bound + 1):
                labels[position] = value
                yield from generate(position + 1, labels)

        labels = [0] * node_count
        yield from generate(1, labels)

    def testBellmanFordMatchesExhaustiveEnumeration(self):
        rng = random.Random(4242)
        for _ in range(120):
            graph = self._random_graph(rng)
            solutions = list(self._feasible_labelings(graph))
            failure = graph.check_feasibility()
            if not solutions:
                self.assertIsNotNone(failure)
                continue
            self.assertIsNone(failure)
            for source in graph.nodes:
                distances = graph.longest_paths(source)
                for target in graph.nodes:
                    reverse = graph.longest_paths(target)
                    differences = [
                        labels[target] - labels[source]
                        for labels in solutions
                    ]
                    self.assertIsNotNone(distances[target])
                    self.assertIsNotNone(reverse[source])
                    self.assertEqual(
                        distances[target], min(differences)
                    )
                    self.assertEqual(
                        -reverse[source], max(differences)
                    )
                    if target == source:
                        continue
                    labels = graph.labels_for_equality(
                        source, target, distances[target]
                    )
                    for u, v, weight, _ in graph.edges:
                        self.assertGreaterEqual(
                            labels[v] - labels[u], weight
                        )
                    self.assertEqual(
                        labels[target] - labels[source],
                        distances[target],
                    )


class PersistenceTests(unittest.TestCase):
    def testReportSavesAsSortedJson(self):
        archive = MeteringArchive()
        archive.add_reading(reading("a", 1, order=0))
        archive.add_reading(reading("b", 4, order=1))
        archive.add_segment(
            Segment("s1", "nas", "session", INPUT, "a", "b", 10)
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "report.json")
            archive.save_report(path)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["status"], OPTIMAL)
        self.assertEqual(payload["segments"][0]["min_growth"], 3)


if __name__ == "__main__":
    unittest.main()
