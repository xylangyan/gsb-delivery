"""Tests for ebmlite.fragments (sparse, resumable fragmented EBML scanning)."""

import io
import json
import os
import tempfile
import tracemalloc
import unittest
import zipfile

from ebmlite import core
from ebmlite import fragments
from ebmlite.encoding import encodeId, encodeSize


# ==============================================================================
# Synthetic EBML builders
# ==============================================================================

def el(eid, payload, unknown=False, sizeLength=None):
    """ Build an EBML element.  `unknown=True` writes an all-ones size. """
    size = None if unknown else len(payload)
    return encodeId(eid) + encodeSize(size, sizeLength) + payload


SEG = 0x18538067
CLUSTER = 0x1F43B675
TIMECODE = 0xE7
SIMPLEBLOCK = 0xA3
INFO = 0x1549A966
TIMECODE_SCALE = 0x2AD7B1
DURATION = 0x4489
VOID = 0xEC


def uintEl(eid, value, sizeLength=None):
    # Minimal big-endian unsigned payload.
    n = max(1, (value.bit_length() + 7) // 8)
    payload = value.to_bytes(n, 'big')
    return encodeId(eid) + encodeSize(len(payload), sizeLength) + payload


def buildDoc(unknownSegment=True, tail=True):
    """ A synthetic matroska document.

        Segment (optionally unknown length)
          Info (finite) [TimecodeScale, Duration]
          Cluster 1 [Timecode, SimpleBlock]
          Cluster 2 [Timecode, SimpleBlock]
        A second, finite Segment at root level proves the end of the first
        unknown Segment. (A trailing Void would not: globals are valid children
        of any master.)
    """
    info = el(INFO, uintEl(TIMECODE_SCALE, 1) + el(DURATION, b'\x40\x59\x00\x00\x00\x00\x00\x00'))
    block1 = el(SIMPLEBLOCK, b'\x81\x00\x00\x00' + b'blockdata')
    block2 = el(SIMPLEBLOCK, b'\x81\x00\x00\x00' + b'moreblockdata' * 40)
    c1 = el(CLUSTER, uintEl(TIMECODE, 0) + block1)
    c2 = el(CLUSTER, uintEl(TIMECODE, 100) + block2)
    payload = info + c1 + c2
    if unknownSegment:
        segment = el(SEG, payload, unknown=True)
    else:
        segment = el(SEG, payload)
    # A second (finite) Segment at root level is not a valid child of the
    # first Segment, so it proves the first Segment's end.
    second = el(SEG, uintEl(TIMECODE, 2000)) if tail else b''
    return segment + second


class FragmentsTestCase(unittest.TestCase):

    maxDiff = None

    def setUp(self):
        self.schema = core.loadSchema('matroska.xml')

    def doc(self, data, **kwargs):
        return fragments.FragmentedDocument(self.schema, [fragments.Fragment(data, 0)], **kwargs)

    def rootRecords(self, doc):
        return [r for r in doc.scan(levels=0)]

    def assertNoDupes(self, items):
        keys = [i.key for i in items]
        self.assertEqual(len(keys), len(set(keys)))


class TestSparseStore(FragmentsTestCase):

    def testContiguousCoverage(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'abcdefghij', 0, 4),
            fragments.Fragment(b'klmnop', 4, 6),
        ])
        self.assertEqual(store.extents, [fragments.ByteRange(0, 10)])
        self.assertEqual(store.gaps, [])
        self.assertEqual(store.progress, 10)

    def testHoleProgressNeverJumps(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'aaaa', 0, 4),
            fragments.Fragment(b'cccccccc', 8, 8),
        ])
        self.assertEqual(store.gaps, [fragments.ByteRange(4, 8)])
        self.assertEqual(store.progress, 4)
        self.assertEqual(store.end, 16)

    def testOverlapIdenticalAndConflicting(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'abcd', 0, 4, name='old'),
            fragments.Fragment(b'XYcd', 2, 2, name='new'),
        ])
        self.assertEqual(len(store.conflicts), 1)
        conflict = store.conflicts[0]
        self.assertEqual(conflict.range, fragments.ByteRange(2, 4))
        self.assertFalse(conflict.identical)
        self.assertEqual(conflict.chosen.name, 'new')
        self.assertEqual(store.readExact(0, 4), b'abXY')

    def testOverlapPriorityWins(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'abcd', 0, 4, name='new', priority=1),
            fragments.Fragment(b'WXYZ', 0, 4, name='old', priority=5),
        ])
        self.assertEqual(store.readExact(0, 4), b'WXYZ')
        self.assertTrue(store.conflicts[0].chosen.name == 'old')

    def testReadStopsAtHole(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'abcd', 0, 4),
            fragments.Fragment(b'efgh', 8, 4),
        ])
        self.assertEqual(store.read(0, 12), b'abcd')
        with self.assertRaises(fragments.IncompleteDataError):
            store.readExact(0, 12)

    def testMissingRanges(self):
        store = fragments.FragmentSet([
            fragments.Fragment(b'abcd', 0, 4),
            fragments.Fragment(b'efgh', 8, 4),
        ])
        self.assertEqual(store.missing(0, 12),
                         [fragments.ByteRange(4, 8)])


class TestHeaderAndScans(FragmentsTestCase):

    def testFullScanMatchesDocument(self):
        data = buildDoc(unknownSegment=False)
        plain = self.schema.loads(data)
        doc = self.doc(data)
        self.assertEqual(len(list(plain)), len(list(doc.scan(levels=0))))
        records = list(doc.scan())
        delivered = [r for r in records if r.delivered]
        self.assertNoDupes([fragments.Delivery(r.offset, r.end, r.id, r.name)
                            for r in delivered])

    def testUnknownSegmentEndProvenBySibling(self):
        data = buildDoc(unknownSegment=True)
        doc = self.doc(data)
        roots = self.rootRecords(doc)
        self.assertEqual(roots[0].name, 'Segment')
        self.assertIsNotNone(roots[0].end)
        self.assertTrue(roots[0].delivered)
        # The unknown group must stop before the trailing sibling.
        self.assertEqual(roots[0].end, len(data) - 9)
        self.assertEqual(roots[1].name, 'Segment')

    def testUnknownSegmentNotClosedAtFragmentEdge(self):
        """ The central regression: a fragment edge is not a group edge. """
        data = buildDoc(unknownSegment=True)
        # Cut inside the unknown Segment, with no following sibling.
        cut = len(data) - 20
        doc = self.doc(data[:cut])
        roots = self.rootRecords(doc)
        segment = roots[0]
        self.assertTrue(segment.unresolved, segment)
        self.assertIsNone(segment.end)
        self.assertFalse(segment.delivered)
        # Intact leading children still have independent proofs.
        records = list(doc.scan())
        segment = next(r for r in records if r.level == 0)
        children = [r for r in records if r.parent is segment and r.delivered]
        self.assertTrue(children)
        self.assertEqual(segment.offset, 0)
        self.assertIn(segment.offset, doc.pendingBoundaries)

    def testProgressStopsAtHole(self):
        data = buildDoc(unknownSegment=False)
        holeStart = len(data) // 2
        holeEnd = holeStart + 16
        frags = [
            fragments.Fragment(data[:holeStart], 0, name='a'),
            fragments.Fragment(data[holeEnd:], holeEnd, name='b'),
        ]
        doc = fragments.FragmentedDocument(self.schema, frags)
        self.assertEqual(doc.progress, holeStart)
        self.assertEqual(doc.gaps, [fragments.ByteRange(holeStart, holeEnd)])
        # Root progress must not jump to the end of the second fragment.
        self.assertLess(doc.progress, doc.fragments.end)

    def testAnchorResumesAfterHole(self):
        data = buildDoc(unknownSegment=False)
        holeStart = len(data) // 2
        holeEnd = holeStart + 16
        # The hole is inside the first Segment's Cluster payload; the second
        # Segment at len(data)-8 is independently proved and can be scanned.
        second = len(data) - 9
        frags = [
            fragments.Fragment(data[:holeStart], 0, name='a', anchors=(0,)),
            fragments.Fragment(data[holeEnd:second], holeEnd, name='b'),
            fragments.Fragment(data[second:], second, name='c', anchors=(second,)),
        ]
        doc = fragments.FragmentedDocument(self.schema, frags)
        roots = self.rootRecords(doc)
        self.assertEqual(len(roots), 2)
        self.assertFalse(roots[0].complete)
        self.assertTrue(roots[1].delivered)
        self.assertTrue(doc.progress <= holeStart)

    def testMissingHeaderDoesNotInventElement(self):
        data = buildDoc(unknownSegment=False)
        # Cut immediately after an element ID byte (no size descriptor).
        store = fragments.FragmentSet([fragments.Fragment(data[:3], 0)])
        doc = fragments.FragmentedDocument(self.schema, store)
        records = list(doc.scan())
        self.assertEqual(records, [])

    def testFinalEndDetectsDeclaredTruncation(self):
        data = buildDoc(unknownSegment=False)
        # A final fragment shorter than the declared segment: the segment's
        # declared end is provably truncated.
        cut = len(data) - 50
        doc = self.doc(data[:cut], strict=False)
        doc.fragments.add(fragments.Fragment(b'', cut, 0, final=True))
        self.assertEqual(doc.fragments.finalEnd, cut)
        roots = self.rootRecords(doc)
        self.assertTrue(roots[0].truncated)
        self.assertFalse(roots[0].delivered)

    def testStrictTruncationRaises(self):
        data = buildDoc(unknownSegment=False)
        cut = len(data) - 50
        doc = fragments.FragmentedDocument(
            self.schema,
            [fragments.Fragment(data[:cut], 0),
             fragments.Fragment(b'', cut, 0, final=True)],
            strict=True)
        with self.assertRaises(fragments.TruncatedElementError):
            list(doc.scan())

    def testLegalCrossFragmentElement(self):
        """ An element spanning two adjacent fragments is legal, not truncated.
        """
        data = buildDoc(unknownSegment=False)
        split = len(data) - 3
        doc = fragments.FragmentedDocument(self.schema, [
            fragments.Fragment(data[:split], 0, name='a'),
            fragments.Fragment(data[split:], split, name='b'),
        ])
        roots = self.rootRecords(doc)
        self.assertTrue(roots[0].delivered)
        self.assertEqual(roots[0].end, len(data) - 9)

    def testProgressMeasuredFromZero(self):
        """ Progress is the contiguous prefix of the document, not the first
        covered run.
        """
        data = buildDoc(unknownSegment=False)
        doc = fragments.FragmentedDocument(self.schema, [
            fragments.Fragment(data[100:], 100, name='late', anchors=(100,)),
        ])
        self.assertEqual(doc.progress, 0)
        roots = self.rootRecords(doc)
        # Scanning starts at the proved anchor, not at unverified context.
        self.assertEqual(roots[0].offset, 100)

    def testTruncatedFirstRootIsPending(self):
        data = buildDoc(unknownSegment=False)
        doc = self.doc(data[:30])
        roots = self.rootRecords(doc)
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].delivered)
        self.assertEqual(doc.progress, 30)


class TestRestartAndDelivery(FragmentsTestCase):

    def testDeliveriesUniqueAcrossRescan(self):
        data = buildDoc(unknownSegment=False)
        doc = self.doc(data)
        first = list(doc.deliveries())
        self.assertTrue(first)
        second = list(doc.deliveries())
        self.assertEqual(second, [])
        self.assertEqual(len(first), len(set(d.key for d in first)))

    def testPendingBoundaryClearedWhenProved(self):
        data = buildDoc(unknownSegment=True)
        holeStart = len(data) - 6
        holeEnd = len(data) - 3
        doc = fragments.FragmentedDocument(self.schema, [
            fragments.Fragment(data[:holeStart], 0, name='a', anchors=(0,)),
            fragments.Fragment(data[holeEnd:], holeEnd, name='b'),
        ])
        roots = self.rootRecords(doc)
        self.assertTrue(roots[0].unresolved)
        self.assertIn(roots[0].offset, doc.pendingBoundaries)

        # A complete copy resolves the group. Its boundary is no longer pending.
        doc2 = fragments.FragmentedDocument(self.schema,
                                            [fragments.Fragment(data, 0, priority=1)])
        roots2 = self.rootRecords(doc2)
        self.assertNotIn(roots2[0].offset, doc2.pendingBoundaries)
        self.assertTrue(roots2[0].delivered)

    def testRootGlobalsAreValid(self):
        """ Globals may appear at root level, but do not close a group. """
        schema = core.loadSchema('mide_ide.xml')
        data = open('./tests/SSX46714-doesnot.IDE', 'rb').read()
        doc = fragments.FragmentedDocument(schema, [fragments.Fragment(data, 0)])
        roots = self.rootRecords(doc)
        names = {r.name for r in roots}
        self.assertIn('ElementTag', names)
        self.assertIn('Sync', names)
        self.assertIn('Attribute', names)
        self.assertEqual(len(roots), 156)

    def testSavedStateRestoresDeliveries(self):
        data = buildDoc(unknownSegment=False)
        doc = self.doc(data)
        delivered = list(doc.deliveries())
        state = doc.stateObject()

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'state.json')
            state.save(path)
            loaded = fragments.ScanState.load(path)
            self.assertEqual([d.key for d in loaded.deliveries],
                             [d.key for d in delivered])
            self.assertEqual(loaded.progress, len(data))

            resumed = fragments.FragmentedDocument(self.schema, [fragments.Fragment(data, 0)],
                                                   state=loaded)
            again = list(resumed.deliveries())
            self.assertEqual(again, [])
            self.assertEqual(resumed.progress, len(data))

    def testCompletionAfterHoleBackfill(self):
        """ Reopening after the missing piece arrives yields the group end and
        all deliveries, once. """
        data = buildDoc(unknownSegment=True)
        # Hole inside the *second* Segment, so the first unknown-length group's
        # boundary cannot be proved while the hole exists.
        holeStart = len(data) - 6
        holeEnd = len(data) - 3
        part1 = fragments.Fragment(data[:holeStart], 0, name='a', anchors=(0,))
        part2 = fragments.Fragment(data[holeEnd:], holeEnd, name='b')

        doc = fragments.FragmentedDocument(self.schema, [part1, part2])
        roots = self.rootRecords(doc)
        self.assertTrue(roots[0].unresolved)
        before = list(doc.deliveries())
        state = doc.stateObject()

        # Backfill with the complete original data (overlaps both pieces).
        full = fragments.Fragment(data, 0, name='backfill', anchors=(0,), priority=1)
        doc2 = fragments.FragmentedDocument(self.schema, [part1, part2, full], state=state)
        roots2 = self.rootRecords(doc2)
        self.assertIsNotNone(roots2[0].end)
        self.assertTrue(roots2[0].delivered)
        # Prior deliveries are not repeated; only the newly provable ones appear.
        after = list(doc2.deliveries())
        allDelivered = list(doc2.deliveries())
        self.assertTrue(all(d.key not in set(x.key for x in before) for d in after))
        self.assertTrue(len(before) + len(after) > 0)

        # A third run yields nothing new at all.
        doc3 = fragments.FragmentedDocument(self.schema, [part1, part2, full],
                                            state=doc2.stateObject())
        self.assertEqual(list(doc3.deliveries()), [])

    def testOverlapConflictRecorded(self):
        data = buildDoc(unknownSegment=False)
        corrupt = bytearray(data)
        corrupt[40] ^= 0xFF
        store = fragments.FragmentSet([
            fragments.Fragment(data, 0, name='original'),
            fragments.Fragment(bytes(corrupt), 0, name='replacement', priority=1),
        ])
        self.assertTrue(store.conflicts)
        self.assertTrue(all(c.chosen.name == 'replacement' for c in store.conflicts))
        self.assertFalse(any(c.identical for c in store.conflicts if c.range.start == 40))


class TestMemoryBounds(FragmentsTestCase):

    def testCacheIsBounded(self):
        data = buildDoc(unknownSegment=False)
        reader = fragments.SparseReader(
            fragments.FragmentSet([fragments.Fragment(data, 0)]),
            cacheSize=1024, chunkSize=64)
        for i in range(0, len(data), 32):
            reader.seek(i)
            reader.read(16)
        self.assertLessEqual(reader._cacheBytes, 1024)
        self.assertLessEqual(sum(len(v) for v in reader._cache.values()), 1024)

    def testScanMemoryBounded(self):
        """ Scanning a document much larger than the cache does not grow
        process memory with document size. """
        # Repeat a small well-formed root element many times.
        unit = el(VOID, b'\x00' * 128)
        data = unit * 20000  # ~2.6 MB
        doc = self.doc(data)
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        for _ in doc.scan(levels=0):
            pass
        after = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        self.assertLess(after - before, 8 * 1024 * 1024)


if __name__ == '__main__':
    unittest.main()
