Archive handover catalogs
=========================

The ``mistune.handover`` package turns several signed Markdown receipts into one
rereadable handover manuscript plus a per-item provenance directory.  It is
intended for archive desks that must preserve the original item numbers, list
tightness, paragraph structure, reference names, and real source locations.

Receipts remain immutable
-------------------------

Each receipt is parsed once.  A catalog issued from it is an immutable snapshot:
later permission revisions can be read with ``ReceiptArchive.current_links`` and
can produce a new catalog, but they never rewrite an already issued directory or
substitute a newer URL in it.

.. code-block:: python

   from mistune.handover import (
       AliasGrant,
       ItemLocator,
       PermissionRevision,
       ReceiptArchive,
       SourceDocument,
   )

   archive = ReceiptArchive()
   archive.receive(SourceDocument(manual="甲", edition="v1", path="a.md"))
   archive.receive(SourceDocument(manual="乙", edition="v1", path="b.md"))

   archive.receive_permissions(
       PermissionRevision(
           manual="甲",
           edition="v1",
           revision="r1",
           grants=(
               AliasGrant(
                   ItemLocator(manual="甲", edition="v1", number=3),
                   ("ops", "plan"),
               ),
           ),
       )
   )

   first = archive.issue(["甲", "乙"])
   print(first.manuscript)
   print(first.directory())

Claim by real occurrence
------------------------

``ItemLocator`` accepts a character ``offset`` or a source ``line`` for the
actual item occurrence.  A ``number`` is a convenience only when that number is
unique within the edition; repeated numbers must be disambiguated by offset or
line (or by the one-based ``occurrence`` field).  Two editions containing the
same item number are always separate claims.

Permission rules
----------------

* A link without a grant keeps the reference name signed in its clause.
* A granted link may select only a name listed in that grant.
* A locked grant may not move away from its signed name.
* A grant's optional ``target`` must match the URL actually defined by the
  original reference definition.
* ``[班表][ops]`` is a reference link and may be changed.  ``[班表](url)`` is an
  inline link and is never eligible for a grant; converting the former to the
  latter is rejected on read-back.
* Reference names are compared with Mistune's own normalization: surrounding or
  repeated whitespace collapses and matching is case-insensitive.

When two granted names contend for different URLs, or when preserving one item's
number and paragraph structure would require breaking another's, ``issue`` raises
``NoCompliantManuscript``.  Its ``conflicts`` field names each permitted name and
the item, line, and URL that occupies it.

Read-back and structure checks
------------------------------

``verify_manuscript`` (and ``read_back``) re-parse the emitted text and reject a
catalog where an item number, tight/loose state, paragraph count, link display
text, or actual URL changed.  ``compare_structure`` reports the same damage in a
supplied manuscript, including a removed blank line that turns a list tight and
an extracted paragraph that changes an item's body.

Command line
------------

Pass one ``MANUAL=EDITION=PATH`` specification per receipt in intake order::

    $ python -m mistune \
        --handover '甲=v1=a.md' \
        --handover '乙=v1=b.md'

The command prints the merged manuscript followed by the per-item provenance
directory.
