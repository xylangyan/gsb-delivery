"""Versioned, correction-aware archive of gprof2dot profile data.

The archive stores only the raw measurements that gprof2dot consumes:

- one self-time cell (``SAMPLES``, or fractional ``TIME`` seconds for gprof)
  per function;
- one call count (``SAMPLES2``, or ``CALLS`` for gprof) for every ordered pair
  of real functions.

Correction sheets are applied on top of signed snapshots instead of mutating
the archived numbers.  Every derived quantity (cycles, call ratios, integrated
total time ratios, pruning) is recomputed through the *current* gprof2dot
pipeline, so cycle handling, external-entry apportioning and normalization over
the whole profile match gprof2dot exactly.

Recomputation is component scoped: a correction touching one short branch only
reintegrates the affected weakly connected component, and a correction that
merely changes the whole-profile denominator (an isolated self-time cell) is
reflected at query time without touching any other component.
"""

import json

import gprof2dot


SELF_EVENT = gprof2dot.SAMPLES
COUNT_EVENT = gprof2dot.SAMPLES2
SELF_RATIO_EVENT = gprof2dot.TIME_RATIO
TOTAL_RATIO_EVENT = gprof2dot.TOTAL_TIME_RATIO


class RawProfile:
    """Immutable raw measurements of one profile version.

    ``self_time`` maps function id to a non-negative self-time cell (integer
    samples, or fractional seconds for gprof inputs).  ``edge_counts`` maps an
    ordered ``(caller_id, callee_id)`` pair to a positive integer call count.
    Function ids are strings so that corrections and queries can name
    functions directly.
    """

    def __init__(self, self_time=None, edge_counts=None, total=None):
        self.self_time = {}
        for fid, value in (self_time or {}).items():
            number = float(value) if isinstance(value, float) else int(value)
            if number < 0:
                raise ValueError("self time must be non-negative: %r" % (fid,))
            self.self_time[str(fid)] = number
        self.edge_counts = {}
        for (caller, callee), count in (edge_counts or {}).items():
            count = int(count)
            if count < 0:
                raise ValueError("call counts must be non-negative: %r" % ((caller, callee, count),))
            if count == 0:
                # An edge whose count fell to zero no longer exists and must
                # never reach gprof2dot, where it could form a spurious cycle.
                continue
            self.edge_counts[(str(caller), str(callee))] = count
        if total is None:
            total = sum(self.self_time.values())
        self.total = float(total) if isinstance(total, float) else int(total)
        if self.total <= 0:
            raise ValueError("input profile must have a positive total self time")

    def function_ids(self):
        ids = set(self.self_time)
        for caller, callee in self.edge_counts:
            ids.add(caller)
            ids.add(callee)
        return ids

    def to_dict(self):
        return {
            "format": "profarchive-raw/1",
            "total": self.total,
            "self_time": [
                {"id": fid, "self_time": value}
                for fid, value in sorted(self.self_time.items())
            ],
            "edges": [
                {"caller": caller, "callee": callee, "calls": count}
                for (caller, callee), count in sorted(self.edge_counts.items())
            ],
        }

    @classmethod
    def from_dict(cls, obj):
        if obj.get("format") != "profarchive-raw/1":
            raise ValueError("not a profarchive raw profile: %r" % obj.get("format"))
        self_time = {item["id"]: int(item["self_time"]) for item in obj["self_time"]}
        edge_counts = {
            (item["caller"], item["callee"]): int(item["calls"]) for item in obj["edges"]
        }
        return cls(self_time, edge_counts, total=int(obj["total"]))

    def dump(self, fp):
        json.dump(self.to_dict(), fp, indent=2, sort_keys=True)
        fp.write("\n")

    @classmethod
    def load(cls, fp):
        return cls.from_dict(json.load(fp))

    @classmethod
    def from_gprof2dot(cls, profile):
        """Extract raw cells from a parsed gprof2dot ``Profile``.

        Derived events (ratios, integrated totals, cycles) are deliberately
        ignored; only the integer self-time cells and per-pair call counts are
        archived.  Self loops are kept, matching the gprof2dot data model.

        gprof2dot parsers do not all use the same event objects: gprof/AXE
        inputs carry ``TIME``/``CALLS`` while sampling inputs carry
        ``SAMPLES``/``SAMPLES2``.  The events selected here are exactly the
        ones the corresponding gprof2dot pipeline feeds to ``ratio`` and
        ``call_ratios``, so re-running the sampling pipeline on the archived
        integers reproduces the native derivation.
        """

        self_event = gprof2dot.TIME if gprof2dot.TIME in profile.events else SELF_EVENT
        edge_event = None
        non_self_calls = []
        for function in profile.functions.values():
            for call in function.calls.values():
                if COUNT_EVENT in call.events:
                    edge_event = COUNT_EVENT
                elif gprof2dot.CALLS in call.events:
                    edge_event = gprof2dot.CALLS
                if call.callee_id != function.id:
                    non_self_calls.append(call)
        if non_self_calls and all(call.ratio is None for call in non_self_calls):
            # pstats-style profiles never run call_ratios/integration: they
            # keep profiler-provided cumulative times that cannot be
            # represented by self-time cells plus per-pair counts.
            raise ValueError(
                "profile uses precomputed cumulative times (e.g. pstats); "
                "it cannot be rebuilt from self-time cells and call counts"
            )

        self_time = {}
        edge_counts = {}
        for fid, function in profile.functions.items():
            key = str(fid)
            self_time[key] = function[self_event] if self_event in function.events else 0
            for callee_id, call in function.calls.items():
                if edge_event is not None and edge_event in call.events:
                    edge_counts[(key, str(callee_id))] = int(call[edge_event])
        total = profile[self_event] if self_event in profile.events else None
        return cls(self_time, edge_counts, total=total)


class Correction:
    """One correction sheet: explicit final integer values per cell.

    - ``self_time`` maps function id to its corrected self-time cell;
    - ``edges`` maps an ordered pair to the corrected call count.

    Absent cells are left untouched.  A self-time or count corrected to zero
    zeroes the cell; an edge corrected to zero ceases to exist.  Values are
    final values rather than deltas, which keeps every correction independent
    of the order in which sheets are applied.
    """

    def __init__(self, self_time=None, edges=None, note=""):
        self.self_time = {str(fid): int(value) for fid, value in (self_time or {}).items()}
        self.edges = {
            (str(caller), str(callee)): int(count)
            for (caller, callee), count in (edges or {}).items()
        }
        for fid, value in self.self_time.items():
            if value < 0:
                raise ValueError("corrected self time must be non-negative: %r" % fid)
        for pair, count in self.edges.items():
            if count < 0:
                raise ValueError("corrected call count must be non-negative: %r" % (pair,))
        self.note = note

    def touched(self):
        nodes = set(self.self_time)
        for caller, callee in self.edges:
            nodes.add(caller)
            nodes.add(callee)
        return nodes

    def to_dict(self):
        return {
            "format": "profarchive-correction/1",
            "note": self.note,
            "self_time": [
                {"id": fid, "self_time": value}
                for fid, value in sorted(self.self_time.items())
            ],
            "edges": [
                {"caller": caller, "callee": callee, "calls": count}
                for (caller, callee), count in sorted(self.edges.items())
            ],
        }

    @classmethod
    def from_dict(cls, obj):
        if obj.get("format") != "profarchive-correction/1":
            raise ValueError("not a profarchive correction: %r" % obj.get("format"))
        return cls(
            self_time={item["id"]: int(item["self_time"]) for item in obj["self_time"]},
            edges={
                (item["caller"], item["callee"]): int(item["calls"])
                for item in obj["edges"]
            },
            note=obj.get("note", ""),
        )

    def dump(self, fp):
        json.dump(self.to_dict(), fp, indent=2, sort_keys=True)
        fp.write("\n")

    @classmethod
    def load(cls, fp):
        return cls.from_dict(json.load(fp))


def apply_corrections(raw, corrections):
    """Return the raw measurements obtained by applying corrections to raw."""

    self_time = dict(raw.self_time)
    edge_counts = dict(raw.edge_counts)
    for correction in corrections:
        for fid, value in correction.self_time.items():
            if value:
                self_time[fid] = value
            else:
                self_time.pop(fid, None)
        for pair, count in correction.edges.items():
            if count:
                edge_counts[pair] = count
            else:
                edge_counts.pop(pair, None)
    return RawProfile(self_time, edge_counts)


def weakly_connected_components(raw):
    """Partition function ids into weakly connected components of the graph.

    Edge direction is ignored for component membership, so a correction to an
    edge or node identifies exactly the component whose integration can change.
    """

    adjacency = {fid: set() for fid in raw.function_ids()}
    for caller, callee in raw.edge_counts:
        adjacency.setdefault(caller, set()).add(callee)
        adjacency.setdefault(callee, set()).add(caller)

    components = []
    seen = set()
    for root in adjacency:
        if root in seen:
            continue
        stack = [root]
        members = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            members.add(node)
            stack.extend(adjacency[node] - seen)
        components.append(members)
    return components


def _build_profile_cells(self_time, edges):
    """Build a gprof2dot Profile from explicit cells, even for zero totals."""

    profile = gprof2dot.Profile()
    profile[SELF_EVENT] = 0
    ids = sorted(set(self_time) | {node for pair in edges for node in pair})
    index = {fid: position for position, fid in enumerate(ids)}
    for fid in ids:
        function = gprof2dot.Function(index[fid], fid)
        function[SELF_EVENT] = self_time.get(fid, 0)
        function.called = 0
        profile.add_function(function)
        profile[SELF_EVENT] += function[SELF_EVENT]
    for (caller, callee), count in edges.items():
        call = gprof2dot.Call(index[callee])
        call[COUNT_EVENT] = count
        # Keep the display event in sync so ordinary DOT generation shows the
        # real call counts; the derivation still ratios over COUNT_EVENT.
        call[gprof2dot.CALLS] = count
        profile.functions[index[caller]].add_call(call)
        profile.functions[index[callee]].called += count
    profile.validate()
    return profile


def build_gprof2dot_profile(raw):
    """Build a gprof2dot Profile holding only the raw integer events.

    No derived events are computed here; callers drive the gprof2dot pipeline
    explicitly so that the same code serves full and component builds.
    """

    return _build_profile_cells(raw.self_time, raw.edge_counts)


def run_gprof2dot_pipeline(profile):
    """Exact gprof2dot derivation: cycles, ratios, integration."""

    profile.find_cycles()
    profile.ratio(SELF_RATIO_EVENT, SELF_EVENT)
    profile.call_ratios(COUNT_EVENT)
    profile.integrate(TOTAL_RATIO_EVENT, SELF_RATIO_EVENT)
    return profile


class ComputedProfile:
    """Derived view of a RawProfile, computed through gprof2dot.

    The full build is the cross-check reference.  Component builds reuse the
    same gprof2dot methods on an isolated sub-profile so the cycle algorithm,
    external entry apportioning and pruning are identical.
    """

    def __init__(self, raw):
        self.raw = raw
        self._components = None
        self._component_cache = {}
        self._component_index = None
        self._full_profile = None

    @property
    def full_profile(self):
        """The whole-graph gprof2dot build, used only for graph-wide work.

        Built lazily so a one-line query never pays for a full Tarjan pass and
        integration of components unrelated to the query.
        """

        if self._full_profile is None:
            self._full_profile = run_gprof2dot_pipeline(build_gprof2dot_profile(self.raw))
        return self._full_profile

    @property
    def profile(self):
        return self.full_profile

    @property
    def total(self):
        return self.raw.total

    def components(self):
        if self._components is None:
            self._components = weakly_connected_components(self.raw)
            self._component_index = {
                fid: component for component in self._components for fid in component
            }
        return self._components

    def _component_of(self, fid):
        self.components()
        try:
            return self._component_index[fid]
        except KeyError:
            raise KeyError("unknown function: %r" % fid)

    def _component_profile(self, members):
        """Run the gprof2dot pipeline on one component in isolation.

        The component keeps its real self-time cells.  Its ratios are returned
        on the component's own denominator; callers rescale by
        ``component_self_time / profile_total`` when answering queries.
        """

        key = frozenset(members)
        if key not in self._component_cache:
            self_time = {fid: self.raw.self_time.get(fid, 0) for fid in members}
            edges = {
                pair: count
                for pair, count in self.raw.edge_counts.items()
                if pair[0] in members and pair[1] in members
            }
            # Built directly instead of via RawProfile because a component may
            # legitimately have zero self time while the whole profile is
            # positive; gprof2dot's 0/0 handling then applies inside it.
            self._component_cache[key] = run_gprof2dot_pipeline(
                _build_profile_cells(self_time, edges)
            )
        return self._component_cache[key]

    def _component_scale(self, members):
        component_self = sum(self.raw.self_time.get(node, 0) for node in members)
        if component_self == 0:
            return 0.0
        return component_self / self.raw.total

    def affected_components(self, nodes):
        touched = set(nodes)
        return [component for component in self.components() if component & touched]

    def recompute_components(self, nodes):
        """Reintegrate only the components touched by the given nodes."""

        for component in self.affected_components(nodes):
            self._component_profile(component)

    def _function_index(self, profile, fid):
        for function in profile.functions.values():
            if function.name == fid:
                return function.id
        raise KeyError("unknown function: %r" % fid)

    def function_self_ratio(self, fid):
        """Self time of the function relative to the whole profile.

        A denominator-only correction is reflected here directly, with no
        component rebuild.
        """

        if fid not in self.raw.function_ids():
            raise KeyError("unknown function: %r" % fid)
        return self.raw.self_time.get(fid, 0) / self.raw.total

    def function_total_ratio(self, fid):
        """Integrated total time ratio relative to the whole profile.

        Only the weakly connected component owning the function is integrated.
        """

        members = self._component_of(fid)
        scale = self._component_scale(members)
        if scale == 0.0:
            return 0.0
        component_profile = self._component_profile(members)
        function = component_profile.functions[self._function_index(component_profile, fid)]
        if TOTAL_RATIO_EVENT not in function.events:
            return self.function_self_ratio(fid)
        return function[TOTAL_RATIO_EVENT] * scale

    def edge_ratio(self, caller, callee):
        """Integrated total time ratio carried by one arrow, whole profile."""

        members = self._component_of(caller)
        scale = self._component_scale(members)
        if scale == 0.0:
            return 0.0
        component_profile = self._component_profile(members)
        caller_fn = component_profile.functions[self._function_index(component_profile, caller)]
        callee_index = self._function_index(component_profile, callee)
        call = caller_fn.calls.get(callee_index)
        if call is None:
            raise KeyError("no edge %r -> %r" % (caller, callee))
        return call.events.get(TOTAL_RATIO_EVENT, 0.0) * scale

    def edge_call_ratio(self, caller, callee):
        """gprof2dot call ratio of one arrow (fraction of incoming counts).

        Call ratios depend only on counts, so they are identical inside the
        component and in the whole profile and need no denominator scaling.
        """

        members = self._component_of(caller)
        component_profile = self._component_profile(members)
        caller_fn = component_profile.functions[self._function_index(component_profile, caller)]
        callee_index = self._function_index(component_profile, callee)
        call = caller_fn.calls.get(callee_index)
        if call is None:
            raise KeyError("no edge %r -> %r" % (caller, callee))
        return call.ratio

    def edge_count(self, caller, callee):
        return self.raw.edge_counts.get((caller, callee), 0)

    def function_self_time(self, fid):
        return self.raw.self_time.get(fid, 0)

    def function_in_cycle(self, fid):
        """Whether the function belongs to a cycle, checking its component."""

        members = self._component_of(fid)
        component_profile = self._component_profile(members)
        function = component_profile.functions[self._function_index(component_profile, fid)]
        return function.cycle is not None

    def cycles(self):
        """Return the cycles as lists of function ids, in gprof2dot order.

        This is graph-wide introspection and therefore builds the full graph.
        """

        return [
            sorted(member.name for member in cycle.functions)
            for cycle in self.full_profile.cycles
        ]

    def pruned_view(self, node_thres, edge_thres):
        """Prune on a copy, exactly like gprof2dot's main pipeline.

        Pruning is graph-wide (the thresholds compare against the whole
        profile denominator), so it uses the full build but stays
        non-destructive: the archive keeps every cell and thresholds are
        applied per query against the current ratios.
        """

        profile = run_gprof2dot_pipeline(build_gprof2dot_profile(self.raw))
        profile.prune(node_thres, edge_thres, None, False)
        nodes = sorted(function.name for function in profile.functions.values())
        edges = sorted(
            (function.name, profile.functions[callee_id].name)
            for function in profile.functions.values()
            for callee_id in function.calls
        )
        return PrunedView(nodes, edges, node_thres, edge_thres)

    def component_function_total_ratio(self, fid):
        """Total ratio via the component-scoped path (same value as full)."""

        return self.function_total_ratio(fid)

    def component_edge_ratio(self, caller, callee):
        """Edge ratio via the component-scoped path (same value as full)."""

        return self.edge_ratio(caller, callee)


class PrunedView:
    """Nodes and edges surviving the gprof2dot node/edge thresholds."""

    def __init__(self, nodes, edges, node_thres, edge_thres):
        self.nodes = nodes
        self.edges = edges
        self.node_thres = node_thres
        self.edge_thres = edge_thres

    def entry_nodes(self):
        """Surviving call-tree roots: no surviving incoming arrow, at least
        one surviving outgoing arrow.

        An isolated self-time-only node (no arrows at all) is kept in
        ``nodes`` and counted in the denominator, but it is not an external
        entry into a call path.
        """

        callers = {callee for _, callee in self.edges}
        has_outgoing = {caller for caller, _ in self.edges}
        return [
            node for node in self.nodes
            if node not in callers and node in has_outgoing
        ]
