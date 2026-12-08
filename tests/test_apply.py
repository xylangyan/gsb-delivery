import json
import os
import tempfile
import unittest

from catalogplan.apply import (ISSUED_RECORD, apply_plan, check_plan,
                               save_plan, load_plan)
from catalogplan.cache import MetadataCache
from catalogplan.manifest import load_manifest
from catalogplan.planner import make_plan
from catalogplan.tracker import ReadTracker
from tests.helpers import make_fb2, write_manifest


class ApplyEndToEndTest(unittest.TestCase):
    """Plan -> apply -> check against a real catalog directory, then a
    supplement round on top of the issued catalog."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp.name
        self.catalog = os.path.join(tmp, 'catalog')

        # old volume already sitting in the finished catalog
        os.makedirs(os.path.join(self.catalog, 'Old'))
        self.old_file = os.path.join(self.catalog, 'Old', 'Old Book.fb2')
        with open(self.old_file, 'w') as handle:
            handle.write('old issued volume')

        # signed reserved slot, materialized as a placeholder file
        os.makedirs(os.path.join(self.catalog, 'Signed'))
        self.reserved_file = os.path.join(self.catalog, 'Signed', 'Slot.fb2')
        with open(self.reserved_file, 'w') as handle:
            handle.write('reserved')

        # series a: one issued volume (already in the catalog), one new
        make_fb2(os.path.join(tmp, 'books', 'a1.fb2'), 'Alpha',
                 series='Space', number=1)
        make_fb2(os.path.join(tmp, 'books', 'a2.fb2'), 'Beta',
                 series='Space', number=2)
        os.makedirs(os.path.join(self.catalog, 'Space'))
        with open(os.path.join(self.catalog, 'Space', '01. Alpha.fb2'), 'w') as h:
            h.write('issued alpha')

    def tearDown(self):
        self.tmp.cleanup()

    def _doc(self, volumes):
        return {
            'catalog_dir': 'catalog',
            'reserved': ['Signed/Slot.fb2'],
            'series': [
                {'id': 'a',
                 'templates': [
                     {'id': 'main', 'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                     {'id': 'alt', 'cost': 1,
                      'filename_pattern': '{#Abbrseries/}{#Padnumber. }#Title'},
                 ],
                 'volumes': volumes},
            ],
        }

    def _plan(self, doc, cache_path):
        tmp = self.tmp.name
        mpath = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
        manifest = load_manifest(mpath)
        cache = MetadataCache(cache_path)
        tracker = ReadTracker()
        plan = make_plan(manifest, cache, tracker)
        cache.save()
        return plan, tracker

    def test_full_round_trip(self):
        tmp = self.tmp.name
        cache_path = os.path.join(tmp, 'cache.json')
        doc = self._doc([
            {'path': 'books/a1.fb2', 'current_name': 'Space/01. Alpha.fb2'},
            'books/a2.fb2',
        ])

        plan, tracker = self._plan(doc, cache_path)
        self.assertEqual(plan.status, 'ok',
                         [c.to_json() for c in plan.conflicts])
        self.assertEqual(tracker.reads, 2)
        actions = {v.source: v.action for v in plan.volumes}
        self.assertEqual(actions, {'books/a1.fb2': 'keep',
                                   'books/a2.fb2': 'submit'})

        plan_path = os.path.join(tmp, 'plan.json')
        save_plan(plan, plan_path)
        reloaded = load_plan(plan_path)
        self.assertEqual(reloaded.status, 'ok')

        created = apply_plan(reloaded, source_base=tmp)
        self.assertEqual(created, ['Space/02. Beta.fb2'])
        self.assertTrue(os.path.isfile(
            os.path.join(self.catalog, 'Space', '02. Beta.fb2')))
        self.assertTrue(os.path.isfile(os.path.join(self.catalog, ISSUED_RECORD)))

        # old volume and reserved slot untouched
        with open(self.old_file) as h:
            self.assertEqual(h.read(), 'old issued volume')
        with open(self.reserved_file) as h:
            self.assertEqual(h.read(), 'reserved')

        self.assertEqual(check_plan(reloaded), [])

        # ---- supplement round on the issued catalog ---------------------
        make_fb2(os.path.join(tmp, 'books', 'a3.fb2'), 'Gamma',
                 series='Space', number=3)
        doc2 = self._doc([
            {'path': 'books/a1.fb2', 'current_name': 'Space/01. Alpha.fb2'},
            {'path': 'books/a2.fb2', 'current_name': 'Space/02. Beta.fb2'},
            'books/a3.fb2',
        ])
        plan2, tracker2 = self._plan(doc2, cache_path)
        self.assertEqual(plan2.status, 'ok',
                         [c.to_json() for c in plan2.conflicts])
        self.assertEqual(tracker2.reads, 1)   # only the supplement was read
        keeps = {v.source for v in plan2.volumes if v.action == 'keep'}
        self.assertEqual(keeps, {'books/a1.fb2', 'books/a2.fb2'})

        created2 = apply_plan(plan2, source_base=tmp)
        self.assertEqual(created2, ['Space/03. Gamma.fb2'])
        self.assertEqual(check_plan(plan2), [])

    def test_apply_refuses_to_overwrite(self):
        tmp = self.tmp.name
        doc = self._doc([
            {'path': 'books/a1.fb2', 'current_name': 'Space/01. Alpha.fb2'},
            'books/a2.fb2',
        ])
        plan, _ = self._plan(doc, os.path.join(tmp, 'cache.json'))
        apply_plan(plan, source_base=tmp)
        with self.assertRaises(Exception):
            apply_plan(plan, source_base=tmp)   # second apply must not overwrite


if __name__ == '__main__':
    unittest.main()
