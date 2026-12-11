# -*- coding: utf-8 -*-
"""Orchestrate planning, validation, reads and atomic publication."""

from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional

from rdflib import Literal, URIRef
from rdflib.namespace import RDF

from .changes import ChangeResult, plan_changes
from .errors import PublishConflict
from .index import build_collection_index, validate_redirects
from .model import Vocabulary, clone_vocabulary, parse_vocabulary
from .normalize import normalize_lookup_key
from .reader import lookup_graph, reader_view
from .store import (
    PublicationStore, PublishedImage, display_published, lookup_published,
    materialize_label_graph,
)
from .vocab import PUB


def _mode_names(vocab):
    return sorted({reader.mode for reader in vocab.readers.values()})


def _lookup_queries(vocab, collections):
    """Return deterministic query probes for pre/post publication reads."""
    label_map = vocab.label_map()
    redirects = {}
    for redirect in vocab.redirects:
        redirects.setdefault(redirect.collection, []).append(redirect.query)

    probes = []
    seen = set()
    for collection in sorted(collections):
        info = vocab.collections.get(collection)
        if info is None:
            continue
        for concept in info.sorted_members():
            concept_info = vocab.concepts.get(concept)
            values = []
            if concept_info is not None:
                for prop in ("pref", "alt", "hidden"):
                    for language_values in concept_info.labels(prop).values():
                        values.extend(language_values)
            for prop_values in label_map.get(
                (collection, concept), {}
            ).values():
                values.extend(value for _language, value in prop_values)
            for value in sorted(set(values)):
                marker = (collection, normalize_lookup_key(value))
                if marker in seen:
                    continue
                seen.add(marker)
                probes.append((collection, value))
        for query in sorted(set(redirects.get(collection, []))):
            marker = (collection, normalize_lookup_key(query))
            if marker in seen:
                continue
            seen.add(marker)
            probes.append((collection, query))
    return probes


def snapshot(vocab, collections=None, probes=None, affected_only=False):
    """Return pre/post lookup results for every collection and reader mode."""
    modes = _mode_names(vocab)
    collections = sorted(collections or vocab.collections)
    if affected_only and probes is None:
        probes = []
        for collection in collections:
            info = vocab.collections.get(collection)
            if info is None:
                continue
            # Probe only members touched by the change plus redirects; this
            # keeps an incremental receipt proportional to the affected set.
            for concept in info.sorted_members():
                values = [concept]
                concept_info = vocab.concepts.get(concept)
                if concept_info is not None:
                    for language_values in concept_info.pref.values():
                        values.extend(language_values)
                for prop_values in vocab.label_map().get(
                    (collection, concept), {}
                ).values():
                    values.extend(value for _language, value in prop_values)
                for value in sorted(set(values)):
                    probes.append((collection, value))
            for redirect in vocab.redirects:
                if redirect.collection == collection:
                    probes.append((collection, redirect.query))
    probes = probes if probes is not None else _lookup_queries(vocab, collections)
    by_collection = {}
    for probe_collection, query in probes:
        by_collection.setdefault(probe_collection, []).append(query)

    results = []
    for collection in collections:
        queries = by_collection.get(collection, [])
        if not queries:
            continue
        # Build each collection index once per mode, never inside the probe loop.
        indexes = {
            mode: build_collection_index(vocab, collection, [mode])[0].mode(mode)
            for mode in modes
        }
        for mode in modes:
            mode_index = indexes[mode]
            for query in queries:
                results.append(
                    {
                        "collection": collection,
                        "reader": mode,
                        "query": query,
                        "concepts": mode_index.concepts_for(query),
                    }
                )
    return results


def _concept_signature(concept):
    if concept is None:
        return None
    return (
        tuple(sorted(
            (lang, tuple(sorted(values))) for lang, values in concept.pref.items()
        )),
        tuple(sorted(
            (lang, tuple(sorted(values))) for lang, values in concept.alt.items()
        )),
        tuple(sorted(
            (lang, tuple(sorted(values))) for lang, values in concept.hidden.items()
        )),
        tuple(sorted(concept.broader)),
        tuple(sorted(concept.narrower)),
    )


def _semantic_changed_collections(before, after):
    """Collections whose members or member labels/relations changed."""
    changed = set()
    for collection in set(before.collections) | set(after.collections):
        old = before.collections.get(collection)
        new = after.collections.get(collection)
        if (
            old is None or new is None
            or set(old.members) != set(new.members)
            or old.lookup_base != new.lookup_base
        ):
            changed.add(collection)

    for concept in set(before.concepts) | set(after.concepts):
        if _concept_signature(before.concepts.get(concept)) != _concept_signature(
            after.concepts.get(concept)
        ):
            for collection, info in after.collections.items():
                if concept in info.members:
                    changed.add(collection)
    return changed


def _label_records(graph):
    """Index collection-label records by semantic key, not blank-node id."""
    records = {}
    for node in graph.subjects(RDF.type, PUB.CollectionLabel):
        collection = next(graph.objects(node, PUB.collection), None)
        concept = next(graph.objects(node, PUB.concept), None)
        language = next(graph.objects(node, PUB.language), None)
        if None in (collection, concept, language):
            continue
        values = {}
        for predicate, obj in graph.predicate_objects(node):
            if predicate in (RDF.type, PUB.collection, PUB.concept, PUB.language):
                continue
            values[str(predicate)] = str(obj)
        key = (str(collection), str(concept), str(language).lower())
        records[key] = values
    return records


def _label_diff(before, after):
    """Diff collection-label values, the actual write scope of a change."""
    before_records = _label_records(before)
    after_records = _label_records(after)
    added = []
    removed = []
    for key in sorted(set(before_records) | set(after_records)):
        old = before_records.get(key, {})
        new = after_records.get(key, {})
        if old == new:
            continue
        collection, concept, language = key
        for predicate in sorted(set(old) | set(new)):
            if old.get(predicate) == new.get(predicate):
                continue
            if predicate in old:
                removed.append(
                    (URIRef(collection), URIRef(predicate), Literal(old[predicate]))
                )
            if predicate in new:
                added.append(
                    (URIRef(collection), URIRef(predicate), Literal(new[predicate]))
                )
    return added, removed


def publish_initial(batch, source, rdf_format=None, batch_format=None,
                    store_root="publication", failpoint=None, collections=None):
    """Publish a first generation from a source graph and optional ticket."""
    vocab = parse_vocabulary(source, rdf_format, batch, batch_format)
    before = clone_vocabulary(vocab, with_graph=True)
    working, results, indexes, conflicts, changed = plan_changes(
        vocab, collections, index_all=True
    )

    blocking = _blocking_results(results)
    if conflicts or blocking:
        raise PublishConflict(conflicts + _result_conflicts(blocking))

    # The first generation publishes every collection, even when no label
    # change was requested.
    scope = sorted(indexes)
    post = snapshot(working, scope)
    pre = snapshot(before, scope)
    store = PublicationStore(store_root, failpoint=failpoint)
    added, removed = _label_diff(
        materialize_label_graph(before), materialize_label_graph(working)
    )

    writes = index_writes(indexes, scope)
    receipt = _build_receipt(
        working, results, scope, pre, post, added, removed, writes,
        reused=[], previous=None,
    )
    receipt["indexWrites"] = writes
    image = store.publish(
        working, indexes, receipt, affected_collections=scope,
        previous_graph=None,
    )
    return PublishOutcome(image=image, store=store, vocab=working, results=results,
                          pre=pre, post=post, conflicts=[], affected=scope)


def publish_update(batch, source, rdf_format=None, batch_format=None,
                   store_root="publication", failpoint=None, collections=None):
    """Publish a new generation over an existing one.

    Only collections whose labels actually changed are re-indexed.  Other
    published collections are carried over by manifest reference and are
    neither read nor rewritten.
    """
    store = PublicationStore(store_root, failpoint=failpoint)
    current = store.open_current()
    if current is None:
        return publish_initial(
            batch, source, rdf_format, batch_format, store_root,
            failpoint, collections,
        )

    base_vocab = current.load_vocabulary_with_graph()
    batch_vocab = parse_vocabulary(source, rdf_format, batch, batch_format)
    merged = _merge_ticket(base_vocab, batch_vocab, graph=batch_vocab.graph)
    before = base_vocab

    working, results, fresh_indexes, conflicts, changed = plan_changes(
        merged, collections, index_all=False
    )

    # Collections whose semantic content did not change are carried over as-is.
    # Never rebuild or rescan their indexes here.
    blocking = _blocking_results(results)
    if conflicts or blocking:
        raise PublishConflict(conflicts + _result_conflicts(blocking))

    semantic_changed = _semantic_changed_collections(before, working)
    new_collections = set(working.collections) - set(before.collections)
    affected = (
        set(changed) | semantic_changed | new_collections
    ) & set(merged.collections)
    if collections is not None:
        affected &= set(collections)
    affected = sorted(affected)

    # A no-op ticket on unchanged source RDF must not create a generation.
    if not affected:
        receipt = _build_receipt(
            working, results, [], [], [], [], [],
            writes=[], reused=list(current.collections),
            previous=current.generation,
        )
        receipt["generation"] = current.generation
        receipt["currentGeneration"] = current.generation
        return PublishOutcome(
            image=current, store=store, vocab=working, results=results,
            pre=[], post=[], conflicts=[], affected=[],
            unaffected=list(current.collections), previous=current,
            receipt_data=receipt,
        )

    # Source RDF changes can affect collections without a ticket label write;
    # build those indexes now so the new generation stays consistent.
    all_indexes = dict(fresh_indexes)
    for collection in affected:
        if collection in all_indexes:
            continue
        index, found = build_collection_index(working, collection)
        all_indexes[collection] = index
        conflicts.extend(found)
        if any(redirect.collection == collection for redirect in working.redirects):
            conflicts.extend(validate_redirects(working, index))

    # Indexes for unaffected collections stay exactly as published.  They are
    # referenced from the new manifest without being read or rewritten.
    carry_over = {}
    for collection in current.collections:
        if collection in affected:
            continue
        entry = dict(current.manifest["collections"][collection])
        # Remember the actual physical generation that holds this index.
        entry["previousGeneration"] = current.generation
        carry_over[collection] = entry

    scope = affected
    pre = snapshot(before, scope, affected_only=True)
    post = snapshot(working, scope, affected_only=True)
    fresh_indexes = {
        collection: all_indexes[collection] for collection in affected
    }

    added, removed = _label_diff(
        materialize_label_graph(before), materialize_label_graph(working)
    )

    writes = index_writes(fresh_indexes, affected)
    receipt = _build_receipt(
        working, results, affected, pre, post, added, removed, writes,
        reused=sorted(carry_over), previous=current.generation,
    )

    image = store.publish(
        working, fresh_indexes, receipt,
        affected_collections=affected, carry_over=carry_over,
        previous_graph=before.graph,
    )
    return PublishOutcome(
        image=image, store=store, vocab=working, results=results,
        pre=pre, post=post, conflicts=[], affected=affected,
        unaffected=sorted(carry_over), previous=current,
    )


def index_writes(indexes, collections):
    writes = []
    for collection in sorted(collections):
        index = indexes[collection]
        writes.append(
            {
                "kind": "index",
                "collection": collection,
                "concepts": index.stats.get("concepts", 0),
                "lookupSlots": index.stats.get("lookupSlots", 0),
            }
        )
    return writes


def _blocking_results(results):
    return [
        result for result in results
        if result.status in ("blocked",)
        or (
            result.status == "applied"
            and any(
                collision.get("code") not in (
                    "locked_name", "locked_name_taken",
                    "concept_not_member", "collection_missing",
                )
                for collision in result.collisions
            )
        )
    ]


def _result_conflicts(blocking):
    conflicts = []
    for result in blocking:
        conflicts.extend(result.collisions)
    # Blocking results without structured collisions still need a reason.
    if blocking and not conflicts:
        conflicts = [
            {
                "code": "blocked",
                "change": result.change,
                "reason": result.reason,
            }
            for result in blocking
        ]
    return conflicts


def _merge_ticket(base, batch, graph=None):
    merged = clone_vocabulary(base)
    merged.changes = list(batch.changes)
    merged.approvals = dict(batch.approvals)
    # The ticket source is the shared vocabulary graph, so collection-specific
    # label and redirect records are refreshed from it.  The previously
    # published graph supplies anything the source no longer contains.
    merged.collection_labels = dict(batch.collection_labels)
    merged.locked_names = dict(batch.locked_names)
    merged.redirects = list(batch.redirects)
    merged.collections = dict(batch.collections)
    merged.concepts = dict(batch.concepts)
    merged.readers = dict(batch.readers) or dict(base.readers)
    if graph is not None:
        merged.graph = graph
    return merged


def _build_receipt(vocab, results, affected, pre, post, added, removed,
                   writes, reused, previous):
    fees = Decimal("0")
    for result in results:
        if result.status == "applied" and result.fee_charged:
            try:
                fees += Decimal(result.fee_charged)
            except Exception:
                pass

    return {
        "previousGeneration": previous,
        "affectedCollections": sorted(affected),
        "reusedCollections": sorted(reused),
        "changeResults": [result.as_dict() for result in results],
        "fees": {
            "total": str(fees),
            "currency": "CNY",
            "chargedOn": "actual graph changes",
        },
        "lookups": {
            "before": pre,
            "after": post,
        },
        "graphChanges": {
            "added": [
                {"subject": str(s), "predicate": str(p), "object": str(o)}
                for s, p, o in added
            ],
            "removed": [
                {"subject": str(s), "predicate": str(p), "object": str(o)}
                for s, p, o in removed
            ],
        },
        "writes": writes,
    }


@dataclass
class PublishOutcome:
    image: PublishedImage
    store: PublicationStore
    vocab: Vocabulary
    results: List[ChangeResult]
    pre: List[dict]
    post: List[dict]
    conflicts: List
    affected: List[str]
    unaffected: List[str] = None
    previous: Optional[PublishedImage] = None
    receipt_data: Optional[dict] = None

    def receipt(self):
        if self.receipt_data is not None:
            return self.receipt_data
        return self.image.receipt()

    def lookup_from_index(self, collection, reader, query):
        return lookup_published(
            self.image, collection, reader, query, root=self.store.root
        )

    def lookup_from_rdf(self, collection, reader, query):
        return lookup_graph(self.image.load_graph(), collection, reader, query)

    def display_from_index(self, collection, reader):
        return display_published(
            self.image, collection, reader, root=self.store.root
        )

    def display_from_rdf(self, collection, reader):
        return reader_view(self.image.load_graph(), collection, reader)


def read_back(image, store_root, collection, reader, queries):
    """Run both real read paths over one published image and compare them."""
    results = []
    graph = image.load_graph()
    for query in queries:
        from_index = lookup_published(
            image, collection, reader, query, root=store_root
        )
        from_rdf = lookup_graph(graph, collection, reader, query)
        results.append(
            {
                "query": query,
                "index": from_index,
                "rdf": from_rdf,
                "agree": from_index["concepts"] == from_rdf["concepts"],
            }
        )
    return results
