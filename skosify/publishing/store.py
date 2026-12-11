# -*- coding: utf-8 -*-
"""Atomic, generation-based storage for published vocabulary images.

Every publication is written into a new generation directory.  A published
generation becomes visible only when the ``CURRENT`` pointer is replaced.
If anything fails before that, the previous generation and its indexes remain
completely intact.

Unchanged collection indexes are not rewritten: the new generation references
the parent generation's identical index file.  The receipt records exactly
which collections were read for reuse and which were written.
"""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, SKOS

from .index import CollectionIndex
from .model import parse_vocabulary
from .normalize import normalize_lookup_key
from .vocab import (
    COLLECTION_PROP, CONCEPT, LANGUAGE, LOCKED_NAME, LOCKED_NAME_PROP, PUB,
    VALUE,
)

CURRENT = "CURRENT"
GENERATIONS = "generations"
MANIFEST = "manifest.json"
GRAPH = "graph.ttl"
INDEX_DIR = "indexes"
RECEIPT = "receipt.json"


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def index_filename(collection):
    return hashlib.sha256(collection.encode("utf-8")).hexdigest() + ".json"


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def materialize_label_graph(vocab):
    """Return only the mutable collection-label records of a vocabulary."""
    graph = Graph()

    def add_record(record, locked):
        node = URIRef(
            "urn:skos-publishing:label:"
            + hashlib.sha1(
                ("%s\0%s\0%s" % (
                    record.collection, record.concept, record.language
                )).encode("utf-8")
            ).hexdigest()
        )
        graph.add((node, RDF.type, PUB.CollectionLabel))
        if locked:
            graph.add((node, RDF.type, LOCKED_NAME))
        graph.add((node, COLLECTION_PROP, URIRef(record.collection)))
        graph.add((node, CONCEPT, URIRef(record.concept)))
        graph.add((node, LANGUAGE, Literal(record.language)))
        graph.add((node, VALUE, Literal(record.value)))
        prop = SKOS.prefLabel
        if record.prop == "alt":
            prop = SKOS.altLabel
        elif record.prop == "hidden":
            prop = SKOS.hiddenLabel
        graph.add((node, PUB.property, prop))
        if locked:
            graph.add((URIRef(record.concept), LOCKED_NAME_PROP, node))

    for record in sorted(
        vocab.collection_labels.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        add_record(record, locked=False)
    for record in sorted(
        vocab.locked_names.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        add_record(record, locked=True)
    return graph


def _copy_graph(triples):
    graph = Graph()
    for triple in triples:
        graph.add(triple)
    return graph


def materialize_graph(vocab, previous_graph=None):
    """Return the shared RDF graph with the current collection label records.

    When ``previous_graph`` is supplied, only the label records that differ
    from that graph are added or removed.
    """
    label_nodes = set(vocab.graph.subjects(RDF.type, PUB.CollectionLabel))
    label_nodes.update(vocab.graph.subjects(RDF.type, LOCKED_NAME))
    # Legacy locked-name records are blank nodes linked from their concept.
    label_nodes.update(vocab.graph.objects(None, LOCKED_NAME_PROP))
    # Their node properties are identified by carrying a collection.
    label_nodes.update(
        node for node in vocab.graph.subjects(COLLECTION_PROP, None)
        if (node, CONCEPT, None) in vocab.graph
        and (node, VALUE, None) in vocab.graph
    )
    graph = _copy_graph(
        triple for triple in vocab.graph
        if not any(
            triple[0] == node or triple[2] == node
            for node in label_nodes
        )
    )

    def add_record(record, locked):
        node = URIRef(
            "urn:skos-publishing:label:"
            + hashlib.sha1(
                ("%s\0%s\0%s" % (
                    record.collection, record.concept, record.language
                )).encode("utf-8")
            ).hexdigest()
        )
        graph.add((node, RDF.type, PUB.CollectionLabel))
        if locked:
            graph.add((node, RDF.type, LOCKED_NAME))
        graph.add((node, COLLECTION_PROP, URIRef(record.collection)))
        graph.add((node, CONCEPT, URIRef(record.concept)))
        graph.add((node, LANGUAGE, Literal(record.language)))
        graph.add((node, VALUE, Literal(record.value)))
        prop = SKOS.prefLabel
        if record.prop == "alt":
            prop = SKOS.altLabel
        elif record.prop == "hidden":
            prop = SKOS.hiddenLabel
        graph.add((node, PUB.property, prop))
        if locked:
            graph.add((URIRef(record.concept), LOCKED_NAME_PROP, node))

    for record in sorted(
        vocab.collection_labels.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        add_record(record, locked=False)
    for record in sorted(
        vocab.locked_names.values(),
        key=lambda item: (item.collection, item.concept, item.language),
    ):
        add_record(record, locked=True)

    if previous_graph is not None:
        previous_labels = set()
        previous_labels.update(previous_graph.subjects(RDF.type, PUB.CollectionLabel))
        previous_labels.update(previous_graph.subjects(RDF.type, LOCKED_NAME))
        previous_labels.update(previous_graph.objects(None, LOCKED_NAME_PROP))
        # Drop records that existed only in the previous generation.
        for node in previous_labels:
            current_node = any(graph.triples((node, None, None)))
            for triple in previous_graph.triples((node, None, None)):
                if triple not in graph and not current_node:
                    graph.remove(triple)
            for triple in previous_graph.triples((None, None, node)):
                if triple not in graph:
                    graph.remove(triple)
    return graph


@dataclass
class PublishedImage:
    generation: str
    path: Path
    manifest: dict

    @property
    def collections(self):
        return sorted(self.manifest.get("collections", {}))

    def load_graph(self):
        graph = Graph()
        graph.parse(str(self.path / GRAPH), format="turtle")
        return graph

    def load_vocabulary(self):
        return parse_vocabulary(str(self.path / GRAPH), rdf_format="turtle")

    def load_vocabulary_with_graph(self):
        """Load the published RDF once and parse both views from that graph."""
        graph = self.load_graph()
        return parse_vocabulary(graph)

    def load_index(self, collection, root=None):
        entry = self.manifest.get("collections", {}).get(collection)
        if entry is None:
            return None
        base = self.path
        if entry.get("carriedFrom") and entry.get("previousGeneration"):
            if root is None:
                root = self.path.parent.parent
            base = Path(root) / GENERATIONS / entry["previousGeneration"]
        elif entry.get("reusedFrom"):
            if root is None:
                root = self.path.parent.parent
            base = Path(root) / GENERATIONS / entry["reusedFrom"]
        path = base / INDEX_DIR / entry["index"]
        if not path.exists():
            raise IOError("published index is missing: %s" % path)
        with open(path, "r", encoding="utf-8") as handle:
            return CollectionIndex.from_dict(json.load(handle))

    def receipt(self):
        path = self.path / RECEIPT
        if not path.exists():
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)


class PublicationStore:
    """Stores published generations and switches them atomically."""

    def __init__(self, root, failpoint=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.failpoint = failpoint

    def _point(self, name):
        if self.failpoint is not None:
            self.failpoint(name)
        return name

    @property
    def current_pointer(self):
        return self.root / CURRENT

    def current_generation(self):
        if not self.current_pointer.exists():
            return None
        value = self.current_pointer.read_text(encoding="utf-8").strip()
        return value or None

    def open_current(self):
        generation = self.current_generation()
        if generation is None:
            return None
        path = self.root / GENERATIONS / generation
        manifest_path = path / MANIFEST
        if not manifest_path.exists():
            raise IOError("current generation is incomplete: %s" % generation)
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        return PublishedImage(generation=generation, path=path, manifest=manifest)

    def _next_generation(self):
        gens_dir = self.root / GENERATIONS
        numbers = []
        if gens_dir.exists():
            for child in gens_dir.iterdir():
                if child.is_dir() and child.name.startswith("g") and child.name[1:].isdigit():
                    numbers.append(int(child.name[1:]))
        return "g%04d" % ((max(numbers) + 1) if numbers else 1)

    def publish(self, vocab, indexes, receipt, affected_collections=None,
                carry_over=None, previous_graph=None):
        """Write a complete generation, then atomically switch ``CURRENT``.

        ``carry_over`` maps unaffected collections to their existing manifest
        entries.  Those indexes are referenced without reading or rewriting
        their files.
        """
        affected = sorted(
            affected_collections if affected_collections is not None else indexes
        )
        carry_over = dict(carry_over or {})
        parent = self.open_current()
        generation = self._next_generation()
        temp_path = self.root / GENERATIONS / (".tmp-" + generation)
        target_path = self.root / GENERATIONS / generation
        temp_path.mkdir(parents=True, exist_ok=False)

        writes = []
        reads = []
        reused = []
        # The current generation's manifest and graph are what an update
        # consults.  Unaffected indexes are referenced, never read.
        # Only the previous manifest is consulted for carried-over indexes.
        # Their index files are neither opened for reading nor rewritten.
        if parent is not None:
            reads.append(
                {
                    "kind": "graph",
                    "collection": None,
                    "generation": parent.generation,
                    "path": str(parent.path / GRAPH),
                    "reason": "previous shared graph loaded",
                }
            )
            if carry_over:
                reads.append(
                    {
                        "kind": "manifest",
                        "collection": None,
                        "generation": parent.generation,
                        "reason": "carry-over manifests consulted",
                    }
                )
        try:
            self._point("before_graph")
            graph = materialize_graph(vocab, previous_graph=previous_graph)
            graph_path = temp_path / GRAPH
            graph.serialize(destination=str(graph_path), format="turtle")
            writes.append({"kind": "graph", "path": str(graph_path)})
            self._point("after_graph")

            index_dir = temp_path / INDEX_DIR
            index_dir.mkdir(parents=True, exist_ok=True)
            collection_manifest = {}
            for collection in sorted(carry_over):
                collection_manifest[collection] = dict(carry_over[collection])
                collection_manifest[collection]["carriedFrom"] = True
            for collection in sorted(indexes):
                index = indexes[collection]
                text = canonical_json(index.to_dict())
                digest = _hash_text(text)
                entry = {
                    "index": index_filename(collection),
                    "hash": digest,
                    "lookupBase": index.lookup_base,
                    "concepts": index.stats.get("concepts", 0),
                }
                parent_entry = (
                    parent.manifest.get("collections", {}).get(collection)
                    if parent is not None
                    else None
                )
                if parent_entry is not None and parent_entry.get("hash") == digest:
                    parent_root = parent.path
                    reused_from = parent_entry.get("reusedFrom")
                    if reused_from:
                        parent_root = self.root / GENERATIONS / reused_from
                    source = parent_root / INDEX_DIR / parent_entry["index"]
                    if source.exists():
                        destination = index_dir / entry["index"]
                        try:
                            os.link(str(source), str(destination))
                        except OSError:
                            shutil.copy2(str(source), str(destination))
                        entry["reusedFrom"] = parent_entry.get(
                            "reusedFrom", parent.generation
                        )
                        reused.append(collection)
                        collection_manifest[collection] = entry
                        continue
                self._point("before_index:" + collection)
                path = index_dir / entry["index"]
                _atomic_write(path, text)
                writes.append(
                    {
                        "kind": "index",
                        "collection": collection,
                        "path": str(path),
                        "hash": digest,
                        "sha256": _hash_file(path),
                    }
                )
                collection_manifest[collection] = entry
                self._point("after_index:" + collection)

            manifest = {
                "generation": generation,
                "graphHash": _hash_file(graph_path),
                "collections": collection_manifest,
            }
            self._point("before_manifest")
            _atomic_write(temp_path / MANIFEST, canonical_json(manifest))
            receipt = dict(receipt or {})
            receipt.update(
                {
                    "generation": generation,
                    "previousGeneration": parent.generation if parent else None,
                    "affectedCollections": affected,
                    "reads": reads,
                    "writes": writes,
                    "reusedCollections": sorted(
                        set(reused) | set(carry_over)
                    ),
                }
            )
            _atomic_write(temp_path / RECEIPT, canonical_json(receipt))
            self._point("after_manifest")

            self._point("before_commit")
            os.replace(str(temp_path), str(target_path))
            self._point("after_rename")
            _atomic_write(self.current_pointer, generation + "\n")
            self._point("after_pointer")
            return PublishedImage(
                generation=generation, path=target_path, manifest=manifest
            )
        except Exception:
            shutil.rmtree(str(temp_path), ignore_errors=True)
            if target_path.exists() and self.current_generation() != generation:
                shutil.rmtree(str(target_path), ignore_errors=True)
            raise


def lookup_published(image, collection, reader_mode, query, root=None):
    """Second read path: resolve a query only from the persisted index."""
    index = image.load_index(collection, root=root)
    if index is None:
        return None
    mode = index.mode(reader_mode)
    key = normalize_lookup_key(query)
    return {
        "collection": collection,
        "reader": reader_mode,
        "query": query,
        "key": key,
        "concepts": mode.concepts_for(key),
        "entries": mode.entries.get(key, []),
        "lookupBase": index.lookup_base,
    }


def display_published(image, collection, reader_mode, root=None):
    index = image.load_index(collection, root=root)
    if index is None:
        return {}
    return index.mode(reader_mode).display
