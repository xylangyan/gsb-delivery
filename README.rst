.. image:: https://badge.fury.io/py/skosify.svg
   :target: https://badge.fury.io/py/skosify.svg    
.. image:: https://travis-ci.org/NatLibFi/Skosify.svg?branch=master
   :target: https://travis-ci.org/NatLibFi/Skosify
.. image:: https://readthedocs.org/projects/skosify/badge/?version=latest
   :target: http://skosify.rtfd.io/ 
.. image:: https://codecov.io/gh/NatLibFi/Skosify/branch/master/graph/badge.svg
   :target: https://codecov.io/gh/NatLibFi/Skosify

Python script for converting to `SKOS <http://www.w3.org/2004/02/skos/>`_.

This program accepts a thesaurus-like vocabulary expressed as RDFS, OWL or
SKOS as input. It produces a clean SKOS representation, which attempts to
represent the input data losslessly using SKOS best practices. When given
SKOS as input, it will be cleaned up, validated and enriched to follow
the SKOS specification and related best practices.

Installation
============

Skosify requires Python 3.6+.

.. code-block:: console

    pip install --upgrade skosify

Usage
=====

As command line script:

.. code-block:: console

    skosify myvoc.owl -o myvoc-skos.ttl --label "My Ontology"

This will read the file ``myvoc.owl`` in RDF/XML format and write SKOS file ``myvoc-skos.ttl`` in Turtle format, setting the name of the Concept Scheme to ``My Ontology``.

Run ``skosify --help`` for more usage information.

As Python library:

.. code-block:: python

    import skosify  # contains skosify, config, and infer

    voc = skosify.skosify('myontology.owl', label='My Ontology')
    voc.serialize(destination='myontology-skos.rdf', format='xml')

    rdf = Graph()
    rdf.parse('myontology.owl')
    config = skosify.config('owl2skos.cfg')
    voc = skosify.skosify(rdf, **config)

    skosify.infer.skos_related(rdf)
    skosify.infer.skos_topConcept(rdf):
    skosify.infer.skos_hierarchical(rdf, narrower=True)
    skosify.infer.skos_transitive(rdf, narrower=True)

    skosify.infer.rdfs_classes(rdf)
    skosify.infer.rdfs_properties(rdf)

See `the API Reference <http://skosify.readthedocs.io/en/latest/api.html>`_ for documentation of the public API of this module. Everything not listed there might change in a future version.

Additional documentation can be found `in the GitHub project wiki <https://github.com/NatLibFi/Skosify/wiki>`_


Additional scripts
==================

The `scripts` directory contains two additional scripts to be used together with Skosify:

* `skosify.cgi` a web application to use Skosify
* `sparqldump.py` a command line client to download RDF via a SPARQL endpoint

Author and Contributors
=======================

-  Osma Suominen
-  Jakob Voß
-  Dan Michael O. Heggø
-  Alex Kourijoki

See also
========

See `background` for history, related works, publications etc.

.. background: docs/background.rst



Source-aware incremental hierarchy
==================================

The ordinary pipeline enriches one merged graph.  When several institutions
supply their own broader/narrower relations and later withdraw individual
assertions, use :class:`skosify.provenance.HierarchyLedger` instead.  It
keeps the asserting source for every direct relation and recomputes the
transitive closure from the remaining valid hierarchy paths, so an inferred
``skos:broaderTransitive`` relation is retracted only when its last path
disappears.

.. code-block:: python

    from skosify import HierarchyLedger

    ledger = HierarchyLedger('merged-catalogue')
    ledger.add(EX.A, EX.B, source='institution-one')
    ledger.add(EX.A, EX.C, source='institution-one')
    ledger.add(EX.B, EX.D, source='institution-one')
    ledger.add(EX.C, EX.D, source='institution-one')

    ledger.withdraw(EX.A, EX.B, source='institution-one')
    assert ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)  # via C
    ledger.withdraw(EX.C, EX.D, source='institution-one')
    assert not ledger.is_inferred(EX.A, SKOS.broaderTransitive, EX.D)

``skos:related`` is never used as a hierarchy path.  A source relation that
would create an unresolvable cycle is quarantined in ``conflicts`` while older
valid branches stay published.  ``ledger.changes`` records each mutation with
a sequence number and timestamp; ``ledger.changes_since(n)`` and
``changes_at(timestamp)`` answer when a withdrawal changed which relations.
A withdrawal record of type ``retained`` lists the surviving
``support_paths`` for a relation that stays published; a ``retracted`` record
means no path remains.  ``ledger.sources_for(child, parent)`` lists the
sources still asserting a direct edge, ``ledger.support_paths(child,
parent)`` lists every surviving path, and ``ledger.supporting_sources(child,
parent)`` lists which institutions contribute to those paths.
``ledger.save(path)`` and ``load_snapshot(path)`` persist the catalogue and
change table between runs, and ``ledger.graph()`` returns an rdflib graph that
can be consumed by the usual Skosify graph interface.

The ``skosify-hierarchy`` command applies a source file or a withdrawal to a
saved catalogue and emits both the updated snapshot and the change table:

.. code-block:: console

    skosify-hierarchy --source inst1 --add inst1.ttl --output catalogue.json
    skosify-hierarchy --catalogue catalogue.json --source inst1 \
        --withdraw 'http://example.org/A>http://example.org/B' \
        --output catalogue.json --changes changes.json
