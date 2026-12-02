# encoding=utf-8
import json

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, SKOS

from skosify import HierarchyLedger, load_snapshot, merge_ledgers
from skosify.provenance import _canonical_edge


EX = Namespace('http://example.org/')


def _assert(ledger, child, parent, source='source-a'):
    return ledger.add(child, parent, source=source)


def test_two_paths_keep_transitive_after_first_withdrawal():
    ledger = HierarchyLedger('merged')
    _assert(ledger, EX.A, EX.B)
    _assert(ledger, EX.A, EX.C)
    _assert(ledger, EX.B, EX.D)
    _assert(ledger, EX.C, EX.D)

    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    assert len(ledger.support_paths(EX.A, EX.D)) == 2

    changes = ledger.withdraw(EX.A, EX.B, source='source-a')

    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    assert ledger.support_paths(EX.A, EX.D) == [
        [EX.A, EX.C, EX.D],
    ]
    retracted = [c for c in changes if c['type'] == 'retracted']
    assert all(c['object'] != str(EX.D) or c['subject'] != str(EX.A)
               for c in retracted)
    assert not ledger.is_inferred(EX.A, SKOS.broader, EX.B)


def test_transitive_retracts_only_after_last_path_is_withdrawn():
    ledger = HierarchyLedger('merged')
    _assert(ledger, EX.A, EX.B)
    _assert(ledger, EX.A, EX.C)
    _assert(ledger, EX.B, EX.D)
    _assert(ledger, EX.C, EX.D)

    ledger.withdraw(EX.A, EX.B, source='source-a')
    changes = ledger.withdraw(EX.C, EX.D, source='source-a')

    assert not ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    assert any(
        c['type'] == 'retracted'
        and c['subject'] == str(EX.A)
        and c['predicate'] == str(SKOS.broaderTransitive)
        and c['object'] == str(EX.D)
        for c in changes)


def test_related_does_not_support_a_hierarchy_path():
    ledger = HierarchyLedger('merged')
    graph = Graph()
    graph.add((EX.A, SKOS.broader, EX.B))
    graph.add((EX.X, SKOS.related, EX.D))
    ledger.load_graph(graph, source='source-a')

    assert ledger.support_paths(EX.X, EX.D) == []
    assert not ledger.is_inferred(EX.X, SKOS.broaderTransitive, EX.D)
    assert (EX.X, SKOS.related, EX.D) in ledger.published_triples()
    assert (EX.D, SKOS.related, EX.X) not in ledger.published_triples()


def test_related_is_rejected_as_a_support_relation():
    ledger = HierarchyLedger('merged')
    try:
        ledger.add(EX.X, EX.D, source='source-a', predicate=SKOS.related)
    except ValueError as exc:
        assert 'not a hierarchical relation' in str(exc)
    else:
        raise AssertionError('related must not be accepted as hierarchy')


def test_overlapping_source_assertion_survives_single_withdrawal():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='source-a')
    ledger.add(EX.A, EX.B, source='source-b')

    ledger.withdraw(EX.A, EX.B, source='source-a')

    assert ledger.sources_for(EX.A, EX.B) == {URIRef('source-b')}
    assert ledger.is_inferred(EX.A, SKOS.broader, EX.B)


def test_cycle_conflict_is_isolated_and_old_branch_stays_published():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='old')
    ledger.add(EX.B, EX.D, source='old')
    changes = ledger.add(EX.D, EX.B, source='new')

    conflicts = ledger.snapshot()['conflicts']
    assert len(conflicts) == 1
    assert conflicts[0]['child'] == str(EX.D)
    assert conflicts[0]['parent'] == str(EX.B)
    assert conflicts[0]['sources'] == ['new']
    assert any(c['type'] == 'conflict' for c in changes)

    # The older branches remain in the published graph.
    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    assert ledger.is_inferred(EX.B, SKOS.broader, EX.D)
    assert not ledger.is_inferred(EX.D, SKOS.broader, EX.B)
    assert (EX.A, SKOS.broaderTransitive, EX.A) not in ledger.published_triples()


def test_cycle_conflict_clears_when_offending_source_is_withdrawn():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='old')
    ledger.add(EX.B, EX.D, source='old')
    ledger.add(EX.D, EX.B, source='new')

    changes = ledger.withdraw(EX.D, EX.B, source='new')

    assert ledger.snapshot()['conflicts'] == []
    assert any(c['type'] == 'conflict-cleared' for c in changes)
    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)


def test_cycle_with_two_sources_quarantines_only_newest_assertion():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.B, EX.D, source='old')
    ledger.add(EX.D, EX.B, source='old')
    ledger.add(EX.D, EX.B, source='new')

    ledger._refresh()
    # Both assertions on D->B close a cycle, so both are quarantined; the
    # older acyclic B->D branch remains published.
    assert ledger.sources_for(EX.D, EX.B) == set()
    assert ledger.is_inferred(EX.B, SKOS.broader, EX.D)
    conflicts = ledger.snapshot()['conflicts']
    assert len(conflicts) == 1
    assert sorted(conflicts[0]['sources']) == ['new', 'old']


def test_changes_between_sequences_and_timestamps():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='s', recorded_at='2026-12-01T00:00:00Z')
    ledger.add(EX.B, EX.C, source='s', recorded_at='2026-12-02T00:00:00Z')
    ledger.withdraw(EX.B, EX.C, source='s', recorded_at='2026-12-03T00:00:00Z')

    changes = ledger.changes_between(after=1, before=3)
    assert all(2 <= c['sequence'] < 3 for c in changes)
    at_time = ledger.changes_at('2026-12-03T00:00:00Z')
    assert any(c['type'] == 'retracted' for c in at_time)
    assert ledger.changes_for(EX.B, EX.C)


def test_snapshot_round_trip_preserves_withdrawal_semantics(tmp_path):
    ledger = HierarchyLedger('merged')
    _assert(ledger, EX.A, EX.B)
    _assert(ledger, EX.A, EX.C)
    _assert(ledger, EX.B, EX.D)
    _assert(ledger, EX.C, EX.D)

    destination = str(tmp_path / 'catalogue.json')
    ledger.save(destination)
    restored = load_snapshot(destination)

    assert restored.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    restored.withdraw(EX.A, EX.B, source='source-a')
    assert restored.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    restored.withdraw(EX.C, EX.D, source='source-a')
    assert not restored.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)


def test_snapshot_round_trip_preserves_cycle_conflict(tmp_path):
    ledger = HierarchyLedger('merged')
    ledger.add(EX.B, EX.D, source='old')
    ledger.add(EX.D, EX.B, source='new')

    destination = str(tmp_path / 'catalogue.json')
    ledger.save(destination)
    restored = load_snapshot(destination)

    assert len(restored.conflicts) == 1
    assert restored.conflicts[0]['child'] == str(EX.D)
    assert restored.conflicts[0]['parent'] == str(EX.B)
    assert restored.conflicts[0]['sources'] == ['new']
    assert restored.is_inferred(EX.B, SKOS.broader, EX.D)
    assert not restored.is_inferred(EX.D, SKOS.broader, EX.B)

    restored.withdraw(EX.D, EX.B, source='new')
    assert restored.conflicts == []


def test_merge_ledgers_preserves_source_identity():
    one = HierarchyLedger('institution-one')
    two = HierarchyLedger('institution-two')
    one.add(EX.A, EX.B, source='institution-one')
    two.add(EX.B, EX.D, source='institution-two')

    merged = merge_ledgers([one, two], ledger_id='merged')

    assert merged.sources_for(EX.A, EX.B) == {URIRef('institution-one')}
    assert merged.sources_for(EX.B, EX.D) == {URIRef('institution-two')}
    assert merged.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    merged.withdraw(EX.A, EX.B, source='institution-one')
    assert not merged.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)


def test_withdrawal_leaves_other_institutions_path_untouched():
    one = HierarchyLedger('institution-one')
    two = HierarchyLedger('institution-two')
    one.add(EX.A, EX.B, source='institution-one')
    one.add(EX.B, EX.D, source='institution-one')
    two.add(EX.A, EX.C, source='institution-two')
    two.add(EX.C, EX.D, source='institution-two')

    merged = merge_ledgers([one, two], ledger_id='merged')
    merged.withdraw(EX.A, EX.B, source='institution-one')

    assert merged.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)
    assert merged.supporting_sources(EX.A, EX.D) == {URIRef('institution-two')}
    assert merged.sources_for(EX.A, EX.C) == {URIRef('institution-two')}


def test_graph_base_preserves_labels_and_types():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='s')
    base = Graph()
    base.add((EX.A, SKOS.prefLabel, Literal('A', 'en')))
    base.add((EX.A, RDF.type, SKOS.Concept))

    result = ledger.graph(base)

    assert (EX.A, SKOS.prefLabel, Literal('A', 'en')) in result
    assert (EX.A, RDF.type, SKOS.Concept) in result


def test_canonical_edge_handles_inverse_predicates():
    assert _canonical_edge(EX.parent, SKOS.narrower, EX.child) == (
        EX.child, EX.parent)
    assert _canonical_edge(EX.child, SKOS.broader, EX.parent) == (
        EX.child, EX.parent)


def test_graph_output_is_compatible_with_rdflib():
    ledger = HierarchyLedger('merged')
    ledger.add(EX.A, EX.B, source='s')
    graph = ledger.graph()

    assert (EX.A, SKOS.broader, EX.B) in graph
    assert (EX.B, SKOS.narrower, EX.A) in graph
    assert (EX.A, SKOS.broaderTransitive, EX.B) in graph
    assert (EX.B, SKOS.narrowerTransitive, EX.A) in graph


def test_load_graph_inverts_narrower_predicates():
    ledger = HierarchyLedger('merged')
    graph = Graph()
    graph.add((EX.parent, SKOS.narrower, EX.child))
    ledger.load_graph(graph, source='source-a')

    assert ledger.sources_for(EX.child, EX.parent) == {URIRef('source-a')}
    assert ledger.is_inferred(EX.child, SKOS.broader, EX.parent)
    assert ledger.is_inferred(EX.parent, SKOS.narrower, EX.child)


def test_load_graph_supports_broad_match_as_direct_hierarchy():
    ledger = HierarchyLedger('merged')
    graph = Graph()
    graph.add((EX.A, SKOS.broadMatch, EX.B))
    ledger.load_graph(graph, source='source-a')

    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.B)


def test_hierarchy_cli_applies_withdrawal_and_writes_changes(tmp_path):
    from skosify.hierarchy_cli import main

    source_file = str(tmp_path / 'source.ttl')
    graph = Graph()
    graph.add((EX.A, SKOS.broader, EX.B))
    graph.add((EX.A, SKOS.broader, EX.C))
    graph.add((EX.B, SKOS.broader, EX.D))
    graph.add((EX.C, SKOS.broader, EX.D))
    graph.serialize(destination=source_file, format='turtle')

    catalogue = str(tmp_path / 'catalogue.json')
    changes = str(tmp_path / 'changes.json')

    assert main(['--source', 'source-a', '--add', source_file,
                 '--output', catalogue]) == 0
    first = json.loads(open(catalogue).read())
    assert any(item['predicate'] == str(SKOS.broaderTransitive)
               and item['subject'] == str(EX.A)
               and item['object'] == str(EX.D)
               for item in first['relations'])

    assert main(['--catalogue', catalogue, '--source', 'source-a',
                 '--withdraw', '%s>%s' % (EX.A, EX.B),
                 '--output', catalogue, '--changes', changes]) == 0
    second = json.loads(open(catalogue).read())
    assert any(item['predicate'] == str(SKOS.broaderTransitive)
               and item['subject'] == str(EX.A)
               and item['object'] == str(EX.D)
               for item in second['relations'])
    changed = json.loads(open(changes).read())
    assert any(c['type'] == 'retracted' for c in changed)
    assert not any(c['type'] == 'retracted'
                   and c.get('subject') == str(EX.A)
                   and c.get('object') == str(EX.D) for c in changed)
