=========================
 Cross-Database Releases
=========================

``ZODB.release`` signs actual outbound releases against facts kept in
several ordinary source databases, writing the release record only to a
separate signing database.  Sources are never written by signing; they
participate solely as read witnesses.

Concept
=======

For each stable ``sku`` a source keeps two persistent objects:

``SkuLicense``
    The inventory licence.  ``licensed`` says whether it is in force and
    ``location`` names the source and oid of the hold slot.

``ReleaseLocation``
    The hold slot.  It is created before any hold is placed, so the
    address of the slot is stable.  Adding or removing a hold revises
    ``hold`` on this object (and mirrors it on the licence).

A *route* is a set of ``(database, oid, revision)`` witnesses that one
preview read.  A route is good only while every witness revision is still
current.  Because a hold change revises the same slot objects, any route
that read them is invalidated whether the hold was added or removed.

Previewing
==========

.. code-block:: python

    signer = ZODB.release.ReleaseSigner(
        {'lib1': db1, 'lib2': db2, 'sign': signing_db},
        'sign')
    preview = signer.preview('SKU-A')

``preview`` lists a bounded number of alternative routes, one per source
that currently has a licence in force and no hold.  The routes are frozen
at preview time; a later ``sign`` never re-previews.

Signing
=======

.. code-block:: python

    record = preview.sign()

``sign`` chooses the first route at or after the approved index whose
witnesses are still current and writes exactly one ``ReleaseRecord`` to
the signing database.  The record stores the object identity and revision
that were actually chosen, by database name, oid and serial; it never
re-derives them from re-read field values.

If no route remains, ``NoRouteError`` is raised.  It carries the remaining
routes and the precise invalid witnesses (database, oid, serial).

Atomicity
=========

Signing joins one verification participant per involved source into the
signing transaction.  These participants sort after the signer, so:

* their ``tpc_begin`` takes each source's commit lock after the release
  record has been prepared, and before any resource finishes;
* their ``commit`` re-checks every witness under that lock;
* their ``tpc_finish`` (or abort) releases the lock without writing a
  transaction.

Consequently a concurrent source edit either commits before the check
(and invalidates the route) or waits for the signing transaction and
commits after it.  A release record can finish only after all checks
pass, so at most one record is written for the chosen route, and none is
written when every route is invalid.  Retries caused by transient
conflicts reuse the same frozen witnesses.

Barrier testing
===============

``preview.sign`` accepts a ``barrier`` with a ``wait(route)`` method.  It
is called after the record is prepared but before the commit checks, so a
test can commit a competing source change at that exact point and verify
that no release record appears.

Ordinary source concurrency
===========================

``make_source``, ``set_hold`` and ``set_licensed`` use ordinary ZODB
transactions and ordinary conflict rules.  They are setup/editing
conveniences; they are not part of signing.

Transactions and locking
========================

Only the signing transaction's ``sortKey`` order and the source commit
locks are used.  No source object is stored, and no extra placeholder or
empty transaction is committed to a source.

Multiple databases
==================

Witnesses carry the source database name as well as the oid, so two
sources that happen to allocate the same numeric oid stay distinct.
