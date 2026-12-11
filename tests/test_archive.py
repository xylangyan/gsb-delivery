import os
import tempfile
import unittest

from simplekml.archive import (
    ABSOLUTE,
    CONTINUOUS,
    RELATIVE,
    STOPPED,
    ArchiveError,
    HeightCheck,
    Join,
    Sample,
    Segment,
    archive,
    plan,
    playback,
    reopen_containers,
    verify_archive,
)
from simplekml.featgeom import GxMultiTrack, GxTrack


def segment(name, times, altitude=100, ground=0, mode=ABSOLUTE, temperatures=None):
    if temperatures is None:
        temperatures = [None] * len(times)
    return Segment(name, [
        Sample(time, 0.0, 0.0, altitude, ground, temperatures[index], mode)
        for index, time in enumerate(times)
    ])


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.directory.cleanup()

    def path(self, name='archive.kml'):
        return os.path.join(self.directory.name, name)

    def test_same_group_keeps_stopped_track_boundary(self):
        segments = [
            segment('A', [0, 1], temperatures=[3, None]),
            segment('B', [4, 5], temperatures=[0, 6]),
            segment('C', [10, 11]),
        ]
        joins = [Join('A', 'B', CONTINUOUS), Join('B', 'C', STOPPED)]
        kml, receipt = archive(segments, joins, kml_path=self.path())

        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.plan.container_count, 1)
        self.assertEqual(reopen_containers(self.path()), [(0, 2)])
        containers = playback(self.path())
        self.assertEqual(len(containers), 1)
        self.assertFalse(containers[0]['joins'][0]['connected'])
        self.assertEqual(
            [track['whens'] for track in containers[0]['tracks']],
            [['0', '1', '4', '5'], ['10', '11']],
        )
        self.assertEqual(
            containers[0]['tracks'][0]['temperatures'],
            ['3', None, '0', '6'],
        )

    def test_absolute_container_keeps_temperatures_on_time(self):
        segments = [
            segment('A', [0, 1], temperatures=[3, None]),
            segment('B', [4, 5], temperatures=[0, 6]),
            segment('C', [10, 11]),
        ]
        kml, receipt = archive(segments, [Join('A', 'B'), Join('B', 'C', STOPPED)])
        self.assertTrue(receipt.ok)
        tracks = [track for container in receipt.plan.containers for track in container.tracks]
        self.assertEqual(tracks[0].samples[0].temperature, 3)
        self.assertIsNone(tracks[0].samples[1].temperature)
        self.assertEqual(tracks[0].samples[2].temperature, 0)
        self.assertEqual(tracks[0].samples[3].temperature, 6)

    def test_locked_mixed_modes_are_not_deliverable(self):
        segments = [
            segment('A', [0, 1], altitude=100, ground=90, mode=ABSOLUTE),
            segment('B', [4, 5], altitude=10, ground=0, mode=RELATIVE),
            segment('C', [10, 11]),
        ]
        kml, receipt = archive(segments, [Join('A', 'B'), Join('B', 'C', STOPPED)])
        self.assertFalse(receipt.ok)
        self.assertIsNone(kml)

    def test_independent_c_work_order(self):
        segments = [
            segment('A', [0, 1], altitude=100, ground=90, mode=ABSOLUTE),
            segment('B', [4, 5], altitude=10, ground=0, mode=RELATIVE),
            segment('C', [10, 11]),
        ]
        joins = [Join('A', 'B', CONTINUOUS), Join('B', 'C', STOPPED)]
        kml, receipt = archive(
            segments, joins, containers=[['A', 'B'], ['C']], kml_path=self.path())
        self.assertTrue(receipt.ok)
        self.assertEqual(reopen_containers(self.path()), [(1, 2), (0, 1)])
        containers = playback(self.path())
        self.assertEqual(containers[0]['tracks'][0]['mode'], ABSOLUTE)
        self.assertEqual(containers[0]['tracks'][1]['mode'], RELATIVE)
        self.assertEqual(containers[0]['tracks'][0]['coordinates'][-1][2], 100)
        self.assertEqual(containers[0]['tracks'][1]['coordinates'][0][2], 10)

    def test_height_check_with_ground_95_is_refused(self):
        segments = [
            segment('A', [0, 1], altitude=100, ground=90),
            segment('B', [4, 5], altitude=10, ground=0, mode=RELATIVE),
        ]
        check = HeightCheck('B', 'A', 95, 105)
        kml, receipt = archive(segments, [Join('A', 'B', CONTINUOUS, [check])])
        self.assertFalse(receipt.ok)
        self.assertIsNone(kml)

    def test_height_check_with_ground_90_matches(self):
        segments = [
            segment('A', [0, 1], altitude=100, ground=90),
            segment('B', [4, 5], altitude=10, ground=0, mode=RELATIVE),
        ]
        check = HeightCheck('B', 'A', 90, 100)
        kml, receipt = archive(segments, [Join('A', 'B', CONTINUOUS, [check])])
        self.assertTrue(receipt.ok)

    def test_four_piece_different_checks_cannot_share_archive(self):
        segments = [
            segment('A', [0, 1]), segment('B', [4, 5]),
            segment('C', [10, 11]), segment('D', [14, 15]),
        ]
        joins = [
            Join('A', 'B', CONTINUOUS, [HeightCheck('B', 'A', 95, 100)]),
            Join('B', 'C', CONTINUOUS, [HeightCheck('C', 'B', 95, 105)]),
            Join('C', 'D', STOPPED),
        ]
        kml, receipt = archive(segments, joins)
        self.assertFalse(receipt.ok)
        self.assertIsNone(kml)

    def test_four_piece_equal_checks_share_one_container(self):
        segments = [
            segment('A', [0, 1]), segment('B', [4, 5]),
            segment('C', [10, 11]), segment('D', [14, 15]),
        ]
        joins = [
            Join('A', 'B', CONTINUOUS, [HeightCheck('B', 'A', 95, 100)]),
            Join('B', 'C', CONTINUOUS, [HeightCheck('C', 'B', 95, 100)]),
            Join('C', 'D', STOPPED),
        ]
        kml, receipt = archive(segments, joins, kml_path=self.path())
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.plan.container_count, 1)
        self.assertEqual(reopen_containers(self.path()), [(0, 2)])
        containers = playback(self.path())
        self.assertEqual(len(containers[0]['tracks']), 2)
        self.assertEqual(
            [source.segment for source in receipt.plan.containers[0].tracks[0].sources],
            ['A', 'A', 'B', 'B', 'C', 'C'],
        )

    def test_missing_temperature_stays_empty_and_no_samples_are_added(self):
        segments = [
            segment('A', [0, 1], temperatures=[3, None]),
            segment('B', [4, 5], temperatures=[0, 6]),
        ]
        kml, receipt = archive(segments, [Join('A', 'B')], kml_path=self.path())
        self.assertTrue(receipt.ok)
        meta = playback(self.path())
        self.assertEqual(sum(len(track['whens']) for track in meta[0]['tracks']), 4)
        self.assertIsNone(meta[0]['tracks'][0]['temperatures'][1])

    def test_receipt_records_source_and_rule(self):
        segments = [segment('A', [0, 1]), segment('B', [4, 5])]
        kml, receipt = archive(segments, [Join('A', 'B', STOPPED)])
        data = receipt.as_dict()
        self.assertEqual(data['segments'][0]['source'], 'A')
        self.assertEqual(data['joins'][0]['status'], STOPPED)
        self.assertTrue(data['ok'])

    def test_multitrack_interpolate_normalizes(self):
        multitrack = GxMultiTrack(gxinterpolate=True)
        self.assertEqual(multitrack.gxinterpolate, 1)
        multitrack.gxinterpolate = False
        self.assertEqual(multitrack.gxinterpolate, 0)

    def test_mixed_modes_join_shows_same_height_at_both_ends(self):
        segments = [
            segment('A', [0, 1], altitude=100, ground=90, mode=ABSOLUTE),
            segment('B', [4, 5], altitude=10, ground=0, mode=RELATIVE),
        ]
        kml, receipt = archive(segments, [Join('A', 'B')], kml_path=self.path())
        self.assertTrue(receipt.ok)
        container = playback(self.path())[0]
        self.assertTrue(container['joins'][0]['connected'])
        self.assertEqual(container['joins'][0]['height'], 100)
        self.assertEqual(container['tracks'][0]['coordinates'][-1][2], 100)
        self.assertEqual(container['tracks'][1]['mode'], RELATIVE)

    def test_standalone_track_entry_still_works(self):
        kml = __import__('simplekml').Kml()
        track = kml.newgxtrack(name='standalone')
        track.newwhen(['0', '1'])
        track.newgxcoord([(0, 0, 100), (0, 0, 100)])
        text = kml.kml()
        self.assertIn('<gx:Track>', text)
        self.assertIn('<when>0</when>', text)


if __name__ == '__main__':
    unittest.main()
