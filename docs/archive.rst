Archive of original MessagePack report bytes
=============================================

``msgpack.archive`` merges signed observation reports from several stations
into immutable archive volumes without decoding and re-encoding members.

Report format
-------------

A report is a MessagePack array.  Each item is::

    [time, original_id, body]

* ``time`` is the actual observation time (integer or float).
* ``original_id`` is unique within the sending station.  It may be an integer,
  a UTF-8 string, or a binary value.
* ``body`` is any MessagePack value and is treated as opaque bytes.

Multiple reports may be concatenated in one batch, and a batch may be cut at
any byte boundary when it is transferred.

Ordering and sealing
--------------------

A volume orders members by:

1. actual time,
2. the station order configured on the archive,
3. the station's original id (numeric for integers, byte order otherwise).

Only members at or before the seal time are included.  A seal is refused until
every station has confirmed to at least the seal time.  A member that arrives
later but belongs to an earlier time can still join a future volume as long as
it is newer than its station's previous confirmation and newer than the last
sealed time.

Byte preservation
-----------------

Members are copied as byte ranges.  Non-shortest integer encodings, original
map key order, and all other wire-level details survive.  Each stored entry
exposes two ranges:

* ``original_range``: offset and length in the original report;
* ``volume_range``: offset and length in the sealed volume.

Duplicate and conflict handling
-------------------------------

Re-sending a report is idempotent only when the station, original id, and
original member bytes all match.  The same station and id with different bytes
raises :class:`ItemConflictError`; the already sealed volume is never modified.

Batches larger than memory
--------------------------

Batches are spooled to disk and parsed in two streaming passes: the first
stores each report by content hash, the second walks each stored report and
indexes its members.  No report or volume is loaded as a whole.

Usage
-----

.. code-block:: python

    from msgpack.archive import Archive

    with Archive("/srv/archive", stations=["station-b", "station-a"]) as archive:
        archive.ingest("station-a", report_bytes, confirm_to=6)
        archive.ingest("station-b", other_bytes, confirm_to=5)
        volume = archive.seal_until(2)
        entry = archive.get("station-a", 17)
        print(entry.original_range, entry.volume_range)

Streaming a batch split across receptions:

.. code-block:: python

    writer = archive.begin_batch("station-b", confirm_to=5)
    writer.feed(chunk)
    writer.feed(more_chunk)
    result = writer.commit()   # raises IncompleteBatchError if truncated

The command line offers the same operations:

.. code-block:: console

    python -m msgpack.archive --root /srv/archive --stations station-b,station-a \
        ingest --station station-a --confirm 6 report.bin

Verification
------------

``Archive.verify()`` re-reads every sealed volume and compares each member
with its original report bytes.  :func:`msgpack.archive.check_volume` performs
the same check through the pure Python streaming reader.
