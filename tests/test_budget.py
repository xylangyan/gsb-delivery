import os
import tempfile
import time
import unittest

from catalogplan.cache import MetadataCache
from catalogplan.manifest import load_manifest
from catalogplan.planner import make_plan
from catalogplan.tracker import ReadTracker
from tests.helpers import make_fb2, write_manifest

SERIES_COUNT = 6
VOLUMES_PER_SERIES = 50          # 300 volumes total
TEMPLATES_PER_SERIES = 4


def build_library(tmp):
    series_docs = []
    for s in range(SERIES_COUNT):
        volumes = []
        for v in range(VOLUMES_PER_SERIES):
            rel = 'books/s{}v{}.fb2'.format(s, v)
            make_fb2(os.path.join(tmp, rel),
                     'Book {}-{}'.format(s, v),
                     author=('Author{}'.format(s), 'Last{}'.format(s)),
                     series='Series{}'.format(s), number=v + 1)
            volumes.append(rel)
        series_docs.append({
            'id': 'series{}'.format(s),
            'templates': [
                {'id': 't1', 'cost': 3,
                 'filename_pattern': '#Author/{#Series/}{#Padnumber. }#Title'},
                {'id': 't2', 'cost': 1,
                 'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                {'id': 't3', 'cost': 2,
                 'filename_pattern': '{#Abbrseries/}#Author - {#Padnumber. }#Title'},
                {'id': 't4', 'cost': 4,
                 'filename_pattern': '{#Series/}#Md5 {#Padnumber}'},
            ],
            'volumes': volumes,
        })
    return {'catalog_dir': 'catalog', 'series': series_docs}


def run_plan(tmp, doc, cache_path):
    mpath = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
    manifest = load_manifest(mpath)
    cache = MetadataCache(cache_path)
    tracker = ReadTracker()
    start = time.perf_counter()
    plan = make_plan(manifest, cache, tracker)
    elapsed = time.perf_counter() - start
    cache.save()
    return plan, tracker, cache, elapsed


class ReadBudgetTest(unittest.TestCase):
    """Cold runs read each volume's body at most once (+10% margin);
    a single permitted small change replans for a fraction of that."""

    def test_cold_run_within_budget_and_incremental_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = build_library(tmp)
            total = SERIES_COUNT * VOLUMES_PER_SERIES
            cache_path = os.path.join(tmp, 'cache.json')

            cold_plan, cold_tracker, cold_cache, cold_time = run_plan(
                tmp, doc, cache_path)
            self.assertEqual(cold_plan.status, 'ok',
                             [c.to_json() for c in cold_plan.conflicts][:3])
            # exactly one body read per volume, never more than budget
            self.assertEqual(cold_tracker.reads, total)
            self.assertLessEqual(cold_tracker.reads,
                                 ReadTracker.budget(total))
            self.assertTrue(cold_plan.read_stats['within_budget'])
            self.assertEqual(cold_cache.hits, 0)

            # --- permitted small change #1: one supplement volume --------
            supplement = 'books/s0v{}.fb2'.format(VOLUMES_PER_SERIES)
            make_fb2(os.path.join(tmp, supplement),
                     'Book 0-{}'.format(VOLUMES_PER_SERIES),
                     author=('Author0', 'Last0'),
                     series='Series0', number=VOLUMES_PER_SERIES + 1)
            doc['series'][0]['volumes'].append(supplement)

            warm_plan, warm_tracker, warm_cache, warm_time = run_plan(
                tmp, doc, cache_path)
            self.assertEqual(warm_plan.status, 'ok',
                             [c.to_json() for c in warm_plan.conflicts][:3])
            self.assertEqual(warm_tracker.reads, 1)      # only the new volume
            self.assertEqual(warm_cache.hits, total)
            self.assertLess(warm_time, cold_time / 2)

            # --- permitted small change #2: one template cost ------------
            doc['series'][1]['templates'][0]['cost'] = 0
            replan, retracker, _, re_time = run_plan(tmp, doc, cache_path)
            self.assertEqual(replan.status, 'ok')
            self.assertEqual(retracker.reads, 0)         # metadata all cached
            self.assertLess(re_time, cold_time / 2)

    def test_md5_templates_do_not_add_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = build_library(tmp)
            for series in doc['series']:
                series['templates'] = [
                    {'id': 'md5', 'filename_pattern': '{#Series/}#Md5 {#Padnumber}'},
                    {'id': 'plain', 'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                ]
            plan, tracker, _, _ = run_plan(
                tmp, doc, os.path.join(tmp, 'cache.json'))
            self.assertEqual(plan.status, 'ok',
                             [c.to_json() for c in plan.conflicts][:3])
            self.assertEqual(tracker.reads, SERIES_COUNT * VOLUMES_PER_SERIES)


if __name__ == '__main__':
    unittest.main()
