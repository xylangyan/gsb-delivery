# -*- coding: utf-8 -*-
"""Read a published vocabulary directly from its RDF graph.

This is deliberately independent of the persisted index format, so the same
question can be answered by both real read paths.
"""

from rdflib import URIRef
from rdflib.namespace import RDF, SKOS

from .index import MODE_LANGUAGES
from .normalize import normalize_lookup_key
from .vocab import (
    AUTHORIZED_CONCEPT, COLLECTION_PROP, CONCEPT, LANGUAGE, LOCKED_NAME,
    LOCKED_NAME_PROP, PUB, SIGNED_REDIRECT, SOURCE_LABEL, VALUE,
)


def _objects(graph, subject, predicate):
    return sorted(str(value) for value in graph.objects(subject, predicate))


def _collection_members(graph, collection):
    node = URIRef(collection)
    members = set()
    for member in graph.objects(node, SKOS.member):
        members.add(str(member))
    for member in graph.subjects(SKOS.inScheme, node):
        members.add(str(member))
    for member in graph.objects(node, SKOS.hasTopConcept):
        members.add(str(member))
    return sorted(members)


def _collection_records(graph):
    records = []

    def record_from_node(node):
        collection = next(graph.objects(node, COLLECTION_PROP), None)
        concept = next(graph.objects(node, CONCEPT), None)
        language = next(graph.objects(node, LANGUAGE), None)
        value = next(graph.objects(node, VALUE), None)
        prop = next(graph.objects(node, PUB.property), None)
        if None in (collection, concept, language, value):
            return
        records.append(
            {
                "collection": str(collection),
                "concept": str(concept),
                "language": str(language).lower(),
                "value": str(value),
                "property": str(prop) if prop is not None else str(SKOS.prefLabel),
                "locked": (node, RDF.type, LOCKED_NAME) in graph,
            }
        )

    for node in set(graph.subjects(RDF.type, PUB.CollectionLabel)):
        record_from_node(node)

    # Older-style locked names directly on concepts.
    for concept, node in graph.subject_objects(LOCKED_NAME_PROP):
        collection = next(graph.objects(node, COLLECTION_PROP), None)
        language = next(graph.objects(node, LANGUAGE), None)
        value = next(graph.objects(node, VALUE), None)
        if None in (collection, language, value):
            continue
        records.append(
            {
                "collection": str(collection),
                "concept": str(concept),
                "language": str(language).lower(),
                "value": str(value),
                "property": str(SKOS.prefLabel),
                "locked": True,
            }
        )
    return records


def _pref_value(graph, records, collection, concept, language):
    for record in records:
        if (
            record["collection"] == collection
            and record["concept"] == concept
            and record["language"] == language
            and record["property"] == str(SKOS.prefLabel)
        ):
            return (
                record["value"],
                "locked" if record["locked"] else "collection",
            )
    for literal in graph.objects(URIRef(concept), SKOS.prefLabel):
        if (literal.language or "").lower() == language:
            return str(literal), "global"
    return None, None


def preferred_language_order(mode):
    """Exactly the display rule: zh for simplified, zh-Hant then zh."""
    if mode == "traditional":
        return ("zh-hant", "zh")
    return ("zh",)


def _visible_languages(language):
    return MODE_LANGUAGES[language]


def lookup_graph(graph, collection, mode, query):
    """Resolve a query from RDF alone."""
    key = normalize_lookup_key(query)
    members = set(_collection_members(graph, collection))
    records = [
        record for record in _collection_records(graph)
        if record["collection"] == collection
    ]
    visible = _visible_languages(mode)

    concepts = set()
    matched = []

    def add(concept, language, value, prop):
        concepts.add(concept)
        matched.append(
            {
                "concept": concept,
                "language": language,
                "value": str(value),
                "property": prop,
            }
        )

    for concept in sorted(members):
        if normalize_lookup_key(concept) == key:
            add(concept, None, concept, "concept")

        for record in records:
            if record["concept"] != concept:
                continue
            if record["language"] not in visible:
                continue
            if normalize_lookup_key(record["value"]) != key:
                continue
            prop = "pref"
            if record["property"] == str(SKOS.altLabel):
                prop = "alt"
            elif record["property"] == str(SKOS.hiddenLabel):
                prop = "hidden"
            add(concept, record["language"], record["value"], prop)

        for prop, kind in (
            (SKOS.prefLabel, "pref"),
            (SKOS.altLabel, "alt"),
            (SKOS.hiddenLabel, "hidden"),
        ):
            for literal in graph.objects(URIRef(concept), prop):
                language = (literal.language or "").lower()
                if language and language not in visible:
                    continue
                if normalize_lookup_key(literal) != key:
                    continue
                add(concept, language or None, literal, kind)

    for node in graph.subjects(RDF.type, SIGNED_REDIRECT):
        target_collection = next(graph.objects(node, COLLECTION_PROP), None)
        if target_collection is None or str(target_collection) != collection:
            continue
        concept = next(graph.objects(node, AUTHORIZED_CONCEPT), None)
        if concept is None:
            continue
        for source in graph.objects(node, SOURCE_LABEL):
            if normalize_lookup_key(source) == key:
                add(str(concept), None, source, "redirect")

    deduped = {}
    for entry in matched:
        marker = (entry["concept"], entry["language"], entry["value"], entry["property"])
        deduped[marker] = entry
    return {
        "collection": collection,
        "reader": mode,
        "query": query,
        "key": key,
        "concepts": sorted(concepts),
        "entries": [deduped[key] for key in sorted(deduped, key=lambda item: tuple(str(part) for part in item))],
    }


def reader_view(graph, collection, mode):
    """Return each member's displayed name for one reader terminal."""
    records = [
        record for record in _collection_records(graph)
        if record["collection"] == collection
    ]
    view = {}
    for concept in _collection_members(graph, collection):
        value = None
        language = None
        source = None
        for candidate in preferred_language_order(mode):
            value, source = _pref_value(graph, records, collection, concept, candidate)
            if value is not None:
                language = candidate
                break
        if value is None:
            found = sorted(
                (str(label), (label.language or "").lower())
                for label in graph.objects(URIRef(concept), SKOS.prefLabel)
                if not (label.language or "").lower().startswith("zh")
            )
            if found:
                value, language = found[0]
                source = "global"
        if value is None:
            value = concept.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
            source = "uri"
        view[concept] = {
            "value": value,
            "language": language,
            "source": source,
            "key": normalize_lookup_key(value),
        }
    return view
