"""Command line interface.

    python -m catalogplan plan  MANIFEST.json [-o PLAN.json] [--cache PATH]
    python -m catalogplan apply PLAN.json [--source-base DIR]
    python -m catalogplan check PLAN.json

Exit codes: 0 = ok, 1 = error, 2 = submission rejected (conflicts printed).
"""

import argparse
import json
import os
import sys

from .apply import apply_plan, check_plan, load_plan, save_plan
from .cache import MetadataCache
from .manifest import ManifestError, load_manifest
from .planner import make_plan
from .tracker import ReadTracker

DEFAULT_CACHE_NAME = '.catalogplan-cache.json'


def _cmd_plan(args):
    try:
        manifest = load_manifest(args.manifest)
    except ManifestError as exc:
        print('manifest error: {}'.format(exc), file=sys.stderr)
        return 1

    cache_path = args.cache or os.path.join(manifest.catalog_dir, DEFAULT_CACHE_NAME)
    cache = MetadataCache(cache_path)
    tracker = ReadTracker()
    plan = make_plan(manifest, cache, tracker)
    cache.save()

    doc = plan.to_json()
    if args.out:
        save_plan(plan, args.out)
    else:
        json.dump(doc, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write('\n')

    stats = plan.read_stats
    print('status: {} | volumes: {} | body reads: {}/{} | cache hits: {}'.format(
        plan.status, stats['volumes'], stats['body_reads'],
        stats['read_budget'], stats['cache_hits']), file=sys.stderr)

    if plan.status == 'rejected':
        print('rejected — actual conflicts:', file=sys.stderr)
        for conflict in plan.conflicts:
            sources = ', '.join(
                s.get('path') or '{}:{}'.format(s.get('owner'), s.get('name'))
                for s in conflict.sources)
            print('  [{}] {} <- {}'.format(
                conflict.kind, conflict.receiving_name, sources), file=sys.stderr)
        return 2

    print('total cost: {}'.format(plan.total_cost), file=sys.stderr)
    return 0


def _cmd_apply(args):
    plan = load_plan(args.plan)
    try:
        created = apply_plan(plan, source_base=args.source_base)
    except Exception as exc:
        print('apply failed: {}'.format(exc), file=sys.stderr)
        return 1
    print('applied: {} file(s) submitted'.format(len(created)))
    return 0


def _cmd_check(args):
    plan = load_plan(args.plan)
    problems = check_plan(plan)
    if problems:
        for problem in problems:
            print('problem: {}'.format(problem), file=sys.stderr)
        return 1
    print('catalog matches plan')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='catalogplan')
    sub = parser.add_subparsers(dest='command', required=True)

    p_plan = sub.add_parser('plan', help='build a naming plan from a manifest')
    p_plan.add_argument('manifest')
    p_plan.add_argument('-o', '--out', help='write plan JSON here (default: stdout)')
    p_plan.add_argument('--cache', help='metadata cache path '
                                        '(default: <catalog>/%s)' % DEFAULT_CACHE_NAME)
    p_plan.set_defaults(func=_cmd_plan)

    p_apply = sub.add_parser('apply', help='execute a plan against the catalog')
    p_apply.add_argument('plan')
    p_apply.add_argument('--source-base', help='base dir for relative source paths')
    p_apply.set_defaults(func=_cmd_apply)

    p_check = sub.add_parser('check', help='verify the catalog against a plan')
    p_check.add_argument('plan')
    p_check.set_defaults(func=_cmd_check)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
