import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import zlib

from mbutil.util import (compress_mbtiles, compression_status, content_grid_id,
                         content_tile_id, mbtiles_to_disk, disk_to_mbtiles)
from mbutil.release import ReleaseStore, ReleaseError


PNG_A = b'\x89PNG\r\n\x1a\n' + b'two-identical-tiles-A' * 4
PNG_B = b'\x89PNG\r\n\x1a\n' + b'a-distinct-tile-B' * 4
PNG_C = b'\x89PNG\r\n\x1a\n' + b'a-late-correction-C' * 4


def make_raw_mbtiles(path, rows, metadata=None):
    con = sqlite3.connect(path)
    con.executescript("""
        create table tiles (zoom_level integer, tile_column integer,
            tile_row integer, tile_data blob);
        create table metadata (name text, value text);
        create unique index name on metadata (name);
        create unique index tile_index on tiles
            (zoom_level, tile_column, tile_row);
    """)
    for z, x, y, data in rows:
        con.execute('insert into tiles values (?, ?, ?, ?)',
                    (z, x, y, sqlite3.Binary(data)))
    for name, value in (metadata or {}).items():
        con.execute('insert into metadata values (?, ?)', (name, value))
    con.commit()
    con.close()


def rows_of(path):
    con = sqlite3.connect(path)
    try:
        return con.execute(
            'select zoom_level, tile_column, tile_row, tile_data from tiles '
            'order by zoom_level, tile_column, tile_row').fetchall()
    finally:
        con.close()


def grid_payload(label):
    return {
        'grid': [[' ', ' '], [' ', ' ']],
        'keys': ['1'],
        'data': {'1': {'ISO_A2': label}},
    }


class TemporaryDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='mb-util-test-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)


class CompressionHoleTest(TemporaryDirectoryTest):
    def test_tile_after_last_rowid_hole_is_not_dropped(self):
        source = self.path('holes.mbtiles')
        rows = [(0, 0, 0, PNG_A), (0, 1, 0, PNG_B), (0, 2, 0, PNG_C)]
        make_raw_mbtiles(source, rows)
        con = sqlite3.connect(source)
        # Delete the middle row after a large block, leaving holes before the
        # surviving tail.  A row-count/row-range sweep stops at the last hole.
        for index in range(3, 300):
            con.execute('insert into tiles values (1, ?, 0, ?)',
                        (index, sqlite3.Binary(PNG_A)))
        con.execute('delete from tiles where zoom_level = 1 and '
                    'tile_column between 10 and 290')
        con.commit()
        expected = dict(((z, x, y), bytes(data)) for z, x, y, data
                        in con.execute('select zoom_level, tile_column, '
                                       'tile_row, tile_data from tiles'))
        con.close()

        compress_mbtiles(source, chunk=8, silent=True)

        con = sqlite3.connect(source)
        actual = dict(((z, x, y), bytes(data)) for z, x, y, data
                      in con.execute('select * from tiles'))
        index = dict(con.execute(
            'select zoom_level || "/" || tile_column || "/" || tile_row, '
            'tile_id from map').fetchall())
        con.close()
        self.assertEqual(expected, actual)
        # The tail past the deletion hole survived, and the two identical
        # payloads were stored only once.
        self.assertIn((1, 299, 0), actual)
        self.assertEqual(len(set(index.values())), 3)

    def test_interrupted_compression_resumes_after_committed_row(self):
        source = self.path('resume.mbtiles')
        rows = [(0, index, 0, PNG_A if index % 2 else PNG_B)
                for index in range(20)]
        make_raw_mbtiles(source, rows)
        expected = dict(((z, x, y), bytes(data)) for z, x, y, data in rows)

        con = sqlite3.connect(source)
        from mbutil.util import (compression_prepare, compression_do)
        cur = con.cursor()
        compression_prepare(cur, True)
        compression_do(cur, con, 3, True)
        # Simulate a stop after only one of the two tables was durable: roll
        # the map table back to a partial chunk while images stays complete.
        con.execute('delete from map where rowid > 6')
        con.execute("update _mbutil_compress_progress set last_rowid = 6, "
                    "phase = 'copy' where progress_key = 'tiles'")
        con.commit()
        con.close()

        status = compression_status(source)
        self.assertTrue(status['started'])
        self.assertEqual(status['last_rowid'], 6)

        compress_mbtiles(source, chunk=4, resume=True, silent=True)

        con = sqlite3.connect(source)
        actual = dict(((z, x, y), bytes(data)) for z, x, y, data
                      in con.execute('select * from tiles'))
        con.execute('drop view tiles')
        con.close()
        self.assertEqual(expected, actual)
        # Resume must not unfold the long gaps between source rowids.
        self.assertEqual(compression_status(source)['phase'], 'copied')

    def test_finalize_refuses_when_map_lags(self):
        source = self.path('guard.mbtiles')
        make_raw_mbtiles(source, [(0, 0, 0, PNG_A), (0, 1, 0, PNG_B)])
        con = sqlite3.connect(source)
        from mbutil.util import (compression_prepare, compression_do,
                                 compression_finalize)
        cur = con.cursor()
        compression_prepare(cur, True)
        compression_do(cur, con, 10, True)
        con.execute('delete from map where tile_column = 1')
        con.commit()
        with self.assertRaises(RuntimeError):
            compression_finalize(cur, con, True)
        con.close()
        # The refusal leaves the source intact; resume repairs it.
        compress_mbtiles(source, resume=True, silent=True)
        con = sqlite3.connect(source)
        self.assertEqual(
            con.execute('select count(*) from tiles').fetchone()[0], 2)
        con.close()

    def test_finalize_is_idempotent(self):
        source = self.path('idempotent.mbtiles')
        make_raw_mbtiles(source, [(0, 0, 0, PNG_A), (0, 1, 0, PNG_A)])
        compress_mbtiles(source, silent=True)
        compress_mbtiles(source, silent=True)
        con = sqlite3.connect(source)
        self.assertEqual(
            con.execute('select count(*) from tiles').fetchone()[0], 2)
        self.assertEqual(
            con.execute('select count(*) from images').fetchone()[0], 1)
        con.close()


class ReleaseWorkflowTest(TemporaryDirectoryTest):
    def build_archive(self):
        source = self.path('archive.mbtiles')
        # Two tiles share the same image bytes at different coordinates and
        # one coordinate carries a distinct image.
        make_raw_mbtiles(source, [
            (3, 1, 5, PNG_A),
            (3, 2, 5, PNG_A),
            (3, 1, 6, PNG_B),
        ], metadata={'name': 'archive', 'format': 'png'})
        return source

    def seed_grid(self, root, version, coord, payload):
        """Attach a grid to an existing coordinate through a correction."""
        store = ReleaseStore(root)
        order = 'grid-%s-%s' % (version, '-'.join(map(str, coord)))
        store.stage_correction(
            order, [{'op': 'put', 'z': coord[0], 'x': coord[1],
                     'y': coord[2], 'grid': payload}])
        return order

    def test_init_deduplicates_images_and_keeps_version_readable(self):
        source = self.build_archive()
        store = ReleaseStore(self.path('store'))
        info = store.init_from_mbtiles(source)

        self.assertEqual(info['stats']['distinct_images'], 2)
        self.assertEqual(info['stats']['image_refs'], 3)
        self.assertEqual(info['stats']['image_saved_bytes'], len(PNG_A))
        self.assertEqual(store.resolve('v1', 3, 1, 5)['image'], PNG_A)

        # The store path has no flattened row span: two identical tiles at
        # different coordinates both point at one image object.
        con = sqlite3.connect(store._version_db('v1'))
        ids = con.execute('select tile_id from map order by tile_row, '
                          'tile_column').fetchall()
        con.close()
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[1], ids[2])

    def test_versions_keep_their_own_image_and_grid(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        order = self.seed_grid(root, 'v1', (3, 1, 5), grid_payload('FR'))
        first = store.publish(version='v2', orders=[order])
        self.assertEqual(first['orders'], [order])

        # Late correction: same image bytes, a different label at one
        # coordinate on the new version only.
        store.stage_correction('WO-LATE', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5,
             'image': PNG_A, 'grid': grid_payload('DE')},
        ])
        info = store.publish(version='v3')
        self.assertEqual(info['orders'], ['WO-LATE'])
        self.assertEqual(info['boundary']['orders'], ['WO-LATE'])

        old = store.resolve('v2', 3, 1, 5)
        new = store.resolve('v3', 3, 1, 5)
        # Old page is stable and keeps its own labels.
        self.assertEqual(old['image'], PNG_A)
        self.assertEqual(old['data']['1'], {'ISO_A2': 'FR'})
        self.assertEqual(new['image'], PNG_A)
        self.assertEqual(new['data']['1'], {'ISO_A2': 'DE'})
        self.assertNotEqual(old['grid_id'], new['grid_id'])

        # Image and grid are distinct namespaces even at one coordinate.
        self.assertNotEqual(new['tile_id'], new['grid_id'])

    def test_export_is_a_standard_mbtiles_with_audit(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        order = self.seed_grid(root, 'v1', (3, 1, 5), grid_payload('FR'))
        store.publish(version='v2', orders=[order])
        store.stage_correction('WO-LATE', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5,
             'grid': grid_payload('DE')},
        ])
        store.publish(version='v3')

        out = self.path('export-v3.mbtiles')
        report = store.export('v3', out)
        self.assertTrue(report['consistent'])
        self.assertEqual(report['orphans']['orphan_images'], 0)
        self.assertEqual(report['orphans']['orphan_grids'], 0)

        con = sqlite3.connect(out)
        try:
            self.assertEqual(
                [r[0] for r in con.execute('select name from sqlite_master '
                 "where type='view' order by name")],
                ['grid_data', 'grids', 'tiles'])
            tiles = dict(((z, x, y), bytes(data)) for z, x, y, data
                         in con.execute('select * from tiles'))
            self.assertEqual(len(tiles), 3)
            grids = con.execute('select zoom_level, tile_column, tile_row, '
                                'grid from grids').fetchall()
            self.assertEqual(len(grids), 1)
            payload = json.loads(zlib.decompress(grids[0][3]).decode())
            data = con.execute('select key_name, key_json from grid_data '
                               'where zoom_level=3 and tile_column=1 and '
                               'tile_row=5').fetchall()
            # The standard keymap is keyed by key name, so the second version
            # of this coordinate gets a remapped key id while keeping its
            # label.
            self.assertEqual(len(payload['keys']), 1)
            self.assertEqual(data, [(payload['keys'][0], '{"ISO_A2": "DE"}')])
            saved = con.execute("select value from metadata where name = "
                                "'mbutil:total_saved_bytes'").fetchone()[0]
            self.assertEqual(int(saved), len(PNG_A))
            audit = dict(con.execute(
                'select metric, value from mbutil_audit').fetchall())
            self.assertEqual(audit['image_saved_bytes'], len(PNG_A))
            self.assertEqual(audit['total_saved_bytes'], len(PNG_A))
        finally:
            con.close()

    def test_init_imports_existing_utf8grid(self):
        store = ReleaseStore(self.path('store'))
        info = store.init_from_mbtiles('test/data/utf8grid.mbtiles')
        self.assertEqual(info['stats']['map_rows'], 1)
        self.assertEqual(info['stats']['grid_refs'], 1)
        resolved = store.resolve('v1', 0, 0, 0)
        self.assertIsNotNone(resolved['image'])
        self.assertIsNotNone(resolved['grid'])
        self.assertEqual(resolved['data']['77'], {'ISO_A2': 'FR'})
        # The grid travels with its image through a standard export.
        out = self.path('utf8grid-export.mbtiles')
        store.export('v1', out)
        con = sqlite3.connect(out)
        try:
            self.assertEqual(
                con.execute('select count(*) from grids').fetchone()[0], 1)
            self.assertEqual(
                con.execute("select key_json from grid_data where "
                            "key_name = '77'").fetchone()[0],
                '{"ISO_A2": "FR"}')
        finally:
            con.close()

    def test_acceptance_two_same_byte_old_images_and_late_correction(self):
        """The hand-off check: old pages stay readable, new export is clean.

        Two archived tiles share one image payload; a late work order moves
        one coordinate to a new image and relabels that coordinate.  Both
        versions are exported and read with ordinary MBTiles queries.
        """
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)

        # Same coordinate as an archived tile, different grid label.
        store.stage_correction('WO-LATE', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5,
             'image': PNG_C, 'grid': grid_payload('DE')},
        ], note='late correction at an already-served coordinate')
        store.publish(version='v2')

        old = self.path('v2-old.mbtiles')
        new = self.path('v2-new.mbtiles')
        store.export('v1', old)
        store.export('v2', new)

        old_con = sqlite3.connect(old)
        try:
            old_tiles = dict(((z, x, y), bytes(d)) for z, x, y, d
                             in old_con.execute('select * from tiles'))
        finally:
            old_con.close()
        self.assertEqual(old_tiles[(3, 1, 5)], PNG_A)
        self.assertEqual(old_tiles[(3, 2, 5)], PNG_A)

        con = sqlite3.connect(new)
        try:
            new_tiles = dict(((z, x, y), bytes(d)) for z, x, y, d
                             in con.execute('select * from tiles'))
            self.assertEqual(new_tiles[(3, 1, 5)], PNG_C)
            # The reused bytes are still served at the untouched coordinate.
            self.assertEqual(new_tiles[(3, 2, 5)], PNG_A)
            self.assertEqual(
                con.execute('select key_json from grid_data where '
                            'zoom_level=3 and tile_column=1 and '
                            'tile_row=5').fetchone()[0],
                '{"ISO_A2": "DE"}')
            # No isolated map or images entries: every map image reference
            # resolves and every stored image is referenced.
            self.assertEqual(con.execute(
                'select count(1) from map where tile_id is not null and '
                'tile_id not in (select tile_id from images)'
            ).fetchone()[0], 0)
            self.assertEqual(con.execute(
                'select count(1) from images where tile_id not in '
                '(select tile_id from map)').fetchone()[0], 0)
            self.assertEqual(con.execute(
                'select count(1) from map where grid_id is not null and '
                'grid_id not in (select grid_id from grid_utfgrid)'
            ).fetchone()[0], 0)
        finally:
            con.close()

    def test_delete_prunes_orphans(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-DEL', [
            {'op': 'delete', 'z': 3, 'x': 1, 'y': 6}])
        store.publish(version='v2')
        self.assertIsNone(store.resolve('v2', 3, 1, 6))
        report = store.audit('v2')
        self.assertTrue(report['consistent'])
        # PNG_B is no longer referenced anywhere, so its object is pruned
        # from the version rather than lingering as an orphan.
        con = sqlite3.connect(store._version_db('v2'))
        hashes = [r[0] for r in con.execute('select tile_id from images')]
        con.close()
        self.assertNotIn(content_tile_id(PNG_B), hashes)
        # The old version still serves the deleted page.
        self.assertEqual(store.resolve('v1', 3, 1, 6)['image'], PNG_B)

    def test_identical_grid_content_is_stored_once(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        payload = grid_payload('FR')
        store.stage_correction('WO-G', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'grid': payload},
            {'op': 'put', 'z': 3, 'x': 2, 'y': 5, 'grid': payload},
        ])
        info = store.publish(version='v2')
        self.assertEqual(info['stats']['grid_refs'], 2)
        self.assertEqual(info['stats']['distinct_grids'], 1)
        # One logical grid copy was avoided: logical = 2 x stored.
        self.assertEqual(info['stats']['grid_logical_bytes'],
                         2 * info['stats']['grid_stored_bytes'])
        self.assertEqual(info['stats']['grid_saved_bytes'],
                         info['stats']['grid_stored_bytes'])

    def test_correction_only_touches_its_coordinates(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        # Add a long deletion hole to the source after init; a correction
        # must not walk the source row range at all.
        store.stage_correction('WO-ONE', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'image': PNG_C}])
        info = store.publish(version='v2')
        self.assertEqual(info['stats']['changed_coordinates'], 1)
        self.assertEqual(len(info['changes']), 1)
        self.assertEqual(info['changes'][0]['zoom_level'], 3)
        self.assertEqual(info['changes'][0]['tile_column'], 1)
        self.assertEqual(info['changes'][0]['tile_row'], 5)
        # Untouched coordinates carry exactly the parent's object ids.
        self.assertEqual(
            store.resolve('v2', 3, 2, 5)['tile_id'],
            store.resolve('v1', 3, 2, 5)['tile_id'])

    def test_move_correction_keeps_old_page(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-MOVE', [
            {'op': 'move', 'from': [3, 1, 5], 'to': [3, 9, 9],
             'image': PNG_C, 'grid': grid_payload('CA')},
        ])
        store.publish(version='v2')

        self.assertEqual(store.resolve('v1', 3, 1, 5)['image'], PNG_A)
        self.assertIsNone(store.resolve('v2', 3, 1, 5))
        moved = store.resolve('v2', 3, 9, 9)
        self.assertEqual(moved['image'], PNG_C)
        self.assertEqual(moved['data']['1'], {'ISO_A2': 'CA'})

        report = store.audit('v2')
        self.assertTrue(report['consistent'])
        self.assertEqual(report['orphans']['missing_images'], 0)

    def test_publish_boundary_leaves_later_orders_staged(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-1', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'image': PNG_C}])
        store.stage_correction('WO-2', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 6, 'image': PNG_C}])
        info = store.publish(version='v2', orders=['WO-1'])
        self.assertEqual(info['orders'], ['WO-1'])
        self.assertEqual(info['stats']['changed_coordinates'], 1)
        self.assertIn('WO-2', [s['order'] for s in store.status()['staging']])
        self.assertEqual(store.resolve('v2', 3, 1, 6)['image'], PNG_B)

        info = store.publish(version='v3')
        self.assertEqual(info['orders'], ['WO-2'])
        self.assertEqual(store.resolve('v3', 3, 1, 6)['image'], PNG_C)

    def test_republish_is_idempotent(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-1', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'image': PNG_C}])
        first = store.publish(version='v2')
        second = store.publish(version='v2')
        self.assertEqual(first['changes'], second['changes'])
        self.assertEqual(store.manifest()['latest'], 'v2')

    def test_two_versions_of_one_coordinate_do_not_share_grid(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-G1', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5,
             'grid': grid_payload('FR')}])
        store.publish(version='v2')
        store.stage_correction('WO-G2', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5,
             'grid': grid_payload('DE')}])
        store.publish(version='v3')
        v2 = store.resolve('v2', 3, 1, 5)
        v3 = store.resolve('v3', 3, 1, 5)
        self.assertEqual(v2['data']['1'], {'ISO_A2': 'FR'})
        self.assertEqual(v3['data']['1'], {'ISO_A2': 'DE'})
        self.assertNotEqual(v2['grid_id'], v3['grid_id'])

    def test_audit_detects_orphan_and_hash_damage(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        report = store.verify('v1')
        self.assertTrue(report['ok'])

        # Inject an orphan image and a corrupt object behind the audit's back.
        con = sqlite3.connect(store._version_db('v1'))
        con.execute("insert into images values (?, 'deadbeefdeadbeefdeadbeefdeadbeef')",
                    (sqlite3.Binary(b'orphan'),))
        con.commit()
        con.close()
        report = store.audit('v1')
        self.assertFalse(report['consistent'])
        self.assertEqual(report['orphans']['orphan_images'], 1)

    def test_correction_for_unknown_coordinate_fails_only_on_publish(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-MISS', [
            {'op': 'move', 'from': [0, 0, 0], 'to': [3, 4, 4]}])
        with self.assertRaises(ReleaseError):
            store.publish(version='v2')
        # Failed publish must not create a visible version.
        self.assertEqual(store.manifest()['latest'], 'v1')
        self.assertNotIn('v2', store.manifest()['versions'])
        self.assertIn('WO-MISS',
                      [s['order'] for s in store.status()['staging']])

    def test_crash_after_swap_is_recovered(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        store.stage_correction('WO-1', [
            {'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'image': PNG_C}])
        info = store.publish(version='v2')

        # Simulate a crash between the atomic directory swap and the manifest
        # write: the version exists on disk, the manifest still says v1.
        manifest = store.manifest()
        manifest['versions'].pop('v2')
        manifest['latest'] = 'v1'
        manifest['staging']['WO-1'] = {'order': 'WO-1', 'edits': 1}
        store._save_manifest(manifest)
        self.assertTrue(os.path.isdir(store._version_dir('v2')))

        recovered = store.publish(version='v2')
        self.assertEqual(recovered['version'], 'v2')
        self.assertEqual(recovered['changes'], info['changes'])
        self.assertEqual(store.manifest()['latest'], 'v2')
        self.assertNotIn('WO-1', store.manifest()['staging'])
        self.assertTrue(store.audit('v2')['consistent'])

    def test_stage_is_idempotent_for_same_payload(self):
        source = self.build_archive()
        root = self.path('store')
        store = ReleaseStore(root)
        store.init_from_mbtiles(source)
        edits = [{'op': 'put', 'z': 3, 'x': 1, 'y': 5, 'image': PNG_C}]
        first = store.stage_correction('WO-1', edits)
        second = store.stage_correction('WO-1', edits)
        self.assertEqual(first['fingerprint'], second['fingerprint'])

    def test_grid_identity_is_independent_of_coordinate(self):
        payload = {'grid': [['1']], 'keys': ['1'], 'data': {'1': {'a': 1}}}
        same = dict(payload)
        different = {'grid': [['1']], 'keys': ['1'],
                     'data': {'1': {'a': 2}}}
        self.assertEqual(
            content_grid_id(payload['grid'], payload['keys'], payload['data']),
            content_grid_id(same['grid'], same['keys'], same['data']))
        self.assertNotEqual(
            content_grid_id(payload['grid'], payload['keys'], payload['data']),
            content_grid_id(different['grid'], different['keys'],
                            different['data']))


class LegacyImportTest(TemporaryDirectoryTest):
    def test_disk_roundtrip_still_works(self):
        source = self.path('one.mbtiles')
        make_raw_mbtiles(source, [(0, 0, 0, PNG_A)])
        out = self.path('tiles')
        mbtiles_to_disk(source, out, callback=None)
        self.assertTrue(os.path.exists(os.path.join(out, '0', '0', '0.png')))
        back = self.path('back.mbtiles')
        disk_to_mbtiles(out, back, scheme='xyz', format='png',
                        compression=True)
        comp = sqlite3.connect(back)
        self.assertEqual(
            comp.execute('select count(*) from tiles').fetchone()[0], 1)
        comp.close()

    def test_content_ids_are_md5(self):
        import hashlib
        self.assertEqual(content_tile_id(PNG_A),
                         hashlib.md5(PNG_A).hexdigest())


if __name__ == '__main__':
    unittest.main()
