"""Naming plan solver.

For every series exactly one approved template is chosen so that:

* no two planned receiving names fold to the same receiver-side
  normalized name (including volumes of other series and later
  supplements planned in the same round),
* no planned name collides with fixed names: foreign files already in
  the catalog directory, signed reserved slots, or the issued
  (``current_name``) name of any other volume — a new supplement may not
  take over an original volume's name,
* every already-issued volume keeps its issued name, so previously
  issued catalogs remain reopenable (a template that would rename an
  issued volume is infeasible for that series),

and the total cost (chosen template costs + per-submission costs) is
minimal. If no feasible assignment exists, a rejection report lists the
actual conflicting source books and receiving names.
"""

import os
from dataclasses import dataclass, field

from .manifest import Manifest
from .normalize import NORMALIZATION_VERSION, normalize_receiver_name, is_unsafe_name
from .tracker import ReadTracker

PLAN_VERSION = 1
INTERNAL_IGNORE = '.catalogplan'


# ---------------------------------------------------------------- result

@dataclass
class PlannedVolume:
    series: str
    source: str
    receiving_name: str
    normalized_name: str
    action: str                    # 'keep' | 'submit'
    cost: float

    def to_json(self):
        return self.__dict__.copy()


@dataclass
class Conflict:
    kind: str                      # 'unsafe-name' | 'internal' | 'fixed' |
                                   # 'issued-mismatch' | 'cross' | 'template-error'
    receiving_name: str
    normalized_name: str
    sources: list                  # [{'series':..,'path':..} or {'owner':..,'name':..}]
    detail: str

    def to_json(self):
        return {
            'kind': self.kind,
            'receiving_name': self.receiving_name,
            'normalized_name': self.normalized_name,
            'sources': self.sources,
            'detail': self.detail,
        }


@dataclass
class Plan:
    status: str                    # 'ok' | 'rejected'
    catalog_dir: str
    total_cost: float = 0.0
    assignments: list = field(default_factory=list)   # per-series chosen template
    volumes: list = field(default_factory=list)       # PlannedVolume
    conflicts: list = field(default_factory=list)     # Conflict
    reserved: list = field(default_factory=list)
    read_stats: dict = field(default_factory=dict)
    normalization: str = NORMALIZATION_VERSION
    version: int = PLAN_VERSION

    def to_json(self):
        return {
            'version': self.version,
            'normalization': self.normalization,
            'status': self.status,
            'catalog_dir': self.catalog_dir,
            'total_cost': self.total_cost,
            'assignments': self.assignments,
            'volumes': [v.to_json() for v in self.volumes],
            'conflicts': [c.to_json() for c in self.conflicts],
            'reserved': self.reserved,
            'read_stats': self.read_stats,
        }

    @staticmethod
    def from_json(doc):
        plan = Plan(
            status=doc['status'],
            catalog_dir=doc['catalog_dir'],
            total_cost=doc.get('total_cost', 0.0),
            normalization=doc.get('normalization', NORMALIZATION_VERSION),
            version=doc.get('version', PLAN_VERSION),
        )
        plan.assignments = doc.get('assignments', [])
        plan.volumes = [PlannedVolume(**v) for v in doc.get('volumes', [])]
        plan.conflicts = [Conflict(**c) for c in doc.get('conflicts', [])]
        plan.reserved = doc.get('reserved', [])
        plan.read_stats = doc.get('read_stats', {})
        return plan


# ---------------------------------------------------------------- options

@dataclass
class _Option:
    series: object
    template: object
    volumes: list                  # PlannedVolume
    cost: float
    names: dict                    # normalized -> receiving_name
    order: int                     # template order in manifest (tie break)


def _source(series_id, path):
    return {'series': series_id, 'path': path}


def _owner_source(owner):
    return {'owner': owner['kind'], 'name': owner['name']}


def _build_option(series, template, volume_metas, fixed, submit_cost, order,
                  name_of):
    """Evaluate one template for one series.

    Returns a _Option, or a list of Conflict if the template is infeasible
    for this series on its own (unsafe names, internal collisions,
    collisions with fixed names, issued-name mismatches).
    """
    conflicts = []
    planned = []
    names = {}
    cost = float(template.cost)

    for volume, vol_meta in zip(series.volumes, volume_metas):
        try:
            raw_name = name_of(volume, vol_meta, template)
        except Exception as exc:  # template cannot be evaluated for this book
            conflicts.append(Conflict(
                kind='template-error',
                receiving_name='',
                normalized_name='',
                sources=[_source(series.id, volume.rel_path)],
                detail='template "{}" failed: {}'.format(template.id, exc)))
            continue

        if is_unsafe_name(raw_name):
            conflicts.append(Conflict(
                kind='unsafe-name',
                receiving_name=raw_name,
                normalized_name='',
                sources=[_source(series.id, volume.rel_path)],
                detail='receiving name escapes the catalog directory'))
            continue

        norm = normalize_receiver_name(raw_name)

        if volume.current_name is not None:
            current_norm = normalize_receiver_name(volume.current_name)
            if norm != current_norm:
                conflicts.append(Conflict(
                    kind='issued-mismatch',
                    receiving_name=raw_name,
                    normalized_name=norm,
                    sources=[_source(series.id, volume.rel_path)],
                    detail='template "{}" would rename issued volume "{}" to '
                           '"{}"; issued catalogs must remain reopenable'.format(
                               template.id, volume.current_name, raw_name)))
                continue
            raw_name = volume.current_name
            action, action_cost = 'keep', 0.0
        else:
            action, action_cost = 'submit', float(submit_cost)

        if norm in names:
            conflicts.append(Conflict(
                kind='internal',
                receiving_name=raw_name,
                normalized_name=norm,
                sources=[_source(series.id, volume.rel_path),
                         _source(series.id, names[norm][1])],
                detail='two volumes of series "{}" fold to the same receiving '
                       'name'.format(series.id)))
            continue

        blocking = [owner for owner in fixed.get(norm, [])
                    if not (owner['kind'] == 'issued'
                            and owner.get('path') == volume.rel_path
                            and owner.get('series') == series.id)]
        if blocking:
            conflicts.append(Conflict(
                kind='fixed',
                receiving_name=raw_name,
                normalized_name=norm,
                sources=[_source(series.id, volume.rel_path)]
                        + [_owner_source(owner) for owner in blocking],
                detail='receiving name is occupied by a fixed catalog entry, '
                       'a signed reserved slot, or another volume\'s issued '
                       'name'))
            continue

        names[norm] = (raw_name, volume.rel_path)
        planned.append(PlannedVolume(
            series=series.id,
            source=volume.rel_path,
            receiving_name=raw_name,
            normalized_name=norm,
            action=action,
            cost=action_cost,
        ))
        cost += action_cost

    if conflicts:
        return conflicts
    return _Option(series=series, template=template, volumes=planned,
                   cost=cost, names={k: v[0] for k, v in names.items()},
                   order=order)


# ---------------------------------------------------------------- solver

def _solve(options_by_series):
    """Pick exactly one option per series, conflict free, minimal cost.

    Exact branch-and-bound; deterministic (options visited in
    (cost, manifest order), strictly-better replacements only).
    """
    order = sorted(range(len(options_by_series)),
                   key=lambda i: (len(options_by_series[i]), i))
    sorted_options = [
        sorted(opts, key=lambda o: (o.cost, o.order)) for opts in options_by_series
    ]

    best = {'cost': None, 'assignment': None}
    used = {}
    assignment = [None] * len(options_by_series)

    def dfs(step, acc_cost):
        if best['cost'] is not None and acc_cost >= best['cost']:
            return
        if step == len(order):
            best['cost'] = acc_cost
            best['assignment'] = list(assignment)
            return
        series_index = order[step]
        for option in sorted_options[series_index]:
            if any(norm in used for norm in option.names):
                continue
            for norm in option.names:
                used[norm] = option
            assignment[series_index] = option
            dfs(step + 1, acc_cost + option.cost)
            assignment[series_index] = None
            for norm in option.names:
                del used[norm]

    dfs(0, 0.0)
    return best['assignment'], best['cost']


def _cross_conflicts(chosen):
    """Concrete collisions between the per-series chosen options."""
    conflicts = []
    seen = {}
    for option in chosen:
        for norm, receiving in option.names.items():
            if norm in seen:
                other_option, other_receiving = seen[norm]
                sources = []
                for opt, name in ((other_option, other_receiving), (option, receiving)):
                    for volume in opt.volumes:
                        if volume.normalized_name == norm:
                            sources.append(_source(opt.series.id, volume.source))
                conflicts.append(Conflict(
                    kind='cross',
                    receiving_name=receiving,
                    normalized_name=norm,
                    sources=sources,
                    detail='series "{}" and series "{}" fold to the same '
                           'receiving name (other name: "{}")'.format(
                               other_option.series.id, option.series.id,
                               other_receiving)))
            else:
                seen[norm] = (option, receiving)
    return conflicts


# ---------------------------------------------------------------- driver

def scan_catalog_names(catalog_dir):
    """Relative names of files already present in the catalog directory."""
    names = []
    if not os.path.isdir(catalog_dir):
        return names
    for root, dirs, files in os.walk(catalog_dir):
        dirs.sort()
        for filename in sorted(files):
            full = os.path.join(root, filename)
            rel = os.path.relpath(full, catalog_dir)
            if rel.split(os.sep)[0].startswith(INTERNAL_IGNORE):
                continue
            if filename.startswith(INTERNAL_IGNORE):
                continue
            names.append(rel.replace(os.sep, '/'))
    return names


def build_fixed_names(manifest):
    """Map normalized name -> list of owners for everything immovable."""
    fixed = {}

    def add(norm, owner):
        owners = fixed.setdefault(norm, [])
        if owner not in owners:
            owners.append(owner)

    owned_norms = set()
    for series in manifest.series:
        for volume in series.volumes:
            if volume.current_name:
                owned_norms.add(normalize_receiver_name(volume.current_name))

    for rel in scan_catalog_names(manifest.catalog_dir):
        norm = normalize_receiver_name(rel)
        if norm in owned_norms:
            continue  # this file is one of our own issued volumes
        add(norm, {'kind': 'catalog', 'name': rel})

    for name in manifest.reserved:
        add(normalize_receiver_name(name), {'kind': 'reserved', 'name': name})

    for series in manifest.series:
        for volume in series.volumes:
            if volume.current_name:
                add(normalize_receiver_name(volume.current_name), {
                    'kind': 'issued', 'name': volume.current_name,
                    'series': series.id, 'path': volume.rel_path,
                })
    return fixed


def make_plan(manifest, cache, tracker=None):
    """Build a naming plan for the manifest. Returns a Plan."""
    if tracker is None:
        tracker = ReadTracker()

    volume_count = sum(len(series.volumes) for series in manifest.series)
    fixed = build_fixed_names(manifest)

    options_by_series = []
    infeasible = {}                # series id -> [Conflict]
    for series in manifest.series:
        metas = [cache.get(volume.path, tracker) for volume in series.volumes]

        def name_of(volume, vol_meta, template):
            return cache.get_name(volume.path, template, vol_meta)

        options = []
        series_conflicts = []
        for order, template in enumerate(series.templates):
            result = _build_option(series, template, metas, fixed,
                                   manifest.submit_cost, order, name_of)
            if isinstance(result, list):
                series_conflicts.extend(result)
            else:
                options.append(result)
        options_by_series.append(options)
        if not options:
            infeasible[series.id] = series_conflicts

    stats = {
        'volumes': volume_count,
        'body_reads': tracker.reads,
        'bytes_read': tracker.bytes_read,
        'cache_hits': cache.hits,
        'cache_misses': cache.misses,
        'read_budget': ReadTracker.budget(volume_count),
        'within_budget': tracker.within_budget(volume_count),
    }

    if infeasible:
        conflicts = []
        for series_id, series_conflicts in infeasible.items():
            conflicts.extend(series_conflicts)
        chosen = [opts[0] for opts in
                  (sorted(o, key=lambda x: (x.cost, x.order))
                   for o in options_by_series) if opts]
        conflicts.extend(_cross_conflicts(chosen))
        return Plan(status='rejected', catalog_dir=manifest.catalog_dir,
                    conflicts=conflicts, reserved=list(manifest.reserved),
                    read_stats=stats)

    assignment, total_cost = _solve(options_by_series)
    if assignment is None:
        chosen = [sorted(opts, key=lambda o: (o.cost, o.order))[0]
                  for opts in options_by_series]
        conflicts = _cross_conflicts(chosen)
        return Plan(status='rejected', catalog_dir=manifest.catalog_dir,
                    conflicts=conflicts, reserved=list(manifest.reserved),
                    read_stats=stats)

    plan = Plan(status='ok', catalog_dir=manifest.catalog_dir,
                total_cost=total_cost, reserved=list(manifest.reserved),
                read_stats=stats)
    for series, option in zip(manifest.series, assignment):
        plan.assignments.append({
            'series': series.id,
            'template_id': option.template.id,
            'filename_pattern': option.template.filename_pattern,
            'author_pattern': option.template.author_pattern,
            'template_cost': option.template.cost,
        })
        plan.volumes.extend(option.volumes)
    return plan
