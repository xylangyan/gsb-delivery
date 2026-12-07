unicodecsv
==========

The unicodecsv is a drop-in replacement for Python 2.7's csv module which supports unicode strings without a hassle.  Supported versions are python 2.6, 2.7, 3.3, 3.4, 3.5, and pypy 2.4.0.

More fully
----------

Python 2's csv module doesn't easily deal with unicode strings, leading to the dreaded "'ascii' codec can't encode characters in position ..." exception.

You can work around it by encoding everything just before calling write (or just after read), but why not add support to the serializer?

.. code-block:: pycon

   >>> import unicodecsv as csv
   >>> from io import BytesIO
   >>> f = BytesIO()
   >>> w = csv.writer(f, encoding='utf-8')
   >>> _ = w.writerow((u'é', u'ñ'))
   >>> _ = f.seek(0)
   >>> r = csv.reader(f, encoding='utf-8')
   >>> next(r) == [u'é', u'ñ']
   True

Note that unicodecsv expects a bytestream, not unicode -- so there's no need to use `codecs.open` or similar wrappers.  Plain `open(..., 'rb')` will do.

(Version 0.14.0 dropped support for python 2.6, but 0.14.1 added it back.  See c0b7655248c4249 for the mistaken, breaking change.)

Reading binary chunks
---------------------

The regular ``reader`` and ``DictReader`` continue to consume an iterable of
binary lines exactly as before.  If a device supplies arbitrary binary chunks
-- including chunks that split UTF-8 sequences, UTF-16 surrogate pairs, or a
CRLF pair -- construct a reader with ``chunked=True``.  Complete logical
records are returned as receipts carrying the original half-open byte
range::

   >>> import unicodecsv as csv
   >>> r = csv.reader(encoding='utf-16-be', chunked=True)
   >>> r.feed((0, b'\xfe\xff\x00a\x00,\x00b'))
   []
   >>> r.feed((8, b'\x00\r\x00\n'))
   [RecordReceipt(['a', 'b'], 2, 12)]
   >>> receipt = r.receipts[0]
   >>> receipt.byte_range
   (2, 12)
   >>> receipt.raw
   b'\x00a\x00,\x00b\x00\r\x00\n'

Chunks may be supplied as bytes (in which case they continue at the reader's
current position), as ``(offset, bytes)`` pairs, or as objects exposing
``offset`` and ``data``.  The CSV quoting and line-ending rules come from the
current dialect, exactly as for the ordinary reader.  A trailing incomplete
character or record is not reported until more bytes arrive or ``finish()`` is
called.

``reader.state()`` returns a ``ResumeState`` holding the confirmed position,
record boundaries, byte order and the confirmed bytes.  If the device reopens
the volume at a block already accepted, pass that state and the block position;
replayed bytes are verified and already-delivered records are skipped::

   >>> state = r.state()
   >>> resumed = csv.reader(encoding='utf-16-be', chunked=True,
   ...                      resume=state, start=receipt.start)
   >>> raw_block = receipt.raw
   >>> resumed.feed((receipt.start, raw_block))
   []

If replayed bytes in the confirmed range differ, recovery is suspended by
raising ``ResumeConflict`` before another record is delivered.  For strict
decoding, an incomplete final code unit raises ``ChunkDecodeError`` whose
``raw`` attribute contains the offending bytes; receipts completed before the
error remain available.  ``utf-16`` keeps the endianness saved in the resume
state, and only a real volume-leading signature is removed -- a U+FEFF inside
a record is preserved.
