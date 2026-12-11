Shared vocabulary publishing
=============================

This package publishes one shared SKOS RDF graph to several library
collections while keeping each collection's lookup index independent.

Reader modes
------------

* ``simplified`` reads ``zh`` only.
* ``traditional`` reads ``zh-Hant`` first and falls back to ``zh``.

Both terminals see a unique concept name per collection.  Alternative labels,
broader/narrower links and the original collection members remain searchable.

Collections and slots
---------------------

Each collection has its own normalized lookup slots.  Slot keys are Unicode
NFC normalized and case-folded.  A slot in one collection may only resolve to
one actual concept URI; the same concept URI may appear in any number of
collections without being duplicated.

Collection-specific names are carried by ``pub:CollectionLabel`` records:

.. code-block:: turtle

    <urn:skos-publishing:label:...> a pub:CollectionLabel ;
        pub:collection <http://example.org/A> ;
        pub:concept    <http://example.org/vocab/shared> ;
        pub:language   "zh-Hant" ;
        pub:value      "甲繁名" ;
        pub:property   skos:prefLabel .

A locked name is the same record with ``a pub:LockedName``.

Signed redirects
----------------

A legacy lookup entrance is represented as ``pub:SignedRedirect`` with a
``pub:query``, a ``pub:sourceLabel`` and a ``pub:authorizedConcept``.  A signed
redirect owns its normalized slot: after publication the query must still
resolve to exactly the authorized concept URI.

Tickets and approvals
---------------------

A separate ticket graph may contain ``pub:LabelChange`` and ``pub:Approval``
resources:

.. code-block:: turtle

    <urn:change:1> a pub:LabelChange ;
        pub:collection <http://example.org/A>, <http://example.org/B> ;
        pub:concept    <http://example.org/vocab/shared> ;
        pub:language   "zh-Hant" ;
        pub:value      "可选繁名" ;
        pub:approval   <urn:approval:A>, <urn:approval:B> .

    <urn:approval:A> a pub:Approval ;
        pub:approved true ;
        pub:fee "10.00"^^xsd:decimal ;
        pub:collection <http://example.org/A> .

Every target collection must be covered by an approved approval.  If any
collection is uncovered, publication is blocked and the currently issued
generation remains current.  Fees are charged only for approvals whose label
write actually changes the RDF.  A change is written once against the shared
concept URI, never as a copy of the concept.

Conflicts are reported with the concrete collection, reader mode and concept.
A locked-name collision is confined to that collection when another target
collection can still be written; signed-slot collisions block publication.

Atomic generations
------------------

``PublicationStore`` writes a complete generation directory (RDF graph,
indexes, manifest, receipt) and only then replaces the ``CURRENT`` pointer.
A failure before the switch leaves the previous generation and every issued
image readable.  Unaffected collection indexes are referenced from the parent
manifest and are neither read nor rewritten; the receipt lists the actual
reads, writes, affected collections, reused collections, pre/post lookup
results and fees.

Usage
-----

.. code-block:: console

    skosify-publish vocab.ttl --ticket ticket.ttl --initial --store pub
    skosify-publish vocab.ttl --ticket ticket.ttl --store pub

The command emits the generation receipt as JSON.  The Python API exposes the
same operations through ``skosify.publishing.publish_initial`` and
``publish_update``.
