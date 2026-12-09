XBRL Reconciliation Engine
==========================

The ``xbrl.reconcile`` subpackage implements an auditable intake-to-subtotal
pipeline for a temporary inbox of XBRL submissions.  It is built on top of the
same XBRL 2.1 concepts as the parser but keeps the raw ``xsi:nil`` marker and
``precision`` attribute, and it never downloads taxonomies: the **approved
classification** is an explicit catalog (JSON) that declares the authoritative
QName, ``periodType`` (``duration`` flow vs ``instant`` balance), display label
and semantic group for every accepted concept.

The engine answers the following reconciliation contract:

* Facts that share a display label but reference different approved QNames are
  kept as distinct coordinates; the approved ``periodType`` decides whether a
  fact is a period flow or a day-end balance.
* A duration concept paired with an instant context (or the reverse) is
  quarantined with the original ticket/fact reference and a machine code plus
  human reason; quarantined facts never enter subtotals.
* Aggregation coordinates are exactly
  ``approved QName + periodType + real entity + period + dimensions + unit
  signature``; precision is carried per observation and reconciled as an
  interval instead of splitting duplicate reports.
* Simple and divide units (for example ``iso4217:USD/xbrli:shares``) are
  canonicalised; facts with different unit signatures are never added into one
  number.
* Duplicate submissions with different ``decimals``/``precision`` are merged
  through the intersection of their rounding intervals, producing the range of
  values that can coexist.  Disjoint intervals produce a conflict record that
  names every specific source ticket, fact id, reported value and interval.
* ``empty`` elements, explicit ``xsi:nil="true"`` and true zero (``0``) are
  preserved as three distinct source states with provenance.
* Duration flows and instant balances are emitted as separate result sets.
* Versioned books (signed annual old draft, quarterly supplement, archived
  balances) support independent save / sign (SHA-256 seal) / reopen with an
  append-only event log.
* A new signing computes a scoped impact closure over connected entities
  (catalog links), semantic groups and related periods (containment); a SQLite
  index lets the scoped re-run touch only the affected records, so a ten-fold
  growth of unrelated archived material does not change touched rows or peak
  memory.

Quick start
-----------

Run the self-contained scenario shipped under ``examples/reconcile/inbox``
(catalog, nine tickets covering every clause, and a legacy ledger)::

    python -m xbrl.reconcile demo --workdir workdir/gsb1109-62420-demo

The demo writes ``out/reconciliation.json`` and ``out/demo-report.md`` (Chinese
audit report), a versioned ``store/`` with three sealed and reopened books,
``impact.json`` and ``locality-evidence.json`` (0 / 2,000 / 20,000 unrelated
archive records; the closure always touches the same nine records).

Reconcile an arbitrary inbox from the command line::

    python -m xbrl.reconcile run \
        --inbox /path/to/inbox \
        --catalog /path/to/catalog.json \
        --out /path/to/out \
        [--legacy /path/to/old_ledger.jsonl]

Inspect or verify a store::

    python -m xbrl.reconcile books --store /path/to/store
    python -m xbrl.reconcile verify --store /path/to/store --book annual-2025-signed
    python -m xbrl.reconcile reopen --store /path/to/store --book annual-2025-signed

Python API
----------

.. code-block:: python

    from pathlib import Path
    from xbrl.reconcile import ApprovedCatalog, read_inbox, reconcile, LedgerStore

    catalog = ApprovedCatalog.load("examples/reconcile/inbox/catalog.json")
    ingestion = read_inbox("examples/reconcile/inbox", catalog)
    result = reconcile(
        ingestion.records,
        catalog,
        legacy_path="examples/reconcile/inbox/legacy/old_ledger.jsonl",
    )

    print(result.summary)          # counts
    for item in result.quarantine: # context / approval failures with sources
        print(item.record.source.ticket_id, item.codes)
    for conflict in result.conflicts:
        print(conflict.cell_key, [s["ticket_id"] for s in conflict.sources])

    store = LedgerStore("workdir/demo/store")
    store.create_book("annual-2025-signed", "已签年度旧稿", kind="annual")
    revision = store.save_revision("annual-2025-signed", result, status="draft")
    store.sign_revision("annual-2025-signed", revision.revision)
    reopened = store.reopen_book("annual-2025-signed")
    reopened.save(note="reopen verification")
    assert store.verify_seal("annual-2025-signed")

Scoped impact and locality
---------------------------

.. code-block:: python

    from xbrl.reconcile import RecordIndex, ImpactChange, closure_from_index

    index = RecordIndex("workdir/demo/index/records.sqlite3")
    closure = closure_from_index(
        index, catalog,
        ImpactChange(entity="E-DEMO-001", qname="fin:Revenue",
                     period_key="duration:2025-01-01/2025-12-31"),
    )
    print(closure.entities, closure.qnames, closure.period_keys,
          closure.affected_record_ids)

Catalog contract
----------------

The catalog JSON contains ``concepts`` (``qname``, ``namespace``, ``local_name``,
``period_type``, optional identical ``label_zh`` for homonymous concepts,
``semantic_group``), ``semantic_groups``, ``entity_aliases`` (raw CIK /
scheme-qualified identifier to canonical real entity) and ``entity_links``
(connected reporting entities).  An inbox ``inbox_manifest.json`` maps files to
``ticket_id``, optional ``book``, ``kind``, ``duplicate_group`` and
``signing_id``; without a manifest every ``*.xml`` / ``*.xbrl`` / ``*.jsonl``
file under the inbox is ingested and the file stem is the ticket id.

Module reference
----------------

.. automodule:: xbrl.reconcile
    :members:

.. automodule:: xbrl.reconcile.model
    :members:

.. automodule:: xbrl.reconcile.catalog
    :members:

.. automodule:: xbrl.reconcile.xbrl_reader
    :members:

.. automodule:: xbrl.reconcile.validate
    :members:

.. automodule:: xbrl.reconcile.precision
    :members:

.. automodule:: xbrl.reconcile.units
    :members:

.. automodule:: xbrl.reconcile.aggregate
    :members:

.. automodule:: xbrl.reconcile.impact
    :members:

.. automodule:: xbrl.reconcile.index
    :members:

.. automodule:: xbrl.reconcile.store
    :members:

.. automodule:: xbrl.reconcile.report
    :members:

.. automodule:: xbrl.reconcile.cli
    :members:
