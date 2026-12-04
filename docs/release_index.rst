Release Indexes
===============

.. currentmodule:: packaging.index

:mod:`packaging.index` keeps a package index archive of the release records it
receives and answers paged queries over them. Each record retains its own
archive number and the version literal exactly as received; equal versions,
equal literals, and repeated records are never merged. Withdrawing a record or
restoring it creates a new immutable archive revision, so a cursor signed
against an earlier revision continues to page that revision after the archive
changes.

.. versionadded:: 26.4

Usage
-----

.. doctest::

    >>> from packaging.index import ReleaseIndex
    >>> index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
    >>> # The first two records are filtered on their own: no final release
    >>> # is in range, so the prereleases are the result.
    >>> page = index.query(">=1.2.3", 0, 2, page_size=1)
    >>> page.versions
    ('1.8a1',)
    >>> page.fallback
    True
    >>> # Filtering the whole archive finds the final release and suppresses
    >>> # the two prereleases.
    >>> page = index.query(">=1.2.3", page_size=10)
    >>> page.versions
    ('1.7',)
    >>> [record.version for record in page.suppressed]
    ['1.8a1', '1.9b1']
    >>> [record.version for record in page.evidence]
    ['1.7']

A page carries a signed cursor. The cursor pins the archive revision, the
original ingestion-position interval, the specifier set, and the prerelease
policy, so passing it to :meth:`~ReleaseIndex.page` continues the same query
even after the archive gains newer revisions:

.. doctest::

    >>> page = index.query(">=1.0", 0, 2, page_size=1)
    >>> page.versions
    ('1.8a1',)
    >>> next_page = index.page(page.next_cursor)
    >>> next_page.versions
    ('1.9b1',)
    >>> next_page.revision == page.revision
    True

Withdrawing and restoring records
---------------------------------

Records are addressed by their archive number, not by version. A withdrawal
requires an approved archive number and takes effect for later queries; a
restoration puts the record back. Old cursors keep paging their pinned
revision.

.. doctest::

    >>> index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
    >>> index.retract(3, approved_by="release-manager")
    4
    >>> [record.version for record in index.filter(">=1.2.3")]
    ['1.8a1', '1.9b1']
    >>> index.restore(3, approved_by="release-manager")
    5
    >>> [record.version for record in index.filter(">=1.2.3")]
    ['1.7']

Prerelease decisions
--------------------

Every query reports why each prerelease inside the specifier bounds was
admitted or withheld. A withheld prerelease lists the in-range final records
that justify suppression, and an admitted prerelease records whether it came
from :pep:`440` fallback because no final release was in range.

.. doctest::

    >>> index = ReleaseIndex(["1.8a1", "1.9b1", "1.7"])
    >>> page = index.query(">=1.2.3", page_size=10)
    >>> page.reason
    'prereleases suppressed by final releases in range'
    >>> page.reason_for(1)
    'final release in range'
    >>> page.fallback
    False

Reference
---------

.. automodule:: packaging.index
    :members:
    :special-members:
