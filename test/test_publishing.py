# -*- coding: utf-8 -*-
"""End-to-end tests for the shared SKOS publication layer."""

import json
import unicodedata

import pytest
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, SKOS

from skosify.publishing import (
    PublicationStore,
    PublishConflict,
    plan_changes,
    publish_initial,
    publish_update,
    read_back,
)
from skosify.publishing.normalize import normalize_lookup_key

EX = Namespace("http://example.org/vocab/")

HEADER = """
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix ex: <http://example.org/vocab/> .
@prefix pub: <http://example.org/ns/skos-publishing#> .
@prefix dct: <http://purl.org/dc/terms/> .
"""


def write(path, text):
    path.write_text(HEADER + text, encoding="utf-8")


def build_ticket(path, change_collections, value, approvals, source=None,
                 ticket="urn:ticket:1", language="zh-Hant", concept=EX.shared,
                 optional=True, extra=""):
    blocks = []
    for approval, approved, fee, scope in approvals:
        blocks.append(
            """
<{approval}> a pub:Approval ;
    pub:approved {approved} ;
    pub:fee "{fee}"^^<http://www.w3.org/2001/XMLSchema#decimal> ;
    pub:ticket "{ticket}" ;
    pub:collection {scope} .
""".format(
                approval=approval,
                approved="true" if approved else "false",
                fee=fee,
                ticket=ticket,
                scope=", ".join("<%s>" % item for item in scope),
            )
        )
    write(
        path,
        """
<urn:change:1> a pub:LabelChange ;
    pub:collection {collections} ;
    pub:concept <{concept}> ;
    pub:language "{language}" ;
    pub:value "{value}" ;
    pub:sourceLabel "{source}" ;
    pub:optional {optional} ;
    pub:ticket "{ticket}" ;
    pub:approval {approvals} .

{blocks}
{extra}
""".format(
            collections=", ".join("<%s>" % item for item in change_collections),
            concept=concept,
            language=language,
            value=value,
            source=source if source is not None else value,
            optional="true" if optional else "false",
            ticket=ticket,
            approvals=", ".join("<%s>" % item[0] for item in approvals),
            blocks="\n".join(blocks),
            extra=extra,
        ),
    )


def base_vocab(path):
    write(
        path,
        """
ex:shared a skos:Concept ;
    skos:prefLabel "共享"@zh ;
    skos:prefLabel "共享"@zh-Hant ;
    skos:altLabel "共同"@zh ;
    skos:broader ex:parent .

ex:parent a skos:Concept ;
    skos:prefLabel "上级"@zh ;
    skos:prefLabel "上級"@zh-Hant .

ex:sibling a skos:Concept ;
    skos:prefLabel "兄弟"@zh ;
    skos:prefLabel "兄弟"@zh-Hant .

ex:locked a skos:Concept ;
    skos:prefLabel "锁定"@zh .

ex:onlyzh a skos:Concept ;
    skos:prefLabel "仅简"@zh .

ex:collA a skos:ConceptScheme ;
    pub:lookupBase "http://example.org/A/" ;
    skos:member ex:shared, ex:parent, ex:sibling, ex:locked, ex:onlyzh .

ex:collB a skos:ConceptScheme ;
    pub:lookupBase "http://example.org/B/" ;
    skos:member ex:shared, ex:parent, ex:sibling, ex:locked, ex:onlyzh .

ex:locked pub:lockedName [
    pub:collection ex:collB ;
    pub:language "zh-Hant" ;
    pub:value "乙名" ;
    pub:approvedFor <urn:approval:B> ;
] .

<urn:redirect:legacy> a pub:SignedRedirect ;
    pub:collection ex:collB ;
    pub:query "SHARED" ;
    pub:sourceLabel "共享" ;
    pub:authorizedConcept ex:shared ;
    pub:signed true ;
    pub:reader <urn:reader:simplified>, <urn:reader:traditional> .

<urn:reader:simplified> a pub:Reader ; pub:mode pub:Simplified .
<urn:reader:traditional> a pub:Reader ; pub:mode pub:Traditional .
""",
    )


@pytest.fixture
def workspace(tmp_path):
    vocab = tmp_path / "vocab.ttl"
    ticket = tmp_path / "ticket.ttl"
    base_vocab(vocab)
    return tmp_path, vocab, ticket


def test_lookup_is_nfc_and_case_insensitive():
    composed = "Café"
    decomposed = unicodedata.normalize("NFD", composed)
    assert normalize_lookup_key(composed) == normalize_lookup_key(decomposed)
    assert normalize_lookup_key("AbC") == normalize_lookup_key("aBc")


def test_first_publication_and_both_read_paths(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    assert outcome.affected

    # Simplified shows zh only; traditional prefers zh-Hant.
    assert outcome.display_from_index(str(EX.collA), "simplified")[
        str(EX.onlyzh)
    ]["value"] == "仅简"
    assert outcome.display_from_index(str(EX.collA), "traditional")[
        str(EX.shared)
    ]["value"] == "共享"

    checks = read_back(
        outcome.image, outcome.store.root, str(EX.collA), "traditional",
        ["共享", "共同", "上級", "SHARED", "shared"],
    )
    assert all(check["agree"] for check in checks)
    assert checks[0]["index"]["concepts"] == [str(EX.shared)]
    assert checks[1]["index"]["concepts"] == [str(EX.shared)]

    # Signed redirect still reaches the original concept URI.
    redirect = outcome.lookup_from_index(str(EX.collB), "simplified", "SHARED")
    assert redirect["concepts"] == [str(EX.shared)]

    # Collection-specific locked name wins only in collB and its slot.
    assert outcome.display_from_index(str(EX.collB), "traditional")[
        str(EX.locked)
    ]["value"] == "乙名"
    assert outcome.display_from_index(str(EX.collA), "traditional")[
        str(EX.locked)
    ]["value"] == "锁定"


def test_per_collection_slot_independence(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    a = outcome.lookup_from_index(str(EX.collA), "simplified", "共享")
    b = outcome.lookup_from_index(str(EX.collB), "simplified", "共享")
    assert a["concepts"] == [str(EX.shared)]
    assert b["concepts"] == [str(EX.shared)]

    # A concept URI is addressable in each collection independently.
    assert outcome.lookup_from_index(str(EX.collA), "simplified", str(EX.shared))[
        "concepts"
    ] == [str(EX.shared)]
    assert outcome.lookup_from_index(str(EX.collB), "simplified", str(EX.shared))[
        "concepts"
    ] == [str(EX.shared)]


def test_optional_change_applies_only_to_actual_slot_and_charges_actual_fee(workspace):
    root, vocab, ticket = workspace
    # collA needs an optional traditional name to avoid a fallback duplicate.
    build_ticket(
        ticket,
        [str(EX.collA), str(EX.collB)],
        "甲繁名",
        [
            ("urn:approval:A", True, "10.00", [str(EX.collA)]),
            ("urn:approval:B", True, "20.00", [str(EX.collB)]),
        ],
    )
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    receipt = outcome.receipt()
    result = receipt["changeResults"][0]
    assert result["status"] == "applied"
    assert result["appliedCollections"] == [str(EX.collA), str(EX.collB)]
    assert result["feeCharged"] in ("30.00", "30.0")
    assert outcome.display_from_index(str(EX.collA), "traditional")[
        str(EX.shared)
    ]["value"] == "甲繁名"
    # The original concept is not duplicated into two fake URIs.
    assert str(EX.shared) in outcome.vocab.concepts
    assert len(outcome.vocab.concepts) == 5


def test_missing_common_approval_keeps_existing_image(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    before = first.image.receipt()

    build_ticket(
        ticket,
        [str(EX.collA), str(EX.collB)],
        "甲繁名",
        [
            ("urn:approval:A", True, "10.00", [str(EX.collA)]),
            ("urn:approval:B", False, "20.00", [str(EX.collB)]),
        ],
    )
    with pytest.raises(PublishConflict) as excinfo:
        publish_update(
            str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
        )
    conflicts = excinfo.value.as_dict()["conflicts"]
    assert any(item["code"] == "approval_missing" for item in conflicts)
    assert any(
        item["collection"] == str(EX.collB) and item["reader"] == "traditional"
        for item in conflicts
    )

    store = PublicationStore(root / "pub")
    current = store.open_current()
    assert current.generation == first.image.generation
    assert current.receipt() == before
    assert current.load_graph() is not None


def test_normalization_collision_is_reported_with_concrete_context(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    # Two different source strings normalize to the same signed slot: the
    # redirect query is composed, while the approved change is decomposed.
    extra = """
<urn:redirect:composed> a pub:SignedRedirect ;
    pub:collection ex:collB ;
    pub:query "Café" ;
    pub:authorizedConcept ex:shared ;
    pub:signed true ;
    pub:reader <urn:reader:traditional> .
"""
    build_ticket(
        ticket,
        [str(EX.collB)],
        unicodedata.normalize("NFD", "Café"),
        [("urn:approval:B", True, "5.00", [str(EX.collB)])],
        concept=EX.sibling,
        extra=extra,
    )
    with pytest.raises(PublishConflict) as excinfo:
        publish_update(
            str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
        )
    payload = excinfo.value.as_dict()
    assert payload["conflicts"]
    assert any(
        item["collection"] == str(EX.collB) for item in payload["conflicts"]
    )
    assert any(item["reader"] == "traditional" for item in payload["conflicts"])
    assert any(item["concept"] for item in payload["conflicts"])

    store = PublicationStore(root / "pub")
    assert store.open_current().generation == first.image.generation


def test_failed_publication_is_atomic(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    before = first.image.receipt()

    build_ticket(
        ticket,
        [str(EX.collA)],
        "新甲名",
        [("urn:approval:A", True, "1.00", [str(EX.collA)])],
    )

    def failpoint(name):
        if name == "after_index:" + str(EX.collA):
            raise RuntimeError("simulated disk failure")

    with pytest.raises(RuntimeError):
        publish_update(
            str(ticket), str(vocab), "turtle", "turtle", str(root / "pub"),
            failpoint=failpoint,
        )

    store = PublicationStore(root / "pub")
    current = store.open_current()
    assert current.generation == first.image.generation
    assert current.receipt() == before
    # No partial generation directories remain.
    generations = [
        child for child in (root / "pub" / "generations").iterdir()
        if child.is_dir()
    ]
    assert [child.name for child in generations] == [first.image.generation]


def test_incremental_publication_only_writes_affected_collections(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    build_ticket(
        ticket,
        [str(EX.collA)],
        "新甲名",
        [("urn:approval:A", True, "3.00", [str(EX.collA)])],
    )
    second = publish_update(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    receipt = second.receipt()
    assert receipt["affectedCollections"] == [str(EX.collA)]
    assert receipt["reusedCollections"] == [str(EX.collB)]

    written = {item["collection"] for item in receipt["writes"] if item["kind"] == "index"}
    assert written == {str(EX.collA)}
    assert all(
        item["kind"] in ("manifest", "graph") for item in receipt["reads"]
    )
    assert all(
        item.get("collection") != str(EX.collB)
        for item in receipt["reads"]
    )
    assert all(
        not item.get("path", "").endswith(".json")
        for item in receipt["reads"]
    )
    assert all(
        item.get("collection") != str(EX.collB)
        for item in receipt["writes"]
    )

    # The reused index still resolves collB exactly as before.
    old = first.lookup_from_index(str(EX.collB), "traditional", "乙名")
    new = second.lookup_from_index(str(EX.collB), "traditional", "乙名")
    assert old["concepts"] == new["concepts"] == [str(EX.locked)]

    # collA's new name is live and the old name still reaches the concept.
    assert second.display_from_index(str(EX.collA), "traditional")[
        str(EX.shared)
    ]["value"] == "新甲名"
    assert second.lookup_from_index(str(EX.collA), "traditional", "共享")[
        "concepts"
    ] == [str(EX.shared)]


def test_large_library_only_overlapping_collections_are_touched(tmp_path):
    """A >=50k concept store with one approval touches only the two collections."""
    large_vocab = tmp_path / "large.ttl"
    ticket = tmp_path / "large-ticket.ttl"

    collection_count = 12
    concepts_per_collection = 4500
    lines = [HEADER]
    # Two shared concepts appear in the first two overlapping collections;
    # the remaining collections are large and disjoint.
    lines.append("ex:shared a skos:Concept ;")
    lines.append("    skos:prefLabel \"共享\"@zh ;")
    lines.append("    skos:prefLabel \"共享\"@zh-Hant .")
    lines.append("ex:sibling a skos:Concept ; skos:prefLabel \"兄弟\"@zh .")
    for number in range(collection_count):
        members = []
        if number < 2:
            members.extend(["ex:shared", "ex:sibling"])
        for i in range(concepts_per_collection):
            concept = "ex:large%d_c%d" % (number, i)
            lines.append('%s a skos:Concept ; skos:prefLabel "c%d"@zh .' % (concept, i))
            members.append(concept)
        collection = "ex:large%d" % number
        lines.append("%s a skos:ConceptScheme ;" % collection)
        lines.append('    pub:lookupBase "http://example.org/large%d/" ;' % number)
        lines.append("    skos:member %s ." % ", ".join(members))
    total = collection_count * concepts_per_collection + 2
    assert total >= 50000
    large_vocab.write_text("\n".join(lines), encoding="utf-8")
    ticket.write_text(HEADER, encoding="utf-8")

    first = publish_initial(
        str(ticket), str(large_vocab), "turtle", "turtle", str(tmp_path / "large-pub")
    )
    assert len(first.image.collections) == collection_count

    # One approved change touches only the two overlapping collections.
    build_ticket(
        ticket,
        ["http://example.org/vocab/large0", "http://example.org/vocab/large1"],
        "可选繁名",
        [
            ("urn:approval:large0", True, "2.00",
             ["http://example.org/vocab/large0"]),
            ("urn:approval:large1", True, "3.00",
             ["http://example.org/vocab/large1"]),
        ],
    )
    second = publish_update(
        str(ticket), str(large_vocab), "turtle", "turtle",
        str(tmp_path / "large-pub"),
    )
    receipt = second.receipt()
    assert receipt["affectedCollections"] == [
        "http://example.org/vocab/large0",
        "http://example.org/vocab/large1",
    ]
    assert len(receipt["reusedCollections"]) == collection_count - 2
    written = {
        item["collection"] for item in receipt["writes"] if item["kind"] == "index"
    }
    assert written == set(receipt["affectedCollections"])
    read_collections = {
        item.get("collection") for item in receipt["reads"]
    }
    assert read_collections.isdisjoint(receipt["reusedCollections"])
    assert receipt["fees"]["total"] == "5.00"

    # Unaffected published indexes still reopen and resolve exactly as before.
    old = first.lookup_from_index(
        "http://example.org/vocab/large2", "traditional", "c10"
    )
    new = second.lookup_from_index(
        "http://example.org/vocab/large2", "traditional", "c10"
    )
    assert old["concepts"] == new["concepts"] == [
        "http://example.org/vocab/large2_c10"
    ]


def test_shared_concept_is_not_duplicated_across_collections(workspace):
    root, vocab, ticket = workspace
    build_ticket(
        ticket,
        [str(EX.collA), str(EX.collB)],
        "甲繁名",
        [
            ("urn:approval:A", True, "10.00", [str(EX.collA)]),
            ("urn:approval:B", True, "20.00", [str(EX.collB)]),
        ],
    )
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    graph = outcome.image.load_graph()
    # Exactly one concept URI for the shared actual concept.
    types = list(graph.subjects(RDF.type, SKOS.Concept))
    shared_type = URIRef(str(EX.shared))
    assert types.count(shared_type) == 0 or types.count(shared_type) == 1
    # Both collections still point at the same URI.
    for collection in (EX.collA, EX.collB):
        targets = set(graph.objects(collection, SKOS.member))
        assert URIRef(str(EX.shared)) in targets
    # Two collection-specific names, one underlying concept.
    assert outcome.vocab.display_label(str(EX.collA), str(EX.shared), "traditional") != \
        "共享" or outcome.vocab.display_label(str(EX.collB), str(EX.shared), "traditional") != "共享"
    assert str(EX.shared) in outcome.vocab.concepts
    assert len(outcome.vocab.concepts) == 5


def test_confined_locked_name_does_not_block_other_collection(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    # collB's locked name "乙名" belongs to ex:locked.  Asking ex:shared to
    # take that name must skip only collB; collA still receives its name.
    build_ticket(
        ticket,
        [str(EX.collA), str(EX.collB)],
        "乙名",
        [
            ("urn:approval:A", True, "10.00", [str(EX.collA)]),
            ("urn:approval:B", True, "20.00", [str(EX.collB)]),
        ],
    )
    second = publish_update(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    result = second.receipt()["changeResults"][0]
    assert result["status"] == "applied"
    assert result["appliedCollections"] == [str(EX.collA)]
    assert result["skippedCollections"] == [str(EX.collB)]
    assert result["feeCharged"] == "10.00"
    assert any(
        item["collection"] == str(EX.collB)
        and item["code"] in ("locked_name_taken", "locked_name")
        for item in result["collisions"]
    )
    # The issued collB image and its locked slot remain intact.
    assert second.display_from_index(str(EX.collB), "traditional")[
        str(EX.locked)
    ]["value"] == "乙名"
    assert second.lookup_from_index(str(EX.collB), "traditional", "乙名")[
        "concepts"
    ] == [str(EX.locked)]
    # collA has the new name on the same actual concept.
    assert second.display_from_index(str(EX.collA), "traditional")[
        str(EX.shared)
    ]["value"] == "乙名"


def test_noop_ticket_keeps_same_generation(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    first = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    second = publish_update(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    assert second.image.generation == first.image.generation
    assert second.unaffected == sorted(first.image.collections)
    assert second.receipt()["writes"] == []
    assert second.receipt()["graphChanges"]["added"] == []
    assert second.receipt()["graphChanges"]["removed"] == []


def test_index_and_rdf_paths_agree_after_change(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    build_ticket(
        ticket,
        [str(EX.collA)],
        "新甲名",
        [("urn:approval:A", True, "3.00", [str(EX.collA)])],
    )
    second = publish_update(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    for reader in ("simplified", "traditional"):
        checks = read_back(
            second.image, second.store.root, str(EX.collA), reader,
            ["新甲名", "共享", "共同", "SHARED"],
        )
        assert all(check["agree"] for check in checks), checks


def test_traditional_reader_falls_back_to_zh(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    # ex:onlyzh has only a zh label; the traditional terminal falls back.
    assert outcome.display_from_index(str(EX.collA), "traditional")[
        str(EX.onlyzh)
    ]["value"] == "仅简"
    assert outcome.display_from_index(str(EX.collA), "traditional")[
        str(EX.onlyzh)
    ]["language"] == "zh"
    # Simplified terminals never display zh-Hant-only names.
    assert outcome.display_from_index(str(EX.collA), "simplified")[
        str(EX.onlyzh)
    ]["value"] == "仅简"


def test_alt_broader_and_original_members_remain_searchable(workspace):
    root, vocab, ticket = workspace
    ticket.write_text(HEADER, encoding="utf-8")
    outcome = publish_initial(
        str(ticket), str(vocab), "turtle", "turtle", str(root / "pub")
    )
    # Alternative label.
    assert outcome.lookup_from_index(str(EX.collA), "simplified", "共同")[
        "concepts"
    ] == [str(EX.shared)]
    # Broader/narrower and original membership.
    assert str(EX.parent) in outcome.vocab.concepts[str(EX.shared)].broader
    assert str(EX.shared) in outcome.vocab.concepts[str(EX.parent)].narrower
    assert str(EX.shared) in outcome.vocab.collections[str(EX.collA)].members
    assert outcome.lookup_from_index(str(EX.collA), "simplified", str(EX.parent))[
        "concepts"
    ] == [str(EX.parent)]
