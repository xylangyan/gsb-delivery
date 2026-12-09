.. _collab:

Collaborative section editing
=============================

.. module:: mwparserfromhell.collab

The :mod:`mwparserfromhell.collab` package layers a multi-client, section-
scoped editing service on top of the parser. Several clients can hold open
tabs on sections of the same page while the service keeps one authoritative
:class:`~mwparserfromhell.wikicode.Wikicode` tree.

Why a service layer is needed
-----------------------------

:meth:`Wikicode.get_sections` returns sections whose node lists are
:class:`~mwparserfromhell.smart_list.ListProxy` views of the parent list.
That is convenient for a single editor, but handing such a view to several
clients makes their drafts share storage: an append in one tab can surface
in a neighboring tab, and a section promotion changes the boundaries that an
already-issued authorization was scoped to.

The service avoids this with three rules:

1. **Detached snapshots.** Clients receive section text plus node
   fingerprints, never a live node list. Editing a client draft cannot touch
   the authoritative tree or another tab.
2. **Identity-based grants.** A :class:`Grant` binds a client to a
   :class:`SectionAnchor` built from node fingerprints (including a chain of
   preceding nodes), not from a title or an index. Same-titled neighbor
   sections can never be confused, and a moved section is followed by
   identity.
3. **Server-side re-binding and boundary checks.** Every request is
   re-located on the live document at submission time. Writes that would
   escape the granted span raise :class:`BoundaryError` naming the exact
   offending node index; stale or revoked grants raise before anything is
   written.

Opening and submitting
----------------------

::

    from mwparserfromhell.collab import (
        CollabService, AppendRequest, SetHeadingLevelRequest,
    )

    service = CollabService(page_text)

    # A title shared by two sections needs an explicit occurrence.
    view = service.open_section("client-1", "Topic", occurrence=0)

    service.submit(
        AppendRequest(
            request_id="request-1",
            client_id="client-1",
            grant=view.grant,
            base_revision=view.revision,
            text="postscript\n",
        )
    )

Each request carries the grant and the revision the draft was based on. A
request aimed at a non-current revision raises :class:`StaleRevisionError`
without mutating the document; the client re-opens the section with
:meth:`CollabService.open_by_grant` and retries.

Moves and promotions
--------------------

Promoting a heading replaces the heading node but repoints the anchor's
registry entry at the replacement, so tabs opened under an older revision
still read back the same section::

    service.submit(
        SetHeadingLevelRequest(
            request_id="request-2",
            client_id="client-1",
            grant=view.grant,
            base_revision=service.revision,
            level=1,
        )
    )
    reopened = service.open_by_grant("client-1", view.grant)

A :class:`MoveSectionRequest` relocates a whole section next to another
granted section. Heading node objects travel with the move, so anchors stay
valid; :meth:`CollabService.read_granted` reports the old and new positions
via :class:`SectionMovedError` if a strict position read is required.

Durability and idempotency
--------------------------

Pass a journal path to persist every committed request as one fsynced JSON
line::

    service = CollabService(page_text, "journal.jsonl")
    # ... submit requests ...
    service.close()

    restored = CollabService.from_journal(page_text, "journal.jsonl")

Replaying the journal rebuilds both the document and the idempotency table.
Retrying a request with the same request id and payload returns the recorded
result (``replayed=True``) without applying it twice; reusing an id with a
different payload is rejected.

Performance
-----------

Only the small fragment carried by a request is parsed; the whole document
is never re-parsed. A normalized-title index maps titles to heading node
objects (not positions), so opening a section stays incremental across
inserts, deletes and moves. On a 300,000-section manual the local request
median is well under a fifth of a full re-parse, and the incremental peak
memory stays below 48 MiB. Run ``python scripts/collab_benchmark.py`` to
reproduce the measurement.

Reference
---------

.. autoclass:: CollabService
   :members:
.. autoclass:: Grant
   :members:
.. autoclass:: SectionView
   :members:
.. autoclass:: SectionAnchor
   :members:
.. autoclass:: CommitResult
   :members:

Exceptions
~~~~~~~~~~

.. autoclass:: CollabError
.. autoclass:: StaleRevisionError
.. autoclass:: SectionNotFoundError
.. autoclass:: SectionMovedError
.. autoclass:: BoundaryError
   :members:
.. autoclass:: AuthorizationError
.. autoclass:: AmbiguousAnchorError
