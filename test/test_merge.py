# -*- coding: utf-8 -*-
"""Task-specific regression tests for controlled mapping-batch merging.

The A/B/C scenario mirrors the acceptance description:

* A ``skos:broadMatch`` B already exists;
* a supplement points C ``skos:narrowMatch`` B, which under the original
  inference adds B as a parent of C;
* a permit states B ``skos:related`` C and must not create hierarchy;
* a signed exception lets C really become a parent.
"""

import json

from rdflib import Graph, URIRef
from rdflib.namespace import RDF, SKOS

from skosify import merge

BASE = 'http://example.org/vocab/'
A = URIRef(BASE + 'A')
B = URIRef(BASE + 'B')
C = URIRef(BASE + 'C')
D = URIRef(BASE + 'D')
E = URIRef(BASE + 'E')


def make_graph():
    graph = Graph()
    for concept in (A, B, C, D, E):
        graph.add((concept, RDF.type, SKOS.Concept))
    # The registered A broadMatch B from the legacy vocabulary.
    graph.add((A, SKOS.broadMatch, B))
    graph.add((A, SKOS.broader, B))
    graph.add((B, SKOS.narrower, A))
    return graph


def groups():
    return [
        merge.MappingGroup(
            'registered-A-B', [(A, SKOS.broadMatch, B)], registered=True),
        merge.MappingGroup('supplement-C-B', [(C, SKOS.narrowMatch, B)]),
        merge.MappingGroup('permit-B-C', [(B, SKOS.related, C)]),
    ]


def constraint():
    return merge.Constraint('legacy-entry-A', A, required=[B], forbidden=[C])


def test_narrow_match_is_normalised_to_upward_edge():
    assert merge.canonical_edge(C, SKOS.narrowMatch, B) == (B, C)
    assert merge.canonical_edge(A, SKOS.broadMatch, B) == (A, B)


def test_related_never_produces_hierarchy():
    graph = make_graph()
    before = merge.legacy_edges(graph)
    group = merge.MappingGroup('permit-B-C', [(B, SKOS.related, C)])
    plan = merge.plan_merge(graph, [group], constraints=[constraint()])
    merged = merge.apply_plan(graph, plan)
    assert merge.legacy_edges(merged) == before
    assert (B, SKOS.related, C) in merged
    assert (C, SKOS.related, B) in merged
    assert (B, SKOS.broader, C) not in merged


def test_supplement_is_kept_off_legacy_broader():
    graph = make_graph()
    graph, report = merge.merge_mapping_batches(
        graph, groups(), constraints=[constraint()])

    edge_set = merge.legacy_edges(graph)
    assert merge.reaches(edge_set, A, B)
    assert not merge.reaches(edge_set, A, C)
    assert (B, SKOS.broader, C) not in graph

    # The new browser still sees the real reverse mapping.
    assert (C, SKOS.narrowMatch, B) in graph
    assert (B, SKOS.broadMatch, C) in graph
    assert (B, SKOS.related, C) in graph

    assert report['mapping_only'] == ['supplement-C-B']
    assert report['deferred'] == []
    assert report['blocked_groups'] == ['supplement-C-B']
    by_id = {entry['id']: entry for entry in report['groups']}
    assert by_id['supplement-C-B']['mapping'] == 'selected'
    assert by_id['supplement-C-B']['legacy'] == 'withheld'
    assert by_id['permit-B-C']['legacy'] == 'applied'
    blocked = [entry for entry in report['blocked']
               if entry['group'] == 'supplement-C-B']
    assert blocked and blocked[0]['edge'] == ['B', 'C']
    assert blocked[0]['existing_chain'] == ['A', 'B']
    assert blocked[0]['chain'] == ['A', 'B', 'C']
    assert blocked[0]['type'] == 'forbidden'


def test_signed_exception_allows_true_parent_and_reverse_mapping():
    graph = make_graph()
    approvals = [merge.Approval('sign-C-parent', edges=[(B, C)])]
    graph, report = merge.merge_mapping_batches(
        graph, groups(), constraints=[constraint()], approvals=approvals)

    edge_set = merge.legacy_edges(graph)
    assert merge.reaches(edge_set, A, B)
    assert merge.reaches(edge_set, A, C)
    assert (C, SKOS.narrowMatch, B) in graph
    assert (B, SKOS.broadMatch, C) in graph
    assert report['accepted'] == [
        'registered-A-B', 'supplement-C-B', 'permit-B-C']
    assert report['deferred'] == []
    assert report['mapping_only'] == []


def test_result_is_loadable_and_stable():
    graph = make_graph()
    graph, report = merge.merge_mapping_batches(
        graph, groups(), constraints=[constraint()])
    data = graph.serialize(format='turtle')
    reloaded = Graph()
    reloaded.parse(data=data, format='turtle')

    assert merge.legacy_edges(reloaded) == merge.legacy_edges(graph)
    assert (C, SKOS.narrowMatch, B) in reloaded
    assert (B, SKOS.broadMatch, C) in reloaded
    json.loads(merge.report_to_json(report))


def test_whole_group_deferral_when_not_selected():
    graph = make_graph()
    selected = ['registered-A-B', 'permit-B-C']
    graph, report = merge.merge_mapping_batches(
        graph, groups(), constraints=[constraint()], selected=selected)
    assert report['deferred'] == ['supplement-C-B']
    assert (C, SKOS.narrowMatch, B) not in graph
    assert (B, SKOS.broadMatch, C) not in graph


def test_external_entry_cannot_expand_into_existing_department():
    # A second top entry D is already broader than E; C must not become a
    # parent of E through a narrowMatch either.
    graph = make_graph()
    graph.add((D, SKOS.broader, E))
    group = merge.MappingGroup('supplement-C-E', [(C, SKOS.narrowMatch, E)])
    cons = merge.Constraint('legacy-entry-D', D, required=[E], forbidden=[C])
    graph, report = merge.merge_mapping_batches(
        graph, [group], constraints=[cons])
    assert merge.reaches(merge.legacy_edges(graph), D, E)
    assert not merge.reaches(merge.legacy_edges(graph), D, C)
    assert report['mapping_only'] == ['supplement-C-E']


def test_labels_do_not_decide_paths():
    from rdflib import Literal
    # ``C`` has the same label as A's forbidden parent, but path decisions
    # only follow real broader edges.
    graph = make_graph()
    graph.add((C, SKOS.prefLabel, Literal('A')))
    group = merge.MappingGroup('supplement-C-B', [(C, SKOS.narrowMatch, B)])
    graph, report = merge.merge_mapping_batches(
        graph, [group], constraints=[constraint()])
    assert not merge.reaches(merge.legacy_edges(graph), A, C)
    assert report['mapping_only'] == ['supplement-C-B']


def test_narrower_switch_does_not_change_selection():
    reports = {}
    for narrower in (True, False):
        graph = make_graph()
        graph, report = merge.merge_mapping_batches(
            graph, groups(), constraints=[constraint()], narrower=narrower)
        reports[narrower] = (report, merge.legacy_edges(graph))
        if narrower:
            assert (B, SKOS.narrower, A) in graph
        else:
            assert (B, SKOS.narrower, A) not in graph
            assert (B, SKOS.narrowMatch, A) not in graph
            assert (A, SKOS.broadMatch, B) in graph
    assert reports[True][0]['mapping_only'] == reports[False][0]['mapping_only']
    assert reports[True][0]['accepted'] == reports[False][0]['accepted']
    assert reports[True][1] == reports[False][1]


def test_tie_keeps_supplier_order():
    graph = make_graph()
    first = merge.MappingGroup('first', [(D, SKOS.broadMatch, B)])
    second = merge.MappingGroup('second', [(D, SKOS.broadMatch, B)])
    graph, report = merge.merge_mapping_batches(graph, [first, second])
    duplicates = [entry for entry in report['duplicates']
                  if entry['edge'] == ['D', 'B']]
    assert duplicates and duplicates[0]['groups'] == ['second']
    assert report['accepted'] == ['first', 'second']
