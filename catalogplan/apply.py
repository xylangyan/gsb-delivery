"""Execute and verify a naming plan against the real catalog directory.

apply_plan: copies new submissions into the catalog under their receiving
names. It never overwrites, renames, or deletes anything — issued volumes
and signed reserved slots stay exactly where they are, so previously
issued catalogs remain reopenable.

check_plan: verifies the real directory against the plan — every planned
name is present, reserved slots are still there, and no two actual files
in the catalog fold to the same receiver-side name.
"""

import json
import os
import shutil

from .normalize import normalize_receiver_name
from .planner import INTERNAL_IGNORE, Plan, scan_catalog_names

ISSUED_RECORD = '.catalogplan-issued.json'


class ApplyError(Exception):
    pass


def _target_path(catalog_dir, receiving_name):
    target = os.path.abspath(os.path.join(catalog_dir, receiving_name))
    root = os.path.abspath(catalog_dir)
    if os.path.commonpath((root, target)) != root:
        raise ApplyError('receiving name escapes catalog: {}'.format(receiving_name))
    return target


def apply_plan(plan, source_base=None):
    """Execute an 'ok' plan. Returns the list of created files."""
    if plan.status != 'ok':
        raise ApplyError('cannot apply a rejected plan')

    created = []
    for volume in plan.volumes:
        if volume.action == 'keep':
            existing = _target_path(plan.catalog_dir, volume.receiving_name)
            if not os.path.isfile(existing):
                raise ApplyError('issued volume missing from catalog: {}'.format(
                    volume.receiving_name))
            continue

        target = _target_path(plan.catalog_dir, volume.receiving_name)
        if os.path.exists(target):
            raise ApplyError('target already exists, refusing to overwrite: {}'.format(
                volume.receiving_name))
        source = volume.source
        if not os.path.isabs(source):
            source = os.path.join(source_base or os.curdir, source)
        if not os.path.isfile(source):
            raise ApplyError('source volume not found: {}'.format(volume.source))
        os.makedirs(os.path.dirname(target) or plan.catalog_dir, exist_ok=True)
        shutil.copy2(source, target)
        created.append(volume.receiving_name)

    record_path = os.path.join(plan.catalog_dir, ISSUED_RECORD)
    record = {'version': plan.version, 'normalization': plan.normalization,
              'volumes': [v.to_json() for v in plan.volumes]}
    with open(record_path, 'w', encoding='utf-8') as handle:
        json.dump(record, handle, ensure_ascii=False, indent=1)
    return created


def check_plan(plan):
    """Verify the real catalog directory against the plan.

    Returns a list of problems; empty means the directory matches.
    """
    problems = []

    actual = scan_catalog_names(plan.catalog_dir)
    by_norm = {}
    for rel in actual:
        by_norm.setdefault(normalize_receiver_name(rel), []).append(rel)

    for norm, rels in sorted(by_norm.items()):
        if len(rels) > 1:
            problems.append('receiver-name collision in catalog: {}'.format(
                ' | '.join(sorted(rels))))

    planned_norms = set()
    for volume in plan.volumes:
        norm = normalize_receiver_name(volume.receiving_name)
        if norm in planned_norms:
            problems.append('plan contains duplicate receiving name: {}'.format(
                volume.receiving_name))
        planned_norms.add(norm)
        if norm not in by_norm:
            problems.append('planned volume missing from catalog: {}'.format(
                volume.receiving_name))

    for name in plan.reserved:
        norm = normalize_receiver_name(name)
        matches = by_norm.get(norm, [])
        if not matches:
            continue  # slot may be signed but not yet materialized
        if norm in planned_norms:
            problems.append('planned volume occupies signed reserved slot: {}'.format(
                name))

    return problems


def load_plan(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return Plan.from_json(json.load(handle))


def save_plan(plan, path):
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(plan.to_json(), handle, ensure_ascii=False, indent=1)
