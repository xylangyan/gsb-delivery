# -*- coding: utf-8 -*-
"""Parse the shared SKOS vocabulary plus publishing tickets into Python objects."""

import hashlib
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, SKOS

from .vocab import (
    APPROVAL, APPROVED, AUTHORIZED_CONCEPT, CHANGE, COLLECTION_PROP, CONCEPT,
    FEE, LABEL_CHANGE, LANGUAGE, LOCKED_NAME, LOCKED_NAME_PROP, MODE,
    MODE_NAME, PUB, READER, READER_PROP, SIGNED, SIGNED_REDIRECT,
    SOURCE_LABEL, TICKET, VALUE,
)


def _uri(value):
    return None if value is None else str(value)


def _text(value):
    return None if value is None else str(value)


def _language(value):
    lang = _text(value)
    if lang is None:
        return None
    return lang.replace("_", "-").lower()


def _boolean(value):
    if value is None:
        return None
    if isinstance(value, Literal):
        try:
            return bool(value.toPython())
        except Exception:
            pass
        text = str(value).strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
    return bool(value)


def _decimal(value):
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _first(graph, subject, predicate):
    return next(graph.objects(subject, predicate), None)


def _all(graph, subject, predicate):
    return list(graph.objects(subject, predicate))


def _one_text(graph, subject, predicate):
    values = [str(v) for v in graph.objects(subject, predicate)]
    if not values:
        return None
    return sorted(values)[0]


def _one_uri(graph, subject, predicate):
    values = sorted(str(v) for v in graph.objects(subject, predicate))
    return values[0] if values else None


def load_graph(source, rdf_format=None):
    """Load an RDF source into a fresh graph.

    ``source`` may be an rdflib Graph, a path or a file object.  An rdflib
    Graph is used directly: every caller treats its graph as read-only.
    """
    if isinstance(source, Graph):
        return source
    graph = Graph()
    if rdf_format:
        graph.parse(source=source, format=rdf_format)
    else:
        graph.parse(source=source)
    return graph


def _is_collection_label(graph, node):
    return (
        (node, RDF.type, PUB.CollectionLabel) in graph
        or ((node, COLLECTION_PROP, None) in graph and (node, CONCEPT, None) in graph)
    )


def _label_node_uri(collection, concept, language):
    digest = hashlib.sha1(
        ("%s\0%s\0%s" % (collection, concept, language or "")).encode("utf-8")
    ).hexdigest()
    return URIRef("urn:skos-publishing:label:" + digest)


@dataclass
class CollectionInfo:
    uri: str
    lookup_base: Optional[str] = None
    members: Set[str] = field(default_factory=set)
    readers: Set[str] = field(default_factory=set)

    def sorted_members(self):
        return sorted(self.members)


@dataclass
class ConceptInfo:
    uri: str
    pref: Dict[str, List[str]] = field(default_factory=dict)
    alt: Dict[str, List[str]] = field(default_factory=dict)
    hidden: Dict[str, List[str]] = field(default_factory=dict)
    broader: Set[str] = field(default_factory=set)
    narrower: Set[str] = field(default_factory=set)

    def labels(self, prop):
        return getattr(self, prop)


@dataclass
class CollectionLabel:
    collection: str
    concept: str
    language: str
    value: str
    prop: str = "pref"
    locked: bool = False
    node: Optional[str] = None
    source_label: Optional[str] = None
    ticket: Optional[str] = None
    approval: Optional[str] = None


@dataclass
class Reader:
    uri: str
    mode: str


@dataclass
class SignedRedirect:
    uri: str
    collection: str
    query: str
    concept: str
    modes: Tuple[str, ...]
    signed: bool = True


@dataclass
class Approval:
    uri: str
    approved: Optional[bool] = None
    fee: Optional[Decimal] = None
    changes: List[str] = field(default_factory=list)
    collections: Set[str] = field(default_factory=set)


@dataclass
class Change:
    uri: str
    collections: Tuple[str, ...]
    concept: str
    language: str
    value: str
    source_label: Optional[str] = None
    optional: bool = True
    approvals: List[str] = field(default_factory=list)
    ticket: Optional[str] = None


@dataclass
class Conflict:
    code: str
    collection: Optional[str] = None
    reader: Optional[str] = None
    concept: Optional[str] = None
    key: Optional[str] = None
    message: str = ""
    details: Dict[str, object] = field(default_factory=dict)

    def as_dict(self):
        result = {
            "code": self.code,
            "collection": self.collection,
            "reader": self.reader,
            "concept": self.concept,
            "key": self.key,
            "message": self.message,
        }
        result.update(self.details)
        return result


def clone_vocabulary(vocab, with_graph=False):
    """Clone the mutable parts of a vocabulary without copying its RDF graph.

    Label records are the only mutable state used by the planner.  The graph
    itself is immutable during planning, so sharing it keeps large libraries
    fast.
    """
    return Vocabulary(
        graph=deepcopy(vocab.graph) if with_graph else vocab.graph,
        collections={
            key: CollectionInfo(
                uri=info.uri,
                lookup_base=info.lookup_base,
                members=set(info.members),
                readers=set(info.readers),
            )
            for key, info in vocab.collections.items()
        },
        concepts={
            key: ConceptInfo(
                uri=info.uri,
                pref={lang: list(values) for lang, values in info.pref.items()},
                alt={lang: list(values) for lang, values in info.alt.items()},
                hidden={lang: list(values) for lang, values in info.hidden.items()},
                broader=set(info.broader),
                narrower=set(info.narrower),
            )
            for key, info in vocab.concepts.items()
        },
        collection_labels={
            key: CollectionLabel(**record.__dict__)
            for key, record in vocab.collection_labels.items()
        },
        locked_names={
            key: CollectionLabel(**record.__dict__)
            for key, record in vocab.locked_names.items()
        },
        readers=dict(vocab.readers),
        redirects=list(vocab.redirects),
        changes=list(vocab.changes),
        approvals=dict(vocab.approvals),
        label_index=None,
    )


@dataclass
class Vocabulary:
    graph: Graph
    collections: Dict[str, CollectionInfo]
    concepts: Dict[str, ConceptInfo]
    collection_labels: Dict[Tuple[str, str, str], CollectionLabel]
    locked_names: Dict[Tuple[str, str, str], CollectionLabel]
    readers: Dict[str, Reader]
    redirects: List[SignedRedirect]
    changes: List[Change] = field(default_factory=list)
    approvals: Dict[str, Approval] = field(default_factory=dict)
    label_index: Optional[Dict[Tuple[str, str], Dict[str, List[str]]]] = None

    @property
    def collection_uris(self):
        return sorted(self.collections)

    def modes(self):
        if not self.readers:
            return ["simplified", "traditional"]
        return sorted(set(reader.mode for reader in self.readers.values()))

    def members(self, collection):
        info = self.collections.get(collection)
        return info.sorted_members() if info else []

    def label_for(self, collection, concept, language, prop="pref"):
        """Return collection-specific labels, falling back to global labels."""
        language = _language(language)
        direct = self.collection_labels.get((collection, concept, language))
        if direct is not None and direct.prop == prop:
            return [direct.value]
        concept_info = self.concepts.get(concept)
        if concept_info is None:
            return []
        return list(concept_info.labels(prop).get(language, []))

    def display_label(self, collection, concept, mode):
        """Resolve the visible label for a reader mode.

        Simplified readers see only ``zh``.  Traditional readers prefer
        ``zh-Hant`` and fall back to ``zh``.  A collection-specific label
        always wins over a global label of the same language.
        """
        if mode == "simplified":
            languages = ("zh",)
        elif mode == "traditional":
            languages = ("zh-hant", "zh")
        else:
            raise ValueError("unknown reader mode: %s" % mode)

        for language in languages:
            locked = self.locked_names.get((collection, concept, language))
            if locked is not None:
                return locked.value
            direct = self.collection_labels.get((collection, concept, language))
            if direct is not None and direct.prop == "pref":
                return direct.value
            concept_info = self.concepts.get(concept)
            if concept_info is not None:
                values = concept_info.pref.get(language, [])
                if values:
                    return sorted(values)[0]
        return None

    def all_labels(self, collection, concept, prop="pref"):
        """Return collection-specific plus global labels for one property."""
        result = []
        language_values = {}
        concept_info = self.concepts.get(concept)
        if concept_info is not None:
            for language, values in concept_info.labels(prop).items():
                language_values.setdefault(language, set()).update(values)
        for record in self.collection_labels.values():
            if (
                record.collection == collection
                and record.concept == concept
                and record.prop == prop
            ):
                language_values.setdefault(record.language, set()).add(record.value)
        for language in sorted(language_values):
            for value in sorted(language_values[language]):
                result.append((language, value))
        # A locked name is also a visible/searchable label.
        for record in self.locked_names.values():
            if (
                record.collection == collection
                and record.concept == concept
                and prop == "pref"
            ):
                result.append((record.language, record.value))
        return result

    def label_map(self):
        """Per-collection label lookup, built once on first use."""
        if self.label_index is None:
            index = defaultdict(lambda: defaultdict(list))
            for record in self.collection_labels.values():
                index[(record.collection, record.concept)][record.prop].append(
                    (record.language, record.value)
                )
            for record in self.locked_names.values():
                index[(record.collection, record.concept)]["locked"].append(
                    (record.language, record.value)
                )
            self.label_index = {
                key: {prop: sorted(values) for prop, values in props.items()}
                for key, props in index.items()
            }
        return self.label_index


def parse_vocabulary(source, rdf_format=None, batch=None, batch_format=None):
    """Parse a vocabulary graph and an optional ticket/batch graph."""
    graph = load_graph(source, rdf_format)
    batch_graph = load_graph(batch, batch_format) if batch is not None else Graph()
    return _parse(graph, batch_graph)


def _parse(graph, batch_graph):
    collections: Dict[str, CollectionInfo] = {}
    concepts: Dict[str, ConceptInfo] = {}

    for concept in graph.subjects(RDF.type, SKOS.Concept):
        uri = str(concept)
        concepts.setdefault(uri, ConceptInfo(uri=uri))

    for concept in graph.subjects(SKOS.prefLabel, None):
        concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
    for concept in graph.subjects(SKOS.altLabel, None):
        concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
    for concept in graph.subjects(SKOS.hiddenLabel, None):
        concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))

    for collection in graph.subjects(RDF.type, SKOS.ConceptScheme):
        collections.setdefault(str(collection), CollectionInfo(uri=str(collection)))

    for collection, concept in graph.subject_objects(SKOS.inScheme):
        coll = collections.setdefault(str(collection), CollectionInfo(uri=str(collection)))
        coll.members.add(str(concept))
        concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))

    for collection, concept in graph.subject_objects(SKOS.member):
        coll = collections.setdefault(str(collection), CollectionInfo(uri=str(collection)))
        coll.members.add(str(concept))
        concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))

    for collection, concept in graph.subject_objects(SKOS.hasTopConcept):
        coll = collections.setdefault(str(collection), CollectionInfo(uri=str(collection)))
        coll.members.add(str(concept))

    for collection in collections:
        base = _one_text(graph, URIRef(collection), PUB.lookupBase)
        if base is not None:
            collections[collection].lookup_base = base

    for concept, label in graph.subject_objects(SKOS.prefLabel):
        info = concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
        language = _language(label.language)
        if language is not None:
            info.pref.setdefault(language, []).append(str(label))
    for concept, label in graph.subject_objects(SKOS.altLabel):
        info = concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
        language = _language(label.language)
        if language is not None:
            info.alt.setdefault(language, []).append(str(label))
    for concept, label in graph.subject_objects(SKOS.hiddenLabel):
        info = concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
        language = _language(label.language)
        if language is not None:
            info.hidden.setdefault(language, []).append(str(label))

    for concept, broader in graph.subject_objects(SKOS.broader):
        info = concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
        info.broader.add(str(broader))
        target = concepts.setdefault(str(broader), ConceptInfo(uri=str(broader)))
        target.narrower.add(str(concept))

    for concept, narrower in graph.subject_objects(SKOS.narrower):
        info = concepts.setdefault(str(concept), ConceptInfo(uri=str(concept)))
        info.narrower.add(str(narrower))
        target = concepts.setdefault(str(narrower), ConceptInfo(uri=str(narrower)))
        target.broader.add(str(concept))

    collection_labels: Dict[Tuple[str, str, str], CollectionLabel] = {}
    locked_names: Dict[Tuple[str, str, str], CollectionLabel] = {}

    # A node typed as both CollectionLabel and LockedName is locked.
    for node in set(graph.subjects(RDF.type, PUB.CollectionLabel)):
        locked = (node, RDF.type, LOCKED_NAME) in graph
        _read_collection_label(
            graph, node, collection_labels, locked_names, locked=locked
        )

    for concept, node in graph.subject_objects(LOCKED_NAME_PROP):
        if isinstance(node, Literal):
            continue
        _read_collection_label(
            graph, node, collection_labels, locked_names, locked=True,
            fallback_concept=concept,
        )

    for node in set(graph.subjects(RDF.type, LOCKED_NAME)):
        if (node, RDF.type, PUB.CollectionLabel) in graph:
            continue
        _read_collection_label(
            graph, node, collection_labels, locked_names, locked=True
        )

    readers: Dict[str, Reader] = {}
    for reader in graph.subjects(RDF.type, READER):
        mode = _reader_mode(graph, reader)
        if mode is not None:
            readers[str(reader)] = Reader(uri=str(reader), mode=mode)
    if not readers:
        readers = {
            "urn:skos-publishing:reader:simplified": Reader(
                uri="urn:skos-publishing:reader:simplified", mode="simplified"
            ),
            "urn:skos-publishing:reader:traditional": Reader(
                uri="urn:skos-publishing:reader:traditional", mode="traditional"
            ),
        }

    redirects = _read_redirects(graph, readers)
    if batch_graph is not graph:
        seen = {
            (item.uri, item.collection, item.query, item.concept, item.modes)
            for item in redirects
        }
        for item in _read_redirects(batch_graph, readers):
            marker = (item.uri, item.collection, item.query, item.concept, item.modes)
            if marker not in seen:
                redirects.append(item)
                seen.add(marker)
    changes, approvals = _read_changes(batch_graph, readers)

    return Vocabulary(
        graph=graph,
        collections=collections,
        concepts=concepts,
        collection_labels=collection_labels,
        locked_names=locked_names,
        readers=readers,
        redirects=redirects,
        changes=changes,
        approvals=approvals,
    )


def _reader_mode(graph, reader):
    mode = _first(graph, reader, MODE)
    if mode is None:
        mode = _first(graph, reader, PUB.readerMode)
    if mode is None:
        return None
    text = str(mode)
    if text in MODE_NAME:
        return MODE_NAME[text]
    lowered = text.lower().rsplit("#", 1)[-1].rsplit("/", 1)[-1]
    if lowered in ("simplified", "traditional"):
        return lowered
    return None


def _read_collection_label(graph, node, collection_labels, locked_names, locked, fallback_concept=None):
    collection = _one_uri(graph, node, COLLECTION_PROP)
    concept = _one_uri(graph, node, CONCEPT) or (str(fallback_concept) if fallback_concept else None)
    language = _language(_first(graph, node, LANGUAGE))
    value = _one_text(graph, node, VALUE)
    if collection is None or concept is None or language is None or value is None:
        return
    prop_uri = _one_uri(graph, node, PUB.labelType) or _one_uri(graph, node, PUB.property)
    prop = "pref"
    if prop_uri:
        if prop_uri == str(SKOS.altLabel):
            prop = "alt"
        elif prop_uri == str(SKOS.hiddenLabel):
            prop = "hidden"
    record = CollectionLabel(
        collection=collection,
        concept=concept,
        language=language,
        value=value,
        prop=prop,
        locked=locked,
        node=str(node),
        source_label=_one_text(graph, node, SOURCE_LABEL),
        ticket=_one_text(graph, node, TICKET),
        approval=_one_uri(graph, node, PUB.approval),
    )
    if locked:
        locked_names[(collection, concept, language)] = record
    else:
        collection_labels[(collection, concept, language)] = record


def _read_redirects(graph, readers):
    redirects = []
    for node in set(graph.subjects(RDF.type, SIGNED_REDIRECT)):
        collection = _one_uri(graph, node, COLLECTION_PROP)
        concept = (
            _one_uri(graph, node, AUTHORIZED_CONCEPT)
            or _one_uri(graph, node, PUB.target)
            or _one_uri(graph, node, CONCEPT)
        )
        queries = [str(v) for v in graph.objects(node, PUB.query)]
        queries += [str(v) for v in graph.objects(node, SOURCE_LABEL)]
        queries += [str(v) for v in graph.objects(node, VALUE)]
        if collection is None or concept is None or not queries:
            continue

        modes = set()
        for reader_uri in graph.objects(node, READER_PROP):
            reader = readers.get(str(reader_uri))
            if reader is not None:
                modes.add(reader.mode)
        for mode_value in graph.objects(node, MODE):
            text = str(mode_value)
            if text in MODE_NAME:
                modes.add(MODE_NAME[text])
            else:
                lowered = text.lower().rsplit("#", 1)[-1].rsplit("/", 1)[-1]
                if lowered in ("simplified", "traditional"):
                    modes.add(lowered)
        if not modes:
            modes = {"simplified", "traditional"}

        signed_value = _first(graph, node, SIGNED)
        signed = True if signed_value is None else bool(_boolean(signed_value))
        for query in sorted(set(queries)):
            redirects.append(
                SignedRedirect(
                    uri=str(node),
                    collection=collection,
                    query=query,
                    concept=concept,
                    modes=tuple(sorted(modes)),
                    signed=signed,
                )
            )
    return redirects


def _read_changes(batch_graph, readers):
    approvals: Dict[str, Approval] = {}

    for node in set(batch_graph.subjects(RDF.type, APPROVAL)):
        approval = Approval(
            uri=str(node),
            approved=_boolean(_first(batch_graph, node, APPROVED)),
            fee=_decimal(_first(batch_graph, node, FEE)),
            collections=set(str(v) for v in batch_graph.objects(node, COLLECTION_PROP)),
        )
        approvals[str(node)] = approval

    for node, change in batch_graph.subject_objects(CHANGE):
        approval = approvals.setdefault(str(node), Approval(uri=str(node)))
        approval.changes.append(str(change))

    changes = []
    for node in set(batch_graph.subjects(RDF.type, LABEL_CHANGE)):
        collections = tuple(sorted(str(v) for v in batch_graph.objects(node, COLLECTION_PROP)))
        concept = _one_uri(batch_graph, node, CONCEPT)
        language = _language(_first(batch_graph, node, LANGUAGE))
        value = _one_text(batch_graph, node, VALUE)
        if concept is None or language is None or value is None:
            continue
        approvals_for_change = sorted(
            str(v) for v in batch_graph.objects(node, PUB.approval)
        )
        for approval_uri, approval in approvals.items():
            if str(node) in approval.changes and approval_uri not in approvals_for_change:
                approvals_for_change.append(approval_uri)
        ticket = _one_text(batch_graph, node, TICKET)
        changes.append(
            Change(
                uri=str(node),
                collections=collections,
                concept=concept,
                language=language,
                value=value,
                source_label=_one_text(batch_graph, node, SOURCE_LABEL),
                optional=_boolean(_first(batch_graph, node, PUB.optional)) is not False,
                approvals=sorted(set(approvals_for_change)),
                ticket=ticket,
            )
        )

    # Approvals may be attached to the ticket as a whole.
    for approval_uri, approval in approvals.items():
        node = URIRef(approval_uri)
        ticket = _one_text(batch_graph, node, TICKET)
        if ticket is None:
            continue
        for change in changes:
            if change.ticket == ticket and approval_uri not in change.approvals:
                change.approvals.append(approval_uri)
                change.approvals.sort()

    return changes, approvals


def deterministic_label_node(collection, concept, language):
    return _label_node_uri(collection, concept, language)
