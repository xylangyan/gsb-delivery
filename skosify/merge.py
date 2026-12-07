# -*- coding: utf-8 -*-
"""Controlled merging of mapping batches into a SKOS graph.

A document portal keeps a legacy thesaurus and a procurement thesaurus, each
with its own entry points.  New mappings arrive from suppliers in groups.
A group is the unit of review: it is selected as a whole or left for review
as a whole.  Some groups express a hierarchical mapping with
``skos:broadMatch`` from one side, others with ``skos:narrowMatch`` from the
other.  Both are normalised to the same upward ``(child, parent)`` edge
before anything is decided.

The merged file serves two consumers:

* the legacy browser, which only walks the exported ``skos:broader`` graph;
* the new browser, which also displays cross-vocabulary mapping properties.

Acceptance is therefore decided on two layers.  The mapping layer keeps the
original ``broadMatch``/``narrowMatch``/``related`` statements (plus the true
inverse mapping statement) so the new browser can show them.  The legacy
layer materialises ``skos:broader`` and is checked against the paths that
really exist in the existing hierarchy, never against labels.  A group is
selected as a whole for the mapping layer or deferred as a whole.  If its
legacy edge would expose a forbidden parent, the mapping layer keeps the group
but the legacy ``skos:broader`` edge is withheld; this is reported as
``mapping-only``.  A signed :class:`Approval` can release a concrete legacy
edge, after which the group is accepted on both layers.  A ``skos:related``
statement is never usable as such an approval because it says nothing about
hierarchy.

The direction convention follows Skosify's original inference rules:

* ``s skos:broadMatch o`` produces ``(s, skos:broader, o)`` -> edge
  ``(child=s, parent=o)``;
* ``s skos:narrowMatch o`` produces ``(o, skos:broader, s)`` -> edge
  ``(child=o, parent=s)``.

So ``A broadMatch B`` gives the upward edge ``A -> B`` and ``C narrowMatch B``
gives ``B -> C``; the legacy browser can walk ``A -> B`` and, if that edge is
allowed, ``B -> C``.

Public API:

``merge_mapping_batches(graph, groups, constraints=None, approvals=None,
selected=None, narrower=True)``
    Merge groups into ``graph`` and return ``(graph, report)``.

``plan_merge(graph, groups, constraints=None, approvals=None,
selected=None)``
    Return a :class:`MergePlan` without touching the graph.

``apply_plan(graph, plan, narrower=True)``
    Apply a plan to a graph.

``MappingGroup``, ``Constraint``, ``Approval``
    The inputs to the planner.
"""

import json
import logging
from collections import OrderedDict

from rdflib import URIRef
from rdflib.namespace import SKOS

__all__ = [
    'MappingGroup',
    'Constraint',
    'Approval',
    'MergePlan',
    'canonical_edge',
    'legacy_edges',
    'reaches',
    'ancestors',
    'path',
    'plan_merge',
    'apply_plan',
    'merge_mapping_batches',
    'load_merge_spec',
    'report_to_json',
]


PROPERTY_NAMES = {
    'broadMatch': SKOS.broadMatch,
    'narrowMatch': SKOS.narrowMatch,
    'related': SKOS.related,
    'broader': SKOS.broader,
    'narrower': SKOS.narrower,
}

DEFAULT_SPEC_NAMESPACES = {
    'skos': str(SKOS),
}


HIERARCHICAL_PROPERTIES = (SKOS.broadMatch, SKOS.narrowMatch,
                           SKOS.broader, SKOS.narrower)
MAPPING_PROPERTIES = (SKOS.broadMatch, SKOS.narrowMatch)
KNOWN_PROPERTIES = HIERARCHICAL_PROPERTIES + (SKOS.related,)


def _local(node):
    """Return a short readable name for a URI or other RDF node."""
    text = str(node)
    local = text.split('/')[-1].split('#')[-1]
    return local or text


def _as_uri(value):
    """Coerce a short value to a URIRef without inventing labels.

    ``URIRef`` instances pass through unchanged.  Plain strings are treated
    as absolute URIs; this keeps the API usable from tests and JSON specs.
    """
    if isinstance(value, URIRef):
        return value
    return URIRef(str(value))


class MappingGroup(object):
    """One supplier's group of new mapping relationships.

    :param group_id: stable identifier used in reports.
    :param relations: ordered ``(subject, predicate, object)`` triples.
    :param registered: True for mappings that were already registered
        before this merge.  Registered groups are considered first.
    :param source: optional supplier or batch label.
    """

    def __init__(self, group_id, relations, registered=False, source=None):
        self.group_id = group_id
        self.relations = [tuple(rel) for rel in relations]
        self.registered = bool(registered)
        self.source = source

    def __repr__(self):
        return 'MappingGroup(%r, %d relations, registered=%r)' % (
            self.group_id, len(self.relations), self.registered)

    @property
    def is_related_only(self):
        """True when the group contains only ``skos:related`` statements."""
        return bool(self.relations) and all(
            rel[1] == SKOS.related for rel in self.relations)

    @property
    def is_hierarchical(self):
        """True when the group states at least one hierarchical mapping."""
        return any(rel[1] in HIERARCHICAL_PROPERTIES
                   for rel in self.relations)

    def edges(self):
        """Return the group's upward ``(child, parent)`` edges."""
        edges = set()
        for relation in self.relations:
            edge = canonical_edge(*relation)
            if edge is not None:
                edges.add(edge)
        return edges

    def validation_errors(self):
        """Return a list of reasons the group is internally inconsistent."""
        errors = []
        if not self.relations:
            errors.append('group contains no relations')
        for relation in self.relations:
            if len(relation) != 3:
                errors.append('relation is not a triple: %r' % (relation,))
                continue
            if relation[1] not in KNOWN_PROPERTIES:
                errors.append('unsupported predicate: %s' % relation[1])
        edges = self.edges()
        for child, parent in edges:
            if (parent, child) in edges:
                errors.append(
                    'group states both directions for %s and %s' % (
                        _local(child), _local(parent)))
        return errors


class Constraint(object):
    """Path requirements for one external entry point.

    :param constraint_id: stable identifier used in reports.
    :param entry: the external entry concept (a URI).
    :param required: parents that must be reachable upward from ``entry``
        in the merged legacy graph.
    :param forbidden: parents that must not become reachable upward from
        ``entry`` because of the merged groups.  A path that already existed
        before the merge is not attributed to a group.
    """

    def __init__(self, constraint_id, entry, required=(), forbidden=()):
        self.constraint_id = constraint_id
        self.entry = _as_uri(entry)
        self.required = set(_as_uri(value) for value in required)
        self.forbidden = set(_as_uri(value) for value in forbidden)

    def __repr__(self):
        return 'Constraint(%r, entry=%s)' % (
            self.constraint_id, _local(self.entry))


class Approval(object):
    """A signed exception for specific legacy hierarchy edges.

    An approval may authorise concrete ``(child, parent)`` edges or whole
    groups.  It only applies to hierarchical edges; a ``skos:related``
    statement can never be used as an approval because relatedness is not
    evidence of hierarchy.

    :param approval_id: stable identifier used in reports.
    :param edges: iterable of ``(child, parent)`` upward edges.
    :param groups: optional iterable of group ids authorised as a whole.
    """

    def __init__(self, approval_id, edges=(), groups=()):
        self.approval_id = approval_id
        self.edges = set()
        for edge in edges:
            if len(edge) != 2:
                raise ValueError('approval edge must be a pair: %r' % (edge,))
            child, parent = _as_uri(edge[0]), _as_uri(edge[1])
            self.edges.add((child, parent))
        self.groups = set(groups)

    def __repr__(self):
        return 'Approval(%r, %d edges)' % (self.approval_id, len(self.edges))


def canonical_edge(subject, predicate, obj):
    """Return the upward ``(child, parent)`` edge for a relation.

    Returns ``None`` for non-hierarchical properties such as
    ``skos:related``.  The mapping directions follow Skosify's original
    inference: ``s broadMatch o`` -> ``(s, o)``; ``s narrowMatch o`` ->
    ``(o, s)``.
    """
    if predicate in (SKOS.broadMatch, SKOS.broader):
        return (subject, obj)
    if predicate in (SKOS.narrowMatch, SKOS.narrower):
        return (obj, subject)
    return None


def legacy_edges(graph):
    """Return all upward edges visible to the legacy browser.

    Both ``skos:broader`` and its inverse ``skos:narrower`` are followed,
    mirroring Skosify's export behaviour.  Mapping properties are never
    treated as hierarchy.
    """
    edges = set()
    for child, parent in graph.subject_objects(SKOS.broader):
        edges.add((child, parent))
    for parent, child in graph.subject_objects(SKOS.narrower):
        edges.add((child, parent))
    return edges


def _parents(edges, child):
    return set(parent for node, parent in edges if node == child)


def reaches(edges, start, target):
    """Return True when ``target`` is reachable upward from ``start``.

    A zero-length path counts, so a node reaches itself.  Traversal is
    breadth-first and deterministic; it never leaves the supplied edge set.
    """
    if start == target:
        return True
    seen = set([start])
    queue = [start]
    head = 0
    while head < len(queue):
        node = queue[head]
        head += 1
        for parent in sorted(_parents(edges, node), key=str):
            if parent in seen:
                continue
            if parent == target:
                return True
            seen.add(parent)
            queue.append(parent)
    return False


def ancestors(edges, node):
    """Return the set of nodes reachable upward from ``node``."""
    seen = set()
    queue = [node]
    head = 0
    while head < len(queue):
        current = queue[head]
        head += 1
        for child, parent in edges:
            if child == current and parent not in seen:
                seen.add(parent)
                queue.append(parent)
    return seen


def path(edges, start, target):
    """Return one deterministic upward ``start -> ... -> target`` path.

    The path is a list of nodes.  A zero-length path is returned as
    ``[start]``; an unreachable target yields ``None``.  This is used to show
    the exact chain that would expose a forbidden parent.
    """
    if start == target:
        return [start]
    parents = {start: None}
    queue = [start]
    head = 0
    while head < len(queue):
        node = queue[head]
        head += 1
        for parent in sorted(_parents(edges, node), key=str):
            if parent in parents:
                continue
            parents[parent] = node
            if parent == target:
                result = [parent]
                cursor = node
                while cursor is not None:
                    result.append(cursor)
                    cursor = parents[cursor]
                result.reverse()
                return result
            queue.append(parent)
    return None


def _authorised_edges(approvals, group):
    """Return the edge set approved for this group."""
    approved = set()
    for approval in approvals:
        approved.update(approval.edges)
        if group.group_id in approval.groups:
            approved.update(group.edges())
    return approved


def _authorised_path(chain, group_edges, authorised):
    """True when every group-contributed edge on the chain is approved.

    Existing edges on the chain need no approval.  Approving an unrelated
    edge cannot hide a new, unapproved edge.
    """
    if chain is None or len(chain) < 2:
        return False
    for index in range(len(chain) - 1):
        edge = (chain[index], chain[index + 1])
        if edge in group_edges and edge not in authorised:
            return False
    return True


def _first_group_edge(chain, group_edges):
    for index in range(len(chain or []) - 1):
        edge = (chain[index], chain[index + 1])
        if edge in group_edges:
            return edge
    return None


def _check_forbidden(before, after, group, constraints, approvals):
    """Return violation dicts for forbidden parents introduced by a group.

    ``before`` is the hierarchy present after previously accepted groups.
    If a forbidden parent is already reachable there, the path pre-existed
    this group and this group cannot be blamed for it.  The report keeps the
    exact chain context from ``before``.
    """
    violations = []
    group_edges = group.edges()
    authorised = _authorised_edges(approvals, group)
    for constraint in constraints:
        for parent in sorted(constraint.forbidden, key=str):
            if reaches(before, constraint.entry, parent):
                # Already reachable before this group: not caused by it.
                continue
            if not reaches(after, constraint.entry, parent):
                continue
            chain = path(after, constraint.entry, parent)
            if _authorised_path(chain, group_edges, authorised):
                continue
            edge = _first_group_edge(chain, group_edges)
            child = edge[0] if edge else constraint.entry
            violations.append({
                'constraint': constraint.constraint_id,
                'type': 'forbidden',
                'entry': constraint.entry,
                'parent': parent,
                'edge': edge,
                'existing_chain': path(before, constraint.entry, child),
                'chain': chain,
                'reason': 'forbidden parent becomes reachable',
            })
    return violations


def _mapping_triples(group, narrower=True):
    """Return mapping statements to write for the new browser.

    ``skos:related`` is always made symmetric.  Hierarchical mappings follow
    the original Skosify inference: a true inverse mapping is added, and
    when ``narrower`` is false the ``skos:narrowMatch`` side is dropped while
    the ``skos:broadMatch`` side is retained.  Legacy ``skos:broader``/
    ``skos:narrower`` inputs are not copied here; they are handled by the
    legacy layer so a withheld group cannot leak hierarchy.
    """
    triples = []
    for subject, predicate, obj in group.relations:
        if predicate == SKOS.related:
            triples.append((subject, predicate, obj))
            triples.append((obj, SKOS.related, subject))
        elif predicate == SKOS.broadMatch:
            triples.append((subject, predicate, obj))
            if narrower:
                triples.append((obj, SKOS.narrowMatch, subject))
        elif predicate == SKOS.narrowMatch:
            triples.append((obj, SKOS.broadMatch, subject))
            if narrower:
                triples.append((subject, predicate, obj))
        elif predicate in (SKOS.broader, SKOS.narrower):
            # Already represented in the legacy layer.
            continue
        else:
            triples.append((subject, predicate, obj))
    return triples


def _dedupe(triples):
    seen = set()
    result = []
    for triple in triples:
        if triple not in seen:
            seen.add(triple)
            result.append(triple)
    return result


class _Decision(object):
    """Internal outcome for one group."""

    def __init__(self, group, status, violations=None, cause=None,
                 authorised_by=None):
        self.group = group
        self.status = status
        self.violations = violations or []
        self.cause = cause
        self.authorised_by = authorised_by

    @property
    def mapping_applied(self):
        return self.status in ('accepted', 'mapping-only')

    @property
    def legacy_applied(self):
        return self.status == 'accepted'


class MergePlan(object):
    """The result of :func:`plan_merge`.

    ``decisions`` is an ordered list of private decision objects.  The public
    collections derive from them.  ``unmet_required`` lists constraints whose
    must-reach parent is still not reachable in the merged legacy graph.
    """

    def __init__(self, decisions, duplicates, constraints, approvals,
                 unmet_required):
        self._decisions = list(decisions)
        self.duplicates = duplicates
        self.constraints = list(constraints)
        self.approvals = list(approvals)
        self.unmet_required = list(unmet_required)

    @property
    def accepted(self):
        return [d.group for d in self._decisions
                if d.status == 'accepted']

    @property
    def mapping_only(self):
        return [d.group for d in self._decisions
                if d.status == 'mapping-only']

    @property
    def deferred(self):
        return [d.group for d in self._decisions
                if d.status == 'deferred']

    @property
    def decisions(self):
        return list(self._decisions)

    def blocked(self):
        """Return detailed blocked/withheld legacy entries for the report."""
        entries = []
        for decision in self._decisions:
            for violation in decision.violations:
                entries.append({
                    'group': decision.group.group_id,
                    'status': decision.status,
                    'layer': 'legacy',
                    'type': violation['type'],
                    'constraint': violation['constraint'],
                    'entry': violation['entry'],
                    'parent': violation['parent'],
                    'edge': violation.get('edge'),
                    'existing_chain': violation.get('existing_chain'),
                    'chain': violation['chain'],
                    'reason': violation['reason'],
                })
        for item in self.unmet_required:
            entries.append({
                'group': None,
                'status': 'unmet',
                'layer': 'legacy',
                'type': 'required',
                'constraint': item['constraint'],
                'entry': item['entry'],
                'parent': item['parent'],
                'edge': None,
                'existing_chain': None,
                'chain': item['chain'],
                'reason': 'required parent is not reachable',
            })
        return entries

    def differences(self):
        """Describe where the mapping and legacy layers disagree."""
        entries = []
        for decision in self._decisions:
            if decision.status != 'mapping-only':
                continue
            entries.append({
                'group': decision.group.group_id,
                'mapping': 'selected',
                'legacy': 'withheld',
                'cause': decision.cause,
                'authorised_by': decision.authorised_by,
            })
        return entries

    def report(self):
        """Return a JSON-serialisable summary of the merge."""
        blocked_groups = []
        for entry in self.blocked():
            group_id = entry['group']
            if group_id is not None and group_id not in blocked_groups:
                blocked_groups.append(group_id)
        group_entries = []
        for decision in self._decisions:
            if decision.status == 'accepted':
                legacy = 'applied'
            elif decision.status == 'mapping-only':
                legacy = 'withheld'
            else:
                legacy = 'not-selected'
            group_entries.append({
                'id': decision.group.group_id,
                'registered': decision.group.registered,
                'mapping': ('selected' if decision.mapping_applied
                            else 'deferred'),
                'legacy': legacy,
                'cause': decision.cause,
                'authorised_by': decision.authorised_by or [],
            })
        return {
            'accepted': [g.group_id for g in self.accepted],
            'mapping_only': [g.group_id for g in self.mapping_only],
            'deferred': [g.group_id for g in self.deferred],
            'blocked_groups': blocked_groups,
            'groups': group_entries,
            'duplicates': [
                {'edge': [_local(child), _local(parent)], 'groups': group_ids}
                for (child, parent), group_ids in self.duplicates.items()
            ],
            'blocked': [self._report_entry(entry) for entry in self.blocked()],
            'differences': self.differences(),
            'unmet_required': [
                {
                    'constraint': item['constraint'],
                    'entry': _local(item['entry']),
                    'parent': _local(item['parent']),
                    'chain': [_local(node) for node in item['chain']]
                             if item['chain'] else [],
                }
                for item in self.unmet_required
            ],
            'constraints': [
                {
                    'id': constraint.constraint_id,
                    'entry': _local(constraint.entry),
                    'required': [_local(p) for p in
                                 sorted(constraint.required, key=str)],
                    'forbidden': [_local(p) for p in
                                  sorted(constraint.forbidden, key=str)],
                }
                for constraint in self.constraints
            ],
            'approvals': [
                {
                    'id': approval.approval_id,
                    'edges': [[_local(child), _local(parent)]
                              for child, parent in
                              sorted(approval.edges, key=lambda e: str(e))],
                    'groups': sorted(approval.groups),
                }
                for approval in self.approvals
            ],
        }

    @staticmethod
    def _report_entry(entry):
        def convert(value):
            if value is None:
                return None
            if isinstance(value, tuple):
                return [_local(value[0]), _local(value[1])]
            if isinstance(value, list):
                return [_local(node) for node in value]
            return _local(value)

        return {
            'group': entry['group'],
            'status': entry['status'],
            'layer': entry['layer'],
            'type': entry['type'],
            'constraint': entry['constraint'],
            'entry': convert(entry['entry']),
            'parent': convert(entry['parent']),
            'edge': convert(entry.get('edge')),
            'existing_chain': convert(entry.get('existing_chain')),
            'chain': convert(entry.get('chain')),
            'reason': entry['reason'],
        }


def _approval_for(group, approvals):
    """Return the ids of approvals that cover this group."""
    ids = []
    for approval in approvals:
        if group.group_id in approval.groups:
            ids.append(approval.approval_id)
            continue
        if any(edge in approval.edges for edge in group.edges()):
            ids.append(approval.approval_id)
    return ids


def plan_merge(graph, groups, constraints=None, approvals=None,
               selected=None):
    """Plan a merge without modifying ``graph``.

    :param graph: existing RDF graph whose ``skos:broader``/``skos:narrower``
        edges form the legacy hierarchy.
    :param groups: sequence of :class:`MappingGroup`.
    :param constraints: sequence of :class:`Constraint`.
    :param approvals: sequence of :class:`Approval`.
    :param selected: optional iterable of group ids chosen for use.  Groups
        outside this set are deferred for review as a whole.  When omitted,
        all groups are considered.
    :returns: :class:`MergePlan`.
    """
    constraints = list(constraints or [])
    approvals = list(approvals or [])
    selected_ids = None if selected is None else set(selected)

    before = legacy_edges(graph)
    current = set(before)
    decisions = []
    duplicates = OrderedDict()
    mapping_edges = set()

    # Decisions, duplicate resolution and report order all follow the order
    # supplied by the contributor.  Registered groups are not moved ahead:
    # they only keep the protection described below.
    for group in groups:
        if (selected_ids is not None and group.group_id not in selected_ids
                and not group.registered):
            # Already registered mappings are retained where possible; the
            # selection list only decides which new groups to use.
            decisions.append(_Decision(
                group, 'deferred', cause='not selected for use'))
            continue

        errors = group.validation_errors()
        if errors:
            decisions.append(_Decision(
                group, 'deferred', cause='; '.join(errors)))
            continue

        edges = group.edges()
        if any((parent, child) in mapping_edges
               for child, parent in edges):
            decisions.append(_Decision(
                group, 'deferred',
                cause='contradicts an already selected mapping direction'))
            continue

        approved_by = _approval_for(group, approvals)
        if group.is_related_only:
            decisions.append(_Decision(
                group, 'accepted', authorised_by=approved_by))
            after = current
        else:
            after = current | edges
            violations = _check_forbidden(
                current, after, group, constraints, approvals)
            if not violations:
                decisions.append(_Decision(
                    group, 'accepted', authorised_by=approved_by))
                current = after
            else:
                # The group is selected for the new browser but its legacy
                # hierarchy is withheld: the mapping statements stay visible,
                # the ``skos:broader`` edge does not.
                decisions.append(_Decision(
                    group, 'mapping-only', violations,
                    cause=_violation_cause(violations),
                    authorised_by=approved_by))

        for child, parent in edges:
            if (child, parent) in mapping_edges:
                duplicates.setdefault((child, parent), []).append(
                    group.group_id)
            else:
                mapping_edges.add((child, parent))

    unmet_required = _unmet_required(current, constraints)
    return MergePlan(decisions, duplicates, constraints, approvals,
                     unmet_required)


def _violation_cause(violations):
    parts = []
    for violation in violations:
        parts.append('%s:%s' % (
            violation['constraint'], violation['type']))
    return ', '.join(parts)


def _unmet_required(edges, constraints):
    unmet = []
    for constraint in constraints:
        for parent in sorted(constraint.required, key=str):
            if reaches(edges, constraint.entry, parent):
                continue
            unmet.append({
                'constraint': constraint.constraint_id,
                'entry': constraint.entry,
                'parent': parent,
                'chain': path(edges, constraint.entry, parent),
            })
    return unmet


def _apply_mapping(graph, group, narrower=True):
    for triple in _dedupe(_mapping_triples(group, narrower)):
        graph.add(triple)


def _apply_legacy(graph, group, narrower):
    for child, parent in group.edges():
        graph.add((child, SKOS.broader, parent))
        if narrower:
            graph.add((parent, SKOS.narrower, child))


def apply_plan(graph, plan, narrower=True):
    """Apply a :class:`MergePlan` to ``graph``.

    Accepted groups contribute both mapping and legacy statements.
    Mapping-only groups contribute mapping statements but no ``broader``
    edge, which is exactly how the new browser can show them while the old
    browser cannot walk into them.  Deferred groups contribute nothing.

    When ``narrower`` is false, all inverse ``skos:narrower`` statements are
    removed from the result, mirroring the ``--no-narrower`` option.  The
    acceptance decisions are unaffected.
    """
    for decision in plan.decisions:
        if decision.mapping_applied:
            _apply_mapping(graph, decision.group, narrower)
        if decision.legacy_applied:
            _apply_legacy(graph, decision.group, narrower)
    if not narrower:
        for subject, obj in list(graph.subject_objects(SKOS.narrower)):
            graph.remove((subject, SKOS.narrower, obj))
        for subject, obj in list(graph.subject_objects(SKOS.narrowMatch)):
            graph.remove((subject, SKOS.narrowMatch, obj))
    return graph


def merge_mapping_batches(graph, groups, constraints=None, approvals=None,
                          selected=None, narrower=True):
    """Merge groups into ``graph`` and return ``(graph, report)``.

    See :func:`plan_merge` for the arguments.  The graph is modified in place
    and also returned for convenience.  The report is a JSON-serialisable
    dict suitable for writing next to the vocabulary.
    """
    plan = plan_merge(graph, groups, constraints=constraints,
                      approvals=approvals, selected=selected)
    apply_plan(graph, plan, narrower=narrower)
    report = plan.report()
    logging.debug('mapping merge: accepted=%d mapping_only=%d deferred=%d',
                  len(plan.accepted), len(plan.mapping_only),
                  len(plan.deferred))
    return graph, report


def report_to_json(report, **kwargs):
    """Serialise a merge report to JSON text."""
    kwargs.setdefault('ensure_ascii', False)
    kwargs.setdefault('indent', 2)
    kwargs.setdefault('sort_keys', True)
    return json.dumps(report, **kwargs)


def _expand_resource(value, namespaces):
    """Expand a CURIE or absolute URI from a merge spec."""
    if isinstance(value, URIRef):
        return value
    text = str(value)
    if ':' in text:
        prefix, local = text.split(':', 1)
        if prefix in namespaces:
            return URIRef(namespaces[prefix] + local)
        return URIRef(text)
    raise ValueError('resource must be an absolute URI or CURIE: %r' % text)


def _expand_property(value):
    text = str(value)
    if text in PROPERTY_NAMES:
        return PROPERTY_NAMES[text]
    text = text.replace('skos:', '')
    if text in PROPERTY_NAMES:
        return PROPERTY_NAMES[text]
    return URIRef(str(value))


def _expand_pair(value, namespaces):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (_expand_resource(value[0], namespaces),
                _expand_resource(value[1], namespaces))
    raise ValueError('edge must be a two-item list: %r' % (value,))


def _expand_relation(value, namespaces):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError('relation must be [subject, property, object]: %r'
                         % (value,))
    subject, predicate, obj = value
    return (_expand_resource(subject, namespaces),
            _expand_property(predicate),
            _expand_resource(obj, namespaces))


def load_merge_spec(spec, file=None):
    """Build merge inputs from a JSON-compatible specification.

    The returned tuple is ``(groups, constraints, approvals, selected)``.
    ``spec`` may be a dict or a filename; ``file`` may also be a filename or
    file object.  A typical spec::

        {
          "namespaces": {"doc": "http://example.org/doc/"},
          "groups": [
            {"id": "registered-A-B", "registered": true,
             "relations": [["doc:A", "broadMatch", "doc:B"]]},
            {"id": "supplement-C-B",
             "relations": [["doc:C", "narrowMatch", "doc:B"]]},
            {"id": "permit-B-C",
             "relations": [["doc:B", "related", "doc:C"]]}
          ],
          "selected": ["registered-A-B", "supplement-C-B", "permit-B-C"],
          "constraints": [
            {"id": "legacy-entry-A", "entry": "doc:A",
             "required": ["doc:B"], "forbidden": ["doc:C"]}
          ],
          "approvals": [
            {"id": "sign-C-parent", "edges": [["doc:B", "doc:C"]]}
          ]
        }

    ``selected`` may be omitted to consider every group.  Entries in
    ``approvals`` may carry ``groups`` instead of ``edges`` to authorise a
    whole group.
    """
    if file is not None:
        if hasattr(file, 'read'):
            spec = json.load(file)
        else:
            with open(file, 'r', encoding='utf-8') as handle:
                spec = json.load(handle)
    elif not isinstance(spec, dict):
        with open(spec, 'r', encoding='utf-8') as handle:
            spec = json.load(handle)

    namespaces = dict(DEFAULT_SPEC_NAMESPACES)
    namespaces.update(spec.get('namespaces', {}))

    groups = [
        MappingGroup(
            item['id'],
            [_expand_relation(rel, namespaces)
             for rel in item.get('relations', [])],
            registered=item.get('registered', False),
            source=item.get('source'))
        for item in spec.get('groups', [])
    ]

    constraints = [
        Constraint(
            item['id'],
            _expand_resource(item['entry'], namespaces),
            required=[_expand_resource(value, namespaces)
                      for value in item.get('required', [])],
            forbidden=[_expand_resource(value, namespaces)
                       for value in item.get('forbidden', [])])
        for item in spec.get('constraints', [])
    ]

    approvals = [
        Approval(
            item['id'],
            edges=[_expand_pair(edge, namespaces)
                   for edge in item.get('edges', [])],
            groups=item.get('groups', []))
        for item in spec.get('approvals', [])
    ]

    selected = spec.get('selected')
    if selected is not None:
        selected = list(selected)

    return groups, constraints, approvals, selected
