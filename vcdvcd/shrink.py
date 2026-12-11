"""
Size constrained VCD re-verification short rolls with look-back credentials.

The regression flow has two kinds of assertions:

* time assertions: a signal must hold a value at a (possibly change-less)
  timestamp;
* event assertions: when an original simulation occurrence (a value change
  package) fires, a bypass signal must hold a value.

A short roll keeps whole original transfer packages (each individual VCD value
change record) or omits them whole.  The fixed header, declarations, the
opening initial value section and independent, change-less timestamps are free
and never count against the package budget.

This module streams the original VCD in one pass, keeps records only for the
signals and anchor occurrences named by the work order (memory is independent
of the total tick span and of unrelated signal churn), solves the minimum cost
package subset exactly in linear time, then writes:

* a standards compliant short VCD that opens on its own, and
* a JSON ticket (look-back credential) recording source byte boundaries,
  costs, original occurrence numbers and assertion evidence.

The verifier never opens the original roll: the short VCD plus its ticket are
enough to re-check every assertion offline.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os

SCHEMA_VERSION = '1.0'

_SCALAR_FIRST = set('01xzXZ')
_VECTOR_FIRST = set('bBrR')
_DUMP_KEYWORDS = (b'$dumpvars', b'$dumpall', b'$dumpon', b'$dumpoff')


class ShrinkError(Exception):
    """Raised when a work order or a VCD input is invalid."""


class Record:
    """One indexed original transfer package (a single value change).

    Only packages touching a queried signal or carrying a named anchor
    occurrence are materialised, so memory stays bounded by the work order
    rather than by the total number of changes.
    """

    __slots__ = (
        'occ', 'time', 'identifier', 'value',
        'start', 'end', 'cost',
    )

    def __init__(self, occ, time, identifier, value, start, end, cost):
        self.occ = occ
        self.time = time
        self.identifier = identifier
        self.value = value
        self.start = start
        self.end = end
        self.cost = cost

    def as_ticket_entry(self, references):
        return {
            'occurrence': self.occ,
            'time': self.time,
            'identifier': self.identifier,
            'references': list(references),
            'value': self.value,
            'source_start': self.start,
            'source_end': self.end,
            'source_bytes': self.end - self.start,
            'cost': self.cost,
        }


class Index:
    """Streaming, byte accurate index of one original VCD roll."""

    def __init__(self, source_path):
        self.source_path = source_path
        self.header_end = 0
        self.init_start = None
        self.init_end = None
        self.references_to_ids = {}
        self.id_to_references = {}
        self.id_size = {}
        self.records = []
        self.by_occ = {}
        self.by_id = {}
        self.independent_marks = {}
        self.init_values = {}
        self.unassigned = set()
        self.total_packages = 0
        self.total_bytes = 0
        self.total_cost = 0
        self.endtime = 0
        self.source_sha256 = None

    def resolve(self, signal_name):
        if signal_name not in self.references_to_ids:
            raise ShrinkError(
                'signal {!r} is not declared in {!r}'.format(
                    signal_name, self.source_path))
        return self.references_to_ids[signal_name]

    def original_value(self, identifier, cutoff_occ, cutoff_time, by_time):
        """Value an identifier genuinely had in the original roll at a point.

        Time points pass ``by_time=True`` and ``cutoff_occ=None``; event points
        pass the anchor occurrence and ``by_time=False`` so same-timestamp
        changes ordered after the anchor are excluded.
        """
        history = self.by_id.get(identifier, ())
        active = None
        for record in history:
            if by_time:
                if record.time <= cutoff_time and (
                        active is None or record.occ > active.occ):
                    active = record
            else:
                if record.occ < cutoff_occ and (
                        active is None or record.occ > active.occ):
                    active = record
        if active is not None:
            return active.value, active
        if identifier in self.init_values:
            return self.init_values[identifier], None
        return None, None


def _split_change_token(token):
    """Return (value, identifier) for one scalar/vector/real change token."""
    if token[0] in _SCALAR_FIRST:
        return token[0], token[1:]
    if token[0] in _VECTOR_FIRST:
        parts = token[1:].split(None, 1)
        if len(parts) != 2:
            raise ShrinkError('malformed vector change token: {!r}'.format(token))
        return token[0] + parts[0], parts[1]
    raise ShrinkError('unsupported value change token: {!r}'.format(token))


def _normalise(value):
    if value is None:
        return None
    if len(value) > 1 and value[0] in 'bB':
        return value[1:]
    return value


class _WorkOrder:
    def __init__(self, payload):
        if not isinstance(payload, dict):
            raise ShrinkError('work order must be a JSON object')
        self.name = payload.get('name', 'delivery')
        self.capacity = self._non_negative_int(payload, 'capacity')
        self.time_assertions = self._assertions(
            payload.get('time_assertions', []), ('signal', 'time', 'expect'))
        self.event_assertions = self._assertions(
            payload.get('event_assertions', []),
            ('occurrence', 'bypass_signal', 'expect'))
        self.independent_times = set(
            int(t) for t in payload.get('independent_times', []))
        for assertion in self.time_assertions:
            self.independent_times.add(int(assertion['time']))
        raw_costs = payload.get('costs', {})
        self.costs = self._costs(raw_costs)

    @staticmethod
    def _non_negative_int(payload, key):
        if key not in payload:
            raise ShrinkError('work order is missing {!r}'.format(key))
        value = payload[key]
        if not isinstance(value, int) or value < 0:
            raise ShrinkError('{!r} must be a non-negative integer'.format(key))
        return value

    @staticmethod
    def _assertions(raw, required_keys):
        if not isinstance(raw, list):
            raise ShrinkError('assertion entries must form a list')
        normalised = []
        for entry in raw:
            if not isinstance(entry, dict) or any(
                    key not in entry for key in required_keys):
                raise ShrinkError(
                    'assertion entry {} is missing keys {}'.format(
                        entry, required_keys))
            normalised.append(dict(entry))
        return normalised

    @staticmethod
    def _costs(raw):
        if isinstance(raw, dict):
            return {int(k): int(v) for k, v in raw.items()}
        if isinstance(raw, list):
            return {i + 1: int(v) for i, v in enumerate(raw)}
        if raw in (None, {}):
            return {}
        raise ShrinkError('costs must be an object or a list')


def load_work_order(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return _WorkOrder(json.load(handle))


def index_vcd(source_path, work_order):
    """Single streaming pass producing a sparse :class:`Index`.

    Memory is O(changes of queried signals + named anchor occurrences + named
    timestamps); the tick span and the churn of unrelated signals do not cost
    memory, which keeps huge empty windows as cheap as dense ones.
    """
    index = Index(source_path)
    anchor_occs = set(
        int(entry['occurrence']) for entry in work_order.event_assertions)
    queried = set()
    queried_built = False
    hasher = hashlib.sha256()

    with open(source_path, 'rb') as handle:
        in_header = True
        in_init_block = False
        in_extra_dump_block = False
        in_comment = False
        hierarchy = []
        current_time = 0
        occ = 0

        while True:
            line_start = handle.tell()
            line = handle.readline()
            if line == b'':
                break
            hasher.update(line)
            stripped = line.strip()

            if in_header:
                if stripped.startswith(b'$scope'):
                    hierarchy.append(stripped.split()[2].decode('utf-8'))
                    continue
                if stripped.startswith(b'$upscope'):
                    hierarchy.pop()
                    continue
                if stripped.startswith(b'$var'):
                    parts = stripped.split()
                    identifier = parts[3].decode('ascii')
                    leaf = b' '.join(parts[4:-1]).decode('utf-8')
                    name = '.'.join(hierarchy + [leaf]) if hierarchy else leaf
                    index.references_to_ids[name] = identifier
                    index.id_to_references.setdefault(identifier, []).append(name)
                    index.id_size[identifier] = parts[2].decode('ascii')
                    index.unassigned.add(identifier)
                    continue
                if stripped.startswith(b'$enddefinitions'):
                    in_header = False
                    index.header_end = handle.tell()
                    for assertion in work_order.time_assertions:
                        queried.add(index.resolve(assertion['signal']))
                    for assertion in work_order.event_assertions:
                        queried.add(index.resolve(assertion['bypass_signal']))
                    queried_built = True
                    continue
                continue

            if stripped == b'' :
                continue

            if stripped.startswith(b'$comment'):
                in_comment = not stripped.endswith(b'$end')
                continue
            if in_comment:
                if stripped.endswith(b'$end'):
                    in_comment = False
                continue

            if stripped.startswith(_DUMP_KEYWORDS):
                if index.init_start is None:
                    in_init_block = True
                    index.init_start = line_start
                else:
                    in_extra_dump_block = True
                continue
            if in_init_block:
                if stripped == b'$end':
                    in_init_block = False
                    index.init_end = handle.tell()
                    continue
                token_start = line_start + line.index(stripped)
                token_end = token_start + len(stripped)
                value, identifier = _split_change_token(
                    stripped.decode('ascii'))
                index.init_values[identifier] = _normalise(value)
                index.unassigned.discard(identifier)
                continue
            if in_extra_dump_block:
                if stripped == b'$end':
                    in_extra_dump_block = False
                    continue
                token_start = line_start + line.index(stripped)
                token_end = token_start + len(stripped)
                occ = _index_change(
                    index, work_order, queried, anchor_occs, occ,
                    current_time, stripped, token_start, token_end)
                continue

            if stripped.startswith(b'#'):
                pieces = stripped.split()
                current_time = int(pieces[0][1:])
                index.endtime = max(index.endtime, current_time)
                if current_time in work_order.independent_times:
                    index.independent_marks[current_time] = line_start
                search_from = 0
                for token in pieces[1:]:
                    token_start = line.index(token, search_from) + line_start
                    token_end = token_start + len(token)
                    occ = _index_change(
                        index, work_order, queried, anchor_occs, occ,
                        current_time, token, token_start, token_end)
                    search_from = token_start - line_start + len(token)
                continue

            token_start = line.index(stripped) + line_start
            token_end = token_start + len(stripped)
            occ = _index_change(
                index, work_order, queried, anchor_occs, occ,
                current_time, stripped, token_start, token_end)

    index.source_sha256 = hasher.hexdigest()

    if anchor_occs and max(anchor_occs) > index.total_packages:
        missing = sorted(
            n for n in anchor_occs
            if n not in index.by_occ and n > index.total_packages)
        if missing:
            raise ShrinkError(
                'anchor occurrence(s) {} do not exist in the roll'.format(missing))
    if not queried_built:
        raise ShrinkError('roll has no $enddefinitions header')
    if index.init_start is None:
        index.init_start = index.header_end
        index.init_end = index.header_end
    return index


def _index_change(index, work_order, queried, anchor_occs, occ,
                  current_time, token_bytes, start, end):
    occ += 1
    index.total_packages += 1
    token_text = token_bytes.decode('ascii')
    value, identifier = _split_change_token(token_text)
    cost = work_order.costs.get(occ, end - start)
    index.total_cost += cost
    index.total_bytes += end - start

    is_anchor = occ in anchor_occs
    if identifier in queried or is_anchor:
        record = Record(
            occ=occ,
            time=current_time,
            identifier=identifier,
            value=_normalise(value),
            start=start,
            end=end,
            cost=cost,
        )
        index.records.append(record)
        index.by_occ[occ] = record
        index.by_id.setdefault(identifier, []).append(record)
    return occ


def solve(index, work_order):
    """Compute the minimum cost feasible retained package set.

    Packages of different signals never couple (a package changes exactly one
    identifier), so the global optimum is the sum of independent per-signal
    optima.  For one signal a short dynamic program walks its changes in
    occurrence order:

    * a state is the newest retained change (or the opening initialisation /
      unassigned sentinel), only its current value matters for later reads;
    * omitting a change keeps the state for free, retaining it makes that
      change the state and adds its cost (the cheapest retain is the cheapest
      current state plus the package cost, so the program is linear);
    * every read point prunes states whose value differs from what the
      original roll held there;
    * anchor packages are mandatory: omitting them is forbidden.

    Ties are broken deterministically; any minimum cost result is compliant.
    """
    read_points = {}
    mandatory = {}
    demands = []

    for entry in work_order.time_assertions:
        identifier = index.resolve(entry['signal'])
        expected = _normalise(entry['expect'])
        original, _active = index.original_value(
            identifier, None, int(entry['time']), by_time=True)
        if original != expected:
            raise ShrinkError(
                'time assertion {signal}@{time} expects {expect!r} but the '
                'original roll holds {actual!r}'.format(
                    signal=entry['signal'], time=entry['time'],
                    expect=expected, actual=original))
        read_points.setdefault(identifier, []).append({
            'boundary': int(entry['time']),
            'mode': 'time',
            'expect': expected,
            'desc': _describe(entry),
        })
        demands.append({
            'assertion': _describe(entry),
            'retain': [],
            'omit': [],
        })

    for entry in work_order.event_assertions:
        anchor_occ = int(entry['occurrence'])
        if anchor_occ not in index.by_occ:
            raise ShrinkError(
                'anchor occurrence {} is not indexed (it changes no queried '
                'signal and is not an anchor)'.format(anchor_occ))
        anchor = index.by_occ[anchor_occ]
        identifier = index.resolve(entry['bypass_signal'])
        expected = _normalise(entry['expect'])
        original, _active = index.original_value(
            identifier, anchor_occ, None, by_time=False)
        if original != expected:
            raise ShrinkError(
                'event assertion at occurrence {} expects {signal}={expect!r} '
                'but the original roll holds {actual!r}'.format(
                    anchor_occ, signal=entry['bypass_signal'],
                    expect=expected, actual=original))
        read_points.setdefault(identifier, []).append({
            'boundary': anchor_occ,
            'mode': 'event',
            'expect': expected,
            'desc': _describe(entry),
        })
        reasons = mandatory.setdefault(anchor_occ, [anchor, []])[1]
        reasons.append(_describe(entry))
        demands.append({
            'assertion': _describe(entry),
            'anchor': anchor_occ,
            'retain': [anchor_occ],
            'omit': [],
        })

    involved = set(read_points)
    for anchor, _reasons in mandatory.values():
        involved.add(anchor.identifier)
    chosen = {}
    required_cost = 0

    for identifier in involved:
        history = index.by_id.get(identifier, [])
        mandatory_indices = {
            i for i, record in enumerate(history)
            if record.occ in mandatory}
        points = sorted(
            read_points.get(identifier, []),
            key=lambda point: _cutoff(history, point))
        points_at_cutoff = {}
        for point in points:
            points_at_cutoff.setdefault(
                _cutoff(history, point), []).append(point)
        sentinel_value = index.init_values.get(identifier)
        live = [_Node(sentinel_value, 0, None, None)]

        def prune(cutoff):
            nonlocal live
            for point in points_at_cutoff.get(cutoff, ()):
                live = [node for node in live
                        if node.value == point['expect']]
                if not live:
                    raise ShrinkError(
                        'logical conflict for signal {!r}: no retained '
                        'state satisfies {}'.format(
                            identifier, point['desc']))

        prune(0)
        for position, record in enumerate(history, start=1):
            best_parent = min(live, key=lambda node: node.cost)
            retained = _Node(
                record.value,
                best_parent.cost + record.cost,
                record,
                best_parent)
            if (position - 1) in mandatory_indices:
                live = [retained]
            else:
                same_value = [
                    node for node in live if node.value == record.value]
                if not same_value or retained.cost < same_value[0].cost:
                    live = [node for node in live
                            if node.value != record.value] + [retained]
            prune(position)

        if not live:
            raise ShrinkError(
                'logical conflict for signal {!r}: empty solution'.format(
                    identifier))
        winner = min(live, key=lambda node: node.cost)
        required_cost += winner.cost
        node = winner
        while node.record is not None:
            chosen[node.record.occ] = node.record
            node = node.parent

    retained = [chosen[occ] for occ in sorted(chosen)]
    retained_set = set(chosen)

    _verify_retained_set(index, work_order, read_points, retained_set)

    for demand in demands:
        if 'anchor' in demand:
            continue
        entry = next(
            item for item in work_order.time_assertions
            if _describe(item) == demand['assertion'])
        identifier = index.resolve(entry['signal'])
        serving = _serving_occ(
            index, retained_set, identifier, int(entry['time']), 'time')
        if serving is not None:
            demand['retain'] = [serving]
    for demand in demands:
        if 'anchor' not in demand:
            continue
        entry = next(
            item for item in work_order.event_assertions
            if _describe(item) == demand['assertion'])
        identifier = index.resolve(entry['bypass_signal'])
        serving = _serving_occ(
            index, retained_set, identifier,
            int(entry['occurrence']), 'event')
        if serving is not None:
            demand['retain'] = sorted(set(demand['retain'] + [serving]))

    feasible = required_cost <= work_order.capacity
    plan = {
        'feasible': feasible,
        'retained': retained,
        'forced_omit': {},
        'required_cost': required_cost,
        'capacity': work_order.capacity,
        'demands': demands,
    }
    if not feasible:
        plan['shortfall'] = required_cost - work_order.capacity
    return plan


class _Node:
    """Immutable DP state: newest retained change and how we got here."""

    __slots__ = ('value', 'cost', 'record', 'parent')

    def __init__(self, value, cost, record, parent):
        self.value = value
        self.cost = cost
        self.record = record
        self.parent = parent


def _verify_retained_set(index, work_order, read_points, retained_set):
    """Defensive cross-check that the chosen set honours every read point."""
    for anchor_occ in (
            int(entry['occurrence'])
            for entry in work_order.event_assertions):
        if anchor_occ not in retained_set:
            raise ShrinkError(
                'internal error: mandatory anchor occurrence {} was not '
                'retained'.format(anchor_occ))

    for identifier, points in read_points.items():
        history = index.by_id.get(identifier, ())
        sentinel = index.init_values.get(identifier)
        for point in points:
            if point['mode'] == 'time':
                candidates = [
                    record for record in history
                    if record.occ in retained_set
                    and record.time <= point['boundary']]
            else:
                candidates = [
                    record for record in history
                    if record.occ in retained_set
                    and record.occ < point['boundary']]
            if candidates:
                value = max(
                    candidates, key=lambda record: record.occ).value
            else:
                value = sentinel
            if value != point['expect']:
                raise ShrinkError(
                    'internal error: retained set yields {!r} but {} '
                    'requires {!r}'.format(
                        value, point['desc'], point['expect']))


def _cutoff(history, point):
    if point['mode'] == 'time':
        return bisect.bisect_right(
            history, point['boundary'], key=lambda record: record.time)
    return bisect.bisect_left(
        history, point['boundary'], key=lambda record: record.occ)


def _serving_occ(index, retained_set, identifier, boundary, mode):
    candidates = [
        record for record in index.by_id.get(identifier, ())
        if record.occ in retained_set and (
            record.time <= boundary if mode == 'time'
            else record.occ < boundary)]
    if not candidates:
        return None
    return max(candidates, key=lambda record: record.occ).occ


def _describe(entry):
    if 'time' in entry:
        return 'time:{}@{}=={}'.format(
            entry['signal'], entry['time'], entry['expect'])
    return 'event:occ{}:{}=={}'.format(
        entry['occurrence'], entry['bypass_signal'], entry['expect'])


def _read_source_span(handle, start, end):
    handle.seek(start)
    return handle.read(end - start)


def _package_comment(record):
    return (
        '$comment occ={occ} src={start}-{end} cost={cost} $end\n'
    ).format(
        occ=record.occ, start=record.start,
        end=record.end, cost=record.cost).encode('ascii')


def write_delivery(index, work_order, plan, short_vcd_path, ticket_path):
    """Emit the short VCD and its look-back ticket for a feasible plan."""
    if not plan['feasible']:
        raise ShrinkError('refusing to write a delivery for an infeasible plan')

    retained = plan['retained']
    timeline = sorted(
        stamp for stamp in
        set([record.time for record in retained] +
            list(work_order.independent_times))
        if stamp > 0)

    with open(index.source_path, 'rb') as source:
        header = _read_source_span(source, 0, index.header_end)
        init_section = _read_source_span(
            source, index.init_start, index.init_end)

        with open(short_vcd_path, 'wb') as out:
            out.write(header)
            meta = (
                '$comment short-roll schema={schema} name={name} '
                'source-sha256={digest} $end\n'
            ).format(
                schema=SCHEMA_VERSION,
                name=work_order.name,
                digest=index.source_sha256,
            )
            out.write(meta.encode('ascii'))
            out.write(b'#0\n')
            out.write(init_section)
            if not init_section.endswith(b'\n'):
                out.write(b'\n')

            by_time = {}
            for record in retained:
                by_time.setdefault(record.time, []).append(record)

            for record in by_time.get(0, ()):
                out.write(_package_comment(record))
                out.write(_read_source_span(
                    source, record.start, record.end))
                out.write(b'\n')

            for stamp in timeline:
                out.write('#{}\n'.format(stamp).encode('ascii'))
                for record in by_time.get(stamp, ()):
                    out.write(_package_comment(record))
                    payload = _read_source_span(
                        source, record.start, record.end)
                    out.write(payload)
                    out.write(b'\n')

    short_hash = _sha256_file(short_vcd_path)
    ticket = _build_ticket(
        index, work_order, plan, retained, short_vcd_path, short_hash)
    with open(ticket_path, 'w', encoding='utf-8') as handle:
        json.dump(ticket, handle, indent=2, sort_keys=True)
        handle.write('\n')
    return ticket


def _build_ticket(index, work_order, plan, retained, short_vcd_path, short_hash):
    work_order_payload = {
        'name': work_order.name,
        'capacity': work_order.capacity,
        'time_assertions': work_order.time_assertions,
        'event_assertions': work_order.event_assertions,
        'independent_times': sorted(work_order.independent_times),
        'costs': work_order.costs,
    }
    return {
        'schema_version': SCHEMA_VERSION,
        'name': work_order.name,
        'source': {
            'path': os.path.abspath(index.source_path),
            'sha256': index.source_sha256,
            'total_packages': index.total_packages,
            'total_package_bytes': index.total_bytes,
            'total_package_cost': index.total_cost,
            'header_bytes': index.header_end,
            'init_section_bytes': index.init_end - index.init_start,
        },
        'short_roll': {
            'path': os.path.abspath(short_vcd_path),
            'sha256': short_hash,
        },
        'capacity': work_order.capacity,
        'retained_cost': plan['required_cost'],
        'free_sections': [
            'header', 'declarations', 'independent_timestamps',
            'opening_initial_values',
        ],
        'independent_times': sorted(work_order.independent_times),
        'aliases': {
            identifier: refs
            for identifier, refs in sorted(index.id_to_references.items())
            if len(refs) > 1
        },
        'initial_values': dict(sorted(index.init_values.items())),
        'unassigned_identifiers': sorted(index.unassigned),
        'retained_packages': [
            record.as_ticket_entry(
                index.id_to_references.get(record.identifier, ()))
            for record in retained
        ],
        'assertion_demands': plan['demands'],
        'work_order': work_order_payload,
    }


def conflict_report(index, work_order, plan_or_error):
    """Structured explanation when no compliant delivery exists."""
    if isinstance(plan_or_error, ShrinkError):
        return {
            'feasible': False,
            'reason': 'logical_conflict',
            'message': str(plan_or_error),
            'work_order': work_order.name,
            'source': os.path.abspath(index.source_path),
        }
    plan = plan_or_error
    return {
        'feasible': False,
        'reason': 'capacity_exceeded',
        'work_order': work_order.name,
        'source': os.path.abspath(index.source_path),
        'capacity': plan['capacity'],
        'required_cost': plan['required_cost'],
        'shortfall': plan['shortfall'],
        'assertion_demands': plan['demands'],
        'conflicting_occurrences': sorted({
            occ
            for demand in plan['demands']
            for occ in demand['retain']
        }),
    }


def verify_delivery(short_vcd_path, ticket_path):
    """Re-check a short roll offline; the original roll is never opened."""
    with open(ticket_path, 'r', encoding='utf-8') as handle:
        ticket = json.load(handle)
    short_hash = _sha256_file(short_vcd_path)
    checks = []

    def check(name, ok, detail=''):
        checks.append({'check': name, 'ok': bool(ok), 'detail': detail})
        return ok

    check(
        'short_roll_hash',
        short_hash == ticket['short_roll']['sha256'],
        'expected {} got {}'.format(
            ticket['short_roll']['sha256'], short_hash),
    )

    parsed = _parse_short_roll(short_vcd_path)
    ticket_occs = sorted(
        entry['occurrence'] for entry in ticket['retained_packages'])
    check(
        'retained_occurrence_set',
        parsed['occ_order'] == ticket_occs,
        'roll={} ticket={}'.format(parsed['occ_order'], ticket_occs),
    )

    cost = sum(entry['cost'] for entry in ticket['retained_packages'])
    check('retained_cost_matches', cost == ticket['retained_cost'])
    check(
        'within_capacity',
        cost <= ticket['capacity'],
        'cost {} capacity {}'.format(cost, ticket['capacity']),
    )

    for entry in ticket['retained_packages']:
        check(
            'byte_boundary_ordered',
            0 <= entry['source_start'] < entry['source_end'],
            'occ {}'.format(entry['occurrence']),
        )
        record = parsed['by_occ'][entry['occurrence']]
        check(
            'package_value',
            record['value'] == entry['value'],
            'occ {} roll={!r} ticket={!r}'.format(
                entry['occurrence'], record['value'], entry['value']),
        )
        check(
            'package_time',
            record['time'] == entry['time'],
            'occ {} roll={} ticket={}'.format(
                entry['occurrence'], record['time'], entry['time']),
        )

    for entry in ticket['work_order']['time_assertions']:
        actual = _value_at(
            parsed, _resolve_short(parsed, entry['signal']),
            int(entry['time']))
        check(
            'time_assertion:' + _describe(entry),
            actual == _normalise(entry['expect']),
            'actual={!r}'.format(actual),
        )

    for entry in ticket['work_order']['event_assertions']:
        anchor_occ = int(entry['occurrence'])
        identifier = _resolve_short(parsed, entry['bypass_signal'])
        actual = _value_at_occ(parsed, identifier, anchor_occ)
        check(
            'event_assertion:' + _describe(entry),
            actual == _normalise(entry['expect']),
            'actual={!r}'.format(actual),
        )

    ok = all(item['ok'] for item in checks)
    return {'ok': ok, 'checks': checks, 'ticket': ticket}


def _resolve_short(parsed, signal_name):
    if signal_name not in parsed['references_to_ids']:
        raise ShrinkError(
            'short roll does not declare signal {!r}'.format(signal_name))
    return parsed['references_to_ids'][signal_name]


def _value_at(parsed, identifier, time):
    active = None
    for record in parsed['by_id'].get(identifier, ()):
        if record['time'] <= time and (
                active is None or record['occ'] > active['occ']):
            active = record
    if active is not None:
        return active['value']
    if identifier in parsed['init_values']:
        return parsed['init_values'][identifier]
    return None


def _value_at_occ(parsed, identifier, anchor_occ):
    active = None
    for record in parsed['by_id'].get(identifier, ()):
        if record['occ'] < anchor_occ and (
                active is None or record['occ'] > active['occ']):
            active = record
    if active is not None:
        return active['value']
    if identifier in parsed['init_values']:
        return parsed['init_values'][identifier]
    return None


def _parse_short_roll(path):
    """Parse a short roll including the embedded occurrence tags."""
    parsed = {
        'references_to_ids': {},
        'init_values': {},
        'by_occ': {},
        'by_id': {},
        'occ_order': [],
    }
    in_header = True
    in_dump = False
    hierarchy = []
    current_time = 0
    pending_occ = None

    with open(path, 'rb') as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if line == b'':
                continue
            if in_header:
                if line.startswith(b'$scope'):
                    hierarchy.append(line.split()[2].decode('utf-8'))
                    continue
                if line.startswith(b'$upscope'):
                    hierarchy.pop()
                    continue
                if line.startswith(b'$var'):
                    parts = line.split()
                    identifier = parts[3].decode('ascii')
                    leaf = b' '.join(parts[4:-1]).decode('utf-8')
                    name = '.'.join(hierarchy + [leaf]) if hierarchy else leaf
                    parsed['references_to_ids'][name] = identifier
                    parsed['by_id'].setdefault(identifier, [])
                elif line.startswith(b'$enddefinitions'):
                    in_header = False
                continue
            if line.startswith(b'$comment'):
                text = line.decode('ascii')
                if 'occ=' in text:
                    for piece in text.split():
                        if piece.startswith('occ='):
                            pending_occ = int(piece[4:])
                continue
            if line.startswith(b'$dumpvars'):
                in_dump = True
                continue
            if in_dump:
                if line == b'$end':
                    in_dump = False
                    continue
                value, identifier = _split_change_token(line.decode('ascii'))
                parsed['init_values'][identifier] = _normalise(value)
                continue
            if line.startswith(b'#'):
                current_time = int(line[1:])
                continue
            value, identifier = _split_change_token(line.decode('ascii'))
            if pending_occ is None:
                raise ShrinkError(
                    'short roll change without occurrence tag: {!r}'.format(line))
            record = {
                'occ': pending_occ,
                'time': current_time,
                'value': _normalise(value),
            }
            parsed['by_occ'][pending_occ] = record
            parsed['by_id'].setdefault(identifier, []).append(record)
            parsed['occ_order'].append(pending_occ)
            pending_occ = None
    parsed['occ_order'].sort()
    return parsed


def _sha256_file(path):
    hasher = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def pack(source_path, work_order_path, out_dir):
    """End to end helper: index, solve and write one delivery."""
    work_order = load_work_order(work_order_path)
    index = index_vcd(source_path, work_order)
    try:
        plan = solve(index, work_order)
    except ShrinkError as error:
        return None, conflict_report(index, work_order, error)
    if not plan['feasible']:
        return None, conflict_report(index, work_order, plan)

    os.makedirs(out_dir, exist_ok=True)
    short_vcd_path = os.path.join(
        out_dir, '{}.short.vcd'.format(work_order.name))
    ticket_path = os.path.join(
        out_dir, '{}.ticket.json'.format(work_order.name))
    ticket = write_delivery(
        index, work_order, plan, short_vcd_path, ticket_path)
    return (short_vcd_path, ticket_path, ticket), plan
