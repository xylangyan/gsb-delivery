import os
import tempfile
import unittest

from catalogplan.cache import MetadataCache
from catalogplan.manifest import load_manifest
from catalogplan.planner import make_plan
from catalogplan.tracker import ReadTracker
from tests.helpers import make_fb2, write_manifest


def plan_from(tmp, doc):
    mpath = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
    manifest = load_manifest(mpath)
    cache = MetadataCache()
    tracker = ReadTracker()
    plan = make_plan(manifest, cache, tracker)
    return plan, tracker


def no_normalized_collisions(plan):
    norms = [v.normalized_name for v in plan.volumes]
    return len(norms) == len(set(norms))


class MinCostTest(unittest.TestCase):
    """Two series, two approved templates each. The cheap templates fold
    to the same receiver names; the solver must find the cheapest
    conflict-free combination."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp.name
        make_fb2(os.path.join(tmp, 'books', 'a1.fb2'), 'Foundation',
                 series='Foundation', number=1)
        make_fb2(os.path.join(tmp, 'books', 'a2.fb2'), 'Foundation and Empire',
                 series='Foundation', number=2)
        make_fb2(os.path.join(tmp, 'books', 'b1.fb2'), 'Foundation',
                 author=('Frank', 'Herbert'), series='Foundation', number=1)

    def tearDown(self):
        self.tmp.cleanup()

    def _doc(self):
        return {
            'catalog_dir': 'catalog',
            'series': [
                {'id': 'a',
                 'templates': [
                     {'id': 'a-cheap', 'cost': 0,
                      'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                     {'id': 'a-alt', 'cost': 5,
                      'filename_pattern': '{#Abbrseries/}{#Padnumber. }#Title'},
                 ],
                 'volumes': ['books/a1.fb2', 'books/a2.fb2']},
                {'id': 'b',
                 'templates': [
                     {'id': 'b-cheap', 'cost': 0,
                      'filename_pattern': '{#SERIES/}{#Padnumber. }#TITLE'},
                     {'id': 'b-alt', 'cost': 1,
                      'filename_pattern': '{#Abbrseries/}{#Padnumber. }#Title'},
                 ],
                 'volumes': ['books/b1.fb2']},
            ],
        }

    def test_picks_cheapest_conflict_free_combination(self):
        plan, _ = plan_from(self.tmp.name, self._doc())
        self.assertEqual(plan.status, 'ok', [c.to_json() for c in plan.conflicts])
        chosen = {a['series']: a['template_id'] for a in plan.assignments}
        # a-cheap + b-cheap collide after receiver folding
        # ("Foundation/..." vs "FOUNDATION/..."), a-alt + b-alt collide too
        # ("F/01. ..."), so the minimum is a-cheap (0) + b-alt (1).
        self.assertEqual(chosen, {'a': 'a-cheap', 'b': 'b-alt'})
        self.assertTrue(no_normalized_collisions(plan))
        # total = template costs (0 + 1) + 3 submissions * 1
        self.assertEqual(plan.total_cost, 4)

    def test_every_series_uses_exactly_one_template(self):
        plan, _ = plan_from(self.tmp.name, self._doc())
        series_in_plan = {}
        for volume in plan.volumes:
            series_in_plan.setdefault(volume.series, set()).add(
                next(a['template_id'] for a in plan.assignments
                     if a['series'] == volume.series))
        self.assertTrue(all(len(t) == 1 for t in series_in_plan.values()))


class SupplementTest(unittest.TestCase):
    """A later supplement can push two previously compatible series into a
    collision; replanning must resolve it without moving issued volumes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp.name
        make_fb2(os.path.join(tmp, 'books', 'a1.fb2'), 'Alpha',
                 series='Space', number=1)
        make_fb2(os.path.join(tmp, 'books', 'a2.fb2'), 'Bravo',
                 series='Space', number=2)
        make_fb2(os.path.join(tmp, 'books', 'b2.fb2'), 'Bravo',
                 author=('Frank', 'Herbert'), series='Space', number=2)

    def tearDown(self):
        self.tmp.cleanup()

    def _series_a(self, volumes):
        return {'id': 'a',
                'templates': [
                    {'id': 'a-main', 'cost': 0,
                     'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                ],
                'volumes': volumes}

    def test_round1_no_collision(self):
        doc = {'catalog_dir': 'catalog',
               'series': [self._series_a(['books/a1.fb2'])]}
        plan, _ = plan_from(self.tmp.name, doc)
        self.assertEqual(plan.status, 'ok')
        self.assertEqual(plan.volumes[0].receiving_name,
                         'Space/01. Alpha.fb2')

    def test_supplement_forces_other_series_to_switch_template(self):
        doc = {
            'catalog_dir': 'catalog',
            'series': [
                self._series_a([
                    {'path': 'books/a1.fb2',
                     'current_name': 'Space/01. Alpha.fb2'},
                    'books/a2.fb2',
                ]),
                {'id': 'b',
                 'templates': [
                     {'id': 'b-cheap', 'cost': 0,
                      'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                     {'id': 'b-alt', 'cost': 1,
                      'filename_pattern': '{#Abbrseries/}{#Padnumber. }#Title'},
                 ],
                 'volumes': ['books/b2.fb2']},
            ],
        }
        plan, _ = plan_from(self.tmp.name, doc)
        self.assertEqual(plan.status, 'ok', [c.to_json() for c in plan.conflicts])
        chosen = {a['series']: a['template_id'] for a in plan.assignments}
        # a-main is locked in by the issued volume; the supplement
        # "Space/02. Bravo.fb2" collides with b-cheap, so b must move.
        self.assertEqual(chosen, {'a': 'a-main', 'b': 'b-alt'})
        self.assertTrue(no_normalized_collisions(plan))
        keeps = {v.source: v.receiving_name for v in plan.volumes if v.action == 'keep'}
        self.assertEqual(keeps, {'books/a1.fb2': 'Space/01. Alpha.fb2'})

    def test_supplement_with_no_escape_rejects_with_actual_conflicts(self):
        doc = {
            'catalog_dir': 'catalog',
            'series': [
                self._series_a([
                    {'path': 'books/a1.fb2',
                     'current_name': 'Space/01. Alpha.fb2'},
                    'books/a2.fb2',
                ]),
                {'id': 'b',
                 'templates': [
                     {'id': 'b-only', 'cost': 0,
                      'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                 ],
                 'volumes': ['books/b2.fb2']},
            ],
        }
        plan, _ = plan_from(self.tmp.name, doc)
        self.assertEqual(plan.status, 'rejected')
        cross = [c for c in plan.conflicts if c.kind == 'cross']
        self.assertTrue(cross, [c.to_json() for c in plan.conflicts])
        conflict = cross[0]
        self.assertEqual(conflict.receiving_name, 'Space/02. Bravo.fb2')
        sources = {s.get('path') for s in conflict.sources}
        self.assertEqual(sources, {'books/a2.fb2', 'books/b2.fb2'})


class FixedNamesTest(unittest.TestCase):
    """Old catalog files and signed reserved slots are untouchable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp.name
        make_fb2(os.path.join(tmp, 'books', 'c1.fb2'), 'Old Book',
                 series='Shelf', number=1)
        os.makedirs(os.path.join(tmp, 'catalog', 'Old'))
        with open(os.path.join(tmp, 'catalog', 'Old', 'Old Book.fb2'), 'w') as h:
            h.write('old issued volume')

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_file_and_reserved_slot_block_templates(self):
        doc = {
            'catalog_dir': 'catalog',
            'reserved': ['New/Old Book.fb2'],
            'series': [
                {'id': 'c',
                 'templates': [
                     {'id': 'hits-old', 'cost': 0,
                      'filename_pattern': 'Old/#Title'},
                     {'id': 'hits-reserved', 'cost': 0,
                      'filename_pattern': 'New/#Title'},
                     {'id': 'clean', 'cost': 2,
                      'filename_pattern': 'Fresh/#Title'},
                 ],
                 'volumes': ['books/c1.fb2']},
            ],
        }
        plan, _ = plan_from(self.tmp.name, doc)
        self.assertEqual(plan.status, 'ok', [c.to_json() for c in plan.conflicts])
        chosen = {a['series']: a['template_id'] for a in plan.assignments}
        self.assertEqual(chosen, {'c': 'clean'})

    def test_all_blocked_templates_reject_with_fixed_conflicts(self):
        doc = {
            'catalog_dir': 'catalog',
            'series': [
                {'id': 'c',
                 'templates': [
                     {'id': 'hits-old', 'cost': 0,
                      'filename_pattern': 'Old/#Title'},
                 ],
                 'volumes': ['books/c1.fb2']},
            ],
        }
        plan, _ = plan_from(self.tmp.name, doc)
        self.assertEqual(plan.status, 'rejected')
        fixed = [c for c in plan.conflicts if c.kind == 'fixed']
        self.assertTrue(fixed)
        self.assertEqual(fixed[0].receiving_name, 'Old/Old Book.fb2')
        owners = [s.get('owner') for s in fixed[0].sources if 'owner' in s]
        self.assertIn('catalog', owners)
        paths = [s.get('path') for s in fixed[0].sources if 'path' in s]
        self.assertEqual(paths, ['books/c1.fb2'])


class StealPreventionTest(unittest.TestCase):
    """A new supplement may not take over another volume's issued name."""

    def test_new_volume_cannot_occupy_issued_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'd1.fb2'), 'One',
                     series='D', number=1)
            make_fb2(os.path.join(tmp, 'books', 'e1.fb2'), 'One',
                     author=('Frank', 'Herbert'), series='D', number=9)
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'd',
                     'templates': [{'id': 'd-main',
                                    'filename_pattern': '{#Series/}#Title'}],
                     'volumes': [{'path': 'books/d1.fb2',
                                  'current_name': 'D/One.fb2'}]},
                    {'id': 'e',
                     'templates': [{'id': 'e-steal',
                                    'filename_pattern': '{#Series/}#Title'}],
                     'volumes': ['books/e1.fb2']},
                ],
            }
            plan, _ = plan_from(tmp, doc)
            self.assertEqual(plan.status, 'rejected')
            fixed = [c for c in plan.conflicts if c.kind == 'fixed']
            self.assertTrue(fixed, [c.to_json() for c in plan.conflicts])
            self.assertEqual(fixed[0].receiving_name, 'D/One.fb2')
            owners = [s.get('owner') for s in fixed[0].sources if 'owner' in s]
            self.assertIn('issued', owners)


class InternalCollisionTest(unittest.TestCase):
    def test_same_series_duplicate_names_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'f1.fb2'), 'Same')
            make_fb2(os.path.join(tmp, 'books', 'f2.fb2'), 'Same',
                     author=('Frank', 'Herbert'))
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'f',
                     'templates': [{'id': 't', 'filename_pattern': '#Title'}],
                     'volumes': ['books/f1.fb2', 'books/f2.fb2']},
                ],
            }
            plan, _ = plan_from(tmp, doc)
            self.assertEqual(plan.status, 'rejected')
            internal = [c for c in plan.conflicts if c.kind == 'internal']
            self.assertTrue(internal)
            self.assertEqual(internal[0].receiving_name, 'Same.fb2')
            sources = {s.get('path') for s in internal[0].sources}
            self.assertEqual(sources, {'books/f1.fb2', 'books/f2.fb2'})


class IssuedNameTest(unittest.TestCase):
    def test_template_renaming_issued_volume_is_infeasible(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'g1.fb2'), 'Alpha',
                     series='Space', number=1)
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'g',
                     'templates': [
                         {'id': 'renames', 'filename_pattern': '{#Series/}#Title'},
                         {'id': 'keeps', 'cost': 1,
                          'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                     ],
                     'volumes': [{'path': 'books/g1.fb2',
                                  'current_name': 'Space/01. Alpha.fb2'}]},
                ],
            }
            plan, _ = plan_from(tmp, doc)
            self.assertEqual(plan.status, 'ok')
            self.assertEqual(plan.assignments[0]['template_id'], 'keeps')
            self.assertEqual(plan.volumes[0].action, 'keep')
            self.assertEqual(plan.volumes[0].receiving_name,
                             'Space/01. Alpha.fb2')

    def test_all_templates_renaming_issued_volume_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'g1.fb2'), 'Alpha',
                     series='Space', number=1)
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'g',
                     'templates': [
                         {'id': 'renames', 'filename_pattern': '{#Series/}#Title'},
                     ],
                     'volumes': [{'path': 'books/g1.fb2',
                                  'current_name': 'Space/01. Alpha.fb2'}]},
                ],
            }
            plan, _ = plan_from(tmp, doc)
            self.assertEqual(plan.status, 'rejected')
            mismatch = [c for c in plan.conflicts if c.kind == 'issued-mismatch']
            self.assertTrue(mismatch)
            self.assertIn('Space/01. Alpha.fb2', mismatch[0].detail)


class UnsafeNameTest(unittest.TestCase):
    def test_escaping_template_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'h1.fb2'), 'Alpha')
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'h',
                     'templates': [{'id': 'evil',
                                    'filename_pattern': '/abs/#Title'}],
                     'volumes': ['books/h1.fb2']},
                ],
            }
            plan, _ = plan_from(tmp, doc)
            self.assertEqual(plan.status, 'rejected')
            self.assertTrue(any(c.kind == 'unsafe-name' for c in plan.conflicts))


if __name__ == '__main__':
    unittest.main()
