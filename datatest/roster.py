"""Joint submission roster preflight.

The user-facing entry point is :func:`preflight`.  It accepts either a
:class:`Manifest` or a plain mapping that describes two exits (a gate
and a ledger) and returns a :class:`PreflightResult`.

A roster is a set of delivery numbers to withhold.  Every withholding
decision is checked at both exits with the library's real
``validate.order`` method.  The solver returns a cheapest valid roster;
ties are resolved by the caller-supplied priority order.
"""

from __future__ import absolute_import
from __future__ import print_function

import argparse
import json
import sys
from collections import OrderedDict
from numbers import Number

from ._compatibility.collections.abc import Mapping
from ._compatibility.collections.abc import Sequence
from ._utils import string_types
from .validation import ValidationError
from .validation import validate


__all__ = [
    'Entry',
    'Exit',
    'Segment',
    'Manifest',
    'Roster',
    'PreflightResult',
    'preflight',
    'solve',
    'verify_receipts',
    'build_large_example',
    'main',
]


_MISSING = object()
_EXIT_ALIASES = {
    '门禁': 'gate',
    '台账': 'ledger',
}


def _exit_key(name):
    return _EXIT_ALIASES.get(name, name)


def _is_sequence(obj):
    return isinstance(obj, Sequence) and not isinstance(obj, string_types)


def _id_sort_key(value):
    return (value.__class__.__name__, repr(value))


def _mapping_get(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _display_of(item):
    if isinstance(item, Mapping):
        value = _mapping_get(item, ('value', 'display', 'label', 'shown'))
        if value is not None:
            return value
    return item


def _normalize_target(target, name):
    if target is None:
        raise ValueError('{0} requires a target'.format(name))
    if isinstance(target, Mapping) and 'values' in target:
        target = target['values']
    if isinstance(target, string_types):
        target = [target]
    if not _is_sequence(target):
        raise TypeError('{0} target must be a sequence'.format(name))
    return tuple(_display_of(x) for x in target)


class Entry(object):
    """A delivery number as it appears at one exit."""

    __slots__ = ('id', 'value', 'position')

    def __init__(self, id, value, position):
        self.id = id
        self.value = value
        self.position = position

    def as_dict(self):
        return OrderedDict([
            ('id', self.id),
            ('value', self.value),
            ('position', self.position),
        ])

    def __repr__(self):
        return 'Entry({0!r}, {1!r}, {2!r})'.format(
            self.id, self.value, self.position)


class Exit(object):
    """One exit's original order and target values."""

    __slots__ = ('name', 'order', 'target', 'start', 'end')

    def __init__(self, name, order, target, start=None, end=None):
        self.name = name
        self.order = tuple(order)
        self.target = tuple(target)
        self.start = start
        self.end = end

    @classmethod
    def from_data(cls, name, data, entries=None):
        if isinstance(data, cls):
            if data.name == name:
                return data
            return cls(name, data.order, data.target, data.start, data.end)

        if isinstance(data, Mapping):
            order = _mapping_get(
                data, ('order', '原顺序', 'sequence', 'items', 'values'))
            if isinstance(order, Mapping):
                order = [OrderedDict([('id', iid), ('value', value)])
                         for iid, value in order.items()]
            target = _mapping_get(
                data, ('target', '目标', 'targets', 'requirement', 'expected'))
            start = _mapping_get(
                data, ('start', 'begin', 'from', '起始', '起', '起位置'))
            end = _mapping_get(data, ('end', 'stop', 'to', '结束', '止'))
        else:
            order = data
            target = None
            start = None
            end = None
        if order is None or target is None:
            raise ValueError(
                '{0} exit requires order and target'.format(name))
        if isinstance(order, string_types):
            order = [order]
        if not _is_sequence(order):
            raise TypeError('{0}.order must be a sequence'.format(name))
        target = _normalize_target(target, name)
        if start is not None:
            start = int(start)
        if end is not None:
            end = int(end)

        resolved = []
        for local_position, item in enumerate(order):
            iid, value, explicit_position = cls._resolve_item(
                item, name, entries)
            if explicit_position is None:
                position = local_position
                if start is not None:
                    position += start
            else:
                position = explicit_position
            resolved.append(Entry(iid, value, position))
        return cls(name, resolved, target, start, end)

    @staticmethod
    def _resolve_item(item, exit_name, entries):
        explicit_position = None
        if isinstance(item, Entry):
            return item.id, item.value, item.position
        if isinstance(item, Mapping):
            iid = _mapping_get(
                item, ('id', 'number', 'delivery', '送达号', 'key', 'entry'))
            value = _mapping_get(
                item, ('value', 'display', 'label', 'shown', exit_name,
                       _exit_key(exit_name)))
            explicit_position = _mapping_get(
                item, ('position', 'index', 'pos', '原位置', '原序号'))
            if iid is None:
                iid = value
            if iid is None:
                raise ValueError(
                    'each ordered item needs an id: {0!r}'.format(item))
        elif _is_sequence(item) and len(item) == 2:
            iid, value = item
        else:
            iid, value = item, _MISSING

        if value is _MISSING or value is None:
            value = Exit._entry_value(entries, iid, exit_name)
        if value is _MISSING or value is None:
            value = iid
        if explicit_position is not None:
            explicit_position = int(explicit_position)
        return iid, value, explicit_position

    @staticmethod
    def _entry_value(entries, iid, exit_name):
        if not isinstance(entries, Mapping) or iid not in entries:
            return _MISSING
        entry = entries[iid]
        if isinstance(entry, Mapping):
            value = _mapping_get(
                entry, (exit_name, _exit_key(exit_name),
                        'value', 'display', 'label', 'shown'))
        else:
            value = entry
        return value

    def held(self, held_ids):
        return tuple(x for x in self.order if x.id in held_ids)

    def retained(self, held_ids):
        return tuple(x for x in self.order if x.id not in held_ids)

    def values_for(self, held_ids):
        return [x.value for x in self.order if x.id not in held_ids]

    def difference_position(self, retained_index, held_ids):
        """Translate a validate.order index into an original end position.

        ``retained_index`` is the index in the post-hold data sequence.
        The index is mapped back to the nearest retained original item;
        if the point falls inside a withheld run, the run's original
        position is returned so the receipt can still identify the
        withheld delivery that caused it.
        """
        retained = self.retained(held_ids)
        if not retained:
            if self.order:
                return self.order[0].position
            return self.start if self.start is not None else 0

        if retained_index < 0:
            return retained[0].position
        if retained_index < len(retained):
            retained_position = retained[retained_index].position
            withheld_positions = [
                x.position for x in self.held(held_ids)
                if x.position < retained_position]
            if withheld_positions:
                return max(withheld_positions)
            return retained_position

        return retained[-1].position

    def positions(self):
        positions = OrderedDict()
        for item in self.order:
            positions.setdefault(item.id, item.position)
        return positions

    def as_dict(self):
        result = OrderedDict([
            ('order', [x.as_dict() for x in self.order]),
            ('target', list(self.target)),
        ])
        if self.start is not None:
            result['start'] = self.start
        if self.end is not None:
            result['end'] = self.end
        return result


class Segment(object):
    """A independently validated batch segment."""

    __slots__ = ('name', 'exits')

    def __init__(self, name, exits):
        self.name = name
        self.exits = OrderedDict(exits.items())

    @classmethod
    def from_data(cls, data, fallback_name=None, entries=None):
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError('segment must be a mapping or Segment')

        name = _mapping_get(
            data, ('name', 'segment', 'id', 'batch'), fallback_name)
        if name is None:
            raise ValueError('segment requires a name')

        exit_data = data.get('exits')
        if exit_data is None:
            exit_data = OrderedDict()
            for exit_name in ('gate', 'ledger', '门禁', '台账'):
                if exit_name in data:
                    exit_data[exit_name] = data[exit_name]
            for key, value in data.items():
                for suffix in ('_target', '_目标'):
                    if key.endswith(suffix):
                        exit_name = key[:-len(suffix)]
                        if exit_name in exit_data and isinstance(
                                exit_data[exit_name], Mapping):
                            spec = OrderedDict(exit_data[exit_name])
                            spec.setdefault('target', value)
                            exit_data[exit_name] = spec
                        elif exit_name in exit_data:
                            exit_data[exit_name] = OrderedDict([
                                ('order', exit_data[exit_name]),
                                ('target', value),
                            ])
                        break
        if not isinstance(exit_data, Mapping):
            raise TypeError('segment exits must be a mapping')

        merged_entries = {}
        local_entries = data.get('entries')
        if isinstance(local_entries, Mapping):
            merged_entries.update(local_entries)
        if isinstance(entries, Mapping):
            for iid, entry in entries.items():
                if iid not in merged_entries:
                    merged_entries[iid] = entry
                elif isinstance(merged_entries[iid], Mapping) and isinstance(entry, Mapping):
                    combined = OrderedDict(entry)
                    combined.update(merged_entries[iid])
                    merged_entries[iid] = combined

        exits = OrderedDict()
        for exit_name, spec in exit_data.items():
            exits[_exit_key(exit_name)] = Exit.from_data(
                _exit_key(exit_name), spec, merged_entries)
        if not exits:
            raise ValueError('segment {0!r} has no exits'.format(name))
        return cls(name, exits)

    @property
    def ids(self):
        ids = set()
        for exit_ in self.exits.values():
            ids.update(x.id for x in exit_.order)
        return frozenset(ids)

    def as_dict(self):
        return OrderedDict([
            ('name', self.name),
            ('exits', OrderedDict(
                (name, exit_.as_dict()) for name, exit_ in self.exits.items())),
        ])


class _UnionFind(object):
    def __init__(self, items):
        self.parent = dict((item, item) for item in items)

    def find(self, item):
        parent = self.parent
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != item:
            next_item = parent[item]
            parent[item] = root
            item = next_item
        return root

    def union(self, left, right):
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


class _AtomicGroup(object):
    __slots__ = ('ids', 'cost', 'enabled', 'root')

    def __init__(self, root, ids, cost, enabled):
        self.root = root
        self.ids = tuple(ids)
        self.cost = cost
        self.enabled = enabled


class _ComponentSolution(object):
    __slots__ = ('segments', 'held', 'cost', 'valid', 'validations')

    def __init__(self, segments, held, cost, valid, validations):
        self.segments = tuple(segments)
        self.held = frozenset(held)
        self.cost = cost
        self.valid = valid
        self.validations = validations


class _Validation(object):
    __slots__ = ('valid', 'differences', 'error', 'held_ids')

    def __init__(self, valid, differences, error=None, held_ids=None):
        self.valid = valid
        self.differences = tuple(differences)
        self.error = error
        self.held_ids = frozenset(held_ids or ())


class Manifest(object):
    """A collection of segments plus hold fees and binding constraints.

    Parameters accept two exits by default (``gate`` and ``ledger``), but
    arbitrary exit names can be supplied through each segment's ``exits``
    mapping.
    """

    def __init__(self, segments=None, entries=None, fees=None, holdable=None,
                 bindings=None, locks=None, priority=None):
        self._segments = OrderedDict()
        self.entries = entries or {}
        self.fees = self._normalize_fees(fees)
        if holdable is None:
            self.holdable = None
        else:
            self.holdable = frozenset(holdable)
        self.bindings = []
        self.locks = set()
        self.priority = tuple(priority or ())
        self._cache = {}
        self._last_recomputed = ()
        self._last_reused = ()

        if segments is not None:
            self.add_segments(segments)
        if bindings:
            for group in bindings:
                self.add_binding(group)
        if locks:
            for iid in locks:
                self.lock(iid)

    def as_dict(self):
        return OrderedDict([
            ('entries', self.entries),
            ('segments', [segment.as_dict()
                          for segment in self._segments.values()]),
            ('fees', dict(self.fees)),
            ('holdable', (None if self.holdable is None
                          else sorted(self.holdable, key=_id_sort_key))),
            ('bindings', [list(group) for group in self.bindings]),
            ('locks', sorted(self.locks, key=_id_sort_key)),
            ('priority', list(self.priority)),
        ])

    @property
    def segments(self):
        return tuple(self._segments.values())

    @staticmethod
    def _normalize_fees(fees):
        if fees is None:
            return OrderedDict()
        if not isinstance(fees, Mapping):
            raise TypeError('fees must be a mapping of id to fee')
        normalized = OrderedDict()
        for iid, fee in fees.items():
            if not isinstance(fee, Number):
                raise TypeError('fee for {0!r} must be a number'.format(iid))
            if fee < 0:
                raise ValueError('fee for {0!r} must not be negative'.format(iid))
            normalized[iid] = fee
        return normalized

    @classmethod
    def from_data(cls, data, **kwds):
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError('manifest must be a mapping or Manifest')

        entries = data.get('entries', kwds.pop('entries', None))
        fees = data.get('fees', data.get('costs', kwds.pop('fees', None)))
        holdable = data.get('holdable', data.get('withholdable',
                           kwds.pop('holdable', None)))
        bindings = data.get('bindings', data.get('bound',
                           kwds.pop('bindings', None)))
        locks = data.get('locks', data.get('locked',
                         kwds.pop('locks', None)))
        priority = data.get('priority', data.get('priorities',
                        kwds.pop('priority', None)))

        segments = data.get('segments')
        if segments is None:
            if any(name in data for name in (
                    'gate', 'ledger', '门禁', '台账', 'exits')):
                segments = [data]
            else:
                segments = []
        return cls(segments=segments, entries=entries, fees=fees,
                   holdable=holdable, bindings=bindings, locks=locks,
                   priority=priority, **kwds)

    def add_segment(self, segment, entries=None):
        parsed = Segment.from_data(
            segment, 'S{0}'.format(len(self._segments) + 1),
            entries if entries is not None else self.entries)
        if parsed.name in self._segments:
            raise ValueError('duplicate segment name {0!r}'.format(parsed.name))
        self._segments[parsed.name] = parsed
        return parsed

    def add_segments(self, segments, entries=None):
        if isinstance(segments, Mapping):
            for name, data in segments.items():
                if isinstance(data, Mapping):
                    if any(key in data for key in ('name', 'segment',
                                                   'exits', 'gate', 'ledger')):
                        self.add_segment(
                            _with_name(data, name), entries=entries)
                    else:
                        self.add_segment(
                            {'name': name, 'exits': data}, entries=entries)
                else:
                    self.add_segment(
                        {'name': name, 'exits': data}, entries=entries)
        else:
            for segment_data in segments:
                self.add_segment(segment_data, entries=entries)

    def add_binding(self, group):
        if isinstance(group, Mapping):
            group = _mapping_get(group, ('items', 'ids', 'members', 'entries'))
        if group is None:
            raise ValueError('binding requires a group of ids')
        ids = tuple(group)
        if len(ids) < 2:
            raise ValueError('a binding needs at least two ids')
        self.bindings.append(ids)
        affected = set()
        for iid in ids:
            for name, segment in self._segments.items():
                if iid in segment.ids:
                    affected.add(name)
        self._invalidate_segments(affected)
        return self

    def lock(self, iid):
        self.locks.add(iid)
        self._invalidate_for_id(iid)
        return self

    def unlock(self, iid):
        self.locks.discard(iid)
        self._invalidate_for_id(iid)
        return self

    def _segments_for_id(self, iid):
        return set(name for name, segment in self._segments.items()
                   if iid in segment.ids)

    def _related_ids(self, iid):
        related = set([iid])
        changed = True
        while changed:
            changed = False
            for group in self.bindings:
                if any(x in related for x in group):
                    new = set(group) - related
                    if new:
                        related.update(new)
                        changed = True
        return related

    def _invalidate_for_id(self, iid):
        related = self._related_ids(iid)
        names = set()
        for related_id in related:
            names.update(self._segments_for_id(related_id))
        self._invalidate_segments(names)

    def _invalidate_segments(self, names):
        if not names:
            self._cache.clear()
            return
        names = set(names)
        for key in list(self._cache):
            if key & names:
                del self._cache[key]

    def set_fee(self, iid, fee):
        if not isinstance(fee, Number):
            raise TypeError('fee must be a number')
        if fee < 0:
            raise ValueError('fee must not be negative')
        self.fees[iid] = fee
        self._invalidate_segments(self._segments_for_id(iid))
        return self

    def set_priority(self, priority):
        self.priority = tuple(priority)
        self._cache.clear()
        return self

    def segment_receipt(self, name, held=None):
        """Return one segment's receipt, independently of other segments."""
        if name not in self._segments:
            raise KeyError(name)
        segment = self._segments[name]
        if held is None:
            return self.solve().receipt.get(name)
        return self._segment_receipt(segment, set(held))

    def original_validation(self, name):
        """Return the original validate.order result for one segment."""
        if name not in self._segments:
            raise KeyError(name)
        segment = self._segments[name]
        records = OrderedDict()
        for exit_name, exit_ in segment.exits.items():
            records[exit_name] = self._run_exit(exit_, set())
        return records

    def solve(self):
        groups = self._atomic_groups()
        components = self._components(groups)

        old_cache = self._cache
        cache = {}
        solutions = []
        recomputed = set()
        reused = set()
        self._solutions = OrderedDict()
        for segment_names in components:
            key = frozenset(segment_names)
            signature = self._component_signature(segment_names, groups)
            entry = old_cache.get(key)
            if entry is not None and entry[0] == signature:
                solution = entry[1]
                reused.update(segment_names)
            else:
                solution = self._solve_component(segment_names, groups)
                recomputed.update(segment_names)
            cache[key] = (signature, solution)
            solutions.append(solution)
            for name in segment_names:
                self._solutions[name] = solution
        self._cache = cache
        self._last_recomputed = tuple(sorted(recomputed))
        self._last_reused = tuple(sorted(reused))

        valid = all(x.valid for x in solutions) and bool(solutions)
        if solutions:
            held = set()
            cost = 0
            for solution in solutions:
                if solution.valid:
                    held.update(solution.held)
                    cost += solution.cost
        else:
            held = set()
            cost = 0
        held = self._ordered_held(held)
        receipt = self._build_receipts(set(held))

        if valid:
            roster = Roster(tuple(held), cost, receipt)
            return PreflightResult(
                True, roster, {}, receipt,
                self._last_recomputed, self._last_reused)
        conflicts = self._build_conflicts(self._solutions, receipt)
        return PreflightResult(
            False, None, conflicts, receipt,
            self._last_recomputed, self._last_reused,
            held=tuple(held))

    def _atomic_groups(self):
        all_ids = set(self.fees)
        if self.holdable is not None:
            all_ids.update(self.holdable)
        all_ids.update(self.locks)
        for binding in self.bindings:
            all_ids.update(binding)
        for segment in self._segments.values():
            all_ids.update(segment.ids)

        uf = _UnionFind(all_ids)
        for binding in self.bindings:
            first = binding[0]
            for other in binding[1:]:
                uf.union(first, other)

        raw_groups = OrderedDict()
        for iid in all_ids:
            raw_groups.setdefault(uf.find(iid), []).append(iid)

        allowed = set(self.fees) if self.holdable is None else set(self.holdable)
        result = []
        for root, ids in raw_groups.items():
            ids = tuple(sorted(ids, key=_id_sort_key))
            enabled = (all(x in allowed for x in ids)
                       and not any(x in self.locks for x in ids))
            cost = sum(self.fees.get(x, 0) for x in ids)
            result.append(_AtomicGroup(root, ids, cost, enabled))
        return result

    def _components(self, groups):
        uf = _UnionFind(self._segments)
        segment_ids = dict((name, segment.ids)
                           for name, segment in self._segments.items())
        for group in groups:
            owners = [name for name, ids in segment_ids.items()
                      if any(iid in ids for iid in group.ids)]
            if owners:
                first = owners[0]
                for other in owners[1:]:
                    uf.union(first, other)
        components = OrderedDict()
        for name in self._segments:
            components.setdefault(uf.find(name), []).append(name)
        return list(components.values())

    def _component_signature(self, segment_names, groups):
        parts = []
        for name in sorted(segment_names, key=str):
            segment = self._segments[name]
            exits = []
            for exit_name, exit_ in segment.exits.items():
                exits.append((
                    exit_name,
                    tuple((x.id, x.value, x.position) for x in exit_.order),
                    exit_.target,
                ))
            parts.append(('segment', name, tuple(exits)))
        for group in groups:
            if any(iid in self._segments[name].ids
                   for name in segment_names for iid in group.ids):
                parts.append(('group', group.ids, group.cost, group.enabled))
        parts.append(('priority', self.priority))
        return repr(parts)

    def _solve_component(self, segment_names, groups):
        seg_ids = dict((name, self._segments[name].ids)
                       for name in segment_names)
        relevant = []
        for group in groups:
            if any(any(iid in seg_ids[name] for iid in group.ids)
                   for name in segment_names):
                relevant.append(group)
        candidates = [x for x in relevant if x.enabled]

        local = dict((name, []) for name in segment_names)
        for index, group in enumerate(candidates):
            for name in segment_names:
                if any(iid in seg_ids[name] for iid in group.ids):
                    local[name].append(index)

        validation_cache = {}

        def validate_segment(name, held):
            held_for_segment = frozenset(
                iid for iid in held if iid in seg_ids[name])
            key = (name, held_for_segment)
            if key not in validation_cache:
                segment = self._segments[name]
                records = OrderedDict()
                valid = True
                for exit_name, exit_ in segment.exits.items():
                    result = self._run_exit(exit_, held_for_segment)
                    records[exit_name] = result
                    if not result.valid:
                        valid = False
                validation_cache[key] = (valid, records)
            return validation_cache[key]

        for name in segment_names:
            valid, _ = validate_segment(name, frozenset())
            if not local[name] and not valid:
                return _ComponentSolution(
                    segment_names, set(), 0, False, {})

        pending = dict((name, len(local[name])) for name in segment_names)
        for name, indices in local.items():
            if not indices:
                pending[name] = 0
        group_segments = []
        for index, group in enumerate(candidates):
            owners = [name for name in segment_names
                      if index in local[name]]
            group_segments.append(owners)

        variable_order = list(range(len(candidates)))
        variable_order.sort(key=lambda index: (
            -len(group_segments[index]),
            candidates[index].cost,
            _id_sort_key(candidates[index].ids),
        ))

        best = {'cost': None, 'held': None, 'key': None}
        state = {'cost': 0, 'held': set()}

        def explore(position):
            if best['cost'] is not None and state['cost'] > best['cost']:
                return
            if position == len(variable_order):
                held = self._ordered_held(state['held'])
                key = self._priority_key(set(held))
                if (best['cost'] is None
                        or state['cost'] < best['cost']
                        or (state['cost'] == best['cost'] and key < best['key'])):
                    best['cost'] = state['cost']
                    best['held'] = frozenset(state['held'])
                    best['key'] = key
                return

            index = variable_order[position]
            group = candidates[index]

            def enter(selected):
                owners = group_segments[index]
                changed = []
                if selected:
                    state['cost'] += group.cost
                    for iid in group.ids:
                        if iid not in state['held']:
                            state['held'].add(iid)
                            changed.append(iid)
                valid = True
                for name in owners:
                    pending[name] -= 1
                    if pending[name] == 0:
                        ok, _ = validate_segment(name, state['held'])
                        if not ok:
                            valid = False
                if valid:
                    explore(position + 1)
                for name in owners:
                    pending[name] += 1
                if selected:
                    for iid in changed:
                        state['held'].remove(iid)
                    state['cost'] -= group.cost

            enter(False)
            enter(True)

        explore(0)
        if best['held'] is None:
            return _ComponentSolution(
                segment_names, set(), 0, False, {})
        validations = {}
        for name in segment_names:
            ok, records = validate_segment(name, best['held'])
            if not ok:
                return _ComponentSolution(
                    segment_names, set(), 0, False, {})
            validations[name] = records
        return _ComponentSolution(
            segment_names, best['held'], best['cost'], True, validations)

    def _run_exit(self, exit_, held_ids):
        data = exit_.values_for(held_ids)
        try:
            validate.order(data, list(exit_.target))
        except ValidationError as err:
            return _Validation(
                False, err.differences, err, held_ids=held_ids)
        return _Validation(True, (), None, held_ids=held_ids)

    def _priority_key(self, held):
        priority = list(self.priority)
        seen = set(priority)
        remaining = set()
        for segment in self._segments.values():
            remaining.update(segment.ids)
        remaining.update(self.fees)
        if self.holdable is not None:
            remaining.update(self.holdable)
        for iid in sorted(remaining - seen, key=_id_sort_key):
            priority.append(iid)
        return tuple(0 if iid in held else 1 for iid in priority)

    def _ordered_held(self, held):
        priority = list(self.priority)
        seen = set(priority)
        rest = sorted(set(held) - seen, key=_id_sort_key)
        ordered = [iid for iid in priority if iid in held]
        ordered.extend(iid for iid in rest if iid in held)
        return ordered

    def _build_receipts(self, held):
        receipt = OrderedDict()
        for name, segment in self._segments.items():
            receipt[name] = self._segment_receipt(segment, held)
        return receipt

    def _segment_receipt(self, segment, held):
        records = OrderedDict()
        for exit_name, exit_ in segment.exits.items():
            held_entries = exit_.held(held)
            retained = exit_.retained(held)
            validation = self._run_exit(exit_, held)
            original = self._run_exit(exit_, frozenset())
            differences = []
            for diff in validation.differences:
                differences.append(self._difference_receipt(
                    diff, exit_, validation.held_ids))
            original_differences = []
            for diff in original.differences:
                original_differences.append(self._difference_receipt(
                    diff, exit_, original.held_ids))
            records[exit_name] = OrderedDict([
                ('segment', segment.name),
                ('exit', exit_name),
                ('visible', True),
                ('original', [x.as_dict() for x in exit_.order]),
                ('original_positions', exit_.positions()),
                ('original_validation', OrderedDict([
                    ('valid', original.valid),
                    ('differences', original_differences),
                ])),
                ('withheld', [x.as_dict() for x in held_entries]),
                ('retained', [x.as_dict() for x in retained]),
                ('target', list(exit_.target)),
                ('validation', OrderedDict([
                    ('valid', validation.valid),
                    ('differences', differences),
                ])),
            ])
        return records

    @staticmethod
    def _difference_receipt(diff, exit_, held_ids):
        kind = diff.__class__.__name__
        args = getattr(diff, 'args', ())
        raw = args[0] if args else None
        if isinstance(raw, (tuple, list)) and len(raw) >= 2:
            raw_position, value = raw[0], raw[1]
        else:
            raw_position, value = None, raw

        retained = exit_.retained(held_ids)
        iid = None
        if isinstance(raw_position, int):
            original_position = exit_.difference_position(
                raw_position, held_ids)
            if kind == 'Extra' and raw_position < len(retained):
                iid = retained[raw_position].id
            elif kind == 'Missing':
                candidates = [x for x in retained
                              if x.value == value]
                if len(candidates) == 1:
                    iid = candidates[0].id
            if iid is None and kind == 'Extra':
                held = exit_.held(held_ids)
                if held and raw_position == 0:
                    iid = held[0].id
            if iid is None:
                for item in exit_.order:
                    if item.position == original_position:
                        iid = item.id
                        break
        else:
            original_position = None
        return OrderedDict([
            ('type', kind),
            ('position', raw_position),
            ('original_position', original_position),
            ('value', value),
            ('id', iid),
        ])

    def _build_conflicts(self, solutions, receipt):
        conflicts = OrderedDict()
        exit_names = []
        for segment in self._segments.values():
            for name in segment.exits:
                if name not in exit_names:
                    exit_names.append(name)
        for exit_name in exit_names:
            records = OrderedDict()
            components = OrderedDict()
            for segment_name, exits in receipt.items():
                if exit_name not in exits:
                    continue
                solution = solutions[segment_name]
                component = tuple(solution.segments)
                if component not in components:
                    components[component] = solution.valid
                if not solution.valid:
                    records[segment_name] = exits[exit_name]
            baseline = OrderedDict()
            for component, ok in components.items():
                segment_name = component[0]
                baseline[segment_name] = receipt[segment_name][exit_name]
            conflicts[exit_name] = OrderedDict([
                ('conflict', bool(records)),
                ('segments', records),
                ('baseline_segments', baseline),
            ])
        return conflicts


class Roster(object):
    """A valid, cost-minimal set of delivery numbers to withhold."""

    __slots__ = ('held', 'cost', 'receipt')

    def __init__(self, held, cost, receipt):
        self.held = tuple(held)
        self.cost = cost
        self.receipt = receipt

    def as_dict(self):
        return OrderedDict([
            ('held', list(self.held)),
            ('cost', self.cost),
            ('receipt', self.receipt),
        ])

    def __repr__(self):
        return 'Roster(held={0!r}, cost={1!r})'.format(
            list(self.held), self.cost)


class PreflightResult(object):
    """The outcome of a preflight solve."""

    __slots__ = ('valid', 'roster', 'conflicts', 'receipt',
                 'recomputed_segments', 'reused_segments', '_held')

    def __init__(self, valid, roster, conflicts, receipt,
                 recomputed_segments=(), reused_segments=(), held=()):
        self.valid = valid
        self.roster = roster
        self.conflicts = conflicts
        self.receipt = receipt
        self.recomputed_segments = tuple(recomputed_segments)
        self.reused_segments = tuple(reused_segments)
        self._held = tuple(held)

    @property
    def held(self):
        if self.roster is not None:
            return self.roster.held
        return self._held

    @property
    def cost(self):
        return self.roster.cost if self.roster is not None else None

    def as_dict(self):
        result = OrderedDict([
            ('valid', self.valid),
            ('held', list(self.held)),
            ('cost', self.cost),
            ('receipt', self.receipt),
            ('conflicts', self.conflicts),
            ('recomputed_segments', list(self.recomputed_segments)),
            ('reused_segments', list(self.reused_segments)),
        ])
        return result

    def __repr__(self):
        if self.valid:
            return 'PreflightResult(valid=True, held={0!r}, cost={1!r})'.format(
                list(self.held), self.cost)
        return 'PreflightResult(valid=False, conflicts={0!r})'.format(
            list(self.conflicts))


def _with_name(data, name):
    copied = OrderedDict(data)
    copied.setdefault('name', name)
    return copied


def preflight(data, **kwds):
    """Return a :class:`PreflightResult` for the given manifest data."""
    manifest = Manifest.from_data(data, **kwds)
    return manifest.solve()


solve = preflight


def verify_receipts(manifest, held, receipt=None):
    """Re-check a roster receipt with ``validate.order`` at every exit.

    Returns a mapping of segment name to the actual ``validate.order``
    result at each exit.  This is intended as an independent, final
    check: it does not trust the solver's cached validation state.
    """
    manifest = Manifest.from_data(manifest)
    held = set(held)
    records = OrderedDict()
    for segment in manifest.segments:
        exits = OrderedDict()
        for exit_name, exit_ in segment.exits.items():
            data = exit_.values_for(held)
            entry = OrderedDict([('data', data)])
            try:
                validate.order(data, list(exit_.target))
            except ValidationError as err:
                entry['valid'] = False
                entry['differences'] = [
                    d.args for d in err.differences]
            else:
                entry['valid'] = True
                entry['differences'] = []
            if receipt is not None:
                reported = receipt.get(segment.name, {}).get(
                    exit_name, {}).get('validation', {})
                entry['matches_receipt'] = (
                    entry['valid'] == reported.get('valid', not entry['valid']))
            exits[exit_name] = entry
        records[segment.name] = exits
    return records


def build_large_example(segment_count=16, bind=False):
    """Build an example of many small, mostly independent segments."""
    segments = []
    fees = OrderedDict()
    entries = {}
    for number in range(1, int(segment_count) + 1):
        prefix = 'S{0:02d}'.format(number)
        first = prefix + 'A'
        second = prefix + 'B'
        action = 'action-{0:02d}'.format(number)
        category = 'category-{0:02d}'.format(number)
        payload = 'payload-{0:02d}'.format(number)
        segments.append({
            'name': prefix,
            'gate': {
                'order': [first, second],
                'target': [action],
            },
            'ledger': {
                'order': [second, first],
                'target': [category],
            },
            'entries': {
                first: {'gate': action, 'ledger': category},
                second: {'gate': action, 'ledger': payload},
            },
        })
        fees[first] = 1
        fees[second] = 9

    manifest = Manifest(segments=segments, entries=entries, fees=fees)
    if bind and segment_count >= 2:
        manifest.add_binding(['S01A', 'S02A'])
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Solve a joint gate/ledger submission roster.')
    parser.add_argument(
        'input', nargs='?',
        help='JSON manifest path (reads stdin when omitted)')
    parser.add_argument(
        '--example', action='store_true',
        help='solve the built-in large example instead of a file')
    parser.add_argument(
        '--lock', action='append', default=[], metavar='ID',
        help='lock a delivery number (may be repeated)')
    parser.add_argument(
        '--bind', action='append', default=[], metavar='IDS',
        help='bind ids supplied as comma-separated values (may be repeated)')
    parser.add_argument(
        '--verify', action='store_true',
        help='re-check the final receipts with validate.order')
    parser.add_argument(
        '--indent', type=int, default=2,
        help='JSON indentation (default: 2)')
    args = parser.parse_args(argv)

    if args.example:
        manifest = build_large_example(bind=False)
    else:
        if args.input:
            with open(args.input) as handle:
                data = json.load(handle)
        else:
            data = json.load(sys.stdin)
        manifest = Manifest.from_data(data)

    for group in args.bind:
        manifest.add_binding([x.strip() for x in group.split(',') if x.strip()])
    for iid in args.lock:
        manifest.lock(iid)

    result = manifest.solve()
    output = result.as_dict()
    if args.verify:
        output['verification'] = verify_receipts(
            manifest, result.held, result.receipt)
    print(json.dumps(output, indent=args.indent,
                     ensure_ascii=False))
    return 0 if result.valid else 1


if __name__ == '__main__':
    sys.exit(main())
