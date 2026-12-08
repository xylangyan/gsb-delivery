#!/usr/bin/env python3
"""Benchmark: cold-run read budget and incremental replan cost.

Generates a synthetic library (default 300 volumes in 6 series, 4 approved
templates per series), runs a cold naming plan, then applies one permitted
small change (a single supplement volume) and replans.

Verifies:
  * cold run reads every volume's body at most once (+10% margin),
  * the supplement replan reads only the new volume and takes less than
    half the cold-run time.

Usage: .venv/bin/python bench_catalogplan.py [volumes_per_series]
"""

import os
import shutil
import sys
import tempfile
import time

from catalogplan.cache import MetadataCache
from catalogplan.manifest import load_manifest
from catalogplan.planner import make_plan
from catalogplan.tracker import ReadTracker
from tests.helpers import make_fb2, write_manifest

SERIES_COUNT = 6
TEMPLATES = [
    {'id': 't1', 'cost': 3,
     'filename_pattern': '#Author/{#Series/}{#Padnumber. }#Title'},
    {'id': 't2', 'cost': 1,
     'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
    {'id': 't3', 'cost': 2,
     'filename_pattern': '{#Abbrseries/}#Author - {#Padnumber. }#Title'},
    {'id': 't4', 'cost': 4,
     'filename_pattern': '{#Series/}#Md5 {#Padnumber}'},
]


def build_doc(tmp, per_series):
    series_docs = []
    for s in range(SERIES_COUNT):
        volumes = []
        for v in range(per_series):
            rel = 'books/s{}v{}.fb2'.format(s, v)
            make_fb2(os.path.join(tmp, rel), 'Book {}-{}'.format(s, v),
                     author=('Author{}'.format(s), 'Last{}'.format(s)),
                     series='Series{}'.format(s), number=v + 1,
                     body='filler text ' * 200)
            volumes.append(rel)
        series_docs.append({'id': 'series{}'.format(s),
                            'templates': TEMPLATES, 'volumes': volumes})
    return {'catalog_dir': 'catalog', 'series': series_docs}


def run(tmp, doc, cache_path):
    mpath = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
    manifest = load_manifest(mpath)
    cache = MetadataCache(cache_path)
    tracker = ReadTracker()
    start = time.perf_counter()
    plan = make_plan(manifest, cache, tracker)
    elapsed = time.perf_counter() - start
    cache.save()
    return plan, tracker, cache, elapsed


def main():
    per_series = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    tmp = tempfile.mkdtemp(prefix='catalogplan-bench-')
    try:
        doc = build_doc(tmp, per_series)
        total = SERIES_COUNT * per_series
        cache_path = os.path.join(tmp, 'cache.json')

        plan, tracker, cache, cold_time = run(tmp, doc, cache_path)
        budget = ReadTracker.budget(total)
        print('cold run:    {} volumes | status {} | cost {}'.format(
            total, plan.status, plan.total_cost))
        print('             body reads {}/{} (budget {}) | {:.3f}s'.format(
            tracker.reads, total, budget, cold_time))
        assert plan.status == 'ok'
        assert tracker.reads <= budget, 'read budget exceeded'

        # one permitted small change: a single supplement volume
        supplement = 'books/s0v{}.fb2'.format(per_series)
        make_fb2(os.path.join(tmp, supplement),
                 'Book 0-{}'.format(per_series),
                 author=('Author0', 'Last0'), series='Series0',
                 number=per_series + 1, body='filler text ' * 200)
        doc['series'][0]['volumes'].append(supplement)

        plan2, tracker2, cache2, warm_time = run(tmp, doc, cache_path)
        print('warm replan: +1 supplement | status {} | cost {}'.format(
            plan2.status, plan2.total_cost))
        print('             body reads {} | cache hits {} | {:.3f}s '
              '(limit {:.3f}s)'.format(
                  tracker2.reads, cache2.hits, warm_time, cold_time / 2))
        assert plan2.status == 'ok'
        assert tracker2.reads == 1
        assert warm_time < cold_time / 2, 'incremental replan too slow'

        # previously issued names are stable across the replan
        before = {(v.series, v.source): v.receiving_name for v in plan.volumes}
        after = {(v.series, v.source): v.receiving_name for v in plan2.volumes}
        changed = {k for k in before if before[k] != after.get(k)}
        print('             issued names kept stable: {} ({} changed)'.format(
            not changed, len(changed)))
        assert not changed
        print('OK')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()
