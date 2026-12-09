# -*- coding: utf-8 -*-
"""Scheduling service over sparse legacy records.

The service only has four kinds of records left:

- 开工日 + 月间隔  -- plan start dates and month intervals (``add_plan``);
- 正式重起单       -- formal restart orders (``apply_restart``), which may
  arrive late, i.e. after queries covering their effective dates were
  already issued;
- 零星纸回执       -- sporadic paper receipts (``add_receipt``), either
  named (具名签, tied to a plan) or anonymous (匿名票, no plan name), and
  possibly registered while the paper slip itself is missing (缺失签).

Two legacy conventions for month arithmetic exist (see
``scheduler.calendar_rules``); a plan follows exactly one of them for its
whole lifetime.  When the convention of a plan is not recorded, the
service keeps both possibilities and narrows them with receipt evidence.

A query for a specified date reports, across the whole batch:

- the minimum and maximum attainable due counts (全批可达到的最少与最多
  到期数) over every consistent reading of the uncertain records;
- every true attribution (每种真实归属) of anonymous receipts to plans,
  per connected component of the receipt/plan eligibility graph;
- conflicts (矛盾) traceable to the original paper slips and the affected
  plans -- e.g. two same-day anonymous slips that each match a plan on
  their own but together contend for the same real period;
- the evidence basis (依据) for named slips and missing slips.

Issued query results are immutable: a late restart order never rewrites an
already-published result (晚到的重起单不得改错已发布的历史查询); it only
marks such results superseded, and they stay queryable via ``get_issued``.

Performance: due dates are maintained in incremental indexes
(``self._due`` / ``self._maybe``).  A restart order re-reads only the
affected plan's schedule instead of replaying the whole archive, so a run
of corrections touching a few overlapping plans costs a tiny fraction of a
full replay per correction.  ``stats['plan_reads']`` counts schedule
record reads so the read volume can be audited.
"""
import array
from bisect import bisect_left
from datetime import date

from . import calendar_rules as rules
from .parsing import parse_date

CLAMPED = rules.CLAMPED
ANCHOR = rules.ANCHOR

_BIT = {CLAMPED: 1, ANCHOR: 2}
_CONVENTION_OF_BIT = {1: CLAMPED, 2: ANCHOR}

# Due dates are indexed per absolute month in sorted arrays of packed
# 32-bit ints, so 100k plans x decades of periods stay within a few tens
# of MiB and corrections only touch the affected plan's entries.
_PID_LIMIT = 1 << 17  # up to 131072 plans (十万份 fits with headroom)
_PID_MASK = _PID_LIMIT - 1


def _pack_due(day, pid):
    return (day << 17) | pid


def _pack_maybe(day, pid, convention):
    return (day << 18) | (pid << 1) | (_BIT[convention] - 1)


_SOLUTION_CAP = 256     # max attributions enumerated per component
_ASSIGNMENT_CAP = 64    # max convention assignments enumerated per component
_VIEW_SOLUTION_CAP = 50  # max solutions listed verbatim in a query view


class _Plan(object):
    __slots__ = ('ext_id', 'interval', 'convention', 'segments', 'end_ord',
                 'feasible_mask', 'named_receipts')

    def __init__(self, ext_id, interval, convention, segments, end_ord):
        self.ext_id = ext_id
        self.interval = interval
        self.convention = convention          # None -> legacy convention unknown
        self.segments = segments              # sorted tuple of start ordinals
        self.end_ord = end_ord
        self.feasible_mask = -1               # -1 = dirty, else bitmask of _BIT
        self.named_receipts = None            # lazy list of named receipt ids


class _Receipt(object):
    __slots__ = ('ext_id', 'date_ord', 'pid', 'slip_present')

    def __init__(self, ext_id, date_ord, pid, slip_present):
        self.ext_id = ext_id
        self.date_ord = date_ord
        self.pid = pid                        # internal plan id or None
        self.slip_present = slip_present


class _Component(object):
    """Connected component of anonymous receipts and candidate plans."""
    __slots__ = ('plans', 'unknown', 'receipts', 'solutions', 'conflict',
                 'truncated')

    def __init__(self, plans, unknown, receipts, solutions, conflict,
                 truncated):
        self.plans = plans
        self.unknown = unknown
        self.receipts = receipts
        self.solutions = solutions
        self.conflict = conflict
        self.truncated = truncated


class _Correction(object):
    __slots__ = ('order_id', 'pid', 'start_ord', 'version')

    def __init__(self, order_id, pid, start_ord, version):
        self.order_id = order_id
        self.pid = pid
        self.start_ord = start_ord
        self.version = version


class QueryResult(object):
    """An issued service query result.  Immutable once issued: corrections
    never mutate stored results, so past issuances stay queryable."""
    __slots__ = ('issue_id', 'version', 'date', 'min_due', 'max_due',
                 'deterministic_due', 'components', 'conflicts', 'evidence')

    def __init__(self, issue_id, version, date_, min_due, max_due,
                 deterministic_due, components, conflicts, evidence):
        self.issue_id = issue_id
        self.version = version
        self.date = date_
        self.min_due = min_due
        self.max_due = max_due
        self.deterministic_due = deterministic_due
        self.components = components
        self.conflicts = conflicts
        self.evidence = evidence

    def __repr__(self):
        return ('<QueryResult #%d date=%s due=[%d, %d] conflicts=%d>'
                % (self.issue_id, self.date.isoformat(), self.min_due,
                   self.max_due, len(self.conflicts)))


class SchedulingService(object):
    def __init__(self, horizon=None):
        # Open-ended plans are indexed up to this horizon; keep it beyond
        # any date you intend to query.
        self.horizon_ord = (parse_date(horizon) if horizon is not None
                            else date(2070, 12, 31)).toordinal()
        self._plans = []
        self._pid_of = {}
        # month-indexed packed due-date indexes (sorted lazily, see
        # _bucket_sorted); _maybe covers both conventions of plans whose
        # legacy convention is not recorded
        self._due = {}            # ym -> array('i') of day<<17 | pid
        self._due_dirty = set()
        self._maybe = {}          # ym -> array('i') of day<<18 | pid<<1 | conv
        self._maybe_dirty = set()
        self._receipts = {}
        self._anon_by_date = {}   # ordinal -> [receipt ids] (anonymous slips)
        self._named_by_date = {}  # ordinal -> [receipt ids] (all named slips)
        self._missing_by_date = {}  # ordinal -> [receipt ids] (slip missing)
        self._named_settled = {}  # (pid, ordinal) -> receipt id
        self._components = []
        self._plan_component = {}
        self._components_dirty = True
        self._anomalies = {}      # pid -> conflict dict (named-slip mismatch)
        self._events = 0          # version counter, bumped on every change
        self._corrections = []
        self._issued = {}
        self._issue_seq = 0
        self.stats = {'plan_reads': 0, 'index_entries': 0}

    # ------------------------------------------------------------------
    # record ingestion
    # ------------------------------------------------------------------
    def add_plan(self, plan_id, start, interval_months, convention=None,
                 end=None):
        """Register a plan: 开工日 ``start``, 月间隔 ``interval_months``.

        ``convention`` is ``CLAMPED``, ``ANCHOR`` or ``None`` when the
        legacy convention of the plan is not recorded.  A plan keeps one
        convention for its whole lifetime, across all restart segments.
        """
        if plan_id in self._pid_of:
            raise ValueError('duplicate plan id: %r' % (plan_id,))
        if convention not in (None, CLAMPED, ANCHOR):
            raise ValueError('unknown convention: %r' % (convention,))
        interval = int(interval_months)
        if interval < 1:
            raise ValueError('interval must be a positive number of months')
        start_ord = parse_date(start).toordinal()
        end_ord = (parse_date(end).toordinal() if end is not None
                   else self.horizon_ord)
        if end_ord <= start_ord:
            raise ValueError('plan end must be after its start')
        pid = len(self._plans)
        if pid >= _PID_LIMIT:
            raise ValueError('plan id space exhausted (%d plans)' % pid)
        self._plans.append(_Plan(plan_id, interval, convention,
                                 (start_ord,), end_ord))
        self._pid_of[plan_id] = pid
        self._index_plan(pid)
        self._components_dirty = True
        self._events += 1
        return pid

    def add_receipt(self, receipt_id, when, plan_id=None, slip_present=True):
        """Register a paper receipt (零星纸回执).

        ``plan_id=None`` records an anonymous slip (匿名票).  With
        ``slip_present=False`` the receipt is registered but the paper slip
        itself is missing (缺失签); it settles nothing but is reported as
        evidence.
        """
        if receipt_id in self._receipts:
            raise ValueError('duplicate receipt id: %r' % (receipt_id,))
        date_ord = parse_date(when).toordinal()
        pid = None
        if plan_id is not None:
            if plan_id not in self._pid_of:
                raise ValueError('unknown plan id: %r' % (plan_id,))
            pid = self._pid_of[plan_id]
        self._receipts[receipt_id] = _Receipt(receipt_id, date_ord, pid,
                                              bool(slip_present))
        if not slip_present:
            self._missing_by_date.setdefault(date_ord, []).append(receipt_id)
        elif pid is None:
            self._anon_by_date.setdefault(date_ord, []).append(receipt_id)
            self._components_dirty = True
        else:
            self._named_by_date.setdefault(date_ord, []).append(receipt_id)
            self._named_settled[(pid, date_ord)] = receipt_id
            plan = self._plans[pid]
            if plan.named_receipts is None:
                plan.named_receipts = []
            plan.named_receipts.append(receipt_id)
            plan.feasible_mask = -1
            self._refresh_anomaly(pid)
            self._components_dirty = True
        self._events += 1
        return receipt_id

    def apply_restart(self, order_id, plan_id, new_start):
        """Apply a formal restart order (正式重起单), possibly late.

        Only the affected plan's schedule is re-read and re-indexed; the
        rest of the batch is untouched.  Already issued query results are
        never modified -- they are merely marked superseded where the
        correction overlaps their query date.
        """
        if plan_id not in self._pid_of:
            raise ValueError('unknown plan id: %r' % (plan_id,))
        pid = self._pid_of[plan_id]
        plan = self._plans[pid]
        start_ord = parse_date(new_start).toordinal()
        if start_ord < plan.segments[0]:
            raise ValueError('restart predates the plan start')
        if start_ord >= plan.end_ord:
            raise ValueError('restart falls beyond the plan end')
        self._unindex_plan(pid)
        if start_ord not in plan.segments:
            plan.segments = tuple(sorted(plan.segments + (start_ord,)))
        self._index_plan(pid)
        plan.feasible_mask = -1
        self._refresh_anomaly(pid)
        self._components_dirty = True
        self._events += 1
        self._corrections.append(_Correction(order_id, pid, start_ord,
                                             self._events))
        return self._events

    # ------------------------------------------------------------------
    # due-date index maintenance (incremental; per-plan reads only)
    # ------------------------------------------------------------------
    def _plan_dues(self, plan, convention):
        return rules.iter_due_ym_day(plan.segments, plan.interval,
                                     convention, plan.end_ord)

    @staticmethod
    def _bucket_put(index, dirty, ym, packed):
        bucket = index.get(ym)
        if bucket is None:
            index[ym] = array.array('i', [packed])
        else:
            bucket.append(packed)
            dirty.add(ym)

    @staticmethod
    def _bucket_sorted(index, dirty, ym):
        if ym in dirty:
            index[ym] = array.array('i', sorted(index[ym]))
            dirty.discard(ym)
        return index.get(ym)

    def _index_plan(self, pid):
        plan = self._plans[pid]
        self.stats['plan_reads'] += 1
        if plan.convention is not None:
            for ym, day, _ in self._plan_dues(plan, plan.convention):
                self._bucket_put(self._due, self._due_dirty, ym,
                                 _pack_due(day, pid))
                self.stats['index_entries'] += 1
        else:
            for convention in rules.CONVENTIONS:
                for ym, day, _ in self._plan_dues(plan, convention):
                    self._bucket_put(self._maybe, self._maybe_dirty, ym,
                                     _pack_maybe(day, pid, convention))
                    self.stats['index_entries'] += 1

    def _unindex_plan(self, pid):
        plan = self._plans[pid]
        self.stats['plan_reads'] += 1
        if plan.convention is not None:
            for ym, day, _ in self._plan_dues(plan, plan.convention):
                self._bucket_drop(self._due, self._due_dirty, ym,
                                  _pack_due(day, pid))
                self.stats['index_entries'] -= 1
        else:
            for convention in rules.CONVENTIONS:
                for ym, day, _ in self._plan_dues(plan, convention):
                    self._bucket_drop(self._maybe, self._maybe_dirty, ym,
                                      _pack_maybe(day, pid, convention))
                    self.stats['index_entries'] -= 1

    @staticmethod
    def _bucket_drop(index, dirty, ym, packed):
        bucket = SchedulingService._bucket_sorted(index, dirty, ym)
        if bucket is None:
            return
        pos = bisect_left(bucket, packed)
        if pos < len(bucket) and bucket[pos] == packed:
            bucket.pop(pos)
            if not bucket:
                del index[ym]

    def _due_pids_on(self, date_ord):
        """Internal ids of known-convention plans due on ``date_ord``."""
        day = date.fromordinal(date_ord)
        ym = rules.ym_of(day.year, day.month)
        bucket = self._bucket_sorted(self._due, self._due_dirty, ym)
        if not bucket:
            return []
        low = bisect_left(bucket, day.day << 17)
        high = bisect_left(bucket, (day.day + 1) << 17)
        return [packed & _PID_MASK for packed in bucket[low:high]]

    def _maybe_mask_on(self, date_ord):
        """Map pid -> bitmask of conventions due on ``date_ord``."""
        day = date.fromordinal(date_ord)
        ym = rules.ym_of(day.year, day.month)
        bucket = self._bucket_sorted(self._maybe, self._maybe_dirty, ym)
        if not bucket:
            return {}
        low = bisect_left(bucket, day.day << 18)
        high = bisect_left(bucket, (day.day + 1) << 18)
        due_under = {}
        for packed in bucket[low:high]:
            pid = (packed >> 1) & _PID_MASK
            due_under[pid] = due_under.get(pid, 0) | ((packed & 1) + 1)
        return due_under

    # ------------------------------------------------------------------
    # schedule evaluation helpers
    # ------------------------------------------------------------------
    def _due_on(self, pid, date_ord, convention, count=True):
        plan = self._plans[pid]
        if date_ord < plan.segments[0] or date_ord >= plan.end_ord:
            return False
        if count:
            self.stats['plan_reads'] += 1
        return rules.is_due_on(plan.segments, plan.interval, convention,
                               date_ord)

    def _feasible_mask(self, pid):
        """Bitmask of conventions consistent with the plan's named slips."""
        plan = self._plans[pid]
        if plan.feasible_mask >= 0:
            return plan.feasible_mask
        self.stats['plan_reads'] += 1
        if plan.convention is not None:
            mask = _BIT[plan.convention]
        else:
            mask = 0
            for convention in rules.CONVENTIONS:
                if all(self._due_on(pid, self._receipts[rid].date_ord,
                                    convention, count=False)
                       for rid in (plan.named_receipts or ())):
                    mask |= _BIT[convention]
        plan.feasible_mask = mask
        return mask

    def _refresh_anomaly(self, pid):
        plan = self._plans[pid]
        named = plan.named_receipts or ()
        bad = []
        if plan.convention is not None:
            bad = [rid for rid in named
                   if not self._due_on(pid, self._receipts[rid].date_ord,
                                       plan.convention, count=False)]
        elif named and self._feasible_mask(pid) == 0:
            bad = list(named)
        if bad:
            self._anomalies[pid] = {
                'kind': 'named_mismatch',
                'receipts': list(bad),
                'plans': [plan.ext_id],
                'detail': ('named slip(s) %s do not fall on a due date of '
                           'plan %s under its convention'
                           % (', '.join(map(repr, bad)), plan.ext_id)),
            }
        else:
            self._anomalies.pop(pid, None)

    # ------------------------------------------------------------------
    # anonymous-slip attribution (components + matching)
    # ------------------------------------------------------------------
    def _rebuild_components(self):
        self._components = []
        self._plan_component = {}
        edges = {}
        for rid, rec in self._receipts.items():
            if rec.pid is not None or not rec.slip_present:
                continue
            candidates = set()
            for pid in self._due_pids_on(rec.date_ord):
                if (pid, rec.date_ord) not in self._named_settled:
                    candidates.add(pid)
            for pid, mask in self._maybe_mask_on(rec.date_ord).items():
                if (pid, rec.date_ord) in self._named_settled:
                    continue
                if self._feasible_mask(pid) & mask:
                    candidates.add(pid)
            edges[rid] = candidates
        # union-find over ('r', rid) and ('p', pid) nodes
        parent = {}

        def find(node):
            root = node
            while parent[root] != root:
                root = parent[root]
            while parent[node] != root:
                parent[node], node = root, parent[node]
            return root

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        def touch(node):
            if node not in parent:
                parent[node] = node

        for rid, candidates in edges.items():
            rnode = ('r', rid)
            touch(rnode)
            for pid in candidates:
                pnode = ('p', pid)
                touch(pnode)
                union(rnode, pnode)
        groups = {}
        for node in parent:
            groups.setdefault(find(node), {'plans': set(), 'receipts': set()})
        for rid, candidates in edges.items():
            groups[find(('r', rid))]['receipts'].add(rid)
            for pid in candidates:
                groups[find(('p', pid))]['plans'].add(pid)
        touched_plans = set()
        for group in groups.values():
            component = self._build_component(group['receipts'],
                                              group['plans'], edges)
            for pid in component.plans:
                self._plan_component[pid] = component
            touched_plans.update(component.plans)
            self._components.append(component)
        self.stats['plan_reads'] += len(touched_plans)
        self._components_dirty = False

    def _build_component(self, receipt_ids, plan_ids, edges):
        plans = sorted(plan_ids)
        receipts = sorted(receipt_ids)
        unknown = [pid for pid in plans
                   if self._plans[pid].convention is None]
        ext_plans = [self._plans[pid].ext_id for pid in plans]
        feasible = {}
        infeasible = False
        for pid in unknown:
            mask = self._feasible_mask(pid)
            feasible[pid] = [_CONVENTION_OF_BIT[bit] for bit in (1, 2)
                             if mask & bit]
            if not feasible[pid]:
                infeasible = True
        solutions = []
        truncated = False
        if not infeasible:
            choice_lists = [feasible[pid] for pid in unknown]
            total = 1
            for choices in choice_lists:
                total *= len(choices)
            if total > _ASSIGNMENT_CAP:
                truncated = True
            assignments = self._cap_product(choice_lists, _ASSIGNMENT_CAP)
            for assignment in assignments:
                conv_of = dict(zip(unknown, assignment))
                slots = {}
                for rid in receipts:
                    rec = self._receipts[rid]
                    slots[rid] = []
                    for pid in edges[rid]:
                        if self._plans[pid].convention is None:
                            if not self._due_on(pid, rec.date_ord,
                                                conv_of[pid], count=False):
                                continue
                        slots[rid].append(pid)
                remaining = _SOLUTION_CAP - len(solutions)
                if remaining <= 0:
                    truncated = True
                    break
                for attribution in self._injections(receipts, slots,
                                                    remaining):
                    solutions.append({'conventions': conv_of,
                                      'attribution': attribution})
                if len(solutions) >= _SOLUTION_CAP:
                    truncated = True
                    break
        conflict = None
        if not solutions:
            if infeasible:
                conflict = {
                    'kind': 'inconsistent',
                    'receipts': receipts,
                    'plans': ext_plans,
                    'detail': ('named slips rule out every legacy '
                               'convention for the affected plan(s)'),
                }
            elif not plans:
                conflict = {
                    'kind': 'unattributable',
                    'receipts': receipts,
                    'plans': [],
                    'detail': ('anonymous slip matches no plan schedule in '
                               'the batch'),
                }
            else:
                conflict = {
                    'kind': 'contention',
                    'receipts': receipts,
                    'plans': ext_plans,
                    'detail': ('%d anonymous slip(s) contend for %d real '
                               'period(s) of the affected plan(s)'
                               % (len(receipts),
                                  len({(pid, self._receipts[rid].date_ord)
                                       for rid in receipts
                                       for pid in edges[rid]}))),
                }
        return _Component(plans, unknown, receipts, solutions, conflict,
                          truncated)

    @staticmethod
    def _cap_product(choice_lists, cap):
        assignments = [()]
        for choices in choice_lists:
            assignments = [prefix + (choice,)
                           for prefix in assignments for choice in choices]
            if len(assignments) > cap:
                # keep the tuple length intact: truncate the list, never
                # stop extending, so every plan stays in the assignment
                assignments = assignments[:cap]
        return assignments

    @staticmethod
    def _injections(receipt_ids, slots, cap):
        """Yield up to ``cap`` injections receipt -> distinct plan slot."""
        order = sorted(receipt_ids, key=lambda rid: len(slots[rid]))
        assignment = {}
        used = set()
        produced = [0]

        def backtrack(pos):
            if produced[0] >= cap:
                return
            if pos == len(order):
                produced[0] += 1
                yield dict(assignment)
                return
            rid = order[pos]
            for pid in slots[rid]:
                if pid in used:
                    continue
                used.add(pid)
                assignment[rid] = pid
                yield from backtrack(pos + 1)
                del assignment[rid]
                used.discard(pid)

        yield from backtrack(0)

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def query(self, when):
        """Issue a service query for the specified date.

        Returns a new immutable ``QueryResult`` with the batch-wide minimum
        and maximum attainable due counts, every consistent attribution of
        anonymous slips, conflicts with their original slips and affected
        plans, and the evidence basis for named/missing slips.
        """
        query_date = parse_date(when)
        date_ord = query_date.toordinal()
        if self._components_dirty:
            self._rebuild_components()
        deterministic = len(self._due_pids_on(date_ord))
        due_under = self._maybe_mask_on(date_ord)
        low = high = 0
        for pid, mask in due_under.items():
            if pid in self._plan_component:
                continue
            feasible = self._feasible_mask(pid)
            if not feasible:
                continue
            both = mask & feasible
            if both == feasible:
                low += 1
            if both:
                high += 1
        views = []
        for component in self._components:
            view, comp_low, comp_high = self._component_view(component,
                                                             date_ord)
            low += comp_low
            high += comp_high
            views.append(view)
        conflicts = [view['conflict'] for view in views if view['conflict']]
        conflicts.extend(self._anomalies.values())
        self._issue_seq += 1
        result = QueryResult(
            issue_id=self._issue_seq,
            version=self._events,
            date_=query_date,
            min_due=deterministic + low,
            max_due=deterministic + high,
            deterministic_due=deterministic,
            components=views,
            conflicts=conflicts,
            evidence=self._evidence(date_ord, due_under),
        )
        self._issued[result.issue_id] = result
        return result

    def _component_view(self, component, date_ord):
        view = {
            'plans': [self._plans[pid].ext_id for pid in component.plans],
            'receipts': list(component.receipts),
            'solutions': [],
            'conflict': component.conflict,
            'truncated': component.truncated,
        }
        if component.solutions:
            low = high = None
            for solution in component.solutions:
                count = 0
                conventions = {}
                for pid in component.unknown:
                    convention = solution['conventions'][pid]
                    conventions[self._plans[pid].ext_id] = convention
                    if self._due_on(pid, date_ord, convention):
                        count += 1
                low = count if low is None else min(low, count)
                high = count if high is None else max(high, count)
                if len(view['solutions']) < _VIEW_SOLUTION_CAP:
                    view['solutions'].append({
                        'conventions': conventions,
                        'attribution': {rid: self._plans[pid].ext_id
                                        for rid, pid in
                                        solution['attribution'].items()},
                        'due_on_date': count,
                    })
        else:
            # No consistent attribution: fall back to the per-plan range
            # over feasible conventions (receipt constraints are moot).
            low = high = 0
            for pid in component.unknown:
                feasible = self._feasible_mask(pid)
                if not feasible:
                    continue
                due_mask = 0
                for convention in rules.CONVENTIONS:
                    if self._due_on(pid, date_ord, convention):
                        due_mask |= _BIT[convention]
                if due_mask & feasible == feasible:
                    low += 1
                if due_mask & feasible:
                    high += 1
        view['min_due'] = low
        view['max_due'] = high
        return view, low, high

    def _evidence(self, date_ord, due_under):
        evidence = []
        for rid in self._named_by_date.get(date_ord, ()):
            rec = self._receipts[rid]
            plan_id = self._plans[rec.pid].ext_id
            evidence.append({
                'kind': 'named',
                'receipt': rid,
                'plan': plan_id,
                'basis': ('named slip %r names plan %r; it settles the '
                          'period due on this date' % (rid, plan_id)),
            })
        for rid in self._anon_by_date.get(date_ord, ()):
            evidence.append({
                'kind': 'anonymous',
                'receipt': rid,
                'basis': ('unsigned slip %r; attribution is decided by '
                          'batch-wide consistency' % (rid,)),
            })
        for rid in self._missing_by_date.get(date_ord, ()):
            rec = self._receipts[rid]
            plan_id = (self._plans[rec.pid].ext_id
                       if rec.pid is not None else None)
            evidence.append({
                'kind': 'missing_slip',
                'receipt': rid,
                'plan': plan_id,
                'basis': ('receipt %r is registered but the paper slip is '
                          'missing; it settles nothing' % (rid,)),
            })
        for pid in self._due_pids_on(date_ord):
            if (pid, date_ord) in self._named_settled:
                continue
            plan = self._plans[pid]
            evidence.append({
                'kind': 'missing',
                'plan': plan.ext_id,
                'basis': ('plan %r falls due on this date under its %s '
                          'convention but no named slip is on file'
                          % (plan.ext_id, plan.convention)),
            })
        for pid, mask in due_under.items():
            if pid in self._plan_component:
                continue
            feasible = self._feasible_mask(pid)
            if not feasible or mask & feasible != feasible:
                continue
            if (pid, date_ord) in self._named_settled:
                continue
            plan = self._plans[pid]
            evidence.append({
                'kind': 'missing',
                'plan': plan.ext_id,
                'basis': ('plan %r falls due on this date under every '
                          'feasible legacy convention but no named slip is '
                          'on file' % (plan.ext_id,)),
            })
        return evidence

    # ------------------------------------------------------------------
    # issued-result archive (past issuances stay queryable)
    # ------------------------------------------------------------------
    def get_issued(self, issue_id):
        """Return a previously issued query result, unchanged."""
        return self._issued[issue_id]

    def issued_status(self, issue_id):
        """'current' or 'superseded' (a later correction overlaps the date).

        Superseded results are never rewritten; a fresh ``query`` reflects
        the corrected records while the published result stays queryable.
        """
        result = self._issued[issue_id]
        date_ord = result.date.toordinal()
        for correction in self._corrections:
            newer = correction.version > result.version
            started = correction.start_ord <= date_ord
            if newer and started:
                return 'superseded'
        return 'current'

    def affected_issued(self):
        """Map each restart order to the issued results it overlaps."""
        affected = {}
        for correction in self._corrections:
            hits = []
            for issue_id, result in self._issued.items():
                older = result.version < correction.version
                started = correction.start_ord <= result.date.toordinal()
                if older and started:
                    hits.append(issue_id)
            affected[correction.order_id] = hits
        return affected

    # ------------------------------------------------------------------
    # introspection helpers
    # ------------------------------------------------------------------
    def due_dates(self, plan_id, convention=None):
        """List the plan's due dates (schedule as currently recorded)."""
        pid = self._pid_of[plan_id]
        plan = self._plans[pid]
        convention = convention or plan.convention
        if convention is None:
            raise ValueError('convention required for an uncertain plan')
        return [date.fromordinal(due_ord)
                for _, _, due_ord in self._plan_dues(plan, convention)]

    def feasible_conventions(self, plan_id):
        """Conventions still consistent with the plan's named slips."""
        mask = self._feasible_mask(self._pid_of[plan_id])
        return sorted(_CONVENTION_OF_BIT[bit] for bit in (1, 2)
                      if mask & bit)
