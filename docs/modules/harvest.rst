.. _harvest-modules:

=============
harvest module
=============

Resumable, manifest-backed receiving of paginated occurrence searches.

The occurrence search API is stateless: it returns one page at a time and
forgets everything between calls.  The harvest module records every accepted
page in a manifest keyed by *topic*, *source* and *approved revision*, so a
truncated run can continue without re-requesting what it already accepted and
a reopened topic can revisit only the pages that actually changed.

Key concepts
============

* **Topic** - a canonical query plus a page grid.  The query digest excludes
  ``limit``/``offset``, so paging never changes topic identity.
* **Source** - an approved supplier with its own identity.  Two sources may
  both cover a topic; their receipts are checked independently.
* **Revision** - an increasing, approved source revision.  Evidence accepted
  under an older revision is never reused for a newer one.
* **Receipt** - a signed approval of a contiguous page slice, carrying the
  approved range, the last confirmed page, per-page content digests and the
  identity/content pair of both boundary records.
* **Topic group** - topics that a work order requires to publish at one common
  revision.  A member cannot silently pick an incompatible candidate.

Completeness
============

A topic is complete only when:

1. every page position in its grid is covered at the same approved revision;
2. every page the receipts overlap has the same content digest; and
3. any overlapping or adjoining boundary record agrees on occurrence identity
   and content fingerprint.

A source that is complete on its own yields a single-source candidate.  When no
single source covers the whole grid, compatible slices from several approved
sources may be joined, but only across contiguous seams whose boundary rows
agree.  Topics that share a co-publication group are refused when members
select incompatible revision sets.

Record policy
=============

Default problem topics keep two states: ``coordinate_not_supplied`` and
``quality_failed``.  A no-coordinate topic keeps only records that *prove*
coordinates were not supplied (an explicit ``hasCoordinate: false`` or an
explicitly present-and-null coordinate pair); a record that merely omits the
coordinate fields is rejected.  Page coverage is independent of this filter:
a page is accepted evidence even if some of its records are filtered out, and
the counts of kept and dropped records are recorded per page.

Resume and reopen
=================

``resume_plan`` enumerates the real holes in the page grid rather than trusting
a saved offset.  A reopen request set is the union of never-accepted pages and
pages named by a verified supplementary signature or a recorded conflict.  Pages
of unrelated topics and unrelated pages are never requested.  A page accepted
under an older revision is not counted as current and is requested again.

API
===

.. py:module:: pygbif.harvest

.. autoclass:: HarvestManifest
   :members:

.. autofunction:: harvest_topic

.. autofunction:: occurrence_fetcher

.. autofunction:: pygbif.harvest.model.canonical_query

.. autofunction:: pygbif.harvest.model.query_digest

Usage
=====

.. code-block:: python

    from pygbif import harvest
    from pygbif.harvest.driver import HarvestInterrupted

    manifest = harvest.HarvestManifest.create("harvest.json")
    manifest.register_topic(
        {
            "topic_id": "T1",
            "query": {"taxonKey": "5TYZ9", "hasCoordinate": "false"},
            "page_size": 300,
            "page_count": 120,
            "approved_revision_ids": ["r1"],
        }
    )

    # The first run is cut short after two accepted pages.
    try:
        harvest.harvest_topic(
            manifest,
            "T1",
            "source-a",
            harvest.occurrence_fetcher(taxonKey="5TYZ9", hasCoordinate=False),
            stop_after=2,
        )
    except HarvestInterrupted:
        pass

    # Resume requests only the remaining pages.
    plan = manifest.resume_plan("T1", "source-a")

    # A verified supplement names page 4; a reopen revisits only pages that
    # were never accepted plus the named page.
    manifest.record_supplementary_signature(
        topic_id="T1",
        source_id="source-a",
        pages=[4],
        signature_id="CS-1",
    )
    reopened = manifest.reopened_pages("T1", source_id="source-a")

    # Formal completeness and product export.
    assessment = manifest.assess("T1")
    if assessment["complete"]:
        manifest.export_product("T1", "source-a", "product.json")
